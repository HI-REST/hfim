# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""An interrupt during a container launch leaves no QEMU container behind.

A Ctrl-C (SIGINT) can land after `docker run` was spawned and before the
controller stored the client and the container name. The caller then runs
stop() as cleanup, but if the controller does not know the launch, the
client goes on to create the container and QEMU keeps running, holding the
published gdb and qmp ports. Two windows matter: the container already
runs when the signal lands, and the daemon has not created it yet (a kill
then answers "No such container", and the container appears afterwards).

These tests launch a real paused QEMU in Docker, limited to 3 CPUs and
3 GiB, on loopback ports. Select them with:

    pytest tests/test_qemu_docker_launch_interrupt.py -m live_simulator

Set HFIM_QEMU_TEST_IMAGE to use another QEMU simulator image.
"""

import os
import shutil
import signal
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from fim.core import qemu_controller
from fim.core.qemu_controller import QEMUController, alloc_free_port_pair

pytestmark = pytest.mark.live_simulator

IMAGE = os.environ.get("HFIM_QEMU_TEST_IMAGE", "hfim-sim-qemu:9.2.4")
QEMU_IN_IMAGE = "/opt/qemu/bin/qemu-system-riscv64"
# QEMU only has to load it: the machine stays paused (-S) for the test.
ELF = Path(__file__).resolve().parent / "fixtures/ovp/fibonacci_riscv64.elf"


def _missing():
    if shutil.which("docker") is None:
        return "docker is not on PATH"
    if subprocess.run(["docker", "image", "inspect", IMAGE],
                      capture_output=True).returncode != 0:
        return f"the docker daemon is not running or has no image {IMAGE}"
    return None


def _state(name):
    r = subprocess.run(["docker", "inspect", "-f", "{{.State.Status}}", name],
                       capture_output=True, text=True)
    if r.returncode:
        if "no such" not in r.stderr.lower():
            raise RuntimeError(r.stderr)
        return "absent"
    return r.stdout.strip()


def _await(name, want, seconds):
    end = time.monotonic() + seconds
    while (state := _state(name)) != want and time.monotonic() < end:
        time.sleep(0.05)
    return state


@pytest.fixture
def controller():
    reason = _missing()
    if reason:
        pytest.skip(reason)
    gdb, qmp = alloc_free_port_pair()
    c = QEMUController(elf_path=str(ELF), qemu_binary=QEMU_IN_IMAGE,
                       docker_image=IMAGE, gdb_port=gdb, qmp_port=qmp,
                       machine="virt", cpu="rv64")
    launched = []
    build = c._build_docker_cmd

    def capped(inner):
        cmd = build(inner)
        cmd[2:2] = ["--cpus", "3", "--memory", "3g"]
        for i, arg in enumerate(cmd[:-1]):
            if arg == "-p":
                cmd[i + 1] = "127.0.0.1:" + cmd[i + 1]
        launched.append(c._container_name)
        return cmd

    c._build_docker_cmd = capped
    try:
        yield c
    finally:
        c.stop()
        for name in launched:
            if _state(name) != "absent":
                subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def _interrupt_launch(c, *, after_running):
    """Run c.start() with a SIGINT raised right after `docker run` was
    spawned, as a Ctrl-C landing there would. With after_running, the
    signal waits until the daemon reports the container running."""
    real_popen = subprocess.Popen
    raised = []

    def popen(args, *a, **kw):
        process = real_popen(args, *a, **kw)
        if not raised and list(args[:2]) == ["docker", "run"]:
            raised.append(True)
            if after_running:
                assert _await(c._container_name, "running", 30) == "running"
            signal.raise_signal(signal.SIGINT)
        return process

    with patch.object(qemu_controller.subprocess, "Popen", popen):
        with pytest.raises(KeyboardInterrupt):
            c.start()
    assert raised


def _assert_gone_and_stays_gone(name):
    """The container is gone shortly after stop(), and a client that was
    still on its way to create it does not bring it back."""
    assert _await(name, "absent", 10) == "absent"
    end = time.monotonic() + 3
    while time.monotonic() < end:
        assert _state(name) == "absent"
        time.sleep(0.1)


def test_an_interrupt_once_the_container_runs_leaves_no_container(controller):
    _interrupt_launch(controller, after_running=True)
    name = controller._container_name
    controller.stop()
    _assert_gone_and_stays_gone(name)
    assert controller._containers_pending == {}


def test_an_interrupt_before_the_daemon_creates_it_leaves_no_container(controller):
    _interrupt_launch(controller, after_running=False)
    name = controller._container_name
    controller.stop()
    _assert_gone_and_stays_gone(name)
    assert controller._containers_pending == {}


def test_the_controller_launches_again_after_an_interrupted_launch(controller):
    """The interrupted launch is fully cleaned up: the same controller
    starts and stops a new container on the same ports."""
    _interrupt_launch(controller, after_running=False)
    first = controller._container_name
    controller.stop()
    controller.start()
    second = controller._container_name
    assert second != first and _state(second) == "running"
    controller.stop()
    _assert_gone_and_stays_gone(second)
    assert _state(first) == "absent"
