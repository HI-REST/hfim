# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""What an RTL campaign may ask for, and the faults it draws.

The RTL backend runs one CPU design in a Verilator testbench (hfim-sim-rtl)
and injects one fault per run, in one of five families (FAMILIES):

- `flop`: a state element of the design, a flip-flop or a word of a
  register file, named as the design names it (`reg_pc`, `cpuregs[10]`, or
  an instance path below the top module such as
  `x_cpu_top.x_aq_top_0.x_aq_core.x_aq_rtu_top.x_aq_rtu_retire.retire_vld`),
  chosen by target_elements (a name, a register file, a path glob, `all`).
  Only RTL has it.
- `register`: an integer register x1 to x31 of the ISA, the state element
  the package tags with it (targets.json "arch_reg": "x10"); the row names
  xN, as on QEMU.
- `memory`: the memory_access_size bytes at an address of the testbench's
  RAM (the memory chip, not the design), in the window of fault: memory on
  QEMU (target_symbol, section, memory_start/memory_end).
- `cache_l1i`, `cache_l1d`: a bit of a word of the data array of the L1
  instruction or data cache, the memories of the design the package tags
  with that family (targets.json "kind": "memory", "family", hfim-sim-rtl
  0.7.0, openC906 only); cache_lines: all draws over every bit of the
  array, valid (the default, as on gem5) over the lines valid at the
  fault's cycle in the golden (its cache_trace). The row names the word
  (`<memory>[<index>]`) and its bit.

Every other fault target is refused at load with its reason and the family
that reaches the same state (UNSUPPORTED). The instant is a clock cycle
counted from the release of reset; HFIM's `instruction_count` column holds it
(injection_mode: icount, the default). With injection_mode: breakpoint and
inject_at_symbol (a design whose golden records arrivals, hfim-sim-rtl 0.9.0
rocket4) the instant is an arrival of a core at the symbol in the golden, drawn
as the other backends draw a breakpoint's hit (FaultlistBuilder); the row
holds the symbol's address and the hit, and the cycle is the arrival's.

One package may verilate several designs: the campaign's board picks the
manifest's machines.<board> entry when it has one (hfim-sim-rtl 0.9.0,
rocket4), else its `arch` picks the archs.<arch> entry (design, board,
binary, targets); a campaign that states none gets riscv32 (arch_of). A
design with `cores` above 1 runs num_cores equal to them; target_core
chooses the core of each fault (a number, a list or random), drawn after the
target, the bit and the cycle, so a single-core campaign keeps its draw.

check_config() runs from validate_config, on the campaign alone.
check_replay() runs on the loaded faultlist rows, before the first injection.
prune() leaves out of the draw the targets whose faults are masked by
construction: dead by parameter (targets.json "dead": "param") and never read
by the golden (its read trace); include_pruned_targets puts them back.
draw() is the seeded draw: uniform over every bit of the targets left and
every cycle of the golden's window; draw_memory() its memory form, uniform
over every aligned access of the window, its bits and every cycle;
draw_valid_lines() the cache_lines: valid form, a cycle, a line valid then
and a bit of the line.
"""
from __future__ import annotations

import bisect
import csv
import json
import os
import re
from dataclasses import dataclass, replace
from typing import Any, Collection, Dict, FrozenSet, Iterable, List, Optional, Sequence, Tuple

BACKEND = "rtl"
# injection_mode: breakpoint (with inject_at_symbol): the instant is an
# arrival of a core at the symbol in the golden (hfim-sim-rtl 0.9.0).
BREAKPOINT = "breakpoint"
# The architecture a campaign that states no `arch` runs: the only one the
# packages before hfim-sim-rtl 0.4.0 had (PicoRV32).
ARCH = "riscv32"
FAULT_MODELS = frozenset({"single_bit_flip", "bit_flip", "stuck_at_0", "stuck_at_1"})
FLIP_MODELS = frozenset({"single_bit_flip", "bit_flip"})
# A run that reaches this multiple of the golden's cycles is a hang, unless
# the campaign states hang_icount_factor.
DEFAULT_HANG_FACTOR = 10.0
# The faultlist columns a replay needs (FaultSpec.CSV_REQUIRED_COLUMNS),
# and bit_positions for a memory fault of several bits.
CSV_COLUMNS = ("injection_id", "instruction_count", "target_type", "target_name", "bit_position")

# The fault families the RTL backend injects (the module's docstring).
REGISTER, FLOP, MEMORY = "register", "flop", "memory"
CACHE_L1I, CACHE_L1D = "cache_l1i", "cache_l1d"
CACHES = (CACHE_L1I, CACHE_L1D)
FAMILIES = (REGISTER, FLOP, MEMORY) + CACHES
# cache_lines (the key of gem5's cache campaigns): which lines a cache
# fault can hit.
CACHE_LINES = ("valid", "all")
# The golden's cache_trace key of each cache family (hfim-sim-rtl 0.7.0).
CACHE_KEY = {CACHE_L1I: "l1i", CACHE_L1D: "l1d"}
# Whether openC906's D-cache holds data the program reads is measured, not
# assumed: the golden's MHCR (rtl.mhcr, hfim-sim-rtl 0.8.0, mhcr_trace) or,
# without it, its D-cache line trace (dcache_warning).
MHCR_TRACE_SINCE = "hfim-sim-rtl 0.8.0"
_STATE = ("the core's state is flip-flops: fault: flop with target_elements naming them "
          "(a name, a register file or a path glob such as '*x_lsu*')")
_RAM = "the memory the program reads is the testbench's RAM: fault: memory"
# Every other fault target (schema.FAULT_TARGETS), as the load refuses it:
# why the RTL backend has no such family, and what reaches the same state.
UNSUPPORTED = {
    "csr": ("a CSR is a group of flip-flops of the design, not a family of its own "
            "on RTL yet", _STATE),
    "cache_l2": ("neither design has an L2 cache", _RAM),
    "dram": ("the RAM is the testbench's array, with no DRAM device or error model",
             f"{_RAM} (memory_access_size up to 8 bytes)"),
    "phys_reg": ("neither design renames registers (in-order cores)",
                 "fault: register (x1..x31) for the architectural registers"),
    "rename_map": ("neither design renames registers (in-order cores)", _STATE),
    "rob": ("neither design has a reorder buffer (in-order cores)", _STATE),
    "lsq": ("the load-store unit is flip-flops of the design, not a gem5 queue", _STATE),
    "branch_pred": ("the branch predictor (openC906's BHT) is a memory of the design, "
                    "with no family of its own", _STATE),
    "cache_tag": ("the cache tags are memories of the design, with no family of their own",
                  "fault: flop with target_elements naming the tag array (a path glob such "
                  "as '*icache_tag_array*', hfim-sim-rtl 0.7.0)"),
    "coherence": ("the coherence state of a design's caches is not a family on RTL yet", _RAM),
    "tlb": ("the TLB (openC906's JTLB) is state of the design with no family of its own",
            _STATE),
    "ecc_parity_l1d": ("neither design has check bits on its caches", _STATE),
    "ecc_parity_l1i": ("neither design has check bits on its caches", _STATE),
    "ecc_parity_l2": ("neither design has an L2 cache or check bits", _RAM),
    "cache_tag_parity": ("neither design has check bits on its cache tags", _STATE),
    "ruby_mshr": ("Ruby is gem5's memory system; the RTL testbench has none", _RAM),
    "ruby_tbe": ("Ruby is gem5's memory system; the RTL testbench has none", _RAM),
    "ruby_directory": ("Ruby is gem5's memory system; the RTL testbench has none", _RAM),
    "ruby_message_buffer": ("Ruby is gem5's memory system; the RTL testbench has none", _RAM),
    "nvm_tags": ("the RTL testbench models no non-volatile memory", _RAM),
}
# The integer registers of the ISA a register campaign names, by ABI name.
ABI = {"ra": 1, "sp": 2, "gp": 3, "tp": 4, "t0": 5, "t1": 6, "t2": 7, "s0": 8, "fp": 8,
       "s1": 9, **{f"a{i}": 10 + i for i in range(8)}, **{f"s{i}": 16 + i for i in range(2, 12)},
       "t3": 28, "t4": 29, "t5": 30, "t6": 31}
_XREG = re.compile(r"^x([0-9]|[12][0-9]|3[01])$")
_FREG = re.compile(r"^(f([0-9]|[12][0-9]|3[01])|f[ast]\d+)$")

# sampling: is the adaptive stop; an RTL draw is seeded and uniform, so a
# fixed-n campaign already gets its intervals (results.txt).
SAMPLING_REFUSED = (
    "sampling: the adaptive stop (stopping once an outcome's interval is narrow enough) is "
    "not on the RTL backend yet. The RTL draw is seeded and uniform over bits and cycles, so "
    "a campaign of fixed num_injections already gets its Wilson intervals per outcome (rule "
    "of three for an outcome with no event) in results.txt, STATISTICAL SAMPLING. Remove "
    "sampling: and set num_injections (sampling.margin's Leveugle size: about 385 for "
    "+/-0.05 at 95%).")

# target_elements: [all] is every state element of the design.
ALL = "all"
# Why a target is out of the default draw, as include_pruned_targets names it:
# no output the testbench reads depends on it with the build's parameters
# (the package's targets.json), or the golden run never reads it (the
# golden's read trace, PROTOCOL.md --read-trace).
DEAD_BY_PARAMETER = "dead_by_parameter"
NEVER_READ = "never_read"
PRUNE_REASONS = (DEAD_BY_PARAMETER, NEVER_READ)
# A name: identifiers, each maybe indexed (a register-file word, a
# generate scope), joined by dots (an instance path).
_PART = r"[A-Za-z_][A-Za-z0-9_$]*(\[\d+\])?"
_NAME = re.compile(rf"^{_PART}(\.{_PART})*$")
_WORD = re.compile(r"\[\d+\]$")
# A path glob of target_elements: `*` any run of characters (dots
# included), `?` one; everything else, brackets too, is literal.
_GLOB = re.compile(r"^[A-Za-z0-9_$.\[\]*?]+$")


class PlanRefused(ValueError):
    """The campaign asks the RTL backend for something it does not do."""


@dataclass(frozen=True)
class Target:
    name: str
    width: int
    # targets.json kind, recorded as given: flop (every target from
    # hfim-sim-rtl 0.6.0), memory_word for a word of a design memory
    # (PicoRV32's cpuregs before 0.6.0, openC906's opt-in memories build),
    # both drawn alike (a name, a width and its bits), or memory (0.7.0):
    # a whole memory of `depth` words of `width` bits, drawn as its
    # words, `name[index]` (MEMORY_KIND).
    element: str = "flop"
    dead: Tuple[int, ...] = ()            # the bits dead by parameter
    live: Optional[Tuple[int, ...]] = None  # the bits the draw picks from; None: all
    arch_reg: Optional[str] = None         # the ISA register it holds (x10), if any
    depth: int = 1                         # a memory's words
    family: Optional[str] = None           # a memory's family (memories.txt)
    core: Optional[int] = None             # the core it belongs to (hfim-sim-rtl 0.9.0)

    @property
    def base(self) -> str:
        """The register file a word belongs to (`cpuregs` of `cpuregs[10]`),
        else the name itself."""
        return _WORD.sub("", self.name)

    @property
    def memory(self) -> bool:
        """A whole memory of the design: its faults name a word."""
        return self.element == MEMORY_KIND

    @property
    def bits(self) -> int:
        """Every bit the draw may pick (live ones), over every word."""
        return (self.width if self.live is None else len(self.live)) * self.depth


# targets.json kind of a whole memory of the design (hfim-sim-rtl 0.7.0).
MEMORY_KIND = "memory"


def arch_of(arch: Any, archs: Collection[str]) -> str:
    """The manifest's archs entry a campaign runs: its `arch` (the RTL
    View's), else ARCH (riscv32) when the package has it, else the
    package's only one."""
    stated = str(arch or "").strip()
    if stated:
        return stated
    archs = list(archs)
    if ARCH in archs or len(archs) != 1:
        return ARCH
    return archs[0]


