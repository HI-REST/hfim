# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A slow start is waited for; only a start that fails or never comes fails.

On a loaded host every docker-form start goes through the Docker daemon, and
`docker run` was measured at 7 to 22 s (2026-12-11, about 140 hfim containers
on one host). GDBController.connect() slept a fixed 3 s and then gave the
first command (-file-exec-and-symbols) the 5 s command timeout, so any start
slower than 8 s lost the injection as infrastructure_failure ("Failed to load
symbols"), and the boot retry repeated the same timings. QMP was bounded by a
count of 0.2 s attempts, the same fixed time in another form.

These tests run real processes, not mocks: a fake gdb that stays silent for
a while before it speaks GDB/MI (as gdb inside a slow container does), one
that never speaks, one that exits at once, and a QMP socket that starts
listening late.
"""

import json
import os
import socket
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from fim.core.gdb_controller import GDBController, GDBError
from fim.core.qemu_controller import QEMUController, QMPError
from fim.core.startup import DEFAULT_STARTUP_TIMEOUT, startup_timeout

# The budget the old code gave a native gdb: 0.5 s sleep + 5 s command
# timeout (docker: 3 s + 5 s). The slow fake starts later than that.
OLD_NATIVE_BUDGET = 0.5 + GDBController.COMMAND_TIMEOUT
SLOW_START = OLD_NATIVE_BUDGET + 1.5

FAKE_GDB = textwrap.dedent(r'''
    """A stand-in for `gdb --interpreter=mi3`: silent for DELAY seconds, then
    the GDB/MI start banner, then answers to the commands connect() sends."""
    import os, sys, time
    mode = os.environ.get("FAKE_GDB_MODE", "ok")
    if mode == "die":
        sys.stderr.write("docker: Error response from daemon: test\n")
        sys.stderr.flush()
        sys.exit(125)
    if mode == "silent":
        time.sleep(3600)
    time.sleep(float(os.environ.get("FAKE_GDB_DELAY", "0")))
    out = sys.stdout
    out.write('=thread-group-added,id="i1"\n(gdb) \n')
    out.flush()
    for line in sys.stdin:
        cmd = line.strip()
        if cmd.startswith("-file-exec-and-symbols"):
            if mode == "badelf":
                out.write('^error,msg="No such file or directory."\n(gdb) \n')
            else:
                out.write("^done\n(gdb) \n")
        elif "target extended-remote" in cmd:
            out.write("^done\n(gdb) \n")
        elif cmd in ("-gdb-exit", "detach"):
            out.write("^exit\n" if cmd == "-gdb-exit" else "^done\n(gdb) \n")
            out.flush()
            if cmd == "-gdb-exit":
                break
        else:
            out.write("^done\n(gdb) \n")
        out.flush()
''')


@pytest.fixture
def fake_gdb(tmp_path, monkeypatch):
    script = tmp_path / "fake_gdb.py"
    script.write_text(FAKE_GDB)
    wrapper = tmp_path / "fake-gdb"
    # argv after the wrapper (--interpreter=mi3 --quiet) is ignored.
    wrapper.write_text(f"#!/bin/sh\nexec {sys.executable} -u {script}\n")
    wrapper.chmod(0o755)
    elf = tmp_path / "prog.elf"
    elf.write_bytes(b"\x7fELF" + b"\0" * 60)

    def make(mode="ok", delay=0.0, startup=None):
        monkeypatch.setenv("FAKE_GDB_MODE", mode)
        monkeypatch.setenv("FAKE_GDB_DELAY", str(delay))
        return GDBController(gdb_binary=str(wrapper), port=40123,
                             startup_timeout=startup), str(elf)
    return make


def test_a_gdb_slower_than_the_old_fixed_budget_connects(fake_gdb):
    gdb, elf = fake_gdb(delay=SLOW_START, startup=60)
    t0 = time.monotonic()
    try:
        gdb.connect(elf_path=elf)
        took = time.monotonic() - t0
        assert gdb.is_connected()
        # It really was slower than what the old code waited for.
        assert took >= SLOW_START > OLD_NATIVE_BUDGET
    finally:
        gdb.disconnect()


def test_a_gdb_that_never_speaks_fails_at_the_budget_with_a_clear_message(fake_gdb):
    gdb, elf = fake_gdb(mode="silent", startup=2)
    t0 = time.monotonic()
    with pytest.raises(GDBError, match=r"gdb did not start within 2s \(HFIM_STARTUP_TIMEOUT\)"):
        gdb.connect(elf_path=elf)
    assert time.monotonic() - t0 < 2 + 5
    assert not gdb.is_connected()


def test_a_gdb_that_exits_fails_at_once_with_its_stderr(fake_gdb):
    gdb, elf = fake_gdb(mode="die", startup=120)
    t0 = time.monotonic()
    with pytest.raises(GDBError, match=r"gdb exited with code 125 before it started: docker: Error"):
        gdb.connect(elf_path=elf)
    # The long budget is not spent on a start that already failed.
    assert time.monotonic() - t0 < 10


def test_a_real_symbol_error_fails_at_once_without_a_budget_note(fake_gdb):
    gdb, elf = fake_gdb(mode="badelf", startup=120)
    t0 = time.monotonic()
    with pytest.raises(GDBError) as info:
        gdb.connect(elf_path=elf)
    assert "Failed to load symbols" in str(info.value)
    assert "start-up budget" not in str(info.value)
    assert time.monotonic() - t0 < 10


def test_several_slow_gdbs_started_together_all_connect(fake_gdb):
    """The campaign's shape: many workers start gdb at once and all come up
    late. None is lost."""
    gdbs = [fake_gdb(delay=SLOW_START, startup=60) for _ in range(4)]
    errors = []

    def run(g, elf):
        try:
            g.connect(elf_path=elf)
        except Exception as e:  # collected, asserted below
            errors.append(e)

    threads = [threading.Thread(target=run, args=g) for g in gdbs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    try:
        assert errors == []
        assert all(g.is_connected() for g, _ in gdbs)
    finally:
        for g, _ in gdbs:
            g.disconnect()


def test_the_budget_comes_from_the_environment(monkeypatch):
    monkeypatch.delenv("HFIM_STARTUP_TIMEOUT", raising=False)
    assert startup_timeout() == DEFAULT_STARTUP_TIMEOUT
    assert startup_timeout({"HFIM_STARTUP_TIMEOUT": "45"}) == 45.0
    with pytest.raises(ValueError):
        startup_timeout({"HFIM_STARTUP_TIMEOUT": "0"})
    monkeypatch.setenv("HFIM_STARTUP_TIMEOUT", "33")
    assert GDBController(gdb_binary="gdb").startup_timeout == 33.0
    assert GDBController(gdb_binary="gdb", startup_timeout=7).startup_timeout == 7


# ---------------------------------------------------------------------------
# QMP
# ---------------------------------------------------------------------------

def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _LateQMP:
    """A QMP server that starts listening only after `delay` seconds."""

    def __init__(self, port, delay, name="hfim-ours"):
        self.port, self.delay, self.name = port, delay, name
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        time.sleep(self.delay)
        sock = socket.socket()
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", self.port))
        sock.listen(1)
        conn, _ = sock.accept()
        send = lambda obj: conn.sendall((json.dumps(obj) + "\r\n").encode())
        send({"QMP": {"version": {}, "capabilities": []}})
        buf = b""
        while True:
            data = conn.recv(4096)
            if not data:
                return
            buf += data
            while b"}" in buf:
                line, _, buf = buf.partition(b"}")
                cmd = json.loads(line + b"}")["execute"]
                send({"return": {"name": self.name}} if cmd == "query-name" else {"return": {}})


def _qmp_controller(tmp_path, port):
    elf = tmp_path / "prog.elf"
    elf.write_bytes(b"\x7fELF" + b"\0" * 60)
    c = QEMUController(elf_path=str(elf), qemu_binary="/opt/qemu/bin/qemu-system-riscv64",
                       gdb_port=_free_port(), qmp_port=port, docker_image="hfim-sim-qemu:test")
    c.launch_name = "hfim-ours"
    return c


def test_a_late_qmp_is_waited_for_by_time_not_by_attempts(tmp_path, monkeypatch):
    monkeypatch.delenv("HFIM_QMP_RETRIES", raising=False)
    monkeypatch.setenv("HFIM_STARTUP_TIMEOUT", "30")
    port = _free_port()
    _LateQMP(port, delay=2.0)
    c = _qmp_controller(tmp_path, port)
    c._connect_qmp()
    c._qmp_socket.close()


def test_a_qmp_that_never_answers_fails_at_the_budget(tmp_path, monkeypatch):
    monkeypatch.delenv("HFIM_QMP_RETRIES", raising=False)
    monkeypatch.setenv("HFIM_STARTUP_TIMEOUT", "2")
    c = _qmp_controller(tmp_path, _free_port())
    t0 = time.monotonic()
    with pytest.raises(QMPError, match=r"QMP did not answer within 2s"):
        c._connect_qmp()
    assert time.monotonic() - t0 < 2 + 3


def test_a_qemu_that_exits_while_starting_fails_at_once(tmp_path, monkeypatch):
    monkeypatch.delenv("HFIM_QMP_RETRIES", raising=False)
    monkeypatch.setenv("HFIM_STARTUP_TIMEOUT", "120")
    c = _qmp_controller(tmp_path, _free_port())
    c._process = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stderr.write('port is already allocated'); sys.exit(125)"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    c._process.wait()
    t0 = time.monotonic()
    with pytest.raises(QMPError, match=r"QEMU exited while starting.*rc=125.*port is already allocated"):
        c._connect_qmp()
    assert time.monotonic() - t0 < 5
