# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The user journeys of remote runs against the loopback stack, with the
`hfim` command a Member types."""
import json
import os
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import yaml

from .conftest import (Client, ENDPOINT, campaign, save_json, submitted_id, wait_line,
                       wait_state)


def test_declare_a_server_then_the_first_campaign(stack):
    c = Client("rj1", stack)
    repo = c.repo()
    r = c.hfim("remote", "add", "lab", "--api", ENDPOINT, "--transport", "direct",
               "--credential", "token", "--set", f"credential.file={c.token_file}",
               cwd=repo, log="rj1-remote-add.log")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "route      ok" in r.stdout and "core       ok" in r.stdout, r.stdout
    assert c.hfim("remote", "use", "lab", cwd=repo).returncode == 0
    assert not (repo / "results").exists()
    r = c.hfim("run", "campaigns/fib.yaml", cwd=repo, log="rj1-run.log")
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-2000:]
    sid = submitted_id(r.stdout)
    j = c.journal(repo, sid)
    cid = j["campaigns"][0]["campaign_id"]
    out = repo / "results" / cid
    for name in ("injections.csv", "provenance.json", "metadata.json", "report.tsv"):
        assert (out / name).is_file(), sorted(p.name for p in out.iterdir())
    rows = (out / "injections.csv").read_text().strip().splitlines()
    assert len(rows) == 1 + 4        # the campaign's num_injections
    assert (repo / "logs" / "server" / "lab" / f"{sid}.log").is_file()


def test_edit_a_benchmark_and_run_again(client, first_run):
    repo = first_run["repo"]
    before = first_run["view"]["campaigns"][0]["keys"]
    main = repo / "benchmarks" / "fibonacci" / "main.c"
    main.write_text(main.read_text().replace("#define N 64", "#define N 63"))
    r = client.hfim("run", "--on", "lab", "campaigns/fib.yaml", cwd=repo, log="rj2-run.log")
    assert r.returncode == 0, r.stdout[-3000:]
    view = client.api().submission(submitted_id(r.stdout))
    after = view["campaigns"][0]["keys"]
    assert after["build"] != before["build"] and after["golden"] != before["golden"]
    golden = Path(f"/srv/hfim/users/labowner/v1/workspaces/{first_run['workspace']}/golden/fibonacci")
    assert (golden / before["golden"] / "input-record.json").is_file()   # the old one stays
    assert (golden / after["golden"] / "input-record.json").is_file()
    main.write_text(main.read_text().replace("#define N 63", "#define N 64"))


def test_switch_the_location(client, first_run):
    repo = client.repo("rj3")
    client.hfim("remote", "use", "lab", cwd=repo)
    on = client.hfim("run", "campaigns/fib.yaml", "--explain", cwd=repo)
    assert "location: Server lab (from repository)" in on.stdout, on.stdout
    assert "nothing was sent" in on.stdout
    before = len(client.api().submissions(200))
    local = client.hfim("run", "--local", "campaigns/fib.yaml", "--explain", cwd=repo)
    assert "location: the Local Machine (from flag)" in local.stdout, local.stdout
    assert "route:" not in local.stdout
    assert client.hfim("remote", "use", "local", cwd=repo).returncode == 0
    again = client.hfim("run", "campaigns/fib.yaml", "--explain", cwd=repo)
    assert "location: the Local Machine (from repository)" in again.stdout, again.stdout
    assert len(client.api().submissions(200)) == before      # nothing reached the Server
    prov = json.loads((first_run["repo"] / "results" / first_run["cid"]
                       / "provenance.json").read_text())
    assert prov["campaign_machine"]["machine"] == client.api().info()["server_name"]


def test_long_campaign_the_connection_drops(client):
    repo = client.repo("rj4")
    rel = campaign(repo, "long", num_injections=6)
    proc = client.spawn("run", "--on", "lab", rel, cwd=repo)
    lines = wait_line(proc, "submitted ")
    sid = submitted_id("\n".join(lines))
    wait_line(proc, "injection 1/6")
    os.killpg(proc.pid, signal.SIGINT)           # Ctrl-C: detach, never cancel
    rest = proc.communicate(timeout=60)[0]
    assert proc.returncode == 130, rest
    assert client.api().submission(sid)["state"] not in ("cancelled",)
    view = wait_state(client.api(), sid)
    assert view["state"] == "succeeded"
    r = client.hfim("runs", "attach", "--latest", cwd=repo, log="rj4-attach.log")
    assert r.returncode == 0, r.stdout[-3000:]
    cid = client.journal(repo, sid)["campaigns"][0]["campaign_id"]
    assert (repo / "results" / cid / "injections.csv").is_file()


def test_batch_of_campaigns(client):
    repo = client.repo("rj5")
    entry = yaml.safe_load((repo / "campaigns" / "fib.yaml").read_text())
    entry["num_injections"] = 1
    (repo / "campaigns" / "sweep.yaml").write_text(yaml.safe_dump(
        {"defaults": entry, "campaigns": [{"seed": 11}, {"seed": 12}, {"seed": 13}]}))
    r = client.hfim("run", "--on", "lab", "campaigns/sweep.yaml", cwd=repo,
                    log="rj5-batch.log")
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-1000:]
    sid = submitted_id(r.stdout)
    j = client.journal(repo, sid)
    cids = [c["campaign_id"] for c in j["campaigns"]]
    assert len(cids) == 3 and len(set(cids)) == 3
    for cid in cids:
        assert (repo / "results" / cid / "injections.csv").is_file()
    view = client.api().submission(sid)
    assert len({c["golden_key"] for c in view["campaigns"]}) == 1


def test_status_of_my_campaigns(client, first_run):
    repo = first_run["repo"]
    r = client.hfim("runs", cwd=repo)
    assert first_run["sid"] in r.stdout and "succeeded" in r.stdout, r.stdout
    r = client.hfim("runs", "--all", cwd=repo)
    assert first_run["sid"] in r.stdout, r.stdout
    r = client.hfim("runs", "show", first_run["sid"][:-2], cwd=repo)
    assert r.returncode == 0 and first_run["view"]["campaigns"][0]["golden_key"] in r.stdout


def test_fetch_results(client):
    repo = client.repo("rj7")
    rel = campaign(repo, "one", num_injections=1)
    r = client.hfim("run", "--on", "lab", rel, "--no-fetch", cwd=repo)
    assert r.returncode == 0, r.stdout[-2000:]
    sid = submitted_id(r.stdout)
    cid = client.journal(repo, sid)["campaigns"][0]["campaign_id"]
    assert not (repo / "results" / cid).exists()
    assert client.hfim("runs", "fetch", sid, cwd=repo).returncode == 0
    files = sorted(p.relative_to(repo).as_posix() for p in (repo / "results" / cid).rglob("*"))
    assert f"results/{cid}/injections.csv" in files
    again = client.hfim("runs", "fetch", sid, cwd=repo)
    assert again.returncode == 0 and "same content" in again.stdout
    (repo / "results" / cid / "injections.csv").write_text("changed\n")
    clash = client.hfim("runs", "fetch", sid, cwd=repo)
    assert clash.returncode == 1 and "exists with other content" in clash.stdout
    assert (repo / "results" / cid / "injections.csv").read_text() == "changed\n"


def test_compare_a_local_result_with_a_server_result(first_run):
    prov = json.loads((first_run["repo"] / "results" / first_run["cid"]
                       / "provenance.json").read_text())
    keys = prov["artifacts"]
    for kind in ("build", "golden", "campaign"):
        assert keys.get(f"{kind}_key"), keys
    assert keys["golden_key"] == first_run["view"]["campaigns"][0]["golden_key"]
    machine = prov["campaign_machine"]
    assert machine["snapshot_identity"] == first_run["journal"]["snapshot"]
    assert machine["core_identity"] and machine["submission_id"] == first_run["sid"]
    fps = {(f["category"], f["name"]) for f in keys["records"]["build"]["fingerprints"]}
    assert any(cat == "toolchain" or cat.startswith("build") for cat, _ in fps), fps


def test_cancel(client):
    repo = client.repo("rj9")
    r = client.hfim("run", "--on", "lab", "campaigns/fib.yaml", "--detach", cwd=repo)
    assert r.returncode == 0, r.stdout
    sid = submitted_id(r.stdout)
    c = client.hfim("runs", "cancel", sid, cwd=repo)
    assert c.returncode == 0 and f"{sid}: cancelled" in c.stdout, c.stdout
    view = client.api().submission(sid)
    assert view["state"] == "cancelled"
    assert all(cp["state"] == "cancelled" for cp in view["campaigns"])
    assert client.journal(repo, sid)["state"] == "cancelled"


class _Telegram(BaseHTTPRequestHandler):
    sent = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = parse_qs(self.rfile.read(n).decode())
        _Telegram.sent.append({"path": self.path, "chat_id": body.get("chat_id", [""])[0],
                               "text": body.get("text", [""])[0]})
        data = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def test_notification_when_a_long_submission_ends(stack):
    """The Server's Notifier sends one message per ended Submission to the
    target the Member set once; the bot token travels once, on stdin."""
    srv = ThreadingHTTPServer(("127.0.0.1", 18081), _Telegram)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        c = Client("rj11", stack, member="member1")
        c.entry("lab")
        repo = c.repo()
        r = c.hfim("remote", "notify", "lab", "--telegram", "--chat-id", "4242",
                   "--token-stdin", cwd=repo, input="bot-secret\n")
        assert r.returncode == 0, r.stdout + r.stderr
        rel = campaign(repo, "one", num_injections=1)
        r = c.hfim("run", "--on", "lab", rel, cwd=repo)
        assert r.returncode == 0, r.stdout[-2000:]
        sid = submitted_id(r.stdout)
        deadline = time.time() + 30
        while time.time() < deadline and not _Telegram.sent:
            time.sleep(0.5)
        save_json("rj11-telegram.json", _Telegram.sent)
        assert len(_Telegram.sent) == 1, _Telegram.sent
        msg = _Telegram.sent[0]
        assert msg["path"] == "/botbot-secret/sendMessage" and msg["chat_id"] == "4242"
        assert sid in msg["text"] and "succeeded" in msg["text"]
        assert "bot-secret" not in (repo / ".hfim" / "local" / "submissions" /
                                    f"{sid}.json").read_text()
    finally:
        srv.shutdown()
        srv.server_close()
