# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A row the framework could not complete keeps the planned fault, so a
prior run's injections.csv replays every row, and records the time spent
on the attempt."""

import threading
import time
from types import SimpleNamespace

from fim.analysis.classifier import Outcome, OutcomeClassifier
from fim.campaigns.base_campaign import FaultSpec
from fim.campaigns.parallel_runner import InjectionWorker
from fim.core.simulator_controller import InjectionRun

from tests.test_gem5_campaign_loop import _make_campaign


def _slow_failure(*_a, **_k):
    time.sleep(0.05)
    raise RuntimeError("simulator vanished")


def _replays(row, spec):
    replayed = FaultSpec.from_csv_row(row)
    assert replayed.index == spec.index
    assert replayed.instruction_count == spec.instruction_count
    assert replayed.target_type == spec.target_type
    assert replayed.target_name == spec.target_name
    assert replayed.bit_position == spec.bit_position


def test_failed_injection_row_replays_and_keeps_elapsed_time(tmp_path):
    (tmp_path / "m5out").mkdir()
    c, sim = _make_campaign(tmp_path)

    calls = {"n": 0}

    def run_or_fail(*a, **k):
        calls["n"] += 1
        if calls["n"] == 2:
            _slow_failure()
        return InjectionRun(output="ok", exit_code=0, timed_out=False,
                            crashed=False, execution_time=1.0)

    sim.continue_and_wait.side_effect = run_or_fail
    results = c.run()
    assert len(results) == 2
    failed = results[1]
    OutcomeClassifier(golden_output="ok").classify_batch([failed])
    assert failed.outcome == Outcome.INFRASTRUCTURE_FAILURE.value
    row = failed.to_dict()
    _replays(row, c.faultlist[1])
    assert row["original_value"] == "" and row["faulty_value"] == ""
    assert float(row["execution_time"]) >= 0.05


def test_parallel_worker_error_row_keeps_the_planned_fault(tmp_path):
    (tmp_path / "m5out").mkdir()
    c, _ = _make_campaign(tmp_path)
    c._run_single_injection_from_spec = _slow_failure
    c._cleanup_injection = lambda: None
    got = []
    worker = InjectionWorker(0, type(c), "unused", list(c.faultlist),
                             SimpleNamespace(put=got.append, put_error=None,
                                             cancel=threading.Event()), None)
    worker._run_faults(c)
    assert [r.injection_id for r in got] == [1, 2]
    for result, spec in zip(got, c.faultlist):
        OutcomeClassifier(golden_output="ok").classify_batch([result])
        assert result.outcome == Outcome.INFRASTRUCTURE_FAILURE.value
        _replays(result.to_dict(), spec)
        assert result.execution_time >= 0.05


def test_aborted_rows_keep_the_plan_and_record_no_time(tmp_path):
    (tmp_path / "m5out").mkdir()
    c, _ = _make_campaign(tmp_path)
    row = c._create_error_result(2, "not run (campaign aborted: x)",
                                 outcome="infrastructure_failure").to_dict()
    _replays(row, c.faultlist[1])
    assert row["execution_time"] == "0.000"
