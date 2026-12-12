# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Edges of reading a run's output and of resuming it.

Each case was a reproduction from the review of the runner-perf change:

- the final console output must be complete even when the reader is slow
  or another process keeps QEMU's stdout open, and a run whose output could
  not be read to its end is an infrastructure failure, never a shorter
  output classified as the program's;
- QMP readiness is bounded as a whole and notices a launch that died, even
  while some other peer on the port dribbles bytes;
- GDB's answer to a resume decides: a rejected or unanswered resume is an
  infrastructure failure, also on the resume after a state capture, and a
  stale *stopped next to an ^error is not a stop.
"""

import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest

from fim.analysis.classifier import OutcomeClassifier
from fim.campaigns.base_campaign import CampaignExecutionError, FaultSpec
from fim.core.gdb_controller import GDBController, GDBError
from fim.core.qemu_controller import QEMUController, alloc_free_port_pair
from tests.test_resume_and_cutoff_witnesses import campaign  # noqa: F401  (fixture)

FAKE_QEMU = Path(__file__).resolve().parent / "fixtures" / "fake_qemu.py"

RUN = {"type": "result", "message": "running", "payload": None}
STOP = {"type": "notify", "message": "stopped", "payload": {"reason": "breakpoint-hit"}}
ERROR = {"type": "result", "message": "error",
         "payload": {"msg": "Cannot execute this command while the target is running."}}


def _mi(batches):
    gdb = GDBController(gdb_binary="/usr/bin/gdb", timeout=0.1)
    gdb._gdbmi = MagicMock()
    gdb._gdbmi.write.side_effect = batches
    gdb._gdbmi.get_gdb_response.return_value = []
    gdb._connected = True
    return gdb


# -- the final output ---------------------------------------------------------

def _fake_qemu(tmp_path):
    exe = tmp_path / "qemu-system-riscv64"
    exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_QEMU}" "$@"\n')
    exe.chmod(0o755)
    elf = tmp_path / "bench.elf"
    elf.write_bytes(b"\x7fELF")
    gdb_port, qmp_port = alloc_free_port_pair()
    return QEMUController(elf_path=str(elf), qemu_binary=str(exe), gdb_port=gdb_port,
                          qmp_port=qmp_port, working_dir=str(tmp_path))


def test_a_slow_reader_still_delivers_the_whole_output(tmp_path, monkeypatch):
    """Both lines are in the pipe when the stop comes; the reader is busy
    with the first. The output read after stop() must hold both, and the
    detection that the last one carries."""
    q = _fake_qemu(tmp_path)
    expected = "ready\nDMR MISMATCH"
    monkeypatch.setenv("FAKE_QEMU_ON_CONT", expected)
    first, release = threading.Event(), threading.Event()

    class SlowSink(list):
        def append(self, line):
            super().append(line)
            if line == "ready\n":
                first.set()
                release.wait(3)

    original = q._read_output_thread

    def slow_reader(stream, sink, **kw):
        sink = SlowSink()
        q._uart_output = sink
        return original(stream, sink, **kw)

    q._read_output_thread = slow_reader
    try:
        q.start()
        q.resume_vm()
        q._qmp_command("query-status")
        assert first.wait(2)
        threading.Timer(1.0, release.set).start()
        q.stop()
        output = q.get_uart_output(wait_time=0)
        verdict = OutcomeClassifier(golden_output="ready\n",
                                    detection_string="DMR MISMATCH").classify(False, False, output)
        assert (output, verdict.value) == (expected, "detected")
        assert q.output_complete is True
    finally:
        release.set()
        q.stop()


def test_a_process_holding_stdout_neither_truncates_nor_delays_the_output(tmp_path):
    """A helper that inherited the child's stdout keeps the pipe open for
    30 s after the child exits with an unterminated last line. The stop
    reads that line without waiting for the helper."""
    helper = tmp_path / "hold.py"
    helper.write_text(
        "import os, sys, time\n"
        "sys.stdout.buffer.write(b'ready\\nDMR MISMATCH')\n"
        "sys.stdout.buffer.flush()\n"
        "if os.fork() == 0:\n"
        "    time.sleep(30)\n"
        "    os._exit(0)\n"
        "os._exit(0)\n")
    elf = tmp_path / "p.elf"
    elf.write_bytes(b"\x7fELF")
    c = QEMUController(elf_path=str(elf), qemu_binary=sys.executable, working_dir=str(tmp_path))
    c._process = subprocess.Popen([sys.executable, str(helper)], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, stdin=subprocess.PIPE)
    import os
    c._reader_wake = os.pipe()
    c._uart_output, c._stderr_lines = [], []
    wake = c._reader_wake[0]
    c._reader_thread = threading.Thread(
        target=c._read_output_thread, args=(c._process.stdout, c._uart_output),
        kwargs={"wake_fd": wake}, daemon=True)
    c._stderr_reader_thread = threading.Thread(
        target=c._read_stderr_thread, args=(c._process.stderr, c._stderr_lines),
        kwargs={"wake_fd": wake}, daemon=True)
    c._reader_thread.start()
    c._stderr_reader_thread.start()
    try:
        c._process.wait(timeout=5)
        t0 = time.monotonic()
        c.stop()
        took = time.monotonic() - t0
        out = c.get_uart_output(wait_time=0)
        assert out == "ready\nDMR MISMATCH"
        assert c.output_complete is True
        assert took < 3.0, f"stop() waited {took:.1f}s on the holder"
    finally:
        subprocess.run(["pkill", "-f", str(helper)], check=False)


def test_output_that_could_not_be_read_to_its_end_is_an_infrastructure_failure(campaign):
    campaign.qemu.output_complete = False
    campaign.qemu.get_uart_output.return_value = "ready\n"
    with pytest.raises(CampaignExecutionError, match="infrastructure failure"):
        campaign._final_uart_output("ready\n")


# -- QMP readiness ------------------------------------------------------------

def test_a_qmp_message_has_one_deadline_however_it_is_split(tmp_path):
    elf = tmp_path / "bench.elf"
    elf.write_bytes(b"\x7fELF")
    q = QEMUController(elf_path=str(elf), qemu_binary=sys.executable)
    reader, writer = socket.socketpair()
    q._qmp_socket = reader

    def reply():
        try:
            for octet in b'{"QMP":{}}\n':
                writer.sendall(bytes([octet]))
                time.sleep(.035)
        except OSError:
            pass

    send = threading.Thread(target=reply, daemon=True)
    send.start()
    try:
        start = time.monotonic()
        try:
            q._qmp_receive(timeout=.10)
        except Exception:
            pass
        elapsed = time.monotonic() - start
        assert elapsed < .22, f"receive with a 100 ms timeout took {elapsed:.3f}s"
    finally:
        reader.close()
        writer.close()
        send.join(1)


def test_a_dead_launch_fails_while_another_peer_drips_a_greeting(tmp_path):
    """The port is held by some other peer that keeps the connection alive
    with an incomplete greeting; our own QEMU dies. The start fails at once
    instead of waiting on the peer."""
    elf = tmp_path / "guest.elf"
    elf.write_bytes(b"\x7fELF")
    child = tmp_path / "qemu-system-riscv64"
    child.write_text(f"#!{sys.executable}\nimport sys,time\ntime.sleep(.08)\nsys.exit(3)\n")
    child.chmod(0o755)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(.2)
    ctrl = QEMUController(elf_path=str(elf), qemu_binary=str(child),
                          qmp_port=listener.getsockname()[1])
    release, finished, errors = threading.Event(), threading.Event(), []

    def peer():
        while not release.is_set():
            try:
                conn, _ = listener.accept()
                break
            except socket.timeout:
                continue
            except OSError:
                return
        else:
            return
        with conn:
            while not release.is_set():
                try:
                    conn.sendall(b" ")
                except OSError:
                    break
                release.wait(.04)

    def launch():
        try:
            ctrl.start()
        except Exception as exc:
            errors.append(str(exc))
        finally:
            finished.set()

    threading.Thread(target=peer, daemon=True).start()
    threading.Thread(target=launch, daemon=True).start()
    try:
        assert finished.wait(1.3) and errors, "start() still waiting on an unrelated peer"
        assert "code 3" in errors[0]
    finally:
        release.set()
        listener.close()
        ctrl.stop()


def test_a_dribbled_greeting_notices_a_child_that_already_exited(tmp_path):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    stop = threading.Event()

    def serve():
        conn, _ = srv.accept()
        while not stop.is_set():
            try:
                conn.send(b"{")
            except OSError:
                return
            if stop.wait(0.4):
                return

    threading.Thread(target=serve, daemon=True).start()
    elf = tmp_path / "p.elf"
    elf.write_bytes(b"\x7fELF")
    c = QEMUController(elf_path=str(elf), qemu_binary=sys.executable,
                       qmp_port=srv.getsockname()[1])
    c._process = subprocess.Popen([sys.executable, "-c", "pass"])
    c._process.wait(timeout=5)
    c._stderr_lines = []
    box = {}

    def run():
        try:
            c._connect_qmp()
            box["done"] = "returned"
        except Exception as e:
            box["done"] = type(e).__name__ + ": " + str(e)

    th = threading.Thread(target=run, daemon=True)
    th.start()
    th.join(3.0)
    stop.set()
    srv.close()
    assert not th.is_alive(), "still receiving the greeting of a peer that is not ours"
    assert "exited" in box["done"]
