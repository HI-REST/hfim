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
launch was confirmed (QMP answered from inside the container), its client
exited on its own with QEMU's status, or the answer was asked for
CREATE_ANSWER_S or more after the launch's lifeline was seen at end of file.
An interrupted spawn keeps its name even when its client has exited; only
Popen's own fork or exec failure drops it at once.

The lifeline's descriptors are owned by objects from the moment they exist,
so an interrupt at any line of a launch or of its cleanup, an unreachable
daemon or a collected controller leaves no descriptor open, and an
interrupt never leaves start() as a different exception.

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
                              pass_fds=(launch.client_end,))
    launch.release_client_end()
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
    assert launch.closed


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


# -- A launch whose outcome is uncertain ----------------------------------------
#
# A Ctrl-C reaches the whole process group: the `docker run` client can exit
# (130) after it sent its create and before Python handles the interrupt.
# The client having exited does not prove that no container is coming, so
# the name stays until the daemon answers "No such container" to a request
# made CREATE_ANSWER_S or more after the lifeline was seen at end of file.

def _ended_client_then(exc, clients):
    """A Popen that starts a client holding the lifeline, lets it exit as a
    `docker run` ended by the same Ctrl-C would, and then raises exc as the
    interrupt reaching Python at Popen's return."""
    real_popen = subprocess.Popen

    def popen(cmd, **kw):
        client = real_popen([sys.executable, "-c", "import sys; sys.exit(130)"], **kw)
        client.wait()
        clients.append(client)
        raise exc
    return popen


def test_an_interrupted_spawn_whose_client_exited_still_removes_its_create(tmp_path, quick):
    c = _docker_controller(tmp_path)
    clients = []
    answers = iter([_absent(), _removed("x")])
    # A spawn that reached Popen had a `docker` on PATH (the CI host may not).
    with patch("fim.core.qemu_controller.shutil.which", return_value="/usr/bin/docker"), \
            patch("fim.core.qemu_controller.subprocess.Popen",
               side_effect=_ended_client_then(KeyboardInterrupt(), clients)), \
            patch("fim.core.qemu_controller.subprocess.run",
                  side_effect=lambda args, **k: (_removed(args[3]) if next(answers).stdout
                                                 else _absent(args[3]))) as run:
        with pytest.raises(KeyboardInterrupt):
            c.start()
    assert clients and clients[0].returncode == 130
    assert _removals(run) == [["docker", "rm", "-f", c._container_name]] * 2
    assert c._containers_pending == {}


def test_no_such_container_is_final_only_when_asked_after_the_window(tmp_path, quick):
    c = _docker_controller(tmp_path)
    clients = []
    asked = []

    def run(args, **kw):
        asked.append(time.monotonic())
        return _absent(args[3])

    # A spawn that reached Popen had a `docker` on PATH (the CI host may not).
    with patch("fim.core.qemu_controller.shutil.which", return_value="/usr/bin/docker"), \
            patch("fim.core.qemu_controller.subprocess.Popen",
               side_effect=_ended_client_then(KeyboardInterrupt(), clients)), \
            patch("fim.core.qemu_controller.subprocess.run", side_effect=run):
        began = time.monotonic()
        with pytest.raises(KeyboardInterrupt):
            c.start()
    assert c._containers_pending == {}
    assert len(asked) >= 2
    assert asked[-1] - began >= QEMUController.CREATE_ANSWER_S


def test_a_failed_exec_with_a_client_gone_drops_the_name_at_once(tmp_path, quick):
    """Popen's own OSError (fork or exec failed) with nothing holding the
    lifeline is definite: no daemon call, no window."""
    c = _docker_controller(tmp_path)
    clients = []
    with patch("fim.core.qemu_controller.subprocess.Popen",
               side_effect=_ended_client_then(PermissionError(13, "denied"), clients)), \
            patch("fim.core.qemu_controller.subprocess.run") as run:
        began = time.monotonic()
        with pytest.raises(RuntimeError):
            c.start()
        assert time.monotonic() - began < QEMUController.CREATE_ANSWER_S
    assert _removals(run) == [] and c._containers_pending == {}


