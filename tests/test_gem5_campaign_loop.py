# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Wiring test - gem5 campaign loop calls producers.

This verifies the integration glue in `BaseCampaign._run_gem5_campaign()`:
for each fault spec, it runs the sim, builds an InjectionResult, calls
populate_result_from_m5out(), and applies the endurance classifier hook.

We mock the SimulatorController so no actual gem5 is needed - the test
isolates the loop's behaviour from the simulator backend.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from fim.campaigns.base_campaign import BaseCampaign, InjectionResult, FaultSpec
from fim.core.simulator_controller import InjectionRun


class _StubCampaign(BaseCampaign):
    """Minimal BaseCampaign subclass for testing the gem5 loop in isolation."""

    def inject_fault(self, target, model):
        return (0, 0, 0)

    def _select_injection_target(self):
        return ("register", "x10")

    def _generate_faultlist(self):
        return self.faultlist


def _make_campaign(tmp_path, mem_backend="gem5_builtin", fault_target="register"):
    import yaml
    config = {
        "benchmark": "test",
        "simulator_backend": "gem5",
        "mem_backend": mem_backend,
        "fault_target": fault_target,
        "fault_model": "single_bit_flip",
        "seed": 42,
        "num_injections": 2,
        "num_workers": 1,
        "output_dir": str(tmp_path),
        "timeout": 5,
        "continue_on_error": True,
        "elf_path": str(tmp_path / "fake.elf"),
    }
    # Cross-target isolation rejects mixing register-only keys with a
    # non-register fault. Only attach them for the register case.
    if fault_target == "register":
        config["target_types"] = ["register"]
        config["target_registers"] = ["x10", "x11"]
    cfg_path = tmp_path / "campaign.yaml"
    cfg_path.write_text(yaml.dump(config))
    c = _StubCampaign(str(cfg_path))
    c.faultlist = [
        FaultSpec(
            index=0, instruction_count=100, target_type="register",
            target_name="x10", bit_position=3,
        ),
        FaultSpec(
            index=1, instruction_count=200, target_type="register",
            target_name="x11", bit_position=5,
        ),
    ]

    # Mock the sim controller - _setup_complete True so run() skips real setup
    sim = MagicMock()
    sim._last_output_dir = str(tmp_path / "m5out")
    # The loop reads run artifacts through the interface
    sim.last_output_dir.return_value = str(tmp_path / "m5out")
    sim.last_observed_state.return_value = None
    sim.continue_and_wait.return_value = InjectionRun(
        output="hello", exit_code=0, timed_out=False,
        crashed=False, execution_time=1.5,
    )
    sim.inject_register_fault = MagicMock(return_value=(0, 0))
    sim.inject_cache_fault = MagicMock(return_value={"target_type": "cache"})
    c._sim_controller = sim
    c._setup_complete = True
    return c, sim


def test_gem5_loop_runs_register_injections(tmp_path):
    """Default (register, gem5_builtin): inject_register_fault called per fault, results have outputs."""
    (tmp_path / "m5out").mkdir()
    c, sim = _make_campaign(tmp_path)
    results = c.run()
    assert len(results) == 2
    assert sim.inject_register_fault.call_count == 2
    assert sim.continue_and_wait.call_count == 2
    for r in results:
        assert r.uart_output == "hello"
        assert r.execution_time == 1.5


