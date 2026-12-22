# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""results.txt: the human summary of a finished campaign.

One writer for the two ways a campaign ends. The sequential runner hands it
its InjectionResult objects; the fleet's consolidate() hands it the rows of
the merged injections.csv, where every field is text. A row is read through
_field(), so both end in the same file.
"""
import math
import os
import time
from typing import Any, Dict, Iterable, List, Mapping, Optional

from fim.analysis.classifier import CORE_OUTCOME_ORDER


def _field(row: Any, name: str) -> Any:
    return row.get(name) if isinstance(row, Mapping) else getattr(row, name, None)


def _outcome(row: Any) -> str:
    outcome = _field(row, 'outcome')
    return outcome.strip().lower() if outcome else 'unknown'


def _seconds(row: Any) -> float:
    try:
        return float(_field(row, 'execution_time') or 0)
    except (TypeError, ValueError):
        return 0.0


def what_ran(spec: Any, ran: Optional[Dict[str, Any]]) -> List[str]:
    """The simulator lines of results.txt: what the campaign's binding
    ran. The campaign's qemu_path and gdb_path keys are empty whenever a
    simulator: pin supplies the binaries, so these lines come from what
    the binding ran, not from those keys."""
    ran = ran if isinstance(ran, dict) else {}
    lines = []
    if ran.get("simulator"):
        where = ", ".join(x for x in (ran.get("form") and f"{ran['form']} form",
                                      ran.get("image") and f"image {ran['image']}") if x)
        lines.append(f"Simulator:       {ran['simulator']}" + (f" ({where})" if where else ""))
    if spec.backend == 'hardware':
        # A hardware run boots no QEMU: the probe it reached.
        probe = spec.probe or 'a probe server started by hand'
        lines.append(f"Probe:           {probe}")
    qemu = None if spec.backend == 'hardware' else (ran.get("qemu_path") or spec.qemu_path)
    if qemu:
        shape = ", ".join(x for x in (ran.get("machine") and f"machine {ran['machine']}",
                                      ran.get("cpu") and f"cpu {ran['cpu']}") if x)
        lines.append(f"QEMU:            {qemu}" + (f" ({shape})" if shape else ""))
    gdb = ran.get("gdb_path") or spec.gdb_path
    if gdb:
        lines.append(f"GDB:             {gdb}")
    return lines or [f"Simulator:       not recorded "
                     f"({spec.simulator_backend or 'qemu'} backend)"]


def write_results_txt(out_dir: str, campaign_id: str, config: Optional[Mapping],
                      rows: Iterable[Any], stats: dict,
                      ran: Optional[Dict[str, Any]] = None,
                      expected: Optional[int] = None,
                      elf_path: Optional[str] = None) -> str:
    """Write <out_dir>/results.txt and return its path.

    `stats` is the outcome distribution (classifier.outcome_statistics),
    `ran` the simulator the campaign resolved, `expected` the injections
    submitted, for a fleet campaign that may have come back short, and
    `elf_path` the ELF the campaign resolved when the configuration names
    none (a Build or the benchmark directory supplied it).
    """
    from fim.campaigns.campaign_view import campaign_spec
    from fim.core.clock_view import injection_clock

    config = config or {}
    spec = campaign_spec(config)
    clock = injection_clock(config)
    rows = list(rows)
    txt_path = os.path.join(out_dir, "results.txt")

    # Compute per-register breakdown
    reg_outcomes = {}
    for r in rows:
        name = _field(r, 'target_name') or 'none'
        if name not in reg_outcomes:
            reg_outcomes[name] = {o: 0 for o in CORE_OUTCOME_ORDER}
        outcome = _outcome(r)
        if outcome in reg_outcomes[name]:
            reg_outcomes[name][outcome] += 1

    # Per-hart breakdown (multicore): which hart each fault landed on.
    # Register faults, and memory faults under memory_per_core (each in
    # its hart's slice). Otherwise memory is shared, a memory fault's row
    # names the first hart without that hart mattering, and counting it
    # would show every memory injection on one core.
    per_core_memory = bool(spec.memory_per_core)
    hart_outcomes = {}
    for r in rows:
        core = _field(r, 'target_core')
        kind = _field(r, 'target_type')
        if core is None or core == '' or not (
                kind == 'register' or (kind == 'memory' and per_core_memory)):
            continue
        key = (int(_field(r, 'target_cluster') or 0), int(core))
        counts = hart_outcomes.setdefault(key, {o: 0 for o in CORE_OUTCOME_ORDER})
        outcome = _outcome(r)
        if outcome in counts:
            counts[outcome] += 1

    # Timing stats
    times = [s for s in (_seconds(r) for r in rows) if s > 0]
    total_time = sum(times) if times else 0

    with open(txt_path, 'w') as f:
        f.write("=" * 72 + "\n")
        f.write(f"  HFIM Campaign Results: {campaign_id}\n")
        f.write("=" * 72 + "\n\n")

        # Campaign info
        f.write(f"  Benchmark:       {spec.benchmark}\n")
        f.write(f"  Architecture:    {spec.arch or 'riscv64'}\n")
        f.write(f"  Fault model:     {spec.fault_model}\n")
        f.write(f"  Injection mode:  {clock.injection_mode}\n")
        f.write(f"  Seed:            {spec.seed}\n")
        short = expected is not None and expected > stats['total']
        f.write(f"  Total:           {stats['total']} injections"
                + (f" of {expected} submitted (partial)" if short else "") + "\n")
        f.write(f"  Duration:        {total_time:.1f}s ({total_time/60:.1f}m)\n")
        if times:
            f.write(f"  Avg per inject:  {total_time/len(times):.2f}s\n")
        f.write("\n")

        # Outcome distribution table
        f.write("-" * 72 + "\n")
        f.write("  OUTCOME DISTRIBUTION\n")
        f.write("-" * 72 + "\n")
        f.write(f"  {'Outcome':<14s} {'Count':>6s} {'Percentage':>10s}\n")
        f.write(f"  {'─'*14} {'─'*6} {'─'*10}\n")
        for outcome_name in CORE_OUTCOME_ORDER:
            if outcome_name in stats:
                count = stats[outcome_name]['count']
                pct = stats[outcome_name]['percentage']
                if count > 0:
                    f.write(f"  {outcome_name.upper():<14s} {count:>6d} {pct:>9.1f}%\n")
        f.write(f"  {'─'*14} {'─'*6} {'─'*10}\n")
        # Silicon percentages are over the valid rows, so they sum to 100
        # there; framework rows are shown as a share of everything.
        valid_total = stats.get('valid_total', stats['total'])
        share = f"{'100.0':>9s}%" if valid_total > 0 else f"{'n/a':>10s}"
        f.write(f"  {'VALID':<14s} {valid_total:>6d} {share}\n")
        f.write(f"  {'TOTAL':<14s} {stats['total']:>6d}\n")
        f.write("\n")

        # DMR effectiveness
        if 'dmr_effectiveness' in stats and stats['dmr_effectiveness'] > 0:
            f.write(f"  DMR Effectiveness: {stats['dmr_effectiveness']:.1f}%\n")
            f.write(f"  (DETECTED / (DETECTED + SDC + CRASH))\n\n")

        # Per-register breakdown (if multiple targets)
        if len(reg_outcomes) > 1:
            f.write("-" * 72 + "\n")
            f.write("  PER-REGISTER BREAKDOWN\n")
            f.write("-" * 72 + "\n")
            f.write(f"  {'Register':<10s} {'MASKED':>7s} {'SDC':>5s} {'DET':>5s} {'CRASH':>6s} {'T/O':>5s} {'Total':>6s}\n")
            f.write(f"  {'─'*10} {'─'*7} {'─'*5} {'─'*5} {'─'*6} {'─'*5} {'─'*6}\n")
            for reg in sorted(reg_outcomes.keys()):
                o = reg_outcomes[reg]
                total = sum(o.values())
                f.write(f"  {reg:<10s} {o['masked']:>7d} {o['sdc']:>5d} {o['detected']:>5d} {o['crash']:>6d} {o['timeout']:>5d} {total:>6d}\n")
            f.write("\n")

        if hart_outcomes:
            from fim.utils.board import core_candidates, hart_name
            # Every hart the campaign could draw, so one that no
            # injection happened to hit shows as 0, not as missing.
            try:
                cluster = spec.target_cluster
                for core in core_candidates(config):
                    hart_outcomes.setdefault(
                        (cluster, core), {o: 0 for o in CORE_OUTCOME_ORDER})
            except (ValueError, TypeError):
                pass
            f.write("-" * 72 + "\n")
            f.write("  PER-HART BREAKDOWN (target_core)\n")
            f.write("-" * 72 + "\n")
            f.write(f"  {'Hart':<18s} {'MASKED':>7s} {'SDC':>5s} {'DET':>5s} {'CRASH':>6s} {'T/O':>5s} {'Total':>6s}\n")
            f.write(f"  {'─'*18} {'─'*7} {'─'*5} {'─'*5} {'─'*6} {'─'*5} {'─'*6}\n")
            for (cluster, core) in sorted(hart_outcomes):
                o = hart_outcomes[(cluster, core)]
                name = hart_name(config, cluster, core)
                label = f"{name} ({cluster}/{core})" if name else f"cluster {cluster} hart {core}"
                f.write(f"  {label:<18s} {o['masked']:>7d} {o['sdc']:>5d} {o['detected']:>5d} "
                        f"{o['crash']:>6d} {o['timeout']:>5d} {sum(o.values()):>6d}\n")
            f.write("\n")

        # Statistical confidence: over the rows that measured the chip
        n = stats.get('valid_total', stats['total'])
        if n > 0:
            z95 = 1.96
            z99 = 2.576
            margin_95 = z95 * math.sqrt(0.25 / n) * 100  # worst case p=0.5
            margin_99 = z99 * math.sqrt(0.25 / n) * 100
            f.write("-" * 72 + "\n")
            f.write("  STATISTICAL CONFIDENCE\n")
            f.write("-" * 72 + "\n")
            f.write(f"  Sample size:     {n}\n")
            f.write(f"  Error margin:    +/-{margin_95:.1f}% at 95% confidence\n")
            f.write(f"                   +/-{margin_99:.1f}% at 99% confidence\n")
            if margin_95 > 5:
                recommended = int(math.ceil(z95**2 * 0.25 / 0.01**2))
                f.write(f"  Recommendation:  {recommended}+ injections for +/-1% at 95%\n")
            f.write("\n")

        if spec.backend == 'rtl':
            # A seeded uniform draw: each outcome's interval, rescaled to
            # every chosen bit when the draw pruned some (rtl_report).
            from fim.analysis.rtl_report import section, write_qemu_faultlist
            try:
                f.write(section(out_dir, rows))
                write_qemu_faultlist(out_dir, rows)
            except (OSError, ValueError, TypeError, KeyError) as e:
                f.write(f"  RTL sampling summary not written: {e}\n\n")

        # Provenance
        f.write("-" * 72 + "\n")
        f.write("  PROVENANCE\n")
        f.write("-" * 72 + "\n")
        f.write(f"  Campaign ID:     {campaign_id}\n")
        f.write(f"  Date:            {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write(f"  Benchmark:       {spec.benchmark}\n")
        elf = elf_path or spec.elf_path
        f.write(f"  ELF:             {os.path.basename(elf) if elf else 'not recorded'}\n")
        f.write(f"  Seed:            {spec.seed}\n")
        f.write(f"  Fault model:     {spec.fault_model}\n")
        f.write(f"  Targets:         {', '.join(spec.target_types or ['register'])}\n")
        for line in what_ran(spec, ran):
            f.write(f"  {line}\n")
        f.write(f"  Injection mode:  {clock.injection_mode}\n")
        f.write(f"  Timeout:         {clock.timeout or 'auto'}s\n")
        f.write("=" * 72 + "\n")

    return txt_path