def test_a_qemu_that_exits_before_qmp_fails_without_the_create_window(tmp_path, monkeypatch):
    """The client exited on its own with QEMU's status: `docker run` gets
    that only after the container ran, so "No such container" is final at
    once and the start fails without waiting CREATE_ANSWER_S."""
    c = _docker_controller(tmp_path)
    monkeypatch.setenv("HFIM_QMP_RETRIES", "50")
    real_popen = subprocess.Popen

    def popen(cmd, **kw):
        return real_popen([sys.executable, "-c", "import sys; sys.exit(1)"], **kw)

    with patch("fim.core.qemu_controller.subprocess.Popen", side_effect=popen), \
            patch("fim.core.qemu_controller.subprocess.run",
                  side_effect=lambda args, **k: _absent(args[3])) as run:
        began = time.monotonic()
        with pytest.raises(RuntimeError, match="exited immediately with code 1"):
            c.start()
        took = time.monotonic() - began
    assert took < QEMUController.CREATE_ANSWER_S, took
    assert len(_removals(run)) == 1 and c._containers_pending == {}


# -- An interrupt between a reader's creation and its start ---------------------

@pytest.mark.parametrize("reader", ["_read_output_thread", "_read_stderr_thread"])
def test_an_interrupt_before_a_reader_starts_escapes_unchanged(tmp_path, reader):
    """stop() must not join a reader that never started (RuntimeError):
    the KeyboardInterrupt leaves start() as it came, the client is ended,
    and the controller can start again."""
    c = _docker_controller(tmp_path)
    real_popen = subprocess.Popen
    clients = []

    def popen(cmd, **kw):
        clients.append(real_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kw))
        return clients[-1]

    def run(args, **kw):
        for client in clients:
            if client.poll() is None:
                client.kill()
                client.wait()
        return _removed(args[3])

    real_thread = threading.Thread

    class Thread(real_thread):
        def start(self):
            if getattr(self._target, "__name__", "") == reader:
                raise KeyboardInterrupt
            super().start()

    with patch("fim.core.qemu_controller.subprocess.Popen", side_effect=popen), \
            patch("fim.core.qemu_controller.subprocess.run", side_effect=run), \
            patch.object(threading, "Thread", Thread):
        with pytest.raises(KeyboardInterrupt) as err:
            c.start()
    assert type(err.value) is KeyboardInterrupt
    assert c._process is None and c._containers_pending == {}
    assert clients[0].poll() is not None


def test_an_interrupted_reader_start_is_not_retried_as_a_failed_boot(tmp_path):
    """Through the campaign's boot retry: an interrupt ends the boot, it is
    not one of the attempts that may fail."""
    from types import SimpleNamespace
    from unittest.mock import Mock

    from fim.campaigns.base_campaign import BaseCampaign

    c = _docker_controller(tmp_path)
    campaign = SimpleNamespace(
        qemu=c, clock=SimpleNamespace(injection_mode="icount"), logger=Mock(),
        run_context=SimpleNamespace(fresh_ports_per_launch=False), gdb=None,
        _prepare_serial_feeder=Mock(), _take_fresh_ports=Mock())
    real_popen = subprocess.Popen
    clients = []

    def popen(cmd, **kw):
        clients.append(real_popen([sys.executable, "-c", "import time; time.sleep(30)"], **kw))
        return clients[-1]

    def run(args, **kw):
        for client in clients:
            if client.poll() is None:
                client.kill()
                client.wait()
        return _removed(args[3])

    real_thread = threading.Thread

    class Thread(real_thread):
        def start(self):
            if getattr(self._target, "__name__", "") == "_read_stderr_thread":
                raise KeyboardInterrupt
            super().start()

    with patch("fim.core.qemu_controller.subprocess.Popen", side_effect=popen), \
            patch("fim.core.qemu_controller.subprocess.run", side_effect=run), \
            patch.object(threading, "Thread", Thread):
        with pytest.raises(KeyboardInterrupt):
            BaseCampaign._start_qemu_for_injection(campaign)
    assert len(clients) == 1
    assert campaign.logger.warning.call_args_list == []
    assert not campaign._prepare_serial_feeder.called


# -- Descriptors -----------------------------------------------------------------

def _open_fds():
    found = set()
    for entry in os.listdir("/dev/fd" if sys.platform == "darwin" else "/proc/self/fd"):
        fd = int(entry)
        try:
            os.fstat(fd)
        except OSError:
            continue
        found.add(fd)
    return found


