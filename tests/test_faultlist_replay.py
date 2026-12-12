# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Offline tests for pre-generated faultlist replay (CSV ingest).

Covers the FIM-native faultlist CSV format only. Nothing here references
any external simulator's report format, mask convention, or outcome
dictionary -- parsing a foreign report into this CSV, and diffing outcomes,
are external-harness concerns, not part of the tool.
"""

import csv
from typing import Optional, Tuple

import pytest

from fim.campaigns.base_campaign import (
    BaseCampaign,
    FaultSpec,
    CampaignSetupError,
)
from fim.core.fault_models import FaultModel


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def concrete_campaign_class():
    class TestCampaign(BaseCampaign):
        def inject_fault(self, target, fault_model, bit_position=None):
            return (0x1234, 0x1235, bit_position or 0)

        def _select_injection_target(self) -> Tuple[str, str]:
            return ("register", "x10")

    return TestCampaign


def _write_config(tmp_path, extra=""):
    cfg = f"""
benchmark: "test_benchmark"
seed: 42
num_injections: 5
target_types:
  - "register"
target_registers:
  - "x10"
  - "x11"
fault_model: "single_bit_flip"
timeout: 10
bit_width: 64
min_instructions: 100
max_instructions: 10000
output_dir: "{tmp_path / 'results'}"
{extra}
"""
    p = tmp_path / "config.yaml"
    p.write_text(cfg)
    return str(p)


def _write_faultlist(path, rows, fieldnames):
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            w.writerow(r)


# ---------------------------------------------------------------------------
# Round-trip is lossless
# ---------------------------------------------------------------------------

def test_round_trip_lossless():
    """A FaultSpec -> CSV row -> FaultSpec preserves every field."""
    original = [
        FaultSpec(0, 1000, "register", "x10", bit_position=6),
        FaultSpec(1, 2500, "memory", "0x80001000", bit_position=3),
        FaultSpec(2, 4096, "register", "a3", bit_position=1,
                  bit_positions=[1, 3, 5]),
    ]
    cols = ["injection_id", "instruction_count", "target_type",
            "target_name", "bit_position", "bit_positions"]

    rebuilt = []
    for fs in original:
        row = {
            "injection_id": fs.index + 1,
            "instruction_count": fs.instruction_count,
            "target_type": fs.target_type,
            "target_name": fs.target_name,
            "bit_position": fs.bit_position,
            "bit_positions": (";".join(str(b) for b in fs.bit_positions)
                              if fs.bit_positions else ""),
        }
        # ensure only declared columns are present
        assert set(row) == set(cols)
        rebuilt.append(FaultSpec.from_csv_row(row))

    for a, b in zip(original, rebuilt):
        assert a.index == b.index
        assert a.instruction_count == b.instruction_count
        assert a.target_type == b.target_type
        assert a.target_name == b.target_name
        assert a.bit_position == b.bit_position
        assert a.bit_positions == b.bit_positions
        assert a.fault_mask == b.fault_mask


# ---------------------------------------------------------------------------
# Multi-bit parse
# ---------------------------------------------------------------------------

def test_multi_bit_positions_parse():
    fs = FaultSpec.from_csv_row({
        "injection_id": "1", "instruction_count": "100",
        "target_type": "register", "target_name": "x10",
        "bit_position": "3", "bit_positions": "3;7;9",
    })
    assert fs.bit_positions == [3, 7, 9]
    assert fs.bit_position == 3
    assert fs.fault_mask == (1 << 3) | (1 << 7) | (1 << 9)


def test_single_bit_no_positions_column():
    fs = FaultSpec.from_csv_row({
        "injection_id": "1", "instruction_count": "100",
        "target_type": "register", "target_name": "x10",
        "bit_position": "6",
    })
    assert fs.bit_positions is None
    assert fs.bit_position == 6
    assert fs.fault_mask == (1 << 6)


def test_empty_bit_positions_treated_as_single_bit():
    fs = FaultSpec.from_csv_row({
        "injection_id": "1", "instruction_count": "100",
        "target_type": "register", "target_name": "x10",
        "bit_position": "2", "bit_positions": "",
    })
    assert fs.bit_positions is None
    assert fs.bit_position == 2


# ---------------------------------------------------------------------------
# Memory 8-bit cap
# ---------------------------------------------------------------------------

def test_memory_bit_position_over_8_rejected():
    with pytest.raises(ValueError, match=r"outside the 1-byte access"):
        FaultSpec.from_csv_row({
            "injection_id": "1", "instruction_count": "100",
            "target_type": "memory", "target_name": "0x80001000",
            "bit_position": "12",
        })


def test_memory_bit_positions_over_8_rejected():
    with pytest.raises(ValueError, match=r"outside the 1-byte access"):
        FaultSpec.from_csv_row({
            "injection_id": "1", "instruction_count": "100",
            "target_type": "memory", "target_name": "0x80001000",
            "bit_position": "1", "bit_positions": "1;9",
        })


def test_memory_bit_in_byte_ok():
    fs = FaultSpec.from_csv_row({
        "injection_id": "1", "instruction_count": "100",
        "target_type": "memory", "target_name": "0x80001000",
        "bit_position": "7",
    })
    assert fs.bit_position == 7
    assert fs.fault_mask == (1 << 7)


def test_register_bit_over_8_allowed():
    """The byte cap is memory-only; registers may flip high bits."""
    fs = FaultSpec.from_csv_row({
        "injection_id": "1", "instruction_count": "100",
        "target_type": "register", "target_name": "x10",
        "bit_position": "40",
    })
    assert fs.bit_position == 40


# ---------------------------------------------------------------------------
# Required-column + target_type validation
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("missing", [
    "injection_id", "instruction_count", "target_type",
    "target_name", "bit_position",
])
def test_missing_required_column_raises(missing):
    row = {
        "injection_id": "1", "instruction_count": "100",
        "target_type": "register", "target_name": "x10",
        "bit_position": "6",
    }
    del row[missing]
    with pytest.raises(ValueError, match=missing):
        FaultSpec.from_csv_row(row)


def test_bad_target_type_raises():
    with pytest.raises(ValueError, match="target_type"):
        FaultSpec.from_csv_row({
            "injection_id": "1", "instruction_count": "100",
            "target_type": "flash", "target_name": "x10",
            "bit_position": "6",
        })


def test_non_integer_field_raises():
    with pytest.raises(ValueError, match="non-integer"):
        FaultSpec.from_csv_row({
            "injection_id": "1", "instruction_count": "oops",
            "target_type": "register", "target_name": "x10",
            "bit_position": "6",
        })


# ---------------------------------------------------------------------------
# One row -> one spec, injection_id order
# ---------------------------------------------------------------------------

def test_load_orders_by_injection_id(tmp_path, concrete_campaign_class):
    fl = tmp_path / "fl.csv"
    cols = ["injection_id", "instruction_count", "target_type",
            "target_name", "bit_position"]
    # Deliberately out of order in the file.
    _write_faultlist(fl, [
        {"injection_id": 3, "instruction_count": 300,
         "target_type": "register", "target_name": "x12", "bit_position": 2},
        {"injection_id": 1, "instruction_count": 100,
         "target_type": "register", "target_name": "x10", "bit_position": 0},
        {"injection_id": 2, "instruction_count": 200,
         "target_type": "register", "target_name": "x11", "bit_position": 1},
    ], cols)

    cfg = _write_config(tmp_path, extra=f'faultlist_csv: "{fl}"')
    campaign = concrete_campaign_class(cfg)
    faultlist = campaign._load_faultlist_from_csv(str(fl))

    assert [fs.index for fs in faultlist] == [0, 1, 2]
    assert [fs.target_name for fs in faultlist] == ["x10", "x11", "x12"]
    assert [fs.instruction_count for fs in faultlist] == [100, 200, 300]


def test_load_empty_file_raises(tmp_path, concrete_campaign_class):
    fl = tmp_path / "empty.csv"
    _write_faultlist(fl, [], ["injection_id", "instruction_count",
                              "target_type", "target_name", "bit_position"])
    cfg = _write_config(tmp_path, extra=f'faultlist_csv: "{fl}"')
    campaign = concrete_campaign_class(cfg)
    with pytest.raises(CampaignSetupError, match="no data rows"):
        campaign._load_faultlist_from_csv(str(fl))


def test_load_missing_file_raises(tmp_path, concrete_campaign_class):
    cfg = _write_config(tmp_path, extra='faultlist_csv: "/nope/missing.csv"')
    campaign = concrete_campaign_class(cfg)
    with pytest.raises(CampaignSetupError, match="not found"):
        campaign._load_faultlist_from_csv("/nope/missing.csv")


# ---------------------------------------------------------------------------
# A prior injections.csv loads as a faultlist
# ---------------------------------------------------------------------------

def test_prior_injections_csv_loads(tmp_path, concrete_campaign_class):
    """Full injections.csv columns (with result columns) must load; the
    extra columns are ignored, not errored on."""
    fl = tmp_path / "injections.csv"
    cols = ["injection_id", "timestamp", "instruction_count", "target_type",
            "target_name", "original_value", "faulty_value", "bit_position",
            "outcome", "execution_time", "exit_code", "timed_out",
            "sdc_details", "state_match"]
    _write_faultlist(fl, [
        {"injection_id": 1, "timestamp": "2026-06-08T00:00:00",
         "instruction_count": 1500, "target_type": "register",
         "target_name": "x10", "original_value": "0xdead",
         "faulty_value": "0xdeae", "bit_position": 0, "outcome": "masked",
         "execution_time": "0.5", "exit_code": 0, "timed_out": "False",
         "sdc_details": "", "state_match": "True"},
        {"injection_id": 2, "timestamp": "2026-06-08T00:00:01",
         "instruction_count": 2500, "target_type": "memory",
         "target_name": "0x80001000", "original_value": "0x00",
         "faulty_value": "0x40", "bit_position": 6, "outcome": "sdc",
         "execution_time": "0.6", "exit_code": 0, "timed_out": "False",
         "sdc_details": "result differs", "state_match": "False"},
    ], cols)

    cfg = _write_config(tmp_path, extra=f'faultlist_csv: "{fl}"')
    campaign = concrete_campaign_class(cfg)
    faultlist = campaign._load_faultlist_from_csv(str(fl))

    assert len(faultlist) == 2
    assert faultlist[0].target_name == "x10"
    assert faultlist[0].bit_position == 0
    assert faultlist[1].target_type == "memory"
    assert faultlist[1].bit_position == 6


def test_row_count_mismatch_warns_not_errors(tmp_path, concrete_campaign_class):
    """num_injections=5 (from the config) vs 2 CSV rows: CSV wins, warning
    only, no raise."""
    fl = tmp_path / "fl.csv"
    cols = ["injection_id", "instruction_count", "target_type",
            "target_name", "bit_position"]
    _write_faultlist(fl, [
        {"injection_id": 1, "instruction_count": 100,
         "target_type": "register", "target_name": "x10", "bit_position": 0},
        {"injection_id": 2, "instruction_count": 200,
         "target_type": "register", "target_name": "x11", "bit_position": 1},
    ], cols)
    cfg = _write_config(tmp_path, extra=f'faultlist_csv: "{fl}"')
    campaign = concrete_campaign_class(cfg)
    faultlist = campaign._load_faultlist_from_csv(str(fl))
    assert len(faultlist) == 2  # CSV authoritative, not the config's 5


# ---------------------------------------------------------------------------
# faultlist_csv unset leaves the PRNG path
# ---------------------------------------------------------------------------

def test_faultlist_csv_unset_uses_prng_path(tmp_path, concrete_campaign_class):
    """No faultlist_csv -> config has no such key -> the run() branch picks
    _generate_faultlist. We assert the config default is absent/null and the
    PRNG generator is deterministic for a fixed seed."""
    cfg = _write_config(tmp_path)  # no faultlist_csv line
    campaign = concrete_campaign_class(cfg)
    assert not campaign.config.get("faultlist_csv")

    # The PRNG-driven generator is deterministic for a fixed seed; two
    # instances with the same seed produce identical faultlists. This is the
    # invariant replay mode must not perturb.
    from fim.utils.prng import SeededPRNG
    campaign.total_instructions = 10000  # instruction count from the synthetic Golden
    campaign.prng = SeededPRNG(seed=campaign.config["seed"])
    campaign.fault_model = campaign._create_fault_model()
    fl_a = campaign._generate_faultlist()

    campaign2 = concrete_campaign_class(cfg)
    campaign2.total_instructions = 10000  # instruction count from the synthetic Golden
    campaign2.prng = SeededPRNG(seed=campaign2.config["seed"])
    campaign2.fault_model = campaign2._create_fault_model()
    fl_b = campaign2._generate_faultlist()

    assert [(f.index, f.instruction_count, f.target_type, f.target_name,
             f.bit_position) for f in fl_a] == \
           [(f.index, f.instruction_count, f.target_type, f.target_name,
             f.bit_position) for f in fl_b]
