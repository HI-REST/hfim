# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""What an OVP campaign may ask for, checked before any work starts.

The OVP backend runs one RV64 bare-metal hart and replays explicit
faults: integer registers x1..x31, FP registers f0..f31 and pc, memory
words and machine-mode CSRs, with the QEMU fault models. Everything else is refused here with an
error that says what to change, instead of running something the
campaign did not ask for.

check_config() runs from validate_config, on the campaign alone.
check_replay() runs on the loaded replay rows, before the first injection.
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List

BACKEND = "ovp"
ARCH = "riscv64"
REGISTER_WIDTH = 64
FAULT_MODELS = frozenset({"single_bit_flip", "bit_flip", "stuck_at_0", "stuck_at_1"})
FLIP_MODELS = frozenset({"single_bit_flip", "bit_flip"})
TARGETS = frozenset({"register", "memory", "csr"})
WORD_SIZES = frozenset({1, 2, 4, 8})
INT_REGISTERS = frozenset(f"x{i}" for i in range(1, 32))
FP_REGISTERS = frozenset(f"f{i}" for i in range(0, 32))
REGISTERS = INT_REGISTERS | FP_REGISTERS | {"pc"}
# Register classes a package declares in its manifest (`register_classes`);
# a package without the key (0.1.0, 0.2.0) carries integer registers only.
REGISTER_CLASSES = ("int", "fp", "pc", "csr")
# The CSRs the backend injects into, by the names the model lists. Counters,
# satp, PMP and supervisor/user CSRs are not targets.
CSRS = ("mscratch", "mepc", "mtvec", "mcause", "mtval", "mstatus", "fcsr", "frm", "fflags")
DEFAULT_REGISTER_CLASSES = ("int",)
# Harts of one processor this core drives.
MAX_HARTS = 4


def register_class(canon: str) -> str:
    if canon == "pc":
        return "pc"
    return "fp" if canon in FP_REGISTERS else "int"


class PlanRefused(ValueError):
    """The campaign asks the OVP backend for something it does not do."""


def _given(value: Any) -> bool:
    return value not in (None, "", [], {}, False)


