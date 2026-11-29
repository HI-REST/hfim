# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The edge-case scenarios of remote runs that need a Server."""
import json
import os
import re
import socket
import threading
import time
from pathlib import Path

import yaml

from tests.provision.live.conftest import account_ids, containers, sh

from .conftest import (Client, ENDPOINT, campaign, commit_all, save, save_json, submitted_id,
                       tree_hashes, wait_line, wait_live, wait_state, kill)


def _sent(out: str) -> int:
    m = re.search(r"snapshot sha256:\S+: (\d+) files, (\d+) bytes sent", out)
    assert m, out[-3000:]
    return int(m.group(2))


def _server_log(api, sid) -> str:
    return api.log(sid).decode(errors="replace")


def test_first_run_on_a_new_server(client, first_run):
    out = first_run["out"]
    assert _sent(out) > 0
    log = _server_log(client.api(), first_run["sid"])
    assert "fibonacci: build:" in log and "measure a new Golden" in log, log[-3000:]
    assert "built build/fibonacci/fibonacci.elf" in log
    view = first_run["view"]
    assert view["state"] == "succeeded" and view["campaigns"][0]["progress"]["completed"] == 4
    res = first_run["repo"] / "results" / first_run["cid"]
    local_layout = {"injections.csv", "metadata.json", "provenance.json", "report.tsv"}
    assert local_layout <= {p.name for p in res.iterdir()}
    assert len(list((res / "injections").iterdir())) == 4
    ws = Path(f"/srv/hfim/users/labowner/v1/workspaces/{first_run['workspace']}")
    golden = view["campaigns"][0]["golden_key"]
    assert (ws / "golden" / "fibonacci" / golden / "input-record.json").is_file()
    assert (ws / "builds").is_dir()


def test_second_run_with_one_edited_file(client):
    repo = client.repo("sc2")
    rel = campaign(repo, "one", num_injections=1)
    r1 = client.hfim("run", "--on", "lab", rel, cwd=repo)
    assert r1.returncode == 0, r1.stdout[-2000:]
    main = repo / "benchmarks" / "fibonacci" / "main.c"
    main.write_text(main.read_text() + f"/* sc2 {time.time()} */\n")
    r2 = client.hfim("run", "--on", "lab", rel, cwd=repo)
    assert r2.returncode == 0, r2.stdout[-2000:]
    assert _sent(r2.stdout) == main.stat().st_size          # one blob
    api = client.api()
    k1 = api.submission(submitted_id(r1.stdout))["campaigns"][0]["keys"]
    k2 = api.submission(submitted_id(r2.stdout))["campaigns"][0]["keys"]
    assert k1["build"] != k2["build"] and k1["golden"] != k2["golden"]
    log = _server_log(api, submitted_id(r2.stdout))
    assert "build" in log and "is stale" in log, log[-3000:]
    ws = client.journal(repo, submitted_id(r1.stdout))["workspace"]
    golden = Path(f"/srv/hfim/users/labowner/v1/workspaces/{ws}/golden/fibonacci")
    assert (golden / k1["golden"] / "input-record.json").is_file()


def test_uncommitted_edits(client):
    repo = client.repo("sc3")
    rel = campaign(repo, "one", num_injections=1)
    main = repo / "benchmarks" / "fibonacci" / "main.c"
    main.write_text(main.read_text() + "/* uncommitted */\n")
    r = client.hfim("run", "--on", "lab", rel, cwd=repo)
    assert r.returncode == 0, r.stdout[-2000:]
    sid = submitted_id(r.stdout)
    j = client.journal(repo, sid)
    assert j["snapshot"]["dirty"] is True
    prov = json.loads((repo / "results" / j["campaigns"][0]["campaign_id"]
                       / "provenance.json").read_text())
    assert prov["campaign_machine"]["snapshot_identity"]["dirty"] is True
    run = Path(f"/srv/hfim/users/labowner/v1/workspaces/{j['workspace']}/runs/{sid}")
    assert (run / "benchmarks" / "fibonacci" / "main.c").read_text().endswith("/* uncommitted */\n")


def test_client_killed_and_restarted(client):
    repo = client.repo("sc9")
    rel = campaign(repo, "two", num_injections=2)
    proc = client.spawn("run", "--on", "lab", rel, cwd=repo)
    sid = submitted_id("\n".join(wait_line(proc, "submitted ")))
    kill(proc)                                   # SIGKILL: no clean-up runs
    r = client.hfim("runs", "attach", "--latest", cwd=repo, log="sc9-attach.log")
    assert r.returncode == 0, r.stdout[-3000:]
    j = client.journal(repo, sid)
    assert j["state"] == "succeeded"
    assert (repo / "results" / j["campaigns"][0]["campaign_id"] / "injections.csv").is_file()


