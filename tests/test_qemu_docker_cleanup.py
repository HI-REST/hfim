# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""stop() asks the Docker daemon to remove only containers this controller
launched and whose removal the daemon has not confirmed.

stop() runs before every start (a reset) and at cleanup, so a removal per
call was a daemon round trip for nothing on every reset. A container that
was launched keeps its cleanup, also when its start failed readiness, and a
removal the daemon did not confirm is tried again on the next stop(). A
launch whose client never ran (no docker binary) leaves nothing to remove.
The interrupted launches are covered against a real daemon in
test_qemu_docker_launch_interrupt.py.
"""

import os
import signal
import subprocess
import sys
from unittest.mock import patch

import pytest

from fim.core.qemu_controller import QEMUController


def _docker_controller(tmp_path):
    elf = tmp_path / "prog.elf"
    elf.write_bytes(b"\x7fELF")
    return QEMUController(elf_path=str(elf), qemu_binary="/opt/qemu/bin/qemu-system-riscv64",
                          gdb_port=40001, qmp_port=40002,
                          docker_image="hfim-sim-qemu:test")


def _kills(run):
    return [c.args[0] for c in run.call_args_list if c.args and c.args[0][:3] == ["docker", "rm", "-f"]]


class _Client:
    """A `docker run` client as stop() sees it: alive or exited."""

    def __init__(self, alive):
        self.alive = alive

    def poll(self):
        return None if self.alive else 0


def test_stop_without_a_launch_asks_the_daemon_nothing(tmp_path):
    c = _docker_controller(tmp_path)
    with patch("fim.core.qemu_controller.subprocess.run") as run:
        c.stop()
        c.stop()
    assert _kills(run) == []


def test_a_launched_container_is_removed_until_the_daemon_confirms(tmp_path):
    c = _docker_controller(tmp_path)
    c._containers_pending["hfim-qemu-x"] = _Client(alive=False)
    with patch("fim.core.qemu_controller.subprocess.run") as run:
        run.side_effect = subprocess.TimeoutExpired("docker", 10)
        c.stop()                                    # daemon too slow: kept
        run.side_effect = None
        run.return_value = subprocess.CompletedProcess(
            [], 0, b"", b"Error response from daemon: No such container: hfim-qemu-x")
        c.stop()                                    # confirmed gone
        c.stop()                                    # nothing left to ask
    assert _kills(run) == [["docker", "rm", "-f", "hfim-qemu-x"]] * 2


def test_no_such_container_is_not_final_while_its_client_lives(tmp_path):
    """A client that is still alive can still create the container, so the
    daemon not knowing it yet does not end the cleanup."""
    c = _docker_controller(tmp_path)
    client = _Client(alive=True)
    c._containers_pending["hfim-qemu-x"] = client
    gone = subprocess.CompletedProcess(
        [], 0, b"", b"Error response from daemon: No such container: hfim-qemu-x")
    with patch("fim.core.qemu_controller.subprocess.run", return_value=gone) as run:
        c.stop()
        assert list(c._containers_pending) == ["hfim-qemu-x"]
        client.alive = False
        c.stop()
        assert c._containers_pending == {}
    assert len(_kills(run)) == 2


def test_a_start_without_a_docker_binary_leaves_nothing_to_remove(tmp_path):
    """No client ran, so no container can appear: repeated failed starts
    do not pile up removals for every later stop()."""
    c = _docker_controller(tmp_path)
    with patch.dict(os.environ, {"PATH": str(tmp_path / "no-docker-here")}):
        for _ in range(3):
            with pytest.raises(RuntimeError) as err:
                c.start()
            assert isinstance(err.value.__cause__, FileNotFoundError)
            assert c._containers_pending == {}
    with patch("fim.core.qemu_controller.subprocess.run") as run:
        c.stop()
    assert _kills(run) == []


def test_a_launch_that_fails_readiness_still_removes_its_container(tmp_path, monkeypatch):
    """docker run was spawned, QMP never answered: the container is named
    for cleanup although the start failed."""
    c = _docker_controller(tmp_path)
    monkeypatch.setenv("HFIM_QMP_RETRIES", "1")
    real_popen = subprocess.Popen

    def popen(cmd, **kw):
        return real_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kw)

    with patch("fim.core.qemu_controller.subprocess.Popen", side_effect=popen), \
            patch("fim.core.qemu_controller.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess([], 0, b"", b"")
        with pytest.raises(Exception):
            c.start()
    kills = _kills(run)
    assert len(kills) == 1 and kills[0][3] == c._container_name
    assert c._containers_pending == {}


def test_an_interrupt_right_after_the_spawn_leaves_the_launch_owned(tmp_path):
    """A SIGINT that lands as soon as the client exists reaches the caller
    only once the controller holds both the client and the container name,
    so the caller's stop() ends the one and removes the other."""
    c = _docker_controller(tmp_path)
    real_popen = subprocess.Popen

    def popen(cmd, **kw):
        client = real_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kw)
        signal.raise_signal(signal.SIGINT)
        return client

    with patch("fim.core.qemu_controller.subprocess.Popen", side_effect=popen):
        with pytest.raises(KeyboardInterrupt):
            c.start()
    client = c._process
    assert client is not None and client.poll() is None
    assert c._containers_pending == {c._container_name: client}
    with patch("fim.core.qemu_controller.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            [], 0, b"", b"Error response from daemon: No such container: x")
        c.stop()
    assert client.poll() is not None
    assert _kills(run) == [["docker", "rm", "-f", c._container_name]]
    assert c._containers_pending == {}
