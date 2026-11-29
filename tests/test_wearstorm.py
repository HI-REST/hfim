# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""wearstorm write-saturating workload + producer schema."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from conftest import (  # noqa: E402
    CAMPAIGN_MISSING_REASON,
    campaign_results as _campaign_results,
    campaign_recipe,
    campaign_repo as _campaign_repo,
)


_CAMPAIGN_REPO = _campaign_repo()


@pytest.mark.maintainer
def test_benchmark_files_exist():
    """benchmarks/wearstorm/{main.c,fim.yaml} exist in the campaign
    repository and fim.yaml declares the 512 kB result array shape that
    the producer expects.
    """
    if _CAMPAIGN_REPO is None:
        pytest.skip(CAMPAIGN_MISSING_REASON)
    main_c = _CAMPAIGN_REPO / "benchmarks" / "wearstorm" / "main.c"
    yaml = _CAMPAIGN_REPO / "benchmarks" / "wearstorm" / "fim.yaml"
    if not main_c.is_file() or not yaml.is_file():
        pytest.skip(
            "wearstorm benchmark files not present locally. "
            "The benchmark ships in the campaign repository, not in hfim."
        )
    txt = yaml.read_text()
    assert "uint8_t[524288]" in txt, (
        "wearstorm fim.yaml should declare result type "
        "uint8_t[524288] (512 kB == 2x L2 capacity for endurance "
        "saturation)."
    )
    assert "TimingSimpleCPU" in txt, (
        "wearstorm needs cpu_model: TimingSimpleCPU - "
        "AtomicSimpleCPU bypasses the membus and NVMain never sees "
        "writes."
    )


def test_producer_uses_worstcase_endurance():
    """parse_nvmain_stats grepping worstCaseEndurance, not the
    timing stat worstCaseWrite. Synthetic NVMainStats.log with a
    'worstCaseEndurance 60' line + EnduranceDistMean=100 in the config
    should produce dram_writes_per_cell_max=40 and endurance_failed=False.
    With min worstCaseEndurance=0 endurance_failed=True.
    """
    import tempfile, json
    from fim.core.gem5_producers import parse_nvmain_stats

    with tempfile.TemporaryDirectory() as td:
        m5out = Path(td)
        (m5out / "NVMainStats.log").write_text(
            "i0.defaultMemory.channel0.FRFCFS-WQF.channel0.rank0.bank0"
            ".subarray0.writes 1234\n"
            "i0.defaultMemory.channel0.FRFCFS-WQF.channel0.rank0.bank0"
            ".subarray0.worstCaseEndurance 60\n"
            "i0.defaultMemory.channel0.FRFCFS-WQF.channel0.rank0.bank1"
            ".subarray0.worstCaseEndurance 80\n"
        )
        cfg = m5out / "n.cfg"
        cfg.write_text("EnduranceModel BitModel\nEnduranceDistMean 100\n")
        r = parse_nvmain_stats(str(m5out), str(cfg))
        # worst remaining = 60 -> consumed = 100 - 60 = 40
        assert r.get("dram_writes_per_cell_max") == 40, r
        assert r.get("endurance_failed") is False, r

        # Bump worst remaining down to 0 -> endurance_failed True.
        (m5out / "NVMainStats.log").write_text(
            "i0.defaultMemory.channel0.FRFCFS-WQF.channel0.rank0.bank0"
            ".subarray0.worstCaseEndurance 0\n"
            "i0.defaultMemory.channel0.FRFCFS-WQF.channel0.rank0.bank1"
            ".subarray0.worstCaseEndurance 80\n"
        )
        r = parse_nvmain_stats(str(m5out), str(cfg))
        assert r.get("dram_writes_per_cell_max") == 100, r
        assert r.get("endurance_failed") is True, r


@pytest.mark.live_simulator
def test_wearstorm_campaign_has_stuck_after_wear():
    """The most recent wearstorm+nvmain campaign produced at
    least one outcome=stuck_after_wear row. Re-uses the
    invariant of test_nvmain.test_endurance_produces_stuck.
    """
    import csv
    base = _campaign_results()
    if base is None or not base.is_dir():
        pytest.skip(CAMPAIGN_MISSING_REASON)
    candidates = sorted(
        base.glob("wearstorm_riscv64_*"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        pytest.skip(
            "Needs a wearstorm campaign. To make one, "
            + campaign_recipe(
                "wearstorm", "riscv64", simulator_backend="gem5", mem_backend="nvmain",
                nvmain_config="fim/configs/nvmain/PCM_ISSCC_2012_4GB_BitModel.config",
                cpu_model="TimingSimpleCPU", num_injections=3, seed=7)
        )
    camp = candidates[0]
    rows = list(csv.DictReader((camp / "injections.csv").open()))
    stuck = [r for r in rows if r.get("outcome") == "stuck_after_wear"]
    assert stuck, (
        f"{camp.name}: no stuck_after_wear rows. Outcomes "
        f"seen: {sorted({r.get('outcome') for r in rows})}. "
        f"Check that EnduranceDistMean in the nvmain config is low "
        f"enough (currently 100 - a test-mode setting) and that "
        f"the override hook runs AFTER classify_batch."
    )
