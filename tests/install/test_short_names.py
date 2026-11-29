# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Short package names on the command line and in pins.

The command says the kind, so `hfim sim install qemu` is `hfim sim install
hfim-sim-qemu` and `hfim probe install openocd` is `hfim probe install
hfim-probe-openocd`. Both spellings install into the same registry entry
and resolve the same pin, with or without a version. Owner and source
names are refused until a later release.
"""

import os
import subprocess
import warnings
from pathlib import Path

import pytest

from tests.install.conftest import run


def _entries(home: Path, kind: str = "simulators"):
    reg = home / kind
    return sorted(str(p.parent.relative_to(reg)) for p in reg.glob("*/*/manifest.yaml"))


# -- hfim sim install ----------------------------------------------------------

def test_a_short_name_with_a_version_installs_the_full_package(machine, capsys):
    rc, out, _ = run(capsys, "sim", "install", "qemu@9.2.2")
    assert rc == 0, out
    assert _entries(machine.home) == ["hfim-sim-qemu/9.2.2"]
    # The full name finds it installed: the same entry, nothing built again.
    rc, out, _ = run(capsys, "sim", "install", "hfim-sim-qemu@9.2.2")
    assert rc == 0 and "is installed" in out, out
    assert _entries(machine.home) == ["hfim-sim-qemu/9.2.2"]


def test_a_short_name_without_a_version_installs_the_newest_release(machine, capsys):
    rc, out, _ = run(capsys, "sim", "install", "qemu")
    assert rc == 0, out
    assert _entries(machine.home) == ["hfim-sim-qemu/9.2.3"]


def test_short_and_full_names_dry_run_to_the_same_tag(machine, capsys):
    tag = machine.packages.tag_commit("hfim-sim-qemu", "v9.2.3")[:7]
    want = f"would install hfim-sim-qemu@9.2.3 from its release tag v9.2.3 ({tag})"
    for name in ("qemu", "hfim-sim-qemu", "QEMU", "qemu@9.2.3"):
        rc, out, _ = run(capsys, "sim", "install", name, "--dry-run")
        assert rc == 0 and want in out, (name, out)
    assert not machine.home.joinpath("simulators").exists()


@pytest.mark.parametrize("ref", ["acme/qemu", "acme/qemu@9.2.3", "github:acme/my-sim@1.0.0"])
def test_sim_install_refuses_owner_and_source_names(machine, capsys, ref):
    rc, out, _ = run(capsys, "sim", "install", ref)
    assert rc == 2
    assert "come in a later release" in out and "--path <checkout>" in out
    assert not machine.home.joinpath("simulators").exists()


def test_an_unknown_short_name_lists_the_known_packages(machine, capsys):
    rc, out, _ = run(capsys, "sim", "install", "qmeu")
    assert rc == 1
    assert "unknown simulator 'hfim-sim-qmeu'" in out
    assert "hfim-sim-qemu " in out and "hfim-sim-ovp " in out
    assert not machine.home.joinpath("simulators").exists()


def test_sim_install_with_no_name_lists_ovp(machine, capsys):
    rc, out, _ = run(capsys, "sim", "install")
    assert rc == 1
    for name in ("hfim-sim-qemu", "hfim-sim-qemu-xuantie", "hfim-sim-gem5", "hfim-sim-ovp"):
        assert f"  {name} " in out, out
    assert "`hfim sim install qemu`" in out


def test_the_sim_install_help_names_short_names_and_ovp(capsys):
    from fim.cli import main
    with pytest.raises(SystemExit):
        main(["sim", "install", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "qemu, qemu-xuantie, gem5 or ovp" in text and "hfim-sim-ovp" in text


# -- pins in hfim.yaml and in campaign files ------------------------------------

def test_a_short_pin_in_hfim_yaml_is_installed_by_name_and_by_setup(machine, capsys):
    repo = machine.repository(simulator="qemu-xuantie@9.0.0", sdk="")
    os.chdir(repo)
    rc, out, _ = run(capsys, "sim", "install")
    assert rc == 0, out
    assert "hfim.yaml pins qemu-xuantie@9.0.0" in out
    assert _entries(machine.home) == ["hfim-sim-qemu-xuantie/9.0.0"]
    rc, out, _ = run(capsys, "setup", "--dry-run")
    assert "simulator qemu-xuantie@9.0.0:" in out and "installed" in out, out
    assert "not installed" not in out


def test_a_short_template_pin_not_installed_prints_the_full_install_command(machine, capsys):
    repo = machine.repository(simulator="qemu-xuantie@9.0.0", sdk="")
    os.chdir(repo)
    rc, out, _ = run(capsys, "setup", "--dry-run")
    assert "not installed: `hfim sim install hfim-sim-qemu-xuantie@9.0.0`" in out, out


def test_a_short_name_without_a_version_follows_the_template_pin(machine, capsys):
    repo = machine.repository(simulator="hfim-sim-qemu@9.2.2", sdk="")
    os.chdir(repo)
    rc, out, _ = run(capsys, "sim", "install", "qemu")
    assert rc == 0, out
    assert _entries(machine.home) == ["hfim-sim-qemu/9.2.2"]


def _template(tmp_path, pinned):
    from fim.core.configuration.sources import SourceFile
    return SourceFile(path=str(tmp_path / "hfim.yaml"), data={"simulator": pinned})


@pytest.mark.parametrize("own, pinned", [
    ("qemu@9.2.3", "hfim-sim-qemu@9.2.3"),
    ("hfim-sim-qemu@9.2.3", "qemu@9.2.3"),
    ("qemu@9.2.3", "qemu@9.2.3"),
])
def test_a_campaign_pin_in_the_other_spelling_is_the_template_pin(tmp_path, own, pinned):
    from fim.core.configuration.resolver import _follow_template_simulator
    from fim.utils import config as L
    config, origins = {"simulator": own}, {}
    with warnings.catch_warnings():
        warnings.simplefilter("error")       # no "this campaign pins another simulator"
        _follow_template_simulator(config, origins, _template(tmp_path, pinned), L)
    assert config["simulator"] == own


def test_a_campaign_pin_of_another_version_still_warns(tmp_path):
    from fim.core.configuration.resolver import _follow_template_simulator
    from fim.utils import config as L
    with pytest.warns(UserWarning, match="pins simulator qemu@9.2.2"):
        _follow_template_simulator({"simulator": "qemu@9.2.2"}, {},
                                   _template(tmp_path, "hfim-sim-qemu@9.2.3"), L)


def test_a_template_short_pin_becomes_the_campaigns_and_resolves(tmp_path, monkeypatch):
    from fim.core.simulator_manifest import resolve_simulator
    from fim.utils.config import load_config
    home = tmp_path / "home"
    entry = home / "simulators" / "hfim-sim-qemu" / "9.2.3"
    entry.mkdir(parents=True)
    (entry / "manifest.yaml").write_text(
        "name: hfim-sim-qemu\nversion: 9.2.3\ncore: '>=1.0,<9'\nbackends: [qemu]\n"
        "runtime: {docker: {image: 'hfim-sim-qemu:9.2.3', root: /opt/sim, "
        "binary: {riscv64: /opt/sim/qemu}}}\n")
    monkeypatch.setenv("HFIM_HOME", str(home))
    monkeypatch.delenv("HFIM_RUNTIME", raising=False)
    monkeypatch.delenv("HFIM_SIM_QEMU", raising=False)
    (tmp_path / "hfim.yaml").write_text("template: t\ncore: '>=1.0,<9'\nsimulator: qemu@9.2.3\n")
    camp = tmp_path / "campaigns"
    camp.mkdir()
    base = ("campaign_name: c\nbenchmark: b\nelf_path: b.elf\nnum_injections: 1\n"
            "fault_model: single_bit_flip\nseed: 1\ntarget_types: [register]\n"
            "target_registers: [a0]\ntimeout: 10\n"
            "observable_outputs: {variables: [{name: r, type: uint32_t}]}\n")
    (camp / "a.yaml").write_text(base)
    (camp / "b.yaml").write_text(base + "simulator: hfim-sim-qemu@9.2.3\n")
    for name in ("a.yaml", "b.yaml"):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            config = load_config(str(camp / name))
        sim = resolve_simulator(config, "1.15.0")
        assert (sim.name, sim.version) == ("hfim-sim-qemu", "9.2.3"), name


def test_a_package_registered_without_the_prefix_keeps_its_pin(tmp_path, monkeypatch):
    """A checkout whose manifest says `name: acme-emu` registered under that
    name; its pin `acme-emu@1.0.0` resolves to it as before short names."""
    from fim.core import simulator_manifest as sm
    home = tmp_path / "home"
    entry = home / "simulators" / "acme-emu" / "1.0.0"
    entry.mkdir(parents=True)
    (entry / "manifest.yaml").write_text(
        "name: acme-emu\nversion: 1.0.0\ncore: '>=1.0,<9'\nbackends: [qemu]\n"
        "runtime: {docker: {image: 'acme-emu:1.0.0', root: /opt/acme, "
        "binary: {riscv64: /opt/acme/qemu}}}\n")
    monkeypatch.setenv("HFIM_HOME", str(home))
    monkeypatch.delenv("HFIM_RUNTIME", raising=False)
    monkeypatch.delenv("HFIM_SIM_ACME_EMU", raising=False)
    assert sm.parse_package_ref("acme-emu@1.0.0") == ("acme-emu", "1.0.0")
    assert sm.resolve_simulator({"simulator": "acme-emu@1.0.0"}, "1.15.0").name == "acme-emu"
    # Once the prefixed package is installed beside it, the short name is that one.
    full = home / "simulators" / "hfim-sim-acme-emu" / "1.0.0"
    full.mkdir(parents=True)
    (full / "manifest.yaml").write_text(
        (entry / "manifest.yaml").read_text().replace("name: acme-emu", "name: hfim-sim-acme-emu"))
    assert sm.parse_package_ref("acme-emu@1.0.0") == ("hfim-sim-acme-emu", "1.0.0")
    # A name nothing is installed under takes the prefix.
    assert sm.parse_package_ref("other@1.0.0") == ("hfim-sim-other", "1.0.0")


# -- hfim probe install ----------------------------------------------------------

PROBE = """name: hfim-probe-fake
version: {version}
core: ">=1.0,<9"
description: A fake probe package for the short-name tests.
server: {{command: bin/server, ready: "Listening"}}
"""


def _git(cwd, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t", GIT_CONFIG_NOSYSTEM="1")
    subprocess.run(["git", *args], cwd=str(cwd), env=env, check=True, capture_output=True)


@pytest.fixture
def probe_org(tmp_path, monkeypatch):
    """hfim-probe-fake with releases 1.0.0 and 2.1.0, in an org of its own."""
    work, org = tmp_path / "work", tmp_path / "org"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    for v in ("1.0.0", "2.1.0"):
        (work / "manifest.yaml").write_text(PROBE.format(version=v))
        _git(work, "add", "-A")
        _git(work, "commit", "-qm", v)
        _git(work, "tag", f"v{v}")
    org.mkdir()
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(org / "hfim-probe-fake.git"))
    monkeypatch.setenv("HFIM_PACKAGE_ORG", str(org))
    home = tmp_path / "hfim-home"
    monkeypatch.setenv("HFIM_HOME", str(home))
    monkeypatch.chdir(tmp_path)
    return home


def test_probe_install_takes_a_short_name_with_a_version(probe_org, capsys):
    rc, out, _ = run(capsys, "probe", "install", "fake@1.0.0")
    assert rc == 0, out
    assert _entries(probe_org, "probes") == ["hfim-probe-fake/1.0.0"]
    rc, out, _ = run(capsys, "probe", "install", "hfim-probe-fake@1.0.0")
    assert rc == 0 and "is installed" in out
    assert _entries(probe_org, "probes") == ["hfim-probe-fake/1.0.0"]


def test_probe_install_takes_a_short_name_without_a_version(probe_org, capsys):
    rc, out, _ = run(capsys, "probe", "install", "fake")
    assert rc == 0, out
    assert _entries(probe_org, "probes") == ["hfim-probe-fake/2.1.0"]


def test_probe_install_refuses_owner_names(probe_org, capsys):
    rc, out, _ = run(capsys, "probe", "install", "acme/openocd@0.12.0")
    assert rc == 2 and "come in a later release" in out
    assert not (probe_org / "probes").exists()


def test_probe_install_with_no_name_lists_the_known_probes(probe_org, capsys):
    rc, out, _ = run(capsys, "probe", "install")
    assert rc == 2
    assert "  hfim-probe-openocd " in out and "  hfim-probe-openocd-esp32 " in out
    assert "`hfim probe install openocd`" in out


def test_a_short_probe_pin_in_hfim_yaml_is_installed(probe_org, tmp_path, capsys):
    (tmp_path / "hfim.yaml").write_text("template: t\ncore: '>=1.0,<9'\nprobe: fake@1.0.0\n")
    rc, out, _ = run(capsys, "probe", "install")
    assert rc == 0, out
    assert _entries(probe_org, "probes") == ["hfim-probe-fake/1.0.0"]
