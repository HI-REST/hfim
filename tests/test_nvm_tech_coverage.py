# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""STT-MRAM + PCM-MLC NVM technology coverage."""

from __future__ import annotations

import re
from pathlib import Path

import pytest


_NVMAIN_DIR = Path(__file__).resolve().parent.parent / "fim" / "configs" / "nvmain"


def _config_keys(path: Path) -> dict:
    keys = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith(";"):
            continue
        parts = line.split(None, 1)
        if len(parts) == 2:
            keys[parts[0]] = parts[1].strip()
    return keys


def test_sttram_config_present():
    """STT-MRAM config exists with BitModel + test-mode
    threshold + STT-MRAM-specific keys preserved.
    """
    cfg = _NVMAIN_DIR / "STTRAM_Everspin_4GB_BitModel.config"
    assert cfg.is_file(), f"missing {cfg}"
    keys = _config_keys(cfg)
    assert keys.get("EnduranceModel") == "BitModel", keys.get("EnduranceModel")
    assert keys.get("EnduranceDistMean") == "100", keys.get("EnduranceDistMean")
    # Class-specific: STT-MRAM has CLK, RATE, BusWidth, etc.
    for required in ("CLK", "RATE", "BusWidth"):
        assert required in keys, (
            f"STTRAM config missing {required!r}; upstream "
            f"keys were dropped during the fork."
        )


def test_pcm_mlc_config_present():
    """PCM-MLC config exists with BitModel + MLC-class keys."""
    cfg = _NVMAIN_DIR / "PCM_MLC_example_BitModel.config"
    assert cfg.is_file(), f"missing {cfg}"
    keys = _config_keys(cfg)
    assert keys.get("EnduranceModel") == "BitModel", keys.get("EnduranceModel")
    assert keys.get("EnduranceDistMean") == "100", keys.get("EnduranceDistMean")
    # MLC class typically declares MLCLevels or similar.
    text = cfg.read_text()
    assert "MLC" in text, (
        "PCM_MLC config missing MLC class designation in body."
    )


def test_producer_tech_agnostic(tmp_path):
    """parse_nvmain_stats parses the same NVMainStats.log
    schema whether it came from PCM, STT-MRAM, or PCM-MLC.
    """
    from fim.core.gem5_producers import parse_nvmain_stats

    log = tmp_path / "NVMainStats.log"
    log.write_text(
        "i0.defaultMemory.channel0.FRFCFS-WQF.channel0.rank0.bank0"
        ".subarray0.worstCaseEndurance 60\n"
        "i0.defaultMemory.channel0.FRFCFS-WQF.channel0.rank0.bank1"
        ".subarray0.worstCaseEndurance 75\n"
    )

    for cfg_name in ("STTRAM_Everspin_4GB_BitModel.config",
                     "PCM_MLC_example_BitModel.config"):
        cfg = _NVMAIN_DIR / cfg_name
        r = parse_nvmain_stats(str(tmp_path), str(cfg))
        # worst remaining = 60, threshold = 100, consumed = 40.
        assert r.get("dram_writes_per_cell_max") == 40, (
            f"{cfg_name}: producer mis-parsed worstCaseEndurance; "
            f"got {r}"
        )
        assert r.get("endurance_failed") is False, r
