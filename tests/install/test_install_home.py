# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""One install home, versions from tags.

Everything an install writes lands under $HFIM_HOME: the SDK as a real
directory of the files git tracks at a release tag, simulators built from a
temporary clone of their tag, native builds in $HFIM_HOME/sim unless the
machine states HFIM_NATIVE_ROOT. The working directory stays as it was.
"""

import ast
import os
import sys
from pathlib import Path

import pytest
import yaml

from fim.core.simulator_manifest import find_sdk, resolve_simulator, sdk_range
from tests.install.conftest import run


def _commit(path: Path) -> str:
    return (path / ".hfim-commit").read_text().strip()


def test_sdk_install_in_a_repository_installs_the_highest_tag_in_range(machine, capsys):
    repo = machine.repository(sdk="hfim-sdk>=1.1,<2")
    os.chdir(repo)
    rc, out, _ = run(capsys, "sdk", "install")
    assert rc == 0, out
    entry = machine.home / "sdk" / "1.3.0"
    assert entry.is_dir() and not entry.is_symlink()
    tracked = machine.packages.tracked("hfim-sdk", "v1.3.0")
    have = {k: v for k, v in machine.tree(entry).items() if v != b"<dir>"}
    assert have.pop(".hfim-commit").decode().strip() == \
        machine.packages.tag_commit("hfim-sdk", "v1.3.0")
    assert have == tracked
    assert find_sdk(start=repo, within=">=1.1,<2") == entry


def test_sim_install_builds_from_a_temporary_clone_of_the_tag(machine, capsys):
    rc, out, _ = run(capsys, "sim", "install", "hfim-sim-qemu@9.2.3")
    assert rc == 0, out
    built_in, version = machine.build_log.read_text().split()
    # the tag's files, not main's, and a clone under $HFIM_HOME/tmp that is gone
    assert version == "9.2.3"
    assert Path(built_in).is_relative_to(machine.home / "tmp") and not Path(built_in).exists()
    assert list((machine.home / "tmp").iterdir()) == []
    entry = machine.home / "simulators" / "hfim-sim-qemu" / "9.2.3"
    assert _commit(entry) == machine.packages.tag_commit("hfim-sim-qemu", "v9.2.3")
    assert yaml.safe_load((entry / "manifest.yaml").read_text())["version"] == "9.2.3"
    assert any(c.startswith("docker build -t hfim-sim-qemu:9.2.3") for c in machine.docker_calls())


def test_the_working_directory_is_the_same_after_every_install_command(machine, capsys):
    outside = machine.work
    before = machine.tree(outside)
    for argv in (("sim", "install", "hfim-sim-qemu@9.2.3"), ("sdk", "install"),
                 ("sdk", "install", "1.1.0"), ("sim", "install"), ("setup",)):
        run(capsys, *argv)
        assert machine.tree(outside) == before, argv
    repo = machine.repository()
    os.chdir(repo)
    # .hfim/local is the repository's machine-local state (doctor's answer
    # about the template), a Generated Path that never travels.
    before = machine.tree(repo, skip=(".hfim/local",))
    for argv in (("sdk", "install"), ("sim", "install"), ("setup",), ("sim", "update"),
                 ("sdk", "update")):
        rc, out, _ = run(capsys, *argv)
        assert rc == 0, (argv, out)
        assert machine.tree(repo, skip=(".hfim/local",)) == before, argv
    assert sorted(os.listdir(machine.work)) == ["mine"]


def test_an_install_interrupted_before_its_rename_leaves_the_registry_as_it_was(
        machine, capsys, monkeypatch):
    assert run(capsys, "sdk", "install", "1.2.0")[0] == 0
    assert run(capsys, "sim", "install", "hfim-sim-qemu@9.2.2")[0] == 0
    before = machine.tree(machine.home, skip=("tmp",))

    import fim.install.home as home
    import fim.install.simulators as sims

    def interrupted(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(home, "place", interrupted)
    with pytest.raises(KeyboardInterrupt):
        run(capsys, "sdk", "install", "1.3.0")
    monkeypatch.setattr(sims, "_register", interrupted)
    with pytest.raises(KeyboardInterrupt):
        run(capsys, "sim", "install", "hfim-sim-qemu@9.2.3")
    assert machine.tree(machine.home, skip=("tmp",)) == before
    assert list((machine.home / "tmp").iterdir()) == []      # no half install either
    assert find_sdk() == machine.home / "sdk" / "1.2.0"


def test_path_registers_a_linked_checkout_doctor_labels(machine, capsys):
    dev = machine.clone("hfim-sdk", machine.tmp / "dev" / "hfim-sdk")
    rc, out, _ = run(capsys, "sdk", "install", "--path", str(dev))
    assert rc == 0, out
    entry = machine.home / "sdk" / "1.3.0"
    assert entry.is_symlink() and Path(os.readlink(entry)) == dev.resolve()
    rc, out, _ = run(capsys, "doctor")
    assert "linked checkout, not a release" in out


def test_the_old_pin_means_this_or_newer_and_a_range_takes_its_highest_tag(machine, capsys):
    assert sdk_range("hfim-sdk@1.0") == ">=1.0"
    assert sdk_range("hfim-sdk>=1.3,<2") == ">=1.3,<2"
    repo = machine.repository(sdk="hfim-sdk@1.0")
    os.chdir(repo)
    assert run(capsys, "sdk", "install", "1.1.0")[0] == 0
    rc, out, _ = run(capsys, "sdk", "install")
    assert rc == 0 and "hfim.yaml pins hfim-sdk@1.0" in out
    # the highest tag, and the older version directory stays
    assert sorted(p.name for p in (machine.home / "sdk").iterdir()) == ["1.1.0", "1.3.0"]
    assert run(capsys, "sdk", "install", "hfim-sdk>=1.0,<1.2")[0] == 0
    assert (machine.home / "sdk" / "1.1.0").is_dir()
    # a pin a newer SDK does not satisfy finds the older one beside it
    assert find_sdk(within=">=1.0,<1.2") == machine.home / "sdk" / "1.1.0"
    assert find_sdk(within=">=1.1,<2") == machine.home / "sdk" / "1.3.0"


def _pipx_install(machine, monkeypatch):
    venv = machine.tmp / "tools" / "venvs" / "hfim"
    venv.mkdir(parents=True)
    (venv / "pipx_metadata.json").write_text("{}")
    monkeypatch.setattr(sys, "prefix", str(venv))


def test_update_on_a_mirror_installs_its_latest_tag_and_main_on_request(
        machine, capsys, monkeypatch):
    _pipx_install(machine, monkeypatch)
    rc, out, _ = run(capsys, "update")
    assert rc == 0 and "the latest hfim release is v2.0.0" in out
    rc, _, _ = run(capsys, "update", "main")
    assert rc == 0
    core = f"git+file://{machine.packages.dir}/hfim.git"
    assert machine.pipx_log.read_text().splitlines() == [
        f"pipx install --force {core}@v2.0.0", f"pipx install --force {core}@main"]


def test_update_installs_the_latest_pypi_release_and_main_from_git(
        machine, capsys, monkeypatch):
    import fim.install.remote as remote
    monkeypatch.delenv("HFIM_PACKAGE_ORG")
    monkeypatch.setattr(remote, "_pypi_releases", lambda timeout: ["1.15.5", "1.16.0", "1.9.9"])
    _pipx_install(machine, monkeypatch)
    rc, out, _ = run(capsys, "update")
    assert rc == 0 and "the latest hfim release is v1.16.0" in out
    assert run(capsys, "update", "v1.15.5")[0] == 0
    assert run(capsys, "update", "main")[0] == 0
    assert machine.pipx_log.read_text().splitlines() == [
        "pipx install --force hfim-cli==1.16.0", "pipx install --force hfim-cli==1.15.5",
        "pipx install --force git+https://github.com/HI-REST/hfim.git@main"]


def test_update_falls_back_to_runpip_when_pipx_cannot_reinstall(
        machine, capsys, monkeypatch):
    """pipx with the uv backend refuses `install --force` over an existing
    environment; the update then installs into it with `pipx runpip`."""
    monkeypatch.delenv("HFIM_PACKAGE_ORG")
    _pipx_install(machine, monkeypatch)
    pipx = machine.bin / "pipx"
    pipx.write_text('#!/bin/sh\necho "pipx $*" >> "$FAKE_PIPX_LOG"\n'
                    '[ "$1" = install ] && exit 1\nexit 0\n')
    rc, out, _ = run(capsys, "update", "v1.16.0")
    assert rc == 0 and "installing into it instead" in out
    rc, _, _ = run(capsys, "update", "main")
    assert rc == 0
    main = "git+https://github.com/HI-REST/hfim.git@main"
    assert machine.pipx_log.read_text().splitlines() == [
        "pipx install --force hfim-cli==1.16.0",
        "pipx runpip hfim install --upgrade hfim-cli==1.16.0",
        f"pipx install --force {main}",
        f"pipx runpip hfim install --upgrade --force-reinstall {main}"]


def test_update_in_a_virtual_environment_uses_its_pip(machine, capsys, monkeypatch):
    monkeypatch.delenv("HFIM_PACKAGE_ORG")
    monkeypatch.setattr(sys, "prefix", str(machine.tmp / "venv"))
    monkeypatch.setattr(sys, "base_prefix", "/usr")
    rc, out, _ = run(capsys, "update", "v1.15.5", "--dry-run")
    assert rc == 0
    assert f"  {sys.executable} -m pip install --upgrade hfim-cli==1.15.5" in out.splitlines()
    rc, out, _ = run(capsys, "update", "main", "--dry-run")
    assert "--force-reinstall git+https://github.com/HI-REST/hfim.git@main" in out


def test_update_of_a_user_install_uses_pip_user(machine, capsys, monkeypatch):
    """`pip install --user` (Apple's python3 does it by itself) is updated
    the same way, not refused."""
    from fim.install import self_install
    monkeypatch.delenv("HFIM_PACKAGE_ORG")
    monkeypatch.setattr(self_install, "current",
                        lambda: self_install.SelfInstall(self_install.USER, machine.tmp / "bin"))
    rc, out, _ = run(capsys, "update", "v1.16.1", "--dry-run")
    assert rc == 0
    assert f"  {sys.executable} -m pip install --user --upgrade hfim-cli==1.16.1" in out.splitlines()


def test_update_refuses_a_system_install_and_names_a_virtual_environment(
        machine, capsys, monkeypatch):
    from fim.install import self_install
    monkeypatch.delenv("HFIM_PACKAGE_ORG")
    monkeypatch.setattr(self_install, "current",
                        lambda: self_install.SelfInstall(self_install.SYSTEM))
    rc, out, _ = run(capsys, "update", "v1.16.1", "--dry-run")
    assert rc == 1 and "python3 -m venv ~/.hfim" in out


def test_doctor_warns_when_a_user_install_is_not_on_path(machine, capsys, monkeypatch):
    from fim.install import self_install
    scripts = machine.tmp / "user-bin"
    monkeypatch.setattr(self_install, "current",
                        lambda: self_install.SelfInstall(self_install.USER, scripts))
    _, out, _ = run(capsys, "doctor")
    assert f"command: {scripts / 'hfim'} is not on PATH" in out
    monkeypatch.setenv("PATH", f"{scripts}{os.pathsep}{os.environ['PATH']}")
    scripts.mkdir()
    _, out, _ = run(capsys, "doctor")
    assert "is not on PATH" not in out


def test_a_release_comes_from_pypi_unless_a_mirror_is_stated(monkeypatch):
    from fim.install.remote import core_requirement
    monkeypatch.delenv("HFIM_PACKAGE_ORG", raising=False)
    assert core_requirement("v1.14.0") == "hfim-cli==1.14.0"
    assert core_requirement("main") == "git+https://github.com/HI-REST/hfim.git@main"
    monkeypatch.setenv("HFIM_PACKAGE_ORG", "git@github.com:lab")
    assert core_requirement("v1.14.0") == "git+ssh://git@github.com/lab/hfim.git@v1.14.0"


def test_native_installs_land_in_the_install_home_unless_a_root_is_stated(
        machine, capsys, monkeypatch):
    from fim.install.simulators import native_prefix
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    assert run(capsys, "sim", "install", "hfim-sim-qemu@9.2.3")[0] == 0
    prefix = (machine.home / "sim" / "hfim-sim-qemu" / "9.2.3").resolve()
    assert (prefix / "bin" / "qemu-system-riscv64").is_file()
    sim = resolve_simulator({"simulator": "hfim-sim-qemu@9.2.3"}, "1.13.0")
    assert sim.form == "native" and sim.binary("riscv64") == f"{prefix}/bin/qemu-system-riscv64"

    monkeypatch.setenv("HFIM_NATIVE_ROOT", "/opt/hfim/sim")
    assert native_prefix("hfim-sim-gem5", "23.0.2") == Path("/opt/hfim/sim/hfim-sim-gem5/23.0.2")
    stated = machine.tmp / "opt" / "fim" / "sim"
    monkeypatch.setenv("HFIM_NATIVE_ROOT", str(stated))
    assert run(capsys, "sim", "install", "hfim-sim-gem5@23.0.2")[0] == 0
    assert (stated / "hfim-sim-gem5" / "23.0.2" / "bin" / "qemu-system-riscv64").is_file()
    assert not (machine.home / "sim" / "hfim-sim-gem5").exists()


def test_a_native_install_in_the_old_place_still_resolves_and_doctor_names_it(
        machine, capsys, monkeypatch):
    """hfim before 1.14 put native builds in $HFIM_HOME/../sim (~/sim)."""
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    old = machine.user / "sim" / "hfim-sim-qemu" / "9.2.3"
    (old / "bin").mkdir(parents=True)
    (old / "bin" / "qemu-system-riscv64").write_text("#!/bin/sh\n")
    entry = machine.home / "simulators" / "hfim-sim-qemu" / "9.2.3"
    entry.mkdir(parents=True)
    text = machine.packages.tracked("hfim-sim-qemu", "v9.2.3")["manifest.yaml"].decode()
    (entry / "manifest.yaml").write_text(text.replace("${HFIM_SIM_QEMU}", str(old)))
    sim = resolve_simulator({"simulator": "hfim-sim-qemu@9.2.3"}, "1.13.0")
    assert sim.binary("riscv64") == f"{old}/bin/qemu-system-riscv64"
    rc, out, _ = run(capsys, "doctor")
    assert f"native build beside the install home, where hfim before 1.14 put it ({old})" in out
    # --no-build registers a build where it already is, as a Server Image does
    entry.joinpath("manifest.yaml").unlink()
    src = machine.clone("hfim-sim-qemu", machine.tmp / "src" / "hfim-sim-qemu", "v9.2.3")
    assert run(capsys, "sim", "install", "hfim-sim-qemu", str(src), "--no-build",
               "--no-update")[0] == 0
    assert str(old.resolve()) in (entry / "manifest.yaml").read_text()


def test_the_native_root_is_a_declared_machine_fact_read_only_in_machine_binding():
    from fim.core.configuration import schema
    from tests.configuration import inventory
    v = schema.variable("HFIM_NATIVE_ROOT")
    assert v is not None and v.kind == "machine" and not v.records
    readers = set()
    root = inventory.REPO_ROOT
    for path in sorted((root / "fim").rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        for f, kind, key in inventory.scan_source(rel, path.read_text()):
            if kind == "env" and key == "HFIM_NATIVE_ROOT":
                readers.add(f)
        tree = ast.parse(path.read_text())
        if any(isinstance(n, ast.Constant) and n.value == "HFIM_NATIVE_ROOT"
               for n in ast.walk(tree)) and rel not in ("fim/core/machine_binding.py",
                                                       "fim/core/configuration/schema.py"):
            # Named elsewhere only as a value a Server states, never read.
            assert rel.startswith("fim/provision/"), rel
    assert readers == {"fim/core/machine_binding.py"}
