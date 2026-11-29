# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Per-student redis ACL users and per-campaign snapshot cleanup.

The ACL half checks that the redis client picks the right user and password,
and that the rules in hfim_server.redis_acl cover every command the worker,
the expander and the gateway issue: the whole cycle runs as a restricted
fakeredis ACL user and every command it sends is recorded and checked
against the rules. The cleanup half checks that frozen inputs go away once a
campaign is terminal, that a job redelivered afterwards neither crashes nor
re-runs, and the retention sweep. All offline.
"""
import asyncio
import json
import os
import sys
import threading
import time

import pytest

fakeredis = pytest.importorskip("fakeredis")

import hfim_server.worker.agent as agent_mod  # noqa: E402
from hfim_server import redis_acl  # noqa: E402
from hfim_server.api import expander  # noqa: E402
from hfim_server.api.db import Ledger  # noqa: E402
from hfim_server.jobsig import sign  # noqa: E402
from hfim_server.worker.agent import WorkerAgent, _b  # noqa: E402


@pytest.fixture(autouse=True)
def _work_root(tmp_path, monkeypatch):
    monkeypatch.setenv("FIM_WORK_ROOT", str(tmp_path / "work"))


@pytest.fixture
def cred_env(tmp_path, monkeypatch):
    """Isolate credential lookup from the host's /etc/hfim."""
    for var in ("FIM_REDIS_PASSWORD", "FIM_REDIS_PASSWORD_FILE",
                "FIM_REDIS_USERNAME"):
        monkeypatch.delenv(var, raising=False)
    acl_dir = tmp_path / "etc-fim"
    acl_dir.mkdir()
    shared = acl_dir / "redis.pass"
    shared.write_text("shared-secret\n")
    monkeypatch.setenv("FIM_REDIS_ACL_DIR", str(acl_dir))
    monkeypatch.setattr(agent_mod, "DEFAULT_REDIS_PASSWORD_FILE", str(shared))
    monkeypatch.setenv("FIM_QUEUE_NS", "alice")
    return acl_dir


# ---- client credentials -----------------------------------------------------

def test_per_user_password_file_is_the_default_when_present(cred_env):
    (cred_env / "alice.redis").write_text("alice-secret\n")
    assert agent_mod.redis_credentials_from_env() == ("fim-alice", "alice-secret")


def test_falls_back_to_shared_password_without_per_user_file(cred_env):
    # An un-migrated deployment: no per-student file, default user.
    assert agent_mod.redis_credentials_from_env() == (None, "shared-secret")


def test_explicit_password_file_and_username(cred_env, monkeypatch):
    per_user = cred_env / "alice.redis"
    per_user.write_text("alice-secret\n")
    # The env file names the per-student file: its user is implied.
    monkeypatch.setenv("FIM_REDIS_PASSWORD_FILE", str(per_user))
    assert agent_mod.redis_credentials_from_env() == ("fim-alice", "alice-secret")
    # An old env file naming the shared file keeps the default user, even
    # when a per-student file exists.
    monkeypatch.setenv("FIM_REDIS_PASSWORD_FILE", str(cred_env / "redis.pass"))
    assert agent_mod.redis_credentials_from_env() == (None, "shared-secret")
    monkeypatch.setenv("FIM_REDIS_USERNAME", "custom")
    assert agent_mod.redis_credentials_from_env() == ("custom", "shared-secret")


def test_redis_from_env_passes_username_and_password(cred_env, monkeypatch):
    (cred_env / "alice.redis").write_text("alice-secret\n")
    import redis

    seen = {}

    def _from_url(url, **kw):
        seen.update(kw, url=url)
        return object()

    monkeypatch.setattr(redis.Redis, "from_url", staticmethod(_from_url))
    agent_mod.redis_from_env()
    assert seen["username"] == "fim-alice"
    assert seen["password"] == "alice-secret"
    assert seen["socket_timeout"] is None


def test_no_username_without_password(cred_env, monkeypatch):
    monkeypatch.setattr(agent_mod, "DEFAULT_REDIS_PASSWORD_FILE",
                        str(cred_env / "missing"))
    import redis

    seen = {}
    monkeypatch.setattr(redis.Redis, "from_url",
                        staticmethod(lambda url, **kw: seen.update(kw)))
    agent_mod.redis_from_env()
    assert "password" not in seen and "username" not in seen


