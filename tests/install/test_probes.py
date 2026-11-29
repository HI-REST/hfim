# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Probe packages install into $HFIM_HOME/probes from a release tag or a
checkout, run their install.sh on a staging copy, and follow a template's
probe: pin into setup, doctor and the campaign."""

import os
import subprocess
from pathlib import Path

import pytest

from fim.install import probes as P

MANIFEST = """name: hfim-probe-fake
version: {version}
core: ">=1.0,<9"
description: A fake probe package for the install tests.
server: {{command: bin/server, args: ["-f", "{{config}}"], ready: "Listening"}}
"""


def _git(cwd, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_NOSYSTEM="1")
    subprocess.run(["git", *args], cwd=str(cwd), env=env, check=True, capture_output=True)


def _package(root: Path, version="1.0.0", install_sh=None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.yaml").write_text(MANIFEST.format(version=version))
    if install_sh is not None:
        (root / "install.sh").write_text(install_sh)
    return root


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HFIM_HOME", str(tmp_path / "hfim-home"))
    return tmp_path / "hfim-home"


def test_install_runs_install_sh_on_the_copy_and_registers_it(home, tmp_path):
    src = _package(tmp_path / "pkg", install_sh=(
        'mkdir -p "$HFIM_PROBE_ROOT/bin" && echo server > "$HFIM_PROBE_ROOT/bin/server"\n'))
    assert P.install_from(src, "checkout") == 0
    entry = home / "probes" / "hfim-probe-fake" / "1.0.0"
    assert (entry / "bin" / "server").read_text() == "server\n"
    assert not (src / "bin").exists()            # the checkout is untouched
    assert P.origin(entry) == "checkout"
    assert [(n, v) for n, v, _ in P.registered()] == [("hfim-probe-fake", "1.0.0")]


def test_a_failed_install_sh_keeps_the_installed_version(home, tmp_path):
    good = _package(tmp_path / "good", install_sh='echo ok > "$HFIM_PROBE_ROOT/mark"\n')
    assert P.install_from(good, "first") == 0
    bad = _package(tmp_path / "bad", install_sh="exit 3\n")
    assert P.install_from(bad, "second") == 3
    entry = home / "probes" / "hfim-probe-fake" / "1.0.0"
    assert (entry / "mark").is_file() and P.origin(entry) == "first"
    assert sorted(p.name for p in entry.parent.iterdir()) == ["1.0.0"]   # no staging left


def test_install_release_clones_the_tag_from_the_package_org(home, tmp_path, monkeypatch):
    org = tmp_path / "org"
    work = _package(tmp_path / "work", "2.1.0")
    _git(work, "init", "-q", "-b", "main")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "release")
    _git(work, "tag", "v2.1.0")
    org.mkdir()
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(org / "hfim-probe-fake.git"))
    monkeypatch.setenv("HFIM_PACKAGE_ORG", str(org))
    assert P.install_release("hfim-probe-fake", "2.1.0") == 0
    entry = home / "probes" / "hfim-probe-fake" / "2.1.0"
    assert (entry / "manifest.yaml").is_file() and "release v2.1.0" in P.origin(entry)
    assert P.install_release("hfim-probe-fake", "9.9.9") == 1
    # a vendor's version string is a tag too, when it is named
    vendor = _package(tmp_path / "work", "0.12.0-esp32-20260831")
    _git(vendor, "commit", "-qam", "vendor build")
    _git(vendor, "tag", "v0.12.0-esp32-20260831")
    _git(vendor, "push", "-q", str(org / "hfim-probe-fake.git"), "main", "--tags")
    assert P.install_release("hfim-probe-fake", "0.12.0-esp32-20260831") == 0
    assert (home / "probes" / "hfim-probe-fake" / "0.12.0-esp32-20260831" / "manifest.yaml").is_file()


def test_the_installed_probe_resolves_and_its_server_runs_from_its_root(home, tmp_path):
    from fim.core.hardware_spec import from_sections
    from fim.core.hardware_station import ProbeServer
    from fim.core.simulator_manifest import resolve_probe
    src = _package(tmp_path / "pkg", install_sh=(
        'mkdir -p "$HFIM_PROBE_ROOT/bin" && touch "$HFIM_PROBE_ROOT/bin/server"\n'))
    assert P.install_from(src, "checkout") == 0
    data, root = resolve_probe({"probe": "hfim-probe-fake@1.0.0"}, "1.14.0")
    spec = from_sections({"debug": {"host": "127.0.0.1", "port": 3333, "threads": [1]},
                          "probe": {"config": "board.cfg"}}, base_dir=str(tmp_path))
    srv = ProbeServer.from_manifest(data, root, spec)
    assert srv.command == str(Path(root) / "bin" / "server")
    assert srv.args == ["-f", str(tmp_path / "board.cfg")]


def test_a_template_probe_pin_is_the_campaigns_unless_it_states_one(tmp_path, monkeypatch):
    from fim.core.configuration.template_pins import template_pins
    from fim.utils.config import load_config
    (tmp_path / "hfim.yaml").write_text(
        "template: t\ncore: '>=1.0,<9'\nprobe: hfim-probe-fake@1.0.0\n")
    camp = tmp_path / "campaigns"
    camp.mkdir()
    base = ("campaign_name: c\nbenchmark: b\nelf_path: b.elf\nnum_injections: 1\n"
            "fault_model: single_bit_flip\nseed: 1\ntarget_types: [register]\ntarget_registers: [a0]\ntimeout: 10\n"
            "observable_outputs: {variables: [{name: r, type: uint32_t}]}\n")
    hw = "simulator_backend: hardware\n"
    (camp / "a.yaml").write_text(base + hw)
    (camp / "b.yaml").write_text(base + hw + "probe: hfim-probe-other@2.0.0\n")
    (camp / "q.yaml").write_text(base)
    assert template_pins(tmp_path).probe == "hfim-probe-fake@1.0.0"
    assert load_config(str(camp / "a.yaml"))["probe"] == "hfim-probe-fake@1.0.0"
    assert load_config(str(camp / "b.yaml"))["probe"] == "hfim-probe-other@2.0.0"
    assert "probe" not in load_config(str(camp / "q.yaml"))     # a QEMU campaign
