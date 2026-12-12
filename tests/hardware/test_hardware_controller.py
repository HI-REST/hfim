# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""HardwareSimulatorController against a scripted board."""

import json
import os
from unittest.mock import MagicMock

import pytest

from tests.hardware.fakes import RESULT, RESULT_VALUE

from fim.core.hardware_station import StationBusy, StationError


def _run(ctrl, kind="register", target="t6", mask=1 << 5, icount=6000, timeout=10):
    if kind == "register":
        ctrl.inject_register_fault(target, mask, instruction_count=icount)
    else:
        ctrl.inject_memory_fault(target, mask, size=8, instruction_count=icount)
    return ctrl.continue_and_wait(timeout=timeout)


def test_masked_register_run_writes_report(make_controller, station):
    ctrl, board, _ = make_controller()
    run = _run(ctrl)
    assert run.completed and not run.crashed and not run.timed_out and run.exit_code == 0
    rep = run.stats["injection_report"]
    assert rep["trigger"] == "time" and rep["reset"] == "soft"
    assert int(rep["faulty_value"], 16) == int(rep["original_value"], 16) ^ (1 << 5)
    assert set(rep["harts_at_halt"]) == {"1", "2", "3", "4"}
    assert all(r["counter"] is not None for r in rep["harts_at_halt"].values())
    assert rep["counter"] == "minstret"
    assert "halt_ms" in rep
    on_disk = json.load(open(os.path.join(station["out"], "injection_0001", "injection_report.json")))
    assert on_disk["faulty_value"] == rep["faulty_value"]
    assert ctrl.last_observed_state().variables["result"] is not None
    assert board.log[:3] == ["connect", "monitor reset halt", "load"]
    ctrl.cleanup()


def test_time_trigger_maps_icount_to_the_golden_window(make_controller):
    ctrl, _, _ = make_controller()
    # window [2000, 10000] over 2.0 s: 6000 is the middle
    assert ctrl._delay_for(6000) == pytest.approx(1.0)
    assert ctrl._delay_for(2000) == 0.0 and ctrl._delay_for(99999) == pytest.approx(2.0)
    run = _run(ctrl, icount=6000)
    assert run.stats["injection_report"]["delay_after_resume_s"] == pytest.approx(1.0)
    ctrl.cleanup()


def test_crash_hang_and_exit_code(make_controller):
    ctrl, _, _ = make_controller()
    crash = _run(ctrl, target="sp")
    assert crash.crashed and not crash.completed
    hang = _run(ctrl, target="ra", timeout=3)
    assert hang.timed_out and not hang.completed and not hang.crashed
    code = _run(ctrl, target="a0")
    assert code.completed and code.exit_code == 1
    ctrl.cleanup()


def test_memory_fault_changes_the_observable(make_controller):
    ctrl, board, _ = make_controller(fault_target="memory")
    run = _run(ctrl, kind="memory", target=RESULT, mask=1 << 1)
    assert run.completed
    assert board.mem[RESULT] == RESULT_VALUE ^ 2
    state = ctrl.last_observed_state()
    assert state.variables["result"].value != RESULT_VALUE.to_bytes(8, "little")
    assert run.stats["injection_report"]["target"] == hex(RESULT)
    ctrl.cleanup()


def test_drawn_core_selects_its_thread(make_controller):
    ctrl, board, _ = make_controller()
    ctrl.select_injection_core(2)
    seen = []
    orig = board.select_thread
    board.select_thread = lambda tid: (seen.append(tid), orig(tid))
    _run(ctrl)
    # the snapshot walks every thread, then the fault goes to core 2 = thread 3
    assert seen[-3:-1] == [3, 3] or 3 in seen[-4:]
    assert board.writes and board.writes[0][1] == "t6"
    assert ctrl.honours_drawn_core
    ctrl.cleanup()


def test_no_write_while_a_thread_runs(make_controller):
    ctrl, board, _ = make_controller(board_kwargs={"straggler": True})
    run = _run(ctrl)
    assert run.error_message.startswith("infrastructure failure:") and "running" in run.error_message
    assert board.writes == []
    ctrl.cleanup()


def test_finishing_before_the_injection_time_is_infrastructure(make_controller):
    ctrl, board, _ = make_controller(board_kwargs={"fast_finish": True})
    run = _run(ctrl, icount=9000)
    assert "before the injection time" in run.error_message and board.writes == []
    assert run.error_message.startswith("infrastructure failure:")
    ctrl.cleanup()


def test_reset_ladder_escalates_to_hard_reset(make_controller):
    ctrl, board, clock = make_controller()
    board.fail_soft_until_hard = True
    t0 = clock()
    run = _run(ctrl)
    rep = run.stats["injection_report"]
    assert rep["reset"] == "hard" and rep.get("hard_reset") is True and run.completed
    assert board.log.count("disconnect") >= 1 and board.reconnects >= 2
    assert clock() - t0 >= 1  # settle_seconds from board.yaml
    ctrl.cleanup()


