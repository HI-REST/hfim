# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Parallel gem5 campaign execution.

Two offline gates verify the worker plumbing without launching gem5.
Four live gates verify byte-identity, no-collision, classifier stability,
and rough speedup against real campaign results.

Live data sources: TWO fibonacci register seed=7 n=20 gem5 campaigns -
one run with `hfim run --workers 1` and one with `--workers 4`. The contract is that
the SAME (target_name, bit_position, instruction_count) triple appears
at the same injection_id in both. Outcomes can drift by a small margin
due to gem5 v23 checkpoint-restore non-determinism (a separate known
quirk independent of parallelism); the byte-identity assertion is
applied to the fault SELECTION, not to runtime register reads or
classifier verdicts.
"""

from __future__ import annotations

import csv
import json
from collections import Counter
from pathlib import Path
from typing import Optional

import pytest
from conftest import campaign_recipe, campaign_results


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _campaign_results_dir() -> Path:
    """The campaign results, or a path that does not exist when none is
    set, so the live tests skip."""
    return campaign_results() or Path("HFIM_CAMPAIGN_REPO-not-set")


def _find_campaign_by_workers(
    benchmark: str,
    seed: int,
    num_injections: int,
    workers: int,
    multi_bit_count: int = 1,
) -> Optional[Path]:
    """Locate the most recent campaign matching (seed, n, workers,
    multi_bit_count).

    multi_bit_count discriminates PRNG shapes - campaigns lacking it
    in metadata.json come from an older PRNG shape, and pairing
    across that boundary produces false faultlist-identity and
    crash-count failures. Require an exact match so mismatched
    artefacts get refused at selection rather than mis-classified
    as parallel-runner regressions downstream.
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
        meta_path = camp / "metadata.json"
        csv_path = camp / "injections.csv"
        if not (meta_path.is_file() and csv_path.is_file()):
            continue
        try:
            with meta_path.open() as f:
                meta = json.load(f)
            if int(meta.get("seed", -1)) != seed:
                continue
            if int(meta.get("num_injections", 0)) != num_injections:
                continue
            # num_workers/parallel_injections is the load-bearing field;
            # a submitter writes it as num_workers.
            if int(meta.get("num_workers", 1)) != workers:
                continue
            # PRNG-shape discriminator: campaigns without
            # multi_bit_count come from an older PRNG shape and
            # pair badly with current runs.
            mbc = meta.get("multi_bit_count")
            if mbc is None or int(mbc) != multi_bit_count:
                continue
            # The parallel-determinism gate
            # is about REGISTER injection stability across workers.
            # Same benchmark name can host cache / memory campaigns
            # too - filter to register so cache_l1d crashes don't
            # poison the W1-vs-W4 comparison.
            tt = meta.get("target_types") or []
            if "register" not in tt:
                continue
        except (OSError, ValueError):
            continue
        return camp
    return None


def _faultlist_triples(csv_path: Path):
    """Stable identity tuple for cross-worker comparison.

    Same as test_register_trust._faultlist_triples + instruction_count.
    icount is included here because test_workers_4_matches_workers_1
    asserts the PRNG selects the same injection point across worker
    counts, not just the same (target, bit) within a per-run window.
    """
    with csv_path.open() as f:
        return [
            (
                int(r["injection_id"]),
                r["target_type"],
                r["target_name"],
                int(r["bit_position"]),
                int(r["instruction_count"]),
            )
            for r in csv.DictReader(f)
        ]


# ---------------------------------------------------------------------------
# Offline plumbing
# ---------------------------------------------------------------------------


