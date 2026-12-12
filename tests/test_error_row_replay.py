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
import csv
from pathlib import Path
from unittest.mock import Mock
from tests.test_campaign_id_reuse import offline_runner
from tests.test_run_campaign import mock_config_path, mock_golden_data, temp_dir  # noqa: F401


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


def test_worker_hook_failure_row_keeps_the_planned_fault():
    """A parallel worker's campaign holds no faultlist: a failed
    hooks.injection_start must still write the fault it was given."""
    from unittest.mock import Mock, PropertyMock, patch
    from fim.campaigns.register_campaign import RegisterCampaign

    c = object.__new__(RegisterCampaign)
    c.faultlist = []  # a worker's campaign, as BaseCampaign.__init__ leaves it
    c.logger = Mock()
    c.lifecycle = Mock()
    c.lifecycle._run_hook.return_value = False
    c.lifecycle.injection_values.return_value = {"injection_outdir": "/nonexistent"}
    c._start_qemu_for_injection = Mock()
    c._connect_gdb_for_injection = Mock()
    c._cleanup_injection = Mock()
    spec = FaultSpec(3, 4242, "register", "x12", 7)
    with patch.object(RegisterCampaign, "clock", new_callable=PropertyMock,
                      return_value=SimpleNamespace(injection_mode="icount")), \
         patch.object(RegisterCampaign, "qemu_view", new_callable=PropertyMock,
                      return_value=SimpleNamespace(serial_pty=False)):
        result = c._run_single_injection_from_spec(spec)
    assert result.error_message == "hooks.injection_start failed"
    _replays(result.to_dict(), spec)


def test_cache_error_row_replays_the_planned_cell(tmp_path):
    (tmp_path / "m5out").mkdir()
    c, _ = _make_campaign(tmp_path)
    spec = FaultSpec(0, 250, "cache", "l1d", 3, cache_set=9, cache_way=2, cache_byte=18)
    c.faultlist = [spec]
    row = c._create_error_result(1, "simulator did not start").to_dict()
    replayed = FaultSpec.from_csv_row(row)
    assert (replayed.cache_set, replayed.cache_way, replayed.cache_byte) == (9, 2, 18)
    # A row of another target carries the columns blank.
    plain = c._create_error_result(1, "x", fault_spec=FaultSpec(0, 1, "register", "x1", 0))
    assert plain.to_dict()["cache_set"] == ""


def test_current_attempt_keeps_elapsed_time_when_coprocess_dies(
        mock_config_path, mock_golden_data, temp_dir, monkeypatch):
    from fim.campaigns.register_campaign import RegisterCampaign
    from fim.core.lifecycle import LifecycleAbort
    import time
    monkeypatch.chdir(temp_dir)
    runner = offline_runner(mock_config_path,temp_dir)
    c = runner._create_campaign()
    c.lifecycle = Mock()
    c.faultlist = [FaultSpec(i,100+i,"register","x10",0) for i in range(2)]
    c.build_faultlist.return_value = c.faultlist
    owner = object.__new__(RegisterCampaign)
    owner.faultlist = c.faultlist
    c._create_error_result = owner._create_error_result
    def abort_after_work(_spec):
        time.sleep(0.06)
        raise LifecycleAbort("coprocess died awaiting READY")
    c._run_single_injection_from_spec.side_effect = abort_after_work
    runner.run(shared_campaign_id="c1")
    with (Path(temp_dir)/"results/c1/injections.csv").open() as f:
        rows=list(csv.DictReader(f))
    print("60 ms attempt and unstarted remainder, saved times:",[r["execution_time"] for r in rows])
    assert c._run_single_injection_from_spec.call_count == 1
    assert float(rows[0]["execution_time"]) >= 0.05
    assert float(rows[1]["execution_time"]) == 0
