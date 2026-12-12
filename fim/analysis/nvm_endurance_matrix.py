# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""NVM endurance matrix - compare NVMain endurance models / NVM techs.

Walks the results directory of the campaign repository (the one `hfim run`
writes and `hfim runs fetch` fills: HFIM_RESULTS_DIR, else ./results) for a
set of wearstorm campaigns that share
the same workload (seed + benchmark + n) but differ in NVMain
config. Reports per-config:
  - stats.log size (proxy for model granularity)
  - totalWrites / worstCaseEndurance / cellsWrittenOnce
  - read request count (sanity check workload determinism)

Designed to surface the per-model write-distribution signal that
outcome-column counts alone hide (every wearstorm injection
classifies the same way because the gem5 teardown-segfault
dominates the outcome column - the real signal is in NVMain
stats files at injection level).

CLI:
    python3 -m fim.analysis.nvm_endurance_matrix \
        --campaign STT-MRAM_BitModel:wearstorm_riscv64_20260524_124117_020187 \
        --campaign PCM-MLC_BitModel:wearstorm_riscv64_20260524_124857_250691 \
        ...

Or with --auto-discover, walks the latest wearstorm campaign per
runtime-detected NVMain config family.
"""

from __future__ import annotations

import argparse
import csv
import os
import re
from collections import OrderedDict
from pathlib import Path

from fim.analysis.csv_io import ensure_injections_field_limit


# Where campaign results live: hfim's own results location, the same rule
# as `hfim report` and `hfim results list` (HFIM_RESULTS_DIR, else ./results
# of the campaign repository). It never reads another checkout: a campaign
# that ran on a Server comes here with `hfim runs fetch`.
def _default_results_dir() -> Path:
    from fim.core.results_view import results_dir_default
    return Path(results_dir_default()).expanduser()


def _read_outcomes(camp: Path) -> dict:
    ensure_injections_field_limit()
    rows = list(csv.DictReader((camp / "injections.csv").open()))
    counts: dict = {}
    for r in rows:
        counts[r["outcome"]] = counts.get(r["outcome"], 0) + 1
    return counts


def _find_endurance_injection(camp: Path) -> Path | None:
    """Pick the injection whose NVMainStats.log is non-trivial.
    For wearstorm campaigns, that's usually the row tagged
    outcome=stuck_after_wear (the one that ran long enough to
    matter). Fall back to the largest stats file when no
    stuck_after_wear row exists.
    """
    ensure_injections_field_limit()
    rows = list(csv.DictReader((camp / "injections.csv").open()))
    candidates = []
    for r in rows:
        iid = r["injection_id"].zfill(4)
        stats = camp / f"injection_{iid}" / "NVMainStats.log"
        if stats.is_file() and stats.stat().st_size > 0:
            candidates.append((stats.stat().st_size, r["outcome"], stats))
    if not candidates:
        return None
    # Prefer stuck_after_wear; otherwise largest stats file.
    stuck = [c for c in candidates if c[1] == "stuck_after_wear"]
    pick = max(stuck) if stuck else max(candidates)
    return pick[2]


def _extract(text: str, pat: str, default: str = "-") -> str:
    m = re.search(pat + r"\s+([-\d.e+]+)", text, re.IGNORECASE)
    return m.group(1) if m else default


def report_campaign(label: str, camp: Path) -> dict:
    """Build a per-campaign metrics row."""
    outcomes = _read_outcomes(camp)
    stats_path = _find_endurance_injection(camp)
    stats_kb = 0
    metrics = {
        "totalWrites": "-",
        "worstCaseEndurance": "-",
        "cellsWrittenOnce": "-",
        "totalReadRequests": "-",
        "faultCorrectedCount": "-",
    }
    if stats_path is not None:
        stats_kb = stats_path.stat().st_size // 1024
        text = stats_path.read_text()
        for k in list(metrics.keys()):
            metrics[k] = _extract(text, k)
    return {
        "label": label,
        "campaign": camp.name,
        "outcomes": outcomes,
        "stats_kb": stats_kb,
        **metrics,
    }


def print_table(rows: list[dict]) -> None:
    """Tabular per-row metrics."""
    headers = [
        ("label", 26),
        ("stats_kb", 9),
        ("worstCaseEndurance", 21),
        ("totalReadRequests", 18),
        ("outcomes", 0),
    ]
    print(" ".join(f"{h:<{w}}" if w else h for h, w in headers))
    print("-" * 100)
    for r in rows:
        cells = [
            f"{str(r['label']):<26}",
            f"{str(r['stats_kb']):<9}",
            f"{str(r['worstCaseEndurance']):<21}",
            f"{str(r['totalReadRequests']):<18}",
            str(r["outcomes"]),
        ]
        print(" ".join(cells))


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--results-dir", type=Path, default=_default_results_dir(),
        help="where campaigns live (default: $HFIM_RESULTS_DIR or results)",
    )
    p.add_argument(
        "--campaign", action="append", default=[],
        metavar="LABEL:CAMPAIGN_DIR_NAME",
        help="Explicit per-label campaign mapping (repeatable)",
    )
    return p.parse_args()


def main() -> int:
    args = parse_args()
    pairs: "OrderedDict[str, Path]" = OrderedDict()
    for entry in args.campaign:
        if ":" not in entry:
            print(f"Ignoring malformed --campaign {entry!r} (need LABEL:DIR)")
            continue
        label, cid = entry.split(":", 1)
        pairs[label] = args.results_dir / cid
    if not pairs:
        print("No campaigns specified. Pass --campaign LABEL:DIRNAME")
        return 2
    rows = []
    for label, camp in pairs.items():
        if not camp.is_dir():
            print(f"  SKIP missing: {label} -> {camp}")
            continue
        rows.append(report_campaign(label, camp))
    print_table(rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
