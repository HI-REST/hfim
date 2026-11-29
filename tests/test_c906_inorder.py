# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""machine_type=1 validation + dual-column power reporting.

An infinite McPAT loop at machine_type=1 is a parameter-combination
issue, not an inherent McPAT 0.8 bug. With the cache geometry, BTB
disabled, phy_Regs spacing, buffer sub-array params and LOP
device_type set, machine_type=1 runs in 1.7 s and produces
architecturally-correct in-order numbers.

The dual-column scheme in injections.csv ships BOTH the raw McPAT
in-order value AND a silicon-typ reference, so downstream analysis
can compute the methodology gap explicitly rather than trust a fudge
factor in the producer.
"""

from __future__ import annotations

import csv as _csv
import re
from pathlib import Path

import pytest
from conftest import (  # noqa: E402
    CAMPAIGN_MISSING_REASON,
    campaign_results as _campaign_results,
    campaign_repo as _campaign_repo,
)


_C906 = Path(__file__).resolve().parent.parent / "fim" / "configs" / "mcpat" / "c906.xml"
_CAMPAIGN_RESULTS = _campaign_results()


def test_machine_type_is_inorder():
    """c906.xml declares machine_type=1 (in-order) AND the
    provenance comment is DATASHEET, not GUESS_NEEDS_CALIBRATION.
    """
    assert _C906.is_file()
    text = _C906.read_text()
    # Locate the System core0 Core block.
    m = re.search(
        r'<component id="system\.core0"[^>]*type="Core">(.*?)'
        r'<component id="system\.core0\.predictor"',
        text, re.DOTALL,
    )
    assert m, "Could not locate system.core0 Core block"
    core = m.group(1)
    # Find the machine_type param + its preceding provenance comment.
    mt_match = re.search(
        r'(<!--[^>]*-->\s*\n\s*)*<param name="machine_type"\s+value="(\d+)"',
        core, re.DOTALL,
    )
    assert mt_match, "machine_type param not found in Core block"
    val = mt_match.group(2)
    assert val == "1", (
        f"machine_type should be 1 (in-order, DATASHEET-correct "
        f"for C906). Got {val}."
    )
    # The provenance for machine_type should be DATASHEET-class now,
    # not GUESS. Scan the ~3 lines preceding the param.
    idx = core.find('<param name="machine_type"')
    context = core[max(0, idx - 600):idx]
    assert "DATASHEET" in context, (
        "machine_type provenance should be DATASHEET-class "
        "(machine_type=1 runs). Found "
        "context did not mention DATASHEET."
    )
    assert "GUESS_NEEDS_CALIBRATION" not in context.split('<param')[-1], (
        "machine_type still labeled GUESS_NEEDS_CALIBRATION "
        "but it runs and produces correct numbers."
    )


def test_powermodel_metadata_table_complete():
    """Producer's _POWER_MODEL_METADATA table covers every
    enum value the producer can emit. Catches the case where someone
    adds a new template (with a new power_model marker) and forgets
    to register the corresponding silicon-typ + note pair.
    """
    from fim.core.gem5_producers import (
        _POWER_MODEL_METADATA, _power_model_metadata,
    )
    required = (
        "mcpat_generic_ooo_reference",
        "mcpat_c906_calibrated",
        "mcpat_c906_inorder",
    )
    for enum in required:
        assert enum in _POWER_MODEL_METADATA, (
            f"power_model metadata table is missing entry "
            f"for {enum!r}. Add a (note, silicon_typ) tuple."
        )
        note, sil = _power_model_metadata(enum)
        # Notes can be empty for reference templates; silicon_typ
        # can be None for the same reason. The TUPLE structure must
        # be there.
        assert isinstance(note, str), f"{enum}: note not str"
        assert sil is None or isinstance(sil, float), (
            f"{enum}: silicon_typ not None/float, got {type(sil)}"
        )


def test_dataclass_has_dual_columns():
    """InjectionResult has power_model_note +
    total_power_W_silicon_typ fields, both emitted by to_dict().
    """
    from fim.campaigns.base_campaign import InjectionResult
    r = InjectionResult(
        injection_id=0, instruction_count=0,
        target_type="register", target_name="x0",
        original_value=0, faulty_value=0, bit_position=0,
    )
    for attr in ("power_model_note", "total_power_W_silicon_typ"):
        assert hasattr(r, attr), (
            f"InjectionResult missing {attr}"
        )
    d = r.to_dict()
    for col in ("power_model_note", "total_power_W_silicon_typ"):
        assert col in d, (
            f"to_dict() missing column {col!r}"
        )


def _latest_inorder_campaign():
    """Most recent campaign whose power_model is mcpat_c906_inorder
    AND has a populated total_power_W.
    """
    if _CAMPAIGN_RESULTS is None or not _CAMPAIGN_RESULTS.is_dir():
        return None
    for camp in sorted(
        _CAMPAIGN_RESULTS.glob("*_riscv64_*"),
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
            if (r.get("total_power_W") or "").strip() \
                    and r.get("power_model") == "mcpat_c906_inorder":
                return camp
    return None


@pytest.mark.live_simulator
def test_live_campaign_has_dual_columns_populated():
    """On the most recent mcpat_c906_inorder campaign, rows
    with non-empty total_power_W also have non-empty
    power_model_note AND total_power_W_silicon_typ. Power without
    methodology gap documentation is the trap this check closes.
    """
    camp = _latest_inorder_campaign()
    if camp is None:
        pytest.skip(
            "Needs a fibonacci+gem5+mcpat campaign with "
            "power_model=mcpat_c906_inorder. Run a fresh mcpat campaign."
        )
    rows = list(_csv.DictReader((camp / "injections.csv").open()))
    violations = []
    for r in rows:
        if not (r.get("total_power_W") or "").strip():
            continue
        if not (r.get("power_model_note") or "").strip():
            violations.append(
                f"injection_{r.get('injection_id')}: total_power_W populated "
                f"but power_model_note empty"
            )
        if not (r.get("total_power_W_silicon_typ") or "").strip():
            violations.append(
                f"injection_{r.get('injection_id')}: total_power_W populated "
                f"but total_power_W_silicon_typ empty"
            )
    assert not violations, (
        f"{len(violations)} dual-column gaps:\n  "
        + "\n  ".join(violations[:5])
    )