def check_config(config: Dict[str, Any]) -> None:
    """Refuse, with one message per problem, every campaign setting the OVP
    backend cannot honour."""
    from fim.core.ovp_view import ovp_view
    v = ovp_view(config)
    problems: List[str] = []

    if not _given(v.simulator):
        problems.append(
            "simulator: an OVP campaign names its simulator package (simulator: "
            "hfim-sim-ovp@<version>); without one the run would be identified as a "
            "QEMU binary. Install it with `hfim sim install hfim-sim-ovp`.")

    if (v.fault_target not in (None, *TARGETS)) or any(t not in TARGETS for t in v.target_types):
        problems.append(
            f"fault_target/target_types: the OVP backend injects register and memory "
            f"faults (got fault_target={v.fault_target!r}, target_types="
            f"{list(v.target_types)!r}). Caches, TLB and micro-architectural targets "
            f"are not modelled.")

    model = v.fault_model.lower()
    if model not in FAULT_MODELS:
        problems.append(
            f"fault_model: {model!r} is not supported on OVP (single_bit_flip, "
            f"stuck_at_0, stuck_at_1).")

    memory = "memory" in v.target_types or v.fault_target == "memory"

    if ("csr" in v.target_types or v.fault_target == "csr") and not _given(v.faultlist_csv):
        problems.append("target_types: csr is replayed from an explicit faultlist "
                        "(faultlist_csv); there is no draw over CSRs.")
    if ("csr" in v.target_types or v.fault_target == "csr") and v.fault_persistence == "permanent":
        problems.append("fault_persistence: permanent is not supported on a CSR.")

    inverted = v.ovp_permanent_model == "inverted_cell"
    if inverted and (v.fault_persistence != "permanent" or model not in FLIP_MODELS):
        problems.append(
            f"ovp_permanent_model: inverted_cell is a permanent bit flip (fault_persistence: "
            f"permanent, fault_model: single_bit_flip); got {v.fault_persistence} {model}.")
    if v.fault_persistence == "permanent" and model not in ("stuck_at_0", "stuck_at_1") \
            and not inverted:
        problems.append(
            f"fault_persistence: permanent with {model} is not supported on OVP: a permanent "
            f"fault there is a stuck-at (stuck_at_0, stuck_at_1), re-applied after every "
            f"program write; a permanent bit flip has no agreed meaning across backends "
            f"The OVP-native inverted cell (each program "
            f"write V stored as V XOR mask) is opted into with ovp_permanent_model: "
            f"inverted_cell.")

    if memory:
        if v.memory_access_size not in WORD_SIZES:
            problems.append(f"memory_access_size: {v.memory_access_size} must be 1, 2, 4 or 8.")
        if _given(v.memory_random_fallback):
            problems.append("memory_random_fallback: a gem5 DRAM draw; not on OVP.")
        # memory_per_core is the shared builder's (QEMU's): the drawn address
        # moved into the drawn hart's slice, by the program's CPU-to-hart map
        # the golden records (cpu_harts) or CPU i = target_core i; the common
        # validate_config needs num_cores > 1 and a memory target.

    # bit_width bounds the random bit draw, as on QEMU, and has QEMU's
    # values (the common validate_config rule, VALID_BIT_WIDTHS); the shared
    # FaultlistBuilder applies it. A replay row
    # names its own bit.

    harts = v.num_cores if isinstance(v.num_cores, int) else 1
    if harts > MAX_HARTS:
        problems.append(f"num_cores: {harts} harts; the OVP backend drives up to {MAX_HARTS}.")
    if harts > 1:
        # Several harts: register and memory faults at a (pc, K) counted
        # over every hart or at a coordinate on the row's hart, its own
        # count; permanent and CSR faults are not supported.
        if _given(v.injection_icounts):
            problems.append(
                f"injection_icounts with num_cores {harts} on OVP: a list of summed counts "
                f"names no hart; use a faultlist_csv (each row with its target_core).")
        if v.fault_persistence == "permanent":
            problems.append("fault_persistence: permanent with num_cores > 1 is not supported "
                            "on OVP.")
        if "csr" in v.target_types or v.fault_target == "csr":
            problems.append("target_types: csr with num_cores > 1 is not supported on OVP.")
        if ".stack-live" in (v.section, v.memory_start):
            # Breakpoint mode only, and a generated campaign only with the
            # shared reservation declared (one bottom/top pair and an sp inside it do not tell a shared
            # reservation from private stacks the startup carves inside it).
            decl = v.stack_live_shared_reservation
            if (v.injection_mode or "icount") != "breakpoint":
                problems.append(
                    f".stack-live with num_cores {harts} on OVP needs injection_mode: breakpoint "
                    f"(the live sp of the stopping hart); {v.injection_mode or 'icount'} would need "
                    f"each hart's own SP envelope.")
            elif not v.faultlist_csv and not _given(decl):
                problems.append(
                    f".stack-live with num_cores {harts} on OVP: declare stack_live_shared_reservation "
                    f"(bottom, top, harts): one bottom/top pair and an sp inside it do not tell a "
                    f"shared reservation from private stacks the startup carves inside it.")
            if _given(decl):
                ok = (isinstance(decl, dict) and set(decl) == {"bottom", "top", "harts"}
                      and all(isinstance(decl[k], str) and decl[k] for k in ("bottom", "top"))
                      and isinstance(decl["harts"], list)
                      # strict ids: True == 1 and 1.0 == 1 in Python, neither is a hart id
                      and all(type(h) is int for h in decl["harts"])
                      and decl["harts"] == list(range(harts)))
                if not ok:
                    problems.append(
                        f"stack_live_shared_reservation: {decl!r} must be {{bottom: <symbol>, top: "
                        f"<symbol>, harts: {list(range(harts))}}} (every hart of the campaign).")
    if v.target_cluster not in (None, 0, [0]):
        problems.append(f"target_cluster: {v.target_cluster!r} is not supported on OVP (one "
                        f"processor, cluster 0).")
    if harts == 1 and v.target_core not in (None, 0, [0]):
        problems.append(f"target_core: {v.target_core!r} is not supported on OVP with one "
                        f"hart (0).")

    if v.num_workers not in (None, 0, 1):
        problems.append(
            f"num_workers: {v.num_workers} is not supported on OVP; each fault is one "
            f"driver process and the campaign runs them in order (num_workers: 1).")

    if _given(v.checkpoint) or _given(v.checkpoint_locations):
        problems.append(
            "checkpoint/checkpoint_locations: the OVP backend replays every fault "
            "from reset and takes no checkpoints; remove them.")

    if v.injection_mode not in (None, "icount", "breakpoint", "stepi"):
        problems.append(
            f"injection_mode: {v.injection_mode!r} is not supported on OVP; a fault lands "
            f"at an instruction count from reset (icount), at the K-th execution of an "
            f"address (breakpoint), or N single steps from a declared reset (stepi).")
    if v.injection_mode == "stepi":
        # N single steps from the reset the campaign declares,
        # stepi_reset_steps steps before the ELF entry (6 on QEMU virt
        # -bios none, RV64, one hart; there is no universal value). One hart,
        # explicit replay rows; no checkpoint (refused above).
        r = v.stepi_reset_steps
        if not (isinstance(r, int) and not isinstance(r, bool) and r >= 0):
            problems.append(
                f"injection_mode: stepi on OVP needs stepi_reset_steps, an integer >= 0: the "
                f"steps of the reference reset before the ELF entry that a count includes "
                f"(0 counts from the entry; got {r!r}).")
        if harts > 1:
            problems.append("injection_mode: stepi with num_cores > 1 is not supported on OVP "
                            "(a step of one hart has no defined meaning for the others).")
        if not v.faultlist_csv:
            problems.extend(_stepi_draw_problems(v, r))
    elif v.stepi_reset_steps is not None:
        problems.append(
            f"stepi_reset_steps: declared with injection_mode {v.injection_mode or 'icount'!r}; it "
            f"is the origin of a stepi count and means nothing in another mode (remove it, or use "
            f"injection_mode: stepi).")

    factor = v.hang_icount_factor
    if factor is None:
        problems.append(
            "hang_icount_factor: an OVP campaign needs an instruction budget to tell "
            "a hang from a long run (e.g. hang_icount_factor: 3.0, a multiple of "
            "the golden's instruction count).")
    else:
        try:
            ok = float(factor) > 1.0
        except (TypeError, ValueError):
            ok = False
        if not ok:
            problems.append(
                f"hang_icount_factor: {factor!r} must be a number above 1.0 (a "
                f"multiple of the golden's instruction count from reset).")

    if problems:
        raise PlanRefused("the OVP backend cannot run this campaign:\n  - "
                          + "\n  - ".join(problems))


