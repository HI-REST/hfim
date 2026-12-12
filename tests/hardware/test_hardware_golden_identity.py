# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A hardware Golden is identified by the measurement setup that produced
it (the probe package and the probe configuration of the board), not by a
QEMU binary the hardware run never starts."""

from pathlib import Path

from fim.core.artifacts.adapters.simulator import PackageSimulator
from fim.core.artifacts.hashing import ContentHasher
from fim.core.artifacts.inputs import LoadedCampaign


def _setup(tmp_path, hfim_home, probe=True):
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
        "  probe: {managed: true, config: board.cfg}\n")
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
    config, _, board, qemu = _setup(tmp_path, hfim_home, probe=False)
    first = _fp(tmp_path, config)
    assert first.name != "qemu_path"
    assert "external" in first.value
    qemu.write_text("qemu v2\n")
    assert _fp(tmp_path, config) == first
    (board / "board.cfg").write_text("adapter speed 1000\n")
    assert _fp(tmp_path, config) != first
