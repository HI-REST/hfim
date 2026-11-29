# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""`hfim setup` installs what the template pins.

It reads core:, simulator: and sdk: from hfim.yaml, says what each is,
installs what is missing into $HFIM_HOME and ends with doctor's report. It
never installs hfim itself; outside a campaign repository it names `hfim
init`. `hfim sim install` without a name follows the template too.
"""

import os
import re

from fim.core.simulator_manifest import find_manifest, find_sdk
from tests.install.conftest import description, run


def test_setup_prints_each_pin_with_its_description_and_installs_what_is_missing(machine, capsys):
    repo = machine.repository()
    os.chdir(repo)
    rc, out, _ = run(capsys, "setup")
    assert rc == 0, out
    head, _, doctor = out.partition("hfim doctor:")
    assert "hfim >=1.0,<2: this is" in head
    assert ("simulator hfim-sim-qemu-xuantie@9.0.0: The XuanTie QEMU fork" in head
            and "not installed: `hfim sim install hfim-sim-qemu-xuantie@9.0.0`" in head)
    assert "sdk hfim-sdk>=1.1,<2: the build script" in head
    # what was missing is installed, each said for what it is before its build
    assert head.index(description("hfim-sim-qemu-xuantie", "9.0.0")) < head.index("building ")
    assert find_manifest("hfim-sim-qemu-xuantie", "9.0.0").is_file()
    assert find_sdk(within=">=1.1,<2") == machine.home / "sdk" / "1.3.0"
    # ending with doctor's report and its summary
    assert "template pins hfim-sim-qemu-xuantie@9.0.0: installed" in doctor
    assert doctor.rstrip().endswith("ready: nothing above needs doing")
    # a second setup has nothing left to install
    rc, out, _ = run(capsys, "setup")
    assert rc == 0 and "Everything the template pins is installed." in out
    assert "fetching" not in out


def test_a_dry_run_changes_nothing_on_disk(machine, capsys):
    repo = machine.repository()
    os.chdir(repo)
    before = machine.tree(machine.tmp, skip=("templates", "docker.log"))
    rc, out, _ = run(capsys, "setup", "--dry-run")
    assert rc == 0
    assert "Would install" in out and "hfim-sim-qemu-xuantie@9.0.0" in out
    # each by the release it would install from, as `hfim sim install
    # --dry-run` says it
    assert "hfim-sim-qemu-xuantie@9.0.0 from its release tag v9.0.0 (" in out
    assert re.search(r"hfim-sdk@[\d.]+ from its release tag v[\d.]+ \([0-9a-f]{7}\), "
                     r"the highest inside ", out), out
    assert "Dry run: nothing was installed." in out
    assert machine.tree(machine.tmp, skip=("templates", "docker.log")) == before
    assert not machine.home.exists()


def test_outside_a_campaign_repository_setup_names_hfim_init(machine, capsys):
    rc, out, _ = run(capsys, "setup")
    assert rc != 0
    assert "Start one from a template with `hfim init`" in out
    assert not machine.home.exists()


def test_with_core_unmet_setup_installs_nothing_and_names_hfim_update(machine, capsys, core_1_13):
    repo = machine.repository(core=">=1.14,<2")
    os.chdir(repo)
    rc, out, _ = run(capsys, "setup")
    assert rc == 1
    assert "asks for hfim >=1.14,<2" in out
    assert "Install it with `hfim update v1.14.2`." in out
    assert "Nothing was installed" in out
    assert not (machine.home / "sdk").exists() and not (machine.home / "simulators").exists()
    assert machine.pipx_log.exists() is False      # setup never reinstalls hfim


def test_sim_install_without_a_name_follows_the_template_or_lists_the_packages(machine, capsys):
    # outside a campaign repository: the known packages, and nothing installed
    rc, out, _ = run(capsys, "sim", "install")
    assert rc == 1
    for name in ("hfim-sim-qemu", "hfim-sim-qemu-xuantie", "hfim-sim-gem5"):
        assert name in out
    assert "XuanTie QEMU fork" in out and "Upstream QEMU" in out
    assert not (machine.home / "simulators").exists()
    # inside one: the package hfim.yaml pins
    repo = machine.repository()
    os.chdir(repo)
    rc, out, _ = run(capsys, "sim", "install")
    assert rc == 0, out
    assert "hfim.yaml pins hfim-sim-qemu-xuantie@9.0.0" in out
    assert sorted(p.name for p in (machine.home / "simulators").iterdir()) == \
        ["hfim-sim-qemu-xuantie"]
    assert find_manifest("hfim-sim-qemu-xuantie", "9.0.0").is_file()
    # and `hfim sdk install` the range it pins
    rc, out, _ = run(capsys, "sdk", "install")
    assert rc == 0 and "hfim.yaml pins hfim-sdk>=1.1,<2" in out
    assert (machine.home / "sdk" / "1.3.0" / ".hfim-commit").is_file()


def test_root_on_a_server_host_is_told_about_the_server_not_its_own_home(machine, capsys,
                                                                          monkeypatch):
    """`sudo hfim doctor` on a healthy Server ended "not ready": it judged
    root's own HFIM_HOME, empty, as a Local Machine."""
    import fim.cli as cli
    import fim.provision.doctor as server
    monkeypatch.setattr(cli, "_on_server_host", lambda: True)
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(server, "server_doctor", lambda out=print: out("server:") or True)
    rc, out, _ = run(capsys, "doctor")
    assert rc == 0, out
    assert "(root's own; a campaign on this Server runs from the Machine Registry" in out
    assert out.rstrip().endswith("ready: the Server above is healthy")
    assert "No simulator installed" not in out
    monkeypatch.setattr(server, "server_doctor", lambda out=print: out("server:") and False)
    rc, out, _ = run(capsys, "doctor")
    assert rc == 1 and "not ready: the server: lines above" in out
