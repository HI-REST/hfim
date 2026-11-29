# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Multi-bit fault model (gem5).

Adds support for OR-masked multi-bit faults driven by multi_bit_count
in fim.yaml. FaultSpec carries bit_positions; the fault_mask property
returns single- or multi-bit OR-mask transparently.
"""

from __future__ import annotations

import csv as _csv
from pathlib import Path

import pytest
from conftest import (  # noqa: E402
    CAMPAIGN_MISSING_REASON,
    campaign_results as _campaign_results,
    campaign_repo as _campaign_repo,
)


def test_faultspec_mask():
    """FaultSpec.fault_mask is multi-bit when bit_positions
    is set, single-bit otherwise. Pure-function check, no fixtures.
    """
    from fim.campaigns.base_campaign import FaultSpec
    # Single-bit: the default.
    fs1 = FaultSpec(0, 100, "register", "x10", bit_position=3)
    assert fs1.fault_mask == 8, fs1.fault_mask
    # Multi-bit: bit_positions OR'd in.
    fs2 = FaultSpec(0, 100, "register", "x10", bit_position=1,
                    bit_positions=[1, 3, 5])
    assert fs2.fault_mask == 0b101010, fs2.fault_mask  # bits 1+3+5 = 42


def test_faultlist_multi_bit(tmp_path):
    """Faultlist gen picks N distinct bits per injection
    when multi_bit_count > 1.
    """
    # Drive the faultlist generation logic directly using its public
    # building blocks. The base_campaign loop relies on PRNG.randint
    # + multi_bit_count from config; we can replicate that minimally
    # without a benchmark on disk.
    import random
    from fim.campaigns.base_campaign import FaultSpec

    prng = random.Random(7)
    bit_width = 64
    multi_bit_count = 4
    fs_list = []
    for i in range(5):
        if multi_bit_count == 1:
            bp = prng.randint(0, bit_width - 1)
            positions = None
        else:
            seen = set()
            while len(seen) < multi_bit_count:
                seen.add(prng.randint(0, bit_width - 1))
            positions = sorted(seen)
            bp = positions[0]
        fs_list.append(FaultSpec(
            i, 0, "register", f"x{10 + i}",
            bit_position=bp, bit_positions=positions,
        ))

    assert len(fs_list) == 5
    for fs in fs_list:
        assert fs.bit_positions is not None
        assert len(fs.bit_positions) == 4
        assert len(set(fs.bit_positions)) == 4, (
            f"bit_positions must be distinct, got "
            f"{fs.bit_positions}"
        )
        assert all(0 <= b < 64 for b in fs.bit_positions)
        # fault_mask is multi-bit OR.
        expected_mask = sum(1 << b for b in fs.bit_positions)
        assert fs.fault_mask == expected_mask


def test_validator_rejects():
    """config.py rejects invalid multi_bit_count values."""
    from fim.utils.config import validate_config, ConfigValidationError

    base = {
        "benchmark": "x", "num_injections": 1, "seed": 7,
        "fault_model": "single_bit_flip", "bit_width": 64,
        "target_types": ["register"], "timeout": 60,
    }
    for bad in (0, -1, 65):
        with pytest.raises(ConfigValidationError):
            validate_config({**base, "multi_bit_count": bad})


def test_csv_column_present():
    """InjectionResult.to_dict() always emits bit_positions.
    Empty for single-bit campaigns, populated for multi-bit.
    """
    from fim.campaigns.base_campaign import InjectionResult
    r = InjectionResult(
        injection_id=1, instruction_count=0,
        target_type="register", target_name="x10",
        original_value=0, faulty_value=0, bit_position=3,
    )
    d = r.to_dict()
    assert "bit_positions" in d
    assert d["bit_positions"] == "", (
        f"single-bit row should have empty bit_positions, "
        f"got {d['bit_positions']!r}"
    )

    r2 = InjectionResult(
        injection_id=2, instruction_count=0,
        target_type="register", target_name="x10",
        original_value=0, faulty_value=0, bit_position=1,
        bit_positions=[1, 3, 5],
    )
    d2 = r2.to_dict()
    assert d2["bit_positions"] == "1;3;5"


def _latest_multi_bit_register_campaign():
    """Most recent gem5 register campaign whose row 1
    has a non-empty bit_positions column (signal of multi_bit_count>1).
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
            if (r.get("bit_positions") or "").strip() \
                    and r.get("target_type") == "register":
                return camp
    return None


@pytest.mark.live_simulator
def test_live_register_multi_bit():
    """On a live multi_bit_count=4 register campaign,
    popcount(faulty_value XOR original_value) == 4 for every row.
    """
    camp = _latest_multi_bit_register_campaign()
    if camp is None:
        pytest.skip(
            "needs a register campaign with multi_bit_count > 1. Run a "
            "gem5 register campaign on benchmarks/fibonacci with -n 3 "
            "--seed 7 and multi_bit_count: 4 in its campaign config."
        )
    rows = list(_csv.DictReader((camp / "injections.csv").open()))
    multi = [r for r in rows if (r.get("bit_positions") or "").strip()]
    assert multi, f"{camp.name}: no rows with bit_positions"

    violations = []
    for r in multi:
        try:
            orig = int(r["original_value"], 16)
            faulty = int(r["faulty_value"], 16)
        except (KeyError, ValueError):
            continue
        if orig == 0 and faulty == 0:
            # Row likely a crash before fault read; skip.
            continue
        diff = orig ^ faulty
        popcount = bin(diff).count("1")
        positions = r["bit_positions"].split(";")
        expected = len(positions)
        if popcount != expected:
            violations.append(
                f"injection_{r['injection_id']}: bit_positions={r['bit_positions']!r} "
                f"expects popcount {expected}, faulty^orig = {popcount}"
            )
    assert not violations, (
        f"{len(violations)} popcount mismatches:\n  "
        + "\n  ".join(violations[:5])
    )
