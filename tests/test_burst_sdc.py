# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Multi-fault burst-mode SDC comparison.

The offline tests are pure-function tests on the burst_sdc module.
The live test walks the campaign results directory.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

import pytest

from fim.analysis.burst_sdc import (
    BurstComparisonError,
    BurstReport,
    compare_burst_campaigns,
    compute_sdc_rate,
    infer_multi_bit_count,
    load_campaign,
)
from fim.analysis.classifier import SILICON_OUTCOMES
from conftest import (  # noqa: E402
    CAMPAIGN_MISSING_REASON,
    campaign_results as _campaign_results,
    campaign_recipe,
    campaign_repo as _campaign_repo,
)


def _row(outcome: str) -> dict:
    return {"outcome": outcome}


def test_sdc_rate_denominator():
    """FAIL* denominator. Framework-failure rows excluded."""
    # Two SDC out of five silicon-outcome rows = 0.4.
    rows = [
        _row("sdc"), _row("sdc"), _row("masked"),
        _row("crash"), _row("timeout"),
    ]
    assert compute_sdc_rate(rows) == pytest.approx(0.4)

    # Adding infrastructure_failure / unknown rows must NOT shift
    # the denominator.
    rows_with_infra = rows + [
        _row("infrastructure_failure"), _row("unknown"), _row(""),
    ]
    assert compute_sdc_rate(rows_with_infra) == pytest.approx(0.4)

    with pytest.raises(ValueError):
        compute_sdc_rate([])

    with pytest.raises(ValueError):
        compute_sdc_rate([_row("infrastructure_failure"), _row("unknown")])


def test_compare_burst_shape():
    """Per-count rate + delta + monotonicity flag."""
    # 10 rows per count, SDC fraction climbs 0.1 -> 0.3 -> 0.6.
    def make(sdc_n: int) -> list[dict]:
        return ([_row("sdc")] * sdc_n
                + [_row("masked")] * (10 - sdc_n))

    report = compare_burst_campaigns({
        1: make(1),
        2: make(3),
        4: make(6),
    })
    assert isinstance(report, BurstReport)
    assert report.per_count_rate[1] == pytest.approx(0.1)
    assert report.per_count_rate[2] == pytest.approx(0.3)
    assert report.per_count_rate[4] == pytest.approx(0.6)
    assert report.delta_vs_base[2] == pytest.approx(0.2)
    assert report.delta_vs_base[4] == pytest.approx(0.5)
    assert report.sample_sizes == {1: 10, 2: 10, 4: 10}
    assert report.is_monotone_non_decreasing is True

    # Non-monotone case: rate dips at count=4.
    report_dip = compare_burst_campaigns({
        1: make(1),
        2: make(6),
        4: make(3),
    })
    assert report_dip.is_monotone_non_decreasing is False


def test_compare_rejects_mismatch():
    """Validator rejects mismatched seeds, too-small samples,
    and missing baseline."""
    def make(sdc_n: int, total: int = 10) -> list[dict]:
        return ([_row("sdc")] * sdc_n
                + [_row("masked")] * (total - sdc_n))

    # Missing count=1 baseline.
    with pytest.raises(BurstComparisonError, match="baseline"):
        compare_burst_campaigns({2: make(3), 4: make(6)})

    # Too few samples after FAIL* filtering.
    with pytest.raises(BurstComparisonError, match="silicon-outcome"):
        compare_burst_campaigns({
            1: make(1, total=5),  # only 5 silicon-side rows
            2: make(3),
        })

    # Seed mismatch across metadata.
    with pytest.raises(BurstComparisonError, match="seed mismatch"):
        compare_burst_campaigns(
            {1: make(1), 2: make(3)},
            metadata_by_count={1: {"seed": 7}, 2: {"seed": 11}},
        )

    # Matched seeds pass.
    ok = compare_burst_campaigns(
        {1: make(1), 2: make(3)},
        metadata_by_count={1: {"seed": 7}, 2: {"seed": 7}},
    )
    assert ok.per_count_rate[1] == pytest.approx(0.1)


# Validator floor (compare_burst_campaigns min_samples default). A
# campaign below it can only ever produce a skip, so the selector must
# not let a later 3-row smoke run displace a 20-row one.
_MIN_SAMPLES = 10


