# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""An OVP run's evidence, classified by HFIM's common policy
The verdict is OutcomeClassifier's over the
observable bytes, the guest's exit and the instruction budget; the OVP
modules carry evidence and decide nothing."""
import re

import pytest

from fim.analysis.classifier import Outcome, OutcomeClassifier
from fim.analysis.comparator import StateComparator
from fim.campaigns.base_campaign import FaultSpec
from tests.ovp_support import (
    ROOT, golden_dir_from, install_package, new_controller, ovp_config, set_scenario,
)


def _verdict(tmp_path, monkeypatch, scenario, bit=3, detection=None):
    install_package(tmp_path, monkeypatch, {"corrupt_on_bits": [3]})
    c = new_controller(ovp_config(tmp_path))
    golden, _ = golden_dir_from(c, tmp_path)
    set_scenario(tmp_path, monkeypatch, dict({"corrupt_on_bits": [3]}, **scenario))
    c.set_instruction_budget(3600)
    c.prepare_injection(FaultSpec(0, 500, "register", "a0", bit))
    c.inject_register_fault("a0", 1 << bit, instruction_count=500)
    run = c.continue_and_wait(timeout=float(scenario.get("_timeout", 30)))
    clf = OutcomeClassifier(detection_string=detection,
                            state_comparator=StateComparator(str(golden)))
    return clf.classify(run.timed_out, run.crashed, run.output, run.error_message,
                        run.exit_code, c.last_observed_state(), run.completed), run


def test_uses_common_classifier(tmp_path, monkeypatch):
    """The OVP modules define no verdict; the common classifier gives
    one from their evidence."""
    for name in ("ovp_simulator.py", "ovp_protocol.py", "ovp_plan.py"):
        text = (ROOT / "fim" / "core" / name).read_text()
        assert not re.search(r"\bOutcome\b|def classify|OutcomeClassifier", text), name
    outcome, run = _verdict(tmp_path, monkeypatch, {})
    assert outcome == Outcome.SDC and run.completed


def test_masked_and_sdc(tmp_path, monkeypatch):
    """A flip that changes the observable bytes is SDC; one that does
    not is masked."""
    assert _verdict(tmp_path / "a", monkeypatch, {}, bit=3)[0] == Outcome.SDC
    assert _verdict(tmp_path / "b", monkeypatch, {}, bit=5)[0] == Outcome.MASKED


def test_crash_detected_hang(tmp_path, monkeypatch):
    """A trap to the reset vector is a crash; fim_exit(1) is the
    benchmark's own detection; the instruction budget is a timeout."""
    outcome, run = _verdict(tmp_path / "t", monkeypatch, {"outcome": "trap"})
    assert outcome == Outcome.CRASH and "mcause=0x5" in run.error_message
    outcome, run = _verdict(tmp_path / "d", monkeypatch, {"exit_code": 1}, bit=5)
    assert outcome == Outcome.DETECTED and run.exit_code == 1
    outcome, run = _verdict(tmp_path / "h", monkeypatch, {"outcome": "budget"})
    assert outcome == Outcome.TIMEOUT and run.timed_out
    assert int(run.stats["ovp"]["end"]["count"]) == 3600   # absolute, from reset


@pytest.mark.parametrize("code", [2, 16, -1])
def test_an_exit_code_other_than_0_and_1_is_a_crash(tmp_path, monkeypatch, code):
    """The program reached fim_exit with a code of its own: a crash, although
    the observables equal the golden's; they are still read."""
    outcome, run = _verdict(tmp_path, monkeypatch, {"exit_code": code}, bit=5)
    assert outcome == Outcome.CRASH
    assert run.completed and run.crashed and run.exit_code == code


@pytest.mark.parametrize("scenario,needle", [
    ({"outcome": "error"}, "OVP driver error reg_read"),
    ({"outcome": "hang_host", "_timeout": 2}, "exceeded the host timeout"),
    ({"outcome": "stop", "stop_reason": "Arithmetic exception"}, "not counted as a guest crash"),
    ({"readback_xor": "0x1"}, "readback differs"),
    ({"outcome": "no_land"}, "never landed"),
    ({"no_done": True}, "did not finish its protocol (DONE missing, exit 0)"),
    ({"exit_after_done": 2}, "did not finish its protocol (DONE seen, exit 2)"),
])
def test_host_failures_are_infrastructure(tmp_path, monkeypatch, scenario, needle):
    """(See below.)"""
    _host_failure(tmp_path, monkeypatch, scenario, needle)


@pytest.mark.parametrize("reason,sr", [("Read privilege exception", "0x5"),
                                       ("Write privilege exception", "0x6"),
                                       ("Fetch privilege exception", "0x9")])
def test_an_access_outside_memory_is_a_crash(tmp_path, monkeypatch, reason, sr):
    """A simulator stop whose reason text has
    spaces (the model's opStopReasonString) parses whole; the message names
    the reason, code, pc and count; the sidecar keeps the STOPPED and WRITTEN
    records. An access outside memory after the fault is a crash."""
    outcome, run = _verdict(tmp_path, monkeypatch, {"outcome": "stop", "sr": sr,
                                                    "stop_reason": reason})
    assert outcome == Outcome.CRASH and run.crashed and not run.completed
    assert f"OVP stopped for {reason} (sr={sr}, pc=0x80000110, count=" in run.error_message
    assert "outside memory" in run.error_message
    ev = run.stats["ovp"]
    assert ev["end"]["stop_reason"] == reason and ev["end"]["sr"] == sr
    assert ev["stopped"] and ev["written"]


def test_protocol_error_keeps_partial_records(tmp_path, monkeypatch):
    """A record the host cannot take is an infrastructure failure
    that keeps every record read before it."""
    outcome, run = _verdict(tmp_path, monkeypatch, {"bare_end_token": True})
    assert outcome == Outcome.INFRASTRUCTURE_FAILURE
    assert "malformed field 'oops' in END" in run.error_message
    ev = run.stats["ovp"]
    assert ev["stopped"] and ev["written"] and ev["order"][:3] == ["READY", "STOPPED", "WRITTEN"]


def _host_failure(tmp_path, monkeypatch, scenario, needle):
    """Driver failure, host timeout, an unknown stop reason and a fault
    that did not land are infrastructure diagnostics, never guest outcomes."""
    outcome, run = _verdict(tmp_path, monkeypatch, scenario)
    assert outcome == Outcome.INFRASTRUCTURE_FAILURE, (outcome, run.error_message)
    assert needle in run.error_message