# ---- ACL rules --------------------------------------------------------------

# Redis container commands whose ACL rules name a subcommand (cmd|sub).
_CONTAINERS = {"client", "xgroup", "xinfo", "config", "acl", "object",
               "memory", "command", "cluster", "function", "script",
               "module", "latency", "pubsub", "slowlog"}


def _acl_name(fields) -> str:
    cmd = _b(fields[0]).lower()
    if cmd in _CONTAINERS and len(fields) > 1:
        return f"{cmd}|{_b(fields[1]).lower()}"
    return cmd


def _allowed(name: str) -> bool:
    return name in redis_acl.ACL_COMMANDS or (
        name.split("|")[0] in redis_acl.ACL_COMMANDS)


def _fakeredis_rules(ns: str, password: str) -> list:
    # fakeredis matches ACL rules on the top-level command only, so hand it
    # the parent of every cmd|sub rule. The exact subcommands are checked
    # against the recorded commands instead.
    return [r.split("|")[0] if r.startswith("+") else r
            for r in redis_acl.acl_rules(ns, password)]


@pytest.fixture
def acl_server(monkeypatch):
    from fakeredis.model import _acl

    srv = fakeredis.FakeServer()
    admin = fakeredis.FakeStrictRedis(server=srv)
    admin.execute_command("ACL", "SETUSER", redis_acl.acl_username("alice"),
                          *_fakeredis_rules("alice", "pw"))
    issued = []
    orig = _acl.AccessControlList.validate_command

    def _record(self, username, client_info, fields):
        if username == b"fim-alice" and fields:
            issued.append(_acl_name(fields))
        return orig(self, username, client_info, fields)

    monkeypatch.setattr(_acl.AccessControlList, "validate_command", _record)
    jobs, results, group = agent_mod.queue_names("alice")
    monkeypatch.setattr(agent_mod, "JOBS_STREAM", jobs)
    monkeypatch.setattr(agent_mod, "RESULTS_STREAM", results)
    monkeypatch.setattr(agent_mod, "GROUP", group)
    monkeypatch.setattr(expander, "JOBS_STREAM", jobs)
    user = fakeredis.FakeStrictRedis(server=srv, username="fim-alice",
                                     password="pw")
    return srv, admin, user, issued


def _index_runner(out):
    def _runner(config_path, inject_index, campaign_id=None):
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
            "'bit_position':1,'instruction_count':10,'outcome':'masked',"
            "'execution_time':'0.1'});f.close();"
            f"print('Results: '+{str(csv_path)!r})"
        )
        return [sys.executable, "-c", code]
    return _runner


