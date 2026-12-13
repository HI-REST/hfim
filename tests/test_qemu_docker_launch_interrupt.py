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

import contextlib
import os
import shutil
import signal
import subprocess
import sys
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


# -- A `with` statement whose entry is interrupted -----------------------------
#
# Python runs __exit__ only once __enter__ has returned, so nothing but the
# controller can clean up a launch interrupted inside `with controller:`.
# The test checks the container before any explicit stop().

_spawn_signal = {}


def _at_docker_spawn(event, args):
    """Raise SIGINT from CPython's subprocess.Popen audit event, inside the
    spawn of `docker run`, before the client is forked."""
    if event == "subprocess.Popen" and _spawn_signal.pop("armed", False) \
            and list(args[1][:2]) == ["docker", "run"]:
        os.kill(os.getpid(), signal.SIGINT)


sys.addaudithook(_at_docker_spawn)


def _interrupted_entry(c, window):
    real_popen = subprocess.Popen
    real_identity = c._check_launch_identity

    def popen(args, *a, **kw):
        process = real_popen(args, *a, **kw)
        if list(args[:2]) == ["docker", "run"]:
            signal.raise_signal(signal.SIGINT)
        return process

    def identity():
        real_identity()
        signal.raise_signal(signal.SIGINT)

    with contextlib.ExitStack() as stack:
        if window == "inside-popen":
            _spawn_signal["armed"] = True
            stack.callback(_spawn_signal.clear)
        elif window == "after-spawn":
            stack.enter_context(patch.object(qemu_controller.subprocess, "Popen", popen))
        else:
            stack.enter_context(patch.object(c, "_check_launch_identity", identity))
        with pytest.raises(KeyboardInterrupt):
            with c:
                pytest.fail("the with body ran")


@pytest.mark.parametrize("window", ["inside-popen", "after-spawn", "after-readiness"])
def test_an_interrupted_with_entry_leaves_no_container(controller, window):
    _interrupted_entry(controller, window)
    name = controller._container_name
    _assert_gone_and_stays_gone(name)
    assert controller._process is None
    assert controller._containers_pending == {}


def test_a_refused_with_entry_leaves_the_running_instance_alone(controller):
    controller.start()
    name = controller._container_name
    with pytest.raises(RuntimeError, match="already running"):
        with controller:
            pytest.fail("the with body ran")
    assert _state(name) == "running" and controller.is_running()


# -- A runner ended with its process group ------------------------------------
#
# The gateway cancels a job by SIGTERM to its process group, then SIGKILL
# after a grace (server/hfim_server/worker/agent.py, kill_process_group).
# The runner never reaches stop(): nothing the launch made may stay behind,
# neither the container nor a file in the temporary directory.

_RUNNER = r"""
import sys, time
from fim.core.qemu_controller import QEMUController, alloc_free_port_pair
gdb, qmp = alloc_free_port_pair()
c = QEMUController(elf_path=sys.argv[1], qemu_binary=sys.argv[2], docker_image=sys.argv[3],
                   gdb_port=gdb, qmp_port=qmp, machine="virt", cpu="rv64")
build = c._build_docker_cmd
def capped(inner):
    cmd = build(inner)
    cmd[2:2] = ["--cpus", "3", "--memory", "3g"]
    for i, arg in enumerate(cmd[:-1]):
        if arg == "-p":
            cmd[i + 1] = "127.0.0.1:" + cmd[i + 1]
    print("NAME", c._container_name, flush=True)
    return cmd
c._build_docker_cmd = capped
c.start()
print("READY", flush=True)
time.sleep(120)
"""


def test_a_runner_cancelled_with_its_process_group_leaves_nothing(tmp_path):
    reason = _missing()
    if reason:
        pytest.skip(reason)
    temp = tmp_path / "tmp"
    temp.mkdir()
    repo = Path(__file__).resolve().parents[1]
    env = dict(os.environ, TMPDIR=str(temp),
               PYTHONPATH=os.pathsep.join([str(repo), os.environ.get("PYTHONPATH", "")]))
    runner = subprocess.Popen(
        [sys.executable, "-c", _RUNNER, str(ELF), QEMU_IN_IMAGE, IMAGE],
        stdout=subprocess.PIPE, text=True, env=env, cwd=str(tmp_path),
        start_new_session=True)
    name = None
    try:
        for line in runner.stdout:
            if line.startswith("NAME "):
                name = line.split()[1]
            if line.startswith("READY"):
                break
        assert name and _state(name) == "running"
        os.killpg(runner.pid, signal.SIGTERM)
        try:
            runner.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            os.killpg(runner.pid, signal.SIGKILL)
            runner.wait()
        assert _await(name, "absent", 10) == "absent"
        assert sorted(p.name for p in temp.iterdir()) == []
    finally:
        if runner.poll() is None:
            os.killpg(runner.pid, signal.SIGKILL)
            runner.wait()
        if name and _state(name) != "absent":
            subprocess.run(["docker", "rm", "-f", name], capture_output=True)


# -- A terminal Ctrl-C during the create --------------------------------------
#
# A Ctrl-C reaches the whole foreground process group, `docker run` too. The
# runner below pauses itself (SIGSTOP) the moment Popen hands back the client,
# so the client handles the SIGINT first: it exits 130, and the daemon may
# still create the container after that. Python then resumes with the
# KeyboardInterrupt, its caller runs stop(), and no container may remain.