def test_hard_reset_runs_with_every_board_link_closed(station, tmp_path):
    """The relay powers off the whole board, the debug probe and its UARTs
    included: console and debug session close before the command and reopen
    after it, probe first."""
    import yaml
    from fim.core.hardware_simulator import HardwareSimulatorController
    from fim.core.hardware_station import NullConsole
    from tests.hardware.fakes import FakeBoard, FakeClock

    events = []
    marker = tmp_path / "power-cycled"
    spec = yaml.safe_load(open(station["board"]))
    spec["hardware"]["reset"]["hard"] = {"method": "command", "run": f"touch {marker}"}
    board_yaml = tmp_path / "board-relay.yaml"
    board_yaml.write_text(yaml.safe_dump(spec))

    class Recording(NullConsole):
        def start(self):
            events.append(("console start", marker.exists()))

        def stop(self):
            events.append(("console stop", marker.exists()))

    clock = FakeClock()
    board = FakeBoard(clock)
    board.fail_soft_until_hard = True
    orig_connect, orig_disconnect = board.connect, board.disconnect
    board.connect = lambda: (events.append(("connect", marker.exists())), orig_connect())
    board.disconnect = lambda: (events.append(("disconnect", marker.exists())), orig_disconnect())
    ctrl = HardwareSimulatorController(session_factory=lambda s, c, e: board,
                                       console_factory=lambda s: Recording(),
                                       sleep=clock.sleep, clock=clock)
    ctrl.setup({"simulator_backend": "hardware", "board_spec": str(board_yaml),
                "elf_path": station["elf"], "golden_dir": station["golden"],
                "output_dir": station["out"], "fault_target": "register",
                "fault_model": "single_bit_flip", "num_cores": 4, "target_cluster": 1,
                "observable_outputs": {"variables": [{"name": "result", "type": "uint64_t"}]}})
    events.clear()
    assert ctrl.reset() == "hard"
    assert events == [("console stop", False), ("disconnect", False),
                      ("connect", True), ("console start", True)]
    ctrl.cleanup()


def test_soft_retry_without_hard_reset(make_controller):
    ctrl, board, _ = make_controller(board_kwargs={"soft_failures": 1})
    run = _run(ctrl)
    assert run.stats["injection_report"]["reset"] == "soft" and run.completed
    ctrl.cleanup()


def test_golden_records_windows_and_refuses_unstable(make_controller):
    ctrl, board, _ = make_controller()
    g = ctrl.run_golden(timeout=10)
    assert g.trace["golden_repeats"] == 3
    assert g.trace["hardware_window_seconds"] == pytest.approx(2.0)
    assert g.fim_init_icount == 4 * 500 and g.total_instructions == 4 * 2500
    assert g.observable_state is not None
    ctrl.cleanup()

    ctrl, board, _ = make_controller()
    calls = {"n": 0}
    orig = board.load

    def flaky_load():
        orig()
        calls["n"] += 1
        if calls["n"] == 2:
            board.mem[RESULT] = 7
    board.load = flaky_load
    with pytest.raises(StationError, match="not stable"):
        ctrl.run_golden(timeout=10)
    ctrl.cleanup()


def test_setup_refusals(make_controller, station):
    from fim.core.hardware_simulator import HardwareSimulatorController
    with pytest.raises(StationError, match="not reachable"):
        make_controller(fault_target="cache_l1d")
    ctrl, _, _ = make_controller()
    other = HardwareSimulatorController(session_factory=lambda *a: MagicMock())
    with pytest.raises(StationBusy):
        other.setup({"board_spec": station["board"], "elf_path": station["elf"],
                     "golden_dir": station["golden"]})
    ctrl.cleanup()
    with pytest.raises(NotImplementedError):
        ctrl.restore_checkpoint("x")


def test_campaign_loop_drives_the_hardware_backend(make_controller, station, monkeypatch):
    """The shared controller loop (base_campaign._run_gem5_campaign) runs a
    hardware campaign end to end: one result per entry, runtime values from
    the report, drawn hart on the result."""
    from fim.campaigns.base_campaign import FaultSpec
    from fim.campaigns.register_campaign import RegisterCampaign
    ctrl, board, _ = make_controller()
    cfg = dict(ctrl.config, target_types=["register"], num_injections=3, seed=1, timeout=10)
    faultlist = []
    for i, reg in enumerate(["t6", "sp", "a0"]):
        fs = FaultSpec(index=i, instruction_count=6000, target_type="register",
                       target_name=reg, bit_position=3, target_core=i)
        faultlist.append(fs)
    campaign = RegisterCampaign.__new__(RegisterCampaign)
    campaign.config = cfg
    campaign._sim_controller = ctrl
    campaign.faultlist = faultlist
    campaign.logger = MagicMock()
    campaign.output_dir = station["out"]
    campaign._golden_observable_state = None
    campaign.golden_uart_output = None
    campaign._setup_complete = True
    campaign.results = []
    campaign._last_actual_pc = None
    results = campaign._run_gem5_campaign()
    assert [r.target_core for r in results] == [0, 1, 2]
    assert results[0].completed and results[1].crashed and results[2].exit_code == 1
    assert results[0].faulty_value == results[0].original_value ^ (1 << 3)
    ctrl.cleanup()


