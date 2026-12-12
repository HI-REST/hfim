# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Server API v1, offline: the endpoints, the idempotency rules, events
with ids, the Concurrency Cap and cancel, with a fake Redis, a scripted
`hfim prepare` and a scripted campaign runner. The live proof (real hfim,
QEMU, the docker Server Form, the Public Endpoint) is tests/remote/loopback
of this repo."""
import json
import os
import sys
import textwrap
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
import fakeredis  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from fim.core.artifacts.hashing import hash_bytes  # noqa: E402
from fim.core.artifacts.records import canonical_json  # noqa: E402

RUNNER = textwrap.dedent('''
    import os, sys, time
    cfg = sys.argv[1]
    i = int(sys.argv[sys.argv.index("--inject-index") + 1])
    cid = sys.argv[sys.argv.index("--campaign-id") + 1]
    time.sleep(float(os.environ.get("FAKE_SLEEP", "0")))
    d = os.path.join("results", cid, "injections", "%04d" % (i + 1))
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "injections.csv"), "w") as fh:
        fh.write("injection_id,outcome\\n%d,masked\\n" % (i + 1))
    print("Results: " + os.path.join(d, "injections.csv"))
''')


@pytest.fixture
def gw(tmp_path, monkeypatch):
    import hfim_server.api.server as server
    import hfim_server.v1.api as v1
    from hfim_server.api.db import Ledger
    from hfim_server.v1 import jobs

    monkeypatch.setenv("FIM_DB_PATH", str(tmp_path / "fim.db"))
    monkeypatch.setenv("FIM_V1_ROOT", str(tmp_path / "v1"))
    monkeypatch.setenv("FIM_WORK_ROOT", str(tmp_path / "work"))
    monkeypatch.setenv("FIM_DRAIN_DIR", str(tmp_path / "drain"))
    monkeypatch.setenv("FIM_QUEUE_NS", "ana")
    monkeypatch.setenv("FIM_WORKER_COUNT", "2")
    monkeypatch.setenv("FIM_CORE_IDENTITY", "1.11.12+src.test")
    monkeypatch.setenv("HFIM_HOME", str(tmp_path / "home"))
    sims = tmp_path / "home" / "simulators" / "hfim-sim-qemu" / "9.2.3"
    sims.mkdir(parents=True)
    (sims / "manifest.yaml").write_text("name: hfim-sim-qemu\nqemu_patches: [sdhci-v4-sdma]\n")
    r = fakeredis.FakeStrictRedis()
    ledger = Ledger.open(str(tmp_path / "fim.db"))
    monkeypatch.setattr(server, "LEDGER", ledger)
    monkeypatch.setattr(server, "QUEUE", r)
    monkeypatch.setattr(v1, "_LEDGER", None)
    monkeypatch.setattr(v1, "_STORE", None)
    monkeypatch.setattr(server, "_parallel_preconditions_met", lambda: (True, ""))
    runner = tmp_path / "runner.py"
    runner.write_text(RUNNER)
    reports = {}

    def fake_prepare(argv, env, cwd, on_line, cancelled):
        on_line("fibonacci: build: missing")
        cfg = Path(argv[4]).name
        rep = reports.get(cfg, {"ok": True, "injections": 3, "harts": 1,
                                "keys": {"build": "b1", "golden": "g1", "checkpoint": None}})
        return (0 if rep.get("ok") else 1), json.dumps(rep)
    monkeypatch.setattr(jobs, "run_streamed", fake_prepare)

    class G:
        pass
    g = G()
    g.server, g.r, g.ledger, g.reports = server, r, ledger, reports
    g.client = TestClient(server.app)
    g.tmp = tmp_path

    def worker(idx=0):
        from hfim_server.worker.agent import WorkerAgent
        return WorkerAgent(r, worker_index=idx, ledger=ledger,
                           runner_cmd=lambda cfg, i=None, cid=None: [sys.executable, str(runner),
                                                                    cfg, "--inject-index", str(i),
                                                                    "--campaign-id", cid])
    g.worker = worker
    return g


def _snapshot(g, files):
    entries = []
    for path, data in sorted(files.items()):
        h = hash_bytes(data)
        assert g.client.put(f"/v1/blobs/{h}", content=data).status_code in (200, 201)
        entries.append({"path": path, "mode": 0o644, "size": len(data), "hash": h})
    manifest = {"version": 1, "files": entries}
    mh = hash_bytes(canonical_json(manifest))
    r = g.client.put(f"/v1/workspaces/ws-1/snapshots/{mh}", json=manifest)
    assert r.status_code == 201, r.text
    return mh


def _body(mh, sid="repo-20261013T000000-aaaaaa", cids=("fib_1",), **kw):
    body = {"submission_id": sid, "workspace": "ws-1",
            "snapshot": {"manifest_hash": mh, "git_commit": "none", "dirty": False},
            "command": "run",
            "campaigns": [{"campaign_id": c, "config_path": "campaigns/fib.yaml",
                           "config_inline": None} for c in cids],
            "options": {"no_build": False, "no_golden": False, "allow_stale": False},
            "forwarded_env": {}, "client": {"core_identity": "x", "api_version": "1.0"}}
    body.update(kw)
    return body


FILES = {"campaigns/fib.yaml": b"benchmark: fibonacci\nnum_injections: 3\n",
         "hfim.yaml": b"template: t\n"}


def drain(g, workers=1, rounds=40):
    ws = [g.worker(i) for i in range(workers)]
    for _ in range(rounds):
        if not sum(w.run_once(block_ms=10) for w in ws):
            break


def test_info_and_preflight(gw):
    info = gw.client.get("/v1/info").json()
    assert info["api_version"] == "1.0" and info["core_identity"] == "1.11.12+src.test"
    assert info["server_identity"] == "ana"
    assert info["simulators"][0]["name"] == "hfim-sim-qemu"
    pf = gw.client.post("/v1/preflight", json={
        "core_identity": "1.11.12+src.test", "snapshot_bytes": 10, "snapshot_files": 1,
        "requirements": {"campaigns": [
            {"campaign_id": "a", "config_path": "c/a.yaml", "harts": 1},
            {"campaign_id": "b", "config_path": "c/b.yaml", "harts": 5, "runtime": "docker",
             "simulator": "hfim-sim-qemu@9.9.9"}]}}).json()
    assert pf["concurrency_cap"]["a"] == min(os.cpu_count(), 2)
    assert pf["concurrency_cap"]["b"] == 1
    reqs = {u["requirement"] for u in pf["unmet"]}
    assert reqs == {"runtime", "simulator"}
    assert "c/b.yaml" in json.dumps(pf["unmet"])


def test_preflight_asks_for_the_sdk_the_template_pins(gw, tmp_path):
    # A template that compiles with hfim-sdk pins it.
    def preflight(pin):
        return gw.client.post("/v1/preflight", json={
            "core_identity": "1.11.12+src.test", "snapshot_bytes": 10, "snapshot_files": 1,
            "requirements": {"sdk": pin, "campaigns": []}}).json()

    assert gw.client.get("/v1/info").json()["sdks"] == []
    pf = preflight("hfim-sdk@1.0")
    assert [u["requirement"] for u in pf["unmet"]] == ["sdk"]
    assert "no hfim-sdk" in pf["unmet"][0]["message"]
    assert "hfim-sdk@1.0" in pf["unmet"][0]["fix"]

    reg = tmp_path / "home" / "sdk"
    for version in ("1.0.0", "1.2.0"):
        (reg / version).mkdir(parents=True)
        (reg / version / "manifest.yaml").write_text(f"version: {version}\n")
        (reg / version / "build.sh").write_text("#!/bin/sh\n")
    (reg / "0.9.0").mkdir()                       # no manifest: not an SDK
    assert gw.client.get("/v1/info").json()["sdks"] == ["1.0.0", "1.2.0"]
    assert preflight("hfim-sdk@1.0")["unmet"] == []
    assert preflight("hfim-sdk@1.2")["unmet"] == []
    late = preflight("hfim-sdk@1.10")["unmet"]
    assert [u["requirement"] for u in late] == ["sdk"]
    assert "hfim-sdk@1.0.0, hfim-sdk@1.2.0" in late[0]["message"]
    assert preflight(None)["unmet"] == []
    # A range pin, as hfim.yaml writes it since hfim 1.14, is read by
    # core's rule: both bounds count, not a version parsed out of the text.
    assert preflight("hfim-sdk>=1.2,<2")["unmet"] == []
    assert preflight("hfim-sdk")["unmet"] == []
    newer = preflight("hfim-sdk>=1.3,<2")["unmet"]
    assert [u["requirement"] for u in newer] == ["sdk"]
    assert "hfim-sdk>=1.3,<2" in newer[0]["fix"]
    assert [u["requirement"] for u in preflight("hfim-sdk>=1.0,<1.2")["unmet"]] == []
    assert [u["requirement"] for u in preflight("hfim-sdk>=0.5,<1")["unmet"]] == ["sdk"]


def test_submit_is_idempotent_and_ids_are_unique(gw):
    mh = _snapshot(gw, FILES)
    body = _body(mh)
    hdr = {"Idempotency-Key": body["submission_id"]}
    first = gw.client.post("/v1/submissions", json=body, headers=hdr)
    assert first.status_code == 201, first.text
    again = gw.client.post("/v1/submissions", json=body, headers=hdr)
    assert again.status_code == 200 and again.json() == first.json()
    other = dict(body, forwarded_env={"OPTFLAG": "O2"})
    assert gw.client.post("/v1/submissions", json=other,
                          headers=hdr).json()["code"] == "idempotency_conflict"
    second = _body(mh, sid="repo-20261013T000001-bbbbbb")
    r = gw.client.post("/v1/submissions", json=second,
                       headers={"Idempotency-Key": second["submission_id"]})
    assert r.status_code == 409 and r.json()["code"] == "campaign_id_exists"
    assert len(gw.client.get("/v1/submissions").json()["submissions"]) == 1


def test_forwarded_environment_is_checked(gw, monkeypatch):
    mh = _snapshot(gw, FILES)
    body = _body(mh, forwarded_env={"HFIM_RUNTIME": "docker"})
    r = gw.client.post("/v1/submissions", json=body,
                       headers={"Idempotency-Key": body["submission_id"]})
    assert r.json()["code"] == "forwarded_env_key"
    monkeypatch.setenv("OPTFLAG", "O1")
    body = _body(mh, forwarded_env={"OPTFLAG": "O2"})
    r = gw.client.post("/v1/submissions", json=body,
                       headers={"Idempotency-Key": body["submission_id"]})
    assert r.json()["code"] == "machine_environment"


def test_a_submission_runs_under_its_cap_and_ends(gw):
    mh = _snapshot(gw, FILES)
    body = _body(mh)
    gw.reports["fib.yaml"] = {"ok": True, "injections": 3, "harts": 2,
                              "keys": {"build": "b1", "golden": "g1"}}
    gw.client.post("/v1/submissions", json=body,
                   headers={"Idempotency-Key": body["submission_id"]})
    drain(gw, workers=2)
    sid = body["submission_id"]
    view = gw.client.get(f"/v1/submissions/{sid}").json()
    assert view["state"] == "succeeded", view
    camp = view["campaigns"][0]
    assert camp["golden_key"] == "g1" and camp["concurrency_cap"] == 1
    assert camp["progress"]["completed"] == 3
    with gw.client.stream("GET", f"/v1/submissions/{sid}/events") as resp:
        lines = [l for l in resp.iter_lines()]
    ids = [int(l[4:]) for l in lines if l.startswith("id: ")]
    assert ids == sorted(ids) and len(ids) == len(set(ids))
    assert any(l == "event: end" for l in lines)
    with gw.client.stream("GET", f"/v1/submissions/{sid}/events",
                          headers={"Last-Event-ID": str(ids[2])}) as resp:
        later = [int(l[4:]) for l in resp.iter_lines() if l.startswith("id: ")]
    assert later == ids[3:]
    man = gw.client.get(f"/v1/submissions/{sid}/campaigns/fib_1/manifest").json()
    paths = {f["path"] for f in man["files"]}
    assert "injections.csv" in paths and "injections/0001/injections.csv" in paths
    f = gw.client.get(f"/v1/submissions/{sid}/campaigns/fib_1/files/injections.csv")
    assert f.status_code == 200 and b"masked" in f.content
    part = gw.client.get(f"/v1/submissions/{sid}/campaigns/fib_1/files/injections.csv",
                         headers={"Range": "bytes=5-"})
    assert part.status_code == 206 and part.content == f.content[5:]
    bad = gw.client.delete(f"/v1/submissions/{sid}/results",
                           params={"campaign": "fib_1", "manifest_hash": "sha256:" + "0" * 64})
    assert bad.status_code == 409
    ok = gw.client.delete(f"/v1/submissions/{sid}/results",
                          params={"campaign": "fib_1", "manifest_hash": man["manifest_hash"]})
    assert ok.status_code == 200


def test_cancel_in_every_state(gw):
    mh = _snapshot(gw, FILES)
    body = _body(mh)
    sid = body["submission_id"]
    gw.client.post("/v1/submissions", json=body, headers={"Idempotency-Key": sid})
    r = gw.client.post(f"/v1/submissions/{sid}/cancel")
    assert r.json()["state"] == "cancelled"
    drain(gw)
    assert gw.ledger.list_runs("fib_1", "ana") == []
    assert gw.client.post(f"/v1/submissions/{sid}/cancel").json()["state"] == "cancelled"
    assert gw.client.get(f"/v1/submissions/{sid}").json()["jobs"] == []


def test_a_gem5_campaign_is_one_campaign_job(gw):
    """A backend without --inject-index (gem5) runs as one Campaign Job:
    the runner gets the whole campaign, the shared id and the Golden key."""
    files = dict(FILES)
    # A whole campaign: the Server reads it as its core resolves it.
    files["campaigns/fib.yaml"] = (b"benchmark: fibonacci\nsimulator_backend: gem5\nseed: 1\n"
                                   b"num_injections: 3\nfault_model: single_bit_flip\n"
                                   b"target_types: [register]\ntarget_registers: [a0]\n"
                                   b"timeout: 30\n")
    mh = _snapshot(gw, files)
    body = _body(mh)
    gw.client.post("/v1/submissions", json=body,
                   headers={"Idempotency-Key": body["submission_id"]})
    seen = []
    from hfim_server.worker.agent import WorkerAgent
    w = WorkerAgent(gw.r, worker_index=0, ledger=gw.ledger,
                    runner_cmd=lambda cfg, *a: seen.append(a) or ["true"])
    for _ in range(10):
        if not w.run_once(block_ms=10):
            break
    view = gw.client.get(f"/v1/submissions/{body['submission_id']}").json()
    assert view["campaigns"][0]["job_shape"] == "campaign"
    assert [j["kind"] for j in view["jobs"]] == ["prepare", "campaign"]
    assert seen == [()] and view["state"] == "succeeded"


def test_another_member_sees_nothing(gw, monkeypatch):
    mh = _snapshot(gw, FILES)
    body = _body(mh)
    gw.client.post("/v1/submissions", json=body,
                   headers={"Idempotency-Key": body["submission_id"]})
    monkeypatch.setenv("FIM_QUEUE_NS", "bob")
    assert gw.client.get(f"/v1/submissions/{body['submission_id']}").status_code == 404
    assert gw.client.get("/v1/submissions").json()["submissions"] == []


def test_attach_after_the_end_gets_the_end_and_closes(gw):
    """A client whose Last-Event-ID is at or past the end event (it followed
    the Submission to its end) gets that end again and the stream closes
    instead of waiting on keep-alives forever."""
    mh = _snapshot(gw, FILES)
    body = _body(mh, sid="repo-20261013T000000-eeeeee")
    gw.client.post("/v1/submissions", json=body,
                   headers={"Idempotency-Key": body["submission_id"]})
    drain(gw, workers=2)
    sid = body["submission_id"]
    with gw.client.stream("GET", f"/v1/submissions/{sid}/events") as resp:
        lines = list(resp.iter_lines())
    ids = [int(l[4:]) for l in lines if l.startswith("id: ")]
    assert "event: end" in lines
    end_id = ids[-1]
    for cursor in (end_id, end_id + 5):
        with gw.client.stream("GET", f"/v1/submissions/{sid}/events",
                              headers={"Last-Event-ID": str(cursor)}) as resp:
            again = list(resp.iter_lines())
        assert [int(l[4:]) for l in again if l.startswith("id: ")] == [end_id]
        assert "event: end" in again


def test_jobs_name_the_server_release(gw, monkeypatch, tmp_path):
    """HFIM_CAMPAIGN_MACHINE carries the Server Release, so a fetched
    provenance.json names it."""
    import hfim_server.v1.api as v1
    from hfim_server.v1 import jobs
    monkeypatch.setenv("FIM_RELEASE", "core-1.11.12+src.test+server-1.4.2+py3.13")
    assert jobs.server_release() == "core-1.11.12+src.test+server-1.4.2+py3.13"
    monkeypatch.delenv("FIM_RELEASE")
    venv = tmp_path / "opt" / "releases" / "core-x+server-1.4.2+py3.13" / "venv"
    venv.mkdir(parents=True)
    monkeypatch.setattr(jobs.sys, "prefix", str(venv))
    assert jobs.server_release() == "core-x+server-1.4.2+py3.13"
    mh = _snapshot(gw, FILES)
    body = _body(mh, sid="repo-20261013T000000-ffffff")
    gw.client.post("/v1/submissions", json=body,
                   headers={"Idempotency-Key": body["submission_id"]})
    ctx = jobs.Context(v1.ledger(), v1.store(), body["submission_id"])
    machine = json.loads(ctx.env()["HFIM_CAMPAIGN_MACHINE"])
    assert machine["server_release"] == "core-x+server-1.4.2+py3.13"
    assert machine["submission_id"] == body["submission_id"]


@pytest.mark.parametrize("command", ["build", "golden"])
def test_build_and_golden_submissions_prepare_and_end(gw, command, monkeypatch):
    """`hfim build --on` and `hfim golden --on`: the
    Preparation Job runs (`--build-only` for a build), no Injection Job
    starts, no campaign directory is written, and the keys are reported."""
    from hfim_server.v1 import jobs
    seen = []
    real = jobs.run_streamed

    def spy(argv, *a, **k):
        seen.append(argv)
        return real(argv, *a, **k)
    monkeypatch.setattr(jobs, "run_streamed", spy)
    mh = _snapshot(gw, FILES)
    body = _body(mh, sid=f"repo-20261013T000000-{command[:1]}{command[:1]}0000",
                 cids=(f"fib_{command}",), command=command)
    r = gw.client.post("/v1/submissions", json=body,
                       headers={"Idempotency-Key": body["submission_id"]})
    assert r.status_code == 201, r.text
    drain(gw, workers=2)
    view = gw.client.get(f"/v1/submissions/{body['submission_id']}").json()
    assert view["state"] == "succeeded", view
    camp = view["campaigns"][0]
    assert [j["kind"] for j in view["jobs"]] == ["prepare"]
    assert camp["progress"]["submitted"] == 0
    assert ("--build-only" in seen[0]) == (command == "build")
    if command == "build":
        assert camp["keys"] == {"build": "b1"} and camp["golden_key"] is None
    else:
        assert camp["golden_key"] == "g1"
    assert gw.client.get(f"/v1/submissions/{body['submission_id']}/campaigns/"
                         f"fib_{command}/manifest").status_code == 404


def test_an_unknown_command_is_refused(gw):
    mh = _snapshot(gw, FILES)
    body = _body(mh, command="replay")
    r = gw.client.post("/v1/submissions", json=body,
                       headers={"Idempotency-Key": body["submission_id"]})
    assert r.status_code == 400 and r.json()["code"] == "command_unsupported"


def test_goldens_of_a_workspace(gw, monkeypatch):
    """GET /v1/workspaces/{ws}/goldens (hfim golden list --on): each Golden
    kept in the Workspace with its size and the campaigns that used it; the
    campaigns of another Member are not listed."""
    import hfim_server.v1.api as v1
    mh = _snapshot(gw, FILES)
    body = _body(mh, sid="repo-20261013T000000-g00000", cids=("fib_g",), command="golden")
    gw.client.post("/v1/submissions", json=body,
                   headers={"Idempotency-Key": body["submission_id"]})
    drain(gw)
    gold = v1.store().workspace("ws-1") / "golden" / "fibonacci"
    (gold / "g1").mkdir(parents=True)
    (gold / "g1" / "trace.json").write_bytes(b"x" * 100)
    (gold / "g2").mkdir()
    out = gw.client.get("/v1/workspaces/ws-1/goldens").json()
    assert out["workspace"] == "ws-1"
    by = {g["key"]: g for g in out["goldens"]}
    assert set(by) == {"g1", "g2"} and by["g1"]["bytes"] == 100
    assert [u["campaign_id"] for u in by["g1"]["campaigns"]] == ["fib_g"]
    assert by["g1"]["campaigns"][0]["command"] == "golden" and by["g2"]["campaigns"] == []
    assert gw.client.get("/v1/workspaces/none-such/goldens").json()["goldens"] == []
    assert gw.client.get("/v1/workspaces/.x/goldens").status_code == 400
    monkeypatch.setenv("FIM_QUEUE_NS", "bob")
    other = gw.client.get("/v1/workspaces/ws-1/goldens").json()
    assert all(g["campaigns"] == [] for g in other["goldens"])


def _one_campaign_job(gw, yaml_text: bytes):
    """Submit one campaign, run every Job with a runner that succeeds, and
    return (the Submission view, the extra runner arguments of each Job)."""
    files = dict(FILES)
    files["campaigns/fib.yaml"] = yaml_text
    mh = _snapshot(gw, files)
    body = _body(mh)
    gw.client.post("/v1/submissions", json=body,
                   headers={"Idempotency-Key": body["submission_id"]})
    seen = []
    from hfim_server.worker.agent import WorkerAgent
    w = WorkerAgent(gw.r, worker_index=0, ledger=gw.ledger,
                    runner_cmd=lambda cfg, *a: seen.append(a) or ["true"])
    for _ in range(10):
        if not w.run_once(block_ms=10):
            break
    return gw.client.get(f"/v1/submissions/{body['submission_id']}").json(), seen


def test_a_sampled_campaign_is_one_campaign_job(gw):
    """A campaign with sampling: stops on the outcomes of a contiguous
    prefix, which only one runner sees: it runs as one Campaign Job, never
    as one Injection Job per index of the cap."""
    view, seen = _one_campaign_job(gw, (
        b"benchmark: fibonacci\nseed: 1\nnum_injections: 40\n"
        b"fault_model: single_bit_flip\ntarget_types: [register]\n"
        b"target_registers: [a0]\ntimeout: 30\n"
        b"sampling: {margin: 0.05, min_injections: 10, batch: 10}\n"))
    assert view["campaigns"][0]["job_shape"] == "campaign"
    assert [j["kind"] for j in view["jobs"]] == ["prepare", "campaign"]
    assert seen == [()] and view["state"] == "succeeded"


def test_a_hardware_campaign_is_one_campaign_job(gw):
    """A backend whose core has no --inject-index path (hardware) runs as
    one Campaign Job; an Injection Job would be refused by run_campaign."""
    view, seen = _one_campaign_job(gw, (
        b"benchmark: fibonacci\nsimulator_backend: hardware\nseed: 1\n"
        b"num_injections: 3\nfault_model: single_bit_flip\n"
        b"target_types: [register]\ntarget_registers: [a0]\ntimeout: 30\n"))
    assert view["campaigns"][0]["job_shape"] == "campaign"
    assert [j["kind"] for j in view["jobs"]] == ["prepare", "campaign"]
    assert seen == [()] and view["state"] == "succeeded"


def _pending_idle(r):
    """{message id: idle ms} of every pending entry of the jobs stream."""
    from hfim_server.worker.agent import GROUP, JOBS_STREAM
    rows = r.xpending_range(JOBS_STREAM, GROUP, min="-", max="+", count=100)
    return {row["message_id"]: row["time_since_delivered"] for row in rows}


def test_a_long_preparation_keeps_its_delivery(gw, monkeypatch):
    """While a v1 Job runs, its worker renews the delivery, so another
    worker never reclaims a long but healthy Preparation as abandoned and
    prepares the campaign a second time."""
    import time
    from hfim_server.v1 import jobs
    from hfim_server.worker import agent as agent_mod
    monkeypatch.setattr(agent_mod, "_HEARTBEAT_S", 0.1)
    stolen, calls = [], []

    def slow_prepare(argv, env, cwd, on_line, cancelled):
        calls.append(argv)
        time.sleep(1.0)
        # Another worker looks for entries idle longer than 0.5 s.
        res = gw.r.xautoclaim(agent_mod.JOBS_STREAM, agent_mod.GROUP, "worker-9",
                              min_idle_time=500, start_id="0-0", count=10)
        stolen.extend(res[1])
        return 0, json.dumps({"ok": True, "injections": 0, "harts": 1,
                              "keys": {"build": "b1", "golden": "g1"}})
    monkeypatch.setattr(jobs, "run_streamed", slow_prepare)
    mh = _snapshot(gw, FILES)
    body = _body(mh)
    gw.client.post("/v1/submissions", json=body,
                   headers={"Idempotency-Key": body["submission_id"]})
    drain(gw)
    assert stolen == [] and len(calls) == 1
    assert gw.client.get(f"/v1/submissions/{body['submission_id']}").json()["state"] \
        == "succeeded"


def test_a_long_injection_keeps_its_delivery(gw, monkeypatch):
    """The same renewal covers an Injection Job from its start to its
    acknowledgement."""
    import threading
    import time
    from hfim_server.worker import agent as agent_mod
    monkeypatch.setattr(agent_mod, "_HEARTBEAT_S", 0.1)
    monkeypatch.setenv("FAKE_SLEEP", "1.0")
    gw.reports["fib.yaml"] = {"ok": True, "injections": 1, "harts": 1,
                              "keys": {"build": "b1", "golden": "g1"}}
    mh = _snapshot(gw, FILES)
    body = _body(mh)
    gw.client.post("/v1/submissions", json=body,
                   headers={"Idempotency-Key": body["submission_id"]})
    worst, done = [0], threading.Event()

    def sample():
        while not done.wait(0.05):
            worst[0] = max([worst[0], *_pending_idle(gw.r).values()])
    t = threading.Thread(target=sample)
    t.start()
    try:
        drain(gw)
    finally:
        done.set()
        t.join()
    assert gw.client.get(f"/v1/submissions/{body['submission_id']}").json()["state"] \
        == "succeeded"
    assert worst[0] < 500, worst[0]


def test_a_stopped_owner_stops_renewing(gw, monkeypatch):
    """When its owner stops, a delivery goes idle and another worker can
    reclaim it."""
    import time
    from hfim_server.worker import agent as agent_mod
    monkeypatch.setattr(agent_mod, "_HEARTBEAT_S", 0.05)
    w = gw.worker(0)
    gw.r.xadd(agent_mod.JOBS_STREAM, {"job": "{}"})
    (_s, [(msg_id, _f)]), = gw.r.xreadgroup(agent_mod.GROUP, w.consumer,
                                            {agent_mod.JOBS_STREAM: ">"}, count=1)
    with w.heartbeat(msg_id):
        time.sleep(0.4)
        assert _pending_idle(gw.r)[msg_id] < 200
    time.sleep(0.4)
    assert _pending_idle(gw.r)[msg_id] >= 300
    res = gw.r.xautoclaim(agent_mod.JOBS_STREAM, agent_mod.GROUP, "worker-9",
                          min_idle_time=300, start_id="0-0", count=10)
    assert [m for m, _ in res[1]] == [msg_id]


def test_a_restarted_worker_takes_its_pending_entries_one_at_a_time(gw, monkeypatch):
    """A worker that died holding two deliveries restarts and prepares the
    first. Its peer reclaims the idle second one meanwhile. The restarted
    worker must not run its stale copy of the second as well: each Job has
    one live owner. (Reported by the PR 13 review.)"""
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    from hfim_server.v1 import jobs
    from hfim_server.worker import agent as agent_mod
    mh = _snapshot(gw, FILES)
    sids = ["repo-20261212T000000-aaaaaa", "repo-20261212T000001-bbbbbb"]
    for i, sid in enumerate(sids):
        body = _body(mh, sid=sid, cids=(f"c_{i}",), command="build")
        assert gw.client.post("/v1/submissions", json=body,
                              headers={"Idempotency-Key": sid}).status_code == 201
    dead = gw.worker(0)
    # The first life of worker-0 read both deliveries and died.
    gw.r.xreadgroup(agent_mod.GROUP, dead.consumer, {agent_mod.JOBS_STREAM: ">"}, count=2)
    assert gw.r.xpending(agent_mod.JOBS_STREAM, agent_mod.GROUP)["pending"] == 2
    monkeypatch.setattr(agent_mod, "_HEARTBEAT_S", 0.03)
    first_started, second_started = threading.Event(), threading.Event()
    seen = []

    def prepare(argv, env, cwd, on_line, cancelled):
        sid = Path(cwd).name
        seen.append(sid)
        if sid == sids[0]:
            first_started.set()
            second_started.wait(3)
            time.sleep(0.2)
        elif not second_started.is_set():
            second_started.set()
            time.sleep(1.0)     # the peer is still preparing it
        return 0, json.dumps({"ok": True, "injections": 0, "harts": 1,
                              "keys": {"build": "b1"}})
    monkeypatch.setattr(jobs, "run_streamed", prepare)
    restarted, peer = gw.worker(0), gw.worker(1)
    peer.reclaim_idle_ms = 300
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(restarted.run_once, block_ms=10)
        assert first_started.wait(3)
        time.sleep(0.5)
        b = pool.submit(peer.reclaim_abandoned, limit=1)
        a.result(timeout=10)
        b.result(timeout=10)
    assert sorted(seen) == sorted(sids), seen


def test_a_campaign_job_reports_the_rows_it_wrote(gw, tmp_path):
    """A Campaign Job (here a sampled campaign that stopped at 2 of its cap
    of 4) closes with the count and tally of its injections.csv, as
    `hfim runs show` reads them. (Reported by the PR 13 review.)"""
    runner = tmp_path / "sampled.py"
    runner.write_text(textwrap.dedent(r'''
        import json, sys
        from pathlib import Path
        cid = sys.argv[sys.argv.index("--campaign-id") + 1]
        out = Path("results") / cid
        out.mkdir(parents=True, exist_ok=True)
        (out / "injections.csv").write_text(
            "injection_id,outcome\n1,masked\n2,sdc\n")
        (out / "sampling.json").write_text(json.dumps({"stop_reason": "margin_reached"}))
        print("Results: " + str(out / "injections.csv"))
    '''))
    files = dict(FILES)
    files["campaigns/fib.yaml"] = (
        b"benchmark: fibonacci\nseed: 1\nnum_injections: 4\n"
        b"fault_model: single_bit_flip\ntarget_types: [register]\n"
        b"target_registers: [a0]\ntimeout: 30\n"
        b"sampling: {margin: 0.49, min_injections: 2, batch: 2}\n")
    gw.reports["fib.yaml"] = {"ok": True, "injections": 4, "harts": 1,
                              "keys": {"build": "b1", "golden": "g1"}}
    mh = _snapshot(gw, files)
    body = _body(mh)
    gw.client.post("/v1/submissions", json=body,
                   headers={"Idempotency-Key": body["submission_id"]})
    from hfim_server.worker.agent import WorkerAgent
    w = WorkerAgent(gw.r, worker_index=0, ledger=gw.ledger,
                    runner_cmd=lambda cfg, *a: [sys.executable, str(runner)])
    for _ in range(10):
        if not w.run_once(block_ms=10):
            break
    view = gw.client.get(f"/v1/submissions/{body['submission_id']}").json()
    assert view["state"] == "succeeded", view
    camp = view["campaigns"][0]
    assert camp["job_shape"] == "campaign"
    p = camp["progress"]
    assert (p["completed"], p["outcomes"]) == (2, {"masked": 1, "sdc": 1}), p


def test_two_hardware_campaigns_on_one_station_both_run(gw, tmp_path):
    """Two campaigns of one Submission on the same station run as two
    Campaign Jobs on two workers: the second waits for the station the
    first holds (core's StationLock) instead of failing. (Reported by the
    PR 13 review.)"""
    import time
    from concurrent.futures import ThreadPoolExecutor
    from hfim_server.worker.agent import WorkerAgent
    files = dict(FILES)
    files["campaigns/fib.yaml"] = (
        b"benchmark: fibonacci\nsimulator_backend: hardware\nseed: 1\n"
        b"num_injections: 1\nfault_model: single_bit_flip\n"
        b"target_types: [register]\ntarget_registers: [a0]\ntimeout: 30\n")
    held, release = tmp_path / "held", tmp_path / "release"
    runner = tmp_path / "station.py"
    runner.write_text(textwrap.dedent(f'''
        import sys, time
        from pathlib import Path
        from fim.core.hardware_station import StationBusy, StationLock
        try:
            lock = StationLock("bench-1").acquire()
        except StationBusy as exc:
            print(exc)
            raise SystemExit(1)
        try:
            if sys.argv[sys.argv.index("--campaign-id") + 1] == "hw_a":
                Path({str(held)!r}).touch()
                for _ in range(500):
                    if Path({str(release)!r}).exists():
                        break
                    time.sleep(0.01)
        finally:
            lock.release()
    '''))
    mh = _snapshot(gw, files)
    body = _body(mh, cids=("hw_a", "hw_b"))
    sid = body["submission_id"]
    assert gw.client.post("/v1/submissions", json=body,
                          headers={"Idempotency-Key": sid}).status_code == 201

    def worker(i):
        return WorkerAgent(gw.r, worker_index=i, ledger=gw.ledger,
                           runner_cmd=lambda cfg, *a: [sys.executable, str(runner)])
    first, second = worker(0), worker(1)
    assert first.run_once(block_ms=10) == 1          # the Preparation
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(first.run_once, block_ms=10)
        for _ in range(300):
            if held.exists():
                break
            time.sleep(0.01)
        assert held.exists()
        b = pool.submit(second.run_once, block_ms=10)
        time.sleep(0.8)                              # hw_b waits on the station
        release.touch()
        a.result(timeout=10)
        b.result(timeout=10)
    view = gw.client.get(f"/v1/submissions/{sid}").json()
    assert [c["state"] for c in view["campaigns"]] == ["succeeded", "succeeded"], view


def test_a_cancelled_preparation_gets_sigterm_first(tmp_path):
    """Cancel stops a Preparation with SIGTERM and a grace period before
    SIGKILL, so the child can stop what it started (a container, a
    simulator) instead of leaving it behind."""
    from hfim_server.v1.jobs import run_streamed
    marker = tmp_path / "terminated"
    child = textwrap.dedent(f'''
        import signal, sys, time
        def term(*_):
            open({str(marker)!r}, "w").write("cleaned up")
            sys.exit(0)
        signal.signal(signal.SIGTERM, term)
        print("ready", file=sys.stderr, flush=True)
        time.sleep(60)
    ''')
    seen = []
    rc, _ = run_streamed([sys.executable, "-c", child], {}, tmp_path,
                         seen.append, lambda: "ready" in seen)
    assert rc == 130
    assert marker.read_text() == "cleaned up"


def test_a_job_whose_ledger_write_fails_stays_pending(gw, monkeypatch):
    """A v1 Job is acknowledged only once its outcome is in the Ledger: a
    Ledger failure leaves the delivery pending for another attempt."""
    import sqlite3
    from hfim_server.v1.ledger import V1Ledger
    from hfim_server.worker.agent import GROUP, JOBS_STREAM
    mh = _snapshot(gw, FILES)
    body = _body(mh)
    gw.client.post("/v1/submissions", json=body,
                   headers={"Idempotency-Key": body["submission_id"]})

    def locked(self, *a, **k):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(V1Ledger, "set_campaign", locked)
    monkeypatch.setattr(V1Ledger, "finish_campaign", locked)
    try:
        gw.worker(0).run_once(block_ms=10)
    except sqlite3.OperationalError:
        pass            # the worker loop logs it and goes on
    assert gw.r.xpending(JOBS_STREAM, GROUP)["pending"] == 1
    monkeypatch.undo()


class _Crash(BaseException):
    """The worker process dies here: no handler and no finally of the
    worker's own code runs after it in a real crash."""