def _extra_fds(before):
    """Descriptors open now that were not before. Another thread of the
    test process (the pytest memory watchdog runs `ps` every 2 s) opens
    pipes for a moment; a leak is still there after they are gone."""
    import gc
    for _ in range(40):
        gc.collect()
        extra = _open_fds() - before
        if not extra:
            break
        time.sleep(0.05)
    return extra


def _unreachable(args, **kw):
    return subprocess.CompletedProcess(
        args, 1, b"", b"Cannot connect to the Docker daemon at unix:///nowhere.sock.")


def test_failed_launches_with_the_daemon_unreachable_hold_no_descriptor(tmp_path, monkeypatch):
    """The client exits (no daemon), every removal fails: the names stay
    for a later stop(), the lifelines do not, before and after the
    controller is collected."""
    import gc
    import weakref

    monkeypatch.setenv("HFIM_QMP_RETRIES", "50")
    real_popen = subprocess.Popen

    def popen(cmd, **kw):
        return real_popen([sys.executable, "-c", "import sys; sys.exit(125)"], **kw)

    c = _docker_controller(tmp_path)
    gc.collect()
    before = _open_fds()
    with patch("fim.core.qemu_controller.subprocess.Popen", side_effect=popen), \
            patch("fim.core.qemu_controller.subprocess.run", side_effect=_unreachable):
        for attempt in range(1, 7):
            with pytest.raises(RuntimeError):
                c.start()
            c.stop()
            gc.collect()
            assert len(c._containers_pending) == attempt
            assert _extra_fds(before) == set()
    ref = weakref.ref(c)
    del c
    gc.collect()
    assert ref() is None and _extra_fds(before) == set()


