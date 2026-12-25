# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""gem5 producer unit tests.

These tests validate the producers in `fim/core/gem5_producers.py` against
fixture m5out directories. They are OFFLINE - no gem5 invocation needed.
Live-simulator end-to-end tests are in test_cache_injection / test_dramsim3 /
test_mcpat / test_nvmain.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fim.core.gem5_producers import (
    parse_cache_injection_report,
    parse_cache_ecc_verdict,
    parse_dramsim3_json,
    parse_nvmain_stats,
    populate_result_from_m5out,
    _parse_mcpat_stdout,
)


FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "gem5_sample_m5out"


# ── Cache producer ───────────────────────────────────────────────────────────


def _report(directory, target, fault_type="cache"):
    """injection_report.json as FIMController::writeReport writes it."""
    (Path(directory) / "injection_report.json").write_text(json.dumps({
        "fault_type": fault_type, "fault_model": "bit_flip", "target": target,
        "mask": "0x0000000000000008", "injected_at_inst": 1000,
        "original_value": "0x0000000000000012", "faulty_value": "0x000000000000001a",
    }))


@pytest.mark.parametrize("target,cell", [
    ("cache[set=12,way=1,off=24]", {"set": 12, "way": 1, "block_offset": 24}),
    ("cache[set=0,way=0,off=0,valid=7/32]", {"set": 0, "way": 0, "block_offset": 0}),
    ("cache[set=3,way=1,off=63,invalid]", {"set": 3, "way": 1, "block_offset": 63}),
    ("cache_tag[set=5,way=2]", {"set": 5, "way": 2, "cache_level": "l1d"}),
    ("cache_tag_shadow[set=5,way=3]", {"set": 5, "way": 3, "cache_level": "l1d"}),
    ("coherence[set=9,way=1].DirtyBit", {"set": 9, "way": 1, "cache_level": "l1d"}),
    ("x10", {}),
    ("mem[0x0000000000001000]", {}),
    ("nvm_tags[line=000000001000]", {}),
])
def test_parse_cache_injection_report(tmp_path, target, cell):
    """The cell is read from the target the injector reports."""
    _report(tmp_path, target)
    assert parse_cache_injection_report(str(tmp_path)) == cell


def test_parse_cache_injection_report_missing_file():
    """No file → empty dict, no exception."""
    assert parse_cache_injection_report("/nonexistent/path") == {}


@pytest.mark.parametrize("text", ["{not json", "[]", "null", "{}"])
def test_parse_cache_injection_report_malformed_json(tmp_path, text):
    """A report that is not one → empty dict, no raise."""
    (tmp_path / "injection_report.json").write_text(text)
    assert parse_cache_injection_report(str(tmp_path)) == {}


# ── DRAMsim3 producer ───────────────────────────────────────────────────────


def test_parse_dramsim3_json_real_fixture():
    """Parses the senior's actual dramsim3.json fixture.

    Total energy for the sample run: 49320979.2 pJ → 4.932e-5 J.
    """
    out = parse_dramsim3_json(str(FIXTURE_DIR))
    assert "dram_energy_J" in out
    assert out["dram_energy_J"] == pytest.approx(49320979.2e-12)


def test_parse_dramsim3_json_multi_channel(tmp_path):
    """Sums total_energy across multiple channels."""
    data = {
        "0": {"total_energy": 1e12, "channel": 0},
        "1": {"total_energy": 2e12, "channel": 1},
    }
    (tmp_path / "dramsim3.json").write_text(json.dumps(data))
    out = parse_dramsim3_json(str(tmp_path))
    assert out["dram_energy_J"] == pytest.approx(3.0)


def test_parse_dramsim3_json_missing_file():
    assert parse_dramsim3_json("/nonexistent") == {}


def test_parse_dramsim3_json_zero_energy_returns_empty(tmp_path):
    """Degenerate run with 0 energy → producer returns {} (don't pollute schema)."""
    (tmp_path / "dramsim3.json").write_text(json.dumps({"0": {"total_energy": 0}}))
    assert parse_dramsim3_json(str(tmp_path)) == {}


# ── McPAT producer (parser only; binary invocation not unit-tested) ─


