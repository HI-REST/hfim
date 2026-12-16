# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Attach and Fetch on the Local Machine, and the Follower's reconnect and give-up rules."""
import os

import pytest

from fim.remote.fetch import Fetcher
from fim.remote.journal import FileJournal

from .conftest import adapter_entry, submit_once


class _CtrlC(list):
    def __init__(self, when):
        super().__init__()
        self.when = when

    def append(self, line):
        super().append(line)
        if self.when(line):
            raise KeyboardInterrupt


def test_ctrl_c_changes_no_submission_state(gateway, member, tmp_path, monkeypatch):
    out = _CtrlC(lambda line: line.startswith("[app_"))
    run = submit_once(gateway, member, adapter_entry("direct", gateway, member),
                      tmp_path / "c", monkeypatch, out=out)
    assert run["rc"] == 130
    events = [i for i, r in enumerate(gateway.requests) if r["path"].endswith("/events")]
    assert len(events) == 1
    after = gateway.requests[events[0] + 1:]
    assert after == []                                      # no cancel, nothing else
    assert not [r for r in gateway.requests if r["path"].endswith("/cancel")]
    sub = FileJournal(run["repo"].root).list()[0]
    assert sub.state not in ("cancelled",)
    assert any("hfim runs attach" in l for l in out)
    assert not (run["repo"].root / "results").exists()      # no Fetch either


def _published(gateway, member, tmp_path, monkeypatch, name="f"):
    run = submit_once(gateway, member, adapter_entry("direct", gateway, member),
                      tmp_path / name, monkeypatch)
    assert run["rc"] == 0, run["out"]
    return run


def test_fetch_never_overwrites(gateway, member, tmp_path, monkeypatch):
    run = _published(gateway, member, tmp_path, monkeypatch)
    root = run["repo"].root
    journal = FileJournal(root)
    sub = journal.list()[0]
    cid = sub.campaigns[0].campaign_id
    dest = root / "results" / cid
    before = {p: p.read_bytes() for p in dest.rglob("*") if p.is_file()}

    # Same content: skipped, nothing written.
    from fim.remote.submit import Connection
    from fim.remote.servers import load
    with Connection(load().get("lab")) as conn:
        report = Fetcher(root, journal, out=lambda l: None).fetch(conn.api(), sub)
    assert report.same == {cid: dest} and report.published == {}
    assert {p: p.read_bytes() for p in dest.rglob("*") if p.is_file()} == before

    # Other content in one file: the campaign is not fetched, no byte changes.
    (dest / "summary.json").write_text("{\"edited\": true}")
    edited = {p: p.read_bytes() for p in dest.rglob("*") if p.is_file()}
    with Connection(load().get("lab")) as conn:
        report = Fetcher(root, journal, out=lambda l: None).fetch(conn.api(), sub)
    assert report.conflicts == {cid: str(dest)} and not report.ok
    assert {p: p.read_bytes() for p in dest.rglob("*") if p.is_file()} == edited
    # A file at the destination path is never replaced by a directory.
    other = root / "results" / "x"
    other.write_text("a file")
    sub.campaigns[0].output_dir = "results/x/.."  # unsafe output dirs are refused
    with Connection(load().get("lab")) as conn:
        report = Fetcher(root, journal, out=lambda l: None).fetch(conn.api(), sub)
    assert report.failed and other.read_text() == "a file"


def test_fetch_publishes_with_one_rename(gateway, member, tmp_path, monkeypatch):
    import fim.remote.fetch as fetch_mod
    renames = []
    real_rename = os.rename

    def spy(src, dst):
        renames.append((str(src), str(dst)))
        return real_rename(src, dst)

    monkeypatch.setattr(fetch_mod.os, "rename", spy)
    from fim.remote.api import ApiClient
    real_download = ApiClient.download
    seen_dest = []

    def download(self, sid, cid, rel, dest):
        # While files arrive, nothing exists at the published path.
        seen_dest.append((dest, (tmp_path / "r" / "repo" / "results" / cid).exists()))
        return real_download(self, sid, cid, rel, dest)

    monkeypatch.setattr(ApiClient, "download", download)
    run = submit_once(gateway, member, adapter_entry("direct", gateway, member),
                      tmp_path / "r", monkeypatch)
    assert run["rc"] == 0, run["out"]
    root = run["repo"].root
    cid = FileJournal(root).list()[0].campaigns[0].campaign_id
    camp = [(s, d) for s, d in renames if d.endswith(f"/results/{cid}")]
    assert len(camp) == 1
    src, dst = camp[0]
    assert "/.hfim/local/incoming/" in src and src.endswith(f"/{cid}")
    assert seen_dest and not any(exists for _, exists in seen_dest)
    assert all("/.hfim/local/incoming/" in str(d) for d, _ in seen_dest)
    assert (root / "results" / cid / "logs" / "campaign.log").is_file()


