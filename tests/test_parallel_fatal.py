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
