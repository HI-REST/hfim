# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The Simulator Machine Binding.

One rule picks the simulator binary for the golden, the campaign, the gem5
launch and the Simulator Install fingerprint of the Records
(fim/core/machine_binding.py). For each way a binary is chosen (a stated
path, the toolchain profile of the ELF's arch, the machine default,
FIM_GEM5_BINARY, a package), the binary the Golden Record fingerprints is the
one the campaign launches.
"""
from pathlib import Path
from types import SimpleNamespace

import pytest

from fim.core.artifacts.adapters.simulator import PackageSimulator
from fim.core.artifacts.inputs import LoadedCampaign
from fim.core.gem5_launch import gem5_launch
from fim.core.machine_binding import gem5_binding, qemu_binding
from fim.utils.config import ConfigValidationError, load_config
from tests.configuration import inventory


class _RecordingHasher:
    def __init__(self):
        self.files = []

    def hash_file(self, path):
        self.files.append(str(path))
        return "sha256:" + Path(path).name


def _fingerprinted(tmp_path, config):
    hasher = _RecordingHasher()
    lc = LoadedCampaign(path=tmp_path / "c.yaml", root=tmp_path, benchmark="b", config=config)
    fp = PackageSimulator(hasher, "1.0").fingerprint(lc)
    return fp, hasher.files


def _exe(tmp_path, name):
    p = tmp_path / name
    p.write_text("#!/bin/sh\n")
    p.chmod(0o755)
    return str(p)


def test_a_stated_qemu_path(tmp_path):
    qemu = _exe(tmp_path, "qemu-stated")
    config = {"qemu_path": qemu}
    _, files = _fingerprinted(tmp_path, config)
    assert files == [qemu] == [qemu_binding(config).binary]


def test_the_toolchain_profile_of_the_elf(tmp_path, monkeypatch):
    qemu = _exe(tmp_path, "qemu-from-profile")
    elf = tmp_path / "b.elf"
    elf.write_bytes(b"\x7fELF")
    import fim.utils.elf_parser as ep
    monkeypatch.setattr(ep, "detect_elf_arch",
                        lambda p: {"name": "riscv64", "qemu_path": qemu, "gdb_path": "gdb-x"})
    config = {"elf_path": str(elf)}
    _, files = _fingerprinted(tmp_path, config)
    binding = qemu_binding(config, str(elf))
    assert binding.source == "toolchains"
    assert files == [qemu] == [binding.binary]
    assert binding.gdb == "gdb-x"


def test_the_machine_default(tmp_path, monkeypatch):
    qemu = _exe(tmp_path, "qemu-default")
    import fim.core.fim as core
    monkeypatch.setattr(core, "DEFAULT_QEMU", qemu)
    _, files = _fingerprinted(tmp_path, {})
    assert files == [qemu] == [qemu_binding({}).binary]


def test_fim_gem5_binary(tmp_path, monkeypatch):
    gem5 = _exe(tmp_path, "gem5.opt")
    monkeypatch.setenv("FIM_GEM5_BINARY", gem5)
    config = {"simulator_backend": "gem5"}
    _, files = _fingerprinted(tmp_path, config)
    assert files == [gem5] == [gem5_launch(config).gem5_binary]
    assert gem5_binding(config).source == "FIM_GEM5_BINARY"


def test_a_stated_gem5_binary_wins_over_the_environment(tmp_path, monkeypatch):
    gem5 = _exe(tmp_path, "gem5-stated.opt")
    monkeypatch.setenv("FIM_GEM5_BINARY", str(tmp_path / "other"))
    config = {"simulator_backend": "gem5", "gem5_binary": gem5}
    _, files = _fingerprinted(tmp_path, config)
    assert files == [gem5] == [gem5_launch(config).gem5_binary]


def test_a_package_binary_is_among_the_fingerprinted_ones():
    package = SimpleNamespace(binary=lambda key: f"/pkg/{key}", gdb="/pkg/gdb",
                              name="hfim-sim-qemu")
    binding = qemu_binding({"arch": "riscv32"}, None, package)
    assert (binding.binary, binding.source, binding.gdb) == ("/pkg/riscv32", "package", "/pkg/gdb")
    gem5_pkg = SimpleNamespace(binary=lambda route: f"/pkg/{route}")
    assert gem5_binding({"gem5_binary": "/x"}, gem5_pkg, "gem5-ruby").binary == "/pkg/gem5-ruby"


@pytest.mark.parametrize("path_key,extra", [("qemu_path", ""),
                                            ("gem5_binary", "simulator_backend: gem5\n")])
def test_a_package_and_a_path_are_refused(tmp_path, path_key, extra):
    p = tmp_path / "c.yaml"
    p.write_text("benchmark: b\nfault_model: single_bit_flip\nnum_injections: 1\nseed: 1\n"
                 "timeout: 10\ntarget_types: [register]\nauto_registers: true\n" + extra +
                 f"simulator: hfim-sim-gem5@1.0\n{path_key}: /opt/x\n")
    with pytest.raises(ConfigValidationError, match="name the same simulator twice"):
        load_config(str(p))


def test_the_launchers_pick_no_binary_themselves():
    rows = [r for r in inventory.scan()
            if r[0] in ("fim/scripts/run_golden.py", "fim/core/gem5_launch.py",
                        "fim/core/artifacts/adapters/simulator.py")
            and r[2] in ("qemu_path", "gdb_path", "gem5_binary")]
    assert not rows, rows
