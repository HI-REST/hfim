# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The QEMU View.

The golden run and every injection build QEMUController from one QemuLaunch,
and the machine and CPU come from one chain (default_machine_cpu): the ELF's
arch, the simulator package's own entry for that arch, a stated
qemu_cpu / qemu_machine. The campaign and the golden each wrote the chain
out. The reach probes through the real QEMU command line are in
tests/artifacts/test_setting_reach.py (views qemu and qemu_firmware).
"""
import dataclasses

from fim.core.configuration import schema
from fim.core.qemu_launch import QemuLaunch, default_machine_cpu, qemu_launch
from tests.configuration import inventory

RISCV = {"name": "riscv64", "machine": "virt", "cpu": "c906fdv"}


def test_the_package_outranks_the_toolchain_guess():
    assert default_machine_cpu(RISCV) == ("riscv64", "virt", "c906fdv")
    assert default_machine_cpu(RISCV, {"riscv64": {"cpu": "rv64"}}) == ("riscv64", "virt", "rv64")
    assert default_machine_cpu({}) == ("riscv64", "virt", "rv64")


def test_a_stated_cpu_and_machine_win():
    name, machine, cpu = default_machine_cpu(RISCV, {"riscv64": {"cpu": "rv64"}})
    launch = qemu_launch({"qemu_cpu": "c906fdv", "qemu_machine": "sifive_u"}, machine, cpu)
    assert (launch.machine, launch.cpu) == ("sifive_u", "c906fdv")


def test_every_view_field_is_a_setting():
    fields = {f.name for f in dataclasses.fields(QemuLaunch)}
    named = {"machine": "qemu_machine", "cpu": "qemu_cpu", "memory": "qemu_memory",
             "extra_args": "qemu_args"}
    # precise_stops comes from the declared variable HFIM_NO_ONE_INSN_PER_TB.
    fields.discard("precise_stops")
    assert schema.variable("HFIM_NO_ONE_INSN_PER_TB") is not None
    assert all(named.get(f, f) in schema.BY_KEY for f in fields), fields


def test_neither_launcher_reads_the_qemu_keys():
    keys = {"qemu_cpu", "qemu_machine", "qemu_memory", "qemu_args", "serial_pty",
            "firmware_entry", "sd_image_path", "guest_uart_serial"}
    rows = [r for r in inventory.scan()
            if r[0] in ("fim/core/qemu_controller.py", "fim/scripts/run_golden.py",
                        "fim/campaigns/base_campaign.py")
            and r[1] == "key" and r[2] in keys]
    assert not rows, rows
