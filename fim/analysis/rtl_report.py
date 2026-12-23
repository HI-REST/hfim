# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""What results.txt says of an RTL campaign, and its faultlist_qemu.csv.

An RTL draw is seeded and uniform over every bit of the targets it draws
from and every cycle of the window (fim/core/rtl_plan.draw), so a campaign
of fixed n is a simple random sample: section() gives each outcome's
interval (Wilson; rule of three for an outcome with no event). By default
the draw leaves out the pruned targets, whose faults are masked by
construction (rtl_plan.prune); a rate over the bits drawn from is then
rescaled to every chosen bit, exactly: a non-masked rate times
bits / chosen_bits, from the campaign's rtl_targets.json.

write_qemu_faultlist() writes the rows the testbench placed in the program
(`instret`, openC906) that another backend can run, as a faultlist for a
backend that counts instructions: a register row (xN), a flop row on a
state element tagged with xN, and a memory row (the address and its bits),
with the instructions from fim_init (FaultlistBuilder places them at the
golden's fim_init_icount + instret).
"""
import csv
import json
import logging
import os
from typing import Any, Dict, Iterable, List, Mapping, Optional

logger = logging.getLogger(__name__)

TARGETS_FILE = "rtl_targets.json"
QEMU_FAULTLIST = "faultlist_qemu.csv"
QEMU_COLUMNS = ("injection_id", "instruction_count", "instret", "target_type", "target_name",
                "bit_position", "bit_positions", "rtl_cycle", "rtl_target")


def _row(r: Any) -> Mapping[str, Any]:
    return r.to_dict() if hasattr(r, "to_dict") else r


def _int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def load_targets(out_dir: str) -> Optional[Dict[str, Any]]:
    """The campaign's rtl_targets.json (a seeded draw writes it), or None."""
    try:
        with open(os.path.join(out_dir, TARGETS_FILE)) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def population(targets: Optional[Mapping[str, Any]]) -> Optional[Dict[str, int]]:
    """{chosen_bits, bits}: every bit of the chosen targets, and the bits
    the draw picked from; None without a draw's record."""
    if not targets or not isinstance(targets.get("bits"), int):
        return None
    chosen = targets.get("chosen_bits")
    if not isinstance(chosen, int):
        # A campaign of hfim 1.21: the widths are in its target list.
        width = {t.get("name"): int(t.get("width") or 0) for t in targets.get("targets") or []}
        chosen = sum(width.get(n, 0) for n in targets.get("chosen") or [])
    if chosen <= 0:
        return None
    return {"chosen_bits": chosen, "bits": int(targets["bits"])}


def section(out_dir: str, rows: Iterable[Any], confidence: float = 0.95) -> str:
    """The STATISTICAL SAMPLING block of an RTL campaign's results.txt."""
    from fim.analysis.sampling import interval, outcome_counts, rule_of_three
    rows = [_row(r) for r in rows]
    outcomes = [str(r.get("outcome") or "unknown").strip().lower() for r in rows]
    counts, valid, excluded = outcome_counts(outcomes)
    if valid == 0:
        return ""
    targets = load_targets(out_dir)
    pop = population(targets)
    replay = targets is None
    scale = pop["bits"] / pop["chosen_bits"] if pop else 1.0
    rescale = pop is not None and pop["bits"] < pop["chosen_bits"]
    bar = "-" * 72
    lines = [bar, "  STATISTICAL SAMPLING (fixed n)", bar,
             f"  Valid injections: {valid}" + (f" (+{excluded} framework rows excluded)"
                                               if excluded else ""),
             f"  Intervals:       Wilson at {confidence:.0%} per outcome; rule of three "
             f"(upper bound) for an outcome with no event"]
    if targets and targets.get("population") == "breakpoint":
        lines += breakpoint_population(targets)
    elif pop:
        pruned = pop["chosen_bits"] - pop["bits"]
        if targets.get("registers") and targets.get("target_core"):
            # A design of several cores: one core's registers and bits,
            # then the core, uniform over target_core's.
            cores = targets["target_core"]
            lines.append(f"  Registers:       {len(targets['registers'])} "
                         f"({', '.join(targets['registers'])}) of cores {cores}, "
                         f"{targets.get('bits_per_core')} bits a core")
        lines.append(f"  Bits chosen:     {pop['chosen_bits']}")
        valid_lines = targets.get("lines") if targets.get("cache_lines") == "valid" else None
        if isinstance(valid_lines, dict):
            lines.append(f"  Bits drawn from: the {valid_lines.get('line_bits')} bits of a line "
                         f"valid at the fault's cycle ({valid_lines.get('valid_lines_in_golden')} "
                         f"lines valid at some cycle of the golden)")
        else:
            lines.append(f"  Bits drawn from: {pop['bits']}"
                         + (f" ({pruned} pruned, masked by construction)" if pruned else ""))
        if targets.get("window"):
            lo, hi = targets["window"]
            lines.append(f"  Cycles:          {lo} to {hi}, uniform")
        if targets.get("cache_lines") == "valid":
            # As gem5's cache_lines: valid: the rates are over the faults
            # that hit a line holding data at their cycle, not the array.
            lines.append("  Population:      cache_lines: valid, faults in the lines valid at "
                         "their cycle in the golden (a conditioned population, not the whole "
                         "array)")
        if "mhcr" in targets:
            # The MHCR the golden ran with (hfim-sim-rtl 0.8.0, openC906).
            from fim.core.rtl_plan import mhcr_text
            said = mhcr_text(targets["mhcr"])
            lines.append(f"  MHCR:            {said or 'not traced by the golden'}, measured by the golden")
        if targets.get("warning"):
            lines.append(f"  Warning:         {targets['warning']}")
    elif replay:
        lines.append("  Population:      a replayed faultlist; the rows are a sample only if "
                     "the list was drawn at random")
    head = f"  {'Outcome':<10s} {'Count':>6s} {'p-hat':>8s} {'lower':>8s} {'upper':>8s}"
    if rescale:
        head += f"   {'rescaled':>8s} {'lower':>8s} {'upper':>8s}"
    lines += ["", head]
    reported = [o for o in counts if counts[o] or o in ("masked", "sdc")] + ["failure"]
    for o in reported:
        x = valid - counts["masked"] if o == "failure" else counts[o]
        ci = interval(x, valid, confidence, "wilson")
        line = f"  {o:<10s} {x:>6d} {ci.estimate:>8.5f} {ci.lower:>8.5f} {ci.upper:>8.5f}"
        if rescale:
            if o == "masked":
                # masked over every chosen bit: 1 - (1 - p) x bits / chosen
                vals = (1 - (1 - ci.estimate) * scale, 1 - (1 - ci.lower) * scale,
                        1 - (1 - ci.upper) * scale)
            else:
                vals = (ci.estimate * scale, ci.lower * scale, ci.upper * scale)
            line += f"   {vals[0]:>8.5f} {vals[1]:>8.5f} {vals[2]:>8.5f}"
        if x == 0:
            r3 = rule_of_three(valid, confidence)
            line += f"  (rule of three: <= {r3 * (scale if rescale else 1):.5f})"
        lines.append(line)
    lines.append("  failure: every valid outcome but masked")
    if rescale:
        lines.append(f"  rescaled: the rate over every chosen bit, x {scale:.5f} (bits drawn "
                     f"from / bits chosen) for a failure outcome; the pruned faults are all "
                     f"masked, so the rescaling is exact")
    incomplete = incomplete_rows(out_dir)
    if incomplete:
        shown = ", ".join(str(i) for i in incomplete[:20]) + (", ..." if len(incomplete) > 20 else "")
        lines += ["", f"  Warning:         {len(incomplete)} row{'s' if len(incomplete) != 1 else ''}"
                      f" with an incomplete result (stores pending at the end the testbench "
                      f"could not apply, or on rocket4 a line of observed bytes on its way to "
                      f"the DRAM, observed_pending): injection {shown}; each keeps its "
                      f"class, rtl_evidence/ says what was pending"]
    split = _masked_split(rows)
    if split:
        lines += ["", f"  Masked by state at the end: {split['state_equal']} state equal to the "
                      f"golden's, {split['latent']} latent (some state differs)"
                      + (f", {split['unknown']} not said" if split["unknown"] else "")]
    if any(t.get("core") is not None for t in (targets or {}).get("targets") or []):
        lines.append(f"  {QEMU_FAULTLIST}: not written: a design of several cores counts "
                     f"instructions per core, and an instret does not place a row on a backend "
                     f"that counts them over every hart")
    lines.append("  Adaptive stop (sampling:) is not on RTL yet: num_injections is the sample.")
    return "\n".join(lines) + "\n\n"


def breakpoint_population(targets: Mapping[str, Any]) -> List[str]:
    """What results.txt says of the population of injection_mode:
    breakpoint on RTL (rtl_targets.json population breakpoint)."""
    point = targets.get("point") or {}
    where = point.get("symbol") or point.get("address")
    if point.get("symbol") and point.get("offset"):
        where = f"{where}+{point['offset']}"
    per_core = targets.get("arrivals_per_core")
    regs = targets.get("registers") or []
    out = [f"  Point:           {where} ({point.get('address')}), {targets.get('arrivals')} "
           f"arrivals in the golden's window"
           + (f" (by core: {', '.join(f'{k}: {n}' for k, n in enumerate(per_core))})"
              if isinstance(per_core, list) else ""),
           (f"  Cores:           target_core arriving: each fault on the core of its arrival"
            if targets.get("target_core") == "arriving" else
            f"  Cores:           target_core {targets.get('target_core')}, drawn apart from the "
            f"arriving core"),
           f"  Registers:       {len(regs)} ({', '.join(regs)}), {targets.get('register_bits')} bits "
           f"each"]
    if targets.get("replayed"):
        out.append("  Population:      a replayed faultlist at these arrivals; the rows are a "
                   "sample only if the list was drawn at random")
    else:
        parts = ("arrival x register x bit" if targets.get("target_core") == "arriving"
                 else "arrival x core x register x bit")
        out.append(f"  Population:      {targets.get('faults')} faults ({parts}), each part "
                   f"uniform, drawn as QEMU and the hardware draw a breakpoint campaign")
    return out


def incomplete_rows(out_dir: str) -> List[int]:
    """The injection ids whose evidence says the result is incomplete
    (observed_incomplete, hfim-sim-rtl 0.8.0's observed_pending)."""
    d = os.path.join(out_dir, "rtl_evidence")
    try:
        names = sorted(n for n in os.listdir(d) if n.startswith("injection_") and n.endswith(".json"))
    except OSError:
        return []
    out = []
    for n in names:
        try:
            with open(os.path.join(d, n)) as fh:
                if json.load(fh).get("observed_incomplete"):
                    out.append(int(n[len("injection_"):-len(".json")]))
        except (OSError, ValueError):
            continue
    return out


def _masked_split(rows: List[Mapping[str, Any]]) -> Optional[Dict[str, int]]:
    """masked rows by masked_state (InjectionResult.masked_state); None
    when no row says (a package before hfim-sim-rtl 0.5.0)."""
    split = {"state_equal": 0, "latent": 0, "unknown": 0}
    for r in rows:
        if str(r.get("outcome") or "").strip().lower() != "masked":
            continue
        kind = str(r.get("masked_state") or "")
        split[kind if kind in split else "unknown"] += 1
    return split if split["state_equal"] or split["latent"] else None


def write_qemu_faultlist(out_dir: str, rows: Iterable[Any]) -> Optional[str]:
    """faultlist_qemu.csv: each row on an architectural register (targets
    tagged arch_reg in rtl_targets.json) with an `instret`, as a fault on
    xN that many instructions after the first one of fim_init. None (and
    no file) when there is no such row."""
    targets = load_targets(out_dir)
    if any(t.get("core") is not None for t in (targets or {}).get("targets") or []):
        # A design of several cores: each core counts its own instret, from
        # its own first fim_init (none on a core that never ran it), and a
        # backend that counts instructions counts them over every hart, so
        # no row can be placed there by instret.
        logger.warning("RTL: no %s: a design of several cores counts instructions per core, "
                       "and a row's instret does not place it on a backend that counts them "
                       "over every hart", QEMU_FAULTLIST)
        stale = os.path.join(out_dir, QEMU_FAULTLIST)
        if os.path.isfile(stale):
            os.remove(stale)
        return None
    tagged = [t for t in (targets or {}).get("targets") or [] if t.get("arch_reg")]
    regs = {t.get("name"): t.get("arch_reg") for t in tagged}
    paths = {t.get("arch_reg"): t.get("name") for t in tagged}
    out = []
    for r in (_row(r) for r in rows):
        kind, name, instret = r.get("target_type"), r.get("target_name"), _int(r.get("instret"))
        if instret is None:
            continue
        if kind == "memory":
            row = ("memory", name, "")
        elif kind == "register":
            row = ("register", name, paths.get(name, ""))
        elif kind == "flop" and name in regs:
            row = ("register", regs[name], name)
        else:
            continue
        positions = r.get("bit_positions")
        if isinstance(positions, (list, tuple)):
            positions = ";".join(str(b) for b in positions) if len(positions) > 1 else ""
        out.append((r.get("injection_id"), "", instret, row[0], row[1], r.get("bit_position"),
                    positions or "",
                    r.get("cycle") if r.get("cycle") not in (None, "") else r.get("instruction_count"),
                    row[2]))
    if not out:
        return None
    path = os.path.join(out_dir, QEMU_FAULTLIST)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", newline="") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(QEMU_COLUMNS)
        w.writerows(sorted(out, key=lambda x: _int(x[0]) or 0))
    os.replace(tmp, path)
    return path
