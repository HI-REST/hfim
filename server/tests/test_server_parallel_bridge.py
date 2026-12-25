# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Distributed-path bridge: the TCP server (the path the Go client reaches over the
reverse-ssh tunnel) routes a `campaign` action through the queue/expander fleet
when FIM_PARALLEL=1, and relays the worker `results` stream back over the
existing newline-JSON broadcast protocol.

This is the end-to-end seam the FastAPI gateway tests do NOT cover: those drive
the UDS/HTTP front door, which the real client never touches. Here we exercise
fim_server._run_parallel_campaign directly over fakeredis and assert:

  1. Distributed is the default: _want_parallel() is True unless FIM_PARALLEL
     explicitly opts out (0/false/no/empty).
  2. The preflight (_parallel_preconditions_met) falls back to inline when the
     ledger is disabled, Redis is unreachable, or no live worker exists -- so
     the new default fails LOUD (inline run) instead of hanging.
  3. _run_parallel_campaign expands num_injections jobs onto campaign_jobs.
  4. It rebroadcasts each worker `line` frame for THIS campaign id and returns
     on the single `done` frame, ignoring frames for other campaigns.
"""
import asyncio
import json
import subprocess
import sys

import pytest

fakeredis = pytest.importorskip("fakeredis")

import hfim_server.tcp.fim_server as srv  # noqa: E402
from hfim_server.worker.agent import JOBS_STREAM, RESULTS_STREAM  # noqa: E402


def test_queue_namespace_isolates_group_and_streams():
    # FIM_QUEUE_NS gives each deployment a PRIVATE consumer group so a foreign
    # worker on a shared host cannot steal jobs and hang a campaign.
    # Names resolve at import, so check via a subprocess with the env set.
    def _names(env_ns):
        env = {"PATH": __import__("os").environ.get("PATH", "")}
        if env_ns is not None:
            env["FIM_QUEUE_NS"] = env_ns
        out = subprocess.check_output(
            [sys.executable, "-c",
             "import hfim_server.worker.agent as a;"
             "print('NAMES', a.JOBS_STREAM, a.RESULTS_STREAM, a.GROUP)"],
            env=env, text=True, stderr=subprocess.DEVNULL,
        )
        # The FIM logger prints an init line to stdout on import; pick the
        # marked line so that banner cannot pollute the parse.
        line = next(l for l in out.splitlines() if l.startswith("NAMES"))
        return line.split()[1:]

    # Unset preserves the original single-tenant names byte-for-byte.
    assert _names(None) == ["campaign_jobs", "results", "fim-workers"]
    # A namespace suffixes all three so two deployments never share a pool.
    assert _names("alice") == [
        "campaign_jobs:alice", "results:alice", "fim-workers:alice"]
    assert _names("bob") == [
        "campaign_jobs:bob", "results:bob", "fim-workers:bob"]


def test_parallel_is_default(monkeypatch):
    # Distributed by default: unset means on.
    monkeypatch.delenv("FIM_PARALLEL", raising=False)
    assert srv._want_parallel() is True
    monkeypatch.setenv("FIM_PARALLEL", "1")
    assert srv._want_parallel() is True
    # Explicit opt-outs force inline (the rollback).
    for off in ("0", "false", "no", ""):
        monkeypatch.setenv("FIM_PARALLEL", off)
        assert srv._want_parallel() is False, off


def test_preflight_fails_when_ledger_disabled(monkeypatch):
    # No FIM_PERSIST -> Ledger.from_env() disabled -> preflight refuses before
    # it ever touches Redis, so a box with no persistent ledger runs inline.
    monkeypatch.delenv("FIM_PERSIST", raising=False)
    ok, reason = srv._parallel_preconditions_met()
    assert ok is False
    assert "ledger" in reason


def test_preflight_fails_when_redis_unreachable(monkeypatch, tmp_path):
    # Ledger enabled but Redis down -> preflight refuses on PING.
    monkeypatch.setenv("FIM_PERSIST", "1")
    monkeypatch.setenv("FIM_DB_PATH", str(tmp_path / "fim.db"))
    monkeypatch.setenv("FIM_REDIS_URL", "redis://127.0.0.1:1")  # nothing listens
    ok, reason = srv._parallel_preconditions_met()
    assert ok is False
    assert "redis" in reason.lower()


def test_preflight_fails_when_no_live_worker(monkeypatch, tmp_path):
    # Ledger enabled, Redis up (fakeredis), but no consumer has ever read the
    # group -> no live worker -> fall back to inline.
    monkeypatch.setenv("FIM_PERSIST", "1")
    monkeypatch.setenv("FIM_DB_PATH", str(tmp_path / "fim.db"))
    client = fakeredis.FakeStrictRedis()
    import hfim_server.worker.agent as agent
    monkeypatch.setattr(agent, "redis_from_env", lambda: client)
    ok, reason = srv._parallel_preconditions_met()
    assert ok is False
    assert "worker" in reason.lower()


def test_preflight_passes_with_live_worker(monkeypatch, tmp_path):
    # Ledger enabled, Redis up, and a worker has registered as a consumer with
    # fresh idle -> preflight passes, parallel path is used.
    monkeypatch.setenv("FIM_PERSIST", "1")
    monkeypatch.setenv("FIM_DB_PATH", str(tmp_path / "fim.db"))
    client = fakeredis.FakeStrictRedis()
    import hfim_server.worker.agent as agent
    monkeypatch.setattr(agent, "redis_from_env", lambda: client)
    # Register a live consumer: create the group, then read once so the consumer
    # appears with idle ~0.
    client.xgroup_create(JOBS_STREAM, agent.GROUP, id="0", mkstream=True)
    client.xreadgroup(agent.GROUP, "worker-0", {JOBS_STREAM: ">"},
                      count=1, block=1)
    ok, reason = srv._parallel_preconditions_met()
    assert ok is True, reason


WORKER_FILES = ("results.txt", "report.tsv", "metadata.json")


def test_bridge_expands_and_relays_until_done(tmp_path, monkeypatch):
    client = fakeredis.FakeStrictRedis()
    # The bridge builds its own redis client + work root; pin both.
    monkeypatch.setenv("FIM_WORK_ROOT", str(tmp_path / "work"))
    import hfim_server.worker.agent as agent
    monkeypatch.setattr(agent, "redis_from_env", lambda: client)

    cfg = tmp_path / "c.yaml"
    cfg.write_text(
        "campaign_name: c\nbenchmark: x\nnum_injections: 4\nseed: 5\n"
        "fault_model: single_bit_flip\ntarget_types: [register]\n"
        "target_registers: [a0]\ntimeout: 30\n"
        f"output_dir: {tmp_path / 'results'}\n"
    )

    # Capture what the server would broadcast to clients.
    sent: list = []

    async def _fake_broadcast(msg):
        sent.append(msg)

    async def _fake_broadcast_log(line):
        sent.append({"type": "log", "line": line.rstrip()})

    async def _fake_broadcast_status():
        pass

    monkeypatch.setattr(srv, "broadcast", _fake_broadcast)
    monkeypatch.setattr(srv, "broadcast_log", _fake_broadcast_log)
    monkeypatch.setattr(srv, "broadcast_status", _fake_broadcast_status)

    # Stand in for the worker fleet: as soon as jobs are enqueued, push the
    # results frames + the single terminal done the closing worker would emit
    # after consolidation. A frame for a DIFFERENT campaign is interleaved to
    # prove the cid filter holds.
    async def _drive():
        task = asyncio.create_task(srv._run_parallel_campaign(str(cfg)))
        # wait until the bridge has enqueued the expansion
        for _ in range(200):
            if client.xlen(JOBS_STREAM) >= 4:
                break
            await asyncio.sleep(0.01)
        assert client.xlen(JOBS_STREAM) == 4
        # derive this run's campaign id from the enqueued jobs
        _id, fields = client.xrange(JOBS_STREAM)[0]
        job = json.loads((fields.get(b"job")).decode())
        cid = job["campaign_id"]
        # a noise frame for another campaign -- must be ignored
        client.xadd(RESULTS_STREAM, {"job_id": "other",
                                     "result": json.dumps({"line": "noise"})})
        for i in range(4):
            client.xadd(RESULTS_STREAM, {
                "job_id": cid,
                "result": json.dumps({"line": f"inj {i} masked"}),
            })
        # consolidated CSV the summary path reads
        import os
        out = tmp_path / "results" / cid
        os.makedirs(out / "injections" / "0", exist_ok=True)
        (out / "injections" / "0" / "injections.csv").write_text(
            "injection_id,outcome\n1,masked\n")
        (out / "injections.csv").write_text("injection_id,outcome\n1,masked\n")
        for name in WORKER_FILES:
            (out / name).write_text("written by the worker")
        client.xadd(RESULTS_STREAM, {
            "job_id": cid,
            "result": json.dumps({"event": "done", "rc": 0}),
        })
        return await asyncio.wait_for(task, timeout=10)

    rc = asyncio.run(_drive())
    assert rc == 0

    logs = [m["line"] for m in sent if m.get("type") == "log"]
    assert any("inj 0 masked" in m for m in logs)
    assert any("inj 3 masked" in m for m in logs)
    assert all("noise" not in m for m in logs)  # cid filter held
    summaries = [m for m in sent if m.get("type") == "summary"]
    assert summaries and summaries[-1]["outcomes"] == {"masked": 1}
    assert summaries[-1]["total"] == 1
    out = next((tmp_path / "results").iterdir())
    for name in WORKER_FILES:   # the campaign's summaries stay the worker's
        assert (out / name).read_text() == "written by the worker"