def test_acl_rules_cover_every_command_the_code_issues(
        acl_server, tmp_path, monkeypatch):
    import hfim_server.api.server as server

    _srv, _admin, user, issued = acl_server
    ledger = Ledger.open(":memory:")
    cfg = tmp_path / "c.yaml"
    cfg.write_text(f"benchmark: x\noutput_dir: {tmp_path / 'results'}\n")

    # Whole-campaign job whose first worker died holding it: the respawned
    # worker re-reads its own pending entry (XREADGROUP 0), checks the
    # delivery count (XPENDING), heartbeats while it runs (XCLAIM), streams
    # results (XADD), acks (XACK) and scans for abandoned work (XAUTOCLAIM).
    monkeypatch.setattr(agent_mod, "_HEARTBEAT_S", 0)
    ledger.record_submit("s3", "u", "cfg", submitted=0)
    WorkerAgent(user, worker_index=0)                 # XGROUP CREATE MKSTREAM
    WorkerAgent.enqueue(user, "s3", str(cfg))
    user.xreadgroup(agent_mod.GROUP, "worker-0",
                    {agent_mod.JOBS_STREAM: ">"}, count=1)
    slow = [sys.executable, "-c", "import time; time.sleep(1.2); print('ran')"]
    reborn = WorkerAgent(user, worker_index=0, ledger=ledger,
                         runner_cmd=lambda *a: slow, reclaim_idle_ms=0)
    assert reborn.run_once(block_ms=50) == 1
    assert ledger.get_campaign("s3", "u")["status"] == "done"

    # Parallel campaign: pipelined MULTI/XADD/EXEC enqueue, then a fresh read.
    ledger.record_submit("p1", "u", "cfg", submitted=1)
    out = tmp_path / "results" / "p1"
    (out / "injections").mkdir(parents=True)
    assert expander.enqueue_batch(
        user, expander.expand("p1", 1, str(cfg), user="u")) == 1
    worker = WorkerAgent(user, worker_index=1, ledger=ledger,
                         runner_cmd=_index_runner(out))
    assert worker.run_once(block_ms=50) == 1
    assert ledger.get_campaign("p1", "u")["status"] == "done"
    assert worker.run_once(block_ms=50) == 0

    # Gateway: preflight (PING, XINFO CONSUMERS) and the SSE tail (XREAD).
    monkeypatch.setattr(server, "QUEUE", user)
    monkeypatch.setattr(server, "LEDGER", ledger)
    assert server._parallel_preconditions_met() == (True, "")
    # /healthz: live workers (XINFO CONSUMERS), queued and running (XINFO GROUPS).
    assert "queue_error" not in server._queue_state()

    async def _tail():
        frames = []
        async for chunk in server._stream_results("s3"):
            frames.append(json.loads(chunk[len("data: "):]))
        return frames

    frames = asyncio.run(_tail())
    assert frames[-1]["event"] == "done"

    names = set(issued) - {"auth", "hello"}
    denied = sorted(n for n in names if not _allowed(n))
    assert not denied, f"commands the ACL does not grant: {denied}"
    # And no grant is dead weight: everything listed was actually used.
    # DISCARD only goes out when a MULTI is abandoned; client|setinfo only
    # from redis-py versions that send it on connect.
    unused = set(redis_acl.ACL_COMMANDS) - names - {"discard", "client|setinfo"}
    assert not unused, f"ACL grants commands the code never issues: {unused}"


def test_acl_user_cannot_touch_another_students_streams(acl_server):
    _srv, admin, user, _issued = acl_server
    bob_jobs, bob_results, bob_group = agent_mod.queue_names("bob")
    admin.xgroup_create(bob_jobs, bob_group, id="0", mkstream=True)
    msg = admin.xadd(bob_jobs, {"job": "{}"})
    admin.xadd(bob_results, {"job_id": "c", "result": "{}"})
    from redis.exceptions import NoPermissionError

    with pytest.raises(NoPermissionError):
        user.xadd(bob_results, {"job_id": "c", "result": "{}"})
    with pytest.raises(NoPermissionError):
        user.xack(bob_jobs, bob_group, msg)
    with pytest.raises(NoPermissionError):
        user.xrange(bob_results)
    # Not even its own streams can be deleted or trimmed wholesale.
    own_jobs = agent_mod.queue_names("alice")[0]
    user.xadd(own_jobs, {"job": "{}"})
    with pytest.raises(NoPermissionError):
        user.xdel(own_jobs, "0-1")
    with pytest.raises(NoPermissionError):
        user.delete(own_jobs)
    with pytest.raises(NoPermissionError):
        user.keys("*")


def test_acl_rules_shape_and_cli(tmp_path, capsys):
    rules = redis_acl.acl_rules("alice", "pw")
    assert rules[0] == "reset"
    assert "~campaign_jobs:alice" in rules and "~results:alice" in rules
    assert not any(r.startswith("~") and "alice" not in r for r in rules)
    for bad in ("a*", "a b", "", "x?", "[a]", "../x"):
        with pytest.raises(ValueError):
            redis_acl.acl_rules(bad, "pw")

    pw = tmp_path / "alice.redis"
    pw.write_text("s3cret-value\n")
    assert redis_acl.main(["setuser", "alice", str(pw)]) == 0
    line = capsys.readouterr().out.strip()
    assert line.startswith("ACL SETUSER fim-alice reset on #")
    assert "s3cret-value" not in line
    assert redis_acl.main(["deluser", "alice"]) == 0
    assert capsys.readouterr().out.strip() == "ACL DELUSER fim-alice"


