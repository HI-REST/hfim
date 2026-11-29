# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Hybrid DRAM+NVM channel coverage."""

from __future__ import annotations

import re
from pathlib import Path

import pytest


_NV = Path(__file__).resolve().parent.parent / "fim" / "configs" / "nvmain"


def _keys(path: Path) -> dict:
    out = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith(";"):
            continue
        parts = line.split(None, 1)
        if len(parts) == 2:
            out[parts[0]] = parts[1].strip()
    return out


def test_hybrid_layout_present():
    """Hybrid_example_BitModel.config defines a 4-channel
    layout with NVM channels pointing at the BitModel variant.
    """
    cfg = _NV / "Hybrid_example_BitModel.config"
    assert cfg.is_file(), f"missing {cfg}"
    keys = _keys(cfg)
    assert keys.get("CHANNELS") == "4", keys.get("CHANNELS")
    # NVM channels (1-3) should point at the BitModel variant.
    for i in (1, 2, 3):
        ch = f"CONFIG_CHANNEL{i}"
        assert ch in keys, f"missing {ch}"
        assert "BitModel" in keys[ch], (
            f"{ch}={keys[ch]!r} should reference the "
            f"BitModel variant for endurance to track."
        )


def test_nvm_channel_bitmodel():
    """NVM channel variant declares BitModel + test-mode
    threshold.
    """
    cfg = _NV / "Hybrid_NVM_channel_BitModel.config"
    assert cfg.is_file(), f"missing {cfg}"
    keys = _keys(cfg)
    assert keys.get("EnduranceModel") == "BitModel", (
        f"EnduranceModel={keys.get('EnduranceModel')!r}"
    )
    assert keys.get("EnduranceDistMean") == "100", (
        f"EnduranceDistMean={keys.get('EnduranceDistMean')!r}; "
        f"the NVM config uses test-mode 100, not silicon-accurate 10^6+."
    )


def test_dram_channel_nullmodel():
    """DRAM channel keeps NullModel - DRAM has no NVM-style
    cell endurance.
    """
    cfg = _NV / "Hybrid_DRAM_channel.config"
    assert cfg.is_file(), f"missing {cfg}"
    keys = _keys(cfg)
    assert keys.get("EnduranceModel") == "NullModel", (
        f"DRAM channel EnduranceModel="
        f"{keys.get('EnduranceModel')!r}; expected NullModel because "
        f"DRAM doesn't have NVM-style endurance."
    )