def check_replay(faults: Iterable[Any], arch: str = ARCH, fault_model: str = "single_bit_flip",
                 word_size: int = 1, ram: Any = None, region: Any = None,
                 register_classes: Iterable[str] = DEFAULT_REGISTER_CLASSES,
                 package: str = "the pinned package", mode: str = "icount",
                 code: Any = None, persist: bool = False, harts: int = 1,
                 edges: Iterable[int] = (), reset_steps: int = 0) -> List[str]:
    """The canonical target of every replay row, in row order (a register
    name, or the memory address as hex), or PlanRefused naming every row the
    backend cannot run. Rows are FaultSpec objects from
    the shared faultlist parser. `ram` is (base, size) of the board's RAM;
    `region` is (start, end) of the stated section or variable, if any.
    `register_classes` are the classes the pinned package declares; a row
    of another class is refused even when the backend knows the register.
    In breakpoint `mode` a row's instruction_count is a PC, which must lie in
    the program's executable range `code` [lo, hi) and be 2-byte aligned,
    and hit_instance is its 0-based execution."""
    from fim.campaigns.register_campaign import canonical_register
    names: List[str] = []
    problems: List[str] = []
    model = str(fault_model or "single_bit_flip").lower()
    for f in faults:
        rid = f.index + 1
        problems.extend(_coordinate_problems(f, rid, mode, code, reset_steps))
        core = getattr(f, "target_core", None)
        if core is not None and not 0 <= int(core) < harts:
            problems.append(f"row {rid}: target_core {core} is not a hart of this board "
                            f"(0..{harts - 1})")
        if harts > 1 and mode == "breakpoint" and int(f.instruction_count) in set(edges):
            problems.append(f"row {rid}: pc 0x{int(f.instruction_count):x} is not a target "
                            f"with several harts on this package (fim_exit is outside the "
                            f"window; fim_init from hfim-sim-ovp 0.6.3)")
        if f.target_type == "memory":
            problems.extend(_memory_row_problems(f, rid, word_size, ram, region))
            names.append(str(f.target_name))
            continue
        if f.target_type == "csr":
            name = str(f.target_name).strip().lower()
            if name not in CSRS:
                problems.append(f"row {rid}: CSR {f.target_name!r} is not in the supported set "
                                f"{', '.join(CSRS)}")
            elif "csr" not in register_classes:
                problems.append(f"row {rid}: {package} declares register_classes "
                                f"{list(register_classes)}, without csr. Pin simulator: "
                                f"hfim-sim-ovp@0.5.1 or later.")
            bits = list(f.bit_positions) if f.bit_positions else [f.bit_position]
            for b in bits:
                if not 0 <= int(b) < REGISTER_WIDTH:
                    problems.append(f"row {rid}: bit {b} is outside 0..{REGISTER_WIDTH - 1}")
            names.append(name)
            continue
        if f.target_type != "register":
            problems.append(f"row {rid}: target_type {f.target_type!r} (register, memory or csr)")
            continue
        try:
            canon = canonical_register(f.target_name, arch)
        except ValueError as e:
            problems.append(f"row {rid}: {e}")
            continue
        if canon not in REGISTERS:
            problems.append(
                f"row {rid}: register {f.target_name!r} ({canon}) is not one of x1..x31, "
                f"f0..f31 or pc; x0 is hardwired, and a CSR is a target_type csr row")
        elif persist and canon == "pc":
            problems.append(f"row {rid}: a permanent fault on pc is not supported (the program "
                            f"does not write pc as data)")
        elif register_class(canon) not in register_classes:
            problems.append(
                f"row {rid}: register {canon} is a {register_class(canon)} register; "
                f"{package} declares register_classes {list(register_classes)}. "
                f"Pin simulator: hfim-sim-ovp@0.3.0 or later for fp and pc.")
        bits = list(f.bit_positions) if f.bit_positions else [f.bit_position]
        for b in bits:
            if not 0 <= int(b) < REGISTER_WIDTH:
                problems.append(f"row {rid}: bit {b} is outside 0..{REGISTER_WIDTH - 1}")
        names.append(canon)
    if problems:
        raise PlanRefused("the OVP replay cannot run:\n  - " + "\n  - ".join(problems))
    return names


