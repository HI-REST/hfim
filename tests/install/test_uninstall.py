# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""`hfim uninstall`, a way out.

It lists what hfim put on this machine: $HFIM_HOME, the native prefixes the
registered manifests name and the hfim-* Docker images. A dry run by default; --yes removes exactly
those and names `pipx uninstall hfim-cli` last. Campaign repositories are
never touched, and on a Server it refuses.
"""

import os

import pytest

from tests.install.conftest import run


@pytest.fixture
def installed(machine, capsys, monkeypatch):
    """A Local Machine after a while: a campaign repository, a release SDK, a
    docker-form simulator, a native one built outside $HFIM_HOME, a template
    Build Image, an image hfim did not make, and a clone hfim never made."""
    repo = machine.repository()
    os.chdir(repo)
    assert run(capsys, "setup")[0] == 0
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    monkeypatch.setenv("HFIM_NATIVE_ROOT", str(machine.tmp / "native"))
    assert run(capsys, "sim", "install", "hfim-sim-gem5")[0] == 0
    monkeypatch.delenv("HFIM_RUNTIME")
    monkeypatch.delenv("HFIM_NATIVE_ROOT")
    with machine.images.open("a") as fh:
        fh.write("hfim-zephyr-build:3\ndebian:bookworm-slim\n")
    clone = machine.clone("hfim-sdk", machine.tmp / "old" / "hfim-sdk")
    machine.docker_log.unlink()
    return repo, clone


def test_the_dry_run_lists_everything_and_removes_nothing(machine, capsys, installed):
    repo, clone = installed
    before = machine.tree(machine.tmp, skip=("docker.log",))
    images = machine.images.read_text()
    rc, out, _ = run(capsys, "uninstall")
    assert rc == 0
    native = (machine.tmp / "native" / "hfim-sim-gem5" / "23.0.2").resolve()
    lines = out.splitlines()
    assert f"  {machine.home.resolve()}   (holding sdk, simulators, tmp)" in lines
    for line in (f"  {native}   (a native simulator build)",
                 "  docker image hfim-sim-qemu-xuantie:9.0.0",
                 "  docker image hfim-sim-qemu-xuantie:latest",
                 "  docker image hfim-zephyr-build:3"):
        assert line in lines, line
    assert "debian" not in out
    assert str(clone) not in out
    assert "Campaign repositories are not touched" in out
    assert "Dry run: nothing was removed." in out
    assert machine.tree(machine.tmp, skip=("docker.log",)) == before
    assert machine.images.read_text() == images
    assert not any("image rm" in c for c in machine.docker_calls())


def test_yes_removes_exactly_those_and_names_pipx_last(machine, capsys, installed):
    repo, clone = installed
    campaign = machine.tree(repo)
    rc, out, _ = run(capsys, "uninstall", "--yes")
    assert rc == 0, out
    assert not machine.home.exists()
    assert not (machine.tmp / "native").exists()       # emptied, so removed too
    assert clone.is_dir()                              # not hfim's
    removed = sorted(c.split()[-1] for c in machine.docker_calls() if c.startswith("docker image rm"))
    assert removed == ["hfim-sim-qemu-xuantie:9.0.0", "hfim-sim-qemu-xuantie:latest",
                       "hfim-zephyr-build:3"]
    assert machine.images.read_text().split() == ["debian:bookworm-slim"]
    assert machine.tree(repo) == campaign               # the campaign repository is untouched
    assert out.rstrip().splitlines()[-1] == "  pipx uninstall hfim-cli"


def test_on_a_server_it_refuses(machine, capsys, installed, monkeypatch):
    plan = machine.server_plan
    plan.parent.mkdir(parents=True)
    plan.write_text("version: 1\n")
    before = machine.tree(machine.tmp, skip=("docker.log",))
    rc, out, _ = run(capsys, "uninstall", "--yes")
    assert rc == 1
    assert "This is a Server" in out and "uninstalling.md" in out
    assert machine.tree(machine.tmp, skip=("docker.log",)) == before


def test_it_will_not_remove_an_install_home_that_holds_the_working_directory(
        machine, capsys, monkeypatch):
    monkeypatch.setenv("HFIM_HOME", str(machine.work.parent))
    rc, out, _ = run(capsys, "uninstall", "--yes")
    assert rc == 1 and machine.work.is_dir()
