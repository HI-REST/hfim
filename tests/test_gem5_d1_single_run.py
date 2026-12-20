# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""gem5 full-system single-run images (hfim-sim-gem5 >= 23.5.0,
--stop-at-fim-exit): what the core reads from a run that stopped at
fim_exit, from a hang, and from a cache flip still in the array.

Offline: the gem5 run is replaced by the files the D1 scripts write.
"""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from fim.analysis.classifier import (
    Outcome,
    override_outcome_for_resident_cache_fault,
)
from fim.core.gem5_controller import FaultSpec, GEM5Controller
from fim.core.gem5_producers import parse_resident_cache_fault


def _run(tmp_path, stdout, dump=None, report=True, returncode=0, uart="",
         single_run=True, platform=None, stderr="", **kwargs):
    """run_injection of a single-run campaign (the D1 board, or another
    package's platform) against a fake gem5 that leaves the given
    artifacts."""
    if platform is None:
        platform = "d1" if single_run else ""
    controller = GEM5Controller(gem5_binary=str(tmp_path / "gem5.opt"),
                                inject_config=f"/tmp/fim_inject_{platform}.py",
                                gem5_platform=platform,
                                extra_args=["--stop-at-fim-exit"] if single_run else [],
                                memory_size="256MB", timeout_seconds=60)
    seen = {}
    out = tmp_path / "injection_0001"

    def fake(self, config_script, outdir, extra_args, timeout, volume_mounts=None):
        seen["args"] = list(extra_args)
        out.mkdir(parents=True, exist_ok=True)
        (out / "stats.txt").write_text("simInsts 1000 # n\n")
        (out / "simout").write_text(uart)  # the image's UART
        if report:
            (out / "injection_report.json").write_text(json.dumps(
                {"fault_mask": "0x0000000000000001", "mask_source": "explicit",
                 "instruction_count": 10}))
        if dump is not None:
            (out / "state_dump.json").write_text(dump if isinstance(dump, str) else json.dumps(dump))
        return (SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr),
                False, 0.1)

    spec = FaultSpec(target_type="cache", target_name="l1d", fault_mask=1, fault_model="bit_flip",
                     instruction_count=10)
    kwargs.setdefault("state_dump", True)
    with patch.object(GEM5Controller, "_run_subprocess", fake):
        run = controller.run_injection(
            benchmark_elf="/tmp/elf", checkpoint_dir="", fault_spec=spec,
            output_dir=str(out), **kwargs)
    run.args = seen.get("args", [])
    return run


def test_the_exit_code_is_a0_at_fim_exit(tmp_path):
    run = _run(tmp_path, "FIM_EXIT_CAUSE: fim_exit\n",
               dump={"fim_exit_a0": 1, "variables": {}})
    assert run.exit_code == 1
    assert not run.crashed and not run.timed_out and run.completed


def test_a_clean_exit_is_code_zero_whatever_gem5_returned(tmp_path):
    run = _run(tmp_path, "FIM_EXIT_CAUSE: fim_exit\n",
               dump={"fim_exit_a0": 0}, returncode=139)
    assert run.exit_code == 0
    assert not run.crashed and run.error_message is None


def test_a_single_run_reads_a0_without_observable_variables(tmp_path):
    """The campaign asks for no state dump (no observable_vars): a
    single-run injection still requests one, so fim_exit(1) is detected."""
    run = _run(tmp_path, "FIM_EXIT_CAUSE: fim_exit\n", uart="done\n",
               dump={"fim_exit_a0": 1}, state_dump=False)
    assert any(a.startswith("--state-dump=") for a in run.args)
    assert run.exit_code == 1 and not run.crashed


def test_fim_exit_without_its_exit_code_is_not_compared(tmp_path):
    from fim.analysis.classifier import OutcomeClassifier
    for dump in ({"fim_exit_a0": None}, {}):
        run = _run(tmp_path, "FIM_EXIT_CAUSE: fim_exit\n", uart="done\n", dump=dump)
        assert run.error_message.startswith("infrastructure failure"), dump
        outcome = OutcomeClassifier(golden_output="done\n").classify(
            output=run.output, timed_out=run.timed_out, crashed=run.crashed,
            error_message=run.error_message, exit_code=run.exit_code,
            completed=run.completed)
        assert outcome == Outcome.INFRASTRUCTURE_FAILURE


@pytest.mark.parametrize("stdout", ["FIM_EXIT_CAUSE: fim_exit\n", "", "Exiting @ tick 9 because fim_exit\n"])
@pytest.mark.parametrize("fields", [
    '"fim_exit_a0":0,"fim_exit_a0":1',
    '"fim_exit_a0":1,"fim_exit_a0":0',
    '"fim_exit_a0":0,"fim_exit_\\u00610":2',
    '"fim_exit_a0":1,"fim_exit_icount":1000',
    '"fim_exit_a0":1,"variables":{"x":{},"x":{}}',
    '"fim_exit_a0":1,"total_committed_insts":1e400',
    '"fim_exit_a0":9223372036854775808',
    '"fim_exit_a0":-9223372036854775809',
])
def test_ambiguous_exit_never_counts_as_a_trial(tmp_path, stdout, fields):
    from fim.analysis.classifier import OutcomeClassifier
    from fim.analysis.sampling import outcome_counts

    text = '{"fim_exit_icount":20,' + fields + '}'
    run = _run(tmp_path, stdout, dump=text, returncode=139)
    path = tmp_path / "injection_0001" / "state_dump.json"
    assert GEM5Controller._read_fim_exit_a0(str(path)) is None
    assert not run.completed and not run.crashed
    outcome = OutcomeClassifier(golden_output="").classify(
        output=run.output, timed_out=run.timed_out, crashed=run.crashed,
        error_message=run.error_message, exit_code=run.exit_code, completed=run.completed)
    assert outcome == Outcome.INFRASTRUCTURE_FAILURE
    assert outcome_counts([outcome.value])[1:] == (0, 1)


@pytest.mark.parametrize("count", [-1, True, 1.5, "12", 1 << 64, (1 << 64) - 1])
def test_an_invalid_exit_count_cannot_replace_the_console(tmp_path, count):
    run = _run(tmp_path, "", dump={"fim_exit_a0": 1, "fim_exit_icount": count})
    assert not run.completed and run.error_message.startswith("infrastructure failure")


def test_duplicate_residency_fields_cannot_make_a_latent_row(tmp_path):
    (tmp_path / "state_dump.json").write_text(
        '{"cache_fault":{"resident":false,"resident":true,"line_written":false,"dirty":true}}')
    assert parse_resident_cache_fault(str(tmp_path)) == {}


def test_fim_exit_above_one_is_a_crash(tmp_path):
    run = _run(tmp_path, "FIM_EXIT_CAUSE: fim_exit\n", dump={"fim_exit_a0": 2})
    assert run.exit_code == 2 and run.crashed


def test_a0_is_read_only_when_the_run_stopped_at_fim_exit(tmp_path):
    # An SE run's dump carries a0 as well; its exit code stays gem5's.
    run = _run(tmp_path, "Exiting @ tick 5 because exiting with last active "
               "thread context\n", dump={"fim_exit_a0": 1}, returncode=0,
               single_run=False)
    assert run.exit_code == 0


def test_the_instruction_budget_is_a_hang(tmp_path):
    run = _run(tmp_path, "FIM_EXIT_CAUSE: max_insts\nFIM_TOTAL_INSTRUCTIONS: 3000\n",
               dump={"fim_exit_a0": None}, hang_max_insts=3000)
    assert run.timed_out and not run.crashed and run.hang_cutoff


@pytest.mark.parametrize("record", [
    "",
    "FIM_TOTAL_INSTRUCTIONS: 2975\n",
    "FIM_TOTAL_INSTRUCTIONS: 3000\nFIM_TOTAL_INSTRUCTIONS: 2975\n",
    "FIM_TOTAL_INSTRUCTIONS: 3000\nFIM_TOTAL_INSTRUCTIONS: 3000\n",
    "FIM_TOTAL_INSTRUCTIONS: 3000.0\n",
    "FIM_TOTAL_INSTRUCTIONS: 3e3\n",
    "FIM_TOTAL_INSTRUCTIONS:\n",
    pytest.param("FIM_TOTAL_INSTRUCTIONS: " + "9" * 5000 + "\n", id="oversized-count"),
    # The package's own no-progress stop: it ends below the budget.
    "d1_board: no instruction committed in 1000000000 ticks at tick 12000000000"
    "; the run is a hang\nFIM_TOTAL_INSTRUCTIONS: 2999\n",
])
def test_a_hang_without_a_proven_instruction_cutoff(tmp_path, record):
    run = _run(tmp_path, "FIM_EXIT_CAUSE: max_insts\n" + record,
               uart="FIM_TOTAL_INSTRUCTIONS: 3000\n",
               dump={"fim_exit_a0": None, "total_committed_insts": 3000},
               hang_max_insts=3000)
    assert run.timed_out and not run.hang_cutoff


def test_the_exact_instruction_counter_decides_the_cutoff(tmp_path):
    run = _run(tmp_path, "FIM_EXIT_CAUSE: max_insts\nFIM_TOTAL_INSTRUCTIONS: 5484138\n",
               dump={"fim_exit_a0": None, "total_committed_insts": 5484140.0},
               hang_max_insts=5484138)
    assert run.timed_out and run.hang_cutoff


@pytest.mark.parametrize("stdout,budget,cutoff", [
    # A package older than 23.5.0 words the budget stop as gem5 does.
    ("FIM_EXIT_CAUSE: a thread reached the max instruction count\n"
     "FIM_TOTAL_INSTRUCTIONS: 3000\n", 3000, True),
    # No budget was armed: a count equal to it proves nothing.
    ("FIM_EXIT_CAUSE: max_insts\nFIM_TOTAL_INSTRUCTIONS: 0\n", 0, False),
    # The exact count without a max_insts cause is another end.
    ("FIM_EXIT_CAUSE: max_ticks\nFIM_TOTAL_INSTRUCTIONS: 3000\n", 3000, False),
    ("FIM_TOTAL_INSTRUCTIONS: 3000\n", 3000, False),
])
def test_only_the_cause_and_the_exact_count_together_prove_the_cutoff(
        tmp_path, stdout, budget, cutoff):
    run = _run(tmp_path, stdout, dump={"fim_exit_a0": None}, hang_max_insts=budget)
    assert run.hang_cutoff is cutoff


def test_a_completed_run_at_the_budget_count_is_no_cutoff(tmp_path):
    run = _run(tmp_path, "FIM_EXIT_CAUSE: fim_exit\nFIM_TOTAL_INSTRUCTIONS: 3000\n",
               dump={"fim_exit_a0": 0}, hang_max_insts=3000)
    assert run.completed and not run.timed_out and not run.hang_cutoff


# A package of someone else's, with a platform of its own: the core reads
# the same two records and no board name or message.
_FORK_PLATFORM = "kestrel"


@pytest.mark.parametrize("stdout,cutoff", [
    ("FIM_EXIT_CAUSE: max_insts\nFIM_TOTAL_INSTRUCTIONS: 3000\n", True),
    ("FIM_EXIT_CAUSE: a thread reached the max instruction count\n"
     "FIM_TOTAL_INSTRUCTIONS: 3000\n", True),
    # Its own no-progress stop, in its own words: below the budget.
    ("kestrel: core idle, stopping\nFIM_EXIT_CAUSE: max_insts\n"
     "FIM_TOTAL_INSTRUCTIONS: 1874\n", False),
    # A message is not a record: no package's wording changes the answer.
    # (The D1 scripts print this line only below the budget: the budget
    # event fires at the commit that reaches it.)
    ("d1_board: no instruction committed in 1000000000 ticks at tick 9; the run "
     "is a hang\nFIM_EXIT_CAUSE: max_insts\nFIM_TOTAL_INSTRUCTIONS: 3000\n", True),
    ("FIM_EXIT_CAUSE: max_insts\n", False),
    ("FIM_EXIT_CAUSE: max_ticks\nFIM_TOTAL_INSTRUCTIONS: 3000\n", False),
])
def test_a_fork_without_a_known_board_name_reports_the_cutoff(tmp_path, stdout, cutoff):
    run = _run(tmp_path, stdout, dump={"fim_exit_a0": None}, hang_max_insts=3000,
               platform=_FORK_PLATFORM)
    assert run.timed_out and not run.crashed
    assert run.hang_cutoff is cutoff


_BUDGET_STOP = "FIM_EXIT_CAUSE: max_insts\n"
_TICK_STOP = "FIM_EXIT_CAUSE: max_ticks\n"
_LEGACY_STOP = "FIM_EXIT_CAUSE: a thread reached the max instruction count\n"
_TOTAL = "FIM_TOTAL_INSTRUCTIONS: 3000\n"


@pytest.mark.parametrize("stdout,cutoff", [
    pytest.param(_BUDGET_STOP + _TOTAL, True, id="current-stop"),
    pytest.param(_LEGACY_STOP + _TOTAL, True, id="legacy-stop"),
    # A wrapper that quotes an earlier run's record inside its own line:
    # only the line that begins with the marker is the simulator's record.
    pytest.param("previous run reported " + _BUDGET_STOP + _TICK_STOP + _TOTAL, False,
                 id="quoted-budget-then-tick-stop"),
    pytest.param("previous run reported " + _TICK_STOP + _BUDGET_STOP + _TOTAL, True,
                 id="quoted-tick-then-budget-stop"),
    pytest.param("previous run reported " + _LEGACY_STOP + _BUDGET_STOP + _TOTAL, True,
                 id="quoted-legacy-then-budget-stop"),
    pytest.param("previous run reported " + _LEGACY_STOP + _TOTAL, False,
                 id="quoted-legacy-only"),
    pytest.param("previous run reported " + _BUDGET_STOP + _TOTAL, False,
                 id="quoted-budget-only"),
    pytest.param("d1_board: no instruction committed in 100 ticks\n" + _BUDGET_STOP + _TOTAL,
                 True, id="unstructured-board-text-then-stop"),
    # Two cause records are ambiguous, whether they agree or not.
    pytest.param(_BUDGET_STOP + _TICK_STOP + _TOTAL, False, id="conflicting-stops"),
    pytest.param(_TICK_STOP + _BUDGET_STOP + _TOTAL, False, id="conflicting-stops-reversed"),
    pytest.param(_BUDGET_STOP + _BUDGET_STOP + _TOTAL, False, id="repeated-stop"),
    pytest.param(_BUDGET_STOP + _LEGACY_STOP + _TOTAL, False, id="current-and-legacy-stop"),
    pytest.param(_BUDGET_STOP + _TOTAL + _TOTAL, False, id="repeated-total"),
    # The legacy wording is exact, and only after the marker.
    pytest.param("FIM_EXIT_CAUSE: thread 0: a thread reached the max instruction count\n"
                 + _TOTAL, False, id="legacy-wording-embedded"),
    pytest.param("FIM_EXIT_CAUSE: max_insts_extra\n" + _TOTAL, False, id="malformed-cause"),
    pytest.param("FIM_EXIT_CAUSE:\n" + _TOTAL, False, id="empty-cause"),
    pytest.param(" FIM_EXIT_CAUSE: max_insts\n" + _TOTAL, False, id="indented-cause"),
    pytest.param("FIM_EXIT_CAUSE max_insts\n" + _TOTAL, False, id="cause-without-colon"),
    pytest.param("fim_exit_cause: max_insts\n" + _TOTAL, False, id="lowercase-marker"),
    pytest.param("FIM_EXIT_CAUSE: max_insts\r\nFIM_TOTAL_INSTRUCTIONS: 3000\r\n", True,
                 id="crlf-records"),
    # Only a newline ends a line: a separator inside a quoted line starts no record.
    pytest.param("previous run reported\u2028" + _BUDGET_STOP + _TOTAL, False,
                 id="unicode-separator-quote"),
    pytest.param("previous run reported\x0c" + _BUDGET_STOP + _TOTAL, False,
                 id="form-feed-quote"),
    pytest.param("previous run reported\x85" + _TICK_STOP + _BUDGET_STOP + _TOTAL, True,
                 id="next-line-quote-then-budget-stop"),
])
def test_only_a_structured_exit_record_decides_the_cutoff(tmp_path, stdout, cutoff):
    run = _run(tmp_path, stdout, dump={"fim_exit_a0": None}, hang_max_insts=3000)
    assert run.hang_cutoff is cutoff


@pytest.mark.parametrize("stdout", [
    "previous run reported " + _BUDGET_STOP + _TICK_STOP + _TOTAL,
    "previous run reported " + _TICK_STOP + _BUDGET_STOP + _TOTAL,
    _BUDGET_STOP + _TICK_STOP + _TOTAL,
])
def test_the_cutoff_record_leaves_the_established_exit_handling(tmp_path, stdout):
    """Both stops are limits: the run is a timeout either way. Only the
    hang_cutoff flag reads the structured record."""
    run = _run(tmp_path, stdout, dump={"fim_exit_a0": None}, hang_max_insts=3000)
    assert run.timed_out and not run.crashed and not run.completed


def test_a_record_quoted_before_a_completed_run_is_no_cutoff(tmp_path):
    run = _run(tmp_path, "previous run reported " + _BUDGET_STOP
               + "FIM_EXIT_CAUSE: fim_exit\n" + _TOTAL,
               dump={"fim_exit_a0": 0}, hang_max_insts=3000)
    assert not run.hang_cutoff
    assert run.completed and not run.timed_out and run.exit_code == 0


_EXIT = "FIM_EXIT_CAUSE: fim_exit\n"
_QUOTE = "previous run reported "
_STOPPED = {"fim_exit_a0": None}
_REACHED = {"fim_exit_icount": 900, "fim_exit_a0": 0}


@pytest.mark.parametrize("stdout,dump,cutoff", [
    # A banner quotes an earlier run's fim_exit before this run's own stop:
    # the stop is the record, whether or not the dump reached fim_exit.
    pytest.param(_QUOTE + _EXIT + _BUDGET_STOP + _TOTAL, _STOPPED, True, id="budget-stop"),
    pytest.param(_QUOTE + _EXIT + _BUDGET_STOP + _TOTAL, _REACHED, True,
                 id="budget-stop-dump-reached"),
    pytest.param(_QUOTE + _EXIT + _LEGACY_STOP + _TOTAL, _STOPPED, True, id="legacy-stop"),
    pytest.param(_QUOTE + _EXIT + _TICK_STOP + _TOTAL, _STOPPED, False, id="tick-stop"),
    pytest.param(_QUOTE + _EXIT + _BUDGET_STOP + "FIM_TOTAL_INSTRUCTIONS: 3001\n", _STOPPED,
                 False, id="budget-stop-count-above-budget"),
])
def test_a_quoted_fim_exit_cannot_complete_a_stopped_run(tmp_path, stdout, dump, cutoff):
    run = _run(tmp_path, stdout, dump=dump, hang_max_insts=3000, platform=_FORK_PLATFORM)
    assert run.timed_out and not run.completed and not run.crashed
    assert run.hang_cutoff is cutoff


@pytest.mark.parametrize("stdout", [
    pytest.param(_QUOTE + _BUDGET_STOP + _EXIT + _TOTAL, id="quoted-budget-stop"),
    pytest.param(_QUOTE + _LEGACY_STOP + _EXIT + _TOTAL, id="quoted-legacy-stop"),
    pytest.param(_QUOTE + _TICK_STOP + _EXIT, id="quoted-tick-stop"),
    # Only the quote: the state dump's exit record is the end.
    pytest.param(_QUOTE + _BUDGET_STOP + _TOTAL, id="quoted-budget-stop-only"),
    pytest.param(_QUOTE + _LEGACY_STOP + _TOTAL, id="quoted-legacy-stop-only"),
])
def test_a_quoted_stop_cannot_time_out_a_completed_run(tmp_path, stdout):
    run = _run(tmp_path, stdout, dump=_REACHED, hang_max_insts=3000, platform=_FORK_PLATFORM)
    assert run.completed and not run.timed_out and not run.hang_cutoff
    assert run.exit_code == 0 and run.error_message is None


def test_a_quoted_fim_exit_alone_records_no_end(tmp_path):
    """No record and no dump that reached fim_exit: nothing says how the
    run ended, so it is neither compared nor a timeout."""
    run = _run(tmp_path, _QUOTE + _EXIT, dump=_STOPPED, hang_max_insts=3000)
    assert not run.completed and not run.timed_out and not run.crashed
    assert run.error_message.startswith("infrastructure failure")


@pytest.mark.parametrize("stdout,timed_out", [
    (_QUOTE + _BUDGET_STOP + "Exiting @ tick 9 because exiting with last active thread context\n",
     False),
    (_QUOTE + _EXIT + "Exiting @ tick 9 because a thread reached the max instruction count\n",
     True),
])
def test_a_syscall_emulation_run_reads_only_records_too(tmp_path, stdout, timed_out):
    run = _run(tmp_path, stdout, single_run=False)
    assert run.timed_out is timed_out and not run.crashed


@pytest.mark.parametrize("text,cause", [
    (_EXIT, "fim_exit"),
    (_BUDGET_STOP, "max_insts"),
    (_LEGACY_STOP, "max_insts"),
    ("FIM_EXIT_CAUSE: thread 0: a thread reached the max instruction count\n", "max_insts"),
    ("FIM_EXIT_CAUSE: fim_exit\r\n", "fim_exit"),
    ("FIM_EXIT_CAUSE:   uart_lines  \n", "uart_lines"),
    (_QUOTE + _EXIT, None),
    (" " + _EXIT, None),
    ("fim_exit_cause: fim_exit\n", None),
    (_QUOTE + "\x0c" + _EXIT, None),
    (_QUOTE + " " + _EXIT, None),
    (_QUOTE + _BUDGET_STOP + _EXIT, "fim_exit"),
    (_QUOTE + _EXIT + _BUDGET_STOP, "max_insts"),
    # A marker with nothing after it is skipped, as before.
    ("FIM_EXIT_CAUSE:\n" + _EXIT, "fim_exit"),
    # Two records: the first is the cause (the established reading); the
    # cutoff flag stays unconfirmed for them (conflicting-stops above).
    (_BUDGET_STOP + _TICK_STOP, "max_insts"),
    ("", None),
    (None, None),
])
def test_the_exit_cause_is_the_first_structured_record(text, cause):
    assert GEM5Controller.explicit_exit_cause(text) == cause


def test_the_instruction_cutoff_reads_records_without_a_run():
    cutoff = GEM5Controller._instruction_cutoff
    assert cutoff(_BUDGET_STOP + _TOTAL, 3000)
    assert cutoff(_LEGACY_STOP + _TOTAL, 3000)
    assert not cutoff(_BUDGET_STOP + _TOTAL, 2999)
    # A count above the budget is unconfirmed, never rounded down to it.
    assert not cutoff(_BUDGET_STOP + "FIM_TOTAL_INSTRUCTIONS: 3001\n", 3000)
    assert not cutoff(_BUDGET_STOP + _TOTAL, 0)
    assert not cutoff(_BUDGET_STOP + _TOTAL, -3000)
    assert not cutoff("", 3000)
    assert not cutoff(None, 3000)
    assert not cutoff(_TOTAL, 3000)
    assert not cutoff(_BUDGET_STOP, 3000)
    assert not cutoff("previous run reported " + _BUDGET_STOP + _TOTAL, 3000)
    assert not cutoff(_BUDGET_STOP + "FIM_TOTAL_INSTRUCTIONS: 3000 3000\n", 3000)
    assert not cutoff(_BUDGET_STOP + "FIM_TOTAL_INSTRUCTIONS: +3000\n", 3000)
    assert not cutoff(_BUDGET_STOP + "FIM_TOTAL_INSTRUCTIONS: 03000\n", 3000)
    assert not cutoff(_BUDGET_STOP + "FIM_TOTAL_INSTRUCTIONS: \u0663000\n", 3000)
    assert not cutoff("FIM_EXIT_CAUSE: max_insts\x00\n" + _TOTAL, 3000)


def test_a_tick_limit_is_a_hang_too(tmp_path):
    run = _run(tmp_path, "FIM_EXIT_CAUSE: max_ticks\n", dump={"fim_exit_a0": None})
    assert run.timed_out and not run.crashed


def test_gem5s_own_words_for_the_instruction_limit_are_a_hang(tmp_path):
    # hfim-sim-gem5 23.2.0 printed gem5's cause text as FIM_EXIT_CAUSE.
    run = _run(tmp_path, "FIM_EXIT_CAUSE: a thread reached the max instruction count\n",
               uart="done\n", dump={"fim_exit_a0": None})
    assert run.timed_out and not run.crashed


def test_the_simulators_record_outranks_the_image_uart(tmp_path):
    """A log line or a FIM_EXIT_CAUSE the image itself prints must not hide
    the limit the config script reported on gem5's stdout."""
    for uart in ("fatal: input did not arrive\n", "FIM_EXIT_CAUSE: fim_exit\n"):
        run = _run(tmp_path, "Exiting @ tick 9 because max_ticks\nFIM_EXIT_CAUSE: max_ticks\n",
                   uart=uart, dump={"fim_exit_a0": 0})
        assert run.timed_out and not run.crashed, uart


def test_a_uart_line_limit_before_fim_exit_is_a_hang(tmp_path):
    run = _run(tmp_path, "FIM_EXIT_CAUSE: max_uart_lines\n", uart="log\n",
               dump={"fim_exit_a0": None})
    assert run.timed_out and not run.crashed


def test_a_timeout_before_the_fault_landed_is_an_infrastructure_failure(tmp_path):
    from fim.analysis.classifier import OutcomeClassifier
    run = _run(tmp_path, "FIM_EXIT_CAUSE: max_insts\nFIM_TOTAL_INSTRUCTIONS: 3000\n",
               dump={}, report=False,
               hang_max_insts=3000)
    assert not run.timed_out and not run.hang_cutoff
    assert run.error_message.startswith("infrastructure failure")
    outcome = OutcomeClassifier(golden_output="").classify(
        output="", timed_out=run.timed_out, crashed=run.crashed,
        error_message=run.error_message, exit_code=run.exit_code,
        completed=run.completed)
    assert outcome == Outcome.INFRASTRUCTURE_FAILURE


def test_a_run_ended_otherwise_is_a_crash(tmp_path):
    # --stop-at-fim-exit: the D1 scripts print "abort (<cause>)" for an end
    # that is neither fim_exit nor a limit; it is never compared.
    run = _run(tmp_path, "FIM_EXIT_CAUSE: abort (some other exit)\n",
               dump={"fim_exit_a0": None})
    assert run.crashed and not run.timed_out


def test_the_budget_reaches_the_gem5_command_line(tmp_path):
    captured = {}

    def capture(self, config_script, outdir, extra_args, timeout, volume_mounts=None):
        captured["args"] = list(extra_args)
        return (SimpleNamespace(returncode=0, stdout="", stderr=""), False, 0.1)

    controller = GEM5Controller(gem5_binary=str(tmp_path / "gem5.opt"),
                                inject_config="/tmp/fim_inject_d1.py",
                                memory_size="256MB", timeout_seconds=60)
    spec = FaultSpec(target_type="cache", target_name="l1d", fault_mask=1, fault_model="bit_flip",
                     instruction_count=10)
    with patch.object(GEM5Controller, "_run_subprocess", capture):
        controller.run_injection(benchmark_elf="/tmp/elf", checkpoint_dir="",
                                 fault_spec=spec, output_dir=str(tmp_path / "o"),
                                 hang_max_insts=4321)
    assert "--max-insts=4321" in captured["args"]


def test_the_simulator_passes_its_budget():
    from fim.core.gem5_simulator import Gem5SimulatorController
    sim = Gem5SimulatorController()
    sim._view = SimpleNamespace(**{k: None for k in (
        "dram_error_model", "dram_multi_bit_count", "dram_row_size",
        "dram_ecc_enabled", "cache_ecc_enabled", "cache_ecc_scope",
        "cache_ecc_policy_l1d", "cache_ecc_policy_l1i", "cache_ecc_policy_l2",
        "check_bit_fault", "fault_persistence")})
    assert sim.injection_settings()["hang_max_insts"] == 0
    sim.set_instruction_budget(9000)
    assert sim.injection_settings()["hang_max_insts"] == 9000


def test_a_written_line_or_no_write_evidence_is_not_latent(tmp_path):
    """The flipped byte equal at the end proves nothing when a store may
    have written the same value: only an untouched line is latent."""
    from fim.analysis.classifier import override_outcome_for_resident_cache_fault
    for block in ({"resident": True, "dirty": True, "line_written": True},
                  {"resident": True, "dirty": True}):
        (tmp_path / "state_dump.json").write_text(json.dumps({"cache_fault": block}))
        row = SimpleNamespace(outcome=Outcome.MASKED.value,
                              **parse_resident_cache_fault(str(tmp_path)))
        override_outcome_for_resident_cache_fault(row)
        assert row.outcome == Outcome.MASKED.value, block


def test_resident_cache_fault_is_read_from_the_dump(tmp_path):
    (tmp_path / "state_dump.json").write_text(json.dumps(
        {"cache_fault": {"addr": "0x4000d040", "line_written": False,
                         "resident": True, "dirty": True}}))
    assert parse_resident_cache_fault(str(tmp_path)) == {
        "cache_fault_resident": True, "cache_fault_dirty": True}
    (tmp_path / "state_dump.json").write_text(json.dumps({"variables": {}}))
    assert parse_resident_cache_fault(str(tmp_path)) == {}
    assert parse_resident_cache_fault(str(tmp_path / "missing")) == {}


def _row(outcome, resident=None, dirty=None):
    return SimpleNamespace(outcome=outcome, cache_fault_resident=resident,
                           cache_fault_dirty=dirty)


def test_a_masked_row_with_its_flip_still_in_the_cache_is_latent():
    r = _row(Outcome.MASKED.value, True, True)
    override_outcome_for_resident_cache_fault(r)
    assert r.outcome == Outcome.LATENT_DIRTY.value
    r = _row(Outcome.MASKED.value, True, False)
    override_outcome_for_resident_cache_fault(r)
    assert r.outcome == Outcome.LATENT_CLEAN.value


def test_an_sdc_stays_an_sdc_and_a_gone_flip_stays_masked():
    r = _row(Outcome.SDC.value, True, True)
    override_outcome_for_resident_cache_fault(r)
    assert r.outcome == Outcome.SDC.value
    r = _row(Outcome.MASKED.value, False, False)
    override_outcome_for_resident_cache_fault(r)
    assert r.outcome == Outcome.MASKED.value
    r = SimpleNamespace(outcome=Outcome.MASKED.value)  # no cache_fault block
    override_outcome_for_resident_cache_fault(r)
    assert r.outcome == Outcome.MASKED.value


def test_latent_rows_leave_the_sdc_rate_unchanged():
    from fim.analysis.sampling import outcome_counts
    before = ["masked"] * 8 + ["sdc"] * 2
    after = ["masked"] * 5 + ["latent_dirty", "latent_clean", "latent_clean"] + ["sdc"] * 2
    c0, n0, _ = outcome_counts(before)
    c1, n1, _ = outcome_counts(after)
    assert (c0["sdc"], n0) == (c1["sdc"], n1) == (2, 10)


# --- D1 campaigns without --checkpoint-symbol boot every injection from reset ---

def _platform_campaign_source():
    import inspect
    from fim.campaigns.base_campaign import BaseCampaign
    return inspect.getsource(BaseCampaign._run_gem5_campaign)


def test_platform_checkpoint_required_only_with_checkpoint_symbol():
    """The checkpoint is required only when gem5_args asks for one; without
    --checkpoint-symbol the injections boot from reset (gem5's classic caches
    keep no lines in a checkpoint, so a restore starts with an empty L1)."""
    src = _platform_campaign_source()
    assert 'startswith("--checkpoint-symbol")' in src
    assert "if platform and wants_checkpoint and not" in src
    assert 'sim.restore_checkpoint("")' in src


def test_injection_without_checkpoint_does_not_ask_for_a_restore(tmp_path):
    """An empty checkpoint_dir passes no --checkpoint-restore=1, so
    fim_inject_d1 boots from reset; a checkpoint dir asks for the restore."""
    def args_for(ckpt):
        captured = {}

        def capture(self, config_script, outdir, extra_args, timeout, volume_mounts=None):
            captured["args"] = list(extra_args)
            return (SimpleNamespace(returncode=0, stdout="", stderr=""), False, 0.1)

        controller = GEM5Controller(gem5_binary=str(tmp_path / "gem5.opt"),
                                    inject_config="/tmp/fim_inject_d1.py",
                                    memory_size="256MB", timeout_seconds=60)
        spec = FaultSpec(target_type="cache", target_name="l1d", fault_mask=1,
                         fault_model="bit_flip", instruction_count=10)
        with patch.object(GEM5Controller, "_run_subprocess", capture):
            controller.run_injection(benchmark_elf="/tmp/elf", checkpoint_dir=ckpt,
                                     fault_spec=spec, output_dir=str(tmp_path / "o"))
        return captured["args"]

    assert "--checkpoint-restore=1" not in args_for("")
    assert "--checkpoint-restore=1" in args_for(str(tmp_path / "ckpt"))


# --- Host process failures and independent guest stop evidence ---

_HOST_FATAL = "src/cpu/minor/execute.cc:370: fatal: Received error response packet\n"
_HOST_ASSERT = (
    "gem5.opt: src/mem/cache/cache.cc:905: virtual void gem5::Cache::serviceMSHRTargets(): "
    "Assertion `!is_error' failed.\n"
)
_HOST_PANIC = "src/cpu/minor/lsq.cc:1434: panic: Unrecognized retry request state\n"
_HOST_BACKTRACE = "Program aborted at tick 35\n--- BEGIN LIBC BACKTRACE ---\n"


@pytest.mark.parametrize("platform,single_run", [
    (_FORK_PLATFORM, True), (_FORK_PLATFORM, False),
])
@pytest.mark.parametrize("diagnostic,rc", [
    (_HOST_FATAL, 1), (_HOST_ASSERT, -6), (_HOST_PANIC, 134),
])
def test_host_failure_with_stats_and_report_is_infrastructure(
        tmp_path, platform, single_run, diagnostic, rc):
    # Stats and a partial or quoted exit record can survive gem5's failure.
    run = _run(tmp_path, _QUOTE + _BUDGET_STOP + _TOTAL,
               stderr="warning: early diagnostic\n" + diagnostic + _HOST_BACKTRACE,
               returncode=rc, platform=platform, single_run=single_run)
    assert run.exit_code == rc and run.simulator_abort
    assert not run.timed_out and not run.hang_cutoff and not run.crashed and not run.completed
    assert run.error_message.startswith("infrastructure failure")
    assert diagnostic.strip() in run.error_message


@pytest.mark.parametrize("banner", [
    "Program aborted at tick 35\n",
    "Program aborted\n\n",
])
def test_abort_backtrace_identifies_a_renamed_executable(tmp_path, banner):
    assertion = _HOST_ASSERT.replace("gem5.opt", "riscv-sim")
    stderr = assertion + banner + "--- BEGIN LIBC BACKTRACE ---\n"
    run = _run(tmp_path, "", stderr=stderr, returncode=-6, single_run=False,
               platform=_FORK_PLATFORM)
    assert run.simulator_abort and not run.completed and not run.crashed
    assert banner.strip() in run.error_message
    assert run.error_message.startswith("infrastructure failure")


@pytest.mark.parametrize("stdout,stderr,rc", [
    (_HOST_BACKTRACE, "", -6),
    ("", "Program aborted at tick 35\n", -6),
    ("", "--- BEGIN LIBC BACKTRACE ---\n", -6),
    ("", _HOST_BACKTRACE, 0),
])
def test_abort_backtrace_needs_both_stderr_markers_and_the_abort_status(tmp_path, stdout, stderr, rc):
    run = _run(tmp_path, stdout, stderr=stderr, returncode=rc, uart=_HOST_BACKTRACE,
               single_run=False, platform=_FORK_PLATFORM)
    assert run.completed and not run.crashed
    assert "infrastructure failure" not in (run.error_message or "")


def test_a_long_assertion_lookalike_does_not_hide_the_terminal_panic(tmp_path):
    lookalike = "gem5.opt: src/gem5.cc:21: " + "Assertion text " * 16000
    run = _run(tmp_path, "", stderr=lookalike + "\n" + _HOST_PANIC,
               returncode=-6, single_run=False, platform=_FORK_PLATFORM)
    assert run.simulator_abort and not run.completed
    assert _HOST_PANIC.strip() in run.error_message


@pytest.mark.parametrize("diagnostic,rc,reason", [
    (_HOST_FATAL, 1, "gem5 process failed before any fault was written"),
    ("docker: failed to start the container\n", 125, "no injection_report.json"),
])
def test_failed_before_any_fault_is_infrastructure(tmp_path, diagnostic, rc, reason):
    run = _run(tmp_path, "", report=False, stderr=diagnostic, returncode=rc,
               platform=_FORK_PLATFORM)
    assert not run.timed_out and not run.hang_cutoff and not run.completed
    assert run.error_message.startswith("infrastructure failure")
    assert reason in run.error_message


@pytest.mark.parametrize("stderr,rc", [
    ("panic: Received error response packet\n", 1),
    ("quoted earlier: " + _HOST_FATAL, 1),
    (_HOST_FATAL, 0),
    (_HOST_ASSERT, 1),
])
def test_ambiguous_stderr_does_not_establish_a_guest_outcome(tmp_path, stderr, rc):
    run = _run(tmp_path, "", dump=_STOPPED, stderr=stderr, returncode=rc,
               platform=_FORK_PLATFORM)
    assert not run.timed_out and not run.crashed and not run.completed
    assert run.error_message.startswith("infrastructure failure")
    assert "without corroborating process status or guest end record" in run.error_message


@pytest.mark.parametrize("platform", ["", _FORK_PLATFORM])
@pytest.mark.parametrize("stream", ["prefixed_stdout", "stderr"])
@pytest.mark.parametrize("legacy_cause,exit_cause,timed_out", [
    ("exiting with last active thread context", "normal_exit", False),
    ("a thread reached the max instruction count", "max_insts", True),
])
def test_legacy_exit_line_keeps_its_fallback(
        tmp_path, platform, stream, legacy_cause, exit_cause, timed_out):
    line = f"Exiting @ tick 9 because {legacy_cause}\n"
    stdout, stderr = ("gem5 notice: " + line, "") if stream == "prefixed_stdout" else ("", line)
    controller = GEM5Controller(gem5_binary=str(tmp_path / "gem5.opt"))
    assert controller.get_exit_cause(simout_content=stdout + stderr) == exit_cause
    run = _run(tmp_path, stdout, stderr=stderr, single_run=False, platform=platform)
    assert run.timed_out is timed_out and not run.hang_cutoff and not run.crashed
    assert run.error_message is None


def test_legacy_stderr_exit_marker_is_a_timeout_without_exact_cutoff_proof(tmp_path):
    run = _run(tmp_path, "", stderr=_BUDGET_STOP + _TOTAL,
               single_run=False, platform=_FORK_PLATFORM, hang_max_insts=3000)
    assert run.timed_out and not run.hang_cutoff


@pytest.mark.parametrize("stdout,stderr", [
    ("Exiting @ tick 22 because exiting with last active thread context\n",
     "src/decode/check.cc:21: fatal: guest parity mismatch\n"),
    ("Exiting @ tick 22 because exiting with last active thread context\n",
     "guest diagnostic /abs/app/src/decode/check.cc:21: fatal: guest parity mismatch\n"),
])
def test_shared_console_guest_detection_survives_fatal_lookalikes(tmp_path, stdout, stderr):
    from fim.analysis.classifier import OutcomeClassifier

    run = _run(tmp_path, stdout, stderr=stderr, returncode=1, single_run=False)
    assert run.completed and run.simulator_abort and not run.crashed
    outcome = OutcomeClassifier(golden_output="").classify(
        timed_out=run.timed_out, crashed=run.crashed, output=run.output,
        error_message=run.error_message, exit_code=run.exit_code, completed=run.completed)
    assert outcome == Outcome.DETECTED


@pytest.mark.parametrize("text", ["", None])
def test_the_legacy_exit_cause_accepts_empty_input(tmp_path, text):
    controller = GEM5Controller(gem5_binary=str(tmp_path / "gem5.opt"))
    assert controller.get_exit_cause(simout_content=text) == "unknown"


@pytest.mark.parametrize("stderr,rc", [
    ("src/sim/faults.cc:102: panic: Page table fault when accessing virtual address 0x40\n", -6),
    ("build/RISCV/sim/faults.cc:102: panic: Page table fault when accessing virtual address 0x40\n",
     134),
    ("src/arch/riscv/faults.cc:202: panic: Illegal instruction\n", -6),
    ("build/RISCV/sim/syscall_desc.cc:61: fatal: syscall out of range\n", 1),
])
def test_syscall_emulation_preserves_guest_faults_reported_by_gem5(tmp_path, stderr, rc):
    from fim.analysis.classifier import OutcomeClassifier

    run = _run(tmp_path, "", stderr=stderr + _HOST_BACKTRACE, returncode=rc, single_run=False)
    assert run.crashed and run.simulator_abort and not run.timed_out
    outcome = OutcomeClassifier(golden_output="").classify(
        timed_out=run.timed_out, crashed=run.crashed, output=run.output,
        error_message=run.error_message, exit_code=run.exit_code, completed=run.completed)
    assert outcome == Outcome.CRASH


def test_a_bare_fatal_does_not_become_guest_detection_in_full_system(tmp_path):
    from fim.analysis.classifier import OutcomeClassifier

    run = _run(tmp_path, "", stderr="fatal: unexpected end\n", returncode=1,
               single_run=False, platform=_FORK_PLATFORM)
    outcome = OutcomeClassifier(golden_output="").classify(
        timed_out=run.timed_out, crashed=run.crashed, output=run.output,
        error_message=run.error_message, exit_code=run.exit_code, completed=run.completed)
    assert run.crashed and not run.timed_out
    assert outcome == Outcome.CRASH


def test_a_failed_process_cannot_pass_as_a_budget_stop(tmp_path):
    run = _run(tmp_path, _BUDGET_STOP + _TOTAL, dump=_STOPPED, stderr=_HOST_FATAL,
               returncode=1, hang_max_insts=3000, platform=_FORK_PLATFORM)
    assert not run.timed_out and not run.hang_cutoff and not run.completed
    assert _HOST_FATAL.strip() in run.error_message


def test_a_clean_budget_stop_keeps_its_cutoff_with_a_diagnostic_lookalike(tmp_path):
    run = _run(tmp_path, _BUDGET_STOP + _TOTAL, dump=_STOPPED, stderr=_HOST_FATAL,
               hang_max_insts=3000, platform=_FORK_PLATFORM)
    assert run.timed_out and run.hang_cutoff
    assert run.error_message is None


@pytest.mark.parametrize("guest_a0", [0, 1, 3])
def test_a_guest_exit_probe_keeps_its_verdict(tmp_path, guest_a0):
    run = _run(tmp_path, _EXIT, dump={"fim_exit_icount": 1000, "fim_exit_a0": guest_a0},
               stderr=_HOST_FATAL, returncode=1, uart=_HOST_PANIC, platform=_FORK_PLATFORM)
    assert run.completed and not run.timed_out
    assert run.crashed is (guest_a0 == 3)
    assert run.exit_code == guest_a0 and run.error_message is None


# --- which gem5 campaigns get the instruction budget ---

def test_the_budget_needs_a_full_system_platform_and_a_capable_package(tmp_path):
    from fim.core.gem5_launch import _enforces_instruction_budget, gem5_launch
    pkg = lambda v: SimpleNamespace(name="hfim-sim-gem5", version=v)
    base = {"simulator_backend": "gem5", "gem5_binary": str(tmp_path / "gem5.opt"),
            "inject_config": "/x/inject.py", "golden_config": "/x/golden.py"}

    def enforces(platform, simulator=None):
        if simulator is not None:
            return _enforces_instruction_budget(platform, simulator)
        config = dict(base, gem5_platform=platform) if platform else dict(base)
        return gem5_launch(config).enforces_instruction_budget

    assert not enforces("")                          # SE, Ruby: --max-ticks only
    assert not enforces("se", pkg("23.5.0"))
    assert enforces("d1", pkg("23.5.0"))
    assert enforces("d1", pkg("23.6.1"))
    assert not enforces("d1", pkg("23.2.0"))
    assert not enforces("d1", pkg("23.4.0"))   # --fault-size, before the budget
    # An explicit gem5 path names no version and is taken at its word.
    assert enforces("d1")


def test_the_launch_hands_the_platform_to_every_controller(tmp_path):
    """Sequential runs and parallel workers both build their controller
    from the launch (gem5_parallel_runner.controller_for)."""
    from fim.core.gem5_launch import gem5_launch
    base = {"simulator_backend": "gem5", "gem5_binary": str(tmp_path / "gem5.opt"),
            "inject_config": "/x/inject.py", "golden_config": "/x/golden.py"}
    board = gem5_launch({**base, "gem5_platform": "d1"})
    assert GEM5Controller(**board.controller_kwargs()).gem5_platform == "d1"
    se = gem5_launch({**base, "gem5_platform": "se"})
    assert GEM5Controller(**se.controller_kwargs()).gem5_platform == ""


def _golden(tmp_path, stdout, dump, returncode=0, single_run=True, uart="done\n"):
    controller = GEM5Controller(gem5_binary=str(tmp_path / "gem5.opt"),
                                golden_config="/x/fim_golden_d1.py", gem5_platform="d1",
                                extra_args=["--stop-at-fim-exit"] if single_run else [])

    def fake(self, config_script, outdir, extra_args, timeout, volume_mounts=None):
        out = tmp_path / "m5out"
        out.mkdir(parents=True, exist_ok=True)
        (out / "stats.txt").write_text("simInsts 100\n")
        (out / "state_dump.json").write_text(dump if isinstance(dump, str) else json.dumps(dump))
        if uart is not None:  # the D1 script publishes the UART in simout
            (out / "simout").write_text(uart)
        return (SimpleNamespace(returncode=returncode, stdout=stdout,
                                stderr="fim_golden_d1: never reached fim_exit"), False, 0.1)

    with patch.object(GEM5Controller, "_run_subprocess", fake):
        return controller.run_golden("/tmp/elf", max_instructions=100,
                                     output_dir=str(tmp_path))


def test_duplicate_golden_marker_is_never_an_instruction_window(tmp_path):
    text = ('{"fim_init_icount":1,"fim_exit_icount":20,'
            '"fim_exit_icount":1000,"fim_exit_a0":0}')
    with pytest.raises(RuntimeError, match="Single-run golden"):
        _golden(tmp_path, "FIM_EXIT_CAUSE: fim_exit\n", text)


def test_a_failed_single_run_golden_is_refused_although_it_left_stats(tmp_path):
    import pytest
    unset = 2 ** 64 - 1
    bad = [
        ("", 1, {"fim_init_icount": 1, "fim_exit_icount": unset, "fim_exit_a0": None}),
        ("FIM_EXIT_CAUSE: max_ticks\n", 0, {"fim_init_icount": 1, "fim_exit_icount": 90,
                                            "fim_exit_a0": 0}),
        ("FIM_EXIT_CAUSE: fim_exit\n", 0, {"fim_init_icount": 1, "fim_exit_icount": unset,
                                           "fim_exit_a0": 0}),
        ("FIM_EXIT_CAUSE: fim_exit\n", 0, {"fim_init_icount": 1, "fim_exit_icount": 90}),
    ]
    for stdout, rc, dump in bad:
        with pytest.raises(RuntimeError, match="did not reach fim_exit"):
            _golden(tmp_path, stdout, dump, returncode=rc)
    good = _golden(tmp_path, "FIM_EXIT_CAUSE: fim_exit\n",
                   {"fim_init_icount": 1, "fim_exit_icount": 90, "fim_exit_a0": 0})
    assert good.fim_exit_icount == 90


# --- a whole campaign, sequential and with workers (CampaignRunner) ---

def _campaign(tmp_path, monkeypatch, workers, extra=None, gem5_args=("--stop-at-fim-exit",),
              cause="fim_exit", a0=0, report=True, uart="done\n", rc=0, dump=None,
              console="", platform="d1", stderr=""):
    """Set up and run a two-injection D1 campaign; gem5 is replaced by the
    files the scripts write (cause None: no FIM_EXIT_CAUSE line; dump: the
    state dump's fields, else only fim_exit_a0). Returns (rows, the gem5
    argument lists)."""
    import subprocess
    from pathlib import Path
    import yaml
    from fim.campaigns import gem5_parallel_runner
    from fim.scripts.run_campaign import CampaignRunner
    from tests.hardware.fakes import write_elf

    elf = write_elf(str(tmp_path / "bench.elf"))
    for name in ("gem5.opt", "fim_inject_d1.py", "fim_golden_d1.py"):
        (tmp_path / name).touch()
    (tmp_path / "trace.json").write_text(json.dumps(
        {"total_instructions": 1000, "fim_init_icount": 5, "fim_exit_icount": 1000}))
    config = {
        "benchmark": "bench", "seed": 3, "simulator_backend": "gem5", "fault": "cache_l1d",
        "fault_model": "single_bit_flip", "num_injections": 2, "num_workers": workers,
        "timeout": 10, "elf_path": elf, "injection_mode": "timer",
        "output_dir": str(tmp_path / "out"), "golden_dir": str(tmp_path),
        "gem5_binary": str(tmp_path / "gem5.opt"),
        "inject_config": str(tmp_path / "fim_inject_d1.py"),
        "golden_config": str(tmp_path / "fim_golden_d1.py"),
        "gem5_args": list(gem5_args), "gem5_platform": platform, **(extra or {}),
    }
    (tmp_path / "campaign.yaml").write_text(yaml.safe_dump(config))
    monkeypatch.setenv("HFIM_INDEX_URL", "off")
    monkeypatch.setenv("HFIM_HOME", str(tmp_path / "home"))
    campaign = CampaignRunner(str(tmp_path / "campaign.yaml"))._create_campaign()
    launches = []

    def fake(_, *, config_script, outdir, extra_args, timeout, volume_mounts):
        launches.append(list(extra_args))
        out = Path(outdir)
        out.mkdir(parents=True, exist_ok=True)
        args = dict(a.split("=", 1) for a in extra_args if "=" in a)
        if report:
            (out / "injection_report.json").write_text(json.dumps(
                {"fault_mask": args["--fault-mask"], "mask_source": "explicit",
                 "instruction_count": int(args["--inject-at-instr"])}))
        if uart is not None:  # None: the script never published the UART
            (out / "simout").write_text(uart)
        (out / "stats.txt").write_text("simInsts 10\n")
        if "--state-dump" in args:
            Path(args["--state-dump"]).write_text(json.dumps(
                dump if dump is not None else {"fim_exit_a0": a0}))
        stdout = "Exiting @ tick 77 because %s\nFIM_EXIT_CAUSE: %s\n" % (cause, cause) if cause else ""
        return subprocess.CompletedProcess([], rc, console + stdout, stderr), False, 0.1

    # The worker body runs in this process, so the fake applies to it too.
    monkeypatch.setattr(gem5_parallel_runner.GEM5ParallelExecutor, "run",
                        lambda _, specs: [gem5_parallel_runner._run_one(s) for s in specs])
    monkeypatch.setattr(GEM5Controller, "_run_subprocess", fake)
    with patch.object(campaign, "_bind_golden"), \
            patch.object(campaign, "_golden_dir", return_value=str(tmp_path)):
        try:
            campaign.setup()
            campaign.faultlist = campaign.build_faultlist()
            rows = campaign.run()
        finally:
            campaign.teardown()
    return rows, launches


def test_a_reset_campaign_restores_no_checkpoint_with_or_without_workers(tmp_path, monkeypatch):
    import pytest
    for workers in (1, 2):
        run_dir = tmp_path / f"w{workers}"
        run_dir.mkdir()
        old = run_dir / "previous"
        old.mkdir()
        (old / "m5.cpt").write_text("[Globals]\n")
        _, launches = _campaign(run_dir, monkeypatch, workers,
                                extra={"checkpoint_dir": str(old)})
        assert len(launches) == 2
        for args in launches:
            assert "--checkpoint-restore=1" not in args, (workers, args)


def test_a_uart_only_campaign_detects_fim_exit_one(tmp_path, monkeypatch):
    from fim.analysis.classifier import OutcomeClassifier
    for workers in (1, 2):
        run_dir = tmp_path / f"w{workers}"
        run_dir.mkdir()
        rows, _ = _campaign(run_dir, monkeypatch, workers, a0=1)
        OutcomeClassifier(golden_output="done\n").classify_batch(rows)
        assert [r.outcome for r in rows] == ["detected", "detected"], workers


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("cause,cutoff", [
    ("max_insts", True), ("max_ticks", False), ("max_uart_lines", False), ("fim_exit", False),
])
def test_only_the_instruction_stop_marks_the_csv_row(tmp_path, monkeypatch, workers, cause, cutoff):
    rows, _ = _campaign(tmp_path, monkeypatch, workers, extra={"hang_icount_factor": 3.0},
                        cause=cause, console="FIM_TOTAL_INSTRUCTIONS: 3000\n")
    assert len(rows) == 2
    for row in rows:
        assert row.to_dict()["hang_cutoff"] is cutoff
        assert row.timed_out is (cause != "fim_exit")


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("cause,console,cutoff", [
    ("max_insts", "FIM_TOTAL_INSTRUCTIONS: 3000\n", True),
    ("a thread reached the max instruction count", "FIM_TOTAL_INSTRUCTIONS: 3000\n", True),
    ("max_insts", "kestrel: core idle, stopping\nFIM_TOTAL_INSTRUCTIONS: 1874\n", False),
    ("max_insts", "", False),
    ("max_ticks", "FIM_TOTAL_INSTRUCTIONS: 3000\n", False),
    ("fim_exit", "FIM_TOTAL_INSTRUCTIONS: 3000\n", False),
])
def test_a_forks_csv_row_marks_only_a_proven_instruction_stop(
        tmp_path, monkeypatch, workers, cause, console, cutoff):
    rows, launches = _campaign(tmp_path, monkeypatch, workers,
                               extra={"hang_icount_factor": 3.0}, cause=cause,
                               console=console, platform=_FORK_PLATFORM)
    assert len(rows) == 2 and all("--max-insts=3000" in a for a in launches)
    for row in rows:
        assert row.to_dict()["hang_cutoff"] is cutoff
        assert row.timed_out is (cause != "fim_exit")


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("cause,console,cutoff", [
    # A wrapper quotes an earlier record before the run's own stop.
    ("max_ticks", "previous run reported FIM_EXIT_CAUSE: max_insts\n"
     "FIM_TOTAL_INSTRUCTIONS: 3000\n", False),
    ("max_insts", "previous run reported FIM_EXIT_CAUSE: max_ticks\n"
     "FIM_TOTAL_INSTRUCTIONS: 3000\n", True),
    ("max_ticks", "previous run reported FIM_EXIT_CAUSE: a thread reached the max "
     "instruction count\nFIM_TOTAL_INSTRUCTIONS: 3000\n", False),
    # A second cause record makes the stop ambiguous.
    ("max_ticks", "FIM_EXIT_CAUSE: max_insts\nFIM_TOTAL_INSTRUCTIONS: 3000\n", False),
    ("max_insts", "FIM_EXIT_CAUSE: max_insts\nFIM_TOTAL_INSTRUCTIONS: 3000\n", False),
])
def test_a_csv_row_reads_only_the_structured_exit_record(
        tmp_path, monkeypatch, workers, cause, console, cutoff):
    rows, launches = _campaign(tmp_path, monkeypatch, workers,
                               extra={"hang_icount_factor": 3.0}, cause=cause,
                               console=console, platform=_FORK_PLATFORM)
    assert len(rows) == 2 and all("--max-insts=3000" in a for a in launches)
    for row in rows:
        assert row.to_dict()["hang_cutoff"] is cutoff
        assert row.timed_out is True


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("cause,console,dump,outcome,timed_out,cutoff", [
    # A quoted fim_exit before the run's own instruction stop: a timeout.
    ("max_insts", "previous run reported FIM_EXIT_CAUSE: fim_exit\n"
     "FIM_TOTAL_INSTRUCTIONS: 3000\n", {"fim_exit_a0": None}, "timeout", True, True),
    ("a thread reached the max instruction count",
     "previous run reported FIM_EXIT_CAUSE: fim_exit\nFIM_TOTAL_INSTRUCTIONS: 3000\n",
     {"fim_exit_a0": None}, "timeout", True, True),
    ("max_insts", "previous run reported FIM_EXIT_CAUSE: fim_exit\n"
     "FIM_TOTAL_INSTRUCTIONS: 3001\n", {"fim_exit_a0": None}, "timeout", True, False),
    # A quoted stop before the run's own fim_exit(1): the image's verdict.
    ("fim_exit", "previous run reported FIM_EXIT_CAUSE: max_insts\n"
     "FIM_TOTAL_INSTRUCTIONS: 3000\n", {"fim_exit_icount": 900, "fim_exit_a0": 1},
     "detected", False, False),
    ("fim_exit", "previous run reported FIM_EXIT_CAUSE: a thread reached the max "
     "instruction count\n", {"fim_exit_icount": 900, "fim_exit_a0": 1}, "detected", False,
     False),
])
def test_a_quoted_record_leaves_the_csv_and_its_counts(
        tmp_path, monkeypatch, workers, cause, console, dump, outcome, timed_out, cutoff):
    """injections.csv as the campaign runner writes it, and the outcome
    counts a sampling rule reads, follow the run's own record."""
    import csv
    from fim.analysis.classifier import OutcomeClassifier
    from fim.analysis.sampling import outcome_counts
    from fim.scripts.run_campaign import CampaignRunner

    rows, launches = _campaign(tmp_path, monkeypatch, workers,
                               extra={"hang_icount_factor": 3.0}, cause=cause,
                               console=console, dump=dump, platform=_FORK_PLATFORM)
    assert len(rows) == 2 and all("--max-insts=3000" in a for a in launches)
    classifier = OutcomeClassifier(golden_output="done\n")
    classifier.classify_batch(rows)
    runner = CampaignRunner(str(tmp_path / "campaign.yaml"))
    runner.campaign_id, runner.classifier = "quoted", classifier
    runner.output_dir = str(tmp_path / "csv")
    (tmp_path / "csv").mkdir()
    runner._save_results(rows)
    with (tmp_path / "csv" / "injections.csv").open(newline="") as fh:
        written = list(csv.DictReader(fh))
    assert [r["outcome"] for r in written] == [outcome, outcome]
    assert [r["hang_cutoff"] for r in written] == [str(cutoff)] * 2
    assert [r["timed_out"] for r in written] == [str(timed_out)] * 2
    counts, valid, excluded = outcome_counts(r["outcome"] for r in written)
    assert counts[outcome] == 2 and valid == 2 and excluded == 0


@pytest.mark.parametrize("workers", [1, 2])
@pytest.mark.parametrize("cause,rc,stderr,dump,outcome,valid", [
    (None, -6, _HOST_ASSERT + _HOST_BACKTRACE, {
        "cache_fault": {"resident": True, "dirty": True, "line_written": False},
    }, "infrastructure_failure", 0),
    ("fim_exit", 0, "", {"fim_exit_icount": 900, "fim_exit_a0": 0, "cache_fault": {
        "resident": True, "dirty": True, "line_written": False,
    }}, "latent_dirty", 2),
])
def test_host_failure_and_latent_guest_exit_flow_to_sampling_and_csv(
        tmp_path, monkeypatch, workers, cause, rc, stderr, dump, outcome, valid):
    import csv
    from fim.analysis.classifier import OutcomeClassifier
    from fim.analysis.sampling import outcome_counts
    from fim.campaigns.sampling_runner import classify_copy
    from fim.scripts.run_campaign import CampaignRunner

    rows, _ = _campaign(tmp_path, monkeypatch, workers, cause=cause,
                        rc=rc, stderr=stderr, dump=dump, platform=_FORK_PLATFORM)
    runner = CampaignRunner(str(tmp_path / "campaign.yaml"))
    runner.campaign_id = "host-failure"
    runner.classifier = OutcomeClassifier(golden_output="done\n", golden_streams=(b"done\n",))
    sampled = [classify_copy(runner._apply_classification)(row) for row in rows]
    runner._apply_classification(rows)
    runner.output_dir = str(tmp_path / "csv")
    (tmp_path / "csv").mkdir()
    runner._save_results(rows)
    with (tmp_path / "csv" / "injections.csv").open(newline="") as stream:
        written = list(csv.DictReader(stream))
    assert sampled == [r["outcome"] for r in written] == [outcome] * 2
    assert [r["timed_out"] for r in written] == ["False"] * 2
    assert [r["hang_cutoff"] for r in written] == ["False"] * 2
    if not valid:
        assert all(_HOST_ASSERT.strip() in r["error_message"] for r in written)
    _, n, excluded = outcome_counts(sampled)
    assert (n, excluded) == (valid, 2 - valid)


def test_a_max_insts_in_gem5_args_cannot_lift_the_budget(tmp_path, monkeypatch):
    """The config script keeps the last --max-insts; the budget is last."""
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-insts", type=int, default=0)
    for workers in (1, 2):
        run_dir = tmp_path / f"w{workers}"
        run_dir.mkdir()
        _, launches = _campaign(run_dir, monkeypatch, workers,
                                extra={"hang_icount_factor": 3.0},
                                gem5_args=("--stop-at-fim-exit", "--max-insts=0"))
        assert [parser.parse_known_args(a)[0].max_insts for a in launches] == [3000, 3000]


def test_a_budget_the_package_cannot_enforce_is_refused(tmp_path, monkeypatch):
    import pytest
    from fim.campaigns.base_campaign import CampaignSetupError
    from fim.core import gem5_launch as gl
    monkeypatch.setattr(gl, "_enforces_instruction_budget", lambda *args, **kwargs: False)
    with pytest.raises(CampaignSetupError, match="hang_icount_factor"):
        _campaign(tmp_path, monkeypatch, 1, extra={"hang_icount_factor": 3.0})


def test_the_configuration_check_takes_the_factor_on_a_full_system_platform():
    """Before any package is resolved: SE and Ruby refuse the factor, a
    full-system platform takes it unless its pinned package predates the
    budget (the setup check reads an unpinned one)."""
    from fim.core.gem5_simulator import Gem5SimulatorController as C
    assert C.enforces_instruction_budget is False
    assert not C.enforces_instruction_budget_for({})
    assert not C.enforces_instruction_budget_for({"gem5_platform": "se"})
    assert C.enforces_instruction_budget_for({"gem5_platform": "d1"})
    assert C.enforces_instruction_budget_for(
        {"gem5_platform": "d1", "simulator": "hfim-sim-gem5@23.5.0"})
    assert not C.enforces_instruction_budget_for(
        {"gem5_platform": "d1", "simulator": "hfim-sim-gem5@23.2.0"})
    assert C.enforces_instruction_budget_for(
        {"gem5_platform": "d1", "simulator": "hfim-sim-gem5"})


_D1_UART = object()


def _classify(tmp_path, rows, golden_output="done\n", golden_streams=_D1_UART):
    """Classify rows as the runner does, with the campaign's own
    classification settings (crash_patterns included), from the golden as
    run_golden writes it (the text, and the guest's streams when it has
    them). By default the golden is a D1 golden, whose one stream is its
    UART, golden_output; None: a golden written before the streams."""
    from fim.analysis.comparator import write_golden_streams
    from fim.scripts.run_campaign import CampaignRunner
    if golden_streams is _D1_UART:
        golden_streams = (golden_output.encode(),)
    (tmp_path / "expected_output.txt").write_text(golden_output)
    write_golden_streams(tmp_path, golden_streams)
    runner = CampaignRunner(str(tmp_path / "campaign.yaml"))
    runner.run_context.golden_dir = str(tmp_path)
    runner._load_golden_data()
    runner._apply_classification(rows)
    return [r.outcome for r in rows]


# --- round 3 ---

def test_a_crash_pattern_in_a_run_without_a_fault_is_not_a_crash(tmp_path, monkeypatch):
    """No fault was written (no report): the guest's own crash report is
    not the fault's doing, so the row stays out of the sample."""
    pattern = {"crash_patterns": ["fatal: input did not arrive"]}
    for workers in (1, 2):
        run_dir = tmp_path / f"w{workers}"
        run_dir.mkdir()
        rows, _ = _campaign(run_dir, monkeypatch, workers, extra=pattern, cause="max_ticks",
                            report=False, uart="fatal: input did not arrive\n")
        assert _classify(run_dir, rows) == ["infrastructure_failure"] * 2, workers
        # With the fault written, the guest's crash report counts.
        landed = tmp_path / f"landed{workers}"
        landed.mkdir()
        rows, _ = _campaign(landed, monkeypatch, workers, extra=pattern, cause="max_ticks",
                            uart="fatal: input did not arrive\n")
        assert _classify(landed, rows) == ["crash"] * 2, workers


def test_a_silent_image_matches_its_silent_golden(tmp_path, monkeypatch):
    """An image that prints nothing: the golden's output and the run's are
    both the empty UART, never gem5's own lines."""
    for workers in (1, 2):
        run_dir = tmp_path / f"w{workers}"
        run_dir.mkdir()
        rows, _ = _campaign(run_dir, monkeypatch, workers, uart="")
        assert [r.uart_output for r in rows] == ["", ""]
        assert _classify(run_dir, rows, golden_output="") == ["masked"] * 2, workers


def test_a_run_whose_exit_record_was_lost_reads_it_from_the_dump(tmp_path, monkeypatch):
    """gem5 exited 139 and its FIM_EXIT_CAUSE line was lost: the state
    dump, taken at the marker, still says the run reached fim_exit and
    what a0 was there."""
    dump = {"fim_exit_icount": 1000, "fim_exit_a0": 1, "total_committed_insts": 1000}
    for workers in (1, 2):
        run_dir = tmp_path / f"w{workers}"
        run_dir.mkdir()
        rows, _ = _campaign(run_dir, monkeypatch, workers, cause=None, rc=139, dump=dump)
        assert _classify(run_dir, rows) == ["detected"] * 2, workers


def test_a_run_with_no_record_of_its_end_is_not_compared(tmp_path, monkeypatch):
    """No exit cause and no fim_exit in the dump: stats and a report do not
    say the run got to fim_exit, so it is not compared with the golden."""
    unset = (1 << 64) - 1
    dump = {"fim_exit_icount": unset, "fim_exit_a0": None, "total_committed_insts": 900}
    for rc in (0, 139):
        for workers in (1, 2):
            run_dir = tmp_path / f"rc{rc}w{workers}"
            run_dir.mkdir()
            rows, _ = _campaign(run_dir, monkeypatch, workers, cause=None, rc=rc, dump=dump)
            assert _classify(run_dir, rows) == ["infrastructure_failure"] * 2, (rc, workers)


def test_a_crashed_gem5_without_stats_is_not_complete(tmp_path):
    """A report alone (the fault landed) and exit 2 without stats.txt: the
    run did not finish, so its status is not teardown noise (SE route)."""
    out = tmp_path / "injection_0001"
    controller = GEM5Controller(gem5_binary=str(tmp_path / "gem5.opt"),
                                inject_config="/tmp/fim_inject.py",
                                memory_size="256MB", timeout_seconds=60)

    def fake(self, config_script, outdir, extra_args, timeout, volume_mounts=None):
        out.mkdir(parents=True, exist_ok=True)
        (out / "injection_report.json").write_text(json.dumps(
            {"fault_mask": "0x1", "mask_source": "explicit", "instruction_count": 10}))
        return SimpleNamespace(returncode=2, stdout="OK\n", stderr=""), False, 0.1

    spec = FaultSpec(target_type="register", target_name="a0", fault_mask=1,
                     fault_model="bit_flip", instruction_count=10)
    with patch.object(GEM5Controller, "_run_subprocess", fake):
        run = controller.run_injection(benchmark_elf="/tmp/elf", checkpoint_dir="",
                                       fault_spec=spec, output_dir=str(out))
    assert not run.completed
    from fim.analysis.classifier import OutcomeClassifier
    outcome = OutcomeClassifier(golden_output="OK\n").classify(
        run.timed_out, run.crashed, run.output, run.error_message, run.exit_code,
        completed=run.completed)
    assert outcome == Outcome.CRASH


def test_a_budget_that_rounds_to_no_instruction_is_refused(tmp_path, monkeypatch):
    import pytest
    from fim.campaigns.base_campaign import CampaignSetupError
    with pytest.raises(CampaignSetupError, match="hang_icount_factor"):
        _campaign(tmp_path, monkeypatch, 1, extra={"hang_icount_factor": 0.0004})
    # The smallest budget that is one instruction still runs, with it.
    ok = tmp_path / "ok"
    ok.mkdir()
    _, launches = _campaign(ok, monkeypatch, 1, extra={"hang_icount_factor": 0.001})
    assert all("--max-insts=1" in a for a in launches)


def test_a_ruby_run_on_a_platform_takes_no_budget(tmp_path):
    """The Ruby route (its script ignores --max-insts) is decided as the
    launch decides it: the backend, a ruby_ target or a Ruby binary."""
    from fim.core.gem5_launch import gem5_launch
    from fim.core.gem5_simulator import Gem5SimulatorController as C
    d1 = {"gem5_platform": "d1", "simulator": "hfim-sim-gem5@23.5.0"}
    for ruby in ({"simulator_backend": "gem5-ruby"}, {"fault_target": "ruby_mshr"},
                 {"gem5_binary": "/x/build/RISCV_MESI_Two_Level/gem5.opt"}):
        assert not C.enforces_instruction_budget_for({**d1, **ruby}), ruby
    for name in ("fim_inject_ruby.py", "fim_golden.py", "fim_inject_d1.py"):
        (tmp_path / name).touch()
    launch = gem5_launch({"simulator_backend": "gem5-ruby", "fault": "ruby_mshr",
                          "gem5_platform": "d1", "gem5_binary": str(tmp_path / "gem5.opt"),
                          "inject_config": str(tmp_path / "fim_inject_ruby.py"),
                          "golden_config": str(tmp_path / "fim_golden.py")})
    assert launch.is_ruby and not launch.enforces_instruction_budget
    classic = gem5_launch({"fault": "cache_l1d", "gem5_platform": "d1",
                           "gem5_binary": str(tmp_path / "gem5.opt"),
                           "inject_config": str(tmp_path / "fim_inject_d1.py"),
                           "golden_config": str(tmp_path / "fim_golden.py")})
    assert classic.enforces_instruction_budget


def test_a_pin_is_read_by_its_package_name_in_any_spelling():
    from fim.core.gem5_simulator import Gem5SimulatorController as C
    for ref in ("gem5@23.2.0", "HFIM-SIM-GEM5@23.2.0", " hfim-sim-gem5@23.2.0",
                "gem5@23.4.0"):
        assert not C.enforces_instruction_budget_for(
            {"gem5_platform": "d1", "simulator": ref}), ref
    for ref in ("gem5@23.5.0", "Gem5@23.5.0", "gem5"):
        assert C.enforces_instruction_budget_for(
            {"gem5_platform": "d1", "simulator": ref}), ref


# --- round 4 ---

GUEST_OUTPUT = {"option": "--guest-output", "files": ["guest_stdout.txt", "guest_stderr.txt"]}


def _se_campaign(tmp_path, monkeypatch, workers, golden_guest, guest, extra=None,
                 sim="23.5.0", declared=None, golden_stderr=b"", guest_stderr=b"",
                 simout=False, drop=()):
    """A two-injection campaign on gem5 SE, as real gem5 runs it.

    sim "23.5.0": hfim-sim-gem5 23.5.0, which writes the program's stdout
    and stderr to guest_stdout.txt and guest_stderr.txt in the outdir when
    the command line has --guest-output, and into gem5's console otherwise
    (as 23.4.0). sim "23.4.0": the program always writes into the console.
    declared: whether the launch reads the package's guest_output (default:
    on 23.5.0); False models a core that does not, such as hfim 1.18.3.
    simout: a custom script that sets Process(output="simout"). drop: files
    an injection leaves out. Outputs are bytes or text. gem5's console
    always carries its banner, the command line and a host line with the
    fault ("Fault: ..."). Returns (rows, the golden run, the argument lists)."""
    import subprocess
    import time
    from pathlib import Path
    import yaml
    from fim.campaigns import gem5_parallel_runner
    from fim.core import gem5_launch as launch_module
    from fim.scripts.run_campaign import CampaignRunner
    from tests.hardware.fakes import write_elf

    if declared is None:
        declared = sim == "23.5.0"
    if declared:
        monkeypatch.setattr(launch_module, "_guest_output", lambda simulator: {
            "guest_output_option": GUEST_OUTPUT["option"],
            "guest_output_files": tuple(GUEST_OUTPUT["files"])})
    else:
        monkeypatch.setattr(launch_module, "_guest_output", lambda simulator: {})
    as_bytes = lambda v: v if isinstance(v, bytes) else v.encode()
    elf = write_elf(str(tmp_path / "bench.elf"))
    for name in ("gem5.opt", "fim_inject.py", "fim_golden.py"):
        (tmp_path / name).touch()
    (tmp_path / "trace.json").write_text(json.dumps(
        {"total_instructions": 1000, "fim_init_icount": 5, "fim_exit_icount": 1000}))
    config = {
        "benchmark": "bench", "seed": 3, "simulator_backend": "gem5", "fault": "register",
        "target_registers": ["x5"], "fault_model": "single_bit_flip", "num_injections": 2,
        "num_workers": workers, "timeout": 10, "elf_path": elf, "injection_mode": "timer",
        "output_dir": str(tmp_path / "out"), "golden_dir": str(tmp_path),
        "gem5_binary": str(tmp_path / "gem5.opt"),
        "inject_config": str(tmp_path / "fim_inject.py"),
        "golden_config": str(tmp_path / "fim_golden.py"), **(extra or {}),
    }
    (tmp_path / "campaign.yaml").write_text(yaml.safe_dump(config))
    monkeypatch.setenv("HFIM_INDEX_URL", "off")
    monkeypatch.setenv("HFIM_HOME", str(tmp_path / "home"))
    campaign = CampaignRunner(str(tmp_path / "campaign.yaml"))._create_campaign()
    launches = []

    def fake(_, *, config_script, outdir, extra_args, timeout, volume_mounts):
        launches.append(list(extra_args))
        out = Path(outdir)
        out.mkdir(parents=True, exist_ok=True)
        args = dict(a.split("=", 1) for a in extra_args if "=" in a)
        injecting = "--injection-report" in args
        stdout_bytes = as_bytes(guest if injecting else golden_guest)
        stderr_bytes = as_bytes(guest_stderr if injecting else golden_stderr)
        if injecting:
            Path(args["--injection-report"]).write_text(json.dumps(
                {"fault_mask": args["--fault-mask"], "mask_source": "explicit",
                 "instruction_count": int(args["--inject-at-instr"])}))
        (out / "stats.txt").write_text("simInsts 20\n")
        program = ""
        if sim == "23.5.0" and "--guest-output" in extra_args:
            files = {"guest_stdout.txt": stdout_bytes, "guest_stderr.txt": stderr_bytes}
            for name, data in files.items():
                if not (injecting and name in drop):
                    (out / name).write_bytes(data)
        elif simout:
            (out / "simout").write_bytes(stdout_bytes)
        else:
            program = (stdout_bytes + stderr_bytes).decode(errors="replace")
        stdout = ("gem5 started %f\ncommand line: gem5.opt %s %s\n\n"
                  "Fault: register x5 mask=0x1 at_instr=3\n%s"
                  "Exiting @ tick 77 because exiting with last active thread context\n"
                  % (time.time(), config_script, " ".join(extra_args), program))
        return subprocess.CompletedProcess([], 0, stdout, ""), False, 0.1

    monkeypatch.setattr(gem5_parallel_runner.GEM5ParallelExecutor, "run",
                        lambda _, specs: [gem5_parallel_runner._run_one(s) for s in specs])
    monkeypatch.setattr(GEM5Controller, "_run_subprocess", fake)
    with patch.object(campaign, "_bind_golden"), \
            patch.object(campaign, "_golden_dir", return_value=str(tmp_path)):
        try:
            campaign.setup()
            golden = campaign._sim_controller.gem5.run_golden(
                elf, 0, str(tmp_path / "control"), checkpoint_at_end=False)
            campaign.faultlist = campaign.build_faultlist()
            rows = campaign.run()
        finally:
            campaign.teardown()
    return rows, golden, launches


def _se(tmp_path, monkeypatch, name, *args, **kwargs):
    """_se_campaign in its own directory, classified as the runner does
    from the golden as run_golden writes it."""
    run_dir = tmp_path / name
    run_dir.mkdir()
    rows, golden, launches = _se_campaign(run_dir, monkeypatch, *args, **kwargs)
    return _classify(run_dir, rows, golden.output, golden.output_streams), rows, golden, launches


MARKERS = [({"detection_string": "DMR MISMATCH"}, "answer=43\nDMR MISMATCH\n", "detected"),
           ({"crash_patterns": ["GUEST FATAL ERROR"]}, "GUEST FATAL ERROR\n", "crash")]


def test_se_guest_markers_are_read_on_either_package(tmp_path, monkeypatch):
    """detection_string and crash_patterns read the program's output: its
    own file on 23.5.0, gem5's console on an older package."""
    for sim in ("23.5.0", "23.4.0"):
        for extra, guest, expected in MARKERS:
            for workers in (1, 2):
                outcomes, *_ = _se(tmp_path, monkeypatch, f"{sim}{expected}{workers}", workers,
                                   "answer=42\n", guest, extra=extra, sim=sim)
                assert outcomes == [expected] * 2, (sim, extra, workers)


def test_an_se_run_is_compared_by_the_programs_own_output(tmp_path, monkeypatch):
    """hfim-sim-gem5 23.5.0 asked for the program's files: the golden and
    every injection read them, without gem5's banner: equal is masked,
    changed sdc."""
    for guest, expected in (("answer=42\n", "masked"), ("answer=43\n", "sdc")):
        for workers in (1, 2):
            outcomes, rows, golden, launches = _se(
                tmp_path, monkeypatch, f"{expected}{workers}", workers, "answer=42\n", guest)
            assert all("--guest-output" in args for args in launches)
            assert golden.output == "answer=42\n" and golden.output_comparable
            assert golden.output_streams == (b"answer=42\n", b"")
            assert [r.uart_output for r in rows] == [guest] * 2
            assert outcomes == [expected] * 2, (guest, workers)


def test_the_comparison_reads_each_streams_bytes(tmp_path, monkeypatch):
    """The program's bytes are compared, through the golden's files and
    their reload, stream by stream: a carriage return, a byte that does not
    decode and text moved from stdout to stderr are differences, in strict
    mode and in the default one."""
    cases = [
        ("crlf", b"row 1\r\nsum=42\n", b"", b"row 1\nsum=42\n", b""),
        ("binary", b"checksum=\x80\n", b"", b"checksum=\x81\n", b""),
        ("moved", b"answer=42\n", b"", b"", b"answer=42\n"),
    ]
    for strict in (True, False):
        extra = {"comparison_mode": "strict"} if strict else {}
        for name, gout, gerr, out, err in cases:
            for workers in (1, 2):
                outcomes, *_ = _se(tmp_path, monkeypatch, f"{name}{strict}{workers}", workers,
                                   gout, out, extra=extra, golden_stderr=gerr, guest_stderr=err)
                assert outcomes == ["sdc"] * 2, (name, strict, workers)
                same, *_ = _se(tmp_path, monkeypatch, f"same{name}{strict}{workers}", workers,
                               gout, gout, extra=extra, golden_stderr=gerr, guest_stderr=gerr)
                assert same == ["masked"] * 2, (name, strict, workers)


def test_an_older_se_package_compares_gem5s_console_as_main_did(tmp_path, monkeypatch):
    """A package before 23.5.0 writes the program's output into gem5's
    console: the console, banner included, is the output of the golden and
    of every run, compared as main compares it. The banner's start time
    differs run to run, so equal program output still reads sdc there."""
    for guest in ("answer=42\n", "answer=43\n"):
        for workers in (1, 2):
            outcomes, rows, golden, launches = _se(
                tmp_path, monkeypatch, f"{guest.strip()[-2:]}w{workers}", workers,
                "answer=42\n", guest, sim="23.4.0")
            assert not any("--guest-output" in args for args in launches)
            assert golden.output.startswith("gem5 started") and golden.output_comparable is None
            assert all(r.output_comparable is None and guest in r.uart_output for r in rows)
            assert outcomes == ["sdc"] * 2, (guest, workers)


def test_a_core_that_does_not_ask_gets_23_4_0s_output_from_23_5_0(tmp_path, monkeypatch):
    """A core that does not read guest_output (hfim 1.18.3) never passes
    --guest-output, so 23.5.0 writes the program into gem5's console as
    23.4.0 does: the same outcomes, markers included."""
    for extra, guest, expected in MARKERS + [({}, "answer=42\n", "sdc")]:
        for workers in (1, 2):
            outcomes = {}
            for sim in ("23.5.0", "23.4.0"):
                outcomes[sim], _, _, launches = _se(
                    tmp_path, monkeypatch, f"{sim}{expected}{workers}", workers,
                    "answer=42\n", guest, extra=extra, sim=sim, declared=False)
                assert not any("--guest-output" in args for args in launches)
            assert outcomes["23.5.0"] == outcomes["23.4.0"] == [expected] * 2, (extra, workers)


def test_an_undeclared_se_run_reads_a_published_simout_first(tmp_path, monkeypatch):
    """A custom SE script that sets Process(output="simout") (no package
    declaration): the golden and every injection read simout, as main did,
    and gem5's console only when there is none."""
    for extra, guest, expected in MARKERS + [({}, "answer=42\n", "masked"),
                                             ({}, "answer=43\n", "sdc")]:
        for workers in (1, 2):
            outcomes, rows, golden, _ = _se(
                tmp_path, monkeypatch, f"{expected}{guest.strip()[-2:]}{workers}", workers,
                "answer=42\n", guest, extra=extra, sim="23.4.0", simout=True)
            assert golden.output == "answer=42\n"
            assert [r.uart_output for r in rows] == [guest] * 2
            assert outcomes == [expected] * 2, (extra, guest, workers)


def test_host_text_never_stands_in_for_a_missing_guest_output(tmp_path, monkeypatch):
    """A declared SE run without guest_stdout.txt, and a D1 run whose
    script failed before it published simout: gem5's console carries the
    host's fault line and the benchmark's file name, but the guest's
    markers are never read there. Without a0, a limit, a crash or the
    observables the row is not judged."""
    for extra in ({"detection_string": "Fault:"}, {"crash_patterns": ["Fault:"]}):
        for workers in (1, 2):
            outcomes, rows, *_ = _se(tmp_path, monkeypatch, f"se{workers}{list(extra)[0]}",
                                     workers, "answer=42\n", "answer=42\n", extra=extra,
                                     drop=("guest_stdout.txt",))
            assert [r.uart_output for r in rows] == ["", ""]
            assert outcomes == ["infrastructure_failure"] * 2, (extra, workers)
    dump = {"fim_exit_icount": 1000, "fim_exit_a0": 0, "total_committed_insts": 1000}
    for extra in ({"detection_string": "DMR"}, {"crash_patterns": ["bench_DMR"]}):
        for workers in (1, 2):
            run_dir = tmp_path / f"d1{workers}{list(extra)[0]}"
            run_dir.mkdir()
            rows, _ = _campaign(run_dir, monkeypatch, workers, extra=extra, cause=None, rc=1,
                                dump=dump, uart=None,
                                console="FIM Injection Run: bench_DMR.elf\nFault: l1d\n")
            assert _classify(run_dir, rows) == ["infrastructure_failure"] * 2, (extra, workers)


def _declared_controller(tmp_path, **kwargs):
    return GEM5Controller(gem5_binary=str(tmp_path / "gem5.opt"),
                          inject_config="/tmp/fim_inject.py",
                          golden_config="/tmp/fim_golden.py",
                          guest_output_option=GUEST_OUTPUT["option"],
                          guest_output_files=GUEST_OUTPUT["files"],
                          memory_size="256MB", timeout_seconds=60, **kwargs)


def test_a_declared_guest_output_the_run_left_out_is_not_compared(tmp_path):
    """The package declares the program's files (guest_output) and the run
    has none: nothing to compare, the row is not judged; a golden without
    them is refused."""
    import pytest
    from fim.analysis.classifier import OutcomeClassifier
    controller = _declared_controller(tmp_path)

    def fake(self, config_script, outdir, extra_args, timeout, volume_mounts=None):
        from pathlib import Path
        Path(outdir).mkdir(parents=True, exist_ok=True)
        (Path(outdir) / "stats.txt").write_text("simInsts 20\n")
        if any(a.startswith("--fault-mask") for a in extra_args):
            (Path(outdir) / "injection_report.json").write_text(json.dumps(
                {"fault_mask": "0x1", "mask_source": "explicit", "instruction_count": 10}))
        return SimpleNamespace(returncode=0, stdout="answer=42\n", stderr=""), False, 0.1

    spec = FaultSpec(target_type="register", target_name="x5", fault_mask=1,
                     fault_model="bit_flip", instruction_count=10)
    with patch.object(GEM5Controller, "_run_subprocess", fake):
        with pytest.raises(RuntimeError, match="guest_stdout.txt"):
            controller.run_golden("/tmp/elf", 0, str(tmp_path / "golden"),
                                  checkpoint_at_end=False)
        run = controller.run_injection(benchmark_elf="/tmp/elf", checkpoint_dir="",
                                       fault_spec=spec,
                                       output_dir=str(tmp_path / "injection_0001"))
    assert run.output_comparable is False and run.output == ""
    outcome = OutcomeClassifier(golden_output="answer=42\n").classify(
        run.timed_out, run.crashed, run.output, run.error_message, run.exit_code,
        completed=run.completed, output_comparable=run.output_comparable)
    assert outcome == Outcome.INFRASTRUCTURE_FAILURE


def test_the_launch_takes_the_packages_guest_output():
    import pytest
    from fim.core.gem5_launch import _guest_output
    assert _guest_output(None) == {}
    assert _guest_output(SimpleNamespace(raw={})) == {}
    assert _guest_output(SimpleNamespace(raw={"guest_output": dict(GUEST_OUTPUT)})) == {
        "guest_output_option": "--guest-output",
        "guest_output_files": ("guest_stdout.txt", "guest_stderr.txt")}
    for bad in ("guest_stdout.txt", ["guest_stdout.txt"], 1, {"guest_stdout.txt": 1},
                {"option": "--guest-output"}, {"files": ["a"]},
                {"option": "guest-output", "files": ["a"]},
                {"option": "--guest-output", "files": "a"},
                {"option": "--guest-output", "files": [1]},
                {"option": "--guest-output", "files": []},
                None, "", 0, [], {"option": "--", "files": ["a"]},
                {"option": "--guest-output", "files": {}},
                {"option": "--guest-output", "files": ["a", "a"]},
                {"option": "--guest-output", "files": ["."]},
                {"option": "--guest-output", "files": [".."]},
                {"option": "--guest-output", "files": ["sub/a"]},
                {"option": "--guest-output", "files": ["out\0put"]}):
        with pytest.raises(ValueError, match="guest_output"):
            _guest_output(SimpleNamespace(name="x", raw={"guest_output": bad}))


def test_the_option_reaches_only_a_package_that_declares_it(tmp_path):
    """The golden and the injection of a declared SE launch pass the
    package's option; a launch without the declaration, or a full-system
    one, pass none."""
    seen = []

    def fake(self, config_script, outdir, extra_args, timeout, volume_mounts=None):
        seen.append("--guest-output" in extra_args)
        return SimpleNamespace(returncode=1, stdout="", stderr=""), False, 0.1

    spec = FaultSpec(target_type="register", target_name="x5", fault_mask=1,
                     fault_model="bit_flip", instruction_count=10)
    for controller in (_declared_controller(tmp_path),
                       GEM5Controller(gem5_binary=str(tmp_path / "gem5.opt"),
                                      inject_config="/tmp/fim_inject.py",
                                      golden_config="/tmp/fim_golden.py"),
                       _declared_controller(tmp_path, gem5_platform="d1")):
        with patch.object(GEM5Controller, "_run_subprocess", fake):
            try:
                controller.run_golden("/tmp/elf", 0, str(tmp_path / "g"), checkpoint_at_end=False)
            except RuntimeError:
                pass
            controller.run_injection(benchmark_elf="/tmp/elf", checkpoint_dir="",
                                     fault_spec=spec, output_dir=str(tmp_path / "i"))
    assert seen == [True, True, False, False, False, False]


def test_a_simulator_abort_is_read_from_gem5s_console(tmp_path):
    """An SE run with observable outputs whose gem5 aborted after the fault
    (no state dump): the abort is on gem5's console, not in the program's
    output, and it is a crash."""
    controller = _declared_controller(tmp_path)
    out = tmp_path / "injection_0001"

    def fake(self, config_script, outdir, extra_args, timeout, volume_mounts=None):
        out.mkdir(parents=True, exist_ok=True)
        (out / "stats.txt").write_text("simInsts 20\n")
        (out / "guest_stdout.txt").write_text("answer=42\n")
        (out / "guest_stderr.txt").write_text("")
        (out / "injection_report.json").write_text(json.dumps(
            {"fault_mask": "0x1", "mask_source": "explicit", "instruction_count": 10}))
        return SimpleNamespace(returncode=-6, stdout="", stderr=(
            "gem5.opt: src/cpu/o3/commit.cc:1100: Assertion `x' failed.\n"
            "Program aborted at tick 1000\n")), False, 0.1

    spec = FaultSpec(target_type="register", target_name="x5", fault_mask=1,
                     fault_model="bit_flip", instruction_count=10)
    with patch.object(GEM5Controller, "_run_subprocess", fake):
        run = controller.run_injection(benchmark_elf="/tmp/elf", checkpoint_dir="",
                                       fault_spec=spec, output_dir=str(out), state_dump=True)
    assert run.output == "answer=42\n" and run.simulator_abort
    from fim.analysis.classifier import OutcomeClassifier
    outcome = OutcomeClassifier(golden_output="", state_comparator=object()).classify(
        run.timed_out, run.crashed, run.output, run.error_message, run.exit_code,
        observed_state=None, completed=run.completed, simulator_abort=run.simulator_abort)
    assert outcome == Outcome.CRASH


def test_a_d1_run_whose_uart_was_not_published_is_not_compared(tmp_path, monkeypatch):
    """The D1 script failed after the exit dump, before it published the
    UART in simout: the dump still says how the run ended, but there is no
    output to compare, so the row is not compared (never an empty output)."""
    dump = {"fim_exit_icount": 1000, "fim_exit_a0": 0, "total_committed_insts": 1000}
    for golden in ("done\n", ""):
        for workers in (1, 2):
            run_dir = tmp_path / f"g{len(golden)}w{workers}"
            run_dir.mkdir()
            rows, _ = _campaign(run_dir, monkeypatch, workers, cause=None, rc=1, dump=dump,
                                uart=None)
            assert _classify(run_dir, rows, golden_output=golden) == \
                ["infrastructure_failure"] * 2, (golden, workers)
    # An exit code the dump proves needs no output: fim_exit(1) is detected.
    proven = tmp_path / "proven"
    proven.mkdir()
    rows, _ = _campaign(proven, monkeypatch, 1, cause=None, rc=1, uart=None,
                        dump={**dump, "fim_exit_a0": 1})
    assert _classify(proven, rows) == ["detected"] * 2


def test_a_d1_golden_that_published_no_uart_is_refused(tmp_path):
    import pytest
    with pytest.raises(RuntimeError, match="simout"):
        _golden(tmp_path, "FIM_EXIT_CAUSE: fim_exit\n",
                {"fim_init_icount": 1, "fim_exit_icount": 90, "fim_exit_a0": 0}, uart=None)
    silent = _golden(tmp_path, "FIM_EXIT_CAUSE: fim_exit\n",
                     {"fim_init_icount": 1, "fim_exit_icount": 90, "fim_exit_a0": 0}, uart="")
    assert silent.output == "" and silent.output_comparable


def test_an_explicit_ruby_script_takes_no_budget_whatever_the_binary(tmp_path, monkeypatch):
    """fim_inject_ruby.py ignores --max-insts. Named as the inject_config
    with a binary of any name, the launch is Ruby and the factor refused,
    before and at setup."""
    import pytest
    from fim.campaigns.base_campaign import CampaignSetupError
    from fim.core.gem5_launch import gem5_launch
    from fim.core.gem5_simulator import Gem5SimulatorController as C
    from fim.utils.config import ConfigValidationError
    ruby = str(tmp_path / "fim_inject_ruby.py")
    for name in ("fim_inject_ruby.py", "fim_golden.py", "gem5.opt"):
        (tmp_path / name).touch()
    config = {"gem5_platform": "d1", "gem5_binary": str(tmp_path / "gem5.opt"),
              "inject_config": ruby, "golden_config": str(tmp_path / "fim_golden.py")}
    assert not C.enforces_instruction_budget_for(config)
    launch = gem5_launch({**config, "fault": "register"})
    assert launch.is_ruby and not launch.enforces_instruction_budget
    with pytest.raises((CampaignSetupError, ConfigValidationError), match="hang_icount_factor"):
        _campaign(tmp_path, monkeypatch, 1,
                  extra={"inject_config": ruby, "hang_icount_factor": 0.5})


def test_a0_is_never_a_boolean_outside_a_single_run(tmp_path):
    run = _run(tmp_path, "FIM_EXIT_CAUSE: fim_exit\n", dump={"fim_exit_a0": True},
               single_run=False)
    assert run.exit_code == 0


def test_a_single_run_that_ended_at_none_of_its_ends_is_not_compared(tmp_path):
    """No FIM_EXIT_CAUSE line and no fim_exit in the dump, and gem5 ended
    the run for a reason of its own (its simulate() limit, the guest's last
    thread): nothing says what the image computed, so the run is neither
    compared nor a crash."""
    from fim.analysis.classifier import OutcomeClassifier
    unset = (1 << 64) - 1
    for line in ("Exiting @ tick 100 because simulate() limit reached\n",
                 "Exiting @ tick 100 because exiting with last active thread context\n"):
        run = _run(tmp_path, line, dump={"fim_exit_icount": unset, "fim_exit_a0": None},
                   uart="done\n")
        assert not run.completed and not run.crashed and not run.timed_out
        outcome = OutcomeClassifier(golden_output="done\n").classify(
            run.timed_out, run.crashed, run.output, run.error_message, run.exit_code,
            completed=run.completed, output_comparable=run.output_comparable)
        assert outcome == Outcome.INFRASTRUCTURE_FAILURE, line


# --- round 7 ---

def test_a_golden_without_the_guest_streams_decides_no_row(tmp_path, monkeypatch):
    """A golden measured before the guest's streams were recorded (hfim
    1.18.3 on 23.5.0: empty text, no expected_output_streams.json) is not
    compared with a run that has them: the row is not judged, with the
    reason, whether the output was kept or lost. A D1 golden without its
    UART bytes the same."""
    for strict in (True, False):
        extra = {"comparison_mode": "strict"} if strict else {}
        for guest in ("answer=42\n", ""):
            for workers in (1, 2):
                run_dir = tmp_path / f"se{strict}{bool(guest)}{workers}"
                run_dir.mkdir()
                rows, *_ = _se_campaign(run_dir, monkeypatch, workers, "answer=42\n", guest,
                                        extra=extra)
                assert _classify(run_dir, rows, golden_output="", golden_streams=None) == \
                    ["infrastructure_failure"] * 2, (strict, guest, workers)
                assert all("measure the golden again" in r.error_message for r in rows)
    dump = {"fim_exit_icount": 1000, "fim_exit_a0": 0, "total_committed_insts": 1000}
    for workers in (1, 2):
        run_dir = tmp_path / f"d1{workers}"
        run_dir.mkdir()
        rows, _ = _campaign(run_dir, monkeypatch, workers, cause=None, dump=dump,
                            uart="row 1\r\nsum=42\n")
        assert _classify(run_dir, rows, golden_output="row 1\r\nsum=42\n") == \
            ["masked"] * 2, workers
        assert _classify(run_dir, rows, golden_output="row 1\r\nsum=42\n",
                         golden_streams=None) == ["infrastructure_failure"] * 2, workers


def test_a_marker_is_read_within_one_stream(tmp_path, monkeypatch):
    """The program wrote "MISMATCH\\n" to stderr, then "DMR " to stdout, in
    the golden and in every injection: no stream holds "DMR MISMATCH", so
    neither marker matches and the equal output is masked. The same marker
    whole on stderr is the guest's own report."""
    for marker in ("detection_string", "crash_patterns"):
        extra = {marker: "DMR MISMATCH" if marker == "detection_string" else ["DMR MISMATCH"]}
        whole = "detected" if marker == "detection_string" else "crash"
        for workers in (1, 2):
            split, *_ = _se(tmp_path, monkeypatch, f"split{marker}{workers}", workers,
                            "DMR ", "DMR ", extra=extra, golden_stderr="MISMATCH\n",
                            guest_stderr="MISMATCH\n")
            assert split == ["masked"] * 2, (marker, workers)
            own, *_ = _se(tmp_path, monkeypatch, f"own{marker}{workers}", workers,
                          "answer=42\n", "answer=42\n", extra=extra,
                          guest_stderr="DMR MISMATCH\n")
            assert own == [whole] * 2, (marker, workers)


# --- round 8 ---

def test_a_line_marker_matches_a_crlf_uart_line(tmp_path, monkeypatch):
    """A YAML literal block keeps its last LF: detection_string
    "DMR MISMATCH\\n" and crash pattern "BAD STATE\\n" match the D1 UART
    lines "DMR MISMATCH\\r\\n" and "BAD STATE\\r\\n", as on main, which read
    simout as text. A CRLF marker matches as written. The run's sum line
    changed too, so without the marker it is sdc. A fresh golden of the
    same image (CRLF lines)."""
    golden = "check OK\r\nsum=42\r\n"
    cases = [
        ({"detection_string": "DMR MISMATCH\n"}, "DMR MISMATCH\r\nsum=43\r\n", "detected"),
        ({"detection_string": "DMR MISMATCH\r\n"}, "DMR MISMATCH\r\nsum=43\r\n", "detected"),
        ({"crash_patterns": ["BAD STATE\n"]}, "BAD STATE\r\nsum=43\r\n", "crash"),
        ({"crash_patterns": ["BAD STATE\r\n"]}, "BAD STATE\r\nsum=43\r\n", "crash"),
        ({}, "DMR MISMATCH\r\nsum=43\r\n", "sdc"),
    ]
    dump = {"fim_exit_icount": 1000, "fim_exit_a0": 0, "total_committed_insts": 1000}
    for i, (extra, uart, expected) in enumerate(cases):
        for workers in (1, 2):
            run_dir = tmp_path / f"c{i}w{workers}"
            run_dir.mkdir()
            rows, _ = _campaign(run_dir, monkeypatch, workers, extra=extra, dump=dump, uart=uart)
            assert _classify(run_dir, rows, golden_output=golden) == [expected] * 2, \
                (extra, workers)


def test_a_line_marker_never_spans_two_streams(tmp_path, monkeypatch):
    """The program wrote "MISMATCH\\r\\n" to stderr, then "DMR " to stdout:
    the LF reading of each stream still holds no "DMR MISMATCH\\n"."""
    for marker in ("detection_string", "crash_patterns"):
        extra = {marker: "DMR MISMATCH\n" if marker == "detection_string" else ["DMR MISMATCH\n"]}
        for workers in (1, 2):
            split, *_ = _se(tmp_path, monkeypatch, f"crsplit{marker}{workers}", workers,
                            "DMR ", "DMR ", extra=extra, golden_stderr="MISMATCH\r\n",
                            guest_stderr="MISMATCH\r\n")
            assert split == ["masked"] * 2, (marker, workers)


def test_the_golden_text_and_its_streams_go_together():
    """golden_streams are the bytes of golden_output: given without it, the
    classifier refuses them. A classify_batch override of the golden's text
    replaces its streams too (none given: a golden of text only, which a
    run with streams is not compared with), and both come back after."""
    import pytest
    from fim.analysis.classifier import ClassifierError, OutcomeClassifier
    from fim.campaigns.base_campaign import InjectionResult
    with pytest.raises(ClassifierError, match="golden_output"):
        OutcomeClassifier(detection_string="ERR", golden_streams=(b"ok",))

    def row():
        r = InjectionResult(1, 3, "register", "x5", 0, 1, 0)
        r.uart_output, r.output_streams, r.completed = "ok", (b"ok",), True
        return r

    clf = OutcomeClassifier(golden_output="ok", golden_streams=(b"ok",))
    assert clf.classify_batch([row()])[0].outcome == "masked"
    assert clf.classify_batch([row()], golden_output="changed")[0].outcome == \
        "infrastructure_failure"
    assert clf.classify_batch([row()], golden_output="changed",
                              golden_streams=(b"changed",))[0].outcome == "sdc"
    assert (clf.golden_output, clf.golden_streams) == ("ok", (b"ok",))
    with pytest.raises(ClassifierError, match="golden_output"):
        clf.classify_batch([row()], golden_streams=(b"changed",))