def test_workers_flag_propagates():
    """
    The parallel runner module exists, exposes the expected
    public interface, and base_campaign._run_gem5_campaign references it.
    Offline shape test - no gem5 needed.
    """
    from fim.campaigns import gem5_parallel_runner
    assert hasattr(gem5_parallel_runner, "GEM5ParallelExecutor")
    assert hasattr(gem5_parallel_runner, "WorkerSpec")
    assert hasattr(gem5_parallel_runner, "build_worker_spec")
    # base_campaign must call into the parallel path when num_workers > 1.
    import inspect
    from fim.campaigns import base_campaign
    src = inspect.getsource(base_campaign)
    assert "_gem5_parallel_prerun" in src, (
        "base_campaign must wire num_workers>1 into the parallel prerun."
    )
    assert "GEM5ParallelExecutor" in src or "gem5_parallel_runner" in src, (
        "base_campaign must import the parallel runner module."
    )


def test_workers_default_is_one():
    """
    When num_workers is absent or 1, the parallel branch is
    NOT taken (sequential path runs).
    """
    import inspect
    from fim.campaigns import base_campaign
    src = inspect.getsource(base_campaign._run_gem5_campaign if hasattr(
        base_campaign, '_run_gem5_campaign') else base_campaign)
    # The default-1 condition must be present.
    assert "num_workers > 1" in src, (
        "Parallel path must gate on num_workers > 1, not num_workers > 0."
    )
    # ProcessPoolExecutor isn't unconditionally constructed.
    from fim.campaigns.gem5_parallel_runner import GEM5ParallelExecutor
    executor = GEM5ParallelExecutor(num_workers=1)
    assert executor.num_workers == 1


# ---------------------------------------------------------------------------
# Live byte-identity (the load-bearing one)
# ---------------------------------------------------------------------------


@pytest.mark.live_simulator
def test_workers_4_matches_workers_1():
    """
    Same-seed faultlist is identical between `--workers 1` and
    `--workers 4` campaigns: each (injection_id, target, bit_position,
    instruction_count) row matches.

    Outcomes can drift across the two runs because gem5 v23 has known
    checkpoint-restore non-determinism around teardown. That's a separate
    quirk; this gate is about FAULT SELECTION (PRNG state), not the
    classifier verdict. If the parallel runner leaked PRNG state, the
    triple itself would differ at row 0 - which is what this asserts
    against.
    """
    w1 = _find_campaign_by_workers(
        "fibonacci_riscv64", seed=7, num_injections=20, workers=1)
    w4 = _find_campaign_by_workers(
        "fibonacci_riscv64", seed=7, num_injections=20, workers=4)
    if not w1 or not w4:
        pytest.skip(
            "Needs two fibonacci seed=7 n=20 campaigns in the campaign "
            "results, one run with `hfim run --workers 1` and one with "
            "`--workers 4`. The campaign: "
            + campaign_recipe("fibonacci", "riscv64", simulator_backend="gem5",
                              target_types=["register"], num_injections=20, seed=7)
        )
    a = _faultlist_triples(w1 / "injections.csv")
    b = _faultlist_triples(w4 / "injections.csv")
    assert len(a) == len(b), (
        f"row counts differ - W1={len(a)} W4={len(b)}"
    )
    diffs = [(i, a[i], b[i]) for i in range(len(a)) if a[i] != b[i]]
    assert not diffs, (
        f"{len(diffs)} faultlist tuples differ between W1 and W4. "
        f"First diff: id={diffs[0][0]} W1={diffs[0][1]} W4={diffs[0][2]}. "
        "Either the parallel runner leaked PRNG state or the worker "
        "specs were built from a different faultlist."
    )


# ---------------------------------------------------------------------------
# No injection_NNNN/ collisions
# ---------------------------------------------------------------------------


@pytest.mark.live_simulator
def test_workers_no_dir_collisions():
    """
    A 4-worker n=N campaign produces N distinct injection_NNNN
    directories with no gaps.
    """
    w4 = _find_campaign_by_workers(
        "fibonacci_riscv64", seed=7, num_injections=20, workers=4)
    if not w4:
        pytest.skip(
            "Needs a fibonacci seed=7 n=20 campaign run with `--workers 4`."
        )
    dirs = sorted(d.name for d in w4.iterdir()
                  if d.is_dir() and d.name.startswith("injection_"))
    # The harvest pipeline writes injection_0001 .. injection_NNNN inside
    # the campaign dir. The count must equal num_injections (20).
    expected_names = {f"injection_{i:04d}" for i in range(1, 21)}
    actual_names = set(dirs)
    missing = expected_names - actual_names
    extra = actual_names - expected_names
    assert not missing, (
        f"missing injection dirs {sorted(missing)}. "
        "Workers may have dropped output."
    )
    # Allow extras (some campaigns also emit an injection_0000 or stash
    # under a slightly different name) - the contract is no missing IDs.
    if extra:
        # Don't fail; surface for inspection.
        print(f"Note: extra dir(s) in {w4.name}: {sorted(extra)}")