def _given(value: Any) -> bool:
    return value not in (None, "", [], {}, False)


def family(v) -> str:
    """The fault family of an RTL View: fault (fault_target), else the
    first of target_types, else register."""
    return str(v.fault_target or (v.target_types[0] if v.target_types else REGISTER))


def refusal(target: str) -> str:
    """The load's message for a fault target the RTL backend has no family
    for: why, and the family that reaches the same state."""
    why, instead = UNSUPPORTED[target]
    return f"fault: {target} is not on the RTL backend: {why}. Instead, {instead}."


def register_name(name: str) -> Optional[str]:
    """xN for an integer register x1..x31 named as xN or by its ABI name;
    None for anything else."""
    name = str(name).strip()
    if name in ABI:
        return f"x{ABI[name]}"
    m = _XREG.match(name)
    return name if m and name != "x0" else None


def register_problem(name: str) -> Optional[str]:
    """Why target_registers cannot name `name` on RTL, or None: a register
    campaign names the ISA's integer registers x1..x31 (or ABI names)."""
    if register_name(name):
        return None
    flop = ("fault: flop with target_elements: [all] (every state element) or names, "
            "register files and path globs of the design")
    if name == ALL:
        return (f"target_registers: all is every state element of the design on RTL, not a "
                f"register of the ISA; use {flop}. A register campaign names x1..x31.")
    if name in ("x0", "zero"):
        return "target_registers: x0 is hardwired to zero and holds no state."
    if name == "pc" or _FREG.match(name):
        return (f"target_registers: {name} is not a register campaign on RTL yet (x1..x31 "
                f"only); on PicoRV32 and openC906 the state element that holds it is "
                f"reachable with {flop} (rocket4 takes x1..x31 only).")
    if _NAME.match(name) or _GLOB.match(name):
        return (f"target_registers: {name!r} is a state element of the design, not a "
                f"register of the ISA (x1..x31 or ABI names); name it with {flop}.")
    return f"target_registers: {name!r} is not a register of the ISA (x1..x31 or ABI names)."