def test_fetch_into_existing_campaign_directory(gateway, member, tmp_path, monkeypatch):
    """The campaign directory exists with other content: refusal for that
    campaign, the incoming copy kept, the path named."""
    from fim.remote.commands import cmd_runs
    run = submit_once(gateway, member, adapter_entry("direct", gateway, member),
                      tmp_path / "s", monkeypatch, no_fetch=True)
    assert run["rc"] == 0, run["out"]
    root = run["repo"].root
    sub = FileJournal(root).list()[0]
    cid = sub.campaigns[0].campaign_id
    dest = root / "results" / cid
    dest.mkdir(parents=True)
    (dest / "notes.txt").write_text("mine")
    monkeypatch.chdir(root)
    out = []
    assert cmd_runs(["fetch", sub.submission_id[:12]], out=out.append) == 1
    text = "\n".join(out)
    assert str(dest) in text and "other content" in text
    incoming = root / ".hfim" / "local" / "incoming" / sub.submission_id / cid
    assert (incoming / "summary.json").is_file()
    assert sorted(p.name for p in dest.iterdir()) == ["notes.txt"]
    assert FileJournal(root).load(sub.submission_id).fetched == {}


def test_follower_reconnects_without_loss_or_repeat(gateway, member, tmp_path, monkeypatch):
    """The stream breaks twice; the Follower closes the route, opens it
    again and resumes from its cursor (Last-Event-ID)."""
    gateway.break_stream_after = [2, 3]
    out = []
    run = submit_once(gateway, member, adapter_entry("command", gateway, member),
                      tmp_path / "f", monkeypatch, out=out,
                      follower_kw={"sleep": lambda s: None})
    assert run["rc"] == 0, out
    attaches = [r for r in gateway.requests if r["path"].endswith("/events")]
    assert [a["headers"].get("Last-Event-ID") for a in attaches] == [None, "2", "5"]
    printed = [l for l in out if l.startswith(("[app_", "building", "[submission]", "submission "))
               or l.endswith("injection 10/10")]
    script = gateway.submissions[next(iter(gateway.submissions))]["events"]
    assert len(printed) == len(script)
    assert len([l for l in out if "lost the route" in l]) == 2


def test_follower_gives_up_with_75(gateway, member, tmp_path, monkeypatch):
    clock = {"t": 0.0}

    def sleep(s):
        clock["t"] += s

    gateway.break_stream_after = [1] + [0] * 50
    out = []
    run = submit_once(gateway, member, adapter_entry("direct", gateway, member),
                      tmp_path / "g", monkeypatch, out=out,
                      follower_kw={"sleep": sleep, "monotonic": lambda: clock["t"],
                                   "budget": 60})
    assert run["rc"] == 75
    assert any("hfim runs attach" in l for l in out)
    assert clock["t"] >= 60
    waits = [r for r in gateway.requests if r["path"].endswith("/events")]
    assert 3 <= len(waits) <= 10            # 1, 2, 4, 8, 16, 30 s ... not a tight loop


@pytest.mark.parametrize("keepalive, rc", [(True, 0), (False, 75)])
def test_a_keepalive_ends_the_lost_time(gateway, member, tmp_path, monkeypatch, keepalive, rc):
    """A long run prints nothing between two short drops more than the budget
    apart. The route worked in between, and its keep-alives say so."""
    clock = {"t": 0.0}

    def sleep(_s):
        clock["t"] += 40

    gateway.break_stream_after = [1, 0, 0, 0, 0]
    gateway.keepalive = keepalive
    out = []
    run = submit_once(gateway, member, adapter_entry("direct", gateway, member),
                      tmp_path / "k", monkeypatch, out=out,
                      follower_kw={"sleep": sleep, "monotonic": lambda: clock["t"],
                                   "budget": 60})
    assert run["rc"] == rc, out
    assert any("no route for 60 s" in line for line in out) == (rc == 75)
    assert not any("keep-alive" in line for line in out)


def test_events_yield_keepalives_only_when_asked(gateway, member, tmp_path, monkeypatch):
    """ApiClient.events() keeps its contract: every event has an id unless
    the caller asks for the keep-alives."""
    from fim.remote.api import KEEPALIVE
    from fim.remote.servers import load
    from fim.remote.submit import Connection
    run = _published(gateway, member, tmp_path, monkeypatch, name="e")
    sid = FileJournal(run["repo"].root).list()[0].submission_id
    gateway.keepalive = True
    with Connection(load().get("lab")) as conn:
        plain = list(conn.api().events(sid))
        asked = list(conn.api().events(sid, keepalives=True))
    assert plain and all(ev.id is not None for ev in plain)
    assert [ev.event for ev in asked].count(KEEPALIVE) == 1
    assert [ev for ev in asked if ev.event != KEEPALIVE] == plain