def _landed_silicon_rows(rows: list[dict]) -> int:
    """Rows that carry evidence: a silicon-side outcome AND a fault that
    actually changed the target. A row whose faulty_value equals its
    original_value never injected anything (for example every row
    reading 0x0 -> 0x0 and reporting 'masked'); such a
    campaign is a no-op, not a baseline.
    """
    return sum(
        1 for r in rows
        if r.get("outcome") in SILICON_OUTCOMES
        and r.get("faulty_value") != r.get("original_value")
    )


def _find_fibonacci_burst_campaigns() -> dict[int, Path]:
    """Walk the campaign results for one fibonacci gem5 register campaign
    per multi_bit_count value. Returns {count: campaign_dir}.

    Per count the NEWEST campaign carrying at least _MIN_SAMPLES
    silicon-outcome rows whose fault actually landed wins. Only when
    no campaign at that count reaches the floor does the plain newest
    one win, so the skip-with-recipe still names what exists.
    """
    base = _campaign_results()
    if base is None or not base.is_dir():
        return {}
    by_count: dict[int, Path] = {}
    # (reaches validator floor, mtime) - tuple order makes a qualifying
    # campaign beat any non-qualifying one regardless of age.
    by_count_key: dict[int, tuple[bool, float]] = {}
    for camp in base.glob("fibonacci*_riscv64_*"):
        csv_path = camp / "injections.csv"
        if not csv_path.is_file():
            continue
        try:
            with csv_path.open() as fh:
                rows = list(csv.DictReader(fh))
        except (OSError, csv.Error):
            continue
        # Only register-target campaigns; cache campaigns have a
        # different masking profile and shouldn't be mixed.
        if not any(r.get("target_type") == "register" for r in rows):
            continue
        meta_path = camp / "metadata.json"
        try:
            meta = json.loads(meta_path.read_text()) if meta_path.is_file() else {}
        except (OSError, json.JSONDecodeError):
            meta = {}
        count = infer_multi_bit_count(rows, meta)
        key = (_landed_silicon_rows(rows) >= _MIN_SAMPLES, camp.stat().st_mtime)
        if count not in by_count_key or key > by_count_key[count]:
            by_count[count] = camp
            by_count_key[count] = key
    return by_count


@pytest.mark.live_simulator
def test_live_burst_delta():
    """On matched-seed fibonacci campaigns at counts {1, 2}
    (and ideally 4), the SDC delta is non-zero.

    Skip-with-recipe when fewer than two counts are available OR the
    sample size is below the validator threshold. Only an actual
    no-signal result fails.
    """
    found = _find_fibonacci_burst_campaigns()
    counts = sorted(found.keys())
    have_baseline_and_one_more = 1 in found and len(counts) >= 2
    if not have_baseline_and_one_more:
        pytest.skip(
            "Needs at least two matched-seed fibonacci register "
            "campaigns at distinct multi_bit_count values (one MUST be "
            "count=1). For each count:\n"
            + "\n".join(campaign_recipe("fibonacci", f"burst{n}_riscv64",
                                         simulator_backend="gem5",
                                         target_types=["register"],
                                         num_injections=20, seed=7,
                                         multi_bit_count=n)
                        for n in (1, 2, 4))
            + f"\nCurrently found counts={counts}."
        )

    campaigns_by_count: dict[int, list[dict]] = {}
    metadata_by_count: dict[int, dict] = {}
    for count, camp in found.items():
        rows, meta = load_campaign(camp)
        campaigns_by_count[count] = rows
        metadata_by_count[count] = meta

    try:
        report = compare_burst_campaigns(
            campaigns_by_count,
            metadata_by_count=metadata_by_count,
        )
    except BurstComparisonError as exc:
        pytest.skip(
            f"Matched campaigns exist but validator refused: "
            f"{exc}. Re-run with -n >= 10 per count and matched seed."
        )

    # Find the smallest non-baseline count and assert a measurable
    # delta. Sign is not constrained: gem5 may show >= or <= depending
    # on masking; either is a paper-grade signal, only 'no signal at
    # all' fails.
    non_base = sorted(c for c in report.per_count_rate.keys() if c != 1)
    assert non_base, "Lost the non-baseline count after validation"
    second = non_base[0]
    delta = report.delta_vs_base[second]
    assert abs(delta) > 0.0, (
        f"No SDC-rate delta detected between count=1 "
        f"({report.per_count_rate[1]:.3f}) and count={second} "
        f"({report.per_count_rate[second]:.3f}); "
        f"samples={report.sample_sizes}. Either single-bit truly "
        f"dominates at these counts, or the seeds collapsed onto "
        f"identical injection points - check the faultlist."
    )