@pytest.mark.parametrize("crash_at", [1, 2])
def test_a_redelivered_injection_completes_the_v1_progress(gw, monkeypatch, crash_at):
    """A worker that recorded the run in the campaign ledger and died
    before the v1 progress update (of the first injection, or of the last
    one, which had closed and consolidated the campaign): the redelivery
    counts the injection once, from the recorded run, and the Submission
    ends."""
    from hfim_server.v1.ledger import V1Ledger
    gw.reports["fib.yaml"] = {"ok": True, "injections": 2, "harts": 1,
                              "keys": {"build": "b1", "golden": "g1"}}
    mh = _snapshot(gw, FILES)
    body = _body(mh)
    sid = body["submission_id"]
    gw.client.post("/v1/submissions", json=body, headers={"Idempotency-Key": sid})
    real = V1Ledger.injection_done
    calls = []

    def crash_once(self, cid, outcome, *a, **k):
        calls.append(cid)
        if len(calls) == crash_at:
            raise _Crash()
        return real(self, cid, outcome, *a, **k)
    monkeypatch.setattr(V1Ledger, "injection_done", crash_once)
    w = gw.worker(0)
    with pytest.raises(_Crash):
        for _ in range(10):
            w.run_once(block_ms=10)
    # The worker restarts under the same name and takes its own pending
    # entries first.
    for _ in range(10):
        if not gw.worker(0).run_once(block_ms=10):
            break
    view = gw.client.get(f"/v1/submissions/{sid}").json()
    assert view["state"] == "succeeded", view
    camp = view["campaigns"][0]
    assert camp["progress"]["completed"] == 2
    assert len(gw.ledger.list_runs("fib_1", "ana")) == 2


