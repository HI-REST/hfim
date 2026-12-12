# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Tests for the robustness of the distribution layer.

Crashed-job recovery (own pending + XAUTOCLAIM + dedup), exception safety in
the worker, job timeout with process-group kill, partial-campaign detection,
results-stream trimming, enqueue failure handling, faultlist_csv fan-out,
input snapshotting at submit, redis auth plumbing, and the TCP
server's input hardening. All against fakeredis; no server, no QEMU.
"""
import csv
import json
import os
import sys
import time

import pytest

fakeredis = pytest.importorskip("fakeredis")

import hfim_server.worker.agent as agent_mod  # noqa: E402
from hfim_server.api.db import Ledger  # noqa: E402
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


@pytest.fixture(autouse=True)
def _work_root(tmp_path, monkeypatch):
    monkeypatch.setenv("FIM_WORK_ROOT", str(tmp_path / "work"))


def _frames(client, cid):
    out = []
    for _s, entries in client.xread({RESULTS_STREAM: "0"}, count=10000) or []:
        for _id, fields in entries:
            if _b(fields.get(b"job_id")) == cid:
                out.append(json.loads(_b(fields.get(b"result"))))
    return out


def _ok_runner(config_path, *a):
    return [sys.executable, "-c", "print('ran')"]


def _index_runner(out, fail_indices=()):
    """Fake run_campaign --inject-index: writes the per-index CSV unless the
    index is in fail_indices (then exits 1 with no CSV)."""
    def _runner(config_path, inject_index, campaign_id=None):
        if inject_index in fail_indices:
            return [sys.executable, "-c", "import sys; sys.exit(1)"]
        idx_dir = out / "injections" / str(inject_index)
        csv_path = idx_dir / "injections.csv"
        code = (
            "import os,csv;"
            f"os.makedirs({str(idx_dir)!r},exist_ok=True);"
            f"f=open({str(csv_path)!r},'w',newline='');"
            "w=csv.DictWriter(f,fieldnames=['injection_id','target_name',"
            "'bit_position','instruction_count','outcome','execution_time']);"
            "w.writeheader();"
            f"w.writerow({{'injection_id':{inject_index}+1,'target_name':'a0',"
            f"'bit_position':1,'instruction_count':10,'outcome':'masked',"
            "'execution_time':'0.1'});f.close();"
            f"print('Results: '+{str(csv_path)!r})"
        )
        return [sys.executable, "-c", code]
    return _runner


def _enqueue_parallel(client, cid, n, cfg):
    from hfim_server.api import expander
    for job in expander.expand(cid, n, str(cfg), user="u"):
        client.xadd(JOBS_STREAM, {"job": json.dumps(sign(job.to_wire()))})


# ---- 1. crashed-job recovery -----------------------------------------------

def test_respawned_worker_reruns_its_own_pending_job(client, tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text("benchmark: x\n")
    WorkerAgent(client, worker_index=0)
    WorkerAgent.enqueue(client, "cidA", str(cfg))
    # The first incarnation reads the job and dies before XACK.
    client.xreadgroup(GROUP, "worker-0", {JOBS_STREAM: ">"}, count=1)
    assert client.xpending(JOBS_STREAM, GROUP)["pending"] == 1

    reborn = WorkerAgent(client, worker_index=0, runner_cmd=_ok_runner)
    assert reborn.run_once(block_ms=50) == 1
    assert client.xpending(JOBS_STREAM, GROUP)["pending"] == 0
    assert _frames(client, "cidA")[-1] == {"event": "done", "rc": 0}


def test_live_worker_reclaims_job_abandoned_by_dead_consumer(client, tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text("benchmark: x\n")
    WorkerAgent(client, worker_index=0)
    WorkerAgent.enqueue(client, "cidB", str(cfg))
    client.xreadgroup(GROUP, "worker-9", {JOBS_STREAM: ">"}, count=1)

    rescuer = WorkerAgent(client, worker_index=1, runner_cmd=_ok_runner,
                          reclaim_idle_ms=0)
    assert rescuer.run_once(block_ms=50) == 1
    assert client.xpending(JOBS_STREAM, GROUP)["pending"] == 0
    assert _frames(client, "cidB")[-1]["event"] == "done"


def test_default_reclaim_threshold_does_not_steal_fresh_pending(client, tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text("benchmark: x\n")
    WorkerAgent(client, worker_index=0)
    WorkerAgent.enqueue(client, "cidC", str(cfg))
    client.xreadgroup(GROUP, "worker-9", {JOBS_STREAM: ">"}, count=1)
    other = WorkerAgent(client, worker_index=1, runner_cmd=_ok_runner)
    assert other.run_once(block_ms=50) == 0
    assert client.xpending(JOBS_STREAM, GROUP)["pending"] == 1


def test_redelivered_parallel_job_already_recorded_is_not_counted_twice(
        client, tmp_path):
    ledger = Ledger.open(":memory:")
    ledger.record_submit("cidD", "u", "cfg", submitted=2)
    out = tmp_path / "results" / "cidD"
    cfg = tmp_path / "c.yaml"
    cfg.write_text(f"benchmark: x\noutput_dir: {tmp_path / 'results'}\n")
    (out / "injections").mkdir(parents=True)
    WorkerAgent(client, worker_index=9)  # creates the group
    _enqueue_parallel(client, "cidD", 2, cfg)
    # Index 0's run row is durable, but its worker died before XACK.
    ledger.record_run_and_check_complete(
        job_id="cidD-00000000", campaign_id="cidD", outcome="masked")
    client.xreadgroup(GROUP, "worker-9", {JOBS_STREAM: ">"}, count=1)

    def _must_not_run_index0(config_path, inject_index, campaign_id=None):
        assert inject_index != 0, "recorded job was re-run"
        return _index_runner(out)(config_path, inject_index, campaign_id)

    agent = WorkerAgent(client, worker_index=1, ledger=ledger,
                        runner_cmd=_must_not_run_index0, reclaim_idle_ms=0)
    for _ in range(3):
        agent.run_once(block_ms=50)
    assert client.xpending(JOBS_STREAM, GROUP)["pending"] == 0
    assert len(ledger.list_runs("cidD", "u")) == 2
    assert ledger.get_campaign("cidD", "u")["status"] == "done"


def test_worker_exception_records_infra_failure_then_acks(client, tmp_path):
    ledger = Ledger.open(":memory:")
    ledger.record_submit("cidE", "u", "cfg", submitted=1)
    cfg = tmp_path / "c.yaml"
    cfg.write_text(f"benchmark: x\noutput_dir: {tmp_path / 'results'}\n")
    (tmp_path / "results" / "cidE" / "injections").mkdir(parents=True)
    _enqueue_parallel(client, "cidE", 1, cfg)

    def _boom(*a):
        raise RuntimeError("runner exploded")

    agent = WorkerAgent(client, ledger=ledger, runner_cmd=_boom)
    assert agent.run_once(block_ms=50) == 1
    runs = ledger.list_runs("cidE", "u")
    assert [r["outcome"] for r in runs] == ["infrastructure_failure"]
    assert client.xpending(JOBS_STREAM, GROUP)["pending"] == 0
    assert any("infrastructure failure" in f.get("line", "")
               for f in _frames(client, "cidE"))


def test_unrecordable_outcome_stays_pending(client, tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text("benchmark: x\n")

    class _BrokenLedger:
        def record_finish(self, *a, **k):
            raise RuntimeError("database is locked")

    agent = WorkerAgent(client, ledger=_BrokenLedger(), runner_cmd=_ok_runner)
    WorkerAgent.enqueue(client, "cidF", str(cfg))
    agent.run_once(block_ms=50)  # must not raise
    assert client.xpending(JOBS_STREAM, GROUP)["pending"] == 1


def test_consumer_alive_rejects_stale_pending():
    import hfim_server.api.server as server
    import hfim_server.tcp.fim_server as srv

    stale = agent_mod.RECLAIM_IDLE_MS + 1
    for fn in (server._consumer_alive, srv._consumer_alive):
        assert fn({"pending": 0, "idle": 10}) is True
        assert fn({"pending": 1, "idle": 120000}) is True   # busy, healthy
        assert fn({"pending": 1, "idle": stale}) is False   # dead with a job
        assert fn({"pending": 0, "idle": 120000}) is False


# ---- 2. job timeout + process-group cleanup ----------------------------------

@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_job_timeout_kills_whole_process_tree(client, tmp_path):
    cfg = tmp_path / "c.yaml"
    cfg.write_text("benchmark: x\n")
    pidfile = tmp_path / "grandchild.pid"

    def _hang(config_path, inject_index, campaign_id=None):
        code = (
            "import subprocess,sys,time;"
            "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']);"
            f"open({str(pidfile)!r},'w').write(str(p.pid));"
            "print('started',flush=True);time.sleep(60)"
        )
        return [sys.executable, "-c", code]

    agent = WorkerAgent(client, runner_cmd=_hang, job_timeout_s=1)
    job = {"campaign_id": "cidT", "config_path": str(cfg),
           "injection_index": 0}
    t0 = time.monotonic()
    rc = agent._run_job(job)
    assert rc == 124
    assert time.monotonic() - t0 < 20
    gpid = int(pidfile.read_text())
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            os.kill(gpid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail("grandchild survived the job timeout")
    assert not os.path.exists(agent_mod.pgid_file(0))


# ---- 3. partial campaign detection ------------------------------------------

def test_failed_closing_job_still_consolidates_as_partial(client, tmp_path):
    ledger = Ledger.open(":memory:")
    ledger.record_submit("cidP", "u", "cfg", submitted=3)
    out = tmp_path / "results" / "cidP"
    (out / "injections").mkdir(parents=True)
    cfg = tmp_path / "c.yaml"
    cfg.write_text("benchmark: x\nseed: 5\nnum_injections: 3\nfault_model: single_bit_flip\n"
                   "target_types: [register]\ntarget_registers: [a0]\ntimeout: 30\n"
                   f"output_dir: {tmp_path / 'results'}\n")
    _enqueue_parallel(client, "cidP", 3, cfg)
    # Index 2 is the last job to run and it produces no CSV.
    agent = WorkerAgent(client, ledger=ledger,
                        runner_cmd=_index_runner(out, fail_indices={2}))
    for _ in range(3):
        agent.run_once(block_ms=50)

    camp = ledger.get_campaign("cidP", "u")
    assert camp["status"] == "done"
    assert camp["completed"] == 2 and camp["submitted"] == 3
    done = [f for f in _frames(client, "cidP") if f.get("event") == "done"]
    assert done == [{"event": "done", "rc": 0, "partial": True,
                     "completed": 2, "submitted": 3}]
    assert (out / "injections.csv").is_file()


# ---- 8. results stream trimming ---------------------------------------------

def test_results_stream_is_capped(client, monkeypatch):
    monkeypatch.setattr(agent_mod, "RESULTS_MAXLEN", 50)
    for i in range(500):
        agent_mod.publish_result(client, {"job_id": "x", "result": "{}"})
    assert client.xlen(RESULTS_STREAM) < 500


# ---- 4. enqueue failure + faultlist fan-out + snapshots (gateway) -----------

def _prime(server, client, tmp_path, monkeypatch):
    monkeypatch.setenv("FIM_USE_QUEUE", "1")
    monkeypatch.setenv("FIM_PARALLEL", "1")
    monkeypatch.setenv("FIM_PERSIST", "1")
    monkeypatch.setenv("FIM_DB_PATH", str(tmp_path / "ledger.db"))
    monkeypatch.setattr(server, "LEDGER", Ledger.from_env())
    monkeypatch.setattr(server, "QUEUE", client)
    try:
        client.xgroup_create(JOBS_STREAM, GROUP, id="0", mkstream=True)
    except Exception:
        pass
    client.xgroup_createconsumer(JOBS_STREAM, GROUP, "worker-0")


def _cfg(tmp_path, extra=""):
    cfg = tmp_path / "c.yaml"
    cfg.write_text(
        "benchmark: x\nnum_injections: 20\nseed: 5\n"
        "fault_model: single_bit_flip\ntarget_types: [register]\n"
        "target_registers: [a0]\ntimeout: 30\n"
        f"output_dir: {tmp_path / 'results'}\n" + extra)
    return cfg


def test_enqueue_batch_reports_partial_progress():
    from hfim_server.api import expander

    class _Pipe:
        def __init__(self, calls):
            self.calls = calls

        def xadd(self, *a, **k):
            pass

        def execute(self):
            self.calls.append(1)
            if len(self.calls) == 2:
                raise ConnectionError("redis went away")

    class _Client:
        def __init__(self):
            self.calls = []

        def pipeline(self):
            return _Pipe(self.calls)

    jobs = expander.expand("c", 25, "/x.yaml")
    with pytest.raises(expander.EnqueueError) as exc:
        expander.enqueue_batch(_Client(), jobs, batch_size=10)
    assert exc.value.enqueued == 10


def test_gateway_fails_campaign_when_enqueue_breaks(client, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import hfim_server.api.server as server
    from hfim_server.api import expander

    _prime(server, client, tmp_path, monkeypatch)

    def _broken(_client, jobs, batch_size=1000):
        raise expander.EnqueueError(3) from ConnectionError("gone")

    monkeypatch.setattr(expander, "enqueue_batch", _broken)
    resp = TestClient(server.app).post(
        "/v1/campaigns", json={"config_path": str(_cfg(tmp_path)), "user": "u"})
    assert resp.status_code == 503
    body = resp.json()
    assert body["failed"] is True and body["campaign_id"]
    assert server.LEDGER.get_campaign(body["campaign_id"], "u")["status"] == "failed"


def test_gateway_fans_out_on_faultlist_rows(client, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import hfim_server.api.server as server

    _prime(server, client, tmp_path, monkeypatch)
    fl = tmp_path / "faults.csv"
    fl.write_text("index,icount,target\n" + "".join(
        f"{i},{100 + i},a0\n" for i in range(7)) + "\n")
    app = TestClient(server.app)
    resp = app.post("/v1/campaigns", json={
        "config_path": str(_cfg(tmp_path, f"faultlist_csv: {fl}\n"))})
    assert resp.status_code == 200, resp.text
    assert resp.json()["expanded"] == 7
    # An explicit smaller -n caps the replay.
    resp = app.post("/v1/campaigns", json={
        "config_path": str(_cfg(tmp_path, f"faultlist_csv: {fl}\n")),
        "max_injections": 3})
    assert resp.json()["expanded"] == 3


def test_gateway_snapshots_elf_golden_faultlist(client, tmp_path, monkeypatch):
    import yaml
    from fastapi.testclient import TestClient

    import hfim_server.api.server as server

    _prime(server, client, tmp_path, monkeypatch)
    bench = tmp_path / "ws" / "benchmarks" / "mm"
    (bench / "build").mkdir(parents=True)
    (bench / "main.c").write_text("int main(){}")
    (bench / "feeder.py").write_text("print(1)")
    elf = bench / "build" / "mm_riscv64.elf"
    elf.write_bytes(b"\x7fELF-v1")
    golden = tmp_path / "ws" / "golden" / "mm_riscv64_qemu"
    golden.mkdir(parents=True)
    (golden / "trace.json").write_text('{"v": 1}')
    fl = tmp_path / "ws" / "faults.csv"
    fl.write_text("index\n0\n1\n")
    cfg = _cfg(tmp_path, f"elf_path: {elf}\ngolden_dir: {golden}\n"
                         f"faultlist_csv: {fl}\n")

    resp = TestClient(server.app).post(
        "/v1/campaigns", json={"config_path": str(cfg)})
    assert resp.status_code == 200, resp.text
    cid = resp.json()["campaign_id"]
    cdir = tmp_path / "work" / "campaigns" / cid
    owned = yaml.safe_load((cdir / "campaign.yaml").read_text())
    for key in ("elf_path", "golden_dir", "faultlist_csv"):
        assert owned[key].startswith(str(cdir / "inputs")), key
    # Core derives benchmark_dir from the ELF's grandparent: keep that shape
    # and carry the benchmark files the feeder/lifecycle need.
    snap_elf = cdir / "inputs" / "mm" / "build" / "mm_riscv64.elf"
    assert owned["elf_path"] == str(snap_elf)
    assert (cdir / "inputs" / "mm" / "feeder.py").is_file()
    assert os.path.basename(owned["golden_dir"]) == "mm_riscv64_qemu"

    # A rebuild + golden regen after submit does not reach this campaign.
    elf.write_bytes(b"\x7fELF-v2")
    (golden / "trace.json").write_text('{"v": 2}')
    assert snap_elf.read_bytes() == b"\x7fELF-v1"
    assert json.loads((cdir / "inputs" / "golden" / "mm_riscv64_qemu"
                       / "trace.json").read_text()) == {"v": 1}


def test_faultlist_rowcount_ignores_header_and_blanks(tmp_path):
    import hfim_server.api.server as server

    p = tmp_path / "f.csv"
    p.write_text("a,b\n1,2\n\n3,4\n,\n")
    assert server._faultlist_rowcount(str(p)) == 2
    assert server._faultlist_rowcount(str(tmp_path / "missing.csv")) is None


# ---- 7. redis auth plumbing -------------------------------------------------

def test_redis_client_reads_password_file(tmp_path, monkeypatch):
    pw = tmp_path / "redis.pass"
    pw.write_text("s3cret\n")
    monkeypatch.delenv("FIM_REDIS_PASSWORD", raising=False)
    monkeypatch.setenv("FIM_REDIS_PASSWORD_FILE", str(pw))
    assert agent_mod.redis_password_from_env() == "s3cret"

    import redis
    seen = {}

    def _from_url(url, **kw):
        seen.update(kw, url=url)
        return object()

    monkeypatch.setattr(redis.Redis, "from_url", staticmethod(_from_url))
    agent_mod.redis_from_env()
    assert seen["password"] == "s3cret"
    assert seen["socket_timeout"] is None


def test_redis_password_env_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("FIM_REDIS_PASSWORD", "fromenv")
    monkeypatch.setenv("FIM_REDIS_PASSWORD_FILE", str(tmp_path / "nope"))
    assert agent_mod.redis_password_from_env() == "fromenv"


# ---- 12. TCP server hardening ----------------------------------------

def test_tcp_rejects_path_names():
    import hfim_server.tcp.fim_server as srv

    for bad in ("../etc/passwd", "a/b.yaml", "..", "", ".hidden", "a\\b"):
        assert srv._safe_name(bad) is False, bad
    assert srv._safe_name("mmult.yaml") is True
    assert srv.get_result_detail("../../etc") == {}


def test_tcp_binds_loopback_by_default():
    import hfim_server.tcp.fim_server as srv

    if "FIM_TCP_HOST" not in os.environ:
        assert srv.HOST == "127.0.0.1"


def test_tcp_custom_config_is_not_injectable(tmp_path, monkeypatch):
    import yaml

    import hfim_server.tcp.fim_server as srv

    (tmp_path / "fim" / "configs").mkdir(parents=True)
    monkeypatch.setattr(srv, "FIM_ROOT", tmp_path)
    path = srv._write_custom_config({
        "elf": "/x/evil.elf",
        "target_type": "register",
        "target_registers": ['a0]\ninjected_key: 1\n#'],
        "checkpoint": 'main"\nother_key: 2',
    })
    cfg = yaml.safe_load(open(path))
    assert "injected_key" not in cfg and "other_key" not in cfg
    assert cfg["target_registers"] == ['a0]\ninjected_key: 1\n#']
    with pytest.raises(ValueError):
        srv._write_custom_config({"elf": "", "seed": "1; rm -rf /"})


def test_unsigned_job_is_dropped_not_run(tmp_path, monkeypatch):
    # Another student holding the shared redis password can XADD to this
    # user's stream; without this user's key the job must never run.
    import fakeredis
    from hfim_server.worker import agent as agent_mod
    monkeypatch.setenv("FIM_JOB_KEY_FILE", str(tmp_path / "job.key"))
    client = fakeredis.FakeStrictRedis()
    ran = []
    w = agent_mod.WorkerAgent(client, runner_cmd=lambda *a: ran.append(a) or ["true"])
    forged = {"campaign_id": "c1", "config_path": "/tmp/evil.yaml",
              "env": {"LD_PRELOAD": "/tmp/x.so"}, "user": "victim"}
    client.xadd(agent_mod.JOBS_STREAM, {"job": json.dumps(forged)})
    w.run_once(block_ms=10)
    assert ran == []
    assert client.xpending(agent_mod.JOBS_STREAM, agent_mod.GROUP)["pending"] == 0


def test_gateway_runs_a_sampled_campaign_as_one_job(client, tmp_path, monkeypatch):
    """A campaign with `sampling:` stops on a contiguous prefix of its own
    outcomes, which only one runner sees: the gateway must not fan its cap
    out into one job per injection (decision matrix row M11)."""
    from fastapi.testclient import TestClient

    import hfim_server.api.server as server

    _prime(server, client, tmp_path, monkeypatch)
    app = TestClient(server.app)
    plain = app.post("/v1/campaigns", json={"config_path": str(_cfg(tmp_path))})
    assert plain.json()["expanded"] == 20
    sampled = app.post("/v1/campaigns", json={"config_path": str(_cfg(
        tmp_path, "sampling: {margin: 0.05, min_injections: 10, batch: 5}\n"))})
    assert sampled.status_code == 200, sampled.text
    body = sampled.json()
    assert "expanded" not in body and not body.get("parallel")


@pytest.mark.parametrize("backend", ["hardware", "gem5"])
def test_gateway_runs_a_campaign_granularity_backend_as_one_job(
        client, tmp_path, monkeypatch, backend):
    """A backend whose core has no --inject-index path is never fanned out:
    each per-injection job would be refused by run_campaign."""
    from fastapi.testclient import TestClient

    import hfim_server.api.server as server

    _prime(server, client, tmp_path, monkeypatch)
    app = TestClient(server.app)
    resp = app.post("/v1/campaigns", json={"config_path": str(_cfg(
        tmp_path, f"simulator_backend: {backend}\n"))})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "expanded" not in body and not body.get("parallel")