def check_config(config: Dict[str, Any]) -> None:
    """Refuse, with one message per problem, every campaign setting the RTL
    backend cannot honour."""
    from fim.core.rtl_view import rtl_view
    v = rtl_view(config)
    problems: List[str] = []

    if not _given(v.simulator):
        problems.append(
            "simulator: an RTL campaign names its simulator package (simulator: "
            "hfim-sim-rtl@<version>); without one the run would be identified as a "
            "QEMU binary. Install it with `hfim sim install rtl`.")
    fam = family(v)
    if len(set(v.target_types)) > 1:
        problems.append(f"target_types: {list(v.target_types)!r}; an RTL campaign injects "
                        f"one family ({', '.join(FAMILIES)}).")
    if fam in UNSUPPORTED:
        problems.append(refusal(fam))
    elif fam not in FAMILIES:
        problems.append(f"fault: {fam!r} is not a fault family of the RTL backend "
                        f"({', '.join(FAMILIES)}).")
    if fam == REGISTER:
        if not v.target_registers:
            problems.append("target_registers: an RTL register campaign names the ISA registers "
                            "it draws from (x1..x31); auto_registers picks them from the ELF on "
                            "QEMU and gem5 only. Use target_registers: [x1, ..., x31], or "
                            "fault: flop with target_elements.")
        for name in v.target_registers:
            why = register_problem(name)
            if why:
                problems.append(why)
    elif fam == FLOP:
        if not v.target_elements:
            problems.append("target_elements: a flop campaign names the state elements it "
                            "draws from: [all], names (reg_pc), register files (cpuregs) "
                            "or path globs ('*x_aq_lsu*').")
        for name in v.target_elements:
            if not (name == ALL or _NAME.match(name) or _GLOB.match(name)):
                problems.append(
                    f"target_elements: {name!r} is not a state element name (reg_pc, cpuregs, "
                    f"cpuregs[10], an instance path a.b.c), a path glob (*, ?) or all.")
    elif fam in CACHES:
        if v.cache_lines is not None and v.cache_lines not in CACHE_LINES:
            problems.append(f"cache_lines: {v.cache_lines!r} must be valid (the lines valid at "
                            f"the fault's cycle, the default) or all (every line).")
        if _given(v.include_pruned_targets):
            problems.append(f"include_pruned_targets: a {fam} campaign prunes nothing (every "
                            f"bit of the cache's data array is drawn, cache_lines says which "
                            f"lines).")
    # PicoRV32's testbench has no console, and a program on openC906 need
    # not write its UART: the observables are what a run is judged by.
    # Without them every run that exits with 0 would compare equal to the
    # golden, and a wrong result would be counted masked.
    outputs = v.observable_outputs if isinstance(v.observable_outputs, dict) else {}
    if not (outputs.get("variables") or outputs.get("memory_regions")):
        problems.append(
            "observable_outputs: an RTL campaign compares what the program leaves in memory, "
            "since a design's testbench may have no console (PicoRV32) and a program need not "
            "print; without it a wrong result is counted masked. "
            "Name the variables that hold the result, e.g. observable_outputs: {comparison: "
            "exact, variables: [{name: result}]}, usually in the benchmark's shared file.")
    model = v.fault_model.lower()
    if model not in FAULT_MODELS:
        problems.append(
            f"fault_model: {model!r} is not supported on RTL (single_bit_flip, "
            f"stuck_at_0, stuck_at_1).")
    elif model in FLIP_MODELS and v.fault_persistence != "transient":
        problems.append(
            "fault_persistence: permanent with single_bit_flip has no agreed meaning; on RTL "
            "a bit flip is transient (XORed once) and a permanent fault is a stuck-at.")
    elif model not in FLIP_MODELS and v.fault_persistence != "permanent":
        problems.append(
            f"fault_model: {model} on RTL holds the bit from the start of the window (the "
            f"first fetch of fim_init) to the end of the run; state fault_persistence: "
            f"permanent.")
    # A memory fault names its bits, as on QEMU; a state element takes one.
    if fam != MEMORY and _given(v.multi_bit_count) and int(v.multi_bit_count) != 1:
        problems.append("multi_bit_count: the RTL testbench writes one bit of a state "
                        "element per fault (fault: memory takes several).")
    if fam != MEMORY and _given(v.bit_width):
        problems.append("bit_width: on RTL every bit of each target is drawn; its width is "
                        "the design's (fault: memory takes bit_width, as on QEMU).")
    if fam != MEMORY and _given(v.prune_unread_memory):
        problems.append("prune_unread_memory: only a memory campaign draws memory words.")
    if not (v.prune_unread_memory is None or isinstance(v.prune_unread_memory, bool)):
        problems.append(f"prune_unread_memory: {v.prune_unread_memory!r} must be true or false.")
    if v.injection_mode not in (None, "icount", BREAKPOINT):
        problems.append(
            f"injection_mode: {v.injection_mode} is not an RTL clock; the instant is a clock "
            f"cycle (injection_mode: icount, or leave it unstated), or an arrival at a symbol "
            f"(injection_mode: breakpoint with inject_at_symbol).")
    if v.injection_mode == BREAKPOINT:
        if not (_given(v.inject_at_symbol) or v.inject_at_addr not in (None, "")):
            problems.append(
                "injection_mode: breakpoint on RTL injects at the arrivals of the cores at one "
                "point, which the golden records: name it with inject_at_symbol (and "
                "inject_at_offset); RTL draws no address from the golden.")
        if fam != REGISTER:
            problems.append(
                f"injection_mode: breakpoint on RTL injects register faults (x1..x31); a {fam} "
                f"campaign draws a clock cycle (injection_mode: icount).")
    if _given(v.injection_icounts):
        problems.append("injection_icounts: list the faults in a faultlist_csv instead "
                        "(instruction_count holds the cycle).")
    # num_cores is checked against the design's cores at setup, where the
    # package's manifest says how many it has (RTLSimulatorController).
    if _given(v.checkpoint) or _given(v.checkpoint_locations):
        problems.append("checkpoint: not on RTL; the RTL backend takes its own checkpoints of "
                        "the golden (rtl_checkpoints).")
    if _given(v.sampling):
        problems.append(SAMPLING_REFUSED)
    if not (v.rtl_checkpoints is None or isinstance(v.rtl_checkpoints, bool)):
        problems.append(f"rtl_checkpoints: {v.rtl_checkpoints!r} must be true or false.")
    if include_pruned(v.include_pruned_targets) is None:
        problems.append(
            f"include_pruned_targets: {v.include_pruned_targets!r} must be true, false or a "
            f"list of {', '.join(PRUNE_REASONS)} (the pruned targets the draw takes back).")
    if v.hang_icount_factor is not None:
        try:
            ok = float(v.hang_icount_factor) > 1.0
        except (TypeError, ValueError):
            ok = False
        if not ok:
            problems.append(
                f"hang_icount_factor: {v.hang_icount_factor!r} must be a number above 1.0 (the "
                f"cycle budget as a multiple of the golden's cycles; default "
                f"{DEFAULT_HANG_FACTOR:g}).")
    if problems:
        raise PlanRefused("the RTL backend cannot run this campaign:\n  - " + "\n  - ".join(problems))


def parse_targets(text: str) -> Tuple[List[Target], str]:
    """The package's target list (targets.json) and its sha256, sorted by
    name with register-file words in index order."""
    from fim.core.artifacts.hashing import hex_bytes
    digest = hex_bytes(text.encode())
    raw = json.loads(text)
    targets = [Target(str(t["name"]), int(t["width"]), str(t.get("kind", "flop")), _dead(t),
                      arch_reg=str(t["arch_reg"]) if t.get("arch_reg") else None,
                      depth=int(t.get("depth") or 1) if t.get("kind") == MEMORY_KIND else 1,
                      family=str(t["family"]) if t.get("family") else None,
                      core=int(t["core"]) if t.get("core") is not None else None)
               for t in raw]
    if not targets or any(t.width < 1 or t.depth < 1 for t in targets):
        raise PlanRefused("the package's target list is empty or names a target without width")
    return sorted(targets, key=_order), digest


def _dead(entry: Dict[str, Any]) -> Tuple[int, ...]:
    """The bits a targets.json entry tags dead by parameter: "dead": "param",
    all of them unless "dead_bits" names some. A package before 0.3.0 tags
    none."""
    if entry.get("dead") != "param":
        return ()
    width = int(entry["width"])
    bits = entry.get("dead_bits")
    if not bits:
        return tuple(range(width))
    return tuple(sorted({int(b) for b in bits if 0 <= int(b) < width}))


def _order(t: Target):
    m = re.match(r"^(.*)\[(\d+)\]$", t.name)
    return (m.group(1), int(m.group(2))) if m else (t.name, -1)


def _glob(pattern: str):
    return re.compile("".join(".*" if c == "*" else "." if c == "?" else re.escape(c)
                              for c in pattern) + r"\Z")


