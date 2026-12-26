# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""auto_registers under docker disassembles with the objdump the simulator
package gives for the architecture of the ELF. hfim-sim-qemu 9.2.4 names one,
for RISC-V, and it was run on AArch64 and Arm ELFs too."""

import subprocess
from types import SimpleNamespace

import pytest

from fim.campaigns import register_campaign
from fim.campaigns.base_campaign import CampaignSetupError
from fim.campaigns.register_campaign import RegisterCampaign

MACHINE = {"arm": 0x28, "aarch64": 0xB7, "riscv64": 0xF3}
TEXT = {"arm": "  0:\tadd\tr0, r1, r2\n", "aarch64": "  0:\tadd\tx0, x1, x2\n",
        "riscv64": "  0:\tadd\ta0,a1,a2\n"}
RISCV = "/usr/bin/riscv64-unknown-elf-objdump"
AARCH64 = "/usr/bin/aarch64-linux-gnu-objdump"


def _pool(tmp_path, monkeypatch, arch, declared, image="hfim-sim-qemu:9.2.4"):
    """(registers, argv of the objdump run) of an auto_registers campaign."""
    elf = tmp_path / "b.elf"
    elf.write_bytes(b"\x7fELF" + bytes(14) + MACHINE[arch].to_bytes(2, "little") + bytes(44))
    cfg = tmp_path / "c.yaml"
    cfg.write_text("benchmark: t\nseed: 1\nnum_injections: 1\ntarget_types: [register]\n"
                   "auto_registers: true\nfault_model: single_bit_flip\ntimeout: 10\n"
                   "injection_mode: timer\n")
    campaign = RegisterCampaign(str(cfg))
    campaign.elf_path = str(elf)
    from fim.core.simulator_manifest import runtime_tools
    tools = declared if isinstance(declared, dict) else {"objdump": declared}
    campaign._qemu_docker_image = image
    campaign._qemu_tools = runtime_tools({"runtime": {"docker": {"tools": tools}}}, "docker")
    campaign._qemu_sim = SimpleNamespace(name="hfim-sim-qemu", version="9.2.4")
    ran = []

    def run(argv, **kw):
        ran.append(argv)
        return SimpleNamespace(stdout=TEXT[arch], stderr="", returncode=0)

    monkeypatch.setattr(register_campaign, "subprocess", SimpleNamespace(
        run=run, CalledProcessError=subprocess.CalledProcessError))
    return campaign._autodetect_registers(arch), ran[0]


@pytest.mark.parametrize("arch, declared, used", [
    ("riscv64", RISCV, RISCV),                                       # as before
    ("riscv64", {"objdump": RISCV, "objdump_by_arch": {"aarch64": AARCH64}}, RISCV),
    ("aarch64", {"objdump": RISCV, "objdump_by_arch": {"aarch64": AARCH64}}, AARCH64),
    ("aarch64", {"objdump": "llvm-objdump", "objdump_by_arch": {"aarch64": AARCH64}}, AARCH64),
    ("aarch64", AARCH64, AARCH64),
    ("arm", "/usr/bin/arm-none-eabi-objdump", "/usr/bin/arm-none-eabi-objdump"),
    ("aarch64", "/usr/bin/llvm-objdump", "/usr/bin/llvm-objdump"),   # one for all
])
def test_the_objdump_of_the_elfs_architecture_runs_in_the_image(tmp_path, monkeypatch, arch, declared, used):
    registers, argv = _pool(tmp_path, monkeypatch, arch, declared)
    assert argv[:3] == ["docker", "run", "--rm"] and argv[5:8] == ["hfim-sim-qemu:9.2.4", used, "-d"]
    assert len(registers) == 3


@pytest.mark.parametrize("arch, declared", [
    ("aarch64", RISCV), ("arm", RISCV), ("arm", {"objdump": RISCV, "objdump_by_arch": {"aarch64": AARCH64}}),
    ("arm", AARCH64), ("aarch64", "/usr/bin/arm-none-eabi-objdump"), ("riscv64", None),
])
def test_a_package_with_none_for_it_stops_with_what_to_do(tmp_path, monkeypatch, arch, declared):
    with pytest.raises(CampaignSetupError) as e:
        _pool(tmp_path, monkeypatch, arch, declared)
    for words in ("auto_registers", "target_registers", arch, "hfim-sim-qemu@9.2.4"):
        assert words in str(e.value)


def test_the_native_form_keeps_the_toolchain_profile(tmp_path, monkeypatch):
    from fim.utils import elf_parser
    monkeypatch.setattr(elf_parser, "detect_elf_arch",
                        lambda path: {"name": "aarch64", "gdb_path": "/opt/bin/aarch64-elf-gdb"})
    _, argv = _pool(tmp_path, monkeypatch, "aarch64", RISCV, image=None)
    assert argv[:2] == ["/opt/bin/aarch64-elf-objdump", "-d"]
