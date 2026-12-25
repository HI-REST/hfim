# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Arm and AArch64 float registers are refused where GDB would write them.

The GDB path read them as a number cut to an integer and wrote them as a
decimal, so the row recorded another fault than the one written; v0..v31, the
names auto_registers gives on AArch64, failed on every injection.
"""

from unittest.mock import MagicMock, Mock, patch

import pytest

from fim.campaigns.base_campaign import CampaignSetupError
from fim.campaigns.register_campaign import RegisterCampaign
from fim.core.gdb_controller import GDBController, GDBError
from fim.utils.config import ConfigValidationError, validate_config

MACHINE = {"arm": 0x28, "aarch64": 0xB7, "riscv64": 0xF3}


def _elf(tmp_path, arch):
    path = tmp_path / f"{arch}.elf"
    path.write_bytes(b"\x7fELF" + bytes(14) + MACHINE[arch].to_bytes(2, "little") + bytes(44))
    return str(path)


def _config(**extra):
    return {"benchmark": "t", "seed": 1, "num_injections": 1, "timeout": 10,
            "fault_model": "single_bit_flip", "target_types": ["register"],
            "injection_mode": "timer", **extra}


@pytest.mark.parametrize("arch, targets", [
    ("aarch64", {"target_registers": ["x0", "v0"]}),
    ("aarch64", {"target_registers": ["d3"]}),
    ("aarch64", {"auto_registers": True, "include_floats": True}),
    ("aarch64", {"target_registers": "auto", "include_floats": True}),
    ("arm", {"target_registers": ["s0"]}),
    ("arm", {"target_registers": ["d1"]}),
    ("arm", {"auto_registers": True, "include_floats": True}),
])
@pytest.mark.parametrize("backend", ["qemu", "hardware"])
@pytest.mark.parametrize("known_by", ["elf_path", "arch"])
def test_the_configuration_is_refused(tmp_path, arch, targets, backend, known_by):
    said = {"elf_path": _elf(tmp_path, arch)} if known_by == "elf_path" else {"arch": arch}
    with pytest.raises(ConfigValidationError, match="floating-point registers are not a target"):
        validate_config(_config(simulator_backend=backend, **said, **targets))


def test_a_name_only_arm_has_is_refused_before_the_elf_is_known():
    with pytest.raises(ConfigValidationError, match="Arm or AArch64"):
        validate_config(_config(target_registers=["v0"]))


@pytest.mark.parametrize("said, targets", [
    ({"arch": "riscv64"}, {"target_registers": ["fa0", "s0", "f31"]}),
    ({}, {"target_registers": ["fa0", "s0"]}),
    ({"arch": "riscv64"}, {"auto_registers": True, "include_floats": True}),
    ({"arch": "aarch64"}, {"target_registers": ["x0", "x30"]}),
    ({"arch": "aarch64"}, {"auto_registers": True}),
    # gem5 writes registers with its own injector.
    ({"arch": "aarch64", "simulator_backend": "gem5"}, {"target_registers": ["v0"]}),
])
def test_every_other_register_target_is_still_accepted(said, targets):
    validate_config(_config(**said, **targets))


def _campaign(tmp_path, arch, text):
    cfg = tmp_path / "c.yaml"
    cfg.write_text(
        "benchmark: t\nseed: 1\nnum_injections: 1\ntarget_types: [register]\n"
        "fault_model: single_bit_flip\ntimeout: 10\ninjection_mode: timer\n"
        f"output_dir: {tmp_path}/results\nqemu_path: /usr/bin/true\ngdb_path: /usr/bin/true\n"
        + text)
    campaign = RegisterCampaign(str(cfg))
    campaign._resolve_elf_path = lambda: _elf(tmp_path, arch)
    return campaign


@pytest.mark.parametrize("arch, text", [
    ("aarch64", "auto_registers: true\ninclude_floats: true\n"),
    ("arm", "auto_registers: true\ninclude_floats: true\n"),
    ("arm", "target_registers: [s0]\n"),   # x8 on RISC-V: only the ELF tells
])
def test_setup_refuses_once_it_resolves_the_elf(tmp_path, monkeypatch, arch, text):
    """`hfim run` states no elf_path: the architecture is known at setup."""
    monkeypatch.chdir(tmp_path)
    campaign = _campaign(tmp_path, arch, text)
    with patch("fim.campaigns.base_campaign.QEMUController") as qemu:
        with pytest.raises(CampaignSetupError, match="floating-point registers are not a target"):
            campaign.setup()
    qemu.assert_not_called()


def test_a_replayed_row_is_refused(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rows = tmp_path / "f.csv"
    rows.write_text("injection_id,instruction_count,target_type,target_name,bit_position\n"
                    "1,100,register,x0,1\n2,100,register,v0,1\n")
    campaign = _campaign(tmp_path, "aarch64", "target_registers: [x10]\n")
    campaign._arch_name = "aarch64"
    with pytest.raises(CampaignSetupError, match="v0: floating-point"):
        campaign._get_faultlist_builder().load_from_csv(str(rows))


@pytest.mark.parametrize("arch, name", [("arm", "s0"), ("arm", "d0"),
                                        ("aarch64", "d0"), ("aarch64", "v0")])
def test_the_controller_never_reads_or_writes_one(arch, name):
    gdb = GDBController(gdb_binary="/usr/bin/gdb", arch=arch)
    gdb._connected, gdb._gdbmi = True, MagicMock()
    gdb._execute_command = Mock(return_value=[
        {"type": "result", "message": "done", "payload": {"value": "0"}}])
    with pytest.raises(GDBError, match="infrastructure failure"):
        gdb.read_register(name)
    with pytest.raises(GDBError, match="infrastructure failure"):
        gdb.write_register(name, 0)
    gdb._execute_command.assert_not_called()