_GROUP_RUNNER = r"""
import json, os, signal, subprocess, sys
from fim.core.qemu_controller import QEMUController, alloc_free_port_pair
gdb, qmp = alloc_free_port_pair()
c = QEMUController(elf_path=sys.argv[1], qemu_binary=sys.argv[2], docker_image=sys.argv[3],
                   gdb_port=gdb, qmp_port=qmp, machine="virt", cpu="rv64")
build = c._build_docker_cmd
def capped(inner):
    cmd = build(inner)
    cmd[2:2] = ["--cpus", "3", "--memory", "3g"]
    for i, arg in enumerate(cmd[:-1]):
        if arg == "-p":
            cmd[i + 1] = "127.0.0.1:" + cmd[i + 1]
    return cmd
c._build_docker_cmd = capped
clients = []
def at_return(frame, event, arg):
    if frame.f_code is subprocess.Popen.__init__.__code__:
        if event == "return" and not clients and list(frame.f_locals["self"].args[:2]) == ["docker", "run"]:
            clients.append(frame.f_locals["self"])
            print("SPAWN", c._container_name, flush=True)
            os.kill(os.getpid(), signal.SIGSTOP)
        return at_return
try:
    sys.settrace(at_return)
    c.start()
    print("NOINT", flush=True)
except KeyboardInterrupt:
    pass
finally:
    sys.settrace(None)
code = clients[0].poll()
c.stop()
print("DONE " + json.dumps(dict(client_exit=code, pending=list(c._containers_pending))), flush=True)
"""


@pytest.mark.parametrize("delay_ms", [18, 20, 22, 30, 60])
def test_a_group_ctrl_c_during_the_create_leaves_no_container(tmp_path, delay_ms):
    reason = _missing()
    if reason:
        pytest.skip(reason)
    repo = Path(__file__).resolve().parents[1]
    env = dict(os.environ,
               PYTHONPATH=os.pathsep.join([str(repo), os.environ.get("PYTHONPATH", "")]))
    runner = subprocess.Popen(
        [sys.executable, "-c", _GROUP_RUNNER, str(ELF), QEMU_IN_IMAGE, IMAGE],
        stdout=subprocess.PIPE, text=True, env=env, cwd=str(tmp_path),
        start_new_session=True)
    name = None
    try:
        for line in runner.stdout:
            if line.startswith("SPAWN "):
                name = line.split()[1]
                break
        assert name
        pid, status = os.waitpid(runner.pid, os.WUNTRACED)
        assert os.WIFSTOPPED(status)
        time.sleep(delay_ms / 1000)
        os.killpg(runner.pid, signal.SIGINT)        # the terminal's Ctrl-C
        time.sleep(0.3)                             # the client handles it first
        os.kill(runner.pid, signal.SIGCONT)
        rest = runner.communicate(timeout=30)[0]
        assert "NOINT" not in rest
        assert runner.returncode == 0, rest
        done = next(line for line in rest.splitlines() if line.startswith("DONE "))
        assert '"pending": []' in done
        _assert_gone_and_stays_gone(name)
    finally:
        if runner.poll() is None:
            os.killpg(runner.pid, signal.SIGKILL)
            runner.wait()
        if name and _state(name) != "absent":
            subprocess.run(["docker", "rm", "-f", name], capture_output=True)


def test_a_qemu_that_exits_before_qmp_fails_fast_and_leaves_no_container(controller):
    """QEMU refuses its command line and exits 1 inside the container: the
    start fails without the CREATE_ANSWER_S wait, as on main, and the
    container is gone."""
    build = controller._build_docker_cmd

    def broken(inner):
        return build(inner + ["-no-such-option"])

    controller._build_docker_cmd = broken
    began = time.monotonic()
    with pytest.raises(RuntimeError, match="exited immediately"):
        controller.start()
    took = time.monotonic() - began
    name = controller._container_name
    assert took < QEMUController.CREATE_ANSWER_S, took
    assert controller._containers_pending == {}
    _assert_gone_and_stays_gone(name)


def _open_fds():
    found = set()
    for entry in os.listdir("/dev/fd" if sys.platform == "darwin" else "/proc/self/fd"):
        try:
            os.fstat(int(entry))
        except OSError:
            continue
        found.add(int(entry))
    return found


def test_failed_launches_without_a_daemon_hold_no_descriptor(tmp_path, monkeypatch):
    """The real docker CLI with DOCKER_HOST on a socket that does not
    exist: every launch and every removal fails. The names stay for a later
    stop(); no descriptor stays, also after the controller is collected."""
    import gc
    import weakref

    if shutil.which("docker") is None:
        pytest.skip("docker is not on PATH")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setenv("DOCKER_HOST", f"unix://{tmp_path}/no-such-docker.sock")
    monkeypatch.setenv("HFIM_QMP_RETRIES", "50")
    gdb, qmp = alloc_free_port_pair()
    c = QEMUController(elf_path=str(ELF), qemu_binary=QEMU_IN_IMAGE, docker_image=IMAGE,
                       gdb_port=gdb, qmp_port=qmp, machine="virt", cpu="rv64")
    gc.collect()
    before = _open_fds()

    def extra():
        for _ in range(40):         # outlast another thread's transient pipes
            gc.collect()
            left = _open_fds() - before
            if not left:
                break
            time.sleep(0.05)
        return left

    for attempt in range(1, 7):
        with pytest.raises(RuntimeError):
            c.start()
        c.stop()
        assert len(c._containers_pending) == attempt
        assert extra() == set()
    ref = weakref.ref(c)
    del c
    assert ref() is None or gc.collect() >= 0
    assert ref() is None and extra() == set()
