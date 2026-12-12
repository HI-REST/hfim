# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The UART quiescence check of a serial_pty checkpoint reads the line
status register of the board the golden runs, never QEMU virt's by
default, and refuses a checkpoint it cannot verify."""

from unittest.mock import MagicMock

import pytest
import yaml

from fim.scripts.run_golden import GoldenRunError, GoldenRunner


class _Gdb:
    """Answers a one-byte read of the LSR with `lsr`; records every read."""

    def __init__(self, lsr=0x60):
        self.lsr = lsr
        self.reads = []

    def get_pc(self):
        return 0x80000100

    def read_memory(self, addr, size):
        self.reads.append((addr, size))
        return bytes([self.lsr])

    def delete_all_breakpoints(self):
        pass


def _runner(tmp_path, config, gdb):
    runner = GoldenRunner(benchmark="b", elf_path=str(tmp_path / "b.elf"),
                          output_dir=str(tmp_path / "golden"))
    runner.config = config
    runner._ckpt = {"anchor_addr": 0x80000100, "anchor_label": "fim_init",
                    "recycle_every": 0}
    runner.gdb = gdb
    runner.checkpoint_mgr = MagicMock()
    runner.checkpoint_mgr.checkpoint_exists.return_value = False
    runner._rearm_stop_breakpoints = lambda: None
    runner.instruction_count = 0
    return runner


def _board(tmp_path, emulation):
    path = tmp_path / "board.yaml"
    path.write_text(yaml.safe_dump({"emulation": emulation}))
    return str(path)


def test_virt_reads_its_own_lsr(tmp_path):
    gdb = _Gdb()
    r = _runner(tmp_path, {"serial_pty": True}, gdb)
    assert r._create_checkpoint("fim_init") is True
    assert gdb.reads == [(0x10000005, 1)]


def test_board_declared_lsr_is_read(tmp_path):
    gdb = _Gdb()
    board = _board(tmp_path, {"qemu_machine": "myboard", "uart_lsr": "0x20000005"})
    r = _runner(tmp_path, {"serial_pty": True, "board_spec": board}, gdb)
    assert r._create_checkpoint("fim_init") is True
    assert gdb.reads == [(0x20000005, 1)]


def test_board_declared_lsr_detects_a_byte_in_the_fifo(tmp_path):
    gdb = _Gdb(lsr=0x61)
    board = _board(tmp_path, {"qemu_machine": "myboard", "uart_lsr": 0x20000005})
    r = _runner(tmp_path, {"serial_pty": True, "board_spec": board}, gdb)
    with pytest.raises(GoldenRunError, match="Q1"):
        r._create_checkpoint("fim_init")


def test_other_machine_without_declaration_refuses(tmp_path):
    """A machine HFIM knows no UART for is never read at virt's address,
    and the checkpoint is refused with the declaration that fixes it."""
    gdb = _Gdb()
    r = _runner(tmp_path, {"serial_pty": True, "qemu_machine": "sifive_u"}, gdb)
    with pytest.raises(GoldenRunError, match="emulation.uart_lsr"):
        r._create_checkpoint("fim_init")
    assert gdb.reads == []
    r.checkpoint_mgr.create_checkpoint.assert_not_called()


def test_virt_byte_in_the_fifo_stops_the_golden(tmp_path):
    """A failed check is the golden's error, not a checkpoint quietly
    left out for the campaign to miss at its first restore."""
    gdb = _Gdb(lsr=0x61)
    r = _runner(tmp_path, {"serial_pty": True}, gdb)
    with pytest.raises(GoldenRunError, match="Q1"):
        r._create_checkpoint("fim_init")
    r.checkpoint_mgr.create_checkpoint.assert_not_called()


def test_no_serial_pty_reads_no_uart(tmp_path):
    gdb = _Gdb()
    r = _runner(tmp_path, {"qemu_machine": "sifive_u"}, gdb)
    assert r._create_checkpoint("fim_init") is True
    assert gdb.reads == []


def test_uart_lsr_is_a_known_neutral_board_property(tmp_path):
    from fim.core.artifacts.classification import Group, classify
    from fim.utils.board import check_board_file
    check_board_file(_board(tmp_path, {"uart_lsr": "0x20000005"}))
    assert classify("emulation.uart_lsr", "board") is Group.NEUTRAL


def test_uart_lsr_that_is_no_address_is_refused(tmp_path):
    from fim.utils.board import uart_lsr
    board = _board(tmp_path, {"uart_lsr": "uart0"})
    with pytest.raises(ValueError, match="emulation.uart_lsr"):
        uart_lsr({"board_spec": board})
