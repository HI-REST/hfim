# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A hardware Golden is identified by the measurement setup that produced
it (the probe package and the probe configuration of the board), not by a
QEMU binary the hardware run never starts."""

from pathlib import Path

import pytest

from fim.core.artifacts.adapters.simulator import PackageSimulator
from fim.core.artifacts.hashing import ContentHasher
from fim.core.artifacts.inputs import LoadedCampaign


def _setup(tmp_path, hfim_home, probe=True, managed=True):
    pkg = hfim_home / "probes" / "hfim-probe-test" / "0.12.0"
    pkg.mkdir(parents=True)
    (pkg / "manifest.yaml").write_text(
        "name: hfim-probe-test\nversion: 0.12.0\ncore: '>=1.0'\n"
        "server: {command: srv, args: ['-f', '{config}'], ready: ok}\n")
    (pkg / "srv").write_text("probe server v1\n")
    board = tmp_path / "board"
    board.mkdir()
    (board / "board.cfg").write_text("adapter speed 4000\n")
    (board / "board.yaml").write_text(
        "hardware:\n  debug: {host: 127.0.0.1, port: 3333, threads: [1]}\n"
        f"  probe: {{managed: {'true' if managed else 'false'}, config: board.cfg}}\n")
    qemu = tmp_path / "qemu-system-riscv64"
    qemu.write_text("qemu v1\n")
    config = {"benchmark": "b", "simulator_backend": "hardware",
              "board_spec": str(board / "board.yaml"), "qemu_path": str(qemu)}
    if probe:
        config["probe"] = "hfim-probe-test@0.12.0"
    return config, pkg, board, qemu


def _fp(tmp_path, config):
    lc = LoadedCampaign(path=tmp_path / "c.yaml", root=tmp_path, benchmark="b",
                        config=config)
    return PackageSimulator(ContentHasher(), "1.18.2").fingerprint(lc)


def test_hardware_golden_fingerprints_the_probe_not_qemu(tmp_path, hfim_home):
    config, pkg, board, qemu = _setup(tmp_path, hfim_home)
    first = _fp(tmp_path, config)
    assert first.name != "qemu_path"

    qemu.write_text("qemu v2\n")
    assert _fp(tmp_path, config) == first

    (board / "board.cfg").write_text("adapter speed 1000\n")
    after_cfg = _fp(tmp_path, config)
    assert after_cfg != first

    (pkg / "srv").write_text("probe server v2\n")
    assert _fp(tmp_path, config) != after_cfg


def test_an_external_probe_is_named_as_such(tmp_path, hfim_home):
    config, _, board, qemu = _setup(tmp_path, hfim_home, probe=False, managed=False)
    first = _fp(tmp_path, config)
    assert first.name != "qemu_path"
    assert "external" in first.value
    qemu.write_text("qemu v2\n")
    assert _fp(tmp_path, config) == first
    (board / "board.cfg").write_text("adapter speed 1000\n")
    assert _fp(tmp_path, config) != first


def test_an_unmanaged_probe_ignores_a_pinned_package(tmp_path, hfim_home):
    """hfim starts no probe server when hardware.probe.managed is false: a
    package the template pins is not what measures."""
    config, pkg, board, _ = _setup(tmp_path, hfim_home, managed=False)
    first = _fp(tmp_path, config)
    assert "external" in first.value
    (pkg / "srv").write_text("probe server v2\n")
    assert _fp(tmp_path, config) == first
    (board / "board.cfg").write_text("adapter speed 1000\n")
    assert _fp(tmp_path, config) != first


def test_a_managed_probe_follows_the_launch_path(tmp_path, hfim_home):
    """A bare server command runs from the PATH the manifest gives the
    launch: that program is the one fingerprinted."""
    import yaml
    config, pkg, _, _ = _setup(tmp_path, hfim_home)
    manifest = pkg / "manifest.yaml"
    data = yaml.safe_load(manifest.read_text())
    data["server"]["command"] = "hfim-fixture-probe"
    data["env"] = {"PATH": "{root}/tools"}
    manifest.write_text(yaml.safe_dump(data))
    (pkg / "tools").mkdir()
    exe = pkg / "tools" / "hfim-fixture-probe"
    exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    first = _fp(tmp_path, config)
    exe.write_text("#!/bin/sh\nexit 42\n")
    assert _fp(tmp_path, config) != first


def test_a_managed_probe_without_a_package_is_refused(tmp_path, hfim_home):
    from fim.core.artifacts.adapters.simulator import SimulatorRefused
    config, _, _, _ = _setup(tmp_path, hfim_home, probe=False, managed=True)
    with pytest.raises(SimulatorRefused, match="managed is true"):
        _fp(tmp_path, config)