# ---- snapshot cleanup -------------------------------------------------------

def _campaign_dir(tmp_path, cid):
    cdir = tmp_path / "work" / "campaigns" / cid
    (cdir / "inputs" / "golden").mkdir(parents=True)
    (cdir / "inputs" / "golden" / "snapshot.qcow2").write_bytes(b"q" * 64)
    (cdir / "campaign.yaml").write_text("benchmark: x\n")
    return cdir


def _frames(client, cid):
    out = []
    for _s, entries in client.xread({agent_mod.RESULTS_STREAM: "0"},
                                    count=10000) or []:
        for _id, fields in entries:
            if _b(fields.get(b"job_id")) == cid:
                out.append(json.loads(_b(fields.get(b"result"))))
    return out


def _never_runs(*a):
    raise AssertionError("job for a finished campaign was run again")


def test_parallel_campaign_drops_inputs_after_last_job(tmp_path):
    client = fakeredis.FakeStrictRedis()
    ledger = Ledger.open(":memory:")
    cdir = _campaign_dir(tmp_path, "par")
    cfg = cdir / "campaign.yaml"
    cfg.write_text(f"benchmark: x\noutput_dir: {tmp_path / 'results'}\n")
    out = tmp_path / "results" / "par"
    (out / "injections").mkdir(parents=True)
    ledger.record_submit("par", "u", "cfg", submitted=2)
    WorkerAgent(client, worker_index=9)
    for job in expander.expand("par", 2, str(cfg), user="u"):
        client.xadd(agent_mod.JOBS_STREAM,
                    {"job": json.dumps(sign(job.to_wire()))})

    agent = WorkerAgent(client, worker_index=0, ledger=ledger,
                        runner_cmd=_index_runner(out))
    assert agent.run_once(block_ms=50) == 1
    assert (cdir / "inputs").is_dir(), "removed while a job was still queued"
    assert agent.run_once(block_ms=50) == 1
    assert ledger.get_campaign("par", "u")["status"] == "done"
    assert not (cdir / "inputs").exists()
    assert cfg.is_file()

    # A copy of index 0 delivered after the finish: acked, never run.
    job = next(expander.expand("par", 1, str(cfg), user="u"))
    client.xadd(agent_mod.JOBS_STREAM, {"job": json.dumps(sign(job.to_wire()))})
    late = WorkerAgent(client, worker_index=1, ledger=ledger,
                       runner_cmd=_never_runs)
    assert late.run_once(block_ms=50) == 1
    assert client.xpending(agent_mod.JOBS_STREAM,
                           agent_mod.GROUP)["pending"] == 0
    assert ledger.get_campaign("par", "u")["status"] == "done"


def test_whole_campaign_job_drops_inputs_and_is_not_rerun(tmp_path):
    client = fakeredis.FakeStrictRedis()
    ledger = Ledger.open(":memory:")
    cdir = _campaign_dir(tmp_path, "whole")
    ledger.record_submit("whole", "u", "cfg", submitted=0)
    ok = [sys.executable, "-c", "print('ran')"]
    agent = WorkerAgent(client, ledger=ledger, runner_cmd=lambda *a: ok)
    WorkerAgent.enqueue(client, "whole", str(cdir / "campaign.yaml"))
    assert agent.run_once(block_ms=50) == 1
    assert ledger.get_campaign("whole", "u")["status"] == "done"
    assert not (cdir / "inputs").exists()

    # Redelivered after the finish (the worker died before XACK): not re-run
    # against the missing inputs, the verdict stays, the done frame is re-sent.
    WorkerAgent.enqueue(client, "whole", str(cdir / "campaign.yaml"))
    again = WorkerAgent(client, worker_index=1, ledger=ledger,
                        runner_cmd=_never_runs)
    assert again.run_once(block_ms=50) == 1
    assert ledger.get_campaign("whole", "u")["status"] == "done"
    dones = [f for f in _frames(client, "whole") if f.get("event") == "done"]
    assert dones == [{"event": "done", "rc": 0}, {"event": "done", "rc": 0}]


