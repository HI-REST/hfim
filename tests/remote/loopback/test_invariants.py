# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The invariants of remote runs that need a Server, and QEMU backend
parity."""
import json
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
import yaml

from tests.provision.live.conftest import REPO, containers, health, sh

from .conftest import (ENDPOINT, Client, campaign, commit_all, save_json, submitted_id,
                       tree_hashes, wait_state)


def _prov(first_run):
    return json.loads((first_run["repo"] / "results" / first_run["cid"]
                       / "provenance.json").read_text())


def _wait_campaign(api, sid, states=("running",), seconds=600):
    deadline = time.time() + seconds
    view = {}
    while time.time() < deadline:
        view = api.submission(sid)
        if all(c["state"] in states + ("succeeded", "failed", "cancelled")
               for c in view["campaigns"]):
            return view
        time.sleep(1)
    raise AssertionError(view)


def _max_overlap(jobs):
    """The largest number of Injection Jobs that ran at the same moment."""
    edges = []
    for j in jobs:
        if j["kind"] == "inject" and j["started_at"]:
            edges.append((j["started_at"], 1))
            edges.append((j["ended_at"] or time.time(), -1))
    best = cur = 0
    for _, d in sorted(edges, key=lambda e: (e[0], e[1])):
        cur += d
        best = max(best, cur)
    return best


def test_snapshot_identity_in_the_provenance(first_run):
    prov = _prov(first_run)
    local = first_run["journal"]["snapshot"]
    assert prov["campaign_machine"]["snapshot_identity"] == local
    record = prov["artifacts"]["records"]["campaign"]
    assert record["neutral"]["snapshot_identity"] == local
    assert local["git_commit"] != "none" and local["dirty"] is False


def test_resubmit_after_a_lost_answer_starts_nothing_new(client):
    from fim.remote import servers
    from fim.remote.journal import FileJournal
    from fim.remote.submit import Connection, SubmissionService
    repo = client.repo("inv20")
    rel = campaign(repo, "one", num_injections=1)
    entry = servers.load(client.servers_file).get("lab")
    svc = SubmissionService(entry, FileJournal(repo), repo, out=lambda s: None,
                            client=lambda: "inv20-client")
    prepared = svc.prepare(repo / rel)
    with Connection(entry) as conn:
        api = conn.api()
        svc.handshake(api, prepared)
        svc.send_snapshot(api, prepared)
        body = prepared.submission.body
        first = api.submit(body)
        second = api.submit(body)          # the answer of the first was "lost"
        assert first == second
        sid = body["submission_id"]
        listed = [s for s in api.submissions(500) if s["submission_id"] == sid]
        assert len(listed) == 1
        other = json.loads(json.dumps(body))
        other["options"]["allow_stale"] = True
        with pytest.raises(Exception) as e:
            api.submit(other)
        assert "idempotency_conflict" in str(e.value)
        api.cancel(sid)
    runs = Path(f"/srv/hfim/users/labowner/v1/workspaces/{body['workspace']}/runs")
    assert [d.name for d in runs.iterdir() if d.name == sid] == [sid]


def test_run_tree_equals_the_manifest(first_run):
    ws = Path(f"/srv/hfim/users/labowner/v1/workspaces/{first_run['workspace']}")
    mh = first_run["journal"]["snapshot"]["manifest_hash"].split(":", 1)[1]
    manifest = json.loads((ws / "snapshots" / f"{mh}.json").read_text())
    want = {f["path"]: f["hash"] for f in manifest["files"]}
    have = tree_hashes(ws / "runs" / first_run["sid"])
    assert have == want


def test_campaign_id_rule_and_collision(client, first_run):
    cid = first_run["cid"]
    assert re.match(r"^fibonacci_\d{8}_\d{6}_\d{6}$", cid), cid
    from fim.remote import servers
    from fim.remote.journal import FileJournal
    from fim.remote.submit import Connection, SubmissionService
    repo = first_run["repo"]
    entry = servers.load(client.servers_file).get("lab")
    svc = SubmissionService(entry, FileJournal(repo), repo, out=lambda s: None)
    prepared = svc.prepare(repo / "campaigns" / "fib.yaml", save=False)
    body = prepared.submission.body
    body["campaigns"][0]["campaign_id"] = cid           # one the Server holds
    with Connection(entry) as conn:
        api = conn.api()
        svc.send_snapshot(api, prepared)
        with pytest.raises(Exception) as e:
            api.submit(body)
    assert "campaign_id_exists" in str(e.value)


def test_submission_survives_the_client(client):
    repo = client.repo("inv26")
    rel = campaign(repo, "one", num_injections=2)
    r = client.hfim("run", "--on", "lab", rel, "--detach", cwd=repo)
    assert r.returncode == 0 and "hfim runs attach" in r.stdout, r.stdout
    sid = submitted_id(r.stdout)
    assert wait_state(client.api(), sid)["state"] == "succeeded"   # no client ran meanwhile
    r = client.hfim("runs", "attach", sid, cwd=repo)
    assert r.returncode == 0, r.stdout[-2000:]
    cid = client.journal(repo, sid)["campaigns"][0]["campaign_id"]
    assert (repo / "results" / cid / "injections.csv").is_file()


def test_no_event_lost_or_repeated_after_reconnect(client):
    repo = client.repo("inv27")
    rel = campaign(repo, "two", num_injections=2)
    r = client.hfim("run", "--on", "lab", rel, "--detach", cwd=repo)
    sid = submitted_id(r.stdout)
    api = client.api()
    seen, cursor, done = [], None, False
    deadline = time.time() + 900
    while not done:                       # three events, drop the route, resume
        assert time.time() < deadline, seen
        n = 0
        for ev in api.events(sid, cursor):
            seen.append(ev.id)
            cursor = ev.id
            n += 1
            if ev.event == "end":
                done = True
                break
            if n == 3:
                break
    full = [ev.id for ev in api.events(sid)]
    assert seen == full, (seen, full)
    assert len(seen) == len(set(seen)) and seen == sorted(seen)


def test_cancel_in_every_state(client, first_run):
    api = client.api()
    out = {}
    # queued or preparing
    repo = client.repo("inv29a")
    r = client.hfim("run", "--on", "lab", campaign(repo, "one", num_injections=1), "--detach",
                    cwd=repo)
    sid = submitted_id(r.stdout)
    t0 = time.time()
    assert api.cancel(sid)["state"] == "cancelled"
    time.sleep(8)
    view = api.submission(sid)
    out["early"] = view
    assert view["state"] == "cancelled"
    assert all(j["started_at"] <= t0 + 1 for j in view["jobs"]), view["jobs"]
    assert not any(j["kind"] == "inject" for j in view["jobs"])
    # running: an Injection Job is killed with its process group
    repo = client.repo("inv29b")
    r = client.hfim("run", "--on", "lab", campaign(repo, "long", num_injections=8),
                    "--detach", cwd=repo)
    sid = submitted_id(r.stdout)
    deadline = time.time() + 600
    while time.time() < deadline:
        view = api.submission(sid)
        if any(j["kind"] == "inject" and not j["ended_at"] for j in view["jobs"]):
            break
        time.sleep(0.5)
    worker = containers("labowner")["worker"]
    deadline = time.time() + 60            # the Job runs its runner, then QEMU
    while "qemu-system" not in sh(["docker", "top", worker]).stdout:
        assert time.time() < deadline, "no QEMU of the running Injection Job"
        time.sleep(0.5)
    t1 = time.time()
    assert api.cancel(sid)["state"] == "cancelled"
    deadline = time.time() + 20
    while time.time() < deadline:
        if "qemu-system" not in sh(["docker", "top", worker]).stdout:
            break
        time.sleep(0.5)
    else:
        raise AssertionError("the running Injection Job was not killed")
    time.sleep(5)
    view = api.submission(sid)
    out["running"] = view
    assert view["state"] == "cancelled"
    assert all(j["started_at"] < t1 + 0.5 for j in view["jobs"]), view["jobs"]
    assert view["campaigns"][0]["progress"]["completed"] < 8
    # terminal: the state stays
    assert api.cancel(first_run["sid"])["state"] == "succeeded"
    save_json("inv29-cancel.json", out)


def test_fetched_files_equal_the_workspace_files(first_run):
    fetched = tree_hashes(first_run["repo"] / "results" / first_run["cid"], skip=())
    run = Path(f"/srv/hfim/users/labowner/v1/workspaces/{first_run['workspace']}/runs/"
               f"{first_run['sid']}/results/{first_run['cid']}")
    assert fetched == tree_hashes(run, skip=()) and "injections.csv" in fetched


def _keys_of(api, sid):
    view = _wait_campaign(api, sid)
    keys = view["campaigns"][0]["keys"]
    api.cancel(sid)
    return keys


def test_record_keys_independent_of_where_it_ran(client, stack):
    """The same Snapshot through two Server names, two accounts (two
    Workspaces) and two entry points (the Public Endpoint, the socket)."""
    keys = {}
    repo = client.repo("inv33")
    rel = campaign(repo, "one", num_injections=1)
    client.entry("lab2")
    for name in ("lab", "lab2"):
        r = client.hfim("run", "--on", name, rel, "--detach", cwd=repo)
        keys[f"server {name}"] = _keys_of(client.api(), submitted_id(r.stdout))
    member1 = Client("inv33-member1", stack, member="member1")
    member1.entry("lab")
    lrepo = member1.repo("other-clone")
    shutil.copy(repo / rel, lrepo / rel)
    commit_all(lrepo, "same campaign")
    r = member1.hfim("run", "--on", "lab", rel, "--detach", cwd=lrepo)
    keys["account member1"] = _keys_of(member1.api(), submitted_id(r.stdout))
    # The account socket, as its own peer (root): the `socket` entry point.
    from fim.remote.api import ApiClient
    from fim.remote.submit import SubmissionService
    from fim.remote.journal import FileJournal
    from fim.remote import servers
    sock_api = ApiClient("http+unix://" + quote("/run/fim-labowner/api.sock", safe=""), {})
    entry = servers.load(client.servers_file).get("lab")
    svc = SubmissionService(entry, FileJournal(repo), repo, out=lambda s: None)
    prepared = svc.prepare(repo / rel)
    svc.send_snapshot(sock_api, prepared)
    sock_api.submit(prepared.submission.body)
    sid = prepared.submission.body["submission_id"]
    keys["socket"] = _keys_of(sock_api, sid)
    assert sock_api.submission(sid)["transport"] == "socket"
    save_json("inv33-keys.json", keys)
    builds = {k["build"] for k in keys.values()}
    goldens = {k["golden"] for k in keys.values()}
    assert len(builds) == 1 and len(goldens) == 1, keys


def test_provenance_neutral_entries(client, first_run):
    """The Campaign Machine entries of the Provenance. Since hfim-server 1.4.2
    they name the Server Release the Jobs ran on, the one
    /v1/info names."""
    prov = _prov(first_run)
    info = client.api().info()
    machine = prov["campaign_machine"]
    save_json("sc1-provenance.json", prov)
    assert info.get("server_release"), info
    assert machine == {"machine": info["server_name"], "submission_id": first_run["sid"],
                       "snapshot_identity": first_run["journal"]["snapshot"],
                       "core_identity": info["core_identity"], "transport": "public_endpoint",
                       "server_release": info["server_release"]}
    record = prov["artifacts"]["records"]["campaign"]
    assert record["neutral"]["submission_id"] == first_run["sid"]
    assert record["neutral"]["machine"] == info["server_name"]


def test_clean_only_after_a_verified_fetch(client):
    repo = client.repo("inv35")
    r = client.hfim("run", "--on", "lab", campaign(repo, "one", num_injections=1),
                    "--no-fetch", cwd=repo)
    assert r.returncode == 0, r.stdout[-2000:]
    sid = submitted_id(r.stdout)
    j = client.journal(repo, sid)
    cid = j["campaigns"][0]["campaign_id"]
    server_copy = Path(f"/srv/hfim/users/labowner/v1/workspaces/{j['workspace']}/runs/{sid}"
                       f"/results/{cid}")
    assert cid in health("labowner")["unfetched"]
    c = client.hfim("runs", "clean", sid, cwd=repo)
    assert c.returncode == 1 and "Server copy stays" in c.stdout and server_copy.is_dir()
    api = client.api()
    with pytest.raises(Exception) as e:
        api.delete_results(sid, cid, "sha256:" + "0" * 64)
    assert "manifest_changed" in str(e.value) and server_copy.is_dir()
    assert client.hfim("runs", "fetch", sid, cwd=repo).returncode == 0
    c = client.hfim("runs", "clean", sid, cwd=repo)
    assert c.returncode == 0 and "removed the Server copy" in c.stdout, c.stdout
    assert not server_copy.exists()
    assert (repo / "results" / cid / "injections.csv").is_file()
    assert cid not in health("labowner")["unfetched"]


def test_forwarded_machine_environment_key_refused(client):
    repo = client.repo("inv38")
    rel = campaign(repo, "one", num_injections=1)
    r = client.hfim("run", "--on", "lab", rel, cwd=repo, env={"OPTFLAG": "O3"})
    assert r.returncode == 1, r.stdout
    assert "machine_environment" in r.stdout and "OPTFLAG" in r.stdout, r.stdout
    ok = client.hfim("run", "--on", "lab", rel, "--detach", cwd=repo,
                     env={"HFIM_NO_ONE_INSN_PER_TB": "1"})
    assert ok.returncode == 0, ok.stdout
    sid = submitted_id(ok.stdout)
    body = client.journal(repo, sid)["body"]
    assert body["forwarded_env"] == {"HFIM_NO_ONE_INSN_PER_TB": "1"}
    client.api().cancel(sid)


def test_runtime_docker_refused_on_a_server(client):
    repo = client.repo("inv39")
    rel = campaign(repo, "dock", runtime="docker")
    before = len(client.api().submissions(500))
    r = client.hfim("run", "--on", "lab", rel, cwd=repo)
    assert r.returncode == 1, r.stdout
    assert "refused before any file was sent" in r.stdout
    assert "campaigns/dock.yaml sets runtime: docker" in r.stdout, r.stdout
    assert len(client.api().submissions(500)) == before


def test_concurrency_cap_in_preflight_and_gateway(client):
    repo = client.repo("inv40")
    board = yaml.safe_load((repo / "board.yaml").read_text())
    board["cpu"]["cores"] = 2
    (repo / "board2.yaml").write_text(yaml.safe_dump(board, sort_keys=False))
    two = campaign(repo, "twoharts", num_injections=4, board_spec="board2.yaml")
    one = campaign(repo, "oneharts", num_injections=4)
    out = {}
    for rel, harts in ((two, 2), (one, 1)):
        r = client.hfim("run", "--on", "lab", rel, cwd=repo)
        assert r.returncode == 0, r.stdout[-3000:]
        sid = submitted_id(r.stdout)
        cap = max(1, min(4, 2) // harts)
        assert f"at most {cap} injections at a time on lab" in r.stdout, r.stdout
        view = client.api().submission(sid)
        assert view["campaigns"][0]["concurrency_cap"] == cap
        assert view["campaigns"][0]["harts"] == harts
        out[rel] = {"cap": cap, "max_overlap": _max_overlap(view["jobs"]),
                    "jobs": view["jobs"]}
    save_json("inv40-concurrency.json", out)
    assert out[two]["max_overlap"] == 1
    assert out[one]["max_overlap"] <= 2


def test_public_endpoint_follows_the_access_policy(client, stack):
    out = {}
    r = httpx.get(f"{ENDPOINT}/v1/info")
    out["no_token"] = {"status": r.status_code, "body": r.json()}
    assert r.status_code == 401 and r.json()["code"] == "unauthorized"
    r = httpx.get(f"{ENDPOINT}/v1/info", headers={"Authorization": "Bearer nope"})
    out["bad_token"] = r.status_code
    assert r.status_code == 401
    for member in ("labowner", "member1"):
        r = httpx.get(f"{ENDPOINT}/v1/info",
                      headers={"Authorization": f"Bearer {stack.token(member)}",
                               "X-HFIM-Member": "member1" if member == "labowner" else "labowner"})
        out[member] = r.json()["server_identity"]
        assert r.status_code == 200 and r.json()["server_identity"] == member
        assert r.json()["access"] == {"accounts": True, "identity": True,
                                      "port": "127.0.0.1:8443"}
    ips = sh("hostname -I").stdout.split()
    others = [ip for ip in ips if not ip.startswith("127.")]
    for ip in others:
        with pytest.raises(OSError):
            socket.create_connection((ip, 8443), timeout=3).close()
    out["not_bound_on"] = others
    save_json("inv41-endpoint.json", out)
    save_json("info.json", client.api().info())


def test_qemu_backend_parity_stays_green():
    """tests/test_backend_parity.py and its offline guards stay green (in
    the Test Host, with this tree)."""
    r = subprocess.run([sys.executable, "-m", "pytest", "tests/test_backend_parity.py", "-q",
                        "-p", "no:cacheprovider"], cwd=REPO, capture_output=True, text=True)
    tail = r.stdout.strip().splitlines()[-1]
    assert r.returncode == 0, r.stdout[-2000:]
    assert "passed" in tail and "failed" not in tail and "error" not in tail
