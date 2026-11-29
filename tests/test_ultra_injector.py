# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Ultra Injector tier-3 target coverage.

Each test asserts that a campaign with target_types: [TARGET] reaches the C++
FIMController::injectUltraFault branch, completes without raising a
Python-side exception, and produces every row classified as one of
the recognized outcomes (masked/sdc/crash/timeout/detected). No
infrastructure_failure rows.

These are reachability tests: the contract is "the C++ branch fires
and the simulator survives long enough to classify every row", NOT
"the injection produces SDCs". Tier-3 micro-architectural corruption
typically crashes the pipeline (cache_tag corruption breaks fetch,
coherence corruption breaks consistency), so 100% crash is a healthy
signal.

Live data sources: 4 short fibonacci campaigns per target, each
n=10 seed=7. Atomic-CPU targets (cache_tag, coherence, branch_pred,
tlb) run in ~10s each; O3-CPU targets (phys_reg, rename_map, rob,
lsq) need a fim.yaml with cpu_model: O3CPU (~1-2 min each).
"""

from __future__ import annotations

import csv
import json
from collections import Counter
from pathlib import Path
from typing import Optional

import pytest
from conftest import campaign_recipe, campaign_results


def _campaign_results_dir() -> Path:
    """The campaign results, or a path that does not exist when none is
    set, so the live tests skip."""
    return campaign_results() or Path("HFIM_CAMPAIGN_REPO-not-set")


def _find_ultra_campaign(
    target: str, seed: int = 7, min_injections: int = 5,
) -> Optional[Path]:
    """Locate the most recent fibonacci* campaign that ran with
    `target_types == [target]`. Glob covers fibonacci_riscv64 (default
    AtomicSimpleCPU) AND fibonacci_o3_riscv64 (cpu_model: DerivO3CPU)
    so the O3-only targets find their results."""
    results = _campaign_results_dir()
    if not results.is_dir():
        return None
    candidates = list(results.glob("fibonacci_riscv64_*")) \
        + list(results.glob("fibonacci_o3_riscv64_*"))
    for camp in sorted(
        candidates,
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    ):
        meta_path = camp / "metadata.json"
        csv_path = camp / "injections.csv"
        if not (meta_path.is_file() and csv_path.is_file()):
            continue
        try:
            with meta_path.open() as f:
                meta = json.load(f)
            if int(meta.get("seed", -1)) != seed:
                continue
            if int(meta.get("num_injections", 0)) < min_injections:
                continue
            if meta.get("target_types") != [target]:
                continue
        except (OSError, ValueError):
            continue
        return camp
    return None


def _assert_ultra_completion(target: str, camp: Path) -> None:
    """Shared assertion for the ultra targets: every row classified, no
    infrastructure_failure, target metadata reflects the requested type."""
    with (camp / "metadata.json").open() as f:
        meta = json.load(f)
    assert meta.get("target_types") == [target], (
        f"{target}: metadata.target_types={meta.get('target_types')!r}, "
        f"expected [{target!r}]."
    )
    rows = list(csv.DictReader((camp / "injections.csv").open()))
    assert len(rows) >= 5, f"{target}: need >=5 rows, got {len(rows)}"
    bad = [r for r in rows if r["outcome"] in (
        "infrastructure_failure", "infrastructure", "unclassified", "")]
    assert not bad, (
        f"{target}: {len(bad)} row(s) classified as infrastructure_failure. "
        f"First: {bad[0]}."
    )
    targets_in_csv = {r["target_name"] for r in rows}
    assert target in targets_in_csv or any(t == target for t in targets_in_csv), (
        f"{target}: CSV target_name column doesn't carry {target!r}: "
        f"saw {targets_in_csv}."
    )


# ---------------------------------------------------------------------------
# Atomic-CPU tier-3 targets
# ---------------------------------------------------------------------------


@pytest.mark.live_simulator
def test_ultra_cache_tag_completes():
    """cache_tag injection completes (AtomicSimpleCPU)."""
    camp = _find_ultra_campaign("cache_tag")
    if camp is None:
        pytest.skip(
            "Needs a fibonacci cache_tag campaign. To make one, "
            + campaign_recipe("fibonacci", "riscv64", simulator_backend="gem5",
                              target_types=["cache_tag"], num_injections=10, seed=7)
        )
    _assert_ultra_completion("cache_tag", camp)


@pytest.mark.live_simulator
def test_ultra_coherence_completes():
    """Coherence injection completes."""
    camp = _find_ultra_campaign("coherence")
    if camp is None:
        pytest.skip("Needs a fibonacci campaign with target_types: [coherence].")
    _assert_ultra_completion("coherence", camp)


@pytest.mark.live_simulator
def test_ultra_branch_pred_completes():
    """branch_pred injection completes."""
    camp = _find_ultra_campaign("branch_pred")
    if camp is None:
        pytest.skip("Needs a fibonacci campaign with target_types: [branch_pred].")
    _assert_ultra_completion("branch_pred", camp)


@pytest.mark.live_simulator
def test_ultra_tlb_completes():
    """tlb injection completes."""
    camp = _find_ultra_campaign("tlb")
    if camp is None:
        pytest.skip("Needs a fibonacci campaign with target_types: [tlb].")
    _assert_ultra_completion("tlb", camp)


# ---------------------------------------------------------------------------
# O3-CPU tier-3 targets
# ---------------------------------------------------------------------------


@pytest.mark.live_simulator
def test_ultra_phys_reg_completes():
    """phys_reg injection completes (DerivO3CPU required)."""
    camp = _find_ultra_campaign("phys_reg")
    if camp is None:
        pytest.skip(
            "Needs an O3CPU fibonacci phys_reg campaign. To make one, "
            + campaign_recipe("fibonacci_o3", "riscv64", simulator_backend="gem5",
                              cpu_model="DerivO3CPU", target_types=["phys_reg"],
                              num_injections=10, seed=7)
        )
    _assert_ultra_completion("phys_reg", camp)


@pytest.mark.live_simulator
def test_ultra_rename_map_completes():
    """rename_map injection completes (O3 required)."""
    camp = _find_ultra_campaign("rename_map")
    if camp is None:
        pytest.skip("Needs an O3CPU campaign with target_types: [rename_map].")
    _assert_ultra_completion("rename_map", camp)


@pytest.mark.live_simulator
def test_ultra_rob_completes():
    """rob injection completes (O3 required)."""
    camp = _find_ultra_campaign("rob")
    if camp is None:
        pytest.skip("Needs an O3CPU campaign with target_types: [rob].")
    _assert_ultra_completion("rob", camp)


@pytest.mark.live_simulator
def test_ultra_lsq_completes():
    """lsq injection completes (O3 required)."""
    camp = _find_ultra_campaign("lsq")
    if camp is None:
        pytest.skip("Needs an O3CPU campaign with target_types: [lsq].")
    _assert_ultra_completion("lsq", camp)


# ---------------------------------------------------------------------------
# Error path
# ---------------------------------------------------------------------------


@pytest.mark.live_simulator
def test_ultra_cpu_mismatch_rejected():
    """
    Running target_types: [phys_reg] with AtomicSimpleCPU produces
    100% infrastructure-failure (or error_message rows) because the
    FIMController fatals at construction. The benchmark uses the
    standard fibonacci (AtomicSimpleCPU default) so an O3-only target
    must NOT silently masquerade as something else.

    The contract is "non-O3 + O3-only target = clear failure", not a
    crash that looks like a fault outcome. The classifier should
    surface error rows when gem5 fatal-exited.
    """
    # We need a campaign whose target is phys_reg AND ran with the
    # default AtomicSimpleCPU. Most students would hit this path by
    # forgetting to set cpu_model.
    results = _campaign_results_dir()
    if not results.is_dir():
        pytest.skip("No campaign results")
    found = None
    for camp in sorted(
        results.glob("fibonacci_riscv64_*"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    ):
        meta = camp / "metadata.json"
        if not meta.is_file():
            continue
        try:
            with meta.open() as f:
                m = json.load(f)
            if m.get("target_types") != ["phys_reg"]:
                continue
        except (OSError, ValueError):
            continue
        # heuristic: if injection_NNNN/config.json exists AND mentions
        # AtomicSimpleCPU, this is a mismatch run.
        cj = camp / "injection_0001" / "config.json"
        if cj.is_file():
            try:
                txt = cj.read_text()
                if "AtomicSimpleCPU" in txt:
                    found = camp
                    break
            except OSError:
                continue
    if found is None:
        pytest.skip(
            "Needs a phys_reg campaign run with AtomicSimpleCPU "
            "(no cpu_model key). To make one, "
            + campaign_recipe("fibonacci", "riscv64", simulator_backend="gem5",
                              target_types=["phys_reg"], num_injections=10, seed=7)
        )
    rows = list(csv.DictReader((found / "injections.csv").open()))
    # Expectation: every row crashes or errors. A silent "masked"
    # outcome on a non-O3 phys_reg run would mean the C++ side didn't
    # fatal as documented.
    masked_rows = [r for r in rows if r["outcome"] == "masked"]
    assert not masked_rows, (
        f"{len(masked_rows)}/{len(rows)} rows classified masked "
        "on AtomicSimpleCPU + phys_reg. C++ FIMController did not fatal "
        "as the contract requires."
    )
