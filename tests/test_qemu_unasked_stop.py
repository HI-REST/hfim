# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""After an injection, only an end of the program is compared with the golden.

A stop nobody asked for (gdb reports a signal, or a breakpoint that is not
the state capture's) left the row with no exit code, no timeout and no error,
which the classifier reads as a run that ended: masked or sdc. A lost target
with no exit status read the same; nothing the program does cuts that link.

The records are GDB 18.1's own, read from a small remote stub: a lost
connection and a program that ends both start with =thread-exited.
"""

from unittest.mock import MagicMock, Mock, patch

import pytest

from fim.analysis.classifier import OutcomeClassifier
from fim.campaigns.base_campaign import BaseCampaign, CampaignExecutionError, FaultSpec
from fim.core.configuration.frozen import with_changes
from fim.core.gdb_controller import GDBController
from fim.core.qemu_simulator import QEMUSimulatorController

RUN = {"type": "result", "message": "running", "payload": None}
THREAD_EXITED = {"type": "notify", "message": "thread-exited",
                 "payload": {"id": "1", "group-id": "i1"}}
LOST = [THREAD_EXITED,
        {"type": "notify", "message": "thread-group-exited", "payload": {"id": "i1"}},
        {"type": "log", "message": None, "payload": "Remote connection closed\n"}]
ENDED = [THREAD_EXITED,
         {"type": "notify", "message": "thread-group-exited",
          "payload": {"id": "i1", "exit-code": "0"}},
         {"type": "notify", "message": "stopped", "payload": {"reason": "exited-normally"}}]
CAPTURE = 0x80000100


def _stop(reason, addr="0x80000010", **more):
    payload = {"frame": {"addr": addr}, "thread-id": "1", **more}
    if reason:
        payload["reason"] = reason
    return {"type": "notify", "message": "stopped", "payload": payload}


SIGNAL = _stop("signal-received", **{"signal-name": "SIGTRAP"})


class _Flip(BaseCampaign):
    def inject_fault(self, target, fault_model, bit_position=None):
        return (0, 1, bit_position or 0)

    def _select_injection_target(self):
        return ("register", "x10")


@pytest.fixture
def campaign(tmp_path, monkeypatch):
    cfg = tmp_path / "c.yaml"
    cfg.write_text("""
benchmark: "test_benchmark"
injection_mode: "timer"
seed: 42
num_injections: 1
target_types: ["register"]
target_registers: ["x10"]
fault_model: "single_bit_flip"
timeout: 10
qemu_path: "/usr/bin/qemu-system-riscv64"
gdb_path: "/usr/bin/gdb"
output_dir: "results"
""")
    elf = tmp_path / "build" / "test_benchmark" / "bin"
    elf.mkdir(parents=True)
    (elf / "test_benchmark.elf").write_bytes(b"\x7fELF")
    monkeypatch.chdir(tmp_path)
    with patch('fim.campaigns.base_campaign.QEMUController'), \
            patch('fim.campaigns.base_campaign.GDBController'), \
            patch('fim.campaigns.base_campaign.CheckpointManager'):
        c = _Flip(str(cfg))
        c.setup()
    monkeypatch.setattr(BaseCampaign, "PROGRAM_END_EXIT_WAIT_S", 0.1)
    monkeypatch.setattr(BaseCampaign, "UNASKED_STOP_EXIT_WAIT_S", 0.1, raising=False)
    for step in ("_start_qemu_for_injection", "_connect_gdb_for_injection",
                 "_restore_checkpoint", "_execute_to_injection_point",
                 "_launch_serial_feeder", "_stop_serial_feeder", "_cleanup_injection"):
        monkeypatch.setattr(c, step, Mock())
    monkeypatch.setattr(c, "_exit_code_at_fim_exit", lambda: None)
    c.qemu.get_exit_status.side_effect = None
    c.qemu.get_exit_status.return_value = (False, None)
    c.qemu.get_uart_output.return_value = "ok\n"
    c.qemu.qemu_error_line.return_value = None
    c.qemu.hang_cutoff_reported.return_value = False
    return c


def _gdb(resumes, threads=(), firmware=False):
    """A GDBController whose i-th resume answers resumes[i]: the records of
    the resume's own reply, then the batch read while waiting for the stop."""
    gdb = GDBController(gdb_binary="/usr/bin/gdb", timeout=0.3, firmware_boot=firmware)
    gdb._connected = True
    gdb._gdbmi = MagicMock()
    pending, left = [], list(resumes)

    def write(cmd, *a, **k):
        tok, _, rest = cmd.partition("-")
        if "exec-continue" in rest:
            reply, later = left.pop(0)
            pending[:] = [later] if later else []
            return [dict(r, token=int(tok)) if r.get("type") == "result" else r for r in reply]
        if "thread-info" in rest:
            return [{"type": "result", "message": "done", "payload": {"threads": list(threads)}}]
        return [{"type": "result", "message": "done", "payload": {}}]

    gdb._gdbmi.write.side_effect = write
    gdb._gdbmi.get_gdb_response.side_effect = \
        lambda *a, **k: pending.pop(0) if pending else []
    gdb.set_breakpoint = Mock(return_value=7)
    return gdb


def _outcome(campaign, golden="ok\n"):
    """The row of one injection, classified as the campaign loop does."""
    try:
        row = campaign._run_single_injection_from_spec(
            FaultSpec(index=0, instruction_count=100, target_type="register",
                      target_name="x10", bit_position=3))
    except CampaignExecutionError as exc:
        row = campaign._create_error_result(1, str(exc))
    comparator = None
    if campaign.classification.observes:
        comparator = Mock()
        comparator.compare_state.return_value = (True, [])
    OutcomeClassifier(golden_output=golden, crash_patterns=["FATAL"],
                      state_comparator=comparator).classify_batch([row])
    return row


def _observe(campaign, monkeypatch):
    campaign.config = with_changes(
        campaign.config, state_capture_function="capture_here",
        observable_outputs={"comparison": "exact", "variables": [{"name": "value"}]})
    campaign._capture_observable_state = Mock(return_value={"value": 42})


@pytest.mark.parametrize("stop, words", [
    (SIGNAL, ["signal-received", "SIGTRAP", "0x80000010"]),
    (_stop(None), ["stopped", "0x80000010"]),
    (_stop("watchpoint-trigger"), ["watchpoint-trigger", "0x80000010"]),
    (_stop("breakpoint-hit", bkptno="3"), ["breakpoint-hit", "0x80000010"]),
])
@pytest.mark.parametrize("at_once", [True, False])
def test_a_stop_nobody_asked_for_is_not_compared(campaign, stop, words, at_once):
    campaign.gdb = _gdb([([RUN, stop], None) if at_once else ([RUN], [stop])] * 2)
    row = _outcome(campaign)
    assert row.outcome == "infrastructure_failure", (row.outcome, row.error_message)
    for word in words:
        assert word in row.error_message
    # The row still names its fault.
    assert (row.target_name, row.bit_position) == ("x10", 3)


def test_a_signal_with_only_completion_patterns_is_not_the_programs_end(campaign):
    campaign.config = with_changes(campaign.config, completion_patterns=["DONE"])
    campaign.gdb = _gdb([([RUN], [SIGNAL])])
    assert _outcome(campaign).outcome == "infrastructure_failure"


def test_a_signal_before_the_capture_breakpoint_captures_nothing(campaign, monkeypatch):
    _observe(campaign, monkeypatch)
    campaign.gdb = _gdb([([RUN], [SIGNAL])] * 2)
    assert _outcome(campaign).outcome == "infrastructure_failure"
    campaign._capture_observable_state.assert_not_called()


def test_the_console_still_decides_a_run_that_reported_its_end(campaign):
    campaign.config = with_changes(campaign.config, completion_patterns=["DONE"],
                                   crash_patterns=["FATAL"])
    campaign.qemu.get_uart_output.return_value = "DONE\n"
    campaign.gdb = _gdb([([RUN, SIGNAL], None)])
    assert _outcome(campaign, golden="DONE\n").outcome == "masked"
    campaign.qemu.get_uart_output.return_value = "FATAL error\n"
    campaign.gdb = _gdb([([RUN, SIGNAL], None)])
    assert _outcome(campaign).outcome == "crash"


def test_a_stop_of_a_machine_that_is_shutting_down_is_its_end(campaign):
    codes = iter([(False, None), (False, None)])
    campaign.qemu.get_exit_status.side_effect = lambda: next(codes, (True, 1))
    campaign.gdb = _gdb([([RUN], [SIGNAL])])
    row = _outcome(campaign)
    assert row.outcome == "detected" and row.error_message is None


@pytest.mark.parametrize("batch", [LOST, LOST[2:]])
def test_a_lost_target_with_no_exit_status_is_not_judged(campaign, batch):
    campaign.gdb = _gdb([([RUN], batch)])
    row = _outcome(campaign)
    assert row.outcome == "infrastructure_failure", (row.outcome, row.error_message)
    assert "lost the target" in row.error_message


def test_a_lost_target_whose_process_exited_keeps_its_exit_code(campaign):
    campaign.qemu.get_exit_status.return_value = (True, 0)
    campaign.gdb = _gdb([([RUN], LOST)])
    row = _outcome(campaign)
    assert row.outcome == "masked" and row.error_message is None


def test_an_ended_program_without_an_exit_status_is_not_judged(campaign):
    campaign.gdb = _gdb([([RUN], ENDED)])
    row = _outcome(campaign)
    assert row.outcome == "infrastructure_failure"
    assert "no exit status" in row.error_message


def test_a_lost_target_after_the_hang_cutoff_is_a_timeout(campaign, tmp_path):
    marker = tmp_path / "fim.hang"
    marker.write_text("1000\n")
    campaign._hang_trigger_path = str(marker)
    campaign.gdb = _gdb([([RUN], LOST)])
    row = _outcome(campaign)
    assert row.outcome == "timeout" and row.error_message is None


def test_the_capture_breakpoint_is_still_the_end(campaign, monkeypatch):
    _observe(campaign, monkeypatch)
    hit = _stop("breakpoint-hit", bkptno="7")
    codes = {"exited": False}
    campaign.qemu.get_exit_status.side_effect = \
        lambda: (True, 0) if codes["exited"] else (False, None)
    campaign.gdb = _gdb([([RUN], [hit]), ([RUN], ENDED)])
    campaign._capture_observable_state.side_effect = \
        lambda: codes.update(exited=True) or {"value": 42}
    row = _outcome(campaign)
    assert row.outcome == "masked" and row.error_message is None
    assert row.observed_state == {"value": 42}


@pytest.mark.parametrize("pc, asked", [(CAPTURE, True), (0x80000010, False)])
def test_the_firmware_poll_is_the_capture_only_at_its_address(campaign, monkeypatch, pc, asked):
    """The -thread-info poll says breakpoint-hit for any machine at rest."""
    _observe(campaign, monkeypatch)
    monkeypatch.setattr(campaign, "_resolve_state_capture_location", lambda f: CAPTURE)
    campaign.gdb = _gdb([([RUN], None)], firmware=True, threads=[
        {"id": "1", "state": "stopped", "frame": {"addr": "0x80200000"}},
        {"id": "2", "state": "stopped", "frame": {"addr": hex(pc)}}])
    monkeypatch.setattr(campaign, "_exit_code_at_fim_exit", lambda: 0)
    row = _outcome(campaign)
    if asked:
        assert row.outcome == "masked" and row.error_message is None
    else:
        assert row.outcome == "infrastructure_failure"
        assert "0x80000010" in row.error_message


def test_a_stop_from_before_the_resume_is_not_the_runs(campaign):
    """Attaching a second cluster to inject into it prints a *stopped with no
    reason. Read with the resume's answer, it is not where the run stopped."""
    campaign.gdb = _gdb([([_stop(None), RUN], ENDED)])
    campaign.qemu.get_exit_status.return_value = (True, 0)
    assert campaign.gdb.continue_execution(timeout=2) == "exited"


# -- QEMUSimulatorController ---------------------------------------------------

def _controller(batch, status, monkeypatch):
    monkeypatch.setattr(QEMUSimulatorController, "EXIT_WAIT_S", 0.1, raising=False)
    monkeypatch.setattr(QEMUSimulatorController, "UNASKED_STOP_EXIT_WAIT_S", 0.1, raising=False)
    c = QEMUSimulatorController.__new__(QEMUSimulatorController)
    c._gdb = _gdb([([RUN], batch)])
    c._qemu = Mock()
    c._qemu.get_exit_status.return_value = status
    c._qemu.get_uart_output.return_value = "ok\n"
    return c


@pytest.mark.parametrize("batch, status, want", [
    (LOST, (False, None), "infrastructure_failure"),
    (LOST[2:], (False, None), "infrastructure_failure"),
    (LOST, (True, 0), "masked"),
    (ENDED, (True, 0), "masked"),
    (ENDED, (True, 2), "crash"),
    (ENDED, (False, None), "infrastructure_failure"),
    ([SIGNAL], (False, None), "infrastructure_failure"),
    ([_stop("breakpoint-hit", bkptno="3")], (False, None), "infrastructure_failure"),
])
def test_the_controller_follows_the_same_rule(monkeypatch, batch, status, want):
    run = _controller(batch, status, monkeypatch).continue_and_wait(timeout=2)
    outcome = OutcomeClassifier(golden_output="ok\n").classify(
        run.timed_out, run.crashed, run.output, run.error_message, run.exit_code)
    assert outcome.value == want, run.error_message


@pytest.mark.parametrize("from_spec", [True, False])
@pytest.mark.parametrize("code, expected", [(0, "masked"), (1, "detected"), (2, "crash"), (-1, "crash")])
def test_aarch64_reads_exit_before_psci_without_observables(campaign, from_spec, code, expected):
    campaign.config = with_changes(campaign.config, arch="aarch64")
    campaign._select_injection_point = Mock(return_value=100)
    campaign.elf_parser = Mock()
    campaign.elf_parser.get_symbol_address.return_value = CAPTURE
    campaign._exit_code_at_fim_exit = BaseCampaign._exit_code_at_fim_exit.__get__(campaign)
    campaign._arch_name = "aarch64"
    hit = _stop("breakpoint-hit", addr=hex(CAPTURE), bkptno="7")
    campaign.gdb = _gdb([([RUN], [hit])], threads=[
        {"id": "1", "state": "stopped", "frame": {"addr": hex(CAPTURE)}}])
    campaign.gdb.arch = "aarch64"
    campaign.gdb.read_register = Mock(return_value=code & 0xffffffff)
    if from_spec:
        row = _outcome(campaign)
    else:
        row = campaign._run_single_injection(1)
        OutcomeClassifier(golden_output="ok\n").classify_batch([row])
    campaign.gdb.set_breakpoint.assert_called_once_with(CAPTURE)
    campaign.gdb.read_register.assert_called_once_with("x0")
    assert row.exit_code_from_fim_exit and row.exit_code == code
    assert row.outcome == expected


def test_aarch64_custom_capture_then_exit(campaign, monkeypatch):
    _observe(campaign, monkeypatch)
    campaign._arch_name = "aarch64"
    campaign.elf_parser = Mock()
    campaign.elf_parser.get_symbol_address.return_value = CAPTURE
    campaign.gdb = _gdb([([RUN], [_stop("breakpoint-hit", bkptno="7")]),
                         ([RUN], [_stop("breakpoint-hit", addr=hex(CAPTURE), bkptno="8")])])
    campaign.gdb.set_breakpoint.side_effect = [7, 8]
    campaign._exit_code_at_fim_exit = Mock(side_effect=[None, -1])
    row = _outcome(campaign)
    assert [c.args[0] for c in campaign.gdb.set_breakpoint.call_args_list] == ["capture_here", CAPTURE]
    assert row.observed_state == {"value": 42}
    assert row.exit_code == -1 and row.outcome == "crash"


def test_aarch64_unreadable_exit_is_not_a_success(campaign):
    campaign._arch_name = "aarch64"
    campaign.elf_parser = Mock()
    campaign.elf_parser.get_symbol_address.return_value = CAPTURE
    campaign.gdb = _gdb([([RUN], [_stop("breakpoint-hit", addr=hex(CAPTURE), bkptno="7")])])
    row = _outcome(campaign)
    assert row.outcome == "infrastructure_failure"
    assert "x0" in row.error_message
