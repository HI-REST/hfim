# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""stop() asks the Docker daemon to remove only containers this controller
launched and whose removal the daemon has not confirmed.

stop() runs before every start (a reset) and at cleanup, so a removal per
call was a daemon round trip for nothing on every reset. A container that
was launched keeps its cleanup, also when its start failed readiness, and a
removal the daemon did not confirm is tried again on the next stop(). A
launch whose client never ran (no docker binary) leaves nothing to remove.

"No such container" is final only once no create can still come: the
launch was confirmed (QMP answered from inside the container), or no
client of it has held the launch's lifeline for CREATE_ANSWER_S.

A launch never touches the caller's signal handlers, so a signal that
lands during it reaches its handler as it would anywhere else.

The interrupted launches are covered against a real daemon in
test_qemu_docker_launch_interrupt.py.
"""

import asyncio
import os
import signal
import subprocess
import sys
import threading
import time
from unittest.mock import patch

import pytest

from fim.core.qemu_controller import QEMUController, _ContainerLaunch


def _docker_controller(tmp_path):
    elf = tmp_path / "prog.elf"
    elf.write_bytes(b"\x7fELF")
    return QEMUController(elf_path=str(elf), qemu_binary="/opt/qemu/bin/qemu-system-riscv64",
                          gdb_port=40001, qmp_port=40002,
                          docker_image="hfim-sim-qemu:test")


def _removals(run):
    return [c.args[0] for c in run.call_args_list if c.args and c.args[0][:3] == ["docker", "rm", "-f"]]


def _absent(name="x"):
    return subprocess.CompletedProcess(
        [], 0, b"", f"Error response from daemon: No such container: {name}".encode())


def _removed(name):
    return subprocess.CompletedProcess([], 0, f"{name}\n".encode(), b"")


def _launch(created=False):
    launch = _ContainerLaunch()
    launch.created = created
    return launch


def _client_holding(launch):
    """A process that holds the launch's lifeline, as a `docker run`
    client does from its spawn until it exits."""
    client = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                              pass_fds=(launch.lifeline_w,))
    launch.release_write_end()
    return client


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(QEMUController, "TERMINATE_GRACE_S", 0.3)
    monkeypatch.setattr(QEMUController, "CREATE_ANSWER_S", 0.3)


def test_stop_without_a_launch_asks_the_daemon_nothing(tmp_path):
    c = _docker_controller(tmp_path)
    with patch("fim.core.qemu_controller.subprocess.run") as run:
        c.stop()
        c.stop()
    assert _removals(run) == []


def test_a_launched_container_is_removed_until_the_daemon_confirms(tmp_path):
    c = _docker_controller(tmp_path)
    c._containers_pending["hfim-qemu-x"] = _launch(created=True)
    with patch("fim.core.qemu_controller.subprocess.run") as run:
        run.side_effect = subprocess.TimeoutExpired("docker", 10)
        c.stop()                                    # daemon too slow: kept
        run.side_effect = None
        run.return_value = _absent("hfim-qemu-x")
        c.stop()                                    # confirmed gone
        c.stop()                                    # nothing left to ask
    assert _removals(run) == [["docker", "rm", "-f", "hfim-qemu-x"]] * 2


def test_a_zero_exit_without_the_name_is_not_a_removal(tmp_path, quick):
    """Docker answers a missing container with exit 0 too; only a removal
    echoes the name. A client still holds the lifeline, so the name stays."""
    c = _docker_controller(tmp_path)
    launch = _launch()
    client = _client_holding(launch)
    c._containers_pending["hfim-qemu-x"] = launch
    try:
        with patch("fim.core.qemu_controller.subprocess.run",
                   return_value=subprocess.CompletedProcess([], 0, b"", b"")):
            c.stop()
        assert list(c._containers_pending) == ["hfim-qemu-x"]
    finally:
        client.kill()
        client.wait()
        launch.close()


def test_no_such_container_is_not_final_while_a_client_may_still_create_it(tmp_path, quick):
    """While a client of the launch holds the lifeline it can still create
    the container, and for CREATE_ANSWER_S after the last one ended a create
    it sent can still reach the daemon."""
    c = _docker_controller(tmp_path)
    launch = _launch()
    client = _client_holding(launch)
    c._containers_pending["hfim-qemu-x"] = launch
    with patch("fim.core.qemu_controller.subprocess.run", return_value=_absent()) as run:
        c.stop()                                    # client alive: kept
        assert list(c._containers_pending) == ["hfim-qemu-x"]
        asked_while_alive = len(_removals(run))
        client.kill()
        client.wait()
        ended = time.monotonic()
        c.stop()                                    # asked again after the grace
        assert time.monotonic() - ended >= QEMUController.CREATE_ANSWER_S
        assert c._containers_pending == {}
    assert asked_while_alive >= 2                   # polled while it ran
    assert launch.lifeline is None


def test_a_create_that_lands_after_the_client_ended_is_removed(tmp_path, quick):
    c = _docker_controller(tmp_path)
    launch = _launch()
    client = _client_holding(launch)
    client.kill()
    client.wait()
    c._containers_pending["hfim-qemu-x"] = launch
    answers = iter([_absent(), _removed("hfim-qemu-x")])
    with patch("fim.core.qemu_controller.subprocess.run",
               side_effect=lambda *a, **k: next(answers)) as run:
        c.stop()
    assert len(_removals(run)) == 2 and c._containers_pending == {}


def test_a_start_without_a_docker_binary_leaves_nothing_to_remove(tmp_path):
    """No client ran, so no container can appear: repeated failed starts
    do not pile up removals for every later stop()."""
    c = _docker_controller(tmp_path)
    with patch.dict(os.environ, {"PATH": str(tmp_path / "no-docker-here")}), \
            patch("fim.core.qemu_controller.subprocess.run") as run:
        for _ in range(3):
            began = time.monotonic()
            with pytest.raises(RuntimeError) as err:
                c.start()
            assert time.monotonic() - began < 1.0
            assert isinstance(err.value.__cause__, FileNotFoundError)
            assert c._containers_pending == {}
        c.stop()
    assert _removals(run) == []


def test_a_launch_that_fails_readiness_still_removes_its_container(tmp_path, monkeypatch):
    """docker run was spawned, QMP never answered: the container is removed
    although the start failed, before the client is ended."""
    c = _docker_controller(tmp_path)
    monkeypatch.setenv("HFIM_QMP_RETRIES", "1")
    real_popen = subprocess.Popen
    clients = []

    def popen(cmd, **kw):
        clients.append(real_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kw))
        return clients[-1]

    def run(args, **kw):
        assert clients[0].poll() is None            # asked before the client ends
        return _removed(args[3])

    with patch("fim.core.qemu_controller.subprocess.Popen", side_effect=popen), \
            patch("fim.core.qemu_controller.subprocess.run", side_effect=run) as run:
        with pytest.raises(Exception):
            c.start()
    removals = _removals(run)
    assert len(removals) == 1 and removals[0][3] == c._container_name
    assert c._containers_pending == {} and c._process is None
    assert clients[0].poll() is not None


@pytest.mark.parametrize("returned", [False, True], ids=["inside-popen", "after-popen"])
def test_an_interrupt_right_after_the_spawn_is_cleaned_up_by_start(tmp_path, quick, returned):
    """A SIGINT that lands as soon as the client exists, before or after
    Popen handed back its handle, leaves start() only after start() itself
    had the container removed. The daemon removing it ends the attached
    client, as it ends a real `docker run`."""
    c = _docker_controller(tmp_path)
    real_popen = subprocess.Popen
    clients = []

    def popen(cmd, **kw):
        clients.append(real_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kw))
        if not returned:
            signal.raise_signal(signal.SIGINT)
        return clients[-1]

    def run(args, **kw):
        clients[0].kill()
        clients[0].wait()
        return _removed(args[3])

    real_launch = c._launch

    def launch(cmd):
        with patch.object(c, "_connect_qmp",
                          side_effect=lambda: signal.raise_signal(signal.SIGINT)):
            real_launch(cmd)

    with patch("fim.core.qemu_controller.subprocess.Popen", side_effect=popen), \
            patch("fim.core.qemu_controller.subprocess.run", side_effect=run) as run, \
            patch.object(c, "_launch", side_effect=launch):
        with pytest.raises(KeyboardInterrupt):
            c.start()
    assert clients[0].poll() is not None
    assert _removals(run) == [["docker", "rm", "-f", c._container_name]]
    assert c._containers_pending == {} and c._process is None


# -- Signals that land during a launch ----------------------------------------
#
# Delivered from CPython's subprocess.Popen audit event, inside the spawn,
# with no docker binary on PATH. The controller's launch must hand each one
# to its handler exactly as a bare Popen of the same command does: once per
# delivery, every handler, the caller's handlers left in place, and no
# second delivery to an asyncio loop.

_armed = {}


def _at_spawn(event, args):
    if event != "subprocess.Popen" or not _armed:
        return
    if list(args[1][:2]) != ["docker", "run"]:
        return
    spec, _armed["spec"] = _armed["spec"], ()
    _armed["handlers_at_spawn"] = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}

    def deliver(i):
        if i < len(spec):
            try:
                os.kill(os.getpid(), spec[i])
            finally:
                deliver(i + 1)
    deliver(0)


sys.addaudithook(_at_spawn)


@pytest.fixture
def recording_handlers(tmp_path, monkeypatch):
    if threading.current_thread() is not threading.main_thread():
        pytest.skip("signal handlers need the main thread")
    monkeypatch.setenv("PATH", str(tmp_path / "no-docker-here"))
    received = []

    def report(sig, frame):
        received.append(signal.Signals(sig).name)
        if sig == signal.SIGALRM:
            raise TimeoutError("timed out")
        if sig == signal.SIGINT:
            signal.default_int_handler(sig, frame)

    saved = {s: signal.signal(s, report) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGALRM)}
    try:
        yield received, report
    finally:
        _armed.clear()
        for s, h in saved.items():
            signal.signal(s, h)


def _deliver_during(spawn, spec, received, loop=None):
    received.clear()
    _armed["spec"] = spec
    try:
        spawn()
    except BaseException as e:
        escaped = e
    else:
        escaped = None
    finally:
        _armed.clear()
    if loop is not None:
        loop.run_until_complete(asyncio.sleep(0.05))
    return list(received), escaped


SEQUENCES = [(signal.SIGINT,), (signal.SIGTERM,), (signal.SIGINT, signal.SIGTERM),
             (signal.SIGTERM, signal.SIGTERM), (signal.SIGALRM, signal.SIGINT)]


@pytest.mark.parametrize("spec", SEQUENCES, ids=lambda s: "+".join(x.name for x in s))
def test_signals_during_a_launch_reach_their_handlers_as_without_it(tmp_path, recording_handlers, spec):
    received, _ = recording_handlers
    c = _docker_controller(tmp_path)
    bare, _ = _deliver_during(
        lambda: subprocess.Popen(["docker", "run"], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE),
        spec, received)
    with patch("fim.core.qemu_controller.subprocess.run") as run:
        launched, escaped = _deliver_during(c.start, spec, received)
        c.stop()
    assert launched == bare
    assert escaped is not None
    assert c._containers_pending == {} and _removals(run) == []


def test_a_launch_never_replaces_the_callers_signal_handlers(tmp_path, recording_handlers):
    received, report = recording_handlers
    c = _docker_controller(tmp_path)
    _armed["spec"] = ()
    with pytest.raises(RuntimeError):
        c.start()
    assert set(_armed["handlers_at_spawn"].values()) == {report}
    c.stop()
    assert signal.getsignal(signal.SIGTERM) is report
    received.clear()
    os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(0.01)
    assert received == ["SIGTERM"]


def test_a_signal_during_a_launch_reaches_an_asyncio_loop_once(tmp_path, recording_handlers):
    received, _ = recording_handlers
    c = _docker_controller(tmp_path)
    loop = asyncio.new_event_loop()
    loop.add_signal_handler(signal.SIGTERM, received.append, "SIGTERM")
    try:
        bare, _ = _deliver_during(
            lambda: subprocess.Popen(["docker", "run"]), (signal.SIGTERM,), received, loop)
        launched, _ = _deliver_during(c.start, (signal.SIGTERM,), received, loop)
        c.stop()
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
        loop.close()
    assert bare == ["SIGTERM"]
    assert launched == bare
