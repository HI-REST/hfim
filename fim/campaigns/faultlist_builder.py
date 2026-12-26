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
from typing import Any, Callable, Dict, List, Optional, Tuple

from fim.analysis.csv_io import ensure_injections_field_limit
from fim.campaigns.base_campaign import CampaignSetupError, FaultSpec, is_gem5_cache_row
from fim.utils.config import INJECTION_MODE_DEFAULT, memory_word_bytes

# Duplicate candidates tolerated for one entry when sampling without
# replacement. Hitting it does not prove the fault support is exhausted.
MAX_DUPLICATE_REJECTIONS = 1000


def fault_draw_width(plan, target_type: str, memory_bytes: int,
                     cap: Optional[int] = None, default: int = 64) -> int:
    """The bits a fault of `target_type` is drawn from.

    A memory fault is the memory_access_size bytes at its address on every
    backend, so its bits lie below 8 * memory_bytes. A stated bit_width can
    narrow that draw but never widen it: a memory word wider than the
    access is a larger memory_access_size. Other targets draw below the
    stated bit_width, else `default` (64 for registers). `cap` is the
    backend's own limit for the target (bit_width_cap), when it has one.
    """
    stated = plan.bit_width if plan.bit_width_stated else None
    if isinstance(target_type, str) and target_type == 'memory':
        width = 8 * int(memory_bytes)
        if stated is not None:
            width = min(width, int(stated))
    else:
        width = int(stated) if stated is not None else default
    if cap is not None:
        width = min(width, cap)
    return width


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

        # A backend that draws its own faults (RTL: a bit uniform over every
        # bit of its targets, a cycle uniform over the golden's window) gets
        # the campaign's seeded PRNG and window, and nothing else is drawn.
        own = getattr(self._campaign, "_sim_controller", None)
        if getattr(own, "draws_own_faults", False) is True:
            c = self._campaign
            # The golden's record of what it never reads (RTL), for pruning.
            if hasattr(own, "set_golden_trace"):
                own.set_golden_trace(getattr(c, "golden_rtl", None))
            # A memory campaign's window (MemoryCampaign.setup resolved it
            # from the ELF, as for QEMU), the access and the bits it draws.
            if hasattr(own, "set_memory_target") and getattr(c, "_memory_start", None) is not None:
                access = memory_word_bytes(self._config)
                own.set_memory_target(c._memory_start, c._memory_end, access,
                                      fault_draw_width(self._plan, 'memory', access))
            faultlist = own.draw_faultlist(self._prng, num_injections,
                                           (c.fim_init_icount, c.total_instructions),
                                           self._plan.sampling_with_replacement)
            for fault in faultlist:
                self.validate_target(fault.index, fault.target_type, fault.target_name)
                self.check_memory_fault(fault, f"Faultlist entry {fault.index}")
            self._logger.info(f"Faultlist generated: {len(faultlist)} entries")
            return faultlist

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
        memory_slices = self._memory_slice_count() if multicore else 0
        if memory_slices:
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
            # The width is what the fault can touch (fault_draw_width):
            # the memory_access_size bytes of a memory fault, which every
            # backend writes and a replay accepts, 64 bits for a register,
            # narrowed by a stated bit_width and by the backend's own limit
            # (gem5 writes one byte of a cache line).
            bit_width = fault_draw_width(
                self._plan, target_type, memory_word_bytes(self._config),
                cap=self._backend_bit_width_cap(target_type))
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
            if multicore and self._plan_arriving():
                # target_core: arriving: the hart is the one that arrives at
                # the point, known at the stop; nothing is drawn.
                pass
            elif multicore:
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

            # Create fault specification. A breakpoint at a symbol keeps its
            # name, so the row replays on an ELF that places it elsewhere
            # (the same program on another backend, load_from_csv).
            symbol = (self._plan.inject_at_symbol
                      if injection_mode == 'breakpoint' and self._reports_arrivals() else None)
            offset = (self._symbol_offset() or None) if symbol else None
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
                inject_symbol=symbol or None,
                inject_offset=offset,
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
            self.check_memory_fault(fault_spec, f"Faultlist entry {i}")
            faultlist.append(fault_spec)

        self._logger.info(f"Faultlist generated: {len(faultlist)} entries")
        return faultlist

    def _reports_arrivals(self) -> bool:
        """A campaign that opts into the 1.26.0 arrival columns
        (fim/campaigns/arrivals.py); any other writes 1.25.x's files."""
        if not hasattr(self, '_arrivals_cached'):
            from fim.campaigns.arrivals import reports_arrivals
            self._arrivals_cached = reports_arrivals(self._config)
        return self._arrivals_cached

    def _plan_arriving(self) -> bool:
        """target_core: arriving (QEMU, RTL breakpoint mode)."""
        from fim.utils.board_view import board_settings
        return board_settings(self._config).target_core == "arriving"

    def _into_core_slice(self, target_name: str, core: int, slices: int) -> str:
        """Move a drawn memory address into the slice of `core`.

        The address was drawn over the whole target; its offset within a
        slice is kept, so the draw stays uniform and the PRNG stream is the
        one any memory campaign uses.
        """
        lo, hi = self._core_slice(core, slices)
        offset = (int(target_name, 0) - self._campaign._memory_start) % (hi - lo)
        return f"0x{lo + offset:x}"

    def _core_slice(self, core: int, slices: int) -> Tuple[int, int]:
        """The bytes [start, end) of the memory target that belong to
        target_core `core`, when the target splits into `slices` equal
        slices of whole accesses."""
        lo, width = self._slice_geometry(slices)
        start = lo + self._slice_of(core, slices) * width
        return start, start + width

    def _slice_geometry(self, slices: int) -> Tuple[int, int]:
        """Where the slices of the memory target start and how wide each
        is, refusing a target that does not split into `slices` equal
        slices of whole accesses."""
        lo = getattr(self._campaign, '_memory_start', None)
        hi = getattr(self._campaign, '_memory_end', None)
        if lo is None or hi is None:
            raise CampaignSetupError("memory_per_core needs a memory target with known bounds")
        size = hi - lo
        access = memory_word_bytes(self._config)
        if lo % access:
            # The address is drawn aligned to the access over the whole
            # object; a slice that starts off that alignment ends inside an
            # access, so a fault there would write past the slice (and past
            # the object at its end).
            raise CampaignSetupError(
                f"memory_per_core: the target starts at 0x{lo:x}, which is not "
                f"aligned to memory_access_size ({access}); each hart's slice "
                f"must hold whole {access}-byte accesses. Align the object or "
                f"lower memory_access_size")
        if size % slices or (size // slices) % access:
            raise CampaignSetupError(
                f"memory_per_core: the target is {size} bytes, which does not "
                f"split into {slices} equal slices (one per hart) of whole "
                f"{access}-byte accesses")
        return lo, size // slices

    def _memory_slice_count(self) -> int:
        """How many per-hart slices a memory_per_core target splits into:
        every hart of the cluster, even when target_core draws from fewer.
        0 when the campaign does not split its memory target."""
        if not (self._plan.memory_per_core and self._plan.num_cores > 1):
            return 0
        from dataclasses import replace
        from fim.utils.board import core_candidates
        from fim.utils.board_view import board_settings
        try:
            return len(core_candidates(
                replace(board_settings(self._config), target_core=None)))
        except ValueError as e:
            raise CampaignSetupError(str(e)) from e

    def _fault_slice(self, fault: FaultSpec, address: int,
                     slices: int) -> Tuple[int, int, str]:
        """The slice a memory_per_core fault must lie in, and its name.

        The hart is the row's target_core or, left blank, the one the run
        injects on (injection_core: the first the config allows). It must
        be a hart of the cluster. Its slice follows the program's CPU-to-hart
        map as the draw does. When the golden could not read that map
        (cpu_harts_unread) a drawn fault is refused, but an explicit row
        keeps its address, as on main: which slice is the hart's is not
        known, so the access must lie inside one whole slice, never across
        two."""
        from fim.campaigns.base_campaign import injection_core
        core = fault.target_core
        if core is None:
            try:
                core = injection_core(self._config, None)
            except ValueError as e:
                raise CampaignSetupError(str(e)) from e
        if not 0 <= int(core) < slices:
            raise CampaignSetupError(
                f"memory_per_core: target_core {core} is not a hart of the "
                f"cluster, whose target splits into {slices} slices "
                f"(target_core 0-{slices - 1})")
        if getattr(self._campaign, 'cpu_harts_unread', None):
            lo, width = self._slice_geometry(slices)
            index = min(max((address - lo) // width, 0), slices - 1)
            start = lo + index * width
            return start, start + width, (
                f"one slice of the target (slice {index}; the CPU-to-hart map "
                f"was not read, so target_core {core}'s own slice is not known)")
        lo, hi = self._core_slice(int(core), slices)
        return lo, hi, f"the slice of target_core {core}"

    def check_memory_fault(self, fault: FaultSpec, where: str) -> None:
        """Refuse a memory fault the backends would write outside its target.

        One rule for a drawn and a replayed fault: the memory_access_size
        bytes at the address lie inside the campaign's memory target and,
        with memory_per_core, inside the slice of the fault's target_core.
        Nothing is remapped: a replayed row runs at the address it names or
        not at all. An empty address is the random-DRAM fallback, legal only
        when the campaign opts into it (memory_random_fallback)."""
        if fault.target_type != 'memory':
            return
        self.validate_target(fault.index, 'memory', fault.target_name)
        if not fault.target_name:
            return                  # random-DRAM fallback: gem5 draws in its range
        address = int(fault.target_name, 0)
        access = memory_word_bytes(self._config)
        lo = getattr(self._campaign, '_memory_start', None)
        hi = getattr(self._campaign, '_memory_end', None)
        live = getattr(self._campaign, '_is_stack_live', None)
        if (lo is None or hi is None or self._plan.memory_random_fallback
                or (callable(live) and live()
                    and self._plan.injection_mode == 'breakpoint')):
            # No fixed bounds to hold it to: the live stack window is read
            # per injection, and the random fallback has none.
            return
        what = "the memory target"
        slices = self._memory_slice_count()
        if slices:
            lo, hi, what = self._fault_slice(fault, address, slices)
        if not (lo <= address and address + access <= hi):
            raise CampaignSetupError(
                f"{where}: the {access}-byte memory fault at 0x{address:x} "
                f"(bytes 0x{address:x}-0x{address + access - 1:x}) is outside "
                f"{what} [0x{lo:x}, 0x{hi:x}); a backend would write bytes the "
                f"campaign never named")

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
        if not 0 <= core < len(ids):
            raise CampaignSetupError(
                f"memory_per_core: target_core {core} is not a hart of cluster "
                f"{self._plan.target_cluster}, which has {len(ids)}")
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
            ensure_injections_field_limit()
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
            # A memory fault is the memory_access_size bytes at its address
            # on every backend, the width the draw uses (fault_draw_width).
            memory_bits = 8 * memory_word_bytes(self._config)
            self._check_cache_array(rows)
            faultlist = [FaultSpec.from_csv_row(r, memory_bits) for r in rows]
        except ValueError as e:
            raise CampaignSetupError(
                f"Invalid row in faultlist_csv {csv_path}: {e}"
            )

        self._place_by_instret(faultlist, csv_path)
        self._place_by_symbol(faultlist, csv_path)
        # Authoritative order is injection_id; the file may be unsorted.
        faultlist.sort(key=lambda fs: fs.index)
        # Each row is one injection: injection_id names its worker result,
        # its injection_NNNN directory and its row in injections.csv. Two
        # rows with one id would overwrite each other's run, so the replay
        # is refused, whatever sampling_with_replacement says (that rule
        # is about repeated faults, not repeated ids).
        counts = {}
        for fault in faultlist:
            counts[fault.index] = counts.get(fault.index, 0) + 1
        repeated = sorted(i for i, n in counts.items() if n > 1)
        if repeated:
            shown = ", ".join(f"injection_id {i + 1} ({counts[i]} rows)"
                              for i in repeated[:5])
            more = f" and {len(repeated) - 5} more" if len(repeated) > 5 else ""
            raise CampaignSetupError(
                f"faultlist_csv {csv_path} repeats {shown}{more}; every row needs "
                "its own injection_id. The CSV was not modified.")
        self._refuse_gdb_floats(faultlist, csv_path)
        # The same rule a drawn fault meets: an address only where the
        # campaign allows one, and every byte of the access inside the
        # target (and the target_core's slice). Checked before anything runs.
        for fault in faultlist:
            self.check_memory_fault(
                fault, f"faultlist_csv {csv_path} row injection_id={fault.index + 1}")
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

        self._check_hits(faultlist, csv_path)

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

    def _refuse_gdb_floats(self, faultlist: List[FaultSpec], csv_path: str) -> None:
        """A replayed row meets the refusal a drawn target meets
        (fim/utils/gdb_floats.py)."""
        from fim.utils.gdb_floats import GDB_BACKENDS, float_target_refusal
        if self._plan.simulator_backend not in GDB_BACKENDS:
            return
        arch = getattr(self._campaign, '_arch_name', None)
        refusal = float_target_refusal(
            arch if isinstance(arch, str) else self._plan.arch,
            sorted({f.target_name for f in faultlist if f.target_type == 'register'}))
        if refusal:
            raise CampaignSetupError(f"faultlist_csv {csv_path}: {refusal}")

    def _check_cache_array(self, rows: List[Dict[str, Any]]) -> None:
        """A row of a cache data campaign replayed by a check-bit campaign
        (or the reverse) would hit the same cell in the other array: gem5
        takes the array from the campaign, not from the row."""
        array = str(self._plan.fault_target or "").rpartition("_")[0]
        if array not in ("cache", "ecc_parity"):
            return
        for row in rows:
            theirs = str(row.get("target_type") or "").strip()
            if is_gem5_cache_row(row) and theirs.rpartition("_")[0] != array:
                raise ValueError(
                    f"faultlist row (injection_id={row.get('injection_id')}) is a "
                    f"{theirs} fault and this campaign injects "
                    f"{self._plan.fault_target}; replay it with fault: {theirs}")

    def _place_by_instret(self, faultlist: List[FaultSpec], csv_path: str) -> None:
        """A row with `instret` and no instruction_count (an RTL campaign's
        faultlist_qemu.csv) lands after that many instructions from the
        first one of fim_init: at the golden's fim_init_icount + instret,
        the same point of the same program on any backend that counts
        instructions. RTL counts cycles, so it refuses such a row."""
        placed = [f for f in faultlist if f.instruction_count is None and f.instret is not None]
        if not placed:
            return
        if self._plan.simulator_backend == "rtl":
            raise CampaignSetupError(
                f"faultlist_csv {csv_path}: injection_id {placed[0].index + 1} places its "
                "fault by instret, and the RTL backend places a fault by its clock cycle "
                "(instruction_count); replay the campaign's faultlist.csv instead")
        base = int(getattr(self._campaign, "fim_init_icount", 0) or 0)
        if base <= 0:
            raise CampaignSetupError(
                f"faultlist_csv {csv_path}: injection_id {placed[0].index + 1} places its "
                "fault by instret from fim_init, and the golden run has no fim_init_icount")
        for f in placed:
            f.instruction_count = base + int(f.instret)
        self._logger.info("faultlist_csv: %d row(s) placed by instret from fim_init "
                          "(fim_init_icount %d)", len(placed), base)

    def _symbol_offset(self) -> int:
        """The campaign's inject_at_offset as a number (0 when unstated)."""
        offset = self._plan.inject_at_offset
        if offset in (None, ''):
            return 0
        return offset if isinstance(offset, int) else int(str(offset), 0)

    def _place_by_symbol(self, faultlist: List[FaultSpec], csv_path: str) -> None:
        """A row with `inject_symbol` (and `inject_offset`) names its point
        by symbol: its instruction_count is the symbol's address in this
        campaign's ELF plus the offset, so one list runs the same point on
        two ELFs that link the program at other addresses (a QEMU template
        and an RTL one). A row whose symbol the ELF lacks, or whose
        instruction_count is given and is another address, is refused: the
        row would run somewhere else than it names."""
        named = [f for f in faultlist if getattr(f, 'inject_symbol', None)]
        if not named:
            return
        parser = getattr(self._campaign, 'elf_parser', None)
        if parser is None:
            raise CampaignSetupError(
                f"faultlist_csv {csv_path}: injection_id {named[0].index + 1} names its point by "
                f"inject_symbol {named[0].inject_symbol!r}, and the campaign has no ELF to "
                "resolve it in")
        problems = []
        for f in named:
            try:
                address = parser.get_symbol_address(f.inject_symbol)
            except Exception:
                problems.append(f"injection_id {f.index + 1}: inject_symbol "
                                f"{f.inject_symbol!r} is not in the ELF")
                continue
            address += int(f.inject_offset or 0)
            if f.instruction_count is not None and int(f.instruction_count) != address:
                problems.append(
                    f"injection_id {f.index + 1}: instruction_count 0x{int(f.instruction_count):x} "
                    f"is not {f.inject_symbol}"
                    f"{'+' + hex(f.inject_offset) if f.inject_offset else ''} (0x{address:x}) in "
                    "this ELF; leave instruction_count blank to place the row by its symbol")
                continue
            f.instruction_count = address
        if problems:
            raise CampaignSetupError(
                f"faultlist_csv {csv_path}: " + "; ".join(problems[:5])
                + (f"; and {len(problems) - 5} more" if len(problems) > 5 else ""))
        self._logger.info("faultlist_csv: %d row(s) placed by inject_symbol in %s",
                          len(named), getattr(self._campaign, 'elf_path', 'the ELF'))

    def _check_hits(self, faultlist: List[FaultSpec], csv_path: str) -> None:
        """In breakpoint mode a replayed row is pinned: its hit_instance K
        must be one of the golden's hits of its point (window_hits), since
        a K the run does not reach is never redrawn (an infrastructure
        failure on every backend). A golden that counted no hits (no
        histogram) is not checked."""
        if self._plan.injection_mode != 'breakpoint':
            return
        hits = getattr(self._campaign, 'window_hits', None) or {}
        if not hits:
            return
        problems = []
        for f in faultlist:
            pc = f.instruction_count
            n = hits.get(int(pc), 0) if pc is not None else 0
            if not 0 <= int(f.hit_instance or 0) < n:
                problems.append(f"injection_id {f.index + 1}: hit_instance {f.hit_instance} of "
                                f"0x{int(pc or 0):x}, which the golden reaches {n} time"
                                f"{'s' if n != 1 else ''} in the window")
        if problems:
            raise CampaignSetupError(
                f"faultlist_csv {csv_path}: " + "; ".join(problems[:5])
                + (f"; and {len(problems) - 5} more" if len(problems) > 5 else "")
                + ". A replayed row is never redrawn.")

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