def test_no_cleanup_without_a_ledger(tmp_path):
    client = fakeredis.FakeStrictRedis()
    cdir = _campaign_dir(tmp_path, "nolg")
    ok = [sys.executable, "-c", "print('ran')"]
    agent = WorkerAgent(client, ledger=Ledger.disabled(),
                        runner_cmd=lambda *a: ok)
    WorkerAgent.enqueue(client, "nolg", str(cdir / "campaign.yaml"))
    assert agent.run_once(block_ms=50) == 1
    assert (cdir / "inputs").is_dir()


def test_inline_campaign_drops_inputs_when_runner_exits(tmp_path, monkeypatch):
    import subprocess

    import hfim_server.api.server as server

    monkeypatch.setattr(server, "LEDGER", Ledger.disabled())
    cdir = _campaign_dir(tmp_path, "inl")
    proc = subprocess.Popen([sys.executable, "-c", "print('hi')"],
                            stdout=subprocess.PIPE, text=True)
    job = server._Job(proc=proc)
    server._drain(job, "inl")
    assert job.done and job.lines == ["hi"]
    assert not (cdir / "inputs").exists()


def test_retention_sweep(tmp_path, monkeypatch):
    from hfim_server.api import snapshot

    ledger = Ledger.open(":memory:")
    old = time.time() - 10 * 86400
    rows = {"old_done": "done", "old_failed": "failed",
            "old_running": "running", "new_done": "done"}
    for cid, status in rows.items():
        ledger.record_submit(cid, "u", "cfg", submitted=1)
        if status in ("done", "failed"):
            ledger.record_finish(cid, 0 if status == "done" else 1)
    for cid in list(rows) + ["old_unknown"]:
        cdir = _campaign_dir(tmp_path, cid)
        if cid != "new_done":
            os.utime(cdir, (old, old))

    assert snapshot.sweep_campaign_dirs(Ledger.disabled(), days=7) == []
    monkeypatch.setenv("FIM_SNAPSHOT_RETENTION_DAYS", "0")
    assert snapshot.sweep_campaign_dirs(ledger) == []
    monkeypatch.setenv("FIM_SNAPSHOT_RETENTION_DAYS", "7")
    assert sorted(snapshot.sweep_campaign_dirs(ledger)) == [
        "old_done", "old_failed"]
    left = sorted(os.listdir(tmp_path / "work" / "campaigns"))
    assert left == ["new_done", "old_running", "old_unknown"]


def test_remove_inputs_refuses_path_components(tmp_path):
    from hfim_server.api import snapshot

    victim = tmp_path / "work" / "inputs"
    victim.mkdir(parents=True)
    for bad in ("..", "../x", "a/b", ""):
        assert snapshot.remove_campaign_inputs(bad) is False
    assert victim.is_dir()


def test_submit_snapshots_off_the_event_loop(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import hfim_server.api.server as server

    monkeypatch.delenv("FIM_USE_QUEUE", raising=False)
    monkeypatch.setattr(server, "LEDGER", Ledger.disabled())
    threads = {}
    real_own = server._own_campaign_config

    def _own(cid, path):
        threads["copy"] = threading.get_ident()
        return real_own(cid, path)

    def _record(cid, req):
        threads["loop"] = threading.get_ident()

    monkeypatch.setattr(server, "_own_campaign_config", _own)
    monkeypatch.setattr(server, "_record_submit_if_enabled", _record)
    monkeypatch.setattr(server, "_runner_cmd",
                        lambda *a: [sys.executable, "-c", "print(1)"])
    monkeypatch.setattr(server, "_drain", lambda job, cid: job.proc.wait())
    cfg = tmp_path / "c.yaml"
    cfg.write_text(
        "benchmark: x\nnum_injections: 2\nseed: 5\n"
        "fault_model: single_bit_flip\ntarget_types: [register]\n"
        "target_registers: [a0]\ntimeout: 30\n")
    resp = TestClient(server.app).post("/v1/campaigns",
                                       json={"config_path": str(cfg)})
    assert resp.status_code == 200, resp.text
    assert threads["copy"] != threads["loop"]