def test_parse_mcpat_stdout_full_dump():
    """Synthetic McPAT 0.8-style stdout matching the real schema
    the producer parses (System: ... Runtime Dynamic Power = X W;
    Core 0: ... Runtime Dynamic Power = X W; Data Cache: ... Runtime
    Dynamic Power = X W).
    """
    mcpat_text = """
  System:
    Area = 12.5 mm^2
    Runtime Dynamic Power = 4.2 W

      Core 0:
        Area = 10.0 mm^2
        Runtime Dynamic Power = 2.1 W

          Data Cache:
            Area = 0.5 mm^2
            Runtime Dynamic Power = 0.4 W

  L2 Cache:
    Area = 1.0 mm^2
    Gate Leakage Power = 0.02 W
    Runtime Dynamic Power = 0.8 W
"""
    out = _parse_mcpat_stdout(mcpat_text)
    assert out["total_power_W"] == pytest.approx(4.2)
    assert out["total_area_mm2"] == pytest.approx(12.5)
    assert out["core_power_W"] == pytest.approx(2.1)
    assert out["l1d_power_W"] == pytest.approx(0.4)
    assert out["l2_power_W"] == pytest.approx(0.8)


def test_parse_mcpat_stdout_partial():
    """Some fields missing → partial dict, no exception, no zero-padding."""
    out = _parse_mcpat_stdout(
        "  System:\n    Runtime Dynamic Power = 1.5 W\n"
    )
    assert out == {"total_power_W": 1.5}


def test_parse_mcpat_stdout_empty():
    assert _parse_mcpat_stdout("") == {}


# ── NVMain endurance producer ────────────────────────────────────────────────


def test_parse_nvmain_stats_normal(tmp_path):
    """Healthy run: MaxWritesPerCell varies, no failures."""
    (tmp_path / "NVMainStats.log").write_text(
        "NVMain0.0.MaxWritesPerCell = 1234\n"
        "NVMain0.1.MaxWritesPerCell = 5678\n"
        "NVMain0.0.EnduranceFailureCount = 0\n"
        "NVMain0.1.EnduranceFailureCount = 0\n"
    )
    out = parse_nvmain_stats(str(tmp_path))
    assert out["dram_writes_per_cell_max"] == 5678
    assert out["endurance_failed"] is False


def test_parse_nvmain_stats_with_failures(tmp_path):
    """Failed run: at least one cell dead."""
    (tmp_path / "NVMainStats.log").write_text(
        "NVMain0.3.MaxWritesPerCell = 100000\n"
        "NVMain0.3.EnduranceFailureCount = 1\n"
    )
    out = parse_nvmain_stats(str(tmp_path))
    assert out["dram_writes_per_cell_max"] == 100000
    assert out["endurance_failed"] is True


def test_parse_nvmain_stats_missing_file():
    assert parse_nvmain_stats("/nonexistent") == {}


# ── Orchestrator + classifier hook ─────────────────────────────────────────


class _MockResult:
    """Minimal InjectionResult stand-in for orchestrator tests."""
    def __init__(self):
        self.cache_level = ""
        self.set = None
        self.way = None
        self.block_offset = None
        self.dram_energy_J = None
        self.dram_writes_per_cell_max = None
        self.endurance_failed = None
        self.core_power_W = None
        self.total_power_W = None
        self.outcome = "masked"


def test_populate_result_dramsim3_only_runs_dramsim3_producer():
    """Mem-backend dispatch isolates producers - gem5_builtin → no producers."""
    r = _MockResult()
    populate_result_from_m5out(
        r, str(FIXTURE_DIR),
        fault_target="register", mem_backend="dramsim3",
    )
    assert r.dram_energy_J is not None
    assert r.dram_energy_J > 0


def test_populate_result_gem5_builtin_no_op():
    """gem5_builtin + register-fault → no producer runs."""
    r = _MockResult()
    populate_result_from_m5out(
        r, str(FIXTURE_DIR),
        fault_target="register", mem_backend="gem5_builtin",
    )
    assert r.dram_energy_J is None


def test_populate_result_cache_target(tmp_path):
    """fault_target=cache_l1d → cache producer fires."""
    _report(tmp_path, "cache[set=7,way=0,off=16]")
    r = _MockResult()
    populate_result_from_m5out(
        r, str(tmp_path),
        fault_target="cache_l1d", mem_backend="gem5_builtin",
    )
    assert r.set == 7
    assert r.way == 0
    assert r.block_offset == 16


