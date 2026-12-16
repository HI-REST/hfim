# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Ownership of a v1 Job's Redis delivery: never acknowledged unrecorded,
renewed while it runs, reclaimed once its owner stops.

Most cases run on fakeredis. fakeredis returns every idle pending entry
from XAUTOCLAIM, while Redis examines at most COUNT x 10 entries per call
and returns a cursor; `scanning` reproduces that. With HFIM_TEST_REDIS_URL
set (for example a redis:7 container), the reclaim case also runs against
a real server. (Reproducers from the PR 22 reviews.)"""
import json
import os
import sqlite3
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
from test_v1_api import FILES, _body, _snapshot, gw  # noqa: E402,F401

from hfim_server.v1 import jobs  # noqa: E402
from hfim_server.worker import agent  # noqa: E402

REPORT = json.dumps({"ok": True, "injections": 0, "harts": 1, "keys": {"build": "b1"}})


def _builds(g, count):
    mh = _snapshot(g, FILES)
    sids = []
    for i in range(count):
        sid = f"repo-20261212T0000{i:02d}-aaaaaa"
        body = _body(mh, sid=sid, cids=(f"c_{i}",), command="build")
        assert g.client.post("/v1/submissions", json=body,
                             headers={"Idempotency-Key": sid}).status_code == 201
        sids.append(sid)
    return sids


def _state(g, sid):
    return g.client.get(f"/v1/submissions/{sid}").json()["state"]


def _wait_for(predicate, seconds=5.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.02)
    assert predicate()


def scanning(client):
    """XAUTOCLAIM as Redis runs it: from start_id, examine at most
    count x 10 pending entries, claim up to count idle ones and return the
    entry after the last one examined as the cursor ("0-0" past the end)."""
    def xautoclaim(name, groupname, consumername, min_idle_time, start_id="0-0",
                   count=100, justid=False):
        attempts = count * 10
        rows = client.xpending_range(name, groupname, min=start_id, max="+",
                                     count=attempts + 1)
        claimed, examined = [], 0
        for row in rows[:attempts]:
            examined += 1
            if row["time_since_delivered"] >= min_idle_time:
                claimed.append(row["message_id"])
                if len(claimed) == count:
                    break
        rest = rows[examined:]
        cursor = rest[0]["message_id"] if rest else b"0-0"
        entries = (client.xclaim(name, groupname, consumername, min_idle_time,
                                 claimed, justid=justid) if claimed else [])
        return [cursor, entries, []]
    return xautoclaim


def _refuse_heartbeats(monkeypatch, times=1):
    """Make Thread.start raise as the OS does (`can't start new thread`)
    for the next `times` heartbeat threads only. Returns the refusal list."""
    start = threading.Thread.start
    refused = []

    def refusing(self):
        target = getattr(self, "_target", None)
        if (len(refused) < times
                and "heartbeat" in getattr(target, "__qualname__", "")):
            refused.append(self)
            raise RuntimeError("can't start new thread")
        return start(self)
    monkeypatch.setattr(threading.Thread, "start", refusing)
    return refused


def _pending(g):
    return g.r.xpending_range(agent.JOBS_STREAM, agent.GROUP, "-", "+", 10)


def test_a_heartbeat_that_cannot_start_leaves_the_job_pending(gw, monkeypatch):
    """When the OS refuses the heartbeat thread, the Job does not run,
    nothing is recorded as failed and its delivery stays pending. The
    worker goes on to the next entry and does not take the refused one
    again; a later attempt (here a restart) runs it once and acknowledges
    it."""
    first, second = _builds(gw, 2)
    calls = []

    def build(argv, env, cwd, on_line, cancelled):
        calls.append(Path(cwd).name)
        return 0, REPORT
    monkeypatch.setattr(jobs, "run_streamed", build)
    refused = _refuse_heartbeats(monkeypatch)
    w = gw.worker(0)
    w.run_once(block_ms=10)
    assert len(refused) == 1
    assert calls == []
    assert _state(gw, first) == "staged"
    rows = _pending(gw)
    assert len(rows) == 1 and rows[0]["consumer"] == w.consumer.encode()
    refused_id = rows[0]["message_id"]

    w.run_once(block_ms=10)                     # the next entry is not held up
    assert calls == [second]
    assert _state(gw, second) == "succeeded"
    assert w.run_once(block_ms=10) == 0         # and the refused one is not retaken
    assert calls == [second]
    assert [r["message_id"] for r in _pending(gw)] == [refused_id]

    gw.worker(0).run_once(block_ms=10)          # a restart drains its own pending entry
    assert calls == [second, first]
    assert _state(gw, first) == "succeeded"
    assert _pending(gw) == []


def test_one_refused_heartbeat_gives_one_preparation(gw, monkeypatch):
    """The reviewers' case: one refused heartbeat start, then a peer with a
    short reclaim limit. The owner leaves the Job pending, the peer
    reclaims it and prepares it with renewal, and a second reclaim pass
    during that Preparation takes nothing: exactly one Preparation."""
    sid, = _builds(gw, 1)
    monkeypatch.setattr(agent, "_HEARTBEAT_S", 0.1)
    owner, peer, other = gw.worker(0), gw.worker(1), gw.worker(2)
    peer.reclaim_idle_ms = other.reclaim_idle_ms = 300
    calls, second = [], threading.Event()

    def build(*a):
        calls.append(threading.current_thread().name)
        if len(calls) == 1:
            second.wait(1.5)        # long enough for a duplicate to start
        else:
            second.set()
        return 0, REPORT
    monkeypatch.setattr(jobs, "run_streamed", build)
    refused = _refuse_heartbeats(monkeypatch)
    with ThreadPoolExecutor(max_workers=3) as pool:
        a = pool.submit(owner.run_once, block_ms=10)
        _wait_for(lambda: bool(refused))
        time.sleep(0.6)
        b = pool.submit(peer.reclaim_abandoned, limit=1)
        _wait_for(lambda: bool(calls))
        time.sleep(0.6)
        c = pool.submit(other.reclaim_abandoned, limit=1)
        a.result(timeout=20)
        b.result(timeout=20)
        c.result(timeout=20)
    assert len(refused) == 1
    assert len(calls) == 1, calls
    assert _state(gw, sid) == "succeeded"
    assert _pending(gw) == []


def test_reclaim_follows_the_scan_cursor(gw, monkeypatch):
    """An abandoned delivery behind ten live ones is reclaimed in one pass:
    the scan follows the cursor Redis returns instead of restarting at the
    first pending entry."""
    monkeypatch.setattr(gw.r, "xautoclaim", scanning(gw.r))
    monkeypatch.setattr(jobs, "run_streamed", lambda *a: (0, REPORT))
    sids = _builds(gw, 11)
    live = [gw.worker(i) for i in range(10)]
    for w in live:
        gw.r.xreadgroup(agent.GROUP, w.consumer, {agent.JOBS_STREAM: ">"}, count=1)
    (_s, [(dead_id, _f)]), = gw.r.xreadgroup(agent.GROUP, gw.worker(10).consumer,
                                             {agent.JOBS_STREAM: ">"}, count=1)
    time.sleep(0.4)
    for w in live:          # their owners renew them
        rows = gw.r.xpending_range(agent.JOBS_STREAM, agent.GROUP, "-", "+", 20,
                                   consumername=w.consumer)
        gw.r.xclaim(agent.JOBS_STREAM, agent.GROUP, w.consumer, 0,
                    [r["message_id"] for r in rows], justid=True)
    peer = gw.worker(11)
    peer.reclaim_idle_ms = 300
    assert peer.reclaim_abandoned(limit=20) == 1
    assert _state(gw, sids[-1]) == "succeeded"
    assert all(_state(gw, s) == "staged" for s in sids[:-1])
    assert gw.r.xpending(agent.JOBS_STREAM, agent.GROUP)["pending"] == 10


def test_a_slow_ledger_open_keeps_one_preparation(gw, monkeypatch, tmp_path):
    """The delivery is renewed while the Ledger is being opened, so a peer
    does not take a Job whose owner waits on a locked SQLite file and both
    prepare it."""
    sid, = _builds(gw, 1)
    path = tmp_path / "cold.db"
    src, dst = sqlite3.connect(os.environ["FIM_DB_PATH"]), sqlite3.connect(path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    monkeypatch.setenv("FIM_DB_PATH", str(path))
    monkeypatch.setattr(agent, "_HEARTBEAT_S", 0.1)
    owner, peer = gw.worker(0), gw.worker(1)
    peer.reclaim_idle_ms = 500
    calls, second = [], threading.Event()

    def build(*a):
        calls.append(threading.current_thread().name)
        if len(calls) == 1:
            second.wait(1.5)        # long enough for a duplicate to start
        else:
            second.set()
        return 0, REPORT
    monkeypatch.setattr(jobs, "run_streamed", build)
    lock = sqlite3.connect(path)
    lock.execute("PRAGMA locking_mode=EXCLUSIVE")
    lock.execute("BEGIN EXCLUSIVE")
    lock.execute("SELECT id FROM v1_submissions").fetchall()
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(owner.run_once, block_ms=10)
        try:
            _wait_for(lambda: bool(gw.r.xpending_range(agent.JOBS_STREAM, agent.GROUP,
                                                       "-", "+", 1)))
            time.sleep(0.9)
            b = pool.submit(peer.reclaim_abandoned, limit=1)
            time.sleep(0.3)
        finally:
            lock.close()
        a.result(timeout=20)
        b.result(timeout=20)
    assert len(calls) == 1, calls
    from hfim_server.v1.ledger import V1Ledger
    assert V1Ledger.from_env().submission(sid)["state"] == "succeeded"


@pytest.fixture
def real_redis(request, monkeypatch):
    url = os.environ.get("HFIM_TEST_REDIS_URL")
    if not url:
        pytest.skip("HFIM_TEST_REDIS_URL names no Redis server")
    redis = pytest.importorskip("redis")
    stream, results, group = agent.queue_names("t" + uuid.uuid4().hex[:12])
    for name, value in (("JOBS_STREAM", stream), ("RESULTS_STREAM", results),
                        ("GROUP", group)):
        monkeypatch.setattr(agent, name, value)
    client = redis.Redis.from_url(url)
    import fakeredis
    monkeypatch.setattr(fakeredis, "FakeStrictRedis", lambda: client)
    try:
        yield request.getfixturevalue("gw")
    finally:
        client.delete(stream, results)
        client.close()


def test_reclaim_follows_the_cursor_on_redis(real_redis, monkeypatch):
    """The cursor case against a real Redis: ten deliveries renewed by live
    workers ahead of one whose worker stopped."""
    g = real_redis
    sids = _builds(g, 11)
    monkeypatch.setattr(agent, "_HEARTBEAT_S", 0.05)
    release, entered, lock = threading.Event(), set(), threading.Lock()

    def prepare(argv, env, cwd, on_line, cancelled):
        if threading.current_thread().name.startswith("owner"):
            with lock:
                entered.add(Path(cwd).name)
            assert release.wait(25)
        return 0, REPORT
    monkeypatch.setattr(jobs, "run_streamed", prepare)
    owners = [g.worker(i) for i in range(10)]
    peer = g.worker(11)
    peer.reclaim_idle_ms = 400
    with ThreadPoolExecutor(max_workers=10, thread_name_prefix="owner") as pool:
        futures = [pool.submit(w.run_once, block_ms=10) for w in owners]
        try:
            def started():
                with lock:
                    return len(entered) == len(owners)
            _wait_for(started)
            g.r.xreadgroup(agent.GROUP, g.worker(10).consumer,
                           {agent.JOBS_STREAM: ">"}, count=1)
            time.sleep(0.6)
            assert peer.reclaim_abandoned(limit=20) == 1
            assert _state(g, sids[-1]) == "succeeded"
        finally:
            release.set()
            for f in futures:
                f.result(timeout=10)
