# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""power_model provenance column.

The c906.xml template header carries an honest disclaimer ("generic
OoO core, NOT calibrated"). That disclaimer does not travel with the
CSV. The power_model column makes the provenance label ride on every row that
has any power column populated.

Calibration flips the marker in c906.xml (for example from
mcpat_generic_ooo_reference to mcpat_c906_calibrated) and the column
updates automatically without any code change.
"""

from __future__ import annotations

import csv as _csv
import os
from pathlib import Path

import pytest
from conftest import (  # noqa: E402
    CAMPAIGN_MISSING_REASON,
    campaign_results as _campaign_results,
    campaign_repo as _campaign_repo,
)


def test_dataclass_has_power_model_field():
    """InjectionResult declares power_model and the CSV writer
    emits the column."""
    from fim.campaigns.base_campaign import InjectionResult

    r = InjectionResult(
        injection_id=0, instruction_count=0,
        target_type="register", target_name="x0",
        original_value=0, faulty_value=0, bit_position=0,
    )
    assert hasattr(r, "power_model"), (
        "InjectionResult is missing the power_model attribute."
    )
    assert r.power_model is None, (
        "power_model default should be None (not 'set' until "
        "the producer fills it)."
    )
    d = r.to_dict()
    assert "power_model" in d, (
        "to_dict() must emit a 'power_model' column for the CSV."
    )
    # Default-empty when not set, never sentinel strings.
    assert d["power_model"] == "", (
        f"default power_model should be '' for empty CSV cell, "
        f"got {d['power_model']!r}"
    )


def test_producer_sets_power_model(tmp_path):
    """run_mcpat returns 'power_model' alongside the numeric
    fields when the parser extracted at least one power value.

    Tested via _parse_mcpat_stdout + _infer_power_model on a synthetic
    McPAT output + the deployed c906.xml header marker, so no live
    gem5 binary needed.
    """
    from fim.core.gem5_producers import _parse_mcpat_stdout, _infer_power_model

    # Synthetic mcpat stdout with the exact phrasing the regex needs.
    sample = (
        "McPAT (version 0.8 of Aug, 2010) results\n"
        "System:\n"
        "    Area = 15.1334 mm^2\n"
        "    Runtime Dynamic Power = 0.656755 W\n"
        "    Core 0:\n"
        "        Area = 10.8 mm^2\n"
        "        Runtime Dynamic Power = 0.656755 W\n"
    )
    parsed = _parse_mcpat_stdout(sample)
    assert parsed.get("total_power_W") == pytest.approx(0.656755), parsed
    assert parsed.get("core_power_W") == pytest.approx(0.656755), parsed

    # Infer power_model from the deployed c906.xml header marker.
    c906 = Path(__file__).resolve().parent.parent / "fim" / "configs" / "mcpat" / "c906.xml"
    if not c906.is_file():
        pytest.skip(f"Needs {c906}")
    label = _infer_power_model(str(c906))
    # Accept any of the three valid enum values:
    # mcpat_generic_ooo_reference, mcpat_c906_calibrated, and
    # mcpat_c906_inorder (machine_type=1 with dual-column reporting).
    valid_labels = (
        "mcpat_generic_ooo_reference",
        "mcpat_c906_calibrated",
        "mcpat_c906_inorder",
    )
    assert label in valid_labels, (
        f"c906.xml header carries an unknown power_model "
        f"marker {label!r}. Valid: {valid_labels}."
    )

    # Sanity: a template without any marker also resolves to the safe
    # fallback (not silently calibrated).
    other = tmp_path / "unlabeled.xml"
    other.write_text('<?xml version="1.0"?><component id="root"/>')
    assert _infer_power_model(str(other)) == "mcpat_generic_ooo_reference"


def _latest_gem5_mcpat_campaign():
    """Most recent campaign whose injections.csv has at
    least one row with total_power_W populated.
    """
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
            rows = list(_csv.DictReader(csv_path.open()))
        except (OSError, _csv.Error):
            continue
        for r in rows:
            if (r.get("total_power_W") or "").strip():
                return camp
    return None


@pytest.mark.live_simulator
def test_no_power_without_model():
    """Any row with a populated *_power_W column must also
    have power_model populated.

    The invariant is symmetric in spirit but only enforced in one
    direction: a row can legitimately have power_model populated with
    every numeric column empty (McPAT ran but parser missed every
    block). The reverse (power numbers without provenance) is the
    misreading risk the column exists to prevent.
    """
    camp = _latest_gem5_mcpat_campaign()
    if camp is None:
        pytest.skip(
            "Needs a campaign with non-empty total_power_W. "
            "Run a gem5+mcpat campaign first."
        )
    rows = list(_csv.DictReader((camp / "injections.csv").open()))
    if "power_model" not in (rows[0].keys() if rows else []):
        pytest.skip(
            f"{camp.name} predates the power_model column. "
            "Re-run a campaign with the current schema."
        )
    POWER_COLS = ("total_power_W", "core_power_W", "l1d_power_W",
                  "l2_power_W")
    violations = []
    for r in rows:
        has_power = any((r.get(c) or "").strip() for c in POWER_COLS)
        has_model = (r.get("power_model") or "").strip()
        if has_power and not has_model:
            violations.append(
                f"injection_{r.get('injection_id')}: power columns "
                f"populated but power_model empty"
            )
    assert not violations, (
        f"{len(violations)} rows have power without provenance:\n  "
        + "\n  ".join(violations[:5])
    )
