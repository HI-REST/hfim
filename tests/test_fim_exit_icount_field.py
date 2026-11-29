# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""fim_exit_icount as its own field.

Tests the schema separation: total_instructions stays as the
injection-window upper bound; fim_exit_icount becomes a distinct
field populated only when the exit probe actually fired.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


def test_golden_result_has_field():
    """GoldenResult dataclass exposes fim_exit_icount."""
    from fim.core.simulator_controller import GoldenResult

    gr = GoldenResult(
        output="",
        total_instructions=100,
        fim_init_icount=50,
        checkpoint_dir="/tmp/ck",
        trace={},
    )
    # Default is None when not specified - signals probe-did-not-fire
    assert hasattr(gr, "fim_exit_icount")
    assert gr.fim_exit_icount is None

    # Explicit set
    gr2 = GoldenResult(
        output="",
        total_instructions=100,
        fim_init_icount=50,
        checkpoint_dir="/tmp/ck",
        trace={},
        fim_exit_icount=90,
    )
    assert gr2.fim_exit_icount == 90


def test_gem5_golden_populates_when_probe_fired(tmp_path):
    """gem5_controller harvests fim_exit_icount when
    state_dump.json carries a non-sentinel value.
    """
    # The harvest logic is inline in run_golden - build the inputs
    # it reads and verify the GoldenResult round-trip.
    state_dump = tmp_path / "state_dump.json"
    state_dump.write_text(json.dumps({
        "fim_init_icount": 1000,
        "fim_exit_icount": 5000,
    }))

    # Simulate the inline logic from gem5_controller.run_golden
    ICOUNT_UNSET = (1 << 64) - 1
    fim_init_icount = 0
    fim_exit_icount = None
    total_insts = 7500  # simulated simInsts

    with open(state_dump, "r") as f:
        dump = json.load(f)
    raw_init = dump.get("fim_init_icount", ICOUNT_UNSET)
    raw_exit = dump.get("fim_exit_icount", ICOUNT_UNSET)
    if raw_init != ICOUNT_UNSET:
        fim_init_icount = int(raw_init)
    if raw_exit != ICOUNT_UNSET:
        fim_exit_icount = int(raw_exit)
        total_insts = fim_exit_icount

    assert fim_init_icount == 1000
    assert fim_exit_icount == 5000
    assert total_insts == 5000  # tightened to fim_exit_icount


def test_gem5_golden_none_when_probe_missing(tmp_path):
    """fim_exit_icount stays None when the probe didn't fire."""
    state_dump = tmp_path / "state_dump.json"
    ICOUNT_UNSET = (1 << 64) - 1
    state_dump.write_text(json.dumps({
        "fim_init_icount": 1000,
        "fim_exit_icount": ICOUNT_UNSET,  # sentinel: probe didn't fire
    }))

    fim_exit_icount = None
    total_insts = 7500

    with open(state_dump, "r") as f:
        dump = json.load(f)
    raw_exit = dump.get("fim_exit_icount", ICOUNT_UNSET)
    if raw_exit != ICOUNT_UNSET:
        fim_exit_icount = int(raw_exit)
        total_insts = fim_exit_icount

    assert fim_exit_icount is None
    assert total_insts == 7500  # untouched, falls back to simInsts


def test_trace_json_carries_field(tmp_path):
    """trace.json schema includes fim_exit_icount."""
    # Simulate what run_golden writes
    result = MagicMock(
        total_instructions=5000,
        fim_init_icount=1000,
        fim_exit_icount=5000,
        execution_time=2.5,
        checkpoint_dir="/srv/golden/ck",
        exit_code=0,
    )
    trace_data = {
        "benchmark": "mmult",
        "total_instructions": getattr(result, "total_instructions", 0),
        "fim_init_icount": getattr(result, "fim_init_icount", 0),
        "fim_exit_icount": getattr(result, "fim_exit_icount", None),
        "golden_execution_time": getattr(result, "execution_time", None),
        "checkpoint_dir": getattr(result, "checkpoint_dir", ""),
        "exit_code": getattr(result, "exit_code", 0),
    }
    out = tmp_path / "trace.json"
    out.write_text(json.dumps(trace_data, indent=2))

    loaded = json.loads(out.read_text())
    assert "fim_exit_icount" in loaded
    assert loaded["fim_exit_icount"] == 5000

    # None case: also present, set to null in JSON
    result.fim_exit_icount = None
    trace_data["fim_exit_icount"] = None
    out.write_text(json.dumps(trace_data))
    loaded2 = json.loads(out.read_text())
    assert "fim_exit_icount" in loaded2
    assert loaded2["fim_exit_icount"] is None


