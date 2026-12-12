# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
FaultlistBuilder: generation, CSV replay, and persistence of a
campaign's faultlist.

This group lives apart from BaseCampaign because it touches only
self.config/self.prng/self.logger and two collaborator callbacks
(select_point, select_target), never self.qemu/self.gdb.

BaseCampaign keeps the method names (build_faultlist,
_generate_faultlist, _load_faultlist_from_csv, _save_faultlist,
_validate_faultspec_target) as thin delegators to an instance of this
class, because ~40 call sites across fim/scripts/run_campaign.py and 4
test files call these private names directly, not just through the
public run()/build_faultlist() path.
"""
import csv
import json
import os
from datetime import datetime
from typing import Callable, List, Optional, Tuple

from fim.campaigns.base_campaign import CampaignSetupError, FaultSpec, cache_row_family
from fim.utils.config import INJECTION_MODE_DEFAULT, memory_word_bytes

# Duplicate candidates tolerated for one entry when sampling without
# replacement. Hitting it does not prove the fault support is exhausted.
MAX_DUPLICATE_REJECTIONS = 1000


def fault_identity(fault: FaultSpec, arch: Optional[str]) -> Tuple:
    """The canonical identity of one complete fault: target, bit set,
    instruction count, hit and the hart or cache cell it lands on."""
    target_type = str(fault.target_type).strip().lower()
    name = str(fault.target_name).strip()
    if target_type == 'register':
        from fim.campaigns.register_campaign import canonical_register
        try:
            name = canonical_register(name, arch or 'riscv64')
        except ValueError:
            name = name.lower()
    elif target_type == 'memory':
        try:
            name = int(name, 0)
        except ValueError:
            name = name.lower()
    else:
        name = name.lower()
    bits = fault.bit_positions or [fault.bit_position]
    return (
        target_type, name, tuple(sorted({int(b) for b in bits})),
        fault.instruction_count, fault.hit_instance, fault.target_core,
        fault.cache_set, fault.cache_way, fault.cache_byte,
        fault.cache_valid_pick,
    )


class FaultlistBuilder:
    """Builds, loads, and persists a campaign's FaultSpec list.

    Args:
        campaign: the owning BaseCampaign instance. Held as a live
            reference (not copied values) because several attributes it
            reads (self.window_hits, self.output_dir, self.campaign_id)
            are populated by BaseCampaign.setup() AFTER this builder is
            constructed - see base_campaign.py's setup() ordering. This
            mirrors how the pre-extraction code read self.* directly.
        select_point: bound method for choosing an injection point
            (BaseCampaign._select_injection_point). Kept as an explicit
            callback rather than calling campaign._select_injection_point()
            internally so this class's dependency on the rest of
            BaseCampaign is visible at construction time, not buried in
            method bodies.
        select_target: bound method for choosing an injection target
            (the abstract BaseCampaign._select_injection_target(),
            implemented per-subclass in MemoryCampaign/RegisterCampaign/
            CacheCampaign).
        backend_bit_width_cap: bound method
            (BaseCampaign._backend_bit_width_cap) for the gem5 per-
            backend bit-width ceiling.
    """

    @property
    def _plan(self):
        """The campaign's fault plan View; built from its
        configuration for a campaign object that does not carry one."""
        plan = getattr(self._campaign, "fault_plan", None)
        if plan is None:
            from fim.campaigns.fault_plan import fault_plan
            plan = fault_plan(getattr(self._campaign, "config", None) or {})
        return plan

    def __init__(
        self,
        campaign,
        select_point: Callable[[], int],
        select_target: Callable[[], Tuple[str, str]],
        backend_bit_width_cap: Callable[[str], Optional[int]],
    ):
        self._campaign = campaign
        self._select_point = select_point
        self._select_target = select_target
        self._backend_bit_width_cap = backend_bit_width_cap

    @property
    def _logger(self):
        return self._campaign.logger

    @property
    def _config(self):
        # getattr, not direct attribute access: offline tests construct
        # synthetic campaign instances via __new__ without setting
        # self.config (see validate_target below).
        return getattr(self._campaign, 'config', {}) or {}

    @property
    def _prng(self):
        return self._campaign.prng

    def validate_target(self, index: int, target_type: str, target_name: str) -> None:
        """
        Reject malformed (target_type, target_name) pairs at faultlist
        build time, before the campaign starts injecting.

        Without this check a garbage `target_name` would either be
        silently parsed as address 0 by `int(target_name, 16)` inside
        `_run_gem5_campaign` (every memory injection landing at the same
        wrong place) or surface as a confusing per-injection runtime
        error mid-campaign. It fails loudly here with the offending
        value + the faultlist index.

        When the campaign sets memory_random_fallback:
        true the strict empty-target rejection is bypassed for memory
        targets so the C++ random-DRAM fallback path in
        fim_controller.cc:583+ can fire. This is the "anywhere-in-DRAM"
        cosmic-ray-style coverage mode - closer to silicon SEU physics
        than targeted injection. The flag is opt-in because silent
        random-DRAM hits make per-row reasoning impossible; users must
        explicitly request the trade-off.

        Args:
            index: 0-based faultlist position (helps the user locate it).
            target_type: 'register', 'memory', 'cache_l1d', etc.
            target_name: The target string from select_target().

        Raises:
            CampaignSetupError: malformed target_name for the target_type.
        """
        random_fallback = (
            target_type == 'memory'
            and self._plan.memory_random_fallback
        )

        if not isinstance(target_name, str) or not target_name.strip():
            if random_fallback:
                return  # empty target_name is the random-fallback signal
            raise CampaignSetupError(
                f"Faultlist entry {index}: target_name must be a non-empty "
                f"string for target_type={target_type!r}, got {target_name!r}"
            )

        if target_type == 'memory':
            # Memory targets MUST parse as int (hex with 0x prefix or
            # decimal). The C++ injectMemoryFault parses with int(s, 0)
            # equivalent semantics; catch garbage here, not there.
            try:
                int(target_name, 0)
            except (ValueError, TypeError):
                if random_fallback:
                    return  # unparseable target_name also triggers fallback
                raise CampaignSetupError(
                    f"Faultlist entry {index}: memory target_name "
                    f"{target_name!r} is not a parseable address. "
                    f"Expected hex (e.g. '0x7de68') or decimal."
                )

    def generate(self) -> List[FaultSpec]:
        """
        Generate complete faultlist before campaign execution.

        Pre-generates all N fault specifications using the seeded PRNG.
        This enables:
        - Reviewing planned injections before execution
        - Verifying PRNG distribution
        - Reproducing specific faults by index
        - Resuming partial campaigns (future feature)

        Returns:
            List of FaultSpec objects, one per injection.

        Raises:
            CampaignSetupError: If fault generation fails.
        """
        num_injections = self._plan.num_injections
        self._logger.info(f"Generating faultlist with {num_injections} entries")

        # Multicore: the harts this campaign may inject into (target_core
        # as a hart, a list, or random = every hart of target_cluster).
        multicore = self._plan.num_cores > 1
        cores = [0]
        if multicore:
            from fim.utils.board import core_candidates
            try:
                cores = core_candidates(self._config)
            except ValueError as e:
                raise CampaignSetupError(str(e)) from e
            self._logger.info(f"Injecting into harts {cores} of cluster "
                              f"{self._plan.target_cluster}")
        # memory_per_core: the memory target is an array with one equal
        # slice per hart of the cluster, in hart order (a per-CPU stack or
        # structure). The slice count is every hart of the cluster, even
        # when target_core draws from fewer.
        memory_slices = 0
        if multicore and self._plan.memory_per_core:
            from fim.utils.board import core_candidates
            try:
                from dataclasses import replace
                from fim.utils.board_view import board_settings
                memory_slices = len(core_candidates(
                    replace(board_settings(self._config), target_core=None)))
            except ValueError as e:
                raise CampaignSetupError(str(e)) from e
            # A golden marked unread (the program publishes the map, the
            # golden could not record it; OVP) is no "no map": the identity
            # would put a fault in another CPU's slice. Explicit replay does
            # not come here; a program without the map keeps the fallback.
            unread = getattr(self._campaign, 'cpu_harts_unread', None)
            if unread:
                raise CampaignSetupError(
                    f"memory_per_core: the golden did not record the program's CPU-to-hart "
                    f"map fim_cpu_hart ({unread}); a per-CPU slice would be guessed. Run the "
                    f"golden again where it can read it")
            if getattr(self._campaign, 'cpu_harts', None):
                self._logger.info(f"Per-CPU memory follows the program's CPU-to-hart "
                                  f"map: {self._campaign.cpu_harts}")
            else:
                self._logger.warning(
                    "memory_per_core: the golden recorded no CPU-to-hart map "
                    "(the benchmark publishes none in fim_cpu_hart), so the "
                    "program's CPU i is taken to be target_core i")

        # A backend whose harts each have their own instruction-count window
        # (OVP with several harts) has the
        # instant drawn after the hart, uniformly in that hart's window;
        # every other campaign keeps its draw order.
        sim = getattr(self._campaign, "_sim_controller", None)
        hart_windows = getattr(sim, "hart_windows", None)
        windows = (hart_windows(getattr(self._campaign, "golden_harts", None), cores)
                   if callable(hart_windows) and multicore else None)

        faultlist = []
        sampled = set()
        rejected = 0
        # A repeated complete fault is redrawn when sampling without
        # replacement, so the loop counts accepted entries, not draws.
        while len(faultlist) < num_injections:
            i = len(faultlist)
            # Select injection point (instruction count or address)
            instruction_count = self._select_point() if windows is None else None

            # Select injection target (register/memory)
            target_type, target_name = self._select_target()

            # Reject malformed target_name BEFORE the
            # campaign starts injecting, not after. For memory targets,
            # target_name must be parseable as an int (hex or decimal).
            # For register targets, must be a non-empty string.
            self.validate_target(i, target_type, target_name)

            # Select bit position(s) using PRNG.
            # When the campaign declares multi_bit_count > 1,
            # pick N distinct bits and OR them into the mask. The
            # primary bit_position is the first picked (preserves the
            # CSV's bit_position column shape for single-bit campaigns).
            # The default width must match what the injector can
            # actually flip, not a fixed 64. A memory campaign flips
            # memory_access_size bytes, so drawing bit 47 of a 4-byte
            # access would give a bit_position the injector can never
            # apply (the QEMU-side twin of the gem5 cache cap below).
            # An explicit bit_width still wins.
            bit_width = self._plan.bit_width if self._plan.bit_width_stated else None
            if bit_width is None:
                if isinstance(target_type, str) and target_type == 'memory':
                    bit_width = memory_word_bytes(self._config) * 8
                else:
                    bit_width = 64   # registers really are 64 bits wide
            # gem5's FIMController::injectCacheFault does a
            # single-byte RMW on the cache block (fim_controller.cc:483-486)
            # because cache lines are bytes and SEUs hit individual cells.
            # Picking bit >= 8 gives mask & 0xFF == 0, the C++ falls
            # through to a random PRNG bit pick, and the CSV's
            # bit_position column names a different bit than the one
            # actually flipped, breaking stuck_at_0/1 semantics. Cap at 8
            # for cache targets on the gem5 backend; the backend answers
            # for its own granularity.
            _cap = self._backend_bit_width_cap(target_type)
            if _cap is not None:
                bit_width = min(bit_width, _cap)
            multi_bit_count = self._plan.multi_bit_count
            if multi_bit_count < 1:
                raise CampaignSetupError(
                    f"multi_bit_count must be >= 1, got {multi_bit_count}"
                )
            if multi_bit_count > bit_width:
                raise CampaignSetupError(
                    f"multi_bit_count={multi_bit_count} exceeds "
                    f"bit_width={bit_width}"
                )
            if multi_bit_count == 1:
                bit_position = self._prng.randint(0, bit_width - 1)
                bit_positions = None
            else:
                # Sample without replacement for distinct bit indices.
                # Use a sorted list so faultlist replay is deterministic.
                positions = set()
                while len(positions) < multi_bit_count:
                    positions.add(self._prng.randint(0, bit_width - 1))
                bit_positions = sorted(positions)
                bit_position = bit_positions[0]

            # Breakpoint-mode hit-instance K. Draw a random hit in
            # [0, pc_trip_count) so injections spread across the loop's
            # iterations rather than always firing on the first hit of the PC.
            # In breakpoint mode instruction_count holds the drawn PC, so K is
            # drawn from THAT PC's golden trip count (per-PC histogram) -- not a
            # single global count that would over/under-spread by loop depth.
            # Only meaningful in breakpoint mode; when the PC's trip count is
            # unknown (no histogram entry) K degrades to 0 (first hit).
            # Drawn AFTER the bit pick so adding
            # this column does not perturb the bit-position PRNG stream for
            # existing breakpoint campaigns whose golden trip count is unknown.
            injection_mode = self._plan.injection_mode
            window_hits = getattr(self._campaign, 'window_hits', None) or {}
            pc_trips = window_hits.get(instruction_count, 0) if injection_mode == 'breakpoint' else 0
            if injection_mode == 'breakpoint' and pc_trips > 1:
                hit_instance = self._prng.randint(0, pc_trips - 1)
            else:
                hit_instance = 0

            # The hart, drawn last and only when there is a choice, so a
            # single-core or fixed-hart campaign keeps its PRNG stream. A
            # memory fault lands in memory every hart shares, so it takes
            # the first hart and draws nothing.
            target_core = None
            if multicore:
                per_core_memory = target_type == 'memory' and memory_slices
                if len(cores) > 1 and (target_type != 'memory' or per_core_memory):
                    target_core = cores[self._prng.randint(0, len(cores) - 1)]
                else:
                    target_core = cores[0]
                if per_core_memory:
                    target_name = self._into_core_slice(
                        target_name, target_core, memory_slices)
            if windows is not None:
                lo, hi = windows[target_core if target_core is not None else cores[0]]
                instruction_count = self._prng.randint(lo, hi)

            # The cache cell (the line and its byte), drawn last so the
            # other draws keep their stream.
            cache_cell = None
            select_cell = getattr(self._campaign, '_select_cache_cell', None)
            if target_type == 'cache' and select_cell is not None:
                cache_cell = select_cell(target_name, self._prng.randint)

            # Create fault specification
            fault_spec = FaultSpec(
                index=i,
                instruction_count=instruction_count,
                target_type=target_type,
                target_name=target_name,
                bit_position=bit_position,
                bit_positions=bit_positions,
                hit_instance=hit_instance,
                target_core=target_core,
                **(cache_cell or {}),
            )
            if not self._plan.sampling_with_replacement:
                identity = fault_identity(fault_spec, self._plan.arch)
                if identity in sampled:
                    rejected += 1
                    if rejected >= MAX_DUPLICATE_REJECTIONS:
                        raise CampaignSetupError(
                            "sampling_with_replacement=false could not draw a "
                            f"new complete fault for injection {i + 1} after "
                            f"{MAX_DUPLICATE_REJECTIONS} duplicate candidates. "
                            "This bounded rejection limit does not prove the "
                            "fault support is exhausted; widen the target, "
                            "timing or bit support, or enable "
                            "sampling_with_replacement.")
                    continue
                sampled.add(identity)
            rejected = 0
            faultlist.append(fault_spec)

        self._logger.info(f"Faultlist generated: {len(faultlist)} entries")
        return faultlist

    def _into_core_slice(self, target_name: str, core: int, slices: int) -> str:
        """Move a drawn memory address into the slice of `core`.

        The address was drawn over the whole target; its offset within a
        slice is kept, so the draw stays uniform and the PRNG stream is the
        one any memory campaign uses.
        """
        lo = getattr(self._campaign, '_memory_start', None)
        hi = getattr(self._campaign, '_memory_end', None)
        if lo is None or hi is None:
            raise CampaignSetupError("memory_per_core needs a memory target with known bounds")
        size = hi - lo
        access = self._plan.memory_access_size or 1
        if size % slices or (size // slices) % access:
            raise CampaignSetupError(
                f"memory_per_core: the target is {size} bytes, which does not "
                f"split into {slices} equal slices (one per hart) of whole "
                f"{access}-byte accesses")
        width = size // slices
        offset = (int(target_name, 0) - lo) % width
        return f"0x{lo + self._slice_of(core, slices) * width + offset:x}"

    def _slice_of(self, core: int, slices: int) -> int:
        """Which slice of a per-CPU array belongs to target_core `core`.

        The array is in the program's CPU order. When the golden recorded
        the program's CPU-to-hart map (fim_cpu_hart) and board.yaml names
        the cluster's hart ids, the slice is the CPU running that hart;
        otherwise CPU i is taken to be target_core i.
        """
        cpu_harts = getattr(self._campaign, 'cpu_harts', None)
        if not cpu_harts:
            return core
        from fim.utils.board import cluster_hart_ids
        ids = cluster_hart_ids(self._config, self._plan.target_cluster)
        if not ids:
            return core
        if len(cpu_harts) != slices:
            raise CampaignSetupError(
                f"memory_per_core: the program has {len(cpu_harts)} CPUs "
                f"(fim_cpu_hart) but the target splits into {slices} slices")
        if ids[core] not in cpu_harts:
            raise CampaignSetupError(
                f"memory_per_core: hart {ids[core]} (target_core {core}) runs none "
                f"of the program's CPUs, whose harts are {cpu_harts}")
        return cpu_harts.index(ids[core])

    def build(self) -> List[FaultSpec]:
        """Produce the campaign faultlist: load a pre-generated CSV when
        `faultlist_csv` is set, else draw from the seeded PRNG.

        Single source of truth for the generate-or-load decision, shared by
        every execution path (the local run(), the server's run_campaign.py
        sequential/parallel loops, and the --inject-index expander). Callers
        must route through here rather than calling generate()/
        _generate_faultlist() directly, or replay mode silently degrades to
        PRNG generation.
        """
        faultlist_csv = self._plan.faultlist_csv
        if faultlist_csv:
            return self.load_from_csv(faultlist_csv)
        return self.generate()

    def load_from_csv(self, csv_path: str) -> List[FaultSpec]:
        """Load a pre-generated faultlist from a FIM-native CSV.

        Opt-in replacement for generate(): when `faultlist_csv` is
        set in the config, the campaign runs these exact faults instead of
        drawing from the PRNG. `seed` / `num_injections` become advisory.
        The CSV is FIM's own format (a subset of injections.csv); parsing
        any foreign simulator's report into this format is an external
        concern, not done here.
        """
        if not os.path.isfile(csv_path):
            raise CampaignSetupError(
                f"faultlist_csv not found: {csv_path}"
            )

        try:
            with open(csv_path, newline='') as f:
                rows = list(csv.DictReader(f))
        except OSError as e:
            raise CampaignSetupError(
                f"Failed to read faultlist_csv {csv_path}: {e}"
            )

        if not rows:
            raise CampaignSetupError(
                f"faultlist_csv {csv_path} has no data rows"
            )

        try:
            # gem5 flips one byte; QEMU writes the whole memory access.
            backend = self._plan.simulator_backend
            if backend.startswith('gem5'):
                memory_bits = 8
            else:
                memory_bits = 8 * (self._plan.memory_access_size or 1)
            faultlist = [FaultSpec.from_csv_row(r, memory_bits) for r in rows]
        except ValueError as e:
            raise CampaignSetupError(
                f"Invalid row in faultlist_csv {csv_path}: {e}"
            )
        self._check_cache_family(csv_path, rows)

        # Authoritative order is injection_id; the file may be unsorted.
        faultlist.sort(key=lambda fs: fs.index)
        if not self._plan.sampling_with_replacement:
            seen = {}
            for fault in faultlist:
                identity = fault_identity(fault, self._plan.arch)
                if identity in seen:
                    raise CampaignSetupError(
                        f"faultlist_csv {csv_path} contains duplicate complete "
                        f"faults at injection_id {seen[identity] + 1} and "
                        f"{fault.index + 1}; sampling_with_replacement=false "
                        "requires unique faults. The CSV was not modified.")
                seen[identity] = fault.index

        configured = self._plan.num_injections
        if isinstance(configured, int) and configured != len(faultlist):
            self._logger.warning(
                "faultlist_csv has %d rows but num_injections=%s; the CSV is "
                "authoritative, running %d faults",
                len(faultlist), configured, len(faultlist),
            )
        self._logger.info(
            "Loaded pre-generated faultlist: %d faults from %s "
            "(seed/num_injections advisory in replay mode)",
            len(faultlist), csv_path,
        )
        return faultlist

    def _check_cache_family(self, csv_path: str, rows) -> None:
        """A cache_<level> or ecc_parity_<level> row replays the fault it
        recorded, so the campaign must not change it: it must be a cache
        campaign that faults the same bits (data or check bits, from the
        row's cache_check_bit, else its family), and a cache_set or
        cache_way it states must be the row's own, since gem5 would aim the
        fault there instead of at the recorded cell."""
        from fim.core.gem5_launch import effective_check_bit_fault
        target = self._plan.fault_target
        if not target:
            types = self._plan.target_types
            target = types[0] if isinstance(types, (list, tuple)) and types else types
        target = target if isinstance(target, str) else None
        config = dict(self._campaign.config or {}, fault_target=target)
        check_bit = effective_check_bit_fault(config)
        cache_rows = [row for row in rows
                      if cache_row_family(str(row.get('target_type') or '').strip())]
        if not cache_rows:
            return
        stated = {key: getattr(self._plan, key, None) for key in ('cache_set', 'cache_way')}
        stated = {key: int(value) for key, value in stated.items() if value is not None}
        for row in cache_rows:
            family = cache_row_family(str(row['target_type']).strip())
            row_bit = _row_check_bit(row, family)
            for key, value in stated.items():
                recorded = str(row.get(key) or '').strip()
                if recorded != str(value):
                    raise CampaignSetupError(
                        f"faultlist_csv {csv_path}: injection_id "
                        f"{row['injection_id']} names its cache cell "
                        f"({key}={recorded or 'none'}), and this campaign "
                        f"states {key}: {value}, which would aim it at "
                        f"another one. Remove cache_set and cache_way from "
                        f"the replay campaign, or replay rows of that slot.")
            if cache_row_family(target) is None or row_bit != check_bit:
                raise CampaignSetupError(
                    f"faultlist_csv {csv_path}: injection_id {row['injection_id']} "
                    f"is a {row['target_type']} row on the "
                    f"{'check bits' if row_bit else 'data bits'} and this is a "
                    f"{target} campaign on the "
                    f"{'check bits' if check_bit else 'data bits'}; a cache data "
                    f"fault and a check-bit fault are different faults, so "
                    f"replay it in a campaign that faults the same bits "
                    f"(check_bit_fault, or an ecc_parity_<level> fault)")

    def save(self, faultlist: List[FaultSpec], campaign_id: Optional[str] = None) -> None:
        """
        Save faultlist to JSON file in campaign output directory.

        The file appears whole: fleet workers can race to write it, and a
        reader must never see half of one.

        Args:
            faultlist: List of FaultSpec objects to save.
            campaign_id: The id to record, when not this process's own.

        Raises:
            CampaignSetupError: If file write fails.
        """
        faultlist_path = os.path.join(self._campaign.output_dir, "faultlist.json")
        tmp_path = f"{faultlist_path}.{os.getpid()}.tmp"

        try:
            faultlist_data = {
                'campaign_id': campaign_id or self._campaign.campaign_id,
                'benchmark': self._plan.benchmark,
                'seed': self._plan.seed,
                'num_injections': len(faultlist),
                'sampling_with_replacement': self._plan.sampling_with_replacement,
                'generated_at': datetime.now().isoformat(),
                'faults': [fault.to_dict() for fault in faultlist]
            }

            with open(tmp_path, 'w') as f:
                json.dump(faultlist_data, f, indent=2)
            os.replace(tmp_path, faultlist_path)

            self._logger.info(f"Faultlist saved to: {faultlist_path}")

        except Exception as e:
            raise CampaignSetupError(f"Failed to save faultlist: {e}")


def _row_check_bit(row, family: str) -> bool:
    """The bit type a cache row recorded in cache_check_bit; a row without
    the column takes its family's (check bits for ecc_parity_<level>)."""
    raw = str(row.get('cache_check_bit') or '').strip().lower()
    if raw in ('true', '1'):
        return True
    if raw in ('false', '0'):
        return False
    if raw:
        raise CampaignSetupError(
            f"faultlist row (injection_id={row['injection_id']}) has "
            f"cache_check_bit {row['cache_check_bit']!r}, not True or False")
    return family == 'ecc_parity'