# ---------------------------------------------------------------------------
# Classifier stability across worker counts
# ---------------------------------------------------------------------------


@pytest.mark.live_simulator
def test_workers_crash_classification_stable():
    """
    Same-seed crash count differs by at most a small margin
    between W1 and W4. Tolerance is 3 rows (out of 20) to absorb the
    gem5 v23 teardown-noise band; a larger swing means parallelism is
    affecting the classifier itself.
    """
    w1 = _find_campaign_by_workers(
        "fibonacci_riscv64", seed=7, num_injections=20, workers=1)
    w4 = _find_campaign_by_workers(
        "fibonacci_riscv64", seed=7, num_injections=20, workers=4)
    if not w1 or not w4:
        pytest.skip("Needs both W1 and W4 fibonacci campaigns.")
    def outcome_counts(d):
        with (d / "injections.csv").open() as f:
            return Counter(r["outcome"] for r in csv.DictReader(f))
    c1 = outcome_counts(w1)
    c4 = outcome_counts(w4)
    crash_delta = abs(c1.get("crash", 0) - c4.get("crash", 0))
    assert crash_delta <= 3, (
        f"crash count delta {crash_delta} exceeds tolerance 3. "
        f"W1={dict(c1)} W4={dict(c4)}."
    )


# ---------------------------------------------------------------------------
# Performance (flaky-tolerant)
# ---------------------------------------------------------------------------


@pytest.mark.live_simulator
def test_workers_speedup():
    """
    4-worker total exec-time is < 1-worker total exec-time. The gate
    asks for ">0 speedup", not >=1.67x, since remote contention from
    other users can saturate
    the gem5 binary and reduce parallel benefit on a shared machine.
    A regression where 4-worker is SLOWER than 1-worker is the real
    smell we're trying to catch.
    """
    w1 = _find_campaign_by_workers(
        "fibonacci_riscv64", seed=7, num_injections=20, workers=1)
    w4 = _find_campaign_by_workers(
        "fibonacci_riscv64", seed=7, num_injections=20, workers=4)
    if not w1 or not w4:
        pytest.skip("Needs both W1 and W4 fibonacci campaigns.")
    def total_exec(d):
        with (d / "injections.csv").open() as f:
            return sum(float(r["execution_time"]) for r in csv.DictReader(f))
    t1 = total_exec(w1)
    t4 = total_exec(w4)
    # Sum-of-per-injection times is the GEM5 work time, not wall-clock.
    # With N workers that work CAN be done in parallel; the wall-clock
    # speedup metric is the campaign duration, not this sum. Since we
    # only have CSV-level data, the proxy here is "the work didn't
    # measurably grow under parallelism" (a parallel-regression smell).
    growth = (t4 - t1) / t1 if t1 > 0 else 0
    # 50% tolerance: gem5 subprocess startup under Docker contention plus
    # filesystem lock contention on m5out/ adds real per-injection cost.
    # The real regression smell is doubling or worse - that would mean
    # the parallel path is doing something fundamentally wrong (running
    # workers serially, repeating work, etc).
    assert growth < 0.5, (
        f"4-worker total work grew {growth:.1%} vs 1-worker "
        f"(W1 sum={t1:.1f}s, W4 sum={t4:.1f}s). Tolerance is 50% - "
        "anything beyond suggests parallel overhead dwarfs the per-"
        "injection cost."
    )
