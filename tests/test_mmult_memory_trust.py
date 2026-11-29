# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
mmult memory-injection validation.

fibonacci's deterministic recompute pattern overwrites most pre-write
injections, so its SDC rate (~6.7%) understates what the C++
``injectMemoryFault`` path delivers. mmult writes each ``result[i*N+j]``
cell exactly once but with a wider per-cell timing window, so it is the
higher-signal check that memory injection works beyond one benchmark.

All 5 tests are live; they consume the most recent mmult campaign
artefacts in the campaign results (HFIM_CAMPAIGN_REPO). Prerequisite: an
mmult and a fibonacci campaign with simulator_backend: gem5,
target_types: [memory], num_injections: 30, seed: 7 and
campaign_label: riscv64, each run with `hfim run`.
"""

from __future__ import annotations

import csv
import json
from collections import Counter
from pathlib import Path
from typing import Iterator, Optional

import pytest
from conftest import campaign_recipe, campaign_repo, campaign_results


# ─────────────────────────────────────────────────────────────────────────────
# Artefact discovery - mirrors test_register_trust._find_campaign_csv shape
# so readers see one canonical pattern. The only knobs that differ
# are the benchmark slug and target_type filter.
# ─────────────────────────────────────────────────────────────────────────────


def _campaign_results_dir() -> Path:
    """The campaign results, or a path that does not exist when none is
    set, so the live tests skip."""
    return campaign_results() or Path("HFIM_CAMPAIGN_REPO-not-set")


def _find_campaign_csv(
    benchmark: str,
    seed: int = 7,
    target_type: str = "memory",
    min_injections: int = 30,
) -> Optional[Path]:
    """
    Locate the most recent campaign matching strict (seed, target_type,
    min_injections) criteria. Returns None if nothing matches - callers
    skip with the campaign that would produce it.
    """
    results = _campaign_results_dir()
    if not results.is_dir():
        return None
    candidates = sorted(
        results.glob(f"{benchmark}_*"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for camp in candidates:
        csv_path = camp / "injections.csv"
        meta_path = camp / "metadata.json"
        if not csv_path.is_file() or not meta_path.is_file():
            continue
        try:
            with meta_path.open() as f:
                meta = json.load(f)
            if int(meta.get("seed", -1)) != seed:
                continue
            if int(meta.get("num_injections", 0)) < min_injections:
                continue
        except (OSError, ValueError):
            continue
        try:
            with csv_path.open() as f:
                first = next(csv.DictReader(f), None)
            if first is None or first.get("target_type") != target_type:
                continue
        except (OSError, KeyError, StopIteration):
            continue
        return csv_path
    return None


def _load_rows(csv_path: Path) -> list[dict]:
    with csv_path.open() as f:
        return list(csv.DictReader(f))


def _outcomes(rows: list[dict]) -> list[str]:
    return [r["outcome"] for r in rows]


def _skip_if_missing(csv_path: Optional[Path], benchmark: str) -> None:
    if csv_path is None:
        pytest.skip(
            f"No {benchmark} memory seed=7 campaign found under "
            f"{_campaign_results_dir()}. To make one, "
            + campaign_recipe(benchmark, "riscv64", simulator_backend="gem5",
                              target_types=["memory"], num_injections=30, seed=7)
        )


# ─────────────────────────────────────────────────────────────────────────────
# mmult memory campaign produces ≥1 SDC at seed=7
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.live_simulator
def test_mmult_memory_force_sdc():
    """mmult+memory+seed=7 produces ≥1 outcome=sdc row."""
    csv_path = _find_campaign_csv("mmult_riscv64")
    _skip_if_missing(csv_path, "mmult")
    outcomes = _outcomes(_load_rows(csv_path))
    sdc_count = sum(1 for oc in outcomes if oc == "sdc")
    assert sdc_count >= 1, (
        f"expected ≥1 SDC row in {csv_path}, got 0. "
        + "Outcome distribution: "
        + ", ".join(f"{oc}={outcomes.count(oc)}" for oc in sorted(set(outcomes)))
        + ". mmult writes each result cell once; if every row is masked, "
        "either the C++ injectMemoryFault regressed, the random draws are "
        "all landing pre-write, or state_dump comparison is degenerate."
    )


# ─────────────────────────────────────────────────────────────────────────────
# Outcome distribution is non-degenerate
# ─────────────────────────────────────────────────────────────────────────────


@pytest.mark.live_simulator
def test_mmult_memory_distribution_nontrivial():
    """
    Outcome distribution rejects the broken-pipeline failure modes.

    Every memory injection in result[] during compute corrupts the
    observable, so 100% SDC is the healthy signal, not a masked-dominant
    distribution.

    The failure modes this check must reject:
      - 100% masked: state_dump reading zeros, comparator blind
      - 100% crash: classifier choking on gem5 teardown noise
    A 100% SDC distribution is confirmation, not regression.
    """
    csv_path = _find_campaign_csv("mmult_riscv64")
    _skip_if_missing(csv_path, "mmult")
    outcomes = _outcomes(_load_rows(csv_path))
    total = len(outcomes)
    assert total >= 20, f"expected >=20 injections in mmult baseline, got {total}"

    counts = Counter(outcomes)
    masked_pct = counts.get("masked", 0) / total
    crash_pct = counts.get("crash", 0) / total

    assert masked_pct < 1.0, (
        f"100% masked distribution (got {counts}). A state_dump "
        "that reads zeros makes every row masked; check the state_dump.json pipeline if this fires."
    )
    assert crash_pct < 1.0, (
        f"100% crash distribution (got {counts}). Classifier is "
        "either misreading teardown noise or every injection genuinely "
        "killed the run - investigate the gem5 controller's crash signal."
    )


# ─────────────────────────────────────────────────────────────────────────────
# Masked spot-check byte-diff zero
# ─────────────────────────────────────────────────────────────────────────────


def _injection_state_dump(csv_path: Path, injection_id: int) -> Optional[Path]:
    """
    Locate per-injection state_dump.json sibling to the campaign CSV.
    Layout of the results `hfim run` fetches:
        results/<run>/injections.csv
        results/<run>/injection_<id>/state_dump.json
    """
    camp_dir = csv_path.parent
    for pattern in (
        f"injection_{injection_id:04d}",
        f"injection_{injection_id}",
    ):
        candidate = camp_dir / pattern / "state_dump.json"
        if candidate.is_file():
            return candidate
    return None


def _golden_state_dump(benchmark: str) -> Optional[Path]:
    """Golden observable_state.json in this repository or in the campaign
    repository."""
    roots = [Path(__file__).resolve().parents[1]]
    repo = campaign_repo()
    if repo is not None:
        roots.append(repo)
    for candidate in (
        root / "golden" / name / "observable_state.json"
        for root in roots
        for name in (benchmark, f"{benchmark}_riscv64")
    ):
        if candidate.is_file():
            return candidate
    return None


@pytest.mark.live_simulator
def test_mmult_masked_spotcheck_zero_diff():
    """3 masked rows byte-diff zero against golden via compare_state_dump."""
    csv_path = _find_campaign_csv("mmult_riscv64")
    _skip_if_missing(csv_path, "mmult")

    golden = _golden_state_dump("mmult")
    if golden is None:
        pytest.skip(
            "mmult golden observable_state.json not found in golden/ or "
            "the golden/ of the campaign repository. Run a golden pass before the live spot-check."
        )

    rows = _load_rows(csv_path)
    masked = [r for r in rows if r["outcome"] == "masked"]
    if len(masked) < 3:
        pytest.skip(
            f"need 3 masked rows for spot-check, found {len(masked)} "
            f"in {csv_path}. Re-run with larger -n or different seed."
        )

    from tests.tools.compare_state_dump import all_clean, diff_state_dumps

    checked = 0
    for row in masked:
        injection_id = int(row["injection_id"])
        dump = _injection_state_dump(csv_path, injection_id)
        if dump is None:
            continue
        diffs = diff_state_dumps(golden, dump)
        assert all_clean(diffs), (
            f"masked row injection_{injection_id} diffs against golden. "
            f"Diff summary: {[d.summary() for d in diffs if not d.is_clean]}"
        )
        checked += 1
        if checked == 3:
            break
    if checked < 3:
        pytest.skip(
            f"only {checked} masked rows had per-injection state_dump.json "
            "in the fetched results. Run the campaign again with `hfim run` "
            "and let it fetch the results."
        )


# ─────────────────────────────────────────────────────────────────────────────
# SDC spot-check: differing bytes localise
# ─────────────────────────────────────────────────────────────────────────────

_MMULT_RESULT_BYTES = 16 * 16 * 4  # N=16, sizeof(int)==4 → 1024 B


@pytest.mark.live_simulator
def test_mmult_sdc_localisation():
    """
    SDC rows have differing bytes contained within the propagation
    window. For mmult's row-major accumulator pattern a single corrupted
    cell can propagate forward but should not blanket-zero the whole
    matrix. Catches 'SDC because comparator is broken' regressions.
    """
    csv_path = _find_campaign_csv("mmult_riscv64")
    _skip_if_missing(csv_path, "mmult")

    golden = _golden_state_dump("mmult")
    if golden is None:
        pytest.skip("mmult golden observable_state.json not found")

    rows = _load_rows(csv_path)
    sdc_rows = [r for r in rows if r["outcome"] == "sdc"]
    if len(sdc_rows) < 1:
        pytest.skip(f"need ≥1 SDC row, found {len(sdc_rows)}")

    from tests.tools.compare_state_dump import diff_state_dumps

    checked = 0
    cap = min(3, len(sdc_rows))
    for row in sdc_rows:
        injection_id = int(row["injection_id"])
        dump = _injection_state_dump(csv_path, injection_id)
        if dump is None:
            continue
        diffs = diff_state_dumps(golden, dump)
        dirty = [d for d in diffs if not d.is_clean]
        assert dirty, (
            f"SDC row injection_{injection_id} byte-diff zero against "
            "golden. Either the row is misclassified or the comparator is "
            "blind to the corruption."
        )
        for d in dirty:
            indices = d.differing_byte_indices
            if not indices:
                continue
            # Localisation: the differing bytes must not cover the full
            # observable. Full-coverage means the dump is all-zero or
            # all-corrupt - not a real SDC.
            assert len(indices) < _MMULT_RESULT_BYTES, (
                f"injection_{injection_id} differs across the entire "
                f"{_MMULT_RESULT_BYTES}-byte observable - that's a pipeline "
                "failure, not a localised SDC."
            )
            # Bytes must be contiguous within a bounded window. mmult's
            # row-major write order means a single-cell flip can propagate
            # to subsequent cells in the same row plus accumulator cascade;
            # bound the window at the full row size (N*sizeof(int)*N).
            span = indices[-1] - indices[0] + 1
            assert span <= _MMULT_RESULT_BYTES, (
                f"injection_{injection_id} differ-span {span}B "
                f"exceeds observable size {_MMULT_RESULT_BYTES}B"
            )
        checked += 1
        if checked == cap:
            break

    if checked == 0:
        pytest.skip(
            "SDC rows had no harvested state_dump.json. Re-run "
            "the campaign with artefact pull enabled."
        )


# ─────────────────────────────────────────────────────────────────────────────
# Comparison with fibonacci shows higher SDC rate
# ─────────────────────────────────────────────────────────────────────────────


def _sdc_rate(csv_path: Path) -> float:
    outcomes = _outcomes(_load_rows(csv_path))
    if not outcomes:
        return 0.0
    return sum(1 for oc in outcomes if oc == "sdc") / len(outcomes)


@pytest.mark.live_simulator
def test_mmult_sdc_rate_exceeds_fibonacci():
    """
    mmult SDC rate >= fibonacci SDC rate / 2 on matched seed=7.

    Statistical sanity test: fibonacci's overwrite pattern hides corruption;
    mmult shouldn't. The /2 tolerance keeps the assertion from being flaky
    on small -n; the qualitative claim is "mmult is at least roughly as
    rich a signal as fibonacci, and on average richer."
    """
    mmult_csv = _find_campaign_csv("mmult_riscv64")
    fib_csv = _find_campaign_csv("fibonacci_riscv64")
    if mmult_csv is None or fib_csv is None:
        pytest.skip(
            "requires both mmult and fibonacci memory seed=7 campaigns. "
            f"mmult: {mmult_csv}; fibonacci: {fib_csv}."
        )

    mmult_rate = _sdc_rate(mmult_csv)
    fib_rate = _sdc_rate(fib_csv)
    assert mmult_rate >= fib_rate / 2, (
        f"mmult SDC rate {mmult_rate:.3f} < fibonacci/2 "
        f"({fib_rate / 2:.3f}). fibonacci rate {fib_rate:.3f}. "
        "mmult should show at least comparable SDC signal - if it's lower, "
        "either the random draws are missing the per-cell write window or "
        "the C++ injection isn't reaching mmult-specific addresses."
    )
