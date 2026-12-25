# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A lost debug link or console is never an outcome of the fault.

With no debug link, a program that runs, one that hangs and one that crashed
look the same, so the run is infrastructure_failure and says whether the
fault had been written. The links are opened again before the next
injection, and a board that does not come back stops the campaign. On a
working link a hang stays a timeout and a hart that stops elsewhere a crash.
"""

import json
import os
import socket
import threading
import time
from unittest.mock import MagicMock

import pytest

from fim.analysis.classifier import Outcome, OutcomeClassifier
from fim.core.gdb_controller import GDBError
from fim.core.hardware_station import NullConsole, SerialConsole, StationError, TcpConsole
from tests.hardware.test_hardware_cluster import _cluster
from tests.hardware.test_hardware_station import _gdb

CLOSED = "Remote connection closed"


# --- GDB's own words ---------------------------------------------------

def _reads(g, *batches):
    left = list(batches)
    g._gdbmi.get_gdb_response.side_effect = lambda **kw: left.pop(0) if left else []
    return g


@pytest.mark.parametrize("message", [
    {"type": "log", "payload": "Remote connection closed\n"},
    {"type": "console", "payload": "Remote connection closed\n"},
    {"type": "log", "payload": "Remote communication error.  Target disconnected.: "
                               "Connection reset by peer.\n"},
    {"type": "result", "message": "error", "payload": {"msg": "Remote connection closed"}},
    # GDB 18, a connection reset while the target runs, and the record it
    # sends whenever it drops the target
    {"type": "log", "payload": "warning: Error detected on fd 10\n"},
    {"type": "notify", "message": "thread-group-exited", "payload": {"id": "i1"}},
])
def test_take_stop_says_the_link_is_lost(message):
    from fim.core.gdb_controller import GDBLinkLost
    g = _reads(_gdb([]), [message])
    t0 = time.monotonic()
    with pytest.raises(GDBLinkLost):
        g.take_stop(30)
    assert time.monotonic() - t0 < 5            # not the whole timeout
    with pytest.raises(GDBLinkLost):            # and it stays lost
        g.take_stop(0)
    assert g.link_lost
    g._gdbmi.write.assert_not_called()
    g._gdbmi = MagicMock()                      # the next connection starts clean
    assert g.link_lost is None


def test_a_stop_read_before_the_loss_is_still_a_stop():
    from fim.core.gdb_controller import GDBLinkLost
    stop = {"type": "notify", "message": "stopped", "payload": {"reason": "breakpoint-hit"}}
    g = _reads(_gdb([]), [stop, {"type": "log", "payload": CLOSED}])
    assert g.take_stop(1)["reason"] == "breakpoint-hit"
    with pytest.raises(GDBLinkLost):
        g.take_stop(1)


def test_an_error_reply_of_a_server_that_answers_is_no_lost_link():
    g = _reads(_gdb([]), [{"type": "result", "message": "error",
                           "payload": {"msg": "Remote failure reply: E0E"}}],
               [{"type": "target", "payload": "Connection reset\n"}])
    assert g.take_stop(0.05) is None and g.link_lost is None


def test_a_gdb_that_ended_is_a_lost_link():
    from fim.core.gdb_controller import GDBLinkLost
    g = _reads(_gdb([]))
    g._gdbmi.gdb_process.poll.return_value = -11
    with pytest.raises(GDBLinkLost, match="gdb ended"):
        g.take_stop(30)


def test_a_cluster_names_the_hart_whose_link_is_lost():
    c, harts, _ = _cluster()
    assert c.link_lost is None
    harts[2].link_lost = CLOSED
    assert c.link_lost == f"hart 3: {CLOSED}"


# --- the console -------------------------------------------------------

def _until(what, seconds=5.0):
    end = time.monotonic() + seconds
    while not what() and time.monotonic() < end:
        time.sleep(0.01)
    return what()


def test_a_tcp_console_that_closes_is_an_error_until_it_starts_again():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    held = []

    def serve():
        first, _ = srv.accept()
        first.sendall(b"boot")
        first.close()
        held.append(srv.accept()[0])            # the second one stays open
    threading.Thread(target=serve, daemon=True).start()
    console = TcpConsole("127.0.0.1", srv.getsockname()[1])
    console.start()
    try:
        assert "closed the connection" in _until(lambda: console.error)
        assert console.text() == "boot"
        console.stop()
        console.start()
        assert console.error is None
    finally:
        console.stop()
        srv.close()
    assert console.error is None                # stopped on request


def test_a_serial_console_that_goes_away_is_an_error():
    console = SerialConsole("/dev/ttyX", 115200)
    console._port = MagicMock()
    console._port.read.side_effect = OSError("device disconnected")
    console._port.close.side_effect = OSError("device disconnected")
    console._run()
    assert "/dev/ttyX: device disconnected" in console.error
    console.stop()                              # a port that is gone still closes


# --- one injection -----------------------------------------------------

def _break_link(board):
    """From here on the board is out of reach, as GDB sees it: no stop, no
    thread, every command an error, and GDB says why."""
    board.link_lost = CLOSED

    def gone(*a, **k):
        raise GDBError(CLOSED)
    names = ("wait_stop", "interrupt", "monitor", "read_register", "write_register",
             "read_memory", "write_memory", "resume", "load")
    for name in names:
        setattr(board, name, gone)
    board.threads = lambda: []
    board.exit_code_at = lambda address: None
    connect = type(board).connect

    def again():
        for name in (*names, "threads", "exit_code_at", "connect"):
            board.__dict__.pop(name, None)
        board.link_lost = None
        connect(board)
    board.connect = again


def _after_write(board, do):
    """Call `do` once the fault is written and read back, as the run goes on."""
    write, resume = board.write_register, board.resume

    def armed(name, value):
        write(name, value)
        if name != "pc" and board.p > board.boot:
            def resumed():
                board.__dict__.pop("resume", None)
                out = resume()
                do()
                return out
            board.resume = resumed
    board.write_register = armed


def _run(ctrl, target="t6", timeout=10):
    ctrl.inject_register_fault(target, 1 << 5, instruction_count=6000)
    return ctrl.continue_and_wait(timeout=timeout)


def _verdict(run):
    return OutcomeClassifier(golden_output="").classify(
        run.timed_out, run.crashed, run.output, run.error_message, run.exit_code,
        None, run.completed)


def _report(station, n=1):
    with open(os.path.join(station["out"], f"injection_{n:04d}", "injection_report.json")) as fh:
        return json.load(fh)


@pytest.mark.parametrize("target", ["t6", "sp", "ra"])      # masked, crash, hang
def test_a_link_lost_after_the_write_is_no_outcome(make_controller, station, target):
    ctrl, board, _ = make_controller()
    _after_write(board, lambda: _break_link(board))
    run = _run(ctrl, target)
    assert _verdict(run) == Outcome.INFRASTRUCTURE_FAILURE
    assert "debug link was lost after the fault was written" in run.error_message
    assert CLOSED in run.error_message
    rep = _report(station)
    assert rep["fault_written"] is True and "faulty_value" in rep
    assert rep["link_lost"] == {"what": "debug link", "detail": CLOSED,
                                "when": "after the fault was written"}
    ctrl.cleanup()


def test_a_stop_with_no_thread_state_is_not_a_crash(make_controller):
    """A stop report came, then the link went: GDB lists no thread."""
    ctrl, board, _ = make_controller()

    def stop_then_gone():
        _break_link(board)
        board.wait_stop = lambda timeout: "signal-received"
    _after_write(board, stop_then_gone)
    run = _run(ctrl)
    assert not run.crashed and _verdict(run) == Outcome.INFRASTRUCTURE_FAILURE
    ctrl.cleanup()


def test_a_link_lost_before_the_write_says_so(make_controller, station):
    ctrl, board, _ = make_controller()
    interrupt = board.interrupt
    board.interrupt = lambda *a, **k: (interrupt(), _break_link(board))[0]
    run = _run(ctrl)
    assert "debug link was lost before the fault was written" in run.error_message
    assert _verdict(run) == Outcome.INFRASTRUCTURE_FAILURE and board.writes == []
    assert _report(station)["fault_written"] is False
    ctrl.cleanup()


@pytest.mark.parametrize("target", ["t6", "sp", "ra"])
def test_a_console_lost_during_the_run_is_no_outcome(make_controller, station, target):
    """The run ends as usual, but its crash or detection text may be missing."""
    ctrl, board, _ = make_controller()
    _after_write(board, lambda: setattr(ctrl.console, "error", "ttyUSB2: gone"))
    run = _run(ctrl, target)
    assert _verdict(run) == Outcome.INFRASTRUCTURE_FAILURE
    assert "console was lost after the fault was written (ttyUSB2: gone)" in run.error_message
    assert _report(station)["link_lost"]["what"] == "console"
    ctrl.cleanup()


def test_an_exit_code_that_cannot_be_read_is_no_outcome(make_controller):
    ctrl, board, _ = make_controller()
    board.exit_code_at = lambda address: None
    run = _run(ctrl)
    assert _verdict(run) == Outcome.INFRASTRUCTURE_FAILURE
    assert "argument could not be read" in run.error_message
    ctrl.cleanup()


def _halt_fails(board):
    def refused(*a, **k):
        raise GDBError("halt request not honoured")
    board.interrupt = refused


def test_a_hang_whose_halt_fails_is_a_timeout_when_the_board_answers(make_controller, station):
    """The link works (the next reset halts the board): the guest hangs."""
    ctrl, board, _ = make_controller()
    _after_write(board, lambda: _halt_fails(board))
    run = _run(ctrl, "ra", timeout=3)
    assert run.timed_out and _verdict(run) == Outcome.TIMEOUT
    assert "not honoured" in _report(station)["halt_failed"]
    ctrl.cleanup()


def test_a_hang_whose_halt_and_reset_fail_is_no_outcome(make_controller):
    """Nothing tells a hang from a link that died without a word."""
    ctrl, board, _ = make_controller()

    def silent():
        _halt_fails(board)
        board.soft_failures = ctrl.spec.soft_attempts
    _after_write(board, silent)
    run = _run(ctrl, "ra", timeout=3)
    assert not run.timed_out and _verdict(run) == Outcome.INFRASTRUCTURE_FAILURE
    assert "did not answer a halt request or a reset" in run.error_message
    before = board.reconnects
    board.__dict__.pop("interrupt")
    assert _run(ctrl).completed and board.reconnects == before + 1
    ctrl.cleanup()


def test_timeout_and_crash_on_a_working_link_are_unchanged(make_controller):
    ctrl, board, _ = make_controller()
    assert _verdict(_run(ctrl, "ra", timeout=3)) == Outcome.TIMEOUT
    assert _verdict(_run(ctrl, "sp")) == Outcome.CRASH
    assert board.reconnects == 1                # the links were never touched
    ctrl.cleanup()


# --- the next injection ------------------------------------------------

def test_the_next_injection_opens_the_links_again(make_controller, station):
    ctrl, board, _ = make_controller()
    starts = []

    class Console(NullConsole):
        def start(self):
            starts.append(1)
            self.error = None
    ctrl.console = Console()
    probe = ctrl.probe = MagicMock(running=True)
    _after_write(board, lambda: _break_link(board))
    assert _verdict(_run(ctrl)) == Outcome.INFRASTRUCTURE_FAILURE
    run = _run(ctrl)
    assert run.completed and run.error_message is None
    assert board.reconnects == 2 and starts == [1]
    assert probe.stop.called and probe.start.called
    assert CLOSED in _report(station, 2)["links_restored"]
    ctrl.cleanup()


def test_a_probe_server_that_ended_is_started_again(make_controller):
    ctrl, board, _ = make_controller()

    class Probe:
        running = False
        def start(self): self.running = True
        def stop(self): self.running = False
    ctrl.probe = Probe()
    assert _run(ctrl).completed and ctrl.probe.running
    ctrl.cleanup()


def _never_back(board):
    def refused():
        raise GDBError("Failed to connect to GDB server")
    _break_link(board)
    board.connect = refused


def test_a_board_that_does_not_come_back_stops_the_campaign(make_controller):
    from fim.core.simulator_controller import CampaignStopped
    ctrl, board, _ = make_controller()
    _after_write(board, lambda: _never_back(board))
    assert _verdict(_run(ctrl)) == Outcome.INFRASTRUCTURE_FAILURE
    with pytest.raises(CampaignStopped, match="did not come back after 3 attempts: Failed to"):
        _run(ctrl)
    ctrl.cleanup()


def test_a_board_that_answers_no_reset_costs_one_row_not_all(make_controller):
    """The probe server lives and the board behind it is gone: no message of
    a lost connection, only resets that fail."""
    from fim.core.simulator_controller import CampaignStopped
    ctrl, board, _ = make_controller()

    def dead(command):
        raise GDBError("target not halted")
    board.monitor = dead
    assert "infrastructure failure" in _run(ctrl).error_message
    with pytest.raises(CampaignStopped):
        _run(ctrl)
    ctrl.cleanup()


def test_the_campaign_keeps_the_rows_it_has(make_controller, station):
    """The injection loop records any Exception as a row and goes on; a
    board that is gone must leave it, with the rows of the runs that ran."""
    from fim.campaigns.base_campaign import FaultSpec
    from fim.campaigns.register_campaign import RegisterCampaign
    from fim.core.simulator_controller import CampaignStopped
    ctrl, board, _ = make_controller()
    campaign = RegisterCampaign.__new__(RegisterCampaign)
    campaign.config = dict(ctrl.config, target_types=["register"], num_injections=5, seed=1,
                           timeout=10, continue_on_error=True)
    campaign._sim_controller = ctrl
    campaign.faultlist = [FaultSpec(index=i, instruction_count=6000, target_type="register",
                                    target_name="t6", bit_position=3, target_core=0)
                          for i in range(5)]
    campaign.logger = MagicMock()
    campaign.output_dir = station["out"]
    campaign._golden_observable_state = campaign.golden_uart_output = None
    campaign._setup_complete, campaign.results, campaign._last_actual_pc = True, [], None
    run, seen = ctrl.continue_and_wait, []

    def second_run_loses_the_board(timeout):
        seen.append(1)
        if len(seen) == 2:
            _after_write(board, lambda: _never_back(board))
        return run(timeout)
    ctrl.continue_and_wait = second_run_loses_the_board
    with pytest.raises(CampaignStopped):
        campaign._run_gem5_campaign()
    assert len(seen) == 3 and len(campaign.results) == 2
    assert campaign.results[0].completed
    assert "infrastructure failure" in campaign.results[1].error_message
    ctrl.cleanup()


def test_the_runner_saves_the_rows_and_fails(tmp_path):
    from fim.core.simulator_controller import CampaignStopped
    from fim.scripts.run_campaign import CampaignRunner, CampaignRunnerError
    runner = CampaignRunner.__new__(CampaignRunner)
    runner.logger, runner.output_dir = MagicMock(), str(tmp_path)
    runner.config, runner.config_path, runner.campaign = {}, "c.yaml", None
    runner._start_run_state = lambda: None
    campaign = MagicMock()
    campaign.setup.side_effect = CampaignStopped("the board did not come back")
    runner._create_campaign = lambda: campaign
    runner._pass_run_flags = lambda: None
    runner.save_partial = lambda: 7
    with pytest.raises(CampaignRunnerError, match="did not come back. The 7 injections .*csv"):
        runner.run()
    campaign.teardown.assert_called_once()


# --- the golden run ----------------------------------------------------

def test_a_golden_run_that_loses_a_link_is_refused(make_controller):
    from fim.core.hardware_simulator import HardwareRunError
    ctrl, board, _ = make_controller()
    ctrl.console.error = "ttyUSB2: gone"
    with pytest.raises(HardwareRunError, match="console was lost"):
        ctrl.run_golden(timeout=10)
    ctrl.console.error = None
    load = board.load
    board.load = lambda: (load(), setattr(board, "wait_stop", _lost(board)))
    with pytest.raises((HardwareRunError, StationError, GDBError)):
        ctrl.run_golden(timeout=10)
    ctrl.cleanup()


def _lost(board):
    def wait_stop(timeout):
        _break_link(board)
        raise GDBError(CLOSED)
    return wait_stop
