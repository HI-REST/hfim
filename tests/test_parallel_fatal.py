# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Parallel execution keeps the sequential contract: with
continue_on_error: false the first failed injection fails the run (no
partial result reported as complete), and with continue_on_error: true a
worker that cannot start still leaves one row per injection."""

import threading
import time
from types import SimpleNamespace

import pytest

from fim.campaigns import parallel_runner
from fim.campaigns.base_campaign import BaseCampaign, FaultSpec, InjectionResult
from fim.campaigns.parallel_runner import ParallelExecutor
import csv
import json
import sys
from pathlib import Path
import yaml
from fim.scripts import run_campaign
from tests.test_campaign_id_reuse import offline_runner
from tests.test_run_campaign import mock_config_path, mock_golden_data, temp_dir  # noqa: F401


def _specs(n):
    return [FaultSpec(i, 100 * (i + 1), "register", "x10", 0) for i in range(n)]


class _Stub:
    """The parts of a campaign the executor and its workers use."""

    def __init__(self, faultlist, strict, fail_ids=(), setup_fails=False, attempted=None,
                 delay=0.2):
        self.faultlist = faultlist
        self.results_plan = SimpleNamespace(continue_on_error=not strict)
        self.config_path = "unused.yaml"
        self.campaign_spec = SimpleNamespace(checkpoint_stated=False, checkpoint_locations=[])
        self.output_dir = "unused"
        self.total_instructions = 1000
        self.fim_init_icount = 0
        self.run_context = SimpleNamespace(golden_key=None, allow_stale=False)
        self.fail_ids = set(fail_ids)
        self.setup_fails = setup_fails
        self.attempted = attempted if attempted is not None else []
        self.results = []
        self.delay = delay

    _create_error_result = BaseCampaign._create_error_result
    if hasattr(BaseCampaign, "_planned_fault_spec"):
        _planned_fault_spec = BaseCampaign._planned_fault_spec

    def _snapshot_dir(self):
        return "/nonexistent"

    def setup(self):
        if self.setup_fails:
            raise RuntimeError("simulator did not start")

    def teardown(self):
        pass

    def _cleanup_injection(self):
        pass

    def _run_single_injection_from_spec(self, spec):
        iid = spec.index + 1
        self.attempted.append(iid)
        if iid in self.fail_ids:
            raise RuntimeError(f"GDB lost the target at injection {iid}")
        time.sleep(self.delay)
        r = InjectionResult(iid, spec.instruction_count, "register", "x10", 1, 0, 0)
        r.outcome = "masked"
        return r


def _workers_build(monkeypatch, make):
    lock = threading.Lock()
    built = {"n": 0}

    def build(self):
        with lock:
            k = built["n"]
            built["n"] += 1
        return make(k)
    monkeypatch.setattr(parallel_runner._WorkerWithSharedState, "_build_campaign", build)


class _Sampler:
    """The SamplingController surface the sampled executor uses, with no
    stop rule: it lets every entry run."""

    stopped = False
    stop_index = 0

    def __init__(self, n):
        self.n = n

    def allowed_upto(self):
        return self.n

    def record(self, index, result):
        pass

    def next_checkpoint(self):
        return self.n

    def finish(self, reason):
        self.stopped = True


@pytest.mark.parametrize("sampled", [False, True])
def test_strict_failure_fails_the_parallel_run(monkeypatch, sampled):
    specs = _specs(6)
    attempted = []
    main = _Stub(specs, strict=True, attempted=attempted)
    _workers_build(monkeypatch, lambda k: _Stub(specs, strict=True, fail_ids={2},
                                                 attempted=attempted))
    with pytest.raises(Exception, match="injection 2"):
        ParallelExecutor(num_workers=2).run(main, specs,
                                            sampler=_Sampler(6) if sampled else None)
    # Dispatch stopped: the injections not yet started never ran.
    assert len(attempted) < len(specs)


def test_unstarted_worker_leaves_a_row_per_injection(monkeypatch):
    specs = _specs(4)
    main = _Stub(specs, strict=False)
    _workers_build(monkeypatch, lambda k: _Stub(specs, strict=False, setup_fails=(k == 1)))
    results = ParallelExecutor(num_workers=2).run(main, specs)
    assert [r.injection_id for r in results] == [1, 2, 3, 4]
    failed = [r for r in results if r.harness_failure]
    assert len(failed) == 2
    for r in failed:
        assert r.target_type == "register"


def test_sampled_strict_setup_failure_is_fatal(monkeypatch):
    specs = _specs(4)
    parent = _Stub(specs, strict=True)
    _workers_build(monkeypatch, lambda _: _Stub(specs, strict=True, setup_fails=True))
    with pytest.raises(Exception, match="simulator did not start"):
        returned = ParallelExecutor(2).run(parent, specs, sampler=_Sampler(4))
        print("strict sampled executor returned:", returned)


def test_cli_preserves_completed_rows_on_strict_parallel_stop(
        mock_config_path, mock_golden_data, temp_dir, monkeypatch):
    import sys
    monkeypatch.chdir(temp_dir)
    cfg = yaml.safe_load(Path(mock_config_path).read_text())
    cfg.update(continue_on_error=False, num_workers=2, num_injections=6)
    Path(mock_config_path).write_text(yaml.safe_dump(cfg))
    runner = offline_runner(mock_config_path, temp_dir)
    main = runner._create_campaign()
    specs = _specs(6)
    main.faultlist = specs
    main.build_faultlist.return_value = specs
    main._snapshot_dir.return_value = "/nonexistent"
    main.results_plan = SimpleNamespace(continue_on_error=False)
    main.campaign_spec = SimpleNamespace(checkpoint_stated=False, checkpoint_locations=[])
    main.total_instructions = 1000
    main.fim_init_icount = 0
    main.run_context = SimpleNamespace(golden_key=None, allow_stale=False)
    _workers_build(monkeypatch, lambda _: _Stub(specs, strict=True, fail_ids={2}))
    monkeypatch.setattr(run_campaign, "CampaignRunner", lambda *a, **k: runner)
    monkeypatch.setattr(sys,"argv",["run_campaign",mock_config_path,"--campaign-id","c1"])
    with pytest.raises(SystemExit) as exited:
        run_campaign.main()
    path = Path(temp_dir) / "results/c1/injections.csv"
    completed = sorted(r.injection_id for r in main.results) if isinstance(main.results,list) else []
    print("exit:", exited.value.code, "completed:", completed, "CSV exists:", path.is_file())
    assert exited.value.code == 1
    assert 1 in completed
    assert path.is_file()
    with path.open() as f:
        assert sorted(int(row["injection_id"]) for row in csv.DictReader(f)) == completed


def test_strict_sampled_cli_reports_a_worker_startup_failure(
        mock_config_path, mock_golden_data, temp_dir, monkeypatch):
    import sys
    monkeypatch.chdir(temp_dir)
    cfg = yaml.safe_load(Path(mock_config_path).read_text())
    cfg.update(continue_on_error=False, num_workers=2, num_injections=4,
               sampling={"min_injections":2, "batch":2, "margin":0.1})
    Path(mock_config_path).write_text(yaml.safe_dump(cfg))
    runner = offline_runner(mock_config_path,temp_dir)
    parent = runner._create_campaign()
    specs = _specs(4)
    parent.faultlist = specs
    parent.build_faultlist.return_value = specs
    parent._snapshot_dir.return_value = "/nonexistent"
    parent.results_plan = SimpleNamespace(continue_on_error=False)
    parent.campaign_spec = SimpleNamespace(checkpoint_stated=False,checkpoint_locations=[])
    parent.total_instructions, parent.fim_init_icount = 1000, 0
    parent.window_hits = {}
    parent._backend_bit_width_cap.return_value = None
    parent._drawn_cores = None
    parent._target_registers = ["x10","x11"]
    parent.run_context = SimpleNamespace(golden_key=None,allow_stale=False)
    _workers_build(monkeypatch, lambda _: _Stub(specs,strict=True,setup_fails=True))
    monkeypatch.setattr(run_campaign,"CampaignRunner", lambda *a, **k: runner)
    monkeypatch.setattr(sys,"argv",["run_campaign",mock_config_path,"--campaign-id","c1"])
    with pytest.raises(SystemExit) as exited:
        run_campaign.main()
    summary=Path(temp_dir)/"results/c1/sampling.json"
    print("sampled CLI returned:",exited.value.code,"sampling reason:",
          json.loads(summary.read_text())["stop_reason"] if summary.is_file() else None)
    assert exited.value.code != 0


def test_audit_collector_case_terminates():
    """collect() without callbacks still ends after an error sentinel."""
    import subprocess
    code = (
        "from fim.campaigns.parallel_runner import ResultCollector\n"
        "from types import SimpleNamespace\n"
        "c = ResultCollector(total=2)\n"
        "c.put(SimpleNamespace(injection_id=1))\n"
        "c.put_error(2, 'simulator stopped')\n"
        "c.collect()\n")
    subprocess.run([sys.executable, "-c", code], check=True, timeout=10)
