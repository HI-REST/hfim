# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A Server API v1 Submission ends, with each injection counted once, when a
worker or the Gateway dies, or Redis or the Ledger fails, at each point where
the Ledger and Redis can disagree; and a Member reaches nothing outside the
Run Tree of their own Submission."""
import json
import os
import sqlite3
import threading

import pytest

pytest.importorskip("fastapi")
from test_v1_api import FILES, _body, _snapshot, drain, gw  # noqa: E402,F401

from hfim_server.v1 import jobs  # noqa: E402
from hfim_server.v1.ledger import V1Ledger  # noqa: E402
from hfim_server.worker import agent  # noqa: E402
from hfim_server.worker.agent import WorkerAgent  # noqa: E402

SID = "repo-20261013T000000-aaaaaa"


class Died(BaseException):
    """SIGKILL: no handler of the worker runs."""


def _submit(g, files=FILES, **kw):
    body = _body(_snapshot(g, files), **kw)
    return g.client.post("/v1/submissions", json=body,
                         headers={"Idempotency-Key": body["submission_id"]})


def _view(g, sid=SID):
    return g.client.get(f"/v1/submissions/{sid}").json()


def _ends(g):
    view = _view(g)
    camp = view["campaigns"][0]
    assert view["state"] == "succeeded", view
    assert camp["progress"] == {"submitted": 3, "completed": 3, "outcomes": {"masked": 3}}
    assert len(g.ledger.list_runs("fib_1", "ana")) == 3
    assert g.r.xpending(agent.JOBS_STREAM, agent.GROUP)["pending"] == 0
    assert g.client.get("/healthz").json()["active"] == []
    ends = [e for e in V1Ledger.from_env().events_after(SID, 0) if e["event"] == "end"]
    assert len(ends) == 1


def _die_at(monkeypatch, owner, name, call=1, after=False):
    """The worker dies in the call-th call of owner.name, before or after it."""
    real, seen = getattr(owner, name), []

    def dying(*a, **kw):
        seen.append(1)
        if len(seen) != call:
            return real(*a, **kw)
        if after:
            real(*a, **kw)
        raise Died
    monkeypatch.setattr(owner, name, dying)
    return seen


POINTS = [
    (V1Ledger, "advance_campaign", 1, True),        # preparing, not prepared
    (V1Ledger, "advance_campaign", 2, True),        # running, no Job released
    (V1Ledger, "release", 1, True),                 # released, none sent
    (jobs, "enqueue", 2, False),                    # one of two sent
    (jobs, "enqueue", 2, True),                     # sent, still in the outbox
    (V1Ledger, "injection_done", 1, False),         # run recorded, not counted
    (V1Ledger, "injection_done", 3, False),         # the closing one, consolidated
    (WorkerAgent, "_finalize_parallel_campaign", 1, False),     # not consolidated
    (V1Ledger, "finish_campaign", 1, False),
    (V1Ledger, "finish_campaign", 1, True),
    (V1Ledger, "finish_submission", 1, True),
]


@pytest.mark.parametrize("owner,name,call,after", POINTS,
                         ids=[f"{n}-{c}-{'after' if a else 'before'}" for _, n, c, a in POINTS])
def test_a_worker_that_dies_loses_and_repeats_nothing(gw, monkeypatch, owner, name, call,
                                                      after):
    assert _submit(gw).status_code == 201
    if name == "enqueue":
        monkeypatch.setattr(jobs.identity, "concurrency_cap", lambda harts: 2)
    _die_at(monkeypatch, owner, name, call, after)
    with pytest.raises(Died):
        drain(gw)
    drain(gw)                       # the worker restarts under its name
    jobs.deliver(gw.r, V1Ledger.from_env())     # and the Gateway's thread runs
    drain(gw)
    _ends(gw)


def test_a_gateway_that_dies_before_sending_the_first_job(gw, monkeypatch):
    with monkeypatch.context() as m:
        _die_at(m, jobs, "enqueue")
        with pytest.raises(BaseException):
            _submit(gw)
    assert gw.r.xlen(agent.JOBS_STREAM) == 0 and _view(gw)["state"] == "staged"
    assert _submit(gw).status_code == 200       # the client asks again
    drain(gw)
    _ends(gw)


def test_a_redis_that_is_away_gets_the_jobs_later(gw, monkeypatch):
    import redis
    with monkeypatch.context() as m:
        def away(*a, **kw):
            raise redis.exceptions.ConnectionError("away")
        m.setattr(jobs, "enqueue", away)
        assert _submit(gw).status_code == 201   # accepted: it is in the Ledger
    drain(gw)
    assert _view(gw)["state"] == "staged"
    stop = threading.Event()
    monkeypatch.setattr(jobs, "OUTBOX_AGE_S", 0.0)
    stop.set()                                  # one pass
    jobs.redeliver_forever(lambda: gw.r, V1Ledger.from_env, stop)
    drain(gw)
    _ends(gw)


def test_a_job_that_arrives_twice_runs_once(gw, monkeypatch):
    real = jobs.enqueue

    def twice(client, job):
        real(client, job)
        real(client, job)
    monkeypatch.setattr(jobs, "enqueue", twice)
    assert _submit(gw).status_code == 201
    drain(gw, workers=2)
    _ends(gw)


@pytest.mark.parametrize("name", ["job_start", "injection_done", "finish_campaign"])
def test_a_busy_ledger_leaves_the_job_pending(gw, monkeypatch, name):
    """A Ledger that is locked for longer than its timeout fails no campaign
    and drops no Job."""
    assert _submit(gw).status_code == 201
    real, failed = getattr(V1Ledger, name), []

    def busy(self, *a, **kw):
        if not failed:
            failed.append(1)
            raise sqlite3.OperationalError("database is locked")
        return real(self, *a, **kw)
    monkeypatch.setattr(V1Ledger, name, busy)
    drain(gw)
    assert _view(gw)["state"] != "failed"
    assert gw.r.xpending(agent.JOBS_STREAM, agent.GROUP)["pending"] == 1
    drain(gw)
    _ends(gw)


def _deliveries(monkeypatch, n):
    monkeypatch.setattr(WorkerAgent, "_times_delivered", lambda self, msg_id: n)


def test_an_injection_that_kills_its_worker_is_given_up(gw, monkeypatch):
    assert _submit(gw).status_code == 201
    real = WorkerAgent._run_job

    def killer(self, job, *a, **kw):
        if job.get("injection_index") == 1:
            raise Died
        return real(self, job, *a, **kw)
    monkeypatch.setattr(WorkerAgent, "_run_job", killer)
    for times in (1, 2):
        _deliveries(monkeypatch, times)
        with pytest.raises(Died):
            drain(gw)
    _deliveries(monkeypatch, agent.MAX_DELIVERIES + 1)
    drain(gw)
    view = _view(gw)
    assert view["state"] == "succeeded", view
    assert view["campaigns"][0]["progress"]["outcomes"] == {
        "masked": 2, "infrastructure_failure": 1}


def test_a_preparation_that_kills_its_worker_fails_its_campaign_alone(gw, monkeypatch):
    assert _submit(gw, cids=("fib_1", "fib_2")).status_code == 201
    real = jobs.run_streamed
    monkeypatch.setattr(jobs, "run_streamed", lambda *a: (_ for _ in ()).throw(Died()))
    with pytest.raises(Died):
        drain(gw)
    monkeypatch.setattr(jobs, "run_streamed", real)
    _deliveries(monkeypatch, agent.MAX_DELIVERIES + 1)
    drain(gw)
    camps = _view(gw)["campaigns"]
    assert [c["state"] for c in camps] == ["failed", "succeeded"]
    assert "without completing" in camps[0]["reason"]


# -- who may reach what --------------------------------------------------------

@pytest.mark.parametrize("out", ["{tmp}/elsewhere", "../../..", "results/../../x"])
def test_an_output_dir_outside_the_run_tree_is_refused(gw, out):
    out = out.format(tmp=gw.tmp)
    text = ("benchmark: fibonacci\nnum_injections: 3\nseed: 1\nfault_model: single_bit_flip\n"
            f"target_types: [register]\ntarget_registers: [a0]\ntimeout: 30\noutput_dir: {out}\n")
    r = _submit(gw, {**FILES, "campaigns/fib.yaml": text.encode()})
    assert r.status_code == 400 and r.json()["code"] == "unsafe_output_dir", r.text
    assert gw.client.get("/v1/submissions").json()["submissions"] == []
    assert _submit(gw).status_code == 201       # the same id, corrected


def test_a_link_out_of_the_campaign_is_not_followed(gw):
    _submit(gw)
    drain(gw)
    d, = gw.tmp.glob("v1/workspaces/*/runs/*/results/fib_1")
    secret = gw.tmp / "secret"
    secret.mkdir()
    (secret / "key").write_text("k")
    os.symlink(secret, d / "out")
    base = f"/v1/submissions/{SID}/campaigns/fib_1"
    assert gw.client.get(f"{base}/files/out/key").status_code == 404
    assert gw.client.get(f"{base}/files/injections.csv").status_code == 200
    # The whole directory moved behind a link: neither listed nor deleted.
    d.rename(secret / "fib_1")
    os.symlink(secret / "fib_1", d)
    assert gw.client.get(f"{base}/manifest").status_code == 404
    assert gw.client.delete(f"/v1/submissions/{SID}/results",
                            params={"campaign": "fib_1", "manifest_hash": "x"}).status_code == 404
    assert (secret / "fib_1" / "injections.csv").is_file()


@pytest.fixture
def peer(gw):
    """A client whose socket peer is `uid`, as api/__main__ reports it."""
    from fastapi.testclient import TestClient

    def make(uid, member=None):
        headers = {"x-hfim-member": member, "x-hfim-entry": "public_endpoint"} if member else {}
        return TestClient(gw.server.app, client=("peer-uid", uid), headers=headers)
    return make


def test_the_campaign_paths_know_who_asks(gw, peer):
    """/v1/campaigns answers for the peer of the socket, whoever it names."""
    _submit(gw)
    gw.ledger.record_submit("old_1", "ana", "", 1)
    bob = peer(0, "bob")                        # a token of the shared account
    for params in ({}, {"user": "ana"}, {"user": "bob"}):
        assert bob.post(f"/v1/campaigns/{SID}/cancel", params=params).status_code == 404
        assert bob.post("/v1/campaigns/old_1/cancel", params=params).status_code == 404
        assert bob.get("/v1/campaigns/old_1/status", params=params).status_code == 404
        assert bob.get("/v1/campaigns/old_1/stream", params=params).status_code == 404
    assert bob.get("/v1/campaigns").json()["campaigns"] == []
    assert _view(gw)["state"] == "staged"
    assert peer(1000).get("/v1/campaigns/old_1/status").status_code == 200


def test_the_administration_cancels_for_every_member(gw, peer):
    """What `hfim server update --force` does: root, on the socket, names no
    user. A parallel campaign whose Jobs only wait is over at once."""
    alice = peer(0, "alice")
    body = _body(_snapshot(gw, FILES))
    assert alice.post("/v1/submissions", json=body,
                      headers={"Idempotency-Key": SID}).status_code == 201
    gw.worker(0).run_once(block_ms=10)          # prepared, its Jobs wait
    gw.ledger.record_submit("old_1", "zoe", "", 2)
    root = peer(0)
    assert sorted(root.get("/healthz").json()["active"]) == sorted(["fib_1", "old_1", SID])
    assert root.post(f"/v1/campaigns/{SID}/cancel").json()["state"] == "cancelled"
    assert root.post("/v1/campaigns/old_1/cancel").status_code == 200
    assert root.get("/healthz").json()["active"] == ["old_1"]
    gw.r.xadd(agent.JOBS_STREAM, {"job": json.dumps(__import__(
        "hfim_server.jobsig", fromlist=["sign"]).sign(
            {"campaign_id": "old_1", "injection_index": 0, "config_path": "/x"}))})
    drain(gw)
    assert root.get("/healthz").json()["active"] == []
    root.post("/v1/campaigns/old_1/cancel")     # again, on one that is over
    assert root.get("/healthz").json()["active"] == []


def test_the_public_endpoint_passes_only_server_api_v1():
    from hfim_server.endpoint import _public
    for path in ("/v1/info", "/v1/submissions", "/v1/submissions/s/events",
                 "/v1/blobs/query", "/v1/workspaces/w/goldens", "/v1/notify"):
        assert _public(path), path
    for path in ("/healthz", "/v1/campaigns", "/v1/campaigns/x/cancel", "/docs", "/v1",
                 "/v1/submissions/../campaigns", "//v1/campaigns", "/"):
        assert not _public(path), path


def test_goldens_of_a_workspace_the_member_never_used(gw, peer):
    _submit(gw)
    d, = gw.tmp.glob("v1/workspaces/ws-1")
    (d / "golden" / "fibonacci" / "g1").mkdir(parents=True)
    path = "/v1/workspaces/ws-1/goldens"
    assert len(gw.client.get(path).json()["goldens"]) == 1
    assert peer(0, "bob").get(path).json()["goldens"] == []