def test_a_redelivered_campaign_job_is_not_run_again(gw, monkeypatch):
    """A Campaign Job whose run ended and whose worker died before the
    campaign's terminal state: the redelivery finishes the campaign from
    the recorded exit code instead of running the whole campaign again."""
    from hfim_server.v1.ledger import V1Ledger
    from hfim_server.worker.agent import WorkerAgent
    files = dict(FILES)
    files["campaigns/fib.yaml"] = (b"benchmark: fibonacci\nsimulator_backend: gem5\nseed: 1\n"
                                   b"num_injections: 3\nfault_model: single_bit_flip\n"
                                   b"target_types: [register]\ntarget_registers: [a0]\n"
                                   b"timeout: 30\n")
    mh = _snapshot(gw, files)
    body = _body(mh)
    sid = body["submission_id"]
    gw.client.post("/v1/submissions", json=body, headers={"Idempotency-Key": sid})
    real = V1Ledger.finish_campaign
    calls = []

    def crash_once(self, cid, state, *a, **k):
        calls.append(state)
        if len(calls) == 1:
            raise _Crash()
        return real(self, cid, state, *a, **k)
    monkeypatch.setattr(V1Ledger, "finish_campaign", crash_once)
    runs = []

    def worker():
        return WorkerAgent(gw.r, worker_index=0, ledger=gw.ledger,
                           runner_cmd=lambda cfg, *a: runs.append(a) or ["true"])
    with pytest.raises(_Crash):
        for _ in range(10):
            worker().run_once(block_ms=10)
    for _ in range(10):
        if not worker().run_once(block_ms=10):
            break
    view = gw.client.get(f"/v1/submissions/{sid}").json()
    assert view["state"] == "succeeded", view
    assert len(runs) == 1
