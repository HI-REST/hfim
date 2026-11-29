# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The template a repository came from is checked.

Its `core:` range stops run, golden, build, doctor and setup on a core
outside it, naming `hfim update <the highest release inside>`. doctor asks
the template whether it moved since the copy and keeps the answer; `hfim
run` repeats it in one line from that answer while it is younger than a
day, opening no socket for it, and its exit code never depends on it.
"""

import json
import os
import socket
import time

import pytest

from tests.install.conftest import run


@pytest.mark.parametrize("argv", [
    ("run", "campaigns/c.yaml"), ("golden", "app", "--config", "campaigns/c.yaml"),
    ("build", "benchmarks/app"), ("doctor",), ("setup",)])
def test_a_core_outside_the_template_range_stops_and_names_the_update(machine, capsys, argv,
                                                                        core_1_13):
    repo = machine.repository(core=">=1.14,<2")
    os.chdir(repo)
    before = machine.tree(repo, skip=(".hfim/local",))
    rc, out, _ = run(capsys, *argv)
    assert rc == 1
    assert "asks for hfim >=1.14,<2, and this is hfim 1.13.0" in out
    assert "`hfim update v1.14.2`" in out
    assert machine.tree(repo, skip=(".hfim/local",)) == before     # nothing built or run


def test_no_release_inside_the_range_names_the_development_version(machine, capsys):
    repo = machine.repository(core=">=3,<4")
    os.chdir(repo)
    rc, out, _ = run(capsys, "build", "benchmarks/app")
    assert rc == 1
    assert "No hfim release is inside >=3,<4 yet (the latest is v2.0.0)" in out
    assert "`hfim update main`" in out


def _moved(machine, n):
    for i in range(n):
        machine.templates.commit("hfim-template-test", {f"notes/{i}.md": f"change {i}\n"},
                                 f"template change {i}")


def test_doctor_says_how_far_the_template_moved_and_how_to_see_it(machine, capsys):
    repo = machine.repository()
    os.chdir(repo)
    rc, out, _ = run(capsys, "doctor")
    assert "up to date with hfim-template-test" in out
    _moved(machine, 3)
    rc, out, _ = run(capsys, "doctor")
    assert "hfim-template-test has moved 3 commit(s) since this copy" in out
    assert "`hfim template update --dry-run`" in out
    cache = json.loads((repo / ".hfim" / "local" / "template-check.json").read_text())
    assert cache["behind"] == 3


@pytest.fixture
def no_network(monkeypatch):
    """A socket opened, or git run, while this is in place fails the test."""
    import fim.install.remote as remote

    def refuse(*a, **k):
        raise AssertionError("hfim run went to the network for the template notice")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(remote, "git", refuse)


def test_run_says_it_in_one_line_from_doctors_answer_and_never_asks(
        machine, capsys, monkeypatch, request):
    import fim.cli
    repo = machine.repository()
    os.chdir(repo)
    _moved(machine, 2)
    run(capsys, "doctor")
    # the run itself is not what this is about: it ends with a fixed code
    monkeypatch.setattr(fim.cli, "_resolve_for_run", lambda *a: None)
    monkeypatch.setattr(fim.cli, "_prepare_campaign", lambda *a, **k: 7)
    request.getfixturevalue("no_network")

    rc, out, _ = run(capsys, "run", "campaigns/c.yaml", "--no-install")
    notices = [l for l in out.splitlines() if l.startswith("note: ")]
    assert rc == 7
    assert len(notices) == 1
    assert "hfim-template-test has moved 2 commit(s) since this copy" in notices[0]
    assert notices[0].endswith("`hfim template update --dry-run` shows it")

    cache = repo / ".hfim" / "local" / "template-check.json"
    data = json.loads(cache.read_text())
    data["checked_at"] = time.time() - 25 * 3600
    cache.write_text(json.dumps(data))
    rc, out, _ = run(capsys, "run", "campaigns/c.yaml", "--no-install")
    assert rc == 7 and "note: " not in out          # older than a day: nothing

    cache.unlink()
    rc, out, _ = run(capsys, "run", "campaigns/c.yaml", "--no-install")
    assert rc == 7 and "note: " not in out


def test_an_up_to_date_answer_prints_nothing(machine, capsys, monkeypatch, request):
    import fim.cli
    repo = machine.repository()
    os.chdir(repo)
    run(capsys, "doctor")
    monkeypatch.setattr(fim.cli, "_resolve_for_run", lambda *a: None)
    monkeypatch.setattr(fim.cli, "_prepare_campaign", lambda *a, **k: 0)
    request.getfixturevalue("no_network")
    monkeypatch.setattr("fim.scripts.run_campaign.main", lambda: 0)
    monkeypatch.setattr("sys.argv", list(__import__("sys").argv))   # _cmd_run sets it
    rc, out, _ = run(capsys, "run", "campaigns/c.yaml", "--no-install")
    assert rc == 0 and "note: " not in out
