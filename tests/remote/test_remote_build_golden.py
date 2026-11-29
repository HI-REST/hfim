# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""`hfim build --on`, `hfim golden --on` and `hfim golden list --on`
against the fake Gateway, and the location rule of `hfim build` and
`hfim golden` here."""
import json
import os
import shutil

import pytest

from .conftest import adapter_entry, fixed_service_kw


def _setup(gateway, member, tmp_path, monkeypatch, name="b"):
    from tests.artifacts.realrepo import RealRepo
    base = tmp_path / name
    shutil.rmtree(base, ignore_errors=True)
    base.mkdir(parents=True)
    r = RealRepo(base, monkeypatch, kind="template")
    member.write_servers({"lab": adapter_entry("direct", gateway, member)})
    gateway.reset()
    monkeypatch.chdir(r.root)
    return r


def _posted(gateway):
    return [r["body"] for r in gateway.requests
            if r["method"] == "POST" and r["path"] == "/v1/submissions"]


@pytest.mark.parametrize("command", ["build", "golden"])
def test_build_and_golden_on_a_server_submit_their_command(command, gateway, member, tmp_path,
                                                            monkeypatch):
    from fim.remote.commands import build_or_golden_remote
    from fim.remote.journal import FileJournal
    r = _setup(gateway, member, tmp_path, monkeypatch)
    out = []
    target = "benchmarks/app" if command == "build" else "app"
    rc = build_or_golden_remote("lab", command, target, ["--config", str(r.path())],
                                out=out.append, service_kw=fixed_service_kw(r.root))
    assert rc == 0, out
    (body,) = _posted(gateway)
    assert body["command"] == command
    assert [c["config_path"] for c in body["campaigns"]] == ["campaigns/c.yaml"]
    # No campaign directory comes back: what the Server made stays there.
    assert not any("/manifest" in q["path"] or "/files/" in q["path"] for q in gateway.requests)
    assert not (r.root / "results").exists()
    text = "\n".join(out)
    assert "stay on lab" in text and "build fedcba9876543210" in text
    assert ("golden 0123456789abcdef" in text) == (command == "golden")
    sub = FileJournal(r.root).load(body["submission_id"])
    assert sub.command == command and sub.state == "succeeded"


def test_build_on_finds_the_one_campaign_of_the_benchmark(gateway, member, tmp_path,
                                                          monkeypatch):
    from fim.remote.commands import build_or_golden_remote
    r = _setup(gateway, member, tmp_path, monkeypatch)
    out = []
    rc = build_or_golden_remote("lab", "build", "benchmarks/app", [], out=out.append,
                                service_kw=fixed_service_kw(r.root))
    assert rc == 0, out
    assert _posted(gateway)[0]["campaigns"][0]["config_path"] == "campaigns/c.yaml"

    r.campaign("d", num_injections=3)
    gateway.reset()
    out = []
    rc = build_or_golden_remote("lab", "golden", "app", [], out=out.append,
                                service_kw=fixed_service_kw(r.root))
    assert rc == 2 and gateway.requests == [], out
    assert "campaigns/c.yaml, campaigns/d.yaml" in out[0] and "--config" in out[1]


def test_build_on_refuses_flags_it_does_not_read(gateway, member, tmp_path, monkeypatch):
    from fim.remote.commands import build_or_golden_remote
    r = _setup(gateway, member, tmp_path, monkeypatch)
    out = []
    rc = build_or_golden_remote("lab", "golden", "app", ["--arch", "aarch64"], out=out.append,
                                service_kw=fixed_service_kw(r.root))
    assert rc == 2 and gateway.requests == []
    assert "--arch aarch64" in out[0]


def test_a_server_without_the_command_refuses_it(gateway, member, tmp_path, monkeypatch):
    from fim.remote.commands import build_or_golden_remote
    r = _setup(gateway, member, tmp_path, monkeypatch)
    gateway.commands = {"run"}
    out = []
    rc = build_or_golden_remote("lab", "golden", "app", [], out=out.append,
                                service_kw=fixed_service_kw(r.root))
    assert rc == 1
    assert any("command_unsupported" in line or "not 'golden'" in line for line in out), out


def test_runs_fetch_of_a_golden_submission_fetches_nothing(gateway, member, tmp_path,
                                                            monkeypatch):
    from fim.remote.commands import build_or_golden_remote, cmd_runs
    r = _setup(gateway, member, tmp_path, monkeypatch)
    rc = build_or_golden_remote("lab", "golden", "app", [], out=lambda _: None,
                                service_kw=fixed_service_kw(r.root))
    assert rc == 0
    sid = _posted(gateway)[0]["submission_id"]
    gateway.requests.clear()
    out = []
    assert cmd_runs(["fetch", sid], out=out.append) == 0
    assert "nothing to fetch" in out[0]
    assert not any("/manifest" in q["path"] for q in gateway.requests)


def test_golden_list_on_a_server(gateway, member, tmp_path, monkeypatch):
    from fim.remote.commands import golden_list_remote
    from fim.remote.submit import client_id, workspace_name
    r = _setup(gateway, member, tmp_path, monkeypatch)
    ws = workspace_name(r.root, client_id())
    gateway.goldens[ws] = [
        {"benchmark": "app", "key": "0123456789abcdef", "bytes": 2048,
         "campaigns": [{"campaign_id": "c_20261013_1", "submission_id": "s1",
                        "at": "2026-10-13T21:50:50Z"}]},
        {"benchmark": "app", "key": "aaaaaaaaaaaaaaaa", "bytes": 1024, "campaigns": []}]
    out = []
    assert golden_list_remote("lab", out=out.append) == 0
    assert out[0] == "app:"
    assert "0123456789abcdef" in out[1] and "c_20261013_1" in out[1] \
        and "2026-10-13T21:50:50Z" in out[1]
    assert "campaigns: none" in out[2] and "last use: never" in out[2]
    assert out[-1].startswith("total ") and "2 Golden(s) on lab" in out[-1]
    (req,) = gateway.requests
    assert req["method"] == "GET" and req["path"] == f"/v1/workspaces/{ws}/goldens"

    gateway.goldens.clear()
    out = []
    assert golden_list_remote("lab", out=out.append) == 0
    assert out[0].startswith("no Goldens of ")


def test_cli_golden_list_on_goes_to_the_server(gateway, member, tmp_path, monkeypatch):
    import fim.cli
    from fim.remote import commands
    _setup(gateway, member, tmp_path, monkeypatch)
    seen = []
    monkeypatch.setattr(commands, "golden_list_remote", lambda name: seen.append(name) or 0)
    assert fim.cli.main(["golden", "list", "--on", "lab"]) == 0
    assert seen == ["lab"]


@pytest.mark.parametrize("command", ["build", "golden"])
def test_cli_build_and_golden_follow_the_location_choice(command, gateway, member, tmp_path,
                                                         monkeypatch):
    """`--on` and HFIM_ON send them to a Server; `--local` and no choice keep
    the 1.11.12 local route, which opens no connection."""
    import fim.cli
    from fim.remote import commands
    _setup(gateway, member, tmp_path, monkeypatch)
    remote, local = [], []
    detached = []
    monkeypatch.setattr(commands, "build_or_golden_remote",
                        lambda machine, cmd, target, rest, **kw: detached.append(
                            kw.get("detach")) or remote.append((machine, cmd, target, rest)) or 0)
    monkeypatch.setattr(fim.cli, "_build_local", lambda a: local.append(("build", a.rest)) or 0)
    monkeypatch.setattr(fim.cli, "_golden_local",
                        lambda a: local.append(("golden", a.rest)) or 0)
    target = "benchmarks/app" if command == "build" else "app"
    assert fim.cli.main([command, target, "--on", "lab", "--config", "campaigns/c.yaml",
                         "--detach"]) == 0
    assert remote == [("lab", command, target, ["--config", "campaigns/c.yaml"])]
    assert detached == [True]
    monkeypatch.setenv("HFIM_ON", "lab")
    assert fim.cli.main([command, target]) == 0
    assert remote[-1] == ("lab", command, target, [])
    assert fim.cli.main([command, target, "--local", "--config", "x.yaml"]) == 0
    monkeypatch.delenv("HFIM_ON")
    assert fim.cli.main([command, target]) == 0
    assert local == [(command, ["--config", "x.yaml"]), (command, [])]
    assert len(remote) == 2 and gateway.requests == [] and detached == [True, False]


def test_prepare_build_only_builds_and_measures_nothing(repo, monkeypatch):
    """`hfim prepare --build-only` (the `build` Submission on a Server): the
    build action runs, the Golden and the Checkpoint actions do not."""
    import fim.cli
    calls = []
    real_build = fim.cli._build_local
    monkeypatch.setattr(fim.cli, "_build_local", lambda a: calls.append("build") or real_build(a))
    monkeypatch.setattr(fim.cli, "_golden_local", lambda a: calls.append("golden") or 0)
    monkeypatch.chdir(repo.root)
    rc = fim.cli._prepare_campaign(str(repo.path()), build=True, golden=True, build_only=True)
    assert rc == 0
    assert calls == ["build"]
    assert (repo.root / repo.elf).is_file()
