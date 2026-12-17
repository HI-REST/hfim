# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Every command says what a package is.

The description is printed by `hfim sim install` before it builds (read
here from a pipe, where a buffered line would land after the build's own
output), by `hfim sim list`, `hfim doctor`, `hfim setup`, and by `hfim
init` with the next command. That every package manifest beside this
repository carries one is checked by the gate (verify.sh, C-IH.3).
"""

import os
import subprocess
import sys
from pathlib import Path

from fim.core.simulator_manifest import find_manifest
from fim.install.simulators import KNOWN
from tests.install.conftest import description, run

REPO = Path(__file__).resolve().parents[2]


def test_sim_install_says_what_it_installs_before_the_build_starts(machine):
    env = dict(os.environ, PYTHONPATH=str(REPO))
    r = subprocess.run([sys.executable, "-m", "fim.cli", "sim", "install", "hfim-sim-qemu@9.2.3"],
                       cwd=str(machine.work), env=env, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True)
    assert r.returncode == 0, r.stdout
    out = r.stdout
    said = out.index(f"hfim-sim-qemu@9.2.3: {description('hfim-sim-qemu', '9.2.3')}")
    assert said < out.index("building hfim-sim-qemu@9.2.3") < out.index("BUILD OUTPUT hfim-sim-qemu")
    # and a reporting command leaves no ./logs behind
    assert os.listdir(machine.work) == []


def test_sim_list_says_what_each_package_is(machine, capsys):
    assert run(capsys, "sim", "install", "hfim-sim-gem5")[0] == 0
    rc, out, _ = run(capsys, "sim", "list")
    assert rc == 0
    assert f"hfim-sim-gem5@23.0.2  backends=gem5" in out
    assert f"  {description('hfim-sim-gem5', '23.0.2')}" in out


def test_doctor_says_what_each_installed_package_is(machine, capsys, monkeypatch):
    assert run(capsys, "sim", "install", "hfim-sim-qemu-xuantie@9.0.0")[0] == 0
    assert run(capsys, "sdk", "install", "1.2.0")[0] == 0
    rc, out, _ = run(capsys, "doctor")
    assert description("hfim-sim-qemu-xuantie", "9.0.0") in out
    assert "release v9.0.0, commit" in out
    assert "The fake hfim-sdk 1.2.0 of the install tests." in out
    assert "release v1.2.0, commit" in out


def test_setup_says_what_each_pin_is(machine, capsys):
    repo = machine.repository()
    os.chdir(repo)
    rc, out, _ = run(capsys, "setup", "--dry-run")
    assert rc == 0
    assert f"simulator hfim-sim-qemu-xuantie@9.0.0: {KNOWN['hfim-sim-qemu-xuantie']}" in out
    assert "sdk hfim-sdk>=1.1,<2: the build script and the fim_init/fim_exit calls" in out


def test_init_copies_installs_and_names_only_the_next_commands(machine, capsys):
    """`hfim init <template> <folder>` with no terminal: nothing asked, the
    template copied, what it pins installed one line each, doctor run
    quietly, and only the next commands printed."""
    machine.template()
    rc, out, err = run(capsys, "init", "test", "mine")
    assert rc == 0, out + err
    dest = machine.work / "mine"
    assert (dest / "hfim.yaml").is_file()
    assert find_manifest("hfim-sim-qemu-xuantie", "9.0.0").is_file()
    assert out.splitlines() == [
        "installing simulator qemu-xuantie@9.0.0 ... done",
        "installing sdk >=1.1,<2 ... done",
        "",
        "Next:",
        "  cd mine",
        "  hfim run campaigns/c.yaml",
    ]
    # the build output is kept, not printed
    assert "BUILD OUTPUT" not in out
    assert "BUILD OUTPUT" in (machine.home / "logs" /
                              "install-simulator-qemu-xuantie-9.0.0.log").read_text()


def test_init_without_a_folder_takes_the_template_short_name(machine, capsys):
    machine.template()
    rc, out, _ = run(capsys, "init", "hfim-template-test", "--no-install")
    assert rc == 0
    assert (machine.work / "test" / "hfim.yaml").is_file()
    assert out.splitlines() == ["", "Next:", "  cd test", "  hfim run campaigns/c.yaml"]
    assert not (machine.home / "simulators").exists()


def test_every_package_this_core_knows_is_described():
    assert set(KNOWN) == {"hfim-sim-qemu", "hfim-sim-qemu-xuantie", "hfim-sim-gem5",
                          "hfim-sim-ovp", "hfim-sim-rtl"}
    assert all(len(text) > 30 for text in KNOWN.values())