def test_classifier_overrides_outcome_on_endurance_failure():
    """When endurance_failed=True, outcome must be overridden to stuck_after_wear."""
    from fim.analysis.classifier import override_outcome_for_endurance

    r = _MockResult()
    r.outcome = "masked"
    r.endurance_failed = True
    override_outcome_for_endurance(r)
    assert r.outcome == "stuck_after_wear"


def test_classifier_does_not_override_when_endurance_ok():
    """endurance_failed=False → outcome left alone."""
    from fim.analysis.classifier import override_outcome_for_endurance

    r = _MockResult()
    r.outcome = "sdc"
    r.endurance_failed = False
    override_outcome_for_endurance(r)
    assert r.outcome == "sdc"


def test_classifier_does_not_override_when_endurance_unknown():
    """endurance_failed=None (didn't run NVMain) → outcome left alone."""
    from fim.analysis.classifier import override_outcome_for_endurance

    r = _MockResult()
    r.outcome = "crash"
    r.endurance_failed = None
    override_outcome_for_endurance(r)
    assert r.outcome == "crash"


# ── Cache ECC verdict producer ──────────────────────────────────────────


def test_parse_cache_ecc_verdict_corrected(tmp_path):
    """1-bit + ECC on -> corrected; engaged True, no override."""
    stderr = tmp_path / "gem5_stderr.log"
    stderr.write_text(
        "src/sim/simulate.cc: info: Entering event queue @ 0.\n"
        "FIM-ECC corrected bits=1 offset=26 mask=0x04\n"
    )
    out = parse_cache_ecc_verdict(str(tmp_path))
    assert out["cache_ecc_engaged"] is True
    assert out["cache_evicted_unread"] is False
    assert out["cache_ecc_corrected"] is True
    assert out["cache_ecc_detected_bits"] == 1
    assert "outcome" not in out  # corrected does not override classifier


def test_parse_cache_ecc_verdict_detected(tmp_path):
    """2-bit + ECC on -> detected; outcome reclassified."""
    stderr = tmp_path / "gem5_stderr.log"
    stderr.write_text("FIM-ECC detected bits=2 offset=10 mask=0x03\n")
    out = parse_cache_ecc_verdict(str(tmp_path))
    assert out["cache_ecc_engaged"] is True
    assert out["cache_ecc_corrected"] is False
    assert out["cache_ecc_detected_bits"] == 2
    assert out["outcome"] == "detected"


def test_parse_cache_ecc_verdict_latent_clean(tmp_path):
    """Fault registered, line evicted clean before any read."""
    stderr = tmp_path / "gem5_stderr.log"
    stderr.write_text(
        "FIM-ECC latent_clean at 0x12340 offset=5 mask=0x10\n"
    )
    out = parse_cache_ecc_verdict(str(tmp_path))
    assert out["cache_evicted_unread"] is True
    assert out["cache_ecc_engaged"] is False
    assert out["outcome"] == "latent_clean"


def test_parse_cache_ecc_verdict_latent_dirty(tmp_path):
    """Fault registered, line evicted dirty before any read."""
    stderr = tmp_path / "gem5_stderr.log"
    stderr.write_text(
        "FIM-ECC latent_dirty at 0x80000 offset=12 mask=0x40\n"
    )
    out = parse_cache_ecc_verdict(str(tmp_path))
    assert out["cache_evicted_unread"] is True
    assert out["outcome"] == "latent_dirty"


def test_parse_cache_ecc_verdict_ecc_off(tmp_path):
    """ECC disabled - decoder ran but no syndrome decision; no override."""
    stderr = tmp_path / "gem5_stderr.log"
    stderr.write_text("FIM-ECC ecc_off bits=1 offset=3 mask=0x08\n")
    out = parse_cache_ecc_verdict(str(tmp_path))
    assert out["cache_ecc_engaged"] is True
    assert out["cache_ecc_corrected"] is False
    assert "outcome" not in out


def test_parse_cache_ecc_verdict_no_markers(tmp_path):
    """No FIM-ECC lines at all -> empty dict (non-cache injection)."""
    stderr = tmp_path / "gem5_stderr.log"
    stderr.write_text("normal gem5 output\n")
    out = parse_cache_ecc_verdict(str(tmp_path))
    assert out == {}


def test_parse_cache_ecc_verdict_missing_stderr(tmp_path):
    """Stderr log missing -> empty dict, no crash."""
    out = parse_cache_ecc_verdict(str(tmp_path))
    assert out == {}