def select(targets: Sequence[Target], wanted: Sequence[str]) -> List[Target]:
    """The targets a flop campaign names (target_elements): each entry is a
    target's name, the name of a register file for all its words, a path
    glob (`*` any run of characters, `?` one), or `all` for every
    flip-flop. A whole memory of the design (hfim-sim-rtl 0.7.0: openC906's
    caches, BHT, JTLB) is in `all` of no campaign: a name or a glob names
    it, and it is drawn word by word."""
    if not wanted or ALL in wanted:
        return [t for t in targets if not t.memory]
    by_name = {t.name: t for t in targets}
    chosen: Dict[str, Target] = {}
    unknown = []
    for w in wanted:
        if w in by_name:
            hits = [by_name[w]]
        elif "*" in w or "?" in w:
            rx = _glob(w)
            hits = [t for t in targets if rx.match(t.name)]
        else:
            hits = [t for t in targets if t.base == w and t.base != t.name]
        if not hits:
            unknown.append(w)
        for t in hits:
            chosen[t.name] = t
    if unknown:
        sample = ", ".join(t.name for t in targets[:8])
        raise PlanRefused(
            f"target_elements: {', '.join(unknown)} names no state element of the design "
            f"(it has {len(targets)}, such as {sample}; the package's targets.json lists them).")
    return sorted(chosen.values(), key=_order)


def cores_of(targets: Sequence[Target]) -> List[int]:
    """The cores the target list names (targets.json "core", hfim-sim-rtl
    0.9.0), in order; [] for a single-core design's list, which names none."""
    return sorted({t.core for t in targets if t.core is not None})


def select_registers(targets: Sequence[Target], wanted: Sequence[str],
                     core: Optional[int] = None) -> List[Target]:
    """The state elements that hold the ISA registers a register campaign
    names (x1..x31 or ABI names; the package's arch_reg tags), in the
    order of the target list. On a design with several cores (its targets
    tagged with a core) those of `core`, the lowest one when None: the
    draw picks the register and its bit there and the core after them."""
    cores = cores_of(targets)
    if cores:
        core = cores[0] if core is None else int(core)
        targets = [t for t in targets if t.core == core]
    regs = {t.arch_reg: t for t in targets if t.arch_reg}
    if not regs:
        raise PlanRefused(
            "fault: register: the package's target list tags no state element with an "
            "architectural register (targets.json arch_reg; hfim-sim-rtl 0.6.0 tags both "
            "designs). Use fault: flop, or install a package that tags them.")
    if not wanted:
        raise PlanRefused("target_registers: a register campaign names x1..x31; it names none.")
    names = {register_name(w) or w for w in wanted}
    missing = sorted(n for n in names if n not in regs)
    if missing:
        raise PlanRefused(
            f"target_registers: {', '.join(missing)} is held by no state element the package "
            f"tags (it tags {len(regs)}: {', '.join(sorted(regs, key=lambda r: int(r[1:])))}).")
    return sorted((t for t in targets if t.arch_reg in names), key=_order)


def select_cache(targets: Sequence[Target], fam: str, design: str = "") -> List[Target]:
    """The memories a cache campaign draws: those the package tags with the
    family (targets.json "family", hfim-sim-rtl 0.7.0), in list order."""
    chosen = [t for t in targets if t.memory and t.family == fam]
    if chosen:
        return chosen
    what = f"the {design} design" if design else "the design"
    if not any(t.memory for t in targets):
        raise PlanRefused(
            f"fault: {fam}: the package's target list of {what} has no memory of the design "
            f"(targets.json kind memory, hfim-sim-rtl 0.7.0 on openC906); PicoRV32 has no "
            f"cache. Use the openC906 design (arch: riscv64) of hfim-sim-rtl 0.7.0 or newer.")
    raise PlanRefused(
        f"fault: {fam}: {what} has no memory of family {fam} (it has "
        f"{', '.join(sorted({str(t.family) for t in targets if t.memory}))}); PicoRV32 has no "
        f"cache. Use the openC906 design (arch: riscv64).")


def include_pruned(value: Any) -> Optional[FrozenSet[str]]:
    """The reasons include_pruned_targets takes back (empty: the default,
    every pruned target out of the draw; true: every reason), or None for a
    value it cannot be."""
    if value is None or value is False:
        return frozenset()
    if value is True:
        return frozenset(PRUNE_REASONS)
    if isinstance(value, str):
        value = [value]
    if isinstance(value, (list, tuple)) and all(v in PRUNE_REASONS for v in value):
        return frozenset(value)
    return None


def prune(targets: Sequence[Target], never_read: Optional[Collection[str]],
          include: FrozenSet[str]) -> Tuple[List[Target], List[Dict[str, Any]]]:
    """The targets the draw picks from, each with the bits it may pick
    (Target.live), and what was left out: one {name, bits, why} per target
    and reason ("bits": "all" or a list). A fault on a bit dead by parameter,
    or on a target the golden never reads (never_read: None when the golden
    has no read trace), is masked whatever its cycle. A reason in `include`
    leaves its targets in; with both, every target is drawn as chosen."""
    kept: List[Target] = []
    pruned: List[Dict[str, Any]] = []
    unread = set(never_read or ())
    for t in targets:
        out = set()
        if t.dead and DEAD_BY_PARAMETER not in include:
            out.update(t.dead)
            pruned.append({"name": t.name, "why": DEAD_BY_PARAMETER,
                           "bits": "all" if len(t.dead) == t.width else list(t.dead)})
        if t.name in unread and NEVER_READ not in include:
            out.update(range(t.width))
            pruned.append({"name": t.name, "why": NEVER_READ, "bits": "all"})
        if not out:
            kept.append(t)
        elif len(out) < t.width:
            kept.append(replace(t, live=tuple(b for b in range(t.width) if b not in out)))
    return kept, pruned


def draw(prng, n: int, targets: Sequence[Target], window: Tuple[int, int],
         with_replacement: bool = True, max_rejections: int = 1000,
         permanent: bool = False, cores: Sequence[int] = ()) -> List[Tuple[Any, ...]]:
    """n faults (target name, bit, cycle): the bit uniform over every bit of
    `targets` (a 32-bit register is drawn 32 times as often as a 1-bit
    flag; a target with `live` bits, over those only), the cycle uniform in
    `window` (inclusive). Draw order: bit, then cycle, from the campaign's
    seeded PRNG. With `cores` (a campaign on a design of several cores, its
    target_core candidates) each fault is (name, bit, cycle, core): the core
    is drawn last, uniform over `cores`, and only when there are two or
    more, as FaultlistBuilder draws a hart, so the draw of the other parts
    is the one a single core gets."""
    lo, hi = int(window[0]), int(window[1])
    if hi < lo:
        raise PlanRefused(f"the injection window [{lo}, {hi}] is empty")
    if not targets:
        raise PlanRefused(
            "every chosen target is pruned (dead by parameter or never read by the golden): "
            "its faults are all masked. Choose others in target_registers, or draw them "
            "with include_pruned_targets: true.")
    starts, total = [], 0
    for t in targets:
        starts.append(total)
        total += t.bits
    faults: List[Tuple[str, int, int]] = []
    seen = set()
    rejected = 0
    while len(faults) < n:
        k = prng.randint(0, total - 1)
        i = bisect.bisect_right(starts, k) - 1
        t = targets[i]
        name, k = t.name, k - starts[i]
        if t.memory:
            # A memory's bits word after word: word k // width, its bit.
            per = t.width if t.live is None else len(t.live)
            name, k = f"{t.name}[{k // per}]", k % per
        bit = k if t.live is None else t.live[k]
        fault = (name, bit, lo if permanent else prng.randint(lo, hi))
        if cores:
            fault += (cores[prng.randint(0, len(cores) - 1)] if len(cores) > 1 else cores[0],)
        if not with_replacement:
            if fault in seen:
                rejected += 1
                if rejected >= max_rejections:
                    raise PlanRefused(
                        f"sampling_with_replacement: false could not draw a new fault after "
                        f"{max_rejections} duplicates; widen the targets or allow replacement.")
                continue
            seen.add(fault)
        rejected = 0
        faults.append(fault)
    return faults


