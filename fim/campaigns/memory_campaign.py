# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Memory fault injection campaign.

This module implements fault injection into RAM locations. MemoryCampaign
extends BaseCampaign to test software resilience against memory bit-flips
from radiation-induced Single Event Upsets (SEUs).
"""

import json
import os
from typing import List, Optional, Tuple

from fim.campaigns.base_campaign import BaseCampaign, CampaignExecutionError, CampaignSetupError
from fim.core.fault_models import FaultModel, FaultWidthError, check_fault_bits, memory_fault_width
from fim.core.gdb_controller import GDBError
from fim.core.simulator_manifest import core_in_range
from fim.utils.elf_parser import ELFParser, ELFParserError, ELFSectionNotFoundError, ELFSymbolNotFoundError, demangle_rust_symbol


# Valid memory access sizes in bytes
from fim.utils.config import DEFAULT_MEMORY_ACCESS_SIZE, VALID_MEMORY_SIZES

# Sentinel section name for SOFIA-style runtime stack-window injection. Unlike
# ".stack" (which resolves to the full static linker reservation
# [__stack_bottom, __stack_top] at setup time), ".stack-live" resolves LAZILY at
# each breakpoint stop: the lower bound is the live stack pointer read via GDB,
# the upper bound is __stack_top. This bounds injection to the live frame
# instead of the mostly-dead reservation.
STACK_LIVE_SECTION = ".stack-live"


def fold_into_live_stack(sp: int, stack_top: int, asize: int, placeholder,
                         randint) -> int:
    """The address of a breakpoint-mode .stack-live fault: the row's
    pre-drawn placeholder folded into the live window [sp, stack_top), on an
    access-size boundary. Shared by every backend that reads sp at the stop
    (QEMU through gdb, OVP through its driver).
    ValueError, with the reason, when the live sp bounds no window.

    The slot comes from the faultlist's placeholder, NOT from a fresh PRNG
    draw: in the fleet path every injection runs in its own subprocess
    seeded identically, so a fresh draw here returns the SAME slot for every
    injection (proven: 200/200 collapsed to one address). The placeholder
    (drawn over the full reservation by the per-row faultlist) is unique per
    injection and seed-reproducible. `randint(lo, hi)` is only used for a
    placeholder that is not an address."""
    if sp <= 0 or sp >= stack_top:
        raise ValueError(
            f"Live sp=0x{sp:x} is outside the stack reservation "
            f"(__stack_top=0x{stack_top:x}); cannot bound a "
            f"{STACK_LIVE_SECTION} window. The breakpoint may have fired "
            "before the stack frame was established."
        )
    window_size = stack_top - sp
    if window_size < asize:
        raise ValueError(
            f"Live stack window [0x{sp:x}, 0x{stack_top:x}) is "
            f"{window_size} bytes, smaller than memory_access_size "
            f"{asize}; nothing to inject."
        )
    aligned_start = (sp + asize - 1) // asize * asize
    aligned_end = stack_top // asize * asize
    num_positions = (aligned_end - aligned_start) // asize
    if num_positions <= 0:
        return sp
    try:
        value = int(str(placeholder), 0)
    except (TypeError, ValueError):
        value = randint(0, num_positions - 1)
    slot = (value // asize) % num_positions
    return aligned_start + slot * asize


# The hfim-sim-gem5 release whose injection scripts take --fault-size, the
# bytes a memory fault reads and writes. An older package writes 8 bytes
# at the address (1 with the random-DRAM fallback) whatever
# memory_access_size says.
FAULT_SIZE_SINCE = "23.4.0"


class MemoryCampaign(BaseCampaign):
    """
    Fault injection campaign targeting memory locations.

    This campaign injects faults into RAM locations, typically targeting
    data sections (.data, .bss) where benchmark variables reside. Memory
    addresses and access size are configurable via the campaign YAML.

    Configuration:
        memory_start: Start address of target memory range. Can be:
                      - Integer: 2147483648
                      - Hex string: "0x80000000"
                      - ELF section name: ".bss", ".data", ".text", ".rodata"
                        When a section name is used, the address is resolved
                        from the ELF at campaign setup time.
        memory_end:   End address of target memory range (same formats as
                      memory_start). When a section name is used for both
                      start and end, the same section's end address is used.
        memory_access_size: The width of a memory fault in bytes (1, 2, 4,
            or 8; default: 1). The drawn address is aligned to it, the bits
            are drawn below 8 * memory_access_size, and every backend reads
            and writes exactly these bytes.

    Example:
        >>> campaign = MemoryCampaign("config.yaml")
        >>> results = campaign.run()
        >>> for result in results:
        ...     print(f"Injected at {result.target_name}: {result.outcome}")
    """

    def __init__(self, config_path: str, options=None):
        """
        Initialize memory fault injection campaign.

        Args:
            config_path: Path to YAML configuration file.

        Raises:
            CampaignSetupError: If configuration is invalid.
        """
        super().__init__(config_path, options)

        # Validate access size early (no ELF needed)
        self._memory_access_size = self._validate_memory_access_size()

        # Memory range may contain section names, resolved lazily in setup()
        self._memory_start: Optional[int] = None
        self._memory_end: Optional[int] = None
        # __stack_top for .stack-live; set in setup(), used per-injection to
        # bound the live window [sp, __stack_top].
        self._stack_top: Optional[int] = None
        # [bottom, top) every hart shares, as the campaign declares it (QEMU,
        # several harts); each stop's sp is checked against it.
        self._shared_stack: Optional[Tuple[int, int]] = None

    def setup(self) -> None:
        """
        Set up campaign infrastructure, resolving section names to addresses.

        Overrides BaseCampaign.setup() to resolve ELF section names in
        memory_start / memory_end before the campaign starts running.
        """
        super().setup()

        # memory_random_fallback=true skips the
        # range resolution because the C++ side picks the address from
        # gem5's full DRAM range, not a Python-bounded window.
        if self.fault_plan.memory_random_fallback:
            self._memory_start = 0
            self._memory_end = 0
            self.logger.info(
                "Memory range: random-DRAM fallback enabled "
                "(memory_random_fallback=true) - C++ picks address per injection"
            )
            return

        # .stack-live: bound injection to the live stack window instead of the
        # full static reservation. Two paths, by injection_mode:
        #   - breakpoint mode (benchmarks with a serial feeder): the live SP is
        #     read from GDB per injection in _post_breakpoint_retarget(). Only
        #     __stack_top is known statically here.
        #   - icount/timer mode (normal non-feeder benchmarks): there is no
        #     breakpoint stop, so use SOFIA's method -- the SP envelope
        #     [stack_sp_min, stack_sp_initial] captured during the golden run
        #     (run_golden.py measures them with sp probes). Static bounds
        #     for the whole campaign, no per-injection read.
        if self._is_stack_live():
            stack_low, stack_size = self.elf_parser.get_stack_region()
            self._stack_top = stack_low + stack_size
            self._check_shared_reservation(stack_low, self._stack_top)

            if self.fault_plan.injection_mode == 'breakpoint':
                # Placeholder = full reservation; narrowed live per injection.
                self._memory_start = stack_low
                self._memory_end = self._stack_top
                self.logger.info(
                    f"Target memory range: {STACK_LIVE_SECTION} (breakpoint) -- "
                    f"__stack_top=0x{self._stack_top:x}; lower bound resolved "
                    "per injection from live SP at the breakpoint"
                )
                return

            # icount/timer: read the golden SP envelope.
            sp_min, sp_initial = self._load_golden_sp_envelope()
            self._memory_start = sp_min
            self._memory_end = sp_initial
            self.logger.info(
                f"Target memory range: {STACK_LIVE_SECTION} (golden envelope) -- "
                f"[0x{sp_min:x}, 0x{sp_initial:x}) ({sp_initial - sp_min} bytes, "
                "SOFIA-style sp_min..sp_initial from the golden run)"
            )
            return

        # Resolve memory range now that elf_parser is available
        self._memory_start, self._memory_end = self._validate_memory_range()

        memory_range_size = self._memory_end - self._memory_start
        self.logger.info(
            f"Target memory range: 0x{self._memory_start:x} - 0x{self._memory_end:x} "
            f"({memory_range_size} bytes, access size: {self._memory_access_size})"
        )

    def _check_simulator(self, simulator) -> None:
        """Refuse a gem5 memory campaign on a package whose injection
        scripts do not take --fault-size: gem5 would not write the
        memory_access_size bytes the fault list drew. Explicit gem5 paths
        name no version and are not checked."""
        super()._check_simulator(simulator)
        if simulator is None or simulator.name != "hfim-sim-gem5":
            return
        if not core_in_range(f">={FAULT_SIZE_SINCE}", simulator.version):
            raise CampaignExecutionError(
                f"a gem5 memory campaign needs hfim-sim-gem5 {FAULT_SIZE_SINCE} "
                f"or newer (installed: {simulator.version}), which writes "
                f"exactly the memory_access_size bytes of a fault; name a newer "
                f"one in `simulator:` (hfim.yaml, or the campaign that states "
                f"its own), then run `hfim setup`")

    def _resolve_addr(self, value, field_name: str) -> int:
        """
        Resolve a memory address value to an integer.

        Accepts integers, hex strings ("0x..."), and ELF section names
        (".bss", ".data", ".text", etc.).  Section names are resolved to
        the section's start address; to get the end use
        start_addr + section_size.

        Args:
            value: The raw config value (int, hex string, or section name).
            field_name: Config key name, used in error messages.

        Returns:
            Resolved address as an integer.

        Raises:
            CampaignSetupError: If value is invalid or section not found.
        """
        if isinstance(value, str) and value.startswith('.'):
            # ELF section name: requires elf_parser (available after super().setup())
            if self.elf_parser is None:
                raise CampaignSetupError(
                    f"{field_name} is a section name '{value}' but ELF parser "
                    "is not available. Ensure the ELF file exists and is valid."
                )
            try:
                # Use safe variant: raises clearly for zero-address sections
                # like .rela.dyn that are not mapped into process memory
                section_addr, _ = self.elf_parser.get_section_info_safe(value)
                self.logger.info(
                    f"Resolved {field_name} '{value}' to 0x{section_addr:x}"
                )
                return section_addr
            except ELFSectionNotFoundError:
                available = list(self.elf_parser.get_all_sections().keys())
                raise CampaignSetupError(
                    f"{field_name} section '{value}' not found in ELF. "
                    f"Available sections: {available}"
                )
            except ELFParserError as e:
                raise CampaignSetupError(
                    f"Failed to resolve {field_name} section '{value}': {e}"
                )

        # Hex string or integer
        try:
            if isinstance(value, str):
                return int(value, 0)
            return int(value)
        except (ValueError, TypeError) as e:
            raise CampaignSetupError(
                f"Invalid {field_name} value: {value!r}. "
                "Expected an integer, hex string (0x...), or section name (.bss etc). "
                f"Error: {e}"
            )

    def _resolve_section_end(self, value, field_name: str) -> int:
        """
        Resolve memory_end when it is a section name.

        When memory_end is a section name, the end address is
        section_start + section_size (i.e., one-past-the-end).

        Args:
            value: The raw config value.
            field_name: Config key name for error messages.

        Returns:
            Resolved end address as an integer.
        """
        if isinstance(value, str) and value.startswith('.'):
            if self.elf_parser is None:
                raise CampaignSetupError(
                    f"{field_name} is a section name '{value}' but ELF parser "
                    "is not available."
                )
            try:
                # Use safe variant to catch zero-address relocation sections
                section_addr, section_size = self.elf_parser.get_section_info_safe(value)
                end_addr = section_addr + section_size
                self.logger.info(
                    f"Resolved {field_name} '{value}' to 0x{end_addr:x} "
                    f"(section end: 0x{section_addr:x} + {section_size} bytes)"
                )
                return end_addr
            except ELFSectionNotFoundError:
                available = list(self.elf_parser.get_all_sections().keys())
                raise CampaignSetupError(
                    f"{field_name} section '{value}' not found in ELF. "
                    f"Available sections: {available}"
                )
            except ELFParserError as e:
                raise CampaignSetupError(
                    f"Failed to resolve {field_name} section '{value}': {e}"
                )

        return self._resolve_addr(value, field_name)

    def _validate_memory_range(self) -> Tuple[int, int]:
        """
        Validate and extract memory range from config.

        Resolves section names to addresses via the ELF parser.
        Must be called after setup() so that elf_parser is available.

        Returns:
            Tuple of (memory_start, memory_end) as integers.

        Raises:
            CampaignSetupError: If memory range is invalid or not configured.
        """
        # target_variable: name a data symbol and inject into exactly its
        # storage [st_value, st_value+st_size). Size comes straight from the
        # ELF symbol table (no DWARF, no -g, correct for arrays), matching
        # SOFIA's `variable` fault type. Takes precedence over the explicit
        # memory_start/memory_end range when present.
        target_variable = self.fault_plan.target_variable
        if target_variable is not None:
            return self._resolve_variable_range(target_variable)

        memory_start = self.fault_plan.memory_start
        memory_end = self.fault_plan.memory_end

        if memory_start is None:
            raise CampaignSetupError(
                "No memory start address configured. Add 'memory_start' to config."
            )

        if memory_end is None:
            raise CampaignSetupError(
                "No memory end address configured. Add 'memory_end' to config."
            )

        start_addr = self._resolve_addr(memory_start, 'memory_start')
        end_addr = self._resolve_section_end(memory_end, 'memory_end')

        # Validate range
        if start_addr < 0:
            raise CampaignSetupError(
                f"memory_start must be >= 0, got {start_addr}"
            )

        if end_addr <= start_addr:
            raise CampaignSetupError(
                f"memory_end ({end_addr:#x}) must be > memory_start ({start_addr:#x})"
            )

        # Check minimum range size (at least one access)
        min_size = self._memory_access_size
        if end_addr - start_addr < min_size:
            raise CampaignSetupError(
                f"Memory range too small: {end_addr - start_addr} bytes "
                f"(need at least {min_size} bytes for access size)"
            )

        return (start_addr, end_addr)

    def _resolve_variable_range(self, name: str) -> Tuple[int, int]:
        """
        Resolve a data-symbol name to its storage range [addr, addr+size).

        Size is read from the ELF symbol table (st_size), so no DWARF / -g is
        required and arrays report their full extent. A code symbol (function/
        label) is rejected: WHAT=memory injection needs a data site.

        Args:
            name: Data variable symbol name (e.g. 'target_position').

        Returns:
            Tuple of (start_addr, end_addr) as integers.

        Raises:
            CampaignSetupError: If the symbol is missing, is not a data
                symbol, or has zero size.
        """
        if self.elf_parser is None:
            raise CampaignSetupError(
                f"target_symbol '{name}' needs the ELF parser, which is not "
                "available. Ensure the ELF file exists and is valid."
            )

        try:
            addr, size, is_data = self.elf_parser.get_object_symbol(name)
        except ELFSymbolNotFoundError:
            raise CampaignSetupError(
                f"target_symbol '{name}' not found in ELF symbol table. "
                "It must be a global or static (file-scope or function-static) "
                "variable; stack locals have no fixed address."
            )
        except ELFParserError as e:
            raise CampaignSetupError(
                f"Failed to resolve target_symbol '{name}': {e}"
            )

        if not is_data:
            raise CampaignSetupError(
                f"target_symbol '{name}' is a code symbol (function/label), "
                "not a data variable. Memory injection needs a data site. "
                "Use injection_mode: breakpoint with inject_at_symbol to target "
                "a code address."
            )

        if size <= 0:
            raise CampaignSetupError(
                f"target_symbol '{name}' has zero size in the ELF symbol "
                "table; cannot bound an injection range. Give an explicit "
                "memory_start/memory_end instead."
            )

        self.logger.info(
            f"Resolved target_symbol '{name}' to "
            f"0x{addr:x} - 0x{addr + size:x} ({size} bytes)"
        )
        return (addr, addr + size)

    def _validate_memory_access_size(self) -> int:
        """
        Validate and extract memory access size from config.

        Returns:
            Memory access size in bytes (1, 2, 4, or 8).

        Raises:
            CampaignSetupError: If access size is invalid.
        """
        access_size = self.fault_plan.memory_access_size

        if not isinstance(access_size, int):
            raise CampaignSetupError(
                f"memory_access_size must be an integer, got {type(access_size).__name__}"
            )

        if access_size not in VALID_MEMORY_SIZES:
            raise CampaignSetupError(
                f"Invalid memory_access_size: {access_size}. "
                f"Must be one of {sorted(VALID_MEMORY_SIZES)}"
            )

        return access_size

    def _select_injection_target(self) -> Tuple[str, str]:
        """
        Select a random memory address within configured range.

        Uses the campaign's PRNG to select an address, ensuring reproducibility
        with the same seed. Address is aligned to memory_access_size.

        When memory_random_fallback=true is set
        in the campaign, return an empty target_name. The C++ side then
        falls through to the random-DRAM branch in
        fim_controller.cc:583+ and picks an address from the full
        SimObject DRAM range. Useful for "anywhere-in-DRAM"
        cosmic-ray-style coverage where the user does not want to
        pin injection to a Python-resolved address.

        Returns:
            Tuple of ("memory", hex_address_string).
            Example: ("memory", "0x80001000").
            With memory_random_fallback=true: ("memory", "").
        """
        if self.fault_plan.memory_random_fallback:
            return ("memory", "")

        address = self._draw_aligned_address(self._memory_start, self._memory_end)
        # Return as hex string for readability
        hex_address = f"0x{address:x}"
        return ("memory", hex_address)

    def _draw_aligned_address(self, start: int, end: int) -> int:
        """
        Draw a PRNG address in [start, end), aligned to memory_access_size.

        Shared by the static-window draw (_select_injection_target) and the
        live SP-window re-draw (_post_breakpoint_retarget) so both honour the
        same alignment rule and consume the PRNG identically.
        """
        aligned_start = (start + self._memory_access_size - 1) // self._memory_access_size * self._memory_access_size
        aligned_end = end // self._memory_access_size * self._memory_access_size
        num_positions = (aligned_end - aligned_start) // self._memory_access_size

        if num_positions <= 0:
            # Fallback: use unaligned random address
            self.logger.warning("Memory range too small for aligned access, using unaligned")
            return self.prng.randint(start, end - self._memory_access_size)
        position = self.prng.randint(0, num_positions - 1)
        return aligned_start + (position * self._memory_access_size)

    def _is_stack_live(self) -> bool:
        """True iff this campaign targets the runtime stack window (.stack-live)."""
        return (
            self.fault_plan.section == STACK_LIVE_SECTION
            or self.fault_plan.memory_start == STACK_LIVE_SECTION
        )

    def _check_shared_reservation(self, low: int, top: int) -> None:
        """The declared stack_live_shared_reservation (QEMU, several harts) is
        the ELF's one stack region [low, top), as the OVP backend checks it:
        its symbols name exactly that region, and no second recognised pair
        nor .stack section makes it ambiguous."""
        decl = self.fault_plan.stack_live_shared_reservation
        if (not decl or self.fault_plan.num_cores <= 1
                or self.fault_plan.simulator_backend != "qemu"):
            return
        parser, elf = self.elf_parser, self.elf_path
        for name in (decl["bottom"], decl["top"]):
            if not parser.has_symbol(name):
                raise CampaignSetupError(
                    f"stack_live_shared_reservation names {name!r}, which {elf} does not have.")
        stated = tuple(parser.get_symbol_address(decl[k]) for k in ("bottom", "top"))
        pairs = {(parser.get_symbol_address(lo), parser.get_symbol_address(hi))
                 for lo, hi in parser._STACK_SYMBOL_PAIRS
                 if parser.has_symbol(lo) and parser.has_symbol(hi)}
        if stated != (low, top) or len(pairs | {(low, top)}) != 1:
            raise CampaignSetupError(
                f"stack_live_shared_reservation [{decl['bottom']} 0x{stated[0]:x}, {decl['top']} "
                f"0x{stated[1]:x}) is not the one stack region of {elf} "
                f"([0x{low:x}, 0x{top:x})"
                + (f", among {len(pairs)} recognised pairs" if len(pairs) > 1 else "") + ").")
        self._shared_stack = (low, top)

    def _load_golden_sp_envelope(self) -> Tuple[int, int]:
        """
        Read [stack_sp_min, stack_sp_initial] of the Golden's program.

        This is the non-feeder (icount/timer) path for .stack-live: SOFIA's
        method, where the live stack window is captured once for the Golden
        rather than read live at a breakpoint. The sp probe pass publishes
        it as the Golden's Envelope (envelopes/<key>/envelope.json, bound in
        run_context.envelope_dir); a Golden of core 1.18.0 or older, or an
        OVP Golden, carries it in its trace.json instead.

        Raises CampaignSetupError if neither has it (e.g. golden predates
        this field, or no sp samples / no stack symbols).
        """
        benchmark = self.fault_plan.benchmark
        golden_dir = self._golden_dir()
        trace_path = os.path.join(golden_dir, "trace.json")
        envelope_dir = self.run_context.envelope_dir
        if envelope_dir and os.path.isfile(os.path.join(envelope_dir, "envelope.json")):
            trace_path = os.path.join(envelope_dir, "envelope.json")

        if not os.path.isfile(trace_path):
            raise CampaignSetupError(
                f"section: {STACK_LIVE_SECTION} in icount/timer mode needs the "
                f"golden SP envelope, but trace.json not found at {trace_path}. "
                f"Run the golden run first."
            )

        try:
            with open(trace_path, 'r') as f:
                trace_data = json.load(f)
        except (OSError, ValueError) as e:
            raise CampaignSetupError(
                f"Failed to read the golden SP envelope at {trace_path}: {e}"
            )

        sp_min = trace_data.get('stack_sp_min')
        sp_initial = trace_data.get('stack_sp_initial')
        # OVP steps every instruction, so its minimum is exact without probes.
        # RTL reads sp through the register file at every cycle from
        # fim_init (rtl_simulator.STACK_SP_METHOD): exact as well.
        exact = ('sp-write-probes', 'rtl-x2-every-cycle')
        if (sp_min is not None and self.fault_plan.simulator_backend != 'ovp'
                and trace_data.get('stack_sp_method') not in exact):
            raise CampaignSetupError(
                f"stack_sp_min in {trace_path} was not captured by exact sp "
                "probes (a trace-sampled minimum covers only a few frames). "
                "`hfim run` measures the Golden's Envelope with the probes for "
                "this campaign; by hand, `hfim golden <benchmark> --config "
                "<campaign> --sp-envelope`."
            )
        if sp_min is None or sp_initial is None:
            raise CampaignSetupError(
                f"section: {STACK_LIVE_SECTION} needs stack_sp_min/"
                f"stack_sp_initial in {trace_path}, but they are absent or null. "
                "`hfim run` measures the Golden's Envelope with the sp probes for "
                "this campaign; by hand, pass --sp-envelope to `hfim golden`, or "
                "use breakpoint mode (live SP read)."
            )
        if sp_initial - sp_min < self._memory_access_size:
            raise CampaignSetupError(
                f"Golden SP window [0x{sp_min:x}, 0x{sp_initial:x}) is smaller "
                f"than memory_access_size {self._memory_access_size}; nothing to "
                "inject."
            )
        return (sp_min, sp_initial)

    def _post_breakpoint_retarget(self, target_type: str, target_name: str) -> Optional[Tuple[str, str]]:
        """
        Re-resolve the injection target once execution is stopped at the
        breakpoint, where backend state (e.g. the live stack pointer) exists.

        Returns a new (target_type, target_name) to override the pre-breakpoint
        draw, or None to keep the original. Called by BaseCampaign after the
        breakpoint is hit and before inject_fault, with self.gdb stopped at the
        injection PC. Default base behaviour is a no-op; only .stack-live needs
        this hook.

        For .stack-live: read the target hart's sp from GDB (the live frame top) and re-draw the
        address inside [sp, __stack_top]. The pre-breakpoint draw used the full
        reservation as a placeholder; this narrows it to the bytes that are
        actually live at the injection instant -- SOFIA's [SP_Min, SP_Initial]
        model (FI_original.sh:140-157), but read live instead of from a golden
        SP log.
        """
        if not self._is_stack_live():
            return None
        # Only the breakpoint draw is a placeholder. icount/timer mode already
        # drew inside the golden SP envelope, and a faultlist replay carries
        # the address that was actually injected; re-folding either one moved
        # the fault (108 of 124 sp values relocated a replayed address).
        if self.fault_plan.injection_mode != 'breakpoint':
            return None
        if self.fault_plan.faultlist_csv:
            return None

        if self.gdb is None or not self.gdb.is_connected():
            raise CampaignExecutionError(
                f"{STACK_LIVE_SECTION} needs a live GDB at the breakpoint to "
                "read sp, but GDB is not connected."
            )

        try:
            # sp is the hart's own: with several harts GDB stops on the one
            # that reached the breakpoint, and the fault belongs to
            # target_core (no-op with one core).
            self._select_target_hart()
            sp = self.gdb.read_register("sp")
        except GDBError as e:
            raise CampaignExecutionError(
                f"Failed to read sp for {STACK_LIVE_SECTION} window: {e}"
            )

        stack_top = self._stack_top
        shared = self._shared_stack
        if shared is not None and not shared[0] <= sp < shared[1]:
            raise CampaignExecutionError(
                f"infrastructure failure: the target hart's sp 0x{sp:x} is outside the "
                f"declared shared reservation [0x{shared[0]:x}, 0x{shared[1]:x}) (a private "
                f"stack, or a hart that has not set its stack up); nothing was injected")
        try:
            address = fold_into_live_stack(sp, stack_top, self._memory_access_size,
                                           target_name, self.prng.randint)
        except ValueError as e:
            raise CampaignExecutionError(str(e))

        # Narrow the live bounds so any downstream readers (logs, results) see
        # the window that was actually sampled.
        self._memory_start = sp
        self._memory_end = stack_top

        self.logger.info(
            f"{STACK_LIVE_SECTION}: live window [0x{sp:x}, 0x{stack_top:x}) "
            f"({stack_top - sp} bytes) -> injecting at 0x{address:x}"
        )
        return ("memory", f"0x{address:x}")

    def inject_fault(
        self, target: str, fault_model: FaultModel, bit_position: Optional[int] = None,
        bit_positions: Optional[List[int]] = None,
    ) -> Tuple[int, int, int]:
        """
        Inject fault into specified memory address.

        Reads the current memory value, applies the fault model, and writes
        the faulty value back to memory.

        Args:
            target: Memory address as hex string (e.g., "0x80001000").
            fault_model: Fault model to apply (SingleBitFlip, StuckAt, etc.).
            bit_position: Optional pre-specified bit position. If None, the
                         fault model selects one randomly.

        Returns:
            Tuple of (original_value, faulty_value, bit_position).

        Raises:
            CampaignExecutionError: If memory read/write fails, or the bits
                are not one fault of the access (a bit outside its
                memory_access_size bytes, or one named twice, which a
                bit-by-bit flip would cancel).
        """
        # The fault is the memory_access_size bytes at the address: every
        # bit inside them, each once (fault_models.check_fault_bits). The
        # faultlist draws and loads only such bits; a caller that hands
        # others gets an error, never a truncated or cancelled flip.
        access_bits = self._memory_access_size * 8
        if bit_position is not None or bit_positions:
            try:
                check_fault_bits(bit_positions or [bit_position], access_bits,
                                 memory_fault_width(self._memory_access_size))
            except FaultWidthError as e:
                raise CampaignExecutionError(
                    f"Memory fault at {target} not injected (infrastructure failure): {e}")
        try:
            # On a multicore campaign, scope memory access to
            # target_core's context before reading/writing (no-op
            # single-core). Memory is shared, but selecting the hart
            # keeps the MMU/address translation view consistent with
            # the core whose timeline triggered the injection.
            self._select_target_hart()

            # Parse target address
            address = int(target, 0)
            self.logger.debug(f"Injecting fault at address: {target}")

            # Read original memory value
            self.logger.debug(f"Reading {self._memory_access_size} bytes from {target}")
            memory_bytes = self.gdb.read_memory(address, self._memory_access_size)

            # Convert bytes to integer (little-endian, matching RISC-V)
            original_value = int.from_bytes(memory_bytes, byteorder='little')
            self.logger.debug(f"Memory at {target} = 0x{original_value:0{self._memory_access_size*2}x}")

            # Apply fault model (use pre-specified bit_position if provided).
            # A bit the model draws itself comes from the bits the faultlist
            # draws from (fault_draw_width): the access, narrowed by a
            # stated bit_width. A named bit may be anywhere in the access.
            bit_width = access_bits
            if bit_position is None and not bit_positions:
                from fim.campaigns.faultlist_builder import fault_draw_width
                bit_width = fault_draw_width(self.fault_plan, 'memory',
                                             self._memory_access_size)
            faulty_value = original_value
            applied_first = None
            # Multi-bit: every drawn bit lands in the one read-modify-write.
            for pos in (bit_positions or [bit_position]):
                faulty_value, applied = fault_model.inject(
                    faulty_value, bit_width=bit_width, bit_position=pos
                )
                if applied_first is None:
                    applied_first = applied
            bit_position = applied_first
            self.logger.debug(
                f"Fault: 0x{original_value:0{self._memory_access_size*2}x} -> "
                f"0x{faulty_value:0{self._memory_access_size*2}x} (bit {bit_position})"
            )

            # Write faulty value to memory
            self.gdb.write_memory(address, faulty_value, self._memory_access_size)
            self.logger.debug(f"Wrote faulty value to {target}")

            # Verify write (optional sanity check)
            if self.fault_plan.verify_injection:
                readback_bytes = self.gdb.read_memory(address, self._memory_access_size)
                readback_value = int.from_bytes(readback_bytes, byteorder='little')
                if readback_value != faulty_value:
                    raise CampaignExecutionError(
                        f"Injection verification failed at {target} (infrastructure failure): "
                        f"expected 0x{faulty_value:0{self._memory_access_size*2}x}, "
                        f"got 0x{readback_value:0{self._memory_access_size*2}x}. "
                        f"Fault was never written to hardware."
                    )

            return (original_value, faulty_value, bit_position)

        except (ValueError, TypeError) as e:
            raise CampaignExecutionError(
                f"Invalid memory address format: {target}. {e}"
            )
        except GDBError as e:
            raise CampaignExecutionError(
                f"Failed to inject fault into memory at {target}: {e}"
            )
        except Exception as e:
            raise CampaignExecutionError(
                f"Unexpected error during fault injection: {e}"
            )