@pytest.mark.parametrize("fault_target,target,cell", [
    ("cache_l1d", "cache[set=4,way=2,off=8]", ("l1d", 4, 2, 8)),
    ("cache_l1i", "cache[set=4,way=0,off=8,valid=3/9]", ("l1i", 4, 0, 8)),
    ("ecc_parity_l1d", "cache[set=4,way=2,off=8]", ("l1d", 4, 2, 8)),
    ("cache_tag", "cache_tag[set=4,way=2]", ("l1d", 4, 2, None)),
    ("cache_tag_parity", "cache_tag_shadow[set=4,way=2]", ("l1d", 4, 2, None)),
    ("coherence", "coherence[set=4,way=2].ValidBit", ("l1d", 4, 2, None)),
])
def test_gem5_loop_records_the_cell_gem5_hit(tmp_path, fault_target, target, cell):
    """The columns hold the cell of injection_report.json."""
    m5 = tmp_path / "m5out"
    m5.mkdir()
    (m5 / "injection_report.json").write_text(json.dumps({
        "fault_type": "cache", "fault_model": "bit_flip", "target": target,
        "original_value": "0x01", "faulty_value": "0x09"}))
    c, sim = _make_campaign(tmp_path, fault_target=fault_target)
    results = c.run()
    assert [(r.cache_level, r.set, r.way, r.block_offset) for r in results] == [cell, cell]
    row = results[0].to_dict()
    assert (row["set"], row["way"]) == cell[1:3]


def test_gem5_loop_without_a_report_keeps_the_slot_asked_for(tmp_path):
    (tmp_path / "m5out").mkdir()
    c, _ = _make_campaign(tmp_path, fault_target="cache_l1d")
    c.faultlist[0].cache_set, c.faultlist[0].cache_way = 7, 0
    first, second = c.run()
    assert (first.set, first.way, first.block_offset) == (7, 0, None)
    assert (second.set, second.way, second.block_offset) == (None, None, None)


def test_gem5_loop_invokes_dramsim3_producer(tmp_path):
    """mem_backend=dramsim3 + dramsim3.json present → dram_energy_J populated."""
    m5 = tmp_path / "m5out"
    m5.mkdir()
    (m5 / "dramsim3.json").write_text(json.dumps({
        "0": {"total_energy": 1e12, "channel": 0},
    }))
    c, _ = _make_campaign(tmp_path, mem_backend="dramsim3")
    results = c.run()
    for r in results:
        assert r.dram_energy_J == pytest.approx(1.0)


def test_gem5_loop_invokes_nvmain_producer_and_classifier_hook(tmp_path):
    """mem_backend=nvmain + endurance failure → outcome overridden to stuck_after_wear."""
    m5 = tmp_path / "m5out"
    m5.mkdir()
    (m5 / "NVMainStats.log").write_text(
        "NVMain0.0.MaxWritesPerCell = 99999\n"
        "NVMain0.0.EnduranceFailureCount = 1\n"
    )
    c, _ = _make_campaign(tmp_path, mem_backend="nvmain")
    results = c.run()
    for r in results:
        assert r.dram_writes_per_cell_max == 99999
        assert r.endurance_failed is True
        # Classifier hook must override the (default) outcome
        assert r.outcome == "stuck_after_wear"


def test_gem5_loop_handles_missing_m5out(tmp_path):
    """No m5out dir → producers skipped silently, loop still produces results."""
    # Intentionally do not create m5out dir
    c, _ = _make_campaign(tmp_path, mem_backend="dramsim3")
    results = c.run()
    assert len(results) == 2
    for r in results:
        # Producer didn't fire → column stays None (empty in CSV)
        assert r.dram_energy_J is None


def test_gem5_loop_continue_on_error(tmp_path):
    """A failing injection becomes an error result, loop continues."""
    m5 = tmp_path / "m5out"
    m5.mkdir()
    c, sim = _make_campaign(tmp_path)

    # First call succeeds, second raises
    sim.continue_and_wait.side_effect = [
        InjectionRun(output="ok", exit_code=0, timed_out=False, crashed=False, execution_time=1.0),
        RuntimeError("simulator crashed"),
    ]
    results = c.run()
    assert len(results) == 2
    assert results[0].uart_output == "ok"
    # Second result is an error result - error_message populated
    assert results[1].error_message is not None


