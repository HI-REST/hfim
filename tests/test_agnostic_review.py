# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Regression checks from the second review of the QEMU agnosticism fixes, each through a normal entry point. No simulator runs."""
import json
from unittest.mock import Mock, patch

import pytest
import yaml

from fim.campaigns.base_campaign import CampaignSetupError
from fim.campaigns.register_campaign import RegisterCampaign
from fim.cli import _prepare_campaign
from fim.core.gdb_controller import GDBError
from fim.scripts.run_golden import GoldenRunner, GoldenRunError
from fim.utils.config import ConfigValidationError, apply_defaults, validate_config
from tests.artifacts.realrepo import RealRepo


def config(**settings):
    return dict(benchmark="app", seed=7, num_injections=5, fault_model="single_bit_flip",
                target_types=["register"], target_registers=["x10"], timeout=30, **settings)


def checkpoint_runner(root, arch="riscv64", machine="virt"):
    settings = config(arch=arch, qemu_machine=machine, serial_pty=True,
                      injection_mode="breakpoint", checkpoint={"anchor": "fim_init"})
    validate_config(apply_defaults(settings))
    runner = GoldenRunner(benchmark="app", elf_path=str(root / "app.elf"),
                          output_dir=str(root / "golden"))
    runner.config = settings
    runner._arch_name = arch
    runner._ckpt = dict(anchor_addr=0x80000100, anchor_label="fim_init", recycle_every=0)
    runner.gdb = Mock()
    runner.gdb.get_pc.return_value = runner._ckpt["anchor_addr"]
    runner.checkpoint_mgr = Mock()
    runner.checkpoint_mgr.checkpoint_exists.return_value = False
    return runner


def test_single_hart_virt_machine_options_keep_the_uart(tmp_path):
    runner = checkpoint_runner(tmp_path, machine="virt,aia=none")
    # 'xp /1bx 0x10000005' on this RISC-V QEMU machine returned 0x60.
    runner.gdb.read_memory.return_value = bytes([0x60])
    assert runner._create_checkpoint("fim_init")
    runner.gdb.read_memory.assert_called_once_with(0x10000005, 1)


def test_failed_gdb_uart_read_stops_the_explicit_golden(tmp_path):
    runner = checkpoint_runner(tmp_path)
    runner.gdb.read_memory.side_effect = GDBError("Failed to read memory at 0x10000005")
    with pytest.raises(GoldenRunError, match="0x10000005"):
        runner._create_checkpoint("fim_init")


def test_aarch64_virt_never_samples_a_riscv_16550(tmp_path):
    runner = checkpoint_runner(tmp_path, arch="aarch64")
    # For ARM virt, QEMU 9.2.4 maps a PL011 at 0x09000000.
    runner.gdb.read_memory.side_effect = GDBError("no UART at 0x10000005")
    try:
        runner._create_checkpoint("fim_init")
    except GoldenRunError:
        pass
    assert (0x10000005, 1) not in [c.args for c in runner.gdb.read_memory.call_args_list]


def test_d1_does_not_reuse_an_sdk_se_build(tmp_path, monkeypatch):
    repo = RealRepo(tmp_path, monkeypatch, kind="sdk")
    invocation = repo.sdk / "build.sh"
    invocation.write_text('#!/bin/sh\nmkdir -p "$1/build"\nprintf "SE Linux ELF" > "$1/build/app_riscv64_gem5.elf"\n')
    repo.campaign(simulator_backend="gem5", simulator=None, qemu_machine=None,
                  num_cores=1, injection_mode="timer", elf_path=None)
    assert _prepare_campaign(str(repo.path()), build=True, golden=True, build_only=True) == 0
    se_path = repo.root / "benchmarks/app/build/app_riscv64_gem5.elf"
    assert se_path.is_file()
    repo.campaign(gem5_platform="d1", golden_config="golden_d1.py", inject_config="inject_d1.py")
    service = repo.svc()
    lc = service.loader.load(repo.path())
    # No image is named, so none is selected: the SE build is not one.
    assert service.outputs.files(lc)["program_elf"] is None
    assert repo.kinds(allow_build=True)["build"] == "refuse"
    assert _prepare_campaign(str(repo.path()), build=True, golden=True, build_only=True) == 1


def test_legacy_trace_cannot_authorize_two_vcpus_from_maxcpus(tmp_path, monkeypatch):
    # The companion plugin witness measured two started CPUs with '-smp maxcpus=2'.
    settings = config(injection_mode="icount", qemu_args=["-smp", "maxcpus=2"])
    campaign_file = tmp_path / "campaign.yaml"
    campaign_file.write_text(yaml.safe_dump(settings))
    gdir = tmp_path / "golden/app"
    gdir.mkdir(parents=True)
    (gdir/"trace.json").write_text(json.dumps(dict(total_instructions=210, fim_init_icount=9)))
    monkeypatch.chdir(tmp_path)
    with pytest.raises((ConfigValidationError, CampaignSetupError)):
        validate_config(apply_defaults(settings))
        campaign = RegisterCampaign(str(campaign_file))
        campaign._load_instruction_counts()
        print("legacy trace accepted", campaign.total_instructions)


def test_session_uses_the_package_default_for_each_isa(tmp_path, monkeypatch):
    from fim.core import create_simulator_controller
    from fim.core.qemu_launch import default_machine_cpu, qemu_launch
    from fim.core.simulator_manifest import resolve_simulator
    from fim import __version__
    from fim.utils.elf_parser import detect_elf_arch

    project = RealRepo(tmp_path, monkeypatch, kind="sdk")
    project.manifest["archs"] = {"riscv64": {"machine": "virt", "cpu": "rv64", "cpus": ["rv64"]}}
    project.manifest["backends"] = ["qemu"]
    project.write_manifest()
    # Emulate the shipped Linux host toolchains.remote.json. QEMU upstream
    # does not have the XuanTie fork's model name, as its package declares.
    monkeypatch.setattr("fim.utils.elf_parser._load_toolchains",
                        lambda: {"riscv64":{"machine":"virt","cpu":"c906fdv"}})
    elf = tmp_path / "app.elf"
    elf.write_bytes(bytes(18) + bytes.fromhex("f300"))
    params = dict(elf_path=str(elf), qemu_binary="qemu-system-riscv64",
                  gdb_binary="gdb-multiarch", simulator="hfim-sim-qemu@9.2.3")
    pkg = resolve_simulator(params, __version__)
    _, default_machine, default_cpu = default_machine_cpu(detect_elf_arch(str(elf)), pkg.archs)
    expected = qemu_launch(params, default_machine, default_cpu).cpu
    with patch("fim.core.qemu_simulator.QEMUController") as qemu, patch("fim.core.qemu_simulator.GDBController"):
        create_simulator_controller(params).setup(params)
    chosen = qemu.call_args.kwargs["cpu"]
    print("package/golden CPU", expected, "controller CPU", chosen)
    assert chosen == expected == "rv64"
