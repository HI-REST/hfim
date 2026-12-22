# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""What an RTL campaign may ask for, and the faults it draws.

The RTL backend runs one CPU design in a Verilator testbench (hfim-sim-rtl)
and injects one fault per run into a state element of the design: a
flip-flop, or a word of a register file, named as the design names it
(`reg_pc`, `cpuregs[10]`, or an instance path below the top module such as
`x_cpu_top.x_aq_top_0.x_aq_core.x_aq_rtu_top.x_aq_rtu_retire.retire_vld`).
A target the package tags with an architectural register (targets.json
"arch_reg": "x10") can be named by it as well. The instant is a clock cycle
counted from the release of reset; HFIM's `instruction_count` column holds it.

One package may verilate one design per architecture: the campaign's `arch`
picks the manifest's archs.<arch> entry (design, board, binary, targets);
a campaign that states none gets riscv32 (arch_of).

check_config() runs from validate_config, on the campaign alone.
check_replay() runs on the loaded faultlist rows, before the first injection.
prune() leaves out of the draw the targets whose faults are masked by
construction: dead by parameter (targets.json "dead": "param") and never read
by the golden (its read trace); include_pruned_targets puts them back.
draw() is the seeded draw: uniform over every bit of the targets left and
every cycle of the golden's window.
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
# The architecture a campaign that states no `arch` runs: the only one the
# packages before hfim-sim-rtl 0.4.0 had (PicoRV32).
ARCH = "riscv32"
FAULT_MODELS = frozenset({"single_bit_flip", "bit_flip", "stuck_at_0", "stuck_at_1"})
FLIP_MODELS = frozenset({"single_bit_flip", "bit_flip"})
# A run that reaches this multiple of the golden's cycles is a hang, unless
# the campaign states hang_icount_factor.
DEFAULT_HANG_FACTOR = 10.0
# The faultlist columns a replay needs (FaultSpec.CSV_REQUIRED_COLUMNS).
CSV_COLUMNS = ("injection_id", "instruction_count", "target_type", "target_name", "bit_position")

# sampling: is the adaptive stop; an RTL draw is seeded and uniform, so a
# fixed-n campaign already gets its intervals (results.txt).
SAMPLING_REFUSED = (
    "sampling: the adaptive stop (stopping once an outcome's interval is narrow enough) is "
    "not on the RTL backend yet. The RTL draw is seeded and uniform over bits and cycles, so "
    "a campaign of fixed num_injections already gets its Wilson intervals per outcome (rule "
    "of three for an outcome with no event) in results.txt, STATISTICAL SAMPLING. Remove "
    "sampling: and set num_injections (sampling.margin's Leveugle size: about 385 for "
    "+/-0.05 at 95%).")

# target_registers: [all] is every state element of the design.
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


class PlanRefused(ValueError):
    """The campaign asks the RTL backend for something it does not do."""


@dataclass(frozen=True)
class Target:
    name: str
    width: int
    element: str = "flop"     # flop, or memory_word (a register-file word)
    dead: Tuple[int, ...] = ()            # the bits dead by parameter
    live: Optional[Tuple[int, ...]] = None  # the bits the draw picks from; None: all
    arch_reg: Optional[str] = None         # the ISA register it holds (x10), if any

    @property
    def base(self) -> str:
        """The register file a word belongs to (`cpuregs` of `cpuregs[10]`),
        else the name itself."""
        return _WORD.sub("", self.name)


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
    if (v.fault_target not in (None, "register")) or any(t != "register" for t in v.target_types):
        problems.append(
            f"fault_target/target_types: the RTL backend injects into the design's state "
            f"elements, named in target_registers (target_types: [register]); got "
            f"fault_target={v.fault_target!r}, target_types={list(v.target_types)!r}. Memory "
            f"outside the core, caches and CSRs are not targets of this backend.")
    for name in v.target_registers:
        if not _NAME.match(name):
            problems.append(
                f"target_registers: {name!r} is not a state element name (reg_pc, cpuregs, "
                f"cpuregs[10], an instance path a.b.c, or an architectural register x10).")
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
    if _given(v.multi_bit_count) and int(v.multi_bit_count) != 1:
        problems.append("multi_bit_count: the RTL testbench writes one bit per fault.")
    if _given(v.bit_width):
        problems.append("bit_width: on RTL every bit of each target is drawn; its width is "
                        "the design's.")
    if v.injection_mode not in (None, "icount"):
        problems.append(
            f"injection_mode: {v.injection_mode} is not an RTL clock; the instant is a clock "
            f"cycle (injection_mode: icount, or leave it unstated).")
    if _given(v.injection_icounts):
        problems.append("injection_icounts: list the faults in a faultlist_csv instead "
                        "(instruction_count holds the cycle).")
    cores = v.num_cores if isinstance(v.num_cores, int) else 1
    if cores > 1:
        problems.append(f"num_cores: {cores}; the RTL design has one core.")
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
                      arch_reg=str(t["arch_reg"]) if t.get("arch_reg") else None)
               for t in raw]
    if not targets or any(t.width < 1 for t in targets):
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


