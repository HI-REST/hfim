# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Every injection of a parallel campaign ends as exactly one row, or the
campaign ends with an error (continue_on_error: false). The real
ParallelExecutor runs a campaign whose injections or workers fail."""

import threading
from types import SimpleNamespace

import pytest

from fim.campaigns.base_campaign import CampaignExecutionError
from fim.campaigns.parallel_runner import ParallelExecutor


def _campaign_class(continue_on_error=True, bad=(), broken_setups=0, error=RuntimeError):
    """A campaign class whose injections `bad` raise, and whose first
    `broken_setups` workers do not come up."""
    class Campaign:
        started = []
        setups = []
        lock = threading.Lock()

        def __init__(self, config_path, *a, **k):
            self.config_path = config_path
            self.run_context = SimpleNamespace(
                worker_qcow2=None, expected_golden_key=None, allow_stale=False, golden_key=None)
            self.output_dir = "/nonexistent"
            self.total_instructions, self.fim_init_icount = 1000, 0
            self.results_plan = SimpleNamespace(continue_on_error=continue_on_error)
            self.campaign_spec = SimpleNamespace(checkpoint_stated=False,
                                                 checkpoint_locations=None)

        def _snapshot_dir(self):
            return "/nonexistent"

        def setup(self):
            with self.lock:
                self.setups.append(1)
                if len(self.setups) <= broken_setups:
                    raise RuntimeError("no simulator here")

        def teardown(self):
            pass

        def _cleanup_injection(self):
            pass

        def _run_single_injection_from_spec(self, spec):
            with self.lock:
                self.started.append(spec.index)
            if spec.index in bad:
                raise error(f"broke at {spec.index}")
            return SimpleNamespace(injection_id=spec.index + 1, outcome=None, error_message=None)

        def _create_error_result(self, injection_id, msg, outcome="error"):
            return SimpleNamespace(injection_id=injection_id, outcome=outcome, error_message=msg)
    return Campaign


def _run(cls, n, workers, sampler=None):
    faultlist = [SimpleNamespace(index=i) for i in range(n)]
    return ParallelExecutor(workers).run(cls("c.yaml"), faultlist, sampler=sampler)


def _ids(rows):
    return [r.injection_id for r in rows]


@pytest.mark.parametrize("workers", [1, 3])
def test_a_failed_injection_is_one_row(workers):
    rows = _run(_campaign_class(bad={4}), 12, workers)
    assert _ids(rows) == list(range(1, 13))
    assert [r.injection_id for r in rows if r.error_message] == [5]


def test_the_injections_of_a_worker_that_never_came_up_are_rows():
    rows = _run(_campaign_class(broken_setups=1), 12, 3)
    assert _ids(rows) == list(range(1, 13))
    failed = [r for r in rows if r.outcome == "infrastructure_failure"]
    assert len(failed) == 4 and {r.error_message for r in failed} == {"no simulator here"}


def test_a_worker_that_exits_reports_what_it_owes_and_only_that():
    """SystemExit is no Exception: its rows vanished and collect() waited
    for them for ever."""
    rows = _run(_campaign_class(bad={1}, error=SystemExit), 4, 1)
    assert _ids(rows) == [1, 2, 3, 4]
    assert [r.outcome for r in rows] == [None] + ["infrastructure_failure"] * 3


@pytest.mark.parametrize("workers", [1, 3])
def test_continue_on_error_false_ends_the_campaign(workers):
    cls = _campaign_class(continue_on_error=False, bad={0})
    with pytest.raises(CampaignExecutionError, match="injection 1 failed.*broke at 0"):
        _run(cls, 600, workers)
    # The other workers start nothing more once one has failed.
    assert len(cls.started) < 600


def test_continue_on_error_false_ends_a_sampled_campaign():
    from fim.analysis.sampling import SamplingRule
    from fim.campaigns.sampling_runner import SamplingController
    rule = SamplingRule(margin=0.2, min_injections=20, batch=10, cap=40)
    sampler = SamplingController(rule, lambda r: "masked")
    with pytest.raises(CampaignExecutionError, match="injection 3 failed"):
        _run(_campaign_class(continue_on_error=False, bad={2}), 40, 2, sampler)


def test_continue_on_error_false_with_no_failure_is_a_normal_run():
    assert _ids(_run(_campaign_class(continue_on_error=False), 9, 4)) == list(range(1, 10))
