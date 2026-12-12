# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""stop() asks the Docker daemon to kill only containers this controller
launched and whose removal the daemon has not confirmed.

stop() runs before every start (a reset) and at cleanup, so a kill per
call was a daemon round trip for nothing on every reset. A container that
was launched keeps its cleanup, also when its start failed readiness, and a
kill the daemon did not confirm is tried again on the next stop().
"""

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
    return [c.args[0] for c in run.call_args_list if c.args and c.args[0][:2] == ["docker", "kill"]]


def test_stop_without_a_launch_asks_the_daemon_nothing(tmp_path):
    c = _docker_controller(tmp_path)
    with patch("fim.core.qemu_controller.subprocess.run") as run:
        c.stop()
        c.stop()
    assert _kills(run) == []


def test_a_launched_container_is_killed_until_the_daemon_confirms(tmp_path):
    c = _docker_controller(tmp_path)
    c._containers_pending.append("hfim-qemu-x")
    with patch("fim.core.qemu_controller.subprocess.run") as run:
        run.side_effect = subprocess.TimeoutExpired("docker", 10)
        c.stop()                                    # daemon too slow: kept
        run.side_effect = None
        run.return_value = subprocess.CompletedProcess(
            [], 1, b"", b"Error response from daemon: No such container: hfim-qemu-x")
        c.stop()                                    # confirmed gone
        c.stop()                                    # nothing left to ask
    assert _kills(run) == [["docker", "kill", "hfim-qemu-x"]] * 2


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
    assert len(kills) == 1 and kills[0][2] == c._container_name
    assert c._containers_pending == []


def test_an_interrupt_right_after_the_spawn_keeps_the_container_for_stop(tmp_path):
    """SIGINT lands after docker run was spawned, before start() records
    anything else: stop() must still ask the daemon to kill the container."""
    c = _docker_controller(tmp_path)

    def popen(cmd, **kw):
        raise KeyboardInterrupt  # stands for a signal right at the spawn

    with patch("fim.core.qemu_controller.subprocess.Popen", side_effect=popen), \
            patch("fim.core.qemu_controller.subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess([], 0, b"", b"")
        with pytest.raises(KeyboardInterrupt):
            c.start()
        c.stop()
    kills = _kills(run)
    assert len(kills) == 1 and kills[0][2] == c._container_name
    assert c._containers_pending == []
