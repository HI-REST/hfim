# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Every "not installed" ends in a command that works.

Each message find_manifest, `hfim doctor`, `hfim setup` and `hfim build`
print for something missing ends in a command. The tests run each one, as
printed, against the fake remotes: it exits 0 and installs what was
missing, hfim-sim-qemu-xuantie included.
"""

import os

import pytest

from fim.core.simulator_manifest import SimulatorManifestError, find_manifest, find_sdk
from tests.install.conftest import commands, run, run_command

PINS = ("hfim-sim-qemu@9.2.3", "hfim-sim-qemu-xuantie@9.0.0", "hfim-sim-gem5@23.0.2",
        "hfim-sim-qemu@9.2.2")


@pytest.mark.parametrize("pin", PINS)
def test_find_manifest_ends_in_the_command_that_installs_the_pin(machine, capsys, pin):
    name, version = pin.split("@")
    with pytest.raises(SimulatorManifestError) as e:
        find_manifest(name, version)
    found = commands(str(e.value))
    assert found == [f"hfim sim install {pin}"]
    rc, out, _ = run_command(capsys, found[0])
    assert rc == 0, out
    assert find_manifest(name, version).parent.name == version


def test_an_older_version_installed_still_names_the_pinned_one(machine, capsys):
    assert run(capsys, "sim", "install", "hfim-sim-qemu@9.2.2")[0] == 0
    with pytest.raises(SimulatorManifestError) as e:
        find_manifest("hfim-sim-qemu", "9.2.3")
    assert "Installed: hfim-sim-qemu@9.2.2" in str(e.value)
    (command,) = commands(str(e.value))
    assert run_command(capsys, command)[0] == 0
    assert find_manifest("hfim-sim-qemu", "9.2.3").is_file()


def test_every_command_doctor_prints_installs_what_it_says_is_missing(machine, capsys):
    repo = machine.repository()
    os.chdir(repo)
    rc, out, _ = run(capsys, "doctor")
    assert rc == 1
    found = commands(out)
    assert "hfim sim install hfim-sim-qemu-xuantie@9.0.0" in found
    assert "hfim sdk install 'hfim-sdk>=1.1,<2'" in found
    for command in found:
        rc, said, _ = run_command(capsys, command)
        assert rc == 0, (command, said)
    rc, out, _ = run(capsys, "doctor")
    assert commands(out) == [] and rc == 0, out


def test_an_sdk_outside_the_pin_names_the_command_that_installs_one_inside(machine, capsys):
    repo = machine.repository(sdk="hfim-sdk>=1.3,<2")
    os.chdir(repo)
    assert run(capsys, "sdk", "install", "1.1.0")[0] == 0
    rc, out, _ = run(capsys, "doctor")
    assert "outside the hfim-sdk>=1.3,<2 this template pins" in out
    (command,) = [c for c in commands(out) if c.startswith("hfim sdk")]
    assert run_command(capsys, command)[0] == 0
    assert find_sdk(within=">=1.3,<2") == machine.home / "sdk" / "1.3.0"


def test_every_command_setup_prints_installs_what_it_says_is_missing(machine, capsys):
    repo = machine.repository()
    os.chdir(repo)
    rc, out, _ = run(capsys, "setup", "--dry-run")
    found = commands(out)
    assert found == ["hfim sim install hfim-sim-qemu-xuantie@9.0.0",
                     "hfim sdk install 'hfim-sdk>=1.1,<2'"]
    for command in found:
        assert run_command(capsys, command)[0] == 0, command
    rc, out, _ = run(capsys, "setup", "--dry-run")
    assert commands(out) == [] and "Everything the template pins is installed." in out


def test_build_without_the_sdk_names_the_command_that_installs_it(machine, capsys):
    repo = machine.repository()
    os.chdir(repo)
    rc, out, _ = run(capsys, "build", "benchmarks/app")
    assert rc == 1
    (command,) = commands(out)
    assert command == "hfim sdk install 'hfim-sdk>=1.1,<2'"
    assert run_command(capsys, command)[0] == 0
    rc, out, _ = run(capsys, "build", "benchmarks/app")
    assert rc == 0, out
    assert (repo / "benchmarks" / "app" / "build" / "app_riscv64.elf").read_text() == "ELF 1.3.0"
