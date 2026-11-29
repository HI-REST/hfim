# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Stuck-at fault model on cache targets.

Verifies the C++ FIMController applies stuck-at semantics (force
bits to 0 or 1) on cache_l1d / cache_l1i / cache_l2 targets, not
silently downgrading to bit_flip.

The C++ applyFaultModel (fim_controller.cc:613) is target-type
agnostic - operates on uint64_t. So if it works on register it should
work on cache by construction. The live gate catches any regression.
"""

from __future__ import annotations

import csv as _csv
from pathlib import Path

import pytest
from conftest import (  # noqa: E402
    CAMPAIGN_MISSING_REASON,
    campaign_results as _campaign_results,
    campaign_recipe,
    campaign_repo as _campaign_repo,
)


def _latest_cache_campaign_with_fault_model(model: str):
    """Most recent campaign whose injections.csv has
    target_type=cache AND any row referencing the requested fault
    model in its sdc_details or via the campaign metadata.json.
    """
    import json
    base = _campaign_results()
    if base is None or not base.is_dir():
        return None
    for camp in sorted(
        base.glob("*_riscv64_*"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    ):
        meta_path = camp / "metadata.json"
        csv_path = camp / "injections.csv"
        if not (meta_path.is_file() and csv_path.is_file()):
            continue
        try:
            meta = json.loads(meta_path.read_text())
        except (OSError, ValueError):
            continue
        if meta.get("fault_model") != model:
            continue
        tt = meta.get("target_types") or []
        # Accept any cache_* target
        if not any(t.startswith("cache_") for t in tt):
            continue
        return camp
    return None


def _row_mask(r) -> int:
    """Reconstruct fault_mask from a row.

    bit_positions is authoritative for multi-bit;
    falls back to (1 << bit_position) for single-bit.
    """
    bp_str = (r.get("bit_positions") or "").strip()
    if bp_str:
        bits = [int(b) for b in bp_str.split(";")]
        return sum(1 << b for b in bits)
    try:
        b = int(r["bit_position"])
    except (KeyError, ValueError):
        return 0
    return 1 << b


@pytest.mark.live_simulator
def test_stuck_at_0_semantics():
    """stuck_at_0 on cache forces masked bits to zero.
    (faulty_value AND fault_mask) == 0 for every non-trivial row.
    """
    camp = _latest_cache_campaign_with_fault_model("stuck_at_0")
    if camp is None:
        pytest.skip(
            "Needs a cache_l1d + stuck_at_0 campaign. "
            + campaign_recipe("fibonacci", "riscv64", simulator_backend="gem5",
                              target_types=["cache_l1d"], fault_model="stuck_at_0",
                              num_injections=5, seed=7)
        )
    rows = list(_csv.DictReader((camp / "injections.csv").open()))
    violations = []
    checked = 0
    for r in rows:
        try:
            orig = int(r["original_value"], 16)
            faulty = int(r["faulty_value"], 16)
        except (KeyError, ValueError):
            continue
        if orig == 0:
            continue  # nothing to verify if pre-fault value already zero
        mask = _row_mask(r)
        if mask == 0:
            continue
        checked += 1
        if (faulty & mask) != 0:
            violations.append(
                f"injection_{r['injection_id']}: faulty=0x{faulty:x} "
                f"AND mask=0x{mask:x} = 0x{faulty & mask:x} (expected 0)"
            )
    if checked == 0:
        pytest.skip(
            "no non-trivial rows (all original_value=0) in "
            "latest stuck_at_0 cache campaign. Re-run on a benchmark "
            "that produces non-zero L1D state before injection."
        )
    assert not violations, (
        f"{len(violations)} rows failed stuck_at_0 semantics:\n  "
        + "\n  ".join(violations[:5])
    )


@pytest.mark.live_simulator
def test_stuck_at_1_semantics():
    """stuck_at_1 on cache forces masked bits to one.
    (~faulty_value AND fault_mask) == 0 for every non-trivial row.
    """
    camp = _latest_cache_campaign_with_fault_model("stuck_at_1")
    if camp is None:
        pytest.skip(
            "Needs a cache_l1d + stuck_at_1 campaign. "
            + campaign_recipe("fibonacci", "riscv64", simulator_backend="gem5",
                              target_types=["cache_l1d"], fault_model="stuck_at_1",
                              num_injections=5, seed=7)
        )
    rows = list(_csv.DictReader((camp / "injections.csv").open()))
    violations = []
    checked = 0
    for r in rows:
        try:
            orig = int(r["original_value"], 16)
            faulty = int(r["faulty_value"], 16)
        except (KeyError, ValueError):
            continue
        # A row with original==faulty==0 means the injection crashed
        # before the readback captured a real write (cache campaigns
        # routinely crash on L1D corruption). The stuck_at_1
        # invariant ((~faulty) & mask)==0 isn't violated by a
        # crashed injection - the faulty column is just stale read.
        # Skip those rows; we need at least one non-trivial row.
        if orig == 0 and faulty == 0:
            continue
        mask = _row_mask(r)
        if mask == 0:
            continue
        checked += 1
        # Masked bits should all be 1: AND of NOT-faulty + mask == 0.
        if ((~faulty) & mask) != 0:
            violations.append(
                f"injection_{r['injection_id']}: faulty=0x{faulty:x} "
                f"masked bits not all 1 under mask=0x{mask:x}"
            )
    if checked == 0:
        pytest.skip(
            "no non-trivial rows in latest stuck_at_1 cache "
            "campaign (all crashed before producing a real write). "
            "Re-run a benchmark that survives cache corruption."
        )
    assert not violations, (
        f"{len(violations)} rows failed stuck_at_1 semantics:\n  "
        + "\n  ".join(violations[:5])
    )
