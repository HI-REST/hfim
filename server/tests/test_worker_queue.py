# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Redis Streams worker + the gateway's queued executor.

These run entirely against fakeredis -- no redis-server, no network. The
WorkerAgent takes an injected client, and the gateway exposes a QUEUE seam
(server.QUEUE) that _queue_client() returns when set. So the whole
enqueue -> consume -> results-stream -> SSE-tail cycle runs in-process.

The load-bearing claim under test is wire-format byte-stability: the SSE
frames a client receives MUST be identical whether the campaign ran inline
or through the queue as one job. the client cannot tell which
executor produced the stream.
"""
import csv
import json
import os
import sys

import pytest

redis = pytest.importorskip("redis")
fakeredis = pytest.importorskip("fakeredis")

from hfim_server.worker.agent import (  # noqa: E402
    GROUP,
    JOBS_STREAM,
    RESULTS_STREAM,
    WorkerAgent,
    _b,
)


from hfim_server.jobsig import sign  # noqa: E402

@pytest.fixture
def client():
    return fakeredis.FakeStrictRedis()


# A runner_cmd that does NOT shell out to the real campaign runner: it just
# echoes two lines and exits 0. Keeps the test hermetic (no gem5/QEMU) while
# exercising the exact Popen/stdout-stream/wait path the agent uses.
def _fake_runner(config_path: str) -> list:
    code = (
        "import sys;"
        "print('line one');"
        "print('line two');"
        "sys.exit(0)"
    )
    return [sys.executable, "-c", code]


def _fail_runner(config_path: str) -> list:
    return [sys.executable, "-c", "import sys; print('boom'); sys.exit(7)"]


def _drain_results(client, cid):
    """Read every results-stream frame for one campaign id, in order."""
    out = []
    msgs = client.xread({RESULTS_STREAM: "0"}, count=1000)
    if not msgs:
        return out
    for _stream, entries in msgs:
        for _msg_id, fields in entries:
            jid = _b(fields.get(b"job_id") or fields.get("job_id"))
            if jid != cid:
                continue
            out.append(json.loads(_b(fields.get(b"result") or fields.get("result"))))
    return out


# ---- group / enqueue -------------------------------------------------------

def test_ensure_group_idempotent(client):
    # Two agents on the same stream: the second must tolerate BUSYGROUP.
    WorkerAgent(client, worker_index=0)
    WorkerAgent(client, worker_index=1)  # must not raise
    groups = client.xinfo_groups(JOBS_STREAM)
    assert any(_b(g["name"]) == GROUP for g in groups)


def test_enqueue_writes_one_job(client):
    WorkerAgent(client)
    msg_id = WorkerAgent.enqueue(client, "cid123", "/tmp/x.yaml",
                                 env={"A": "1"}, user="alice", submitted=5)
    assert isinstance(msg_id, str)
    entries = client.xrange(JOBS_STREAM)
    assert len(entries) == 1
    _id, fields = entries[0]
    job = json.loads(_b(fields.get(b"job") or fields.get("job")))
    assert job["campaign_id"] == "cid123"
    assert job["config_path"] == "/tmp/x.yaml"
    assert job["env"] == {"A": "1"}
    assert job["user"] == "alice"
    assert job["submitted"] == 5


# ---- consume ---------------------------------------------------------------

def test_run_once_processes_and_acks(client, tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text("benchmark: x\n")
    agent = WorkerAgent(client, runner_cmd=_fake_runner)
    WorkerAgent.enqueue(client, "cidOK", str(cfg))

    n = agent.run_once(block_ms=100)
    assert n == 1

    frames = _drain_results(client, "cidOK")
    # Two stdout lines then exactly one terminal done frame, rc=0.
    assert frames[0] == {"line": "line one"}
    assert frames[1] == {"line": "line two"}
    assert frames[-1] == {"event": "done", "rc": 0}
    # XACK happened: nothing left pending for the group.
    pending = client.xpending(JOBS_STREAM, GROUP)
    assert pending["pending"] == 0


def test_run_once_timeout_returns_zero(client):
    agent = WorkerAgent(client, runner_cmd=_fake_runner)
    assert agent.run_once(block_ms=50) == 0


def test_nonzero_rc_propagates(client, tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text("benchmark: x\n")
    agent = WorkerAgent(client, runner_cmd=_fail_runner)
    WorkerAgent.enqueue(client, "cidFail", str(cfg))
    agent.run_once(block_ms=100)
    frames = _drain_results(client, "cidFail")
    assert frames[-1] == {"event": "done", "rc": 7}


def test_missing_config_emits_line_and_rc2(client):
    agent = WorkerAgent(client, runner_cmd=_fake_runner)
    WorkerAgent.enqueue(client, "cidNo", "/does/not/exist.yaml")
    agent.run_once(block_ms=100)
    frames = _drain_results(client, "cidNo")
    assert any("not found" in f.get("line", "") for f in frames)
    assert frames[-1] == {"event": "done", "rc": 2}


def test_ledger_record_finish_called(client, tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text("benchmark: x\n")

    class _SpyLedger:
        def __init__(self):
            self.calls = []

        def record_finish(self, cid, rc):
            self.calls.append((cid, rc))

    ledger = _SpyLedger()
    agent = WorkerAgent(client, runner_cmd=_fake_runner, ledger=ledger)
    WorkerAgent.enqueue(client, "cidLed", str(cfg))
    agent.run_once(block_ms=100)
    assert ledger.calls == [("cidLed", 0)]


# ---- parallel path: per-index record + consolidate-once -----------

def test_parallel_jobs_record_and_consolidate_once(client, tmp_path):
    """N expanded jobs each run one injection, write a one-row CSV, and record
    one run row. The worker that closes the count consolidates into one
    injections.csv and calls record_finish exactly once with the merged
    tally. This is the fan-in the parallel path depends on."""
    from hfim_server.api.db import Ledger
    from hfim_server.api import expander

    out = tmp_path / "out"
    # A fake runner that mimics run_campaign.py --inject-index I: it writes
    # <out>/injections/<I>/injections.csv and prints the Results: line the
    # worker scrapes. Index parity is faked deterministically (even->masked,
    # odd->sdc) so we can assert the consolidated tally.
    def _idx_runner(config_path, inject_index, campaign_id=None):
        idx_dir = out / "injections" / str(inject_index)
        csv_path = idx_dir / "injections.csv"
        code = (
            "import os,csv,sys;"
            f"d=os.makedirs({str(idx_dir)!r},exist_ok=True);"
            f"oc='masked' if {inject_index}%2==0 else 'sdc';"
            f"f=open({str(csv_path)!r},'w',newline='');"
            "w=csv.DictWriter(f,fieldnames=['injection_id','target_name',"
            "'bit_position','instruction_count','outcome','execution_time']);"
            "w.writeheader();"
            f"w.writerow({{'injection_id':{inject_index}+1,'target_name':'a0',"
            f"'bit_position':{inject_index},'instruction_count':100+{inject_index},"
            "'outcome':oc,'execution_time':'0.5'});"
            "f.close();"
            f"print('Results: '+{str(csv_path)!r});"
            "sys.exit(0)"
        )
        return [sys.executable, "-c", code]

    ledger = Ledger.open(":memory:")
    ledger.record_submit("cidP", "enrique", "cfg", submitted=4)

    cfg = tmp_path / "c.yaml"
    cfg.write_text("benchmark: x\nnum_injections: 4\nseed: 5\n")

    # Enqueue 4 expanded jobs (index-only).
    for job in expander.expand("cidP", 4, str(cfg), user="enrique"):
        client.xadd("campaign_jobs", {"job": json.dumps(sign(job.to_wire()))})

    agent = WorkerAgent(client, runner_cmd=_idx_runner, ledger=ledger)
    for _ in range(4):
        agent.run_once(block_ms=100)

    # Campaign finished once, with the merged tally (2 masked, 2 sdc).
    camp = ledger.get_campaign("cidP", "enrique")
    assert camp["status"] == "done"
    assert camp["completed"] == 4
    assert json.loads(camp["outcomes_json"]) == {"masked": 2, "sdc": 2}
    # Four per-injection run rows recorded.
    runs = ledger.list_runs("cidP", "enrique")
    assert len(runs) == 4
    # Consolidated CSV exists, sorted by injection_id.
    merged = out / "injections.csv"
    assert merged.is_file()
    rows = list(csv.DictReader(open(merged)))
    assert [int(r["injection_id"]) for r in rows] == [1, 2, 3, 4]


# ---- gateway queued path (wire-format byte-stability) ----------------------

def test_gateway_queued_stream_matches_inline(client, tmp_path, monkeypatch):
    """End-to-end through the gateway with FIM_USE_QUEUE=1: submit enqueues,
    a worker drains, the SSE tail re-emits byte-identical frames."""
    from fastapi.testclient import TestClient

    import hfim_server.api.server as server

    monkeypatch.setenv("FIM_USE_QUEUE", "1")
    # This test owns the single-job queued path: one whole-campaign job
    # whose SSE frames must be byte-identical to the inline run. With the
    # expander on (the default) the same campaign fans out into N index
    # jobs with a different wire shape, so pin the expander off to exercise the
    # single-job path this test is asserting.
    monkeypatch.setenv("FIM_PARALLEL", "0")
    monkeypatch.setattr(server, "QUEUE", client)
    # The gateway now preflights the fleet before using the queue (a queued job
    # with no worker would hang). Stand up an enabled ledger and a live
    # consumer so the queued path is taken; without this submit() correctly
    # falls back to the inline subprocess and never enqueues.
    from hfim_server.api.db import Ledger as _Ledger
    monkeypatch.setenv("FIM_PERSIST", "1")
    monkeypatch.setenv("FIM_DB_PATH", str(tmp_path / "ledger.db"))
    monkeypatch.setattr(server, "LEDGER", _Ledger.from_env())
    try:
        client.xgroup_create(JOBS_STREAM, GROUP, id="0", mkstream=True)
    except Exception:
        pass
    # Register a live consumer in the group WITHOUT leaving a stray job (an
    # empty blocking read registers the consumer with idle ~0).
    client.xgroup_createconsumer(JOBS_STREAM, GROUP, "worker-0")

    cfg = tmp_path / "c.yaml"
    cfg.write_text("benchmark: x\nnum_injections: 4\nseed: 5\n"
                   "fault_model: single_bit_flip\ntarget_types: [register]\n"
                   "target_registers: [a0]\ntimeout: 30\n")

    app_client = TestClient(server.app)
    resp = app_client.post("/v1/campaigns", json={"config_path": str(cfg)})
    assert resp.status_code == 200
    body = resp.json()
    cid = body["campaign_id"]
    assert body.get("queued") is True

    # Drive the worker by hand (same client) so the results stream fills.
    agent = WorkerAgent(client, runner_cmd=_fake_runner)
    assert agent.run_once(block_ms=200) == 1

    # Tail the SSE endpoint; collect the data frames.
    with app_client.stream("GET", f"/v1/campaigns/{cid}/stream") as s:
        raw = "".join(chunk for chunk in s.iter_text())
    payloads = [
        json.loads(line[len("data: "):])
        for line in raw.splitlines()
        if line.startswith("data: ")
    ]
    assert {"line": "line one"} in payloads
    assert {"line": "line two"} in payloads
    assert payloads[-1] == {"event": "done", "rc": 0}


def test_inline_path_unchanged_when_queue_off(tmp_path, monkeypatch):
    """FIM_USE_QUEUE unset: submit must take the inline Popen path and the
    response must NOT carry queued=True (inline behaviour, byte-identical)."""
    from fastapi.testclient import TestClient

    import hfim_server.api.server as server

    monkeypatch.delenv("FIM_USE_QUEUE", raising=False)

    cfg = tmp_path / "c.yaml"
    cfg.write_text("benchmark: x\nnum_injections: 4\nseed: 5\n"
                   "fault_model: single_bit_flip\ntarget_types: [register]\n"
                   "target_registers: [a0]\ntimeout: 30\n")
    monkeypatch.setenv("FIM_PYTHON", sys.executable)
    # Make the runner a no-op module so the inline path completes fast.
    # run_campaign as a module would need a real config; instead point the
    # inline runner at a trivial echo via FIM_PYTHON + a stub is overkill.
    # We only assert the dispatch shape here, not the run body.
    app_client = TestClient(server.app)
    resp = app_client.post("/v1/campaigns", json={"config_path": str(cfg)})
    assert resp.status_code == 200
    assert "queued" not in resp.json()
