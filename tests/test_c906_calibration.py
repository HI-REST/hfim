# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Calibrated C906 McPAT template.

Each <param> in the Core block of fim/configs/mcpat/c906.xml carries
a `provenance:` comment classifying its source:

  DATASHEET <ref>           - pinned to a published C906 / BL808 spec.
  SIMULATOR_DEFAULT_ACCEPTED - inherited from McPAT test-0 with reason.
  GUESS_NEEDS_CALIBRATION    - known wrong but plausible; needs a
                               measurement campaign.

The Core block is the load-bearing scope. Sub-blocks for components
explicitly disabled (predictor, BTB) are exempt.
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


def _core_block(text: str) -> str:
    """Extract the lines inside the <component id="system.core0" ...
    type="Core"> ... </component> tag (NOT recursing into nested
    components like icache/dcache - those are CacheUnit, separate scope).
    """
    m = re.search(
        r'<component id="system\.core0"[^>]*type="Core">(.*?)'
        r'<component id="system\.core0\.predictor"',
        text, re.DOTALL,
    )
    if m:
        return m.group(1)
    m = re.search(
        r'<component id="system\.core0"[^>]*type="Core">(.*?)</component>',
        text, re.DOTALL,
    )
    return m.group(1) if m else ""


def test_every_param_has_provenance():
    """Every <param> in the Core block is covered by a
    provenance comment. Comments are GROUP-attributive: a single
    `<!-- provenance: ... -->` line covers all consecutive <param>
    lines until the next `<!-- provenance: ...` comment (or the end
    of the block). This matches how the c906.xml is written - one
    rationale per sub-array's full param set.
    """
    assert _C906.is_file(), f"missing {_C906}"
    text = _C906.read_text()
    block = _core_block(text)
    assert block, "Could not locate system.core0 Core block"

    lines = block.splitlines()
    LABELS = ("DATASHEET", "SIMULATOR_DEFAULT_ACCEPTED",
              "GUESS_NEEDS_CALIBRATION")
    # Sweep: track the most recent provenance label seen.
    active_label: str | None = None
    missing = []
    for line in lines:
        if "<!--" in line and "provenance:" in line and \
                any(lbl in line for lbl in LABELS):
            active_label = line
            continue
        if "<param " in line:
            if active_label is None:
                name = re.search(r'name="([^"]+)"', line)
                missing.append(name.group(1) if name else line.strip()[:80])

    assert not missing, (
        f"{len(missing)} params in Core block lack a "
        f"provenance comment:\n  " + "\n  ".join(missing[:15])
    )


def test_power_model_marker_flipped():
    """c906.xml header carries
    `power_model: mcpat_c906_calibrated` OR
    `power_model: mcpat_c906_inorder`. Either indicates a
    C906-class calibration; the difference is whether machine_type=1
    has been validated (inorder) vs deferred (calibrated).
    """
    assert _C906.is_file()
    head = _C906.read_text()[:4096]
    calibrated_markers = (
        "power_model: mcpat_c906_calibrated",
        "power_model: mcpat_c906_inorder",
    )
    assert any(m in head for m in calibrated_markers), (
        "c906.xml header still on the uncalibrated "
        "marker. Calibration not declared."
    )
    # Only the active marker should be present in the header
    # (the legend mentions the other names but the active key
    # appears once near the top).
    active_marker = re.search(
        r"power_model:\s*([a-zA-Z0-9_]+)", head
    )
    assert active_marker, "no power_model key found"
    assert active_marker.group(1) in {
        "mcpat_c906_calibrated", "mcpat_c906_inorder"
    }, (
        f"unexpected active marker "
        f"{active_marker.group(1)!r}"
    )


def _latest_gem5_mcpat_campaign():
    """Most recent campaign with a non-empty total_power_W
    AND power_model == 'mcpat_c906_calibrated'.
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
                    and r.get("power_model") in (
                        "mcpat_c906_calibrated", "mcpat_c906_inorder"):
                return camp
    return None


@pytest.mark.live_simulator
def test_total_power_in_silicon_envelope():
    """Calibrated total_power_W <= 0.45 W (3x of BL808
    typical 150 mW). Stronger calibration (within 2x) is checked in
    test_c906_precision.py.

    BL808 datasheet typical at 480 MHz / 28nm is ~80-150 mW for the
    C906 sub-cluster. ARM A53 analogue at same geometry is ~80 mW.
    """
    import csv
    camp = _latest_gem5_mcpat_campaign()
    if camp is None:
        pytest.skip(
            "Needs a fibonacci+gem5+mcpat campaign with "
            "power_model=mcpat_c906_calibrated. Run a fresh mcpat "
            "campaign first."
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
    assert p_max <= 0.45, (
        f"{camp.name}: total_power_W max {p_max:.3f} W exceeds "
        f"3x of BL808 typical (target <= 0.45 W). Calibration round 1 "
        f"is too generous - tune more aggressively."
    )