def _int(x: Any) -> bool:
    return isinstance(x, int) and not isinstance(x, bool)


def _stepi_draw_problems(v: Any, reset_steps: Any) -> List[str]:
    """Why a seeded stepi draw cannot run on OVP: QEMU's stepi draw is randint(min_instructions, max_instructions),
    the bottom defaulting to 0 and the top to the golden's total, which the two
    backends do not report alike (siwitness: QEMU 26, OVP 21 from the entry);
    the top is stated so both backends draw from the same two numbers, and the
    bottom (as QEMU reads it) is at or after the declared origin. A window that
    cannot be represented is refused whole: no row is trimmed or drawn again."""
    if v.injection_icounts:
        return ["injection_mode: stepi on OVP with injection_icounts is not supported: a "
                "stepi list is a faultlist_csv."]
    lo, hi = v.min_instructions, v.max_instructions
    out = []
    if not _int(lo) or not _int(hi):
        out.append(f"injection_mode: stepi on OVP: a seeded stepi draw draws only from a stated window: "
                   f"max_instructions stated, min_instructions (default 0), integers, in steps "
                   f"from the declared reset (got {lo!r}, {hi!r}); QEMU's default top, the golden's "
                   f"total, is not the same number on both backends.")
        return out
    if _int(reset_steps) and lo < reset_steps:
        out.append(f"min_instructions: {lo} is inside the reference reset's {reset_steps} "
                   f"steps before the ELF entry: that part of the window has no OVP instant; "
                   f"start it at {reset_steps} or later.")
    if hi <= lo:
        # the rule every backend shares (fim/utils/config.py: max > min): the
        # narrowest window is [lo, lo + 1]
        out.append(f"max_instructions: {hi} is not above min_instructions {lo}: every backend "
                   f"needs max_instructions > min_instructions; the narrowest window is "
                   f"[{lo}, {lo + 1}].")
    return out


