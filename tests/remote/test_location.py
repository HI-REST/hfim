# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Location Choice and the untouched local path."""
import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

from fim.remote.location import LocationChoice, resolve

ROOT = Path(__file__).resolve().parents[2]


def _no_network(monkeypatch):
    import socket
    calls = []

    def refuse(*a, **kw):
        calls.append(a)
        raise AssertionError("the local path opened a network connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    return calls


def _spy_local_path(monkeypatch):
    import fim.cli
    import fim.scripts.run_campaign
    seen = {}

    def prepare(campaign, build, golden, allow_stale=False, explain=False,
                resolved_path=None):
        seen["prepare"] = (campaign, build, golden, allow_stale, explain)
        seen["resolved"] = resolved_path
        return 0

    def run_main():
        seen["argv"] = list(sys.argv)
        return 0

    monkeypatch.setattr(fim.cli, "_prepare_campaign", prepare)
    monkeypatch.setattr(fim.scripts.run_campaign, "main", run_main)
    return seen


def test_no_network_and_unchanged_local_path(repo, member, monkeypatch):
    """No source selects a Server: hfim run takes the 1.11.12 route (plan,
    then run_campaign with the same arguments), opens no connection, and
    never loads the Server API client."""
    import fim.cli
    calls = _no_network(monkeypatch)
    seen = _spy_local_path(monkeypatch)
    campaign = str(repo.path())
    rc = fim.cli.main(["run", campaign, "--workers", "2", "--no-golden"])
    assert rc == 0
    assert seen["prepare"] == (campaign, True, False, False, False)
    # The run's one resolution goes to run_campaign.
    assert seen["argv"] == ["run_campaign", campaign, "--workers", "2",
                            "--resolved", seen["resolved"]]
    assert Path(seen["resolved"]).is_file()
    assert calls == []

    # In a fresh interpreter: the local path imports nothing of the Server
    # client (no ApiClient, no access adapter, no httpx).
    script = textwrap.dedent(f"""
        import json, socket, sys
        def refuse(*a, **k): raise SystemExit("network")
        socket.socket.connect = refuse
        socket.create_connection = refuse
        import fim.cli, fim.scripts.run_campaign
        fim.cli._prepare_campaign = lambda *a, **k: 0
        fim.scripts.run_campaign.main = lambda: 0
        rc = fim.cli.main(["run", {campaign!r}])
        print(json.dumps({{"rc": rc, "loaded": sorted(m for m in sys.modules
              if m.startswith(("fim.remote.api", "fim.remote.access", "fim.remote.submit",
                               "httpx")))}}))
    """)
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                          cwd=str(repo.root), env={**__import__("os").environ,
                                                   "PYTHONPATH": str(ROOT)})
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout.strip().splitlines()[-1])
    assert result == {"rc": 0, "loaded": []}


SOURCES = ["flag", "env", "repository", "user_default", "builtin"]


@pytest.mark.parametrize("winner", SOURCES)
def test_location_precedence(winner, tmp_path, monkeypatch, capsys):
    """Each source, with every lower source also set to another value:
    the first source with a value decides, and --explain names it."""
    repo = tmp_path / "repo"
    (repo / ".hfim" / "local").mkdir(parents=True)
    servers_file = tmp_path / "servers.yaml"
    values = {"flag": "s-flag", "env": "s-env", "repository": "s-repo",
              "user_default": "s-default"}
    active = SOURCES[SOURCES.index(winner):]
    env = {"HFIM_ON": values["env"]} if "env" in active else {}
    if "repository" in active:
        (repo / ".hfim" / "local" / "server").write_text(values["repository"] + "\n")
    if "user_default" in active:
        servers_file.write_text(yaml.safe_dump({"version": 1, "default": values["user_default"],
                                                "servers": {}}))
    choice = resolve(on=values["flag"] if winner == "flag" else None, env=env, repo=repo,
                     servers_file=servers_file)
    expected = values.get(winner, "local")
    assert choice == LocationChoice(expected, winner)
    assert resolve(local=True, env=env, repo=repo, servers_file=servers_file) == \
        LocationChoice("local", "flag")

    # --explain prints the machine and the source.
    import fim.cli
    monkeypatch.chdir(repo)
    (repo / "c.yaml").write_text("benchmark: app\n")
    monkeypatch.setenv("HFIM_SERVERS", str(servers_file))
    if env:
        monkeypatch.setenv("HFIM_ON", env["HFIM_ON"])
    else:
        monkeypatch.delenv("HFIM_ON", raising=False)
    monkeypatch.setattr(fim.cli, "_prepare_campaign", lambda *a, **k: 0)
    argv = ["run", "c.yaml", "--explain"] + (["--on", values["flag"]] if winner == "flag" else [])
    import fim.remote.commands as commands
    monkeypatch.setattr(commands, "run_remote", lambda name, *a, **k: 0)
    assert fim.cli.main(argv) == 0
    line = [l for l in capsys.readouterr().out.splitlines() if l.startswith("location:")]
    where = "the Local Machine" if expected == "local" else f"Server {expected}"
    assert line == [f"location: {where} (from {winner})"]


def test_unknown_server_stops_before_network(repo, member, monkeypatch, capsys):
    import fim.cli
    calls = _no_network(monkeypatch)
    member.write_servers({"lab": {"api": "https://hfim.example.org",
                                  "transport": {"kind": "direct"},
                                  "credential": {"kind": "none"}}})
    rc = fim.cli.main(["run", str(repo.path()), "--on", "nolab"])
    out = capsys.readouterr().out
    assert rc == 1
    assert "no Server named 'nolab'" in out and "lab" in out
    assert calls == []
    assert not (repo.root / ".hfim" / "local" / "submissions").exists()


def test_no_campaign_or_template_key_changes_location(repo, member, monkeypatch):
    """`server:`, `on:`, `location:` in a campaign file or in hfim.yaml are
    not read: the run stays on the Local Machine."""
    import fim.cli
    member.write_servers({"lab": {"api": "https://hfim.example.org",
                                  "transport": {"kind": "direct"},
                                  "credential": {"kind": "none"}}})
    for key in ("server", "on", "location", "campaign_machine"):
        repo.campaign(**{key: "lab"})
        repo.template[key] = "lab"
    repo.write_template()
    calls = _no_network(monkeypatch)
    seen = _spy_local_path(monkeypatch)
    import fim.remote.commands as commands
    monkeypatch.setattr(commands, "run_remote",
                        lambda *a, **k: pytest.fail("a campaign key chose a Server"))
    assert fim.cli.main(["run", str(repo.path())]) == 0
    assert "prepare" in seen and calls == []
    assert resolve(repo=repo.root, env={}, servers_file=member.servers_file).machine == "local"
