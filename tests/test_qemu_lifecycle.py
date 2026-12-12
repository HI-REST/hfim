# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""QEMUController start, output and stop against a real child process.

tests/fixtures/fake_qemu.py stands in for the QEMU binary: start() launches
it, reaches its QMP socket and checks the launch name, exactly as with
QEMU. What these tests pin down is timing and completeness: start() waits
for readiness rather than a fixed time, stop() does not wait on readers
before the child is asked to end, and no console output written before
the stop is lost.
"""

import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from fim.core.qemu_controller import QEMUController, alloc_free_port_pair

FAKE = Path(__file__).parent / "fixtures" / "fake_qemu.py"


@pytest.fixture
def controller(tmp_path):
    exe = tmp_path / "qemu-system-riscv64"
    exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n')
    exe.chmod(0o755)
    elf = tmp_path / "prog.elf"
    elf.write_bytes(b"\x7fELF")
    gdb_port, qmp_port = alloc_free_port_pair()
    c = QEMUController(elf_path=str(elf), qemu_binary=str(exe),
                       gdb_port=gdb_port, qmp_port=qmp_port,
                       working_dir=str(tmp_path))
    yield c
    c.stop()


def _timed(fn):
    t0 = time.monotonic()
    fn()
    return time.monotonic() - t0


# ---------------------------------------------------------------- start

def test_start_returns_once_qmp_answers(controller):
    """Readiness is the QMP answer, not a fixed sleep (the fake answers
    within a few tens of milliseconds)."""
    elapsed = _timed(controller.start)
    assert controller.is_running()
    assert elapsed < 0.45, f"start() took {elapsed:.3f}s"


def test_start_waits_for_a_slow_qmp(controller, monkeypatch):
    """A QEMU that is slow to open QMP is still waited for."""
    monkeypatch.setenv("FAKE_QEMU_QMP_DELAY", "1.0")
    controller.start()
    assert controller.is_running()


def test_a_child_dying_while_starting_fails_the_start_at_once(controller, monkeypatch):
    """The child is polled on every failed QMP attempt: one that exits
    before QMP answers fails the start with its exit code and stderr,
    without spending the remaining attempts."""
    monkeypatch.setenv("HFIM_QMP_RETRIES", "40")         # 40 x 0.2 s = 8 s
    monkeypatch.setenv("FAKE_QEMU_DIE_AFTER", "0.7")
    monkeypatch.setenv("FAKE_QEMU_DIE_CODE", "3")
    t0 = time.monotonic()
    with pytest.raises(Exception) as exc:
        controller.start()
    elapsed = time.monotonic() - t0
    assert "code 3" in str(exc.value)
    assert "giving up" in str(exc.value)
    assert elapsed < 2.0, f"start() spent {elapsed:.1f}s on a dead child"
    assert controller._process is None


# ---------------------------------------------------------------- stop

def test_stop_of_a_live_quiet_qemu_is_prompt(controller):
    controller.start()
    proc = controller._process
    elapsed = _timed(controller.stop)
    assert proc.poll() is not None, "the child was not reaped"
    assert elapsed < 0.5, f"stop() took {elapsed:.3f}s"


def test_stop_keeps_console_output_still_in_the_pipe(controller, monkeypatch):
    """Output QEMU wrote just before the stop, including a last line with
    no newline, is all in the final output."""
    lines = "".join(f"line {i:04d}\n" for i in range(400))
    monkeypatch.setenv("FAKE_QEMU_ON_CONT", lines + "DETECTED tail")
    controller.start()
    controller.resume_vm()      # the fake writes its output now
    controller.stop()
    out = controller.get_uart_output(wait_time=0)
    assert out == lines + "DETECTED tail"


def test_get_uart_output_reads_an_exited_qemu_through_eof(controller, monkeypatch):
    """After the child exits, the output is read to EOF, without the wait a
    live child gets."""
    monkeypatch.setenv("FAKE_QEMU_ON_CONT", "result 42\nlast")
    controller.start()
    controller.resume_vm()
    controller._qmp_command("quit")
    controller._process.wait(timeout=5)
    t0 = time.monotonic()
    out = controller.get_uart_output(wait_time=5.0)
    assert time.monotonic() - t0 < 1.0
    assert out == "result 42\nlast"


def test_stop_escalates_to_kill_and_reaps(controller, monkeypatch):
    monkeypatch.setenv("FAKE_QEMU_IGNORE_TERM", "1")
    monkeypatch.setattr(QEMUController, "TERMINATE_GRACE_S", 0.5)
    controller.start()
    proc = controller._process
    elapsed = _timed(controller.stop)
    assert proc.returncode == -9
    assert elapsed < 3.0


def test_a_reader_of_one_boot_never_writes_into_the_next(controller, monkeypatch):
    monkeypatch.setenv("FAKE_QEMU_ON_CONT", "first boot\n")
    controller.start()
    controller.resume_vm()
    controller.stop()
    assert controller.get_uart_output(wait_time=0) == "first boot\n"
    monkeypatch.setenv("FAKE_QEMU_ON_CONT", "second boot\n")
    controller.start()
    controller.resume_vm()
    controller.stop()
    assert controller.get_uart_output(wait_time=0) == "second boot\n"


# ---------------------------------------------------------------- gdb attach

def test_a_local_gdb_is_attached_without_a_fixed_wait():
    """The attach answering is the readiness check of a local gdb: its
    stdin pipe holds what is written before it starts."""
    from fim.core.gdb_controller import GDBController
    with patch("fim.core.gdb_controller.GdbController") as gdbmi_class:
        gdbmi_class.return_value.write.return_value = [
            {"type": "result", "message": "done", "payload": None, "token": None}]
        c = GDBController(gdb_binary="/usr/bin/gdb")
        elapsed = _timed(c.connect)
    assert c.is_connected()
    assert elapsed < 0.3, f"connect() took {elapsed:.3f}s"