def select(targets: Sequence[Target], wanted: Sequence[str]) -> List[Target]:
    """The targets a campaign names: each entry is a target's name, the
    name of a register file for all its words, the architectural register
    a target holds (arch_reg), or `all` for every target."""
    if not wanted or ALL in wanted:
        return list(targets)
    by_name = {t.name: t for t in targets}
    by_reg = {t.arch_reg: t for t in targets if t.arch_reg}
    chosen: Dict[str, Target] = {}
    unknown = []
    for w in wanted:
        if w in by_name:
            hits = [by_name[w]]
        elif w in by_reg:
            hits = [by_reg[w]]
        else:
            hits = [t for t in targets if t.base == w and t.base != t.name]
        if not hits:
            unknown.append(w)
        for t in hits:
            chosen[t.name] = t
    if unknown:
        sample = ", ".join(t.name for t in targets[:8])
        raise PlanRefused(
            f"target_registers: {', '.join(unknown)} is not a state element of the design "
            f"(it has {len(targets)}, such as {sample}; the package's targets.json lists them).")
    return sorted(chosen.values(), key=_order)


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
         permanent: bool = False) -> List[Tuple[str, int, int]]:
    """n faults (target name, bit, cycle): the bit uniform over every bit of
    `targets` (a 32-bit register is drawn 32 times as often as a 1-bit
    flag; a target with `live` bits, over those only), the cycle uniform in
    `window` (inclusive). Draw order: bit, then cycle, from the campaign's
    seeded PRNG."""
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
        total += t.width if t.live is None else len(t.live)
    faults: List[Tuple[str, int, int]] = []
    seen = set()
    rejected = 0
    while len(faults) < n:
        k = prng.randint(0, total - 1)
        i = bisect.bisect_right(starts, k) - 1
        t = targets[i]
        bit = k - starts[i] if t.live is None else t.live[k - starts[i]]
        fault = (t.name, bit, lo if permanent else prng.randint(lo, hi))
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


def write_csv(path: str, faults: Iterable[Tuple[str, int, int]]) -> None:
    """A faultlist CSV the HFIM replay reads (faultlist_csv): one row per
    fault, instruction_count holding the cycle. Written whole and renamed:
    the workers of a fleet campaign each write the same list into one
    campaign directory."""
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", newline="") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(CSV_COLUMNS)
        for i, (name, bit, cycle) in enumerate(faults, 1):
            w.writerow((i, cycle, "register", name, bit))
    os.replace(tmp, path)


def check_replay(faults, targets: Sequence[Target], golden_cycles: Optional[int]) -> List[str]:
    """The problems of a faultlist on this design, one per row (empty: it
    runs). Each row names a target of the design, one bit inside its width
    and a cycle the golden reaches."""
    by_name = {t.name: t for t in targets}
    problems = []
    for f in faults:
        where = f"injection {f.index + 1}"
        t = by_name.get(str(f.target_name))
        if f.target_type != "register" or t is None:
            problems.append(f"{where}: {f.target_type} {f.target_name!r} is not a state element "
                            f"of the design")
            continue
        bits = f.bit_positions or [f.bit_position]
        if len(bits) != 1:
            problems.append(f"{where}: {len(bits)} bits; the RTL testbench writes one bit per fault")
        elif not 0 <= int(bits[0]) < t.width:
            problems.append(f"{where}: bit {bits[0]} outside {t.name} (width {t.width})")
        # The golden ends on the cycle of its exit write: a fault lands at
        # the latest on the cycle before.
        cycle = int(f.instruction_count)
        if cycle < 0 or (golden_cycles is not None and cycle >= golden_cycles):
            problems.append(f"{where}: cycle {cycle} outside the golden run (0 to "
                            f"{golden_cycles - 1 if golden_cycles is not None else '?'})")
    return problems