@dataclass(frozen=True)
class CacheLines:
    """One cache's lines in the golden (its trace.json rtl.cache_trace
    entry, hfim-sim-rtl 0.7.0): when each line was valid and with which tag,
    and where its bits are in the data array (the testbench's layout).

    `valid[line]` holds (first, last, tag): the line is valid from the
    rising edge of cycle `first` (its fill, or reset) to that of `last`
    (inclusive; its invalidation or refill is at last + 1), line = set *
    ways + way. `cells[way]` are the line's words in the order of its bits
    (bit 0 of byte 0 first), each (memory, low index bits, width): the word
    is memory[set << set_shift | low], a byte of the I-cache, a bit of the
    D-cache (hfim-sim-rtl 0.8.0). `dirty[line]` holds the spans (first,
    last) at which the line is dirty (the D-cache, hfim-sim-rtl 0.8.0;
    None: the cache has no dirty bits or the golden traced none), and
    `check` the testbench's check of the layout (cache_trace check)."""
    key: str
    sets: int
    ways: int
    tag_low_bit: int
    line_bytes: int
    valid: Dict[int, Tuple[Tuple[int, int, int], ...]]
    set_shift: int = 0
    cells: Optional[Tuple[Tuple[Tuple[str, int, int], ...], ...]] = None
    dirty: Optional[Dict[int, Tuple[Tuple[int, int], ...]]] = None
    check: Optional[Dict[str, Any]] = None

    def valid_at(self, cycle: int) -> List[Tuple[int, int]]:
        """The lines valid after the rising edge of `cycle`, in line order,
        each (line, tag)."""
        return [(line, tag) for line, spans in sorted(self.valid.items())
                for first, last, tag in spans if first <= cycle <= last]

    def dirty_at(self, line: int, cycle: int) -> Optional[bool]:
        """Whether the line is dirty after the rising edge of `cycle`; None
        when the golden traced no dirty bit."""
        if self.dirty is None:
            return None
        return any(a <= cycle <= b for a, b in self.dirty.get(line, ()))

    def address(self, line: int, tag: int) -> int:
        """The address of the line's first byte (its tag and set)."""
        mask = (1 << self.tag_low_bit) - 1
        return (tag << self.tag_low_bit) | ((line // self.ways) * self.line_bytes & mask)

    def word(self, line: int, bit: int) -> Tuple[str, int, int]:
        """Bit `bit` of the line (bit 0: the low bit of its first byte) as
        (word name, bit of the word, byte of the line)."""
        set_, way = divmod(line, self.ways)
        at = bit
        for memory, low, width in self.cells[way]:
            if at < width:
                return f"{memory}[{(set_ << self.set_shift) | low}]", at, bit // 8
            at -= width
        raise ValueError(f"bit outside line {line}")

    def line_bits(self, line: int) -> int:
        return sum(c[2] for c in self.cells[line % self.ways])


def check_problem(check: Any) -> Optional[str]:
    """Why the testbench's check of a cache's layout (cache_trace check)
    fails, or None: every line valid at the end holds what it should
    (`equal` of `valid`) and, on the D-cache (hfim-sim-rtl 0.8.0), every
    byte the core stored reads back as its last store (`stored`)."""
    if not isinstance(check, dict):
        return None
    if check.get("equal") != check.get("valid"):
        return (f"{check.get('equal')} of the {check.get('valid')} lines valid at the end hold "
                f"what they should")
    stored = check.get("stored")
    if isinstance(stored, dict) and stored.get("equal") != stored.get("bytes"):
        return (f"{stored.get('equal')} of the {stored.get('bytes')} bytes the core stored read "
                f"back as its last store")
    return None


def _spans(events: Iterable[Sequence[Any]], end: int, initial: Iterable[Sequence[Any]] = ()
           ) -> Dict[int, List[Tuple[int, int, Any]]]:
    """[cycle, line, on, value...] events (and initial [line, on, value...]
    lines) as the spans each line is on, (first, last, value)."""
    spans: Dict[int, List[Tuple[int, int, Any]]] = {}
    state: Dict[int, Tuple[int, Any]] = {}  # line -> (first, value) while on
    for line, v, *rest in initial or []:
        if v:
            state[int(line)] = (-(1 << 62), rest[0] if rest else None)
    for cycle, line, v, *rest in events or []:
        cycle, line = int(cycle), int(line)
        if line in state:
            first, old = state.pop(line)
            spans.setdefault(line, []).append((first, cycle - 1, old))
        if v:
            state[line] = (cycle, rest[0] if rest else None)
    for line, (first, value) in state.items():
        spans.setdefault(line, []).append((first, int(end), value))
    return spans


def cache_lines(trace: Any, fam: str, memories: Sequence[Target], end: int) -> CacheLines:
    """The golden's CacheLines of family `fam` (rtl.cache_trace[l1i|l1d]),
    its line layout checked against the family's memories; PlanRefused
    when the golden has none (a package before hfim-sim-rtl 0.7.0, or a
    golden an older core took), or when the testbench's own check of the
    layout fails."""
    entry = trace.get(CACHE_KEY[fam]) if isinstance(trace, dict) else None
    if not isinstance(entry, dict):
        raise PlanRefused(
            f"cache_lines: valid: the golden has no line trace of the {CACHE_KEY[fam]} cache "
            f"(rtl.cache_trace, hfim-sim-rtl 0.7.0 with hfim 1.24.0); run the golden again on "
            f"such a package, or draw over every line with cache_lines: all.")
    sets, ways = int(entry["sets"]), int(entry["ways"])
    line_bytes = int(entry.get("line_bytes", 64))
    spans = {line: [(a, b, int(str(tag), 0)) for a, b, tag in v]
             for line, v in _spans(entry.get("events"), end, entry.get("initial")).items()}
    cells = None
    layout = entry.get("layout")
    set_shift = 0
    if isinstance(layout, dict):
        width = {t.name: t for t in memories}
        names = [str(m) for m in layout["memories"]]
        unknown = [m for m in names if m not in width]
        if unknown:
            raise PlanRefused(f"fault: {fam}: the golden's line layout names {unknown[0]}, no "
                              f"memory of family {fam} in the package's target list")
        set_shift = int(layout["set_shift"])
        cells = tuple(tuple((names[m], int(low), width[names[m]].width) for m, low in way)
                      for way in layout["ways"])
        # A layout entry is one word of its memory (word_bits, hfim-sim-rtl
        # 0.8.0: 8 on the I-cache, 1 on the D-cache), and a line is
        # line_bytes bytes of them.
        word_bits = layout.get("word_bits")
        if (word_bits is not None and any(width[n].width != int(word_bits) for n in names)) \
                or any(sum(c[2] for c in way) != 8 * line_bytes for way in cells):
            raise PlanRefused(f"fault: {fam}: the golden's line layout does not cover a line of "
                              f"{line_bytes} bytes with words of its memories' width")
        why = check_problem(entry.get("check"))
        if why:
            raise PlanRefused(
                f"cache_lines: valid: the testbench's check of the {CACHE_KEY[fam]} cache's "
                f"line layout fails in the golden ({why}, rtl.cache_trace "
                f"{CACHE_KEY[fam]}.check), so a drawn bit may not be the line's. Draw over every "
                f"line with cache_lines: all.")
    dirty = None
    if isinstance(entry.get("dirty"), dict):
        dirty = {line: tuple((a, b) for a, b, _ in v)
                 for line, v in _spans(entry.get("dirty_events"), end).items()}
    return CacheLines(CACHE_KEY[fam], sets, ways, int(entry.get("tag_low_bit", 12)), line_bytes,
                      {line: tuple(v) for line, v in spans.items()}, set_shift, cells, dirty,
                      entry.get("check") if isinstance(entry.get("check"), dict) else None)


def mhcr_text(mhcr: Any) -> Optional[str]:
    """The golden's MHCR (rtl.mhcr, hfim-sim-rtl 0.8.0) in words, e.g.
    `0x17f at fim_init and at the end, the D-cache on over the injection
    window (1 change from reset)`; None without a trace."""
    if not isinstance(mhcr, dict):
        return None
    init, last = mhcr.get("fim_init"), mhcr.get("end")
    value = (f"{init} at fim_init and at the end" if init == last
             else f"{init} at fim_init, {last} at the end")
    window = {"on": "the D-cache on over the injection window",
              "off": "the D-cache off over the injection window",
              "mixed": "the D-cache on at some cycles of the injection window and off at others"
              }.get(mhcr.get("de_window"), "the injection window not reached")
    changes = len(mhcr.get("changes") or [])
    return f"{value}, {window} ({changes} change{'s' if changes != 1 else ''} from reset)"


def pending_problem(record: Any) -> Optional[str]:
    """Why a record's `observed` is incomplete (hfim-sim-rtl 0.8.0,
    observed_pending): stores pending at the end that the testbench could
    not apply, for want of data (`unready`) or of a known order to the exit
    store (`unordered`); None when every pending write was applied."""
    pending = record.get("observed_pending") if isinstance(record, dict) else None
    if not isinstance(pending, dict):
        return None
    unready, unordered = int(pending.get("unready") or 0), int(pending.get("unordered") or 0)
    # rocket4 (hfim-sim-rtl 0.9.0): a line holding an observed byte that a
    # core was releasing at the end (a write-back or a probe answer on its
    # way to the DRAM) is not read from that core.
    releases = int(pending.get("releases") or 0)
    if releases and not unready and not unordered:
        return (f"{releases} line{'s' if releases != 1 else ''} holding observed bytes "
                f"{'were' if releases != 1 else 'was'} on {'their' if releases != 1 else 'its'} "
                f"way to the DRAM at the end (observed_pending releases), so the bytes may be "
                f"stale")
    if not unready and not unordered:
        return None
    return (f"the observed bytes miss {unready + unordered} store"
            f"{'s' if unready + unordered != 1 else ''} pending at the end that the testbench "
            f"could not apply ({unready} unready, {unordered} unordered, observed_pending)")


def dcache_unread(trace: Any) -> Optional[str]:
    """For a package that reads the result from the RAM (before
    hfim-sim-rtl 0.8.0): whether the golden's D-cache line trace (its
    cache_trace, 0.7.0) shows the program turning the D-cache on, as the
    reason the result cannot be read ('' when it shows no fill; None
    without a trace, which tells nothing)."""
    entry = trace.get(CACHE_KEY[CACHE_L1D]) if isinstance(trace, dict) else None
    if not isinstance(entry, dict):
        return None
    fills = [e for e in entry.get("events") or [] if e[2]]
    if not fills:
        return ""
    return (f"the program turns openC906's D-cache on (the golden fills {len(fills)} D-cache "
            f"line{'s' if len(fills) != 1 else ''}, the first at cycle {fills[0][0]})")


def dcache_warning(rtl: Any) -> Optional[str]:
    """What a cache_l1d campaign warns, from the golden's trace.json `rtl`:
    None when the program keeps the D-cache on (MHCR.DE 1) over the whole
    injection window, as the golden measured it (rtl.mhcr, hfim-sim-rtl
    0.8.0). Without an MHCR trace it says only what the golden's line trace
    shows, and claims nothing about the program."""
    rtl = rtl if isinstance(rtl, dict) else {}
    mhcr = rtl.get("mhcr")
    if isinstance(mhcr, dict):
        window = mhcr.get("de_window")
        if window == "on":
            return None
        init, last = mhcr.get("fim_init"), mhcr.get("end")
        value = init if init == last else f"{init} at fim_init, {last} at the end"
        if window == "off":
            return (f"cache_l1d: the program keeps the D-cache off (MHCR {value}, DE 0 at every "
                    f"cycle of the injection window, measured by the golden), so the D-cache "
                    f"holds no line the program reads and every cache_l1d fault is masked")
        if window == "mixed":
            # The golden measures DE, not what a fault at a cycle with DE 0
            # does: the lines stay valid and the core reads them again once
            # DE is back.
            changes = len(mhcr.get("changes") or [])
            return (f"cache_l1d: the program changes the D-cache's enable (DE) in the injection "
                    f"window (MHCR {value}, {changes} change{'s' if changes != 1 else ''} "
                    f"from reset, measured by the golden), so DE is 0 at some cycles of the "
                    f"injection window")
        return ("cache_l1d: the golden never reached fim_init, so its MHCR over the injection "
                "window is unknown")
    fills = dcache_unread(rtl.get("cache_trace"))
    if fills is None:
        return (f"cache_l1d: the golden traces neither the MHCR nor the D-cache's lines "
                f"({MHCR_TRACE_SINCE} does), so whether the D-cache holds data is not measured")
    if not fills:
        return (f"cache_l1d: the golden fills no line of the D-cache (its line trace; the "
                f"package traces no MHCR, {MHCR_TRACE_SINCE} does), so every cache_l1d fault is "
                f"masked")
    return None


def draw_valid_lines(prng, n: int, lines: CacheLines, window: Tuple[int, int],
                     with_replacement: bool = True, max_rejections: int = 1000,
                     permanent: bool = False, note: Optional[str] = None
                     ) -> List[Tuple[str, int, int, Dict[str, int]]]:
    """n cache faults over the lines valid at their cycle (cache_lines:
    valid), clean or dirty: the (line, cycle) pair uniform over every
    cycle of `window` of every line valid after that cycle's rising edge,
    then the bit uniform over the line's bits (a stuck-at: the window's
    first cycle, the line uniform among those valid then). A cycle with N
    valid lines is drawn N times as often as one with a single line, as a
    physical upset uniform over the bits and the time is; hfim 1.25.1 drew
    the cycle uniform and then the line, which gave the cycles with few
    valid lines more weight (RTL_MEASUREMENT_VERSION 7). Each is (word name,
    bit, cycle, {line, set, way, byte, tag, address}), with, on a cache
    with dirty bits (the D-cache, hfim-sim-rtl 0.8.0), the bit of the byte
    and whether the line is dirty then. `note` says, when no line is valid,
    why (the golden's MHCR, dcache_warning). Draw order: (line, cycle), bit."""
    lo, hi = int(window[0]), int(window[1])
    if hi < lo:
        raise PlanRefused(f"the injection window [{lo}, {hi}] is empty")
    # The cycles of the window with a valid line, as disjoint spans.
    spans = sorted((max(lo, a), min(hi, b)) for v in lines.valid.values() for a, b, _ in v
                   if a <= hi and b >= lo)
    merged: List[List[int]] = []
    for a, b in spans:
        if merged and a <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    if not merged:
        raise PlanRefused(
            f"cache_lines: valid: no line of the {lines.key} cache is valid at any cycle of the "
            f"injection window ({lo} to {hi}) in the golden, so every fault there is masked"
            + (f" ({note})" if note else "")
            + ". Draw over every line with cache_lines: all.")
    if lines.cells is None:
        raise PlanRefused(
            f"cache_lines: valid: the package gives no layout of the {lines.key} cache's lines "
            f"in its data array (the golden's cache_trace layout), so a valid line has no bits "
            f"to draw. Draw over every line with cache_lines: all.")
    if permanent and merged[0][0] != lo:
        raise PlanRefused(
            f"cache_lines: valid: a stuck-at holds from the window's first cycle ({lo}), at "
            f"which no line of the {lines.key} cache is valid in the golden. Use cache_lines: all.")
    # Each line's spans in the window, in line order: the (line, cycle)
    # pairs, one after the other. Uniform over (bit, cycle) only if every
    # line has as many bits, as the caches of these designs do.
    if len({lines.line_bits(w) for w in range(lines.ways)}) > 1:
        raise PlanRefused(f"cache_lines: valid: the ways of the {lines.key} cache have lines of "
                          f"different widths; draw over every line with cache_lines: all.")
    segments = [(line, max(lo, a), min(hi, b), tag) for line, v in sorted(lines.valid.items())
                for a, b, tag in sorted(v) if a <= hi and b >= lo]
    starts, total = [], 0
    for _, a, b, _ in segments:
        starts.append(total)
        total += b - a + 1
    faults: List[Tuple[str, int, int, Dict[str, int]]] = []
    seen = set()
    rejected = 0
    while len(faults) < n:
        if permanent:
            cycle = lo
            valid = lines.valid_at(cycle)
            line, tag = valid[prng.randint(0, len(valid) - 1)]
        else:
            k = prng.randint(0, total - 1)
            i = bisect.bisect_right(starts, k) - 1
            line, a, _, tag = segments[i]
            cycle = a + k - starts[i]
        bit = prng.randint(0, lines.line_bits(line) - 1)
        name, word_bit, byte = lines.word(line, bit)
        fault = (name, word_bit, cycle)
        if not with_replacement:
            if fault in seen:
                rejected += 1
                if rejected >= max_rejections:
                    raise PlanRefused(
                        f"sampling_with_replacement: false could not draw a new fault after "
                        f"{max_rejections} duplicates; allow replacement.")
                continue
            seen.add(fault)
        rejected = 0
        set_, way = divmod(line, lines.ways)
        where = {"line": line, "set": set_, "way": way, "byte": byte, "tag": tag,
                 "address": lines.address(line, tag)}
        if lines.dirty is not None:
            where.update(bit=bit % 8, dirty=lines.dirty_at(line, cycle))
        faults.append(fault + (where,))
    return faults


def draw_memory(prng, n: int, span: Tuple[int, int], size: int, bits: int, window: Tuple[int, int],
                with_replacement: bool = True, max_rejections: int = 1000,
                permanent: bool = False, multi_bit_count: int = 1,
                unread: Optional[Collection[int]] = None) -> List[Tuple[int, Tuple[int, ...], int]]:
    """n memory faults (address, bits, cycle): the address uniform over the
    accesses of `size` bytes aligned to it in `span` [start, end) (as on
    QEMU, MemoryCampaign._draw_aligned_address), the bits uniform below
    `bits` (8 * size, or a narrower bit_width), the cycle uniform in
    `window` (inclusive; a stuck-at starts at its first cycle). An access in
    `unread` (prune_unread_memory) is left out. Draw order: address, bits,
    cycle."""
    lo, hi = int(window[0]), int(window[1])
    if hi < lo:
        raise PlanRefused(f"the injection window [{lo}, {hi}] is empty")
    first = (span[0] + size - 1) // size * size
    count = (span[1] // size * size - first) // size
    if count <= 0:
        raise PlanRefused(f"the memory window 0x{span[0]:x}-0x{span[1]:x} holds no aligned "
                          f"access of memory_access_size {size}")
    unread = set(unread or ())
    live = None
    if unread:
        live = [a for a in (first + i * size for i in range(count)) if a not in unread]
        if not live:
            raise PlanRefused(
                "prune_unread_memory: the golden reads no word of the memory window; every "
                "fault there is masked. Choose another window, or drop prune_unread_memory.")
    faults: List[Tuple[int, Tuple[int, ...], int]] = []
    seen = set()
    rejected = 0
    while len(faults) < n:
        k = prng.randint(0, (len(live) if live is not None else count) - 1)
        address = live[k] if live is not None else first + k * size
        if multi_bit_count == 1:
            picked: Tuple[int, ...] = (prng.randint(0, bits - 1),)
        else:
            chosen = set()
            while len(chosen) < multi_bit_count:
                chosen.add(prng.randint(0, bits - 1))
            picked = tuple(sorted(chosen))
        fault = (address, picked, lo if permanent else prng.randint(lo, hi))
        if not with_replacement:
            if fault in seen:
                rejected += 1
                if rejected >= max_rejections:
                    raise PlanRefused(
                        f"sampling_with_replacement: false could not draw a new fault after "
                        f"{max_rejections} duplicates; widen the window or allow replacement.")
                continue
            seen.add(fault)
        rejected = 0
        faults.append(fault)
    return faults


def unread_accesses(ram_trace: Optional[Dict[str, Any]], span: Tuple[int, int],
                    size: int) -> Optional[FrozenSet[int]]:
    """The aligned accesses of `size` bytes in `span` none of whose bytes
    the golden reads (its ram_trace, hfim-sim-rtl 0.6.0): a fault there is
    masked at any cycle. None without a trace."""
    if not isinstance(ram_trace, dict) or not isinstance(ram_trace.get("word"), int):
        return None
    word = int(ram_trace["word"])
    read = {int(r[0]) for r in ram_trace.get("reads") or []}
    first = (span[0] + size - 1) // size * size
    out = set()
    for a in range(first, span[1] // size * size, size):
        words = range(a // word * word, a + size, word)
        if not any(w in read for w in words):
            out.add(a)
    return frozenset(out)


def write_csv(path: str, faults: Iterable[Tuple[Any, ...]], target_type: str = FLOP,
              cores: Optional[Sequence[int]] = None) -> None:
    """A faultlist CSV the HFIM replay reads (faultlist_csv): one row per
    fault, instruction_count holding the cycle; `faults` are (name, bit,
    cycle), or (address, bits, cycle) for memory. `cores` (a design of
    several cores) is each row's target_core, in one more column. Written
    whole and renamed: the workers of a fleet campaign each write the same
    list into one campaign directory."""
    faults = [f[:3] for f in faults]
    multi = target_type == MEMORY and any(len(f[1]) > 1 for f in faults)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", newline="") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(CSV_COLUMNS + (("bit_positions",) if multi else ())
                   + (("target_core",) if cores is not None else ()))
        for i, (name, bit, cycle) in enumerate(faults, 1):
            core = (cores[i - 1],) if cores is not None else ()
            if target_type == MEMORY:
                row = (i, cycle, MEMORY, f"0x{int(name):x}", bit[0])
                positions = ";".join(str(b) for b in bit) if len(bit) > 1 else ""
                w.writerow(row + ((positions,) if multi else ()) + core)
            else:
                w.writerow((i, cycle, target_type, name, bit) + core)
    os.replace(tmp, path)


@dataclass(frozen=True)
class Arrivals:
    """The golden's arrivals at the point of injection_mode: breakpoint
    (its record's `arrivals`, hfim-sim-rtl 0.9.0), those in the injection
    window: `window[k]` is (cycle, core) of the k-th, in cycle order and
    core order within a cycle. A row's hit_instance k is the k-th."""
    address: int
    window: Tuple[Tuple[int, int], ...]
    symbol: Optional[str] = None

    def at(self, k: int) -> Tuple[int, int, Tuple[int, ...]]:
        """The k-th arrival: its cycle, its core and every core that arrives
        on that cycle (harts_at_pc)."""
        cycle, core = self.window[int(k)]
        return cycle, core, tuple(c for cy, c in self.window if cy == cycle)


def arrivals_of(record: Any) -> Optional[Arrivals]:
    """The Arrivals the golden's trace.json rtl.arrivals holds, or None."""
    if not isinstance(record, dict) or not isinstance(record.get("window"), list):
        return None
    return Arrivals(int(str(record["address"]), 0),
                    tuple((int(c), int(k)) for c, k in record["window"]),
                    record.get("symbol"))


def core_problem(core: Optional[int], design_cores: int,
                 candidates: Optional[Sequence[int]] = None) -> Optional[str]:
    """Why a row's target_core cannot run on this design and campaign, or
    None: a core of the design (0 to design_cores - 1; a single-core design
    takes 0 or a blank) and one the campaign's target_core allows."""
    if core is None:
        return None
    if not 0 <= int(core) < max(1, design_cores):
        return (f"target_core {core} is not a core of the design (it has "
                f"{'one core, 0' if design_cores <= 1 else f'{design_cores} cores, 0 to {design_cores - 1}'})")
    if candidates and int(core) not in candidates:
        return (f"target_core {core} is not one the campaign's target_core allows "
                f"({list(candidates)})")
    return None


def check_replay(faults, targets: Sequence[Target], golden_cycles: Optional[int],
                 fam: str = FLOP, ram: Optional[Tuple[int, int]] = None,
                 size: int = 1, design_cores: int = 1,
                 candidates: Optional[Sequence[int]] = None,
                 arrivals: Optional[Arrivals] = None, arriving: bool = False) -> List[str]:
    """The problems of a faultlist on this design, one per row (empty: it
    runs). Each row is of the campaign's family `fam` and names a state
    element of the design (flop), an ISA register x1..x31 the package tags
    (register) or an access of `size` bytes inside the RAM `ram` (base,
    size) (memory); its bits lie inside it and its cycle is one the golden
    reaches. Its target_core is a core of the design and one of the
    campaign's `candidates` (core_problem). With `arrivals`
    (injection_mode: breakpoint) a row holds the point's address and an
    arrival of the golden's window (hit_instance below their count), never
    redrawn; with `arriving` (target_core: arriving) a target_core it states
    is that arrival's core."""
    by_name = {t.name: t for t in targets}
    first = cores_of(targets)[:1]
    by_reg = {t.arch_reg: t for t in targets if t.arch_reg
              and (not first or t.core == first[0])}
    problems = []
    memories = {t.name: t for t in targets if t.memory}
    for f in faults:
        where = f"injection {f.index + 1}"
        name = str(f.target_name)
        bits = f.bit_positions or [f.bit_position]
        why = core_problem(getattr(f, "target_core", None), design_cores, candidates)
        if why:
            problems.append(f"{where}: {why}")
            continue
        if f.target_type != fam:
            hint = (" (a row of a state element is a flop row: target_type flop)"
                    if f.target_type == REGISTER and name in by_name else "")
            problems.append(f"{where}: a {f.target_type} row in a fault: {fam} campaign{hint}")
            continue
        if fam == MEMORY:
            try:
                address = int(name, 0)
            except ValueError:
                problems.append(f"{where}: {name!r} is not an address")
                continue
            base, length = ram or (0, 0)
            if address % size or not base <= address <= base + length - size:
                problems.append(f"{where}: the {size}-byte access at 0x{address:x} is not aligned "
                                f"inside the RAM 0x{base:x}-0x{base + length - 1:x}")
            elif any(not 0 <= int(b) < 8 * size for b in bits) or len(set(bits)) != len(bits):
                problems.append(f"{where}: bits {list(bits)} not each once inside the {size}-byte "
                                f"access")
        elif fam in CACHES or (fam == FLOP and _WORD.search(name) and _WORD.sub("", name) in memories):
            # A word of a memory of the design: memory[index].
            m = re.match(r"^(.*)\[(\d+)\]$", name)
            t = memories.get(m.group(1)) if m else None
            if t is None or (fam in CACHES and t.family != fam):
                problems.append(f"{where}: {name!r} is not a word of a memory of family {fam}"
                                if fam in CACHES else f"{where}: {name!r} is not a memory word")
            elif int(m.group(2)) >= t.depth:
                problems.append(f"{where}: {name}: {t.name} has {t.depth} words")
            elif len(bits) != 1 or not 0 <= int(bits[0]) < t.width:
                problems.append(f"{where}: bit {list(bits)} not one bit inside {name} (width "
                                f"{t.width})")
        else:
            t = (by_reg.get(name) if fam == REGISTER else by_name.get(name))
            if t is None:
                what = ("an ISA register (x1..x31) the package tags" if fam == REGISTER
                        else "a state element of the design")
                problems.append(f"{where}: {f.target_type} {f.target_name!r} is not {what}")
                continue
            if len(bits) != 1:
                problems.append(f"{where}: {len(bits)} bits; the RTL testbench writes one bit "
                                f"per fault")
            elif not 0 <= int(bits[0]) < t.width:
                problems.append(f"{where}: bit {bits[0]} outside {t.name} (width {t.width})")
        if arrivals is not None:
            # A breakpoint row: the point's address and the hit, pinned.
            pc, k = int(f.instruction_count), int(getattr(f, "hit_instance", 0) or 0)
            what = f" ({arrivals.symbol})" if arrivals.symbol else ""
            if pc != arrivals.address:
                problems.append(f"{where}: address 0x{pc:x} is not the campaign's point "
                                f"0x{arrivals.address:x}{what}, the one the golden records "
                                f"arrivals at")
            elif not 0 <= k < len(arrivals.window):
                problems.append(f"{where}: hit_instance {k} is not an arrival of the golden at "
                                f"0x{pc:x}{what}: it has {len(arrivals.window)} in the "
                                f"injection window (0 to {len(arrivals.window) - 1}); a row "
                                f"is never redrawn")
            elif (getattr(f, "recorded_cycle", None) is None
                  and getattr(f, "recorded_arrival_core", None) is not None
                  and int(f.recorded_arrival_core) != arrivals.at(k)[1]):
                # An arrival_core without a cycle: a list another backend
                # ran (QEMU), whose arrival k need not be this core's.
                problems.append(
                    f"{where}: the row records arrival_core {f.recorded_arrival_core} and no "
                    f"cycle: the list comes from another backend (QEMU), where arrival {k} "
                    f"can be another core's; this golden's arrival {k} is core "
                    f"{arrivals.at(k)[1]}. Leave arrival_core blank"
                    + (" (and target_core, which target_core: arriving takes from the "
                       "arrival)" if arriving else "")
                    + f" to run the row at this golden's arrival {k}")
            elif (getattr(f, "recorded_cycle", None) is not None
                  and int(f.recorded_cycle) != arrivals.at(k)[0]) or (
                    getattr(f, "recorded_arrival_core", None) is not None
                    and int(f.recorded_arrival_core) != arrivals.at(k)[1]):
                problems.append(
                    f"{where}: the row was run at arrival {k} on cycle {f.recorded_cycle}, core "
                    f"{f.recorded_arrival_core}; this golden's arrival {k} is cycle "
                    f"{arrivals.at(k)[0]}, core {arrivals.at(k)[1]}: another golden (a rebuilt "
                    f"ELF or package), so the row would run at another instant")
            elif arriving and getattr(f, "target_core", None) is not None \
                    and int(f.target_core) != arrivals.at(k)[1]:
                problems.append(f"{where}: target_core {f.target_core} is not the core of "
                                f"arrival {k} ({arrivals.at(k)[1]}), which target_core: "
                                f"arriving injects")
            continue
        # The golden ends on the cycle of its exit write: a fault lands at
        # the latest on the cycle before.
        cycle = int(f.instruction_count)
        if cycle < 0 or (golden_cycles is not None and cycle >= golden_cycles):
            problems.append(f"{where}: cycle {cycle} outside the golden run (0 to "
                            f"{golden_cycles - 1 if golden_cycles is not None else '?'})")
    return problems