def test_a_collected_controller_closes_a_lifeline_a_client_still_holds(tmp_path, monkeypatch):
    """A helper of the client still holds the lifeline after stop() (so the
    kept end stays open and the name pending); collecting the controller
    closes it."""
    import gc
    import weakref

    monkeypatch.setattr(QEMUController, "TERMINATE_GRACE_S", 0.3)
    monkeypatch.setenv("HFIM_QMP_RETRIES", "50")
    real_popen = subprocess.Popen
    helpers = tmp_path / "helper.pid"

    def popen(cmd, **kw):
        # The client exits; a helper it started keeps the lifeline.
        return real_popen(
            [sys.executable, "-c",
             "import subprocess, sys; p = subprocess.Popen([sys.executable, '-c', "
             "'import time; time.sleep(30)'], close_fds=False); "
             f"open({str(helpers)!r}, 'w').write(str(p.pid)); sys.exit(125)"], **kw)

    c = _docker_controller(tmp_path)
    gc.collect()
    before = _open_fds()
    try:
        with patch("fim.core.qemu_controller.subprocess.Popen", side_effect=popen), \
                patch("fim.core.qemu_controller.subprocess.run", side_effect=_unreachable):
            with pytest.raises(RuntimeError):
                c.start()
            c.stop()
        assert len(c._containers_pending) == 1
        assert len(_extra_fds(before)) == 1             # the kept end, while held
        ref = weakref.ref(c)
        del c
        gc.collect()
        assert ref() is None and _extra_fds(before) == set()
    finally:
        if helpers.exists():
            try:
                os.kill(int(helpers.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


# -- An interrupt at any line of a launch or of its cleanup -----------------------
#
# The interrupt is raised from a line trace, as a signal handled at the start
# of that line. After it, one more stop() must leave no client, no pending
# name and no descriptor of the launch.

def _launch_code_objects():
    from fim.core import qemu_controller
    codes = {QEMUController.start.__code__, QEMUController._launch.__code__,
             QEMUController._forget_container.__code__}
    for value in vars(_ContainerLaunch).values():
        value = getattr(value, "fget", value)
        if hasattr(value, "__code__"):
            codes.add(value.__code__)
    helper = getattr(qemu_controller, "_close_lifeline", None)
    if helper is not None:
        codes.add(helper.__code__)
    return codes


def _stop_code_objects():
    codes = _launch_code_objects() | {
        QEMUController.stop.__code__, QEMUController._remove_pending_containers.__code__,
        QEMUController._ask_daemon_to_remove.__code__}
    helper = getattr(QEMUController, "_stop_after_failed_start", None)
    if helper is not None:
        codes.add(helper.__code__)
    return codes


class _Harness:
    def __init__(self, tmp_path):
        self.c = _docker_controller(tmp_path)
        self.clients = []
        real_popen = subprocess.Popen

        def popen(cmd, **kw):
            self.clients.append(real_popen(
                [sys.executable, "-c", "import time; time.sleep(30)"], **kw))
            return self.clients[-1]

        def run(args, **kw):
            # The daemon removing the container ends its attached client.
            for client in self.clients:
                if client.poll() is None:
                    client.kill()
                    client.wait()
            return _removed(args[3])

        self.patches = [patch("fim.core.qemu_controller.subprocess.Popen", side_effect=popen),
                        patch("fim.core.qemu_controller.subprocess.run", side_effect=run),
                        patch.object(self.c, "_connect_qmp")]

    def __enter__(self):
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self.patches):
            p.stop()
        for client in self.clients:
            if client.poll() is None:
                client.kill()
                client.wait()


def _lines_run(codes, action):
    seen = []

    def trace(frame, event, arg):
        if frame.f_code in codes:
            if event == "line" and (frame.f_code, frame.f_lineno) not in seen:
                seen.append((frame.f_code, frame.f_lineno))
            return trace
        return None

    sys.settrace(trace)
    try:
        action()
    finally:
        sys.settrace(None)
    return seen


def _interrupt_at(where, action):
    hit = []

    def trace(frame, event, arg):
        if frame.f_code is where[0]:
            if event == "line" and frame.f_lineno == where[1] and not hit:
                hit.append(True)
                raise KeyboardInterrupt
            return trace
        return trace if frame.f_code in _stop_code_objects() else None

    escaped = None
    sys.settrace(trace)
    try:
        action()
    except BaseException as e:
        escaped = type(e).__name__
    finally:
        sys.settrace(None)
    return bool(hit), escaped


@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
@pytest.mark.parametrize("phase", ["launch", "cleanup"])
def test_an_interrupt_at_any_line_leaves_nothing_after_the_next_stop(tmp_path, monkeypatch, phase):
    import gc

    monkeypatch.setattr(QEMUController, "TERMINATE_GRACE_S", 0.3)
    monkeypatch.setattr(QEMUController, "CREATE_ANSWER_S", 0.1)
    monkeypatch.setattr(QEMUController, "_POLL_S", 0.01)
    codes = _launch_code_objects() if phase == "launch" else _stop_code_objects()

    def interrupted_launch(h):
        # The launch is interrupted right after the spawn, so its cleanup
        # has a pending, unconfirmed name to settle.
        try:
            with patch.object(h.c, "_connect_qmp", side_effect=KeyboardInterrupt):
                h.c.start()
        except KeyboardInterrupt:
            pass

    with _Harness(tmp_path) as h:
        h.c.start()
        h.c.stop()
        gc.collect()
        before = _open_fds()
        if phase == "launch":
            points = _lines_run(codes, h.c.start)
            h.c.stop()
        else:
            points = _lines_run(codes, lambda: interrupted_launch(h))
            h.c.stop()
        assert points
        gc.collect()
        assert _extra_fds(before) == set()

        leaks = []
        for where in points:
            if phase == "launch":
                hit, escaped = _interrupt_at(where, h.c.start)
            else:
                hit, escaped = _interrupt_at(where, lambda: interrupted_launch(h))
            try:
                h.c.stop()
                stop_error = None
            except Exception as e:
                stop_error = repr(e)
            gc.collect()
            state = dict(
                hit=hit, escaped=escaped, stop_error=stop_error,
                extra=sorted(_extra_fds(before)),
                pending=list(h.c._containers_pending),
                process=h.c._process is not None,
                clients=[cl.pid for cl in h.clients if cl.poll() is None])
            if (escaped not in (None, "KeyboardInterrupt") or stop_error or state["extra"]
                    or state["pending"] or state["process"] or state["clients"]):
                leaks.append((where[0].co_name, where[1], state))
        assert leaks == [], "\n".join(map(repr, leaks))


def test_a_closed_launch_disarms_its_finalizer():
    """Once both lifeline ends are closed the finalizer is detached, so
    collecting the record runs no weakref callback, in which a Ctrl-C would
    be printed and lost instead of stopping the campaign."""
    from fim.core.qemu_controller import _ContainerLaunch
    launch = _ContainerLaunch()
    assert launch._finalizer.alive
    launch.close()
    assert launch.closed and not launch._finalizer.alive

    launch = _ContainerLaunch()
    assert launch.clients_alive() is False  # nothing holds the client end
    assert launch.closed and not launch._finalizer.alive