def test_golden_window_excludes_the_stop_report_latency(make_controller):
    """The host hears of fim_exit 0.4 s after the board stopped; the
    window the time trigger draws from must still be the 2.0 s the
    program runs, measured from the retired-instruction rate."""
    ctrl, _, _ = make_controller(board_kwargs={"latency": 0.4})
    g = ctrl.run_golden(timeout=10)
    assert g.trace["hardware_window_seconds"] == pytest.approx(2.0, abs=0.05)
    assert g.trace["hardware_reported_seconds"] == pytest.approx(2.4, abs=0.05)
    assert g.trace["hardware_stop_latency_seconds"] == pytest.approx(0.4, abs=0.05)
    ctrl.cleanup()


class _CrashConsole:
    """A console that prints a crash report `at` seconds after the run's
    console was cleared (the reset before fim_init)."""

    def __init__(self, clock, at, text="FATAL EXCEPTION: load access fault\n"):
        from fim.core.hardware_station import NullConsole

        class Console(NullConsole):
            def clear(inner):
                super().clear()
                inner.cleared_at = clock()

            def text(inner):
                due = getattr(inner, "cleared_at", None)
                return text if due is not None and clock() - due >= at else ""

        self.console = Console()


def _with_console(make_controller, at):
    ctrl, board, clock = make_controller(crash_patterns=["FATAL EXCEPTION"])
    ctrl.console = _CrashConsole(clock, at).console
    return ctrl, board, clock


def _outcome(ctrl, run):
    from fim.analysis.classifier import OutcomeClassifier
    return OutcomeClassifier(detection_string="DMR MISMATCH",
                             crash_patterns=list(ctrl.view.crash_patterns)).classify(
        run.timed_out, run.crashed, run.output, run.error_message, run.exit_code,
        None, run.completed)


def test_a_crash_before_the_timed_write_is_not_the_faults(make_controller):
    """The board boots (0.5 s), reaches fim_init and is halted 1.0 s later
    for the write. A crash report printed in between happened without the
    fault: no write, and the row is an infrastructure failure, not a crash."""
    from fim.analysis.classifier import Outcome
    ctrl, board, _ = _with_console(make_controller, at=0.9)
    run = _run(ctrl, icount=6000)
    assert board.writes == []
    assert run.error_message.startswith("infrastructure failure:")
    assert "the fault was not written" in run.error_message
    assert run.stats["injection_report"]["crash_before_fault"] is True
    assert _outcome(ctrl, run) is Outcome.INFRASTRUCTURE_FAILURE
    ctrl.cleanup()


def test_a_crash_after_the_write_is_the_faults(make_controller):
    from fim.analysis.classifier import Outcome
    ctrl, board, _ = _with_console(make_controller, at=1.8)
    run = _run(ctrl, icount=6000)
    assert board.writes and run.error_message is None and run.crashed
    assert _outcome(ctrl, run) is Outcome.CRASH
    ctrl.cleanup()


def test_a_crash_after_the_write_survives_a_lost_debug_link(make_controller, monkeypatch):
    """The fault is written and read back, the board prints its crash and
    the debug link drops. The row carries an infrastructure message, but the
    fault was written: the console crash is the fault's."""
    from fim.analysis.classifier import Outcome
    from fim.core.gdb_controller import GDBError
    pattern = "FATAL EXCEPTION"
    ctrl, board, _ = make_controller(crash_patterns=[pattern])
    wait_stop = board.wait_stop

    def wait_then_disconnect(timeout):
        reason = wait_stop(timeout)
        if board.writes:
            ctrl.console._append(pattern + "\n")
            raise GDBError("debug link lost after the signal")
        return reason

    monkeypatch.setattr(board, "wait_stop", wait_then_disconnect)
    ctrl.inject_register_fault("sp", 32, instruction_count=6000)
    run = ctrl.continue_and_wait(timeout=10)
    assert board.writes and "debug link lost" in run.error_message
    assert _outcome(ctrl, run) is Outcome.CRASH
    ctrl.cleanup()


@pytest.mark.parametrize(("pattern", "line", "expect_write"), [
    pytest.param("PANIC [core0]", "PANIC [core0]", False, id="literal-with-brackets"),
    pytest.param("[FATAL]", "BOOT OK", True, id="ordinary-boot-line"),
])
def test_crash_patterns_are_literal_at_the_halt(make_controller, monkeypatch, pattern, line,
                                                expect_write):
    """crash_patterns are literal strings, as the classifier reads them: a
    pattern with brackets matches itself and nothing else."""
    ctrl, board, _ = make_controller(crash_patterns=[pattern])
    halt = ctrl._halt

    def halt_with_console():
        stopped = halt()
        ctrl.console._append(line + "\n")
        return stopped

    monkeypatch.setattr(ctrl, "_halt", halt_with_console)
    ctrl.inject_register_fault("t6", 32, instruction_count=6000)
    run = ctrl.continue_and_wait(timeout=10)
    assert bool(board.writes) == expect_write, (board.writes, run.error_message)
    if not expect_write:
        assert run.stats["injection_report"]["crash_before_fault"] is True
    ctrl.cleanup()
