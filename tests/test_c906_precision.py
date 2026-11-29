# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""C906 precision tightening.

Brings total_power_W from 2.1x silicon to 1.04x silicon by promoting
five GUESS_NEEDS_CALIBRATION cells to DATASHEET or DATASHEET-ANALOGUE
values. At most one guess (machine_type) may remain.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from conftest import (  # noqa: E402
    CAMPAIGN_MISSING_REASON,
    campaign_results as _campaign_results,
    campaign_repo as _campaign_repo,
)


_C906 = Path(__file__).resolve().parent.parent / "fim" / "configs" / "mcpat" / "c906.xml"


def test_guesses_minimized():
    """At most ONE GUESS_NEEDS_CALIBRATION cell remains
    (machine_type, which can hit a McPAT 0.8 infinite loop).
    """
    assert _C906.is_file()
    text = _C906.read_text()
    # Count GUESS_NEEDS_CALIBRATION in <!-- ... --> comments inside
    # the document body (excluding the header legend).
    body = text.split("<component id=\"root\"", 1)
    assert len(body) == 2, "Could not split c906.xml header from body"
    body_text = body[1]
    guesses = re.findall(
        r'<!--[^>]*GUESS_NEEDS_CALIBRATION[^>]*-->',
        body_text, re.DOTALL,
    )
    assert len(guesses) <= 1, (
        f"expected <= 1 GUESS_NEEDS_CALIBRATION cell remaining "
        f"(machine_type), found {len(guesses)}:\n  "
        + "\n  ".join(g[:120] for g in guesses)
    )


def test_device_type_is_lop():
    """System block declares device_type=2 (LOP) - the
    single-largest power calibration.
    """
    assert _C906.is_file()
    text = _C906.read_text()
    # The System block sets device_type. There's also a per-CacheUnit
    # device_type which is a different field at the cache scope; we
    # want the SYSTEM-level one.
    m = re.search(
        r'<component id="system"[^>]*type="System">(.*?)'
        r'<component id="system\.core0"',
        text, re.DOTALL,
    )
    assert m, "Could not locate System block"
    sys_block = m.group(1)
    val = re.search(r'<param name="device_type" value="(\d+)"', sys_block)
    assert val, "device_type not present in System block"
    assert val.group(1) == "2", (
        f"System device_type should be 2 (LOP, mobile-class) "
        f"for BL808 silicon. Got {val.group(1)} "
        f"(0=HP, 1=LSTP, 2=LOP)."
    )


def _latest_calibrated_campaign():
    """Most recent campaign with power_model=mcpat_c906_calibrated
    AND a non-empty total_power_W.
    """
    import csv
    base = _campaign_results()
    if base is None or not base.is_dir():
        return None
    for camp in sorted(
        base.glob("*_riscv64_*"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    ):
        csv_path = camp / "injections.csv"
        if not csv_path.is_file():
            continue
        try:
            rows = list(csv.DictReader(csv_path.open()))
        except (OSError, csv.Error):
            continue
        for r in rows:
            if (r.get("total_power_W") or "").strip() \
                    and r.get("power_model") == "mcpat_c906_calibrated":
                return camp
    return None


@pytest.mark.live_simulator
def test_total_power_within_2x_silicon():
    """Calibrated total_power_W <= 0.30 W (2x of BL808 typical
    150 mW). Tightens the 3x envelope in test_c906_calibration.py.
    """
    import csv
    camp = _latest_calibrated_campaign()
    if camp is None:
        pytest.skip(
            "Needs a fibonacci+gem5+mcpat campaign with "
            "power_model=mcpat_c906_calibrated."
        )
    rows = list(csv.DictReader((camp / "injections.csv").open()))
    powers = []
    for r in rows:
        v = (r.get("total_power_W") or "").strip()
        if v:
            try:
                powers.append(float(v))
            except ValueError:
                pass
    assert powers, f"{camp.name}: no parseable total_power_W"
    p_max = max(powers)
    assert p_max <= 0.30, (
        f"{camp.name}: total_power_W max {p_max:.3f} W exceeds "
        f"2x of BL808 typical (target <= 0.30 W). The calibration "
        f"didn't tighten enough. Check device_type=2 landed."
    )
