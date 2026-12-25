# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Cache fault-injection campaign.

Routes `fault_target: cache_l1d|cache_l1i|cache_l2` (and the
ecc_parity_* / cache_tag_parity / ultra-injector variants) through
the gem5 campaign infrastructure. The actual cache-injection
mechanics live in:

  - Python:  fim/core/gem5_simulator.py::inject_cache_fault   (abstract)
  - C++:     hfim-sim-gem5/integration/simobjects-fim/fim/fim_controller.cc
             (injectCacheFault via UltraInjector::injectCache)

The campaign layer's job:
  1. Validate cache_set / cache_way / cache_level_sweep against the
     geometry gem5 is given (the campaign's cache_config over the
     board's cache, as the launch passes it).
  2. Choose a cache target per fault (level + bit-position +
     optional set/way + optional level-sweep cycling).
  3. Hand it to the simulator controller via the FaultSpec.
  4. Trust _run_gem5_campaign to dispatch on `fault_target` from config.

QEMU does not support cache injection: the QEMU dispatcher rejects
`fault_target: cache_*`. inject_fault() here raises explicitly to keep
that invariant.
"""

from typing import Dict, Optional, Tuple

from fim.campaigns.base_campaign import (
    BaseCampaign,
    CampaignExecutionError,
)
from fim.core.fault_models import FaultModel
from fim.core.simulator_manifest import core_in_range


VALID_CACHE_LEVELS = {"cache_l1d", "cache_l1i", "cache_l2"}

# cache_lines: which lines a cache fault can hit.
CACHE_LINES = {"valid", "all"}
# cache_lines: valid draws a number in [0, VALID_PICK_RANGE) that gem5 takes
# modulo the valid count (at most a few thousand lines), so the line it
# names is uniform over the valid ones to within 1e-6.
VALID_PICK_RANGE = 1 << 30
# The first hfim-sim-gem5 whose injection script takes --cache-valid-pick.
VALID_PICK_SINCE = "23.2.0"
# The first one whose DRAM ECC corrects and reports, and that reports a
# stuck-at finding the cache bit already at its value.
ECC_ACTS_SINCE = "23.9.0"
# ECC check-bit (parity) targets route through this same
# campaign. fim_inject.py rewrites the target back to cache_<level>
# at the gem5 cmdline boundary; we just need the Python layer to
# accept the prefix here so CacheCampaign initialises.
VALID_ECC_PARITY_TARGETS = {
    "ecc_parity_l1d", "ecc_parity_l1i", "ecc_parity_l2",
}
# Ultra Injector targets that share CacheCampaign's shape:
# pool-level injection (no per-cell targeting), gem5-only, faultspec is
# (target_type, bit_position) only. The C++ side dispatches on
# --fault-type= and FIMController::injectUltraFault picks a random
# site within the pool.
VALID_ULTRA_TARGETS = {
    "cache_tag", "cache_tag_parity",
    "coherence", "branch_pred", "tlb",
    "phys_reg", "rename_map", "rob", "lsq", "dram",
    # Ruby coherence subsystem (MESI_Two_Level gem5.opt only).
    # The C++ FIMController::injectRubyControllerFault rewrites Ruby
    # TBE blocks / cached data / MessageBuffer payloads. Python side
    # just needs to admit the target_type strings through the campaign
    # selector and ultra-fault dispatcher.
    "ruby_mshr", "ruby_tbe",
    "ruby_directory", "ruby_message_buffer",
    # NVM-resident tag store (Ruby+NVMain tree).
    "nvm_tags",
}


class CacheCampaign(BaseCampaign):
    """
    Cache / Ultra-Injector pool injection campaign - gem5 only.

    Covers cache_l1d / cache_l1i / cache_l2 and the 8 Ultra Injector
    tier-3 targets plus dram, since the campaign shape is identical: generate faultspecs with a
    bit_position, let _run_gem5_campaign dispatch on fault_target.

    For cache_l*: target_name is the cache LEVEL (l1d / l1i / l2).
    For ultra targets: target_name equals fault_target (cache_tag,
    phys_reg, ...). The CSV's target_type column carries the same
    value in both cases.
    """

    def __init__(self, config_path: str, options=None):
        super().__init__(config_path, options)

        # `fault_target` from YAML is the authoritative source.
        # apply_defaults() has already reconciled target_types ↔ fault_target.
        target_types_cfg = self.fault_plan.target_types or []
        target = self.fault_plan.fault_target or (target_types_cfg[0] if target_types_cfg else None)
        # target_types as a multi-level list IS the sweep
        # syntax (e.g. [cache_l1d, cache_l1i] = round-robin across both);
        # the loader derives cache_level_sweep from it.
        if target in VALID_CACHE_LEVELS:
            self._is_ultra = False
            # Strip the `cache_` prefix; the dispatcher in
            # base_campaign._run_gem5_campaign also strips it before
            # calling sim.inject_cache_fault(level, ...).
            self._cache_level = target.replace("cache_", "")
            self._ultra_target = None
        elif target in VALID_ECC_PARITY_TARGETS:
            # Rewrite to the cache level. The fim_inject.py
            # CLI side handles the same rewrite for the gem5 binary;
            # we mirror it here so the Python dispatcher and the
            # cmdline agree.
            self._is_ultra = False
            self._cache_level = target.replace("ecc_parity_", "")
            self._ultra_target = None
        elif target in VALID_ULTRA_TARGETS:
            self._is_ultra = True
            self._cache_level = None
            self._ultra_target = target
        else:
            raise CampaignExecutionError(
                f"CacheCampaign requires fault_target in {sorted(VALID_CACHE_LEVELS)} "
                f"or {sorted(VALID_ECC_PARITY_TARGETS)} "
                f"or {sorted(VALID_ULTRA_TARGETS)}, got {target!r}"
            )

        # Per-set/way targeting is optional. When set, validate against the
        # cache geometry gem5 is given; the rest of the cell is drawn per
        # fault from the campaign seed (_select_cache_cell).
        self._cache_set = self.fault_plan.cache_set
        self._cache_way = self.fault_plan.cache_way
        self._cache_level_sweep = self.fault_plan.cache_level_sweep
        if (self._cache_set is not None or self._cache_way is not None) and not self._is_ultra:
            self._validate_cache_geometry()
        # Which lines a fault can hit: only the lines that hold data at the
        # injection (valid, the default), or every line of the array (all),
        # where an upset in an invalid line is a fault with no effect.
        stated = self.fault_plan.cache_lines
        self._cache_lines = stated or "valid"
        if self._cache_lines not in CACHE_LINES:
            raise CampaignExecutionError(
                f"cache_lines must be one of {sorted(CACHE_LINES)}, "
                f"got {self._cache_lines!r}")
        slot = self._cache_set is not None or self._cache_way is not None
        if stated == "valid" and slot:
            raise CampaignExecutionError(
                "cache_lines: valid picks the line among the valid ones; "
                "cache_set and cache_way name one slot instead. State one "
                "or the other.")
        if self._draws_slot() and not self._is_ultra:
            what = "cache_lines: all" if self._cache_lines == "all" else (
                "cache_set without cache_way" if self._cache_set is not None
                else "cache_way without cache_set")
            for level in self._levels():
                if self._cache_geometry(level) is None:
                    raise CampaignExecutionError(
                        f"{what} draws the slot over the geometry of {level}, "
                        f"and gem5 is given none for it.")

    def _draws_slot(self) -> bool:
        """Whether the campaign seed draws the set, the way or both over the
        geometry: cache_lines: all, or a slot stated by half (gem5 aims only
        at a whole one)."""
        return (self._cache_lines == "all"
                or (self._cache_set is None) != (self._cache_way is None))

    def _draws_valid_pick(self) -> bool:
        """Whether each fault carries a cache_valid_pick for gem5: the rule
        of _select_cache_cell for its last case."""
        return (not self._is_ultra
                and str(self.fault_plan.simulator_backend) != "gem5-ruby"
                and self._cache_lines == "valid"
                and self._cache_set is None and self._cache_way is None)

    def _check_simulator(self, simulator) -> None:
        """Refuse what the gem5 package cannot do, before any injection:
        cache_lines: valid where the injection script does not take
        --cache-valid-pick (every injection would fail on the unknown
        argument), and dram_ecc_enabled where the injector writes the wrong
        bits as without ECC (every rate would be the one without ECC).
        Explicit gem5 paths name no version and are not checked."""
        if simulator is None or simulator.name != "hfim-sim-gem5":
            return
        if not core_in_range(f">={ECC_ACTS_SINCE}", simulator.version):
            self._check_before_ecc_acts(simulator)
        if not self._draws_valid_pick():
            return
        if not core_in_range(f">={VALID_PICK_SINCE}", simulator.version):
            raise CampaignExecutionError(
                f"cache_lines: valid needs hfim-sim-gem5 {VALID_PICK_SINCE} "
                f"or newer (installed: {simulator.version}); run "
                f"`hfim sim install gem5` or set cache_lines: all")

    def _check_before_ecc_acts(self, simulator) -> None:
        """What a package older than ECC_ACTS_SINCE does wrong."""
        from fim.core.gem5_launch import gem5_view
        view = gem5_view(self.config, simulator)
        if self._ultra_target == "dram" and view.dram_ecc_enabled:
            raise CampaignExecutionError(
                f"dram_ecc_enabled: true needs hfim-sim-gem5 {ECC_ACTS_SINCE} "
                f"or newer (installed: {simulator.version}), the first that "
                f"corrects and detects DRAM errors; run `hfim sim install "
                f"gem5` or remove dram_ecc_enabled")
        if not self._is_ultra and view.fault_model.startswith("stuck_at_"):
            self.logger.warning(
                "fault_model: %s on a cache with hfim-sim-gem5 %s: a fault that "
                "finds its bits already at that value is recorded as "
                "infrastructure_failure and left out of the rates, so the others "
                "come out too high. From %s it counts, normally as masked; run "
                "`hfim sim install gem5`.",
                view.fault_model, simulator.version, ECC_ACTS_SINCE)

    def _levels(self):
        """The cache levels this campaign faults."""
        if self._cache_level_sweep:
            return list(self._cache_level_sweep)
        return [self._cache_level]

    def _cache_geometry(self, level: Optional[str] = None) -> Optional[dict]:
        """{n_sets, n_ways, line_size} of `level` (the campaign's cache_level
        when not given) in the hierarchy gem5 is given: the campaign's cache_config over the
        board's cache over the package default, the geometry the launch
        passes, so the check matches the cache gem5 runs. None for a level gem5 does not build or a size that
        does not parse; the C++ side then validates against the cache it has."""
        from fim.core.gem5_launch import campaign_caches
        level = level or self._cache_level
        caches = campaign_caches(self.config)
        if level == "l2" and not caches["l2_enabled"]:
            return None
        line_size = int(caches["line_size"])
        assoc = int(caches[f"{level}_assoc"])
        size_bytes = self._parse_size(caches[f"{level}_size"])
        if not assoc or not size_bytes:
            return None
        return {
            "n_sets": max(1, size_bytes // (line_size * assoc)),
            "n_ways": assoc,
            "line_size": line_size,
        }

    @staticmethod
    def _parse_size(s: str) -> int:
        s = str(s).strip().lower().replace(" ", "")
        if s.endswith("kb"):
            return int(float(s[:-2]) * 1024)
        if s.endswith("mb"):
            return int(float(s[:-2]) * 1024 * 1024)
        if s.endswith("b"):
            return int(s[:-1])
        try:
            return int(s)
        except ValueError:
            return 0

    def _validate_cache_geometry(self) -> None:
        """Reject out-of-range cache_set/cache_way at
        setup time, before any gem5 subprocess launches."""
        for level in self._levels():
            self._validate_slot(level)

    def _validate_slot(self, level: str) -> None:
        geom = self._cache_geometry(level)
        if geom is None:
            # No geometry to check against - trust the C++ runtime check.
            # That's still load-bearing (fim_controller validates against
            # the actual gem5 cache object on inject).
            return
        from fim.core.gem5_launch import machine_origin
        chosen = machine_origin(self.config, "cache_config")
        if self._cache_set is not None and self._cache_set >= geom["n_sets"]:
            raise CampaignExecutionError(
                f"cache_set={self._cache_set} out of range for "
                f"{level} as gem5 builds it, from {chosen} "
                f"(n_sets={geom['n_sets']})."
            )
        if self._cache_way is not None and self._cache_way >= geom["n_ways"]:
            raise CampaignExecutionError(
                f"cache_way={self._cache_way} out of range for "
                f"{level} as gem5 builds it, from {chosen} "
                f"(n_ways={geom['n_ways']})."
            )

    def _select_cache_cell(self, level: str, randint) -> Optional[Dict[str, int]]:
        """The cell of one fault, drawn with `randint` (the campaign PRNG),
        as the FaultSpec keys it fills. Everything random about a cache
        fault comes from the campaign seed.

        cache_lines: valid (the default) draws the byte and a number gem5
        takes modulo the count of valid lines at the injection
        (cache_valid_pick), so every fault hits a line that holds data.
        Which line that is depends on the cache state, which only gem5
        knows; the injection report names it.

        cache_lines: all draws set, way and byte uniformly over every cell
        of `level`: an upset can hit any cell of the array, whether its
        line holds data or not, so a cell whose line is invalid at the
        injection is a fault with no effect. A stated cache_set or
        cache_way is kept. A slot stated by half (cache_set or cache_way
        alone) draws the other half the same way.

        With cache_set and cache_way stated and cache_lines unstated, the
        slot is fixed and only the byte is drawn.

        None leaves the choice to gem5: an ultra target (it picks its own
        site), a Ruby run (whose script takes no cell), or a geometry that
        does not parse."""
        if self._is_ultra or str(self.fault_plan.simulator_backend) == "gem5-ruby":
            return None
        geom = self._cache_geometry(level)
        if geom is None:
            return None
        if self._draws_slot():
            cache_set = self._cache_set if self._cache_set is not None \
                else randint(0, geom["n_sets"] - 1)
            cache_way = self._cache_way if self._cache_way is not None \
                else randint(0, geom["n_ways"] - 1)
            return {"cache_set": cache_set, "cache_way": cache_way,
                    "cache_byte": randint(0, geom["line_size"] - 1)}
        if self._cache_set is not None:
            return {"cache_byte": randint(0, geom["line_size"] - 1)}
        return {"cache_valid_pick": randint(0, VALID_PICK_RANGE - 1),
                "cache_byte": randint(0, geom["line_size"] - 1)}

    def _select_injection_target(self) -> Tuple[str, str]:
        """
        Return ("cache", <level>) or (<ultra_target>, <ultra_target>).

        When cache_level_sweep is set, cycle through the
        requested levels (round-robin) so a single campaign distributes
        injections across l1d/l1i/l2 as requested. Set/way targeting
        is still delegated to the C++ side.
        """
        if self._is_ultra:
            return (self._ultra_target, self._ultra_target)
        if self._cache_level_sweep:
            # round-robin counter; first call is index 0.
            idx = getattr(self, "_sweep_counter", 0)
            self._sweep_counter = idx + 1
            level = self._cache_level_sweep[idx % len(self._cache_level_sweep)]
            return ("cache", level)
        return ("cache", self._cache_level)

    def inject_fault(
        self, target: str, fault_model: FaultModel, bit_position: Optional[int] = None
    ) -> Tuple[int, int, int]:
        """
        QEMU path is unsupported for cache injection.

        The gem5 path bypasses BaseCampaign.inject_fault() entirely -
        `_run_gem5_campaign` calls `sim.inject_cache_fault(level, ...)`
        directly. This method only fires on the QEMU branch, which
        does NOT have cache visibility, so it raises loudly.
        """
        raise CampaignExecutionError(
            "Cache injection is not supported on the QEMU backend. "
            "Use simulator_backend: gem5."
        )