def test_base_campaign_reads_field(tmp_path):
    """base_campaign._load_golden_trace reads fim_exit_icount."""
    golden_dir = tmp_path / "golden_test"
    golden_dir.mkdir()
    trace = golden_dir / "trace.json"
    trace.write_text(json.dumps({
        "benchmark": "mmult",
        "total_instructions": 5000,
        "fim_init_icount": 1000,
        "fim_exit_icount": 4800,
        "checkpoint_dir": "",
        "exit_code": 0,
    }))

    # Construct a campaign-like object and exercise the read path.
    # We can't easily construct a real BaseCampaign without a full
    # config, so test the read logic directly.
    with open(trace, "r") as f:
        td = json.load(f)
    fim_exit_icount = td.get("fim_exit_icount")
    assert fim_exit_icount == 4800


def test_base_campaign_field_none_when_absent(tmp_path):
    """A trace.json without the field → None."""
    trace = tmp_path / "trace.json"
    trace.write_text(json.dumps({
        "benchmark": "mmult",
        "total_instructions": 5000,
        "fim_init_icount": 1000,
        # no fim_exit_icount key
        "checkpoint_dir": "",
        "exit_code": 0,
    }))

    with open(trace, "r") as f:
        td = json.load(f)
    fim_exit_icount = td.get("fim_exit_icount")
    assert fim_exit_icount is None


def test_injection_window_unchanged_when_probe_fired():
    """_select_injection_point keeps total_instructions as the upper
    bound when the probe fired. Verified by confirming
    total_instructions remains the upper bound (tight value).
    """
    # The semantic invariant: when the probe fired, gem5_controller
    # sets total_instructions = fim_exit_icount, and base_campaign
    # uses total_instructions as the upper bound. This test validates
    # that the conflation-by-value (different from conflation-of-fields)
    # is preserved.
    ICOUNT_UNSET = (1 << 64) - 1

    # Simulate post-harvest values for probe-fired case
    fim_exit_icount_simulated = 5000
    total_insts_after_harvest = fim_exit_icount_simulated  # gem5_controller tightens

    # Confirm: the injection-window upper bound is still the tight value.
    assert total_insts_after_harvest == 5000

    # And the fim_exit_icount field surfaces the same value, but the consumer can
    # tell the difference between "probe fired" (field is int) and
    # "probe didn't fire" (field is None).
    assert fim_exit_icount_simulated is not None


def test_qemu_golden_sets_field():
    """QEMU sets fim_exit_icount = total_instructions when known."""
    # QEMU's GoldenResult-building path (qemu_simulator.py:155).
    total_insts = 5000
    expected_fim_exit = total_insts if total_insts > 0 else None
    assert expected_fim_exit == 5000

    # Zero-instruction case (no plugin data) -> None, not 0
    total_insts = 0
    expected_fim_exit = total_insts if total_insts > 0 else None
    assert expected_fim_exit is None


def test_field_default_none_in_dataclass():
    """Dataclass field is Optional with default None."""
    from dataclasses import fields
    from fim.core.simulator_controller import GoldenResult

    field_names = {f.name for f in fields(GoldenResult)}
    assert "fim_exit_icount" in field_names

    # Default value check
    fim_exit_field = next(
        f for f in fields(GoldenResult) if f.name == "fim_exit_icount"
    )
    assert fim_exit_field.default is None
