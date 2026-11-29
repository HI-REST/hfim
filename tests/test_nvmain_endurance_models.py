# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""NVMain endurance model coverage (Byte/Word/Row).

nv-NVmain ships five endurance models (BitModel, ByteModel,
WordModel, RowModel, NullModel). BitModel is covered elsewhere.
This file covers the three middle models (Null is the trivial control,
already covered by NullModel-as-default in the un-BitModel'd
upstream PCM_ISSCC_2012_4GB.config).
"""

from __future__ import annotations

import csv as _csv
import re
from pathlib import Path

import pytest
from conftest import (  # noqa: E402
    CAMPAIGN_MISSING_REASON,
    campaign_results as _campaign_results,
    campaign_recipe,
    campaign_repo as _campaign_repo,
)


_REPO_ROOT = Path(__file__).resolve().parent.parent
_NVMAIN_DIR = _REPO_ROOT / "fim" / "configs" / "nvmain"
_CAMPAIGN_RESULTS = _campaign_results()

_MODELS = ("ByteModel", "WordModel", "RowModel")


def _config_path(model: str) -> Path:
    return _NVMAIN_DIR / f"PCM_ISSCC_2012_4GB_{model}.config"


@pytest.mark.parametrize("model", _MODELS)
def test_configs_present_with_correct_model(model):
    """Each new config file exists and declares the matching
    EnduranceModel key.
    """
    cfg = _config_path(model)
    assert cfg.is_file(), f"missing {cfg}"
    text = cfg.read_text()
    m = re.search(r"^EnduranceModel\s+(\S+)", text, re.MULTILINE)
    assert m, f"{cfg.name}: no EnduranceModel key"
    assert m.group(1) == model, (
        f"{cfg.name}: declares EnduranceModel={m.group(1)!r}, "
        f"expected {model!r} to match the filename."
    )


def test_producer_model_agnostic(tmp_path):
    """parse_nvmain_stats reads worstCaseEndurance regardless
    of which EnduranceModel produced the log. The schema key is
    identical across BitModel/ByteModel/WordModel/RowModel - they
    differ only in HOW they count writes-per-cell, not in the stat
    name they emit.
    """
    from fim.core.gem5_producers import parse_nvmain_stats

    # Synthetic log mimicking each model's output. Real logs for all
    # three models are live-only (test_each_model_has_live_campaign), so
    # the schema is verified against a minimal synthetic.
    log = tmp_path / "NVMainStats.log"
    log.write_text(
        "i0.defaultMemory.channel0.FRFCFS-WQF.channel0.rank0.bank0"
        ".subarray0.worstCaseEndurance 42\n"
        "i0.defaultMemory.channel0.FRFCFS-WQF.channel0.rank0.bank1"
        ".subarray0.worstCaseEndurance 17\n"
    )
    cfg = tmp_path / "n.cfg"
    cfg.write_text(
        "EnduranceModel WordModel\nEnduranceDistMean 100\n"
    )
    r = parse_nvmain_stats(str(tmp_path), str(cfg))
    # worst remaining = 17 -> writes consumed = 100 - 17 = 83.
    assert r.get("dram_writes_per_cell_max") == 83, r
    assert r.get("endurance_failed") is False, r


def _latest_campaign_with_nvmain_config(model: str):
    """Most recent wearstorm campaign whose server-side
    nvmain_runtime.config (the patched copy fim_system.py writes
    into m5out) declares EnduranceModel == <model>.
    """
    if _CAMPAIGN_RESULTS is None or not _CAMPAIGN_RESULTS.is_dir():
        return None
    # Accept wearstorm and wearstorm_row,
    # wearstorm_hybrid (any wearstorm* benchmark) - they share the
    # same storm-loop core that drives NVMain writes.
    candidates = list(_CAMPAIGN_RESULTS.glob("wearstorm*_riscv64_*"))
    for camp in sorted(
        candidates,
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    ):
        cfg = camp / "injection_0001" / "nvmain_runtime.config"
        if not cfg.is_file():
            continue
        try:
            txt = cfg.read_text()
        except OSError:
            continue
        m = re.search(r"^EnduranceModel\s+(\S+)", txt, re.MULTILINE)
        if m and m.group(1) == model:
            return camp
    return None


@pytest.mark.live_simulator
@pytest.mark.parametrize("model", _MODELS)
def test_each_model_has_live_campaign(model):
    """A live wearstorm campaign exists for each model and
    its injections.csv has at least one row with a parseable
    dram_writes_per_cell_max.
    """
    camp = _latest_campaign_with_nvmain_config(model)
    if camp is None:
        pytest.skip(
            f"no live campaign for {model}. To make one, "
            + campaign_recipe(
                "wearstorm", "riscv64", simulator_backend="gem5", mem_backend="nvmain",
                nvmain_config=f"fim/configs/nvmain/PCM_ISSCC_2012_4GB_{model}.config",
                cpu_model="TimingSimpleCPU", num_injections=3, seed=7)
        )
    rows = list(_csv.DictReader((camp / "injections.csv").open()))
    parsed = 0
    for r in rows:
        v = (r.get("dram_writes_per_cell_max") or "").strip()
        if v:
            try:
                int(v)
                parsed += 1
            except ValueError:
                pass
    assert parsed > 0, (
        f"{camp.name} ({model}): no parseable "
        f"dram_writes_per_cell_max in any row. Either the producer is "
        f"not running or {model} emitted no worstCaseEndurance."
    )