def test_gem5_loop_guest_crash_is_a_valid_outcome(tmp_path):
    """A gem5 run where the *guest* crashed (injected fault corrupted a
    pointer → page-table fault → gem5 panic) is NOT a framework failure.

    Injecting a bit-flip
    into x10 (used as a pointer by the workload) causes gem5 to panic with
    'Page table fault when accessing virtual address 0x1'. Stats.txt is
    empty because gem5 aborts before the stats dump.

    The CSV row must record outcome=crash with the gem5 panic message in
    error_message - that's the truthful representation of an SDC-induced
    crash. The framework MUST NOT mistake this for a controller failure.
    """
    m5 = tmp_path / "m5out"
    m5.mkdir()
    # No stats.txt, no injection_report.json - gem5 aborted post-injection
    c, sim = _make_campaign(tmp_path)
    sim.continue_and_wait.return_value = InjectionRun(
        output="src/sim/faults.cc:102: panic: Page table fault when "
               "accessing virtual address 0x1",
        exit_code=1,
        timed_out=False,
        crashed=True,
        execution_time=0.834,
    )
    results = c.run()
    assert len(results) == 2
    for r in results:
        # Crash output captured truthfully; producer found nothing in m5out
        # and left the columns empty - that's the correct degraded record.
        assert "Page table fault" in r.uart_output
        assert r.exit_code == 1
        # Producer columns are None/empty (no stats.txt to parse)
        assert r.dram_energy_J is None
        assert r.cache_level == ""


def test_gem5_loop_carries_teardown_noise_as_evidence(tmp_path):
    """gem5 v23 Py_FinalizeEx segfault on every clean run must not classify CRASH.

    The campaign loop does not rewrite exit_code/error_message
    to steer the classifier. It carries the controller's evidence
    (crashed=False, completed=True) on the result, and the classifier
    applies the teardown-noise rule itself: a completed run's non-zero
    exit code and stderr excerpt are not a crash.
    """
    from fim.analysis.classifier import OutcomeClassifier, Outcome
    m5 = tmp_path / "m5out"
    m5.mkdir()
    c, sim = _make_campaign(tmp_path)
    sim.continue_and_wait.return_value = InjectionRun(
        output="FIM Injection Run\nfibonacci=55\nExiting @ tick 1234",
        exit_code=127,
        timed_out=False,
        crashed=False,  # gem5 controller already judged: completed despite noise
        execution_time=1.1,
        error_message="gem5 teardown noise (exit 127 after successful run): ...",
        completed=True,
    )
    results = c.run()
    assert len(results) == 2
    for r in results:
        assert r.exit_code == 127, "evidence is carried, not rewritten"
        assert r.error_message and "teardown noise" in r.error_message
        assert r.crashed is False and r.completed is True
        assert "fibonacci=55" in r.uart_output, "uart_output preserved"
    clf = OutcomeClassifier(detection_string="DMR MISMATCH", golden_output="fibonacci=55")
    clf.classify_batch(results)
    assert all(r.outcome != Outcome.CRASH.value for r in results)


def test_gem5_loop_preserves_real_crash(tmp_path):
    """A real gem5 panic (crashed=True) must NOT be normalized by the teardown fix."""
    m5 = tmp_path / "m5out"
    m5.mkdir()
    c, sim = _make_campaign(tmp_path)
    sim.continue_and_wait.return_value = InjectionRun(
        output="src/sim/faults.cc:102: panic: Page table fault",
        exit_code=2,
        timed_out=False,
        crashed=True,
        execution_time=0.8,
        error_message="gem5 panic",
    )
    results = c.run()
    for r in results:
        assert r.exit_code == 2
        assert r.error_message == "gem5 panic"


def test_gem5_loop_preserves_timeout(tmp_path):
    """A timeout (timed_out=True) must NOT be normalized by the teardown fix."""
    m5 = tmp_path / "m5out"
    m5.mkdir()
    c, sim = _make_campaign(tmp_path)
    sim.continue_and_wait.return_value = InjectionRun(
        output="",
        exit_code=None,
        timed_out=True,
        crashed=False,
        execution_time=300.0,
        error_message="timeout after 300s",
    )
    results = c.run()
    for r in results:
        assert r.timed_out is True
        assert r.error_message == "timeout after 300s"
