# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The stop check of a sampled campaign decides on a contiguous prefix.

Crashes and timeouts finish last. A rule that looked at 'the first k
results to arrive' would see mostly masked runs and stop early on a biased
estimate. These tests run the real ParallelExecutor queue with a campaign
whose crash injections are slow, and check that the controller's stop
index and estimate are exactly those of the index-ordered prefix, for any
number of workers and any completion order.
"""

import random
import threading
import time
from types import SimpleNamespace

import pytest

from fim.analysis.sampling import SamplingRule, evaluate
from fim.campaigns.parallel_runner import ParallelExecutor
from fim.campaigns.sampling_runner import SamplingController, run_in_order


def _outcomes(n, p_crash, seed):
    rng = random.Random(seed)
    return ["crash" if rng.random() < p_crash else "masked" for _ in range(n)]


def _controller(rule):
    return SamplingController(rule, lambda r: r.outcome)


def _result(i, outcome):
    return SimpleNamespace(injection_id=i + 1, outcome=outcome, target_name="x10")


# ---------------------------------------------------------------------------
# Pure: completion order does not matter, a gap blocks the decision
# ---------------------------------------------------------------------------

RULE = SamplingRule(margin=0.03, confidence=0.95, outcome="crash",
                    min_injections=200, batch=100, cap=3000)


def test_first_finished_would_be_biased_and_the_prefix_is_not():
    """Out-of-order completion where crashes arrive last: the naive 'first
    k that finished' sample under-counts crashes; the controller decides on
    0..k-1 and matches the index-ordered decision exactly."""
    outcomes = _outcomes(3000, 0.25, seed=7)
    # Completion order: each masked run takes 1 unit, each crash 30, 32
    # workers taking entries in index order.
    finish = []
    workers = [0.0] * 32
    for i, o in enumerate(outcomes):
        w = min(range(32), key=lambda j: workers[j])
        workers[w] += 30.0 if o == "crash" else 1.0
        finish.append((workers[w], i))
    order = [i for _, i in sorted(finish)]

    first_k = [outcomes[i] for i in order[:RULE.min_injections]]
    naive = first_k.count("crash") / len(first_k)
    honest = outcomes[:RULE.min_injections].count("crash") / RULE.min_injections
    assert naive < honest - 0.05, (naive, honest)   # the bias is real

    c = _controller(RULE)
    for i in order:
        c.record(i, _result(i, outcomes[i]))
        if c.stopped:
            break
    expected = None
    for cp in RULE.checkpoints():
        expected = evaluate(RULE, outcomes[:cp])
        if expected.stop:
            break
    assert c.stop_index == expected.prefix
    assert c.decision.reason == expected.reason
    got = c.decision.intervals["crash"]
    assert got.estimate == outcomes[:c.stop_index].count("crash") / c.stop_index
    assert [r.injection_id for r in c.sample()] == list(range(1, c.stop_index + 1))


@pytest.mark.parametrize("seed", range(5))
def test_stop_index_does_not_depend_on_completion_order(seed):
    outcomes = _outcomes(3000, 0.1, seed=11)
    stops = set()
    for perm_seed in range(4):
        order = list(range(len(outcomes)))
        random.Random(seed * 10 + perm_seed).shuffle(order)
        c = _controller(RULE)
        for i in order:
            c.record(i, _result(i, outcomes[i]))
        stops.add((c.stop_index, c.decision.reason))
    assert len(stops) == 1


def test_a_gap_holds_the_decision():
    c = _controller(SamplingRule(margin=0.2, min_injections=10, batch=10, cap=100))
    for i in range(1, 30):  # index 0 missing
        c.record(i, _result(i, "masked"))
    assert not c.stopped
    c.record(0, _result(0, "masked"))
    assert c.stopped and c.stop_index == 10
    assert c.discarded == 20     # 10..29 ran past the stop


def test_interrupted_run_closes_on_its_prefix():
    c = _controller(SamplingRule(margin=0.001, min_injections=50, batch=50, cap=500))
    for i in (0, 1, 2, 4):
        c.record(i, _result(i, "masked"))
    d = c.finish("interrupted")
    assert d.reason == "interrupted" and d.prefix == 3


def test_run_in_order():
    outcomes = _outcomes(1000, 0.05, seed=3)
    c = _controller(SamplingRule(margin=0.03, min_injections=100, batch=50, cap=1000))
    fl = [SimpleNamespace(index=i) for i in range(1000)]
    ran = []

    def run_one(spec):
        ran.append(spec.index)
        return _result(spec.index, outcomes[spec.index])
    sample = run_in_order(c, fl, run_one)
    assert ran == list(range(c.stop_index))
    assert len(sample) == c.stop_index


# ---------------------------------------------------------------------------
# The real ParallelExecutor queue, slow crashes
# ---------------------------------------------------------------------------

OUTCOMES = _outcomes(1200, 0.2, seed=2026)


class _FakeCampaign:
    """Just enough of BaseCampaign for the executor: setup, teardown and one
    injection per spec. A crash takes 20 ms, a masked run 1 ms."""
    started = []
    lock = threading.Lock()

    def __init__(self, config_path, *a, **k):
        self.config_path = config_path
        self.run_context = SimpleNamespace(gdb_port=None, qmp_port=None, worker_qcow2=None,
                                           expected_golden_key=None, allow_stale=False,
                                           golden_key=None)
        self.output_dir = "/nonexistent"
        self.total_instructions = 1000
        self.fim_init_icount = 0
        self.results_plan = SimpleNamespace(continue_on_error=True)
        self.campaign_spec = SimpleNamespace(checkpoint_stated=False, checkpoint_locations=None)

    def _snapshot_dir(self):
        return "/nonexistent"

    def setup(self):
        pass

    def teardown(self):
        pass

    def _run_single_injection_from_spec(self, spec):
        with _FakeCampaign.lock:
            _FakeCampaign.started.append(spec.index)
        o = OUTCOMES[spec.index]
        time.sleep(0.02 if o == "crash" else 0.001)
        return _result(spec.index, o)

    def _create_error_result(self, injection_id, msg, outcome="error"):
        return SimpleNamespace(injection_id=injection_id, outcome=outcome, target_name="")


@pytest.mark.parametrize("workers", [1, 3, 8])
def test_parallel_executor_stops_on_the_index_prefix(workers):
    rule = SamplingRule(margin=0.035, outcome="crash", min_injections=200, batch=100,
                        cap=len(OUTCOMES))
    expected = None
    for cp in rule.checkpoints():
        expected = evaluate(rule, OUTCOMES[:cp])
        if expected.stop:
            break
    assert expected.reason == "margin_reached" and expected.prefix < len(OUTCOMES)

    _FakeCampaign.started = []
    main = _FakeCampaign("cfg.yaml")
    sampler = _controller(rule)
    fl = [SimpleNamespace(index=i) for i in range(len(OUTCOMES))]
    results = ParallelExecutor(workers).run(main, fl, sampler=sampler)

    assert sampler.stop_index == expected.prefix
    assert sampler.decision.reason == "margin_reached"
    assert [r.injection_id for r in sampler.sample()] == list(range(1, expected.prefix + 1))
    est = sampler.decision.intervals["crash"].estimate
    assert est == expected.intervals["crash"].estimate
    # Work past the stop is bounded by one batch past the checkpoint.
    assert max(_FakeCampaign.started) < expected.prefix + rule.batch
    assert len({r.injection_id for r in results}) == len(results)


def test_gem5_loop_runs_checkpoint_windows():
    """base_campaign._gem5_specs: windows end on checkpoints, the prerun
    sees one window at a time, and nothing runs after the stop."""
    from fim.campaigns.base_campaign import BaseCampaign
    rule = SamplingRule(margin=0.05, outcome="crash", min_injections=100, batch=50, cap=600)
    fake = SimpleNamespace(results=[], faultlist=[SimpleNamespace(index=i) for i in range(600)])
    fake._sampling_controller = _controller(rule)
    windows, prerun_cache = [], {}

    def prerun(chunk):
        windows.append((chunk[0].index, chunk[-1].index + 1))
        return {}
    for spec in BaseCampaign._gem5_specs(fake, prerun_cache, prerun):
        fake.results.append(_result(spec.index, OUTCOMES[spec.index]))
    stop = fake._sampling_controller.stop_index
    assert windows[0] == (0, 100)
    assert all(b in rule.checkpoints() for _, b in windows)
    assert windows[-1][1] == stop and len(fake.results) == stop


def test_gem5_loop_without_sampling_is_one_window():
    from fim.campaigns.base_campaign import BaseCampaign
    fake = SimpleNamespace(results=[], faultlist=[SimpleNamespace(index=i) for i in range(7)])
    windows = []
    out = list(BaseCampaign._gem5_specs(fake, {}, lambda c: windows.append(len(c)) or {}))
    assert windows == [7] and [s.index for s in out] == list(range(7))


def test_interrupt_stops_handing_out_work(monkeypatch):
    """Ctrl-C in the collect loop closes the queue: the pool drains the
    injections already running, not the rest of the cap, and the results
    so far are on campaign.results for save_partial()."""
    rule = SamplingRule(margin=0.001, outcome="crash", min_injections=200, batch=100,
                        cap=len(OUTCOMES))
    _FakeCampaign.started = []
    main = _FakeCampaign("cfg.yaml")
    sampler = _controller(rule)
    real_record = sampler.record
    seen = []

    def record(index, result, outcome=None):
        seen.append(index)
        if len(seen) == 30:
            raise KeyboardInterrupt
        return real_record(index, result, outcome)

    monkeypatch.setattr(sampler, "record", record)
    fl = [SimpleNamespace(index=i) for i in range(len(OUTCOMES))]
    with pytest.raises(KeyboardInterrupt):
        ParallelExecutor(4).run(main, fl, sampler=sampler)
    # Without the close the workers ran up to the allowed window (300 here).
    assert len(_FakeCampaign.started) < 30 + 2 * 4
    assert len(main.results) == 30
