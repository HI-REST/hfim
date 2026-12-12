# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Multi-fault burst-mode SDC comparison.

Reusable analysis helper for the validation claim "single-bit
faults dominate." Loads matched-seed gem5 campaigns at different
multi_bit_count settings and reports the SDC-rate delta + monotonicity.

The denominator follows FAIL* (Goloubeva et al.): SDC, MASKED,
DETECTED, CRASH, TIMEOUT all count as silicon-side outcomes;
INFRASTRUCTURE_FAILURE and UNKNOWN are framework failures and are
excluded.
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional


# Derived from the Outcome enum (single source of truth).
from fim.analysis.classifier import SILICON_OUTCOMES  # noqa: E402
from fim.analysis.csv_io import ensure_injections_field_limit  # noqa: E402


class BurstComparisonError(ValueError):
    """Raised when compare_burst_campaigns refuses a comparison."""


@dataclass
class BurstReport:
    """Result of comparing matched-seed campaigns at multiple
    multi_bit_count settings.
    """
    per_count_rate: Dict[int, float] = field(default_factory=dict)
    delta_vs_base: Dict[int, float] = field(default_factory=dict)
    sample_sizes: Dict[int, int] = field(default_factory=dict)
    is_monotone_non_decreasing: bool = False
    base_count: int = 1


def compute_sdc_rate(rows: List[dict]) -> float:
    """SDC rate over silicon-side outcomes.

    Numerator: rows whose outcome == "sdc".
    Denominator: rows whose outcome is in SILICON_OUTCOMES.
    Framework-failure rows (infrastructure_failure / unknown / empty)
    are excluded entirely.

    Raises ValueError on empty input or zero valid samples.
    """
    if not rows:
        raise ValueError("compute_sdc_rate: empty input")
    valid = [r for r in rows if r.get("outcome") in SILICON_OUTCOMES]
    if not valid:
        raise ValueError(
            "compute_sdc_rate: zero rows with a silicon-side outcome "
            f"(saw {sorted({r.get('outcome') for r in rows})})"
        )
    sdc = sum(1 for r in valid if r["outcome"] == "sdc")
    return sdc / len(valid)


def compare_burst_campaigns(
    campaigns_by_count: Dict[int, List[dict]],
    metadata_by_count: Optional[Dict[int, dict]] = None,
    min_samples: int = 10,
) -> BurstReport:
    """Compare matched-seed campaigns at distinct multi_bit_count
    settings.

    `campaigns_by_count` maps `multi_bit_count -> rows`. Must include
    the count=1 baseline. `metadata_by_count` (when supplied) maps
    `multi_bit_count -> metadata.json dict`; seeds must agree across
    all counts.

    Raises BurstComparisonError if:
    - the count=1 baseline is missing,
    - any campaign has < min_samples rows passing the FAIL* filter,
    - any two metadata entries disagree on `seed`.
    """
    if 1 not in campaigns_by_count:
        raise BurstComparisonError(
            "missing count=1 baseline (got counts="
            f"{sorted(campaigns_by_count.keys())})"
        )

    if metadata_by_count:
        seeds = {c: m.get("seed") for c, m in metadata_by_count.items()
                 if m.get("seed") is not None}
        unique_seeds = set(seeds.values())
        if len(unique_seeds) > 1:
            raise BurstComparisonError(
                f"seed mismatch across counts: {seeds}"
            )

    report = BurstReport(base_count=1)
    for count, rows in sorted(campaigns_by_count.items()):
        valid = [r for r in rows if r.get("outcome") in SILICON_OUTCOMES]
        if len(valid) < min_samples:
            raise BurstComparisonError(
                f"count={count} has {len(valid)} silicon-outcome rows; "
                f"need at least {min_samples}"
            )
        report.sample_sizes[count] = len(valid)
        report.per_count_rate[count] = compute_sdc_rate(rows)

    base_rate = report.per_count_rate[1]
    for count, rate in report.per_count_rate.items():
        if count == 1:
            continue
        report.delta_vs_base[count] = rate - base_rate

    ordered = [report.per_count_rate[c]
               for c in sorted(report.per_count_rate.keys())]
    report.is_monotone_non_decreasing = all(
        ordered[i] <= ordered[i + 1] for i in range(len(ordered) - 1)
    )
    return report


def load_campaign(campaign_dir: Path) -> tuple[List[dict], dict]:
    """Load (rows, metadata) for a campaign result directory.

    `injections.csv` is required; `metadata.json` is optional but
    needed if compare_burst_campaigns is going to seed-check.
    """
    csv_path = campaign_dir / "injections.csv"
    if not csv_path.is_file():
        raise FileNotFoundError(f"no injections.csv in {campaign_dir}")
    ensure_injections_field_limit()
    with csv_path.open() as fh:
        rows = list(csv.DictReader(fh))

    meta_path = campaign_dir / "metadata.json"
    metadata: dict = {}
    if meta_path.is_file():
        try:
            metadata = json.loads(meta_path.read_text())
        except (OSError, json.JSONDecodeError):
            metadata = {}
    return rows, metadata


def infer_multi_bit_count(rows: List[dict], metadata: dict) -> int:
    """Recover multi_bit_count for a loaded campaign.

    Preference order: metadata.json -> derive from bit_positions
    column (first row that has it). Defaults to 1.
    """
    mbc = metadata.get("multi_bit_count")
    if isinstance(mbc, int) and mbc >= 1:
        return mbc
    for r in rows:
        bp = (r.get("bit_positions") or "").strip()
        if bp:
            return len(bp.split(";"))
    return 1