def test_user_base_full_during_the_run(stack):
    """A tmpfs holds member1's Server API v1 tree (blobs, Workspaces, Run
    Trees). It is filled while the Submission prepares."""
    from fim.remote import servers
    from fim.remote.journal import FileJournal
    from fim.remote.submit import Connection, SubmissionService
    c = Client("sc16", stack, member="member1")
    c.entry("lab")
    repo = c.repo()
    rel = campaign(repo, "one", num_injections=1)
    v1 = Path("/srv/hfim/users/member1/v1")
    names = list(containers("member1").values())
    uid, gid = account_ids("member1")
    keep = Path("/srv/hfim/users/member1/v1.keep")
    sh(["docker", "stop", *names])
    if v1.exists():
        v1.rename(keep)
    v1.mkdir()
    sh(["mount", "-t", "tmpfs", "-o", f"size=2m,uid={uid},gid={gid},mode=0755", "tmpfs", str(v1)])
    try:
        sh(["docker", "start", *names])
        wait_live("member1")
        entry = servers.load(c.servers_file).get("lab")
        os.environ["HFIM_HOME"] = str(c.home / ".hfim")
        svc = SubmissionService(entry, FileJournal(repo), repo, out=lambda s: None)
        prepared = svc.prepare(repo / rel)
        with Connection(entry) as conn:
            api = conn.api()
            svc.handshake(api, prepared)
            svc.send_snapshot(api, prepared)
            st = os.statvfs(v1)
            free = st.f_bavail * st.f_frsize
            filler = v1 / "filler"
            # Room for the Run Tree (whole 4 KiB pages per file and per
            # directory on tmpfs) and 16 KiB more: the build's ELF does not fit.
            files = prepared.preflight.snapshot.manifest.entries
            dirs = {str(Path(e.path).parent) for e in files}
            room = sum(-(-e.size // 4096) * 4096 for e in files) + 4096 * (len(dirs) + 4)
            with open(filler, "wb") as fh:
                fh.write(b"\0" * max(0, free - room - 16 * 1024))
            os.chown(filler, uid, gid)
            svc.submit(conn, prepared)
        sid = prepared.submission.submission_id
        view = wait_state(c.api(), sid, seconds=300)
        save_json("sc16-view.json", view)
        assert view["state"] == "failed", view
        reason = (view["reason"] or "") + " ".join(cp["reason"] or "" for cp in view["campaigns"])
        assert re.search(r"No space left|ENOSPC|space", reason), reason
        golden = list(v1.glob("workspaces/*/golden/*/*"))
        assert all((g / "input-record.json").is_file() for g in golden if not g.name.startswith("."))
        r = c.hfim("runs", "attach", sid, cwd=repo, log="sc16-attach.log")
        assert r.returncode != 0
        assert c.journal(repo, sid)["state"] == "failed"
    finally:
        os.environ.pop("HFIM_HOME", None)
        sh(["docker", "stop", *names], check=False)
        sh(["umount", str(v1)], check=False)
        v1.rmdir()
        if keep.exists():
            keep.rename(v1)
        sh(["docker", "start", *names])
        wait_live("member1")


def test_two_members_same_benchmark(client, stack, first_run):
    member1 = Client("sc17", stack, member="member1")
    member1.entry("lab")
    repo = member1.repo()
    r = member1.hfim("run", "--on", "lab", "campaigns/fib.yaml", cwd=repo)
    assert r.returncode == 0, r.stdout[-2000:]
    sid = submitted_id(r.stdout)
    lws = Path(f"/srv/hfim/users/member1/v1/workspaces/{member1.journal(repo, sid)['workspace']}")
    ews = Path(f"/srv/hfim/users/labowner/v1/workspaces/{first_run['workspace']}")
    luid, _ = account_ids("member1")
    euid, _ = account_ids("labowner")
    for ws, uid in ((lws, luid), (ews, euid)):
        owners = {p.stat().st_uid for p in ws.rglob("*")}
        assert owners == {uid}, (ws, owners)
    lgold = {p.name for p in (lws / "golden" / "fibonacci").iterdir()}
    egold = {p.name for p in (ews / "golden" / "fibonacci").iterdir()}
    assert lgold and egold and lws.resolve() != ews.resolve()
    assert member1.api().submission(sid)["state"] == "succeeded"
    import pytest
    with pytest.raises(Exception) as e:
        member1.api().submission(first_run["sid"])              # not member1's
    assert "not_found" in str(e.value)


def test_same_member_two_clones(client):
    keys, spaces = [], []
    for name in ("sc18a", "sc18b"):
        repo = client.repo(name)
        rel = campaign(repo, "one", num_injections=1)
        r = client.hfim("run", "--on", "lab", rel, cwd=repo)
        assert r.returncode == 0, r.stdout[-2000:]
        sid = submitted_id(r.stdout)
        spaces.append(client.journal(repo, sid)["workspace"])
        keys.append(client.api().submission(sid)["campaigns"][0]["keys"])
    assert spaces[0] != spaces[1]
    assert keys[0]["build"] == keys[1]["build"] and keys[0]["golden"] == keys[1]["golden"]


def test_second_submission_same_snapshot_while_the_first_runs(client):
    repo = client.repo("sc19")
    rel = campaign(repo, "four", num_injections=4)
    r1 = client.hfim("run", "--on", "lab", rel, "--detach", cwd=repo)
    r2 = client.hfim("run", "--on", "lab", rel, "--detach", cwd=repo)
    assert r1.returncode == 0 and r2.returncode == 0, r1.stdout + r2.stdout
    s1, s2 = submitted_id(r1.stdout), submitted_id(r2.stdout)
    api = client.api()
    v1, v2 = wait_state(api, s1), wait_state(api, s2)
    assert v1["state"] == v2["state"] == "succeeded"
    j1, j2 = client.journal(repo, s1), client.journal(repo, s2)
    assert j1["snapshot"] == j2["snapshot"] and j1["workspace"] == j2["workspace"]
    runs = Path(f"/srv/hfim/users/labowner/v1/workspaces/{j1['workspace']}/runs")
    assert (runs / s1).is_dir() and (runs / s2).is_dir()
    assert v1["campaigns"][0]["keys"] == v2["campaigns"][0]["keys"]
    log = _server_log(api, s2)
    assert "reuse: golden" in log and "measure a new Golden" not in log, log[-3000:]
    assert "reuse: build" in log


def test_second_submission_with_an_edited_file_while_the_first_runs(client):
    repo = client.repo("sc20")
    rel = campaign(repo, "four", num_injections=4)
    r1 = client.hfim("run", "--on", "lab", rel, "--detach", cwd=repo)
    s1 = submitted_id(r1.stdout)
    main = repo / "benchmarks" / "fibonacci" / "main.c"
    main.write_text(main.read_text() + "/* sc20 */\n")
    r2 = client.hfim("run", "--on", "lab", rel, "--detach", cwd=repo)
    s2 = submitted_id(r2.stdout)
    api = client.api()
    v1, v2 = wait_state(api, s1), wait_state(api, s2)
    assert v1["state"] == v2["state"] == "succeeded"
    assert v1["campaigns"][0]["keys"]["build"] != v2["campaigns"][0]["keys"]["build"]
    j1 = client.journal(repo, s1)
    ws = Path(f"/srv/hfim/users/labowner/v1/workspaces/{j1['workspace']}")
    mh = j1["snapshot"]["manifest_hash"].split(":", 1)[1]
    manifest = json.loads((ws / "snapshots" / f"{mh}.json").read_text())
    assert tree_hashes(ws / "runs" / s1) == {f["path"]: f["hash"] for f in manifest["files"]}
    assert not (ws / "runs" / s1 / "benchmarks" / "fibonacci" / "main.c").read_text() \
        .endswith("/* sc20 */\n")


def test_batch_of_12_entries(client):
    repo = client.repo("sc22")
    entry = yaml.safe_load((repo / "campaigns" / "fib.yaml").read_text())
    entry["num_injections"] = 1
    (repo / "campaigns" / "batch12.yaml").write_text(yaml.safe_dump(
        {"defaults": entry, "campaigns": [{"seed": 100 + i} for i in range(12)]}))
    commit_all(repo, "batch")
    r = client.hfim("run", "--on", "lab", "campaigns/batch12.yaml", cwd=repo,
                    log="sc22-run.log")
    assert r.returncode == 0, r.stdout[-3000:]
    sid = submitted_id(r.stdout)
    view = client.api().submission(sid)
    cids = [c["campaign_id"] for c in view["campaigns"]]
    goldens = {c["golden_key"] for c in view["campaigns"]}
    edges = sorted([(j["started_at"], 1) for j in view["jobs"] if j["kind"] == "inject"]
                   + [(j["ended_at"], -1) for j in view["jobs"] if j["kind"] == "inject"])
    cur = peak = 0
    for _, d in edges:
        cur += d
        peak = max(peak, cur)
    save_json("sc22-batch.json", {"submission": sid, "campaigns": cids, "goldens": sorted(goldens),
                                  "peak_parallel_injections": peak, "jobs": view["jobs"]})
    assert len(cids) == 12 and len(set(cids)) == 12
    assert len(goldens) == 1
    for cid in cids:
        assert (repo / "results" / cid / "injections.csv").is_file()
    assert peak >= 2                                  # entries ran at the same time


def test_no_zephyr_base_in_the_container(client):
    repo = client.repo("sc23")
    (repo / "benchmarks" / "zephyr_hello" / "src").mkdir(parents=True)
    (repo / "benchmarks" / "zephyr_hello" / "prj.conf").write_text("CONFIG_PRINTK=y\n")
    (repo / "benchmarks" / "zephyr_hello" / "src" / "main.c").write_text("int main(void){return 0;}\n")
    # What to compare comes with the fixture campaign's include.
    rel = campaign(repo, "zephyr", benchmark="zephyr_hello", num_injections=1,
                   elf_path="build/zephyr_hello/zephyr_hello.elf")
    assert not (repo / "build").exists()
    r = client.hfim("run", "--on", "lab", rel, cwd=repo, log="sc23-run.log")
    assert r.returncode != 0
    sid = submitted_id(r.stdout)
    view = client.api().submission(sid)
    assert view["state"] == "failed"
    reason = view["campaigns"][0]["reason"]
    assert "set ZEPHYR_BASE" in reason and "neither" in reason, reason
    assert "set ZEPHYR_BASE" in r.stdout                         # the client printed it
    snap = client.journal(repo, sid)["snapshot"]["manifest_hash"].split(":", 1)[1]
    ws = Path(f"/srv/hfim/users/labowner/v1/workspaces/{client.journal(repo, sid)['workspace']}")
    files = json.loads((ws / "snapshots" / f"{snap}.json").read_text())["files"]
    assert not any(f["path"].startswith("build/") for f in files)


def test_a_backend_flag_without_inject_index(client):
    """gem5 has no --inject-index path: its campaign is one Campaign Job."""
    repo = client.repo("sc24")
    # The fixture's injection_mode: icount is refused on gem5 (no
    # instruction-count clock there); unstated, it resolves to timer.
    rel = campaign(repo, "gem5", simulator_backend="gem5", num_injections=2,
                   injection_mode=None)
    r = client.hfim("run", "--on", "lab", rel, cwd=repo, log="sc24-run.log")
    sid = submitted_id(r.stdout)
    view = client.api().submission(sid)
    assert view["campaigns"][0]["job_shape"] == "campaign"
    assert not any(j["kind"] == "inject" for j in view["jobs"]), view["jobs"]
    assert view["state"] in ("failed", "succeeded")
    ok = client.api().submission(submitted_id(client.hfim(
        "run", "--on", "lab", campaign(repo, "q", num_injections=1), cwd=repo).stdout))
    assert ok["campaigns"][0]["job_shape"] == "injections"


class _Proxy:
    """An HTTP forward proxy for plain http, one request per connection,
    that records each request line (scenario 25: a Site with a proxy)."""

    def __init__(self):
        self.lines, self.sock = [], socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(64)
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _one(self, conn):
        try:
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                data += chunk
            head, body = data.split(b"\r\n\r\n", 1)
            lines = head.decode("latin-1").split("\r\n")
            method, target, version = lines[0].split(" ", 2)
            self.lines.append(f"{method} {target}")
            from urllib.parse import urlsplit
            u = urlsplit(target)
            headers = [h for h in lines[1:] if not h.lower().startswith(("connection:",
                                                                         "proxy-connection:"))]
            length = next((int(h.split(":", 1)[1]) for h in headers
                           if h.lower().startswith("content-length:")), 0)
            while len(body) < length:
                body += conn.recv(65536)
            up = socket.create_connection((u.hostname, u.port or 80))
            path = u.path + (f"?{u.query}" if u.query else "")
            up.sendall((f"{method} {path} {version}\r\n" + "\r\n".join(headers)
                        + "\r\nConnection: close\r\n\r\n").encode("latin-1") + body)
            while True:
                chunk = up.recv(65536)
                if not chunk:
                    break
                conn.sendall(chunk)
            up.close()
        finally:
            conn.close()

    def close(self):
        self.sock.close()


def test_a_proxy_in_the_container(client):
    proxy = _Proxy()
    try:
        client.entry("lab-proxy", proxy=f"http://127.0.0.1:{proxy.port}")
        repo = client.repo("sc25")
        rel = campaign(repo, "one", num_injections=1)
        r = client.hfim("run", "--on", "lab-proxy", rel, cwd=repo, log="sc25-run.log")
        assert r.returncode == 0, r.stdout[-3000:]
        sid = submitted_id(r.stdout)
        save("sc25-proxy.txt", "\n".join(proxy.lines))
        seen = " ".join(proxy.lines)
        for path in ("/v1/info", "/v1/preflight", "/v1/submissions", f"/v1/submissions/{sid}/events",
                     f"/v1/submissions/{sid}/campaigns/"):
            assert f"{ENDPOINT}{path}" in seen, (path, proxy.lines)
        cid = client.journal(repo, sid)["campaigns"][0]["campaign_id"]
        assert (repo / "results" / cid / "injections.csv").is_file()
    finally:
        proxy.close()
