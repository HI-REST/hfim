# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Pins: ONE crash decision, evidence never rewritten.

decide_crash() in the classifier is the only crash rule (not
gem5_controller._is_crash, qemu_simulator.continue_and_wait,
classify_batch's error_message derivation, or base_campaign zeroing
exit_code/error_message before classify). Both controllers call it, the campaign
loop carries the controller's evidence unmodified, and classify() applies
the gem5 teardown-noise rule from the `completed` flag.
"""

from __future__ import annotations

import inspect

import pytest

from fim.analysis.classifier import (
    Outcome, OutcomeClassifier, decide_crash, fim_exit_is_crash, is_infrastructure_message,
)


@pytest.mark.parametrize("kw, want", [
    # 1. timeout is never a crash
    (dict(exit_code=139, timed_out=True), False),
    # 2. abort signature wins regardless of completion or exit code
    (dict(exit_code=0, completed=True, exit_cause="panic: Page table fault"), True),
    (dict(exit_code=1, completed=False, exit_cause="Program aborted at tick 5"), True),
    (dict(exit_code=None, error_message="gem5 has encountered a segmentation fault!"), True),
    # 3. framework marker is never a crash
    (dict(exit_code=139, error_message="infrastructure failure: no injection_report.json"), False),
    (dict(exit_code=None, error_message="Failed to connect GDB after 3 tries"), False),
    # 4. completed run: gem5 teardown noise is not a crash
    (dict(exit_code=-11, completed=True, exit_cause="exiting with last active thread context"), False),
    (dict(exit_code=127, completed=True, error_message="gem5 teardown noise (exit 127 after successful run)"), False),
    # 5. exit codes: >1 crash, 1 is the benchmark's DETECTED convention
    (dict(exit_code=139, completed=False), True),
    (dict(exit_code=2, completed=None), True),
    (dict(exit_code=1, completed=False), False),
    (dict(exit_code=0, completed=True), False),
    # 6. transport error with no exit status
    (dict(exit_code=None, error_message="GDB lost the target"), True),
    (dict(exit_code=None, error_message=None), False),
])
def test_decide_crash_table(kw, want):
    assert decide_crash(**kw) is want


@pytest.mark.parametrize("code, want", [
    (None, False), (0, False), (1, False), (2, True), (16, True), (656, True), (-1, True),
])
def test_a_verified_fim_exit_code(code, want):
    assert fim_exit_is_crash(code) is want


def test_infra_markers_single_definition():
    assert is_infrastructure_message("Infrastructure Failure: x")
    assert is_infrastructure_message("failed to start qemu")
    assert not is_infrastructure_message("panic")
    assert not is_infrastructure_message(None)


def test_both_controllers_delegate_to_decide_crash():
    from fim.core import gem5_controller, qemu_simulator
    assert "decide_crash" in inspect.getsource(gem5_controller.GEM5Controller._is_crash)
    assert "decide_crash" in inspect.getsource(qemu_simulator.QEMUSimulatorController.continue_and_wait)
    # no private keyword tables
    assert "crash_keywords" not in inspect.getsource(gem5_controller)


def test_campaign_loop_never_rewrites_evidence():
    from fim.campaigns import base_campaign
    src = inspect.getsource(base_campaign.BaseCampaign)
    assert "result.exit_code = 0\n" not in src
    assert "result.error_message = None\n" not in src
    assert "result.crashed = injection_run.crashed" in src
    assert "result.completed = injection_run.completed" in src


def test_classifier_applies_teardown_rule_from_completed_flag():
    clf = OutcomeClassifier(detection_string="DMR MISMATCH", golden_output="ok")
    # completed run, noise exit + stderr excerpt: not a crash, falls through
    # to the UART comparison (masked here)
    assert clf.classify(False, False, "ok", error_message="teardown noise",
                        exit_code=127, completed=True) == Outcome.MASKED
    # same evidence without completion: crash
    assert clf.classify(False, False, "ok", error_message="teardown noise",
                        exit_code=127, completed=False) == Outcome.CRASH
    # controller verdict wins even on a completed run
    assert clf.classify(False, True, "ok", exit_code=0, completed=True) == Outcome.CRASH
    # DETECTED convention survives
    assert clf.classify(False, False, "ok", exit_code=1) == Outcome.DETECTED


def test_classify_batch_prefers_controller_verdict():
    class R:  # minimal InjectionResult stand-in
        def __init__(self, **kw):
            self.uart_output = "ok"; self.error_message = None; self.exit_code = 0
            self.timed_out = False; self.outcome = None; self.observed_state = None
            self.__dict__.update(kw)
    clf = OutcomeClassifier(detection_string="X", golden_output="ok")
    carried = R(crashed=False, completed=True, exit_code=127,
                error_message="gem5 teardown noise (exit 127 after successful run)")
    legacy = R(error_message="boom")  # no crashed attr: derived from error_message
    clf.classify_batch([carried, legacy])
    assert carried.outcome == Outcome.MASKED.value
    assert legacy.outcome == Outcome.CRASH.value
