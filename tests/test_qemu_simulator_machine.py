# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The QEMU simulator controller boots the machine and CPU the campaign,
its board and its ELF name, through the same chain as the golden run and
the campaign (fim.core.qemu_launch), and never a vendor CPU of its own."""

from unittest.mock import MagicMock, patch

import pytest
import yaml

from fim.core import create_simulator_controller


def _setup(config):
    with patch("fim.core.qemu_simulator.QEMUController") as qemu, \
         patch("fim.core.qemu_simulator.GDBController"):
        create_simulator_controller({"simulator_backend": "qemu"}).setup(config)
    return qemu.call_args.kwargs


@pytest.fixture
def base(tmp_path):
    elf = tmp_path / "b.elf"
    elf.write_bytes(b"\x7fELF" + b"\0" * 60)
    return {"elf_path": str(elf), "qemu_binary": "qemu-system-riscv64",
            "gdb_binary": "gdb"}


def test_the_campaign_machine_and_cpu_are_booted(base):
    kw = _setup(dict(base, qemu_machine="sifive_u", qemu_cpu="sifive-u54"))
    assert (kw["machine"], kw["cpu"]) == ("sifive_u", "sifive-u54")


def test_the_board_machine_and_cpu_are_booted(base, tmp_path):
    board = tmp_path / "board.yaml"
    board.write_text(yaml.safe_dump(
        {"emulation": {"qemu_machine": "myboard", "qemu_cpu": "mycpu"}}))
    kw = _setup(dict(base, board_spec=str(board)))
    assert (kw["machine"], kw["cpu"]) == ("myboard", "mycpu")


def test_nothing_stated_boots_no_vendor_cpu(base, monkeypatch):
    monkeypatch.setattr("fim.utils.elf_parser._load_toolchains", lambda: {})
    kw = _setup(base)
    assert (kw["machine"], kw["cpu"]) == ("virt", "rv64")


def test_explicit_controller_keys_still_win(base):
    kw = _setup(dict(base, machine="virt", cpu="c906fdv", qemu_cpu="rv64"))
    assert (kw["machine"], kw["cpu"]) == ("virt", "c906fdv")