def stepi_window_problems(lo: int, hi: int, reset_steps: int, top: int) -> List[str]:
    """Why a stated stepi window [lo, hi] (steps from a reset reset_steps steps
    before the entry) is not inside the OVP golden's window, whose last
    coordinate is `top` (fim_exit's, or the last instruction executed):
    refused whole, nothing trimmed."""
    if stepi_coordinate(hi, reset_steps) > int(top):
        return [f"max_instructions: {hi} is coordinate {stepi_coordinate(hi, reset_steps)} "
                f"from the entry, after the golden's last coordinate {top}: the window "
                f"[{lo}, {hi}] is not representable on this program; nothing is trimmed or "
                f"drawn again"]
    return []


def stepi_coordinate(n: int, reset_steps: int) -> int:
    """The icount coordinate (from the ELF entry, c - 1 retired) of N single steps
    from a reset `reset_steps` steps before the entry: c = N - reset_steps + 1
    (N < reset_steps has none)."""
    return int(n) - int(reset_steps) + 1


def _coordinate_problems(f: Any, rid: int, mode: str, code: Any, reset_steps: int = 0) -> List[str]:
    """Why a row's instant is not one this mode can stop at, as messages."""
    hit = int(getattr(f, "hit_instance", 0) or 0)
    if mode == "stepi":
        out = []
        n = int(f.instruction_count)
        if n < int(reset_steps):
            out.append(f"row {rid}: stepi {n} is inside the reference reset's {reset_steps} steps "
                       f"before the ELF entry: no OVP instant corresponds to it")
        if hit != 0:
            out.append(f"row {rid}: hit_instance is a breakpoint-mode column "
                       f"(injection_mode: breakpoint)")
        return out
    if mode != "breakpoint":
        out = []
        if int(f.instruction_count) < 1:
            out.append(f"row {rid}: instruction_count {f.instruction_count} must be >= 1 "
                       f"(the one-based instruction from reset the fault lands before)")
        if hit != 0:
            out.append(f"row {rid}: hit_instance is a breakpoint-mode column "
                       f"(injection_mode: breakpoint)")
        return out
    out = []
    pc = int(f.instruction_count)
    if hit < 0:
        out.append(f"row {rid}: hit_instance {hit} must be >= 0")
    if pc % 2:
        out.append(f"row {rid}: pc 0x{pc:x} is not 2-byte aligned")
    if code is not None and not code[0] <= pc < code[1]:
        out.append(f"row {rid}: pc 0x{pc:x} is outside the program's code "
                   f"0x{code[0]:x}-0x{code[1] - 1:x}")
    return out


def _memory_row_problems(f: Any, rid: int, size: int, ram: Any, region: Any) -> List[str]:
    """Why a memory replay row cannot run, as messages."""
    out: List[str] = []
    try:
        addr = int(str(f.target_name), 0)
    except ValueError:
        return [f"row {rid}: memory target_name {f.target_name!r} is not an address"]
    bits = list(f.bit_positions) if f.bit_positions else [f.bit_position]
    for b in bits:
        if not 0 <= int(b) < 8 * size:
            out.append(f"row {rid}: bit {b} is outside the {size}-byte word (0..{8 * size - 1})")
    if ram is not None:
        lo, rsize = ram
        if addr < lo or addr + size > lo + rsize:
            out.append(f"row {rid}: 0x{addr:x}+{size} is outside the board's RAM "
                       f"0x{lo:x}-0x{lo + rsize - 1:x}")
    if region is not None:
        start, end = region
        if addr < start or addr + size > end:
            out.append(f"row {rid}: 0x{addr:x}+{size} is outside the campaign's memory "
                       f"region 0x{start:x}-0x{end - 1:x}")
    return out


__all__ = ["BACKEND", "PlanRefused", "check_config", "check_replay", "INT_REGISTERS",
           "FP_REGISTERS", "REGISTERS", "REGISTER_CLASSES", "register_class", "CSRS"]
