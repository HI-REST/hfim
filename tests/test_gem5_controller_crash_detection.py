# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""GEM5Controller._is_crash classification tests.

Documents the rule for distinguishing "real crash" from "gem5 v23 SE-mode
teardown noise" - the Py_FinalizeEx atexit segfault that fires after
stats.txt has already been dumped and "Exiting @ tick" has been printed.
"""

from fim.core.gem5_controller import GEM5Controller


def test_panic_in_exit_cause_is_a_crash():
    """gem5 panic message → crash regardless of exit code or completion."""
    assert GEM5Controller._is_crash(
        exit_cause="panic: Page table fault when accessing virtual address 0x1",
        exit_code=1,
        completed=False,
    )


def test_page_table_fault_alone_is_a_crash():
    """SDC-induced panic from injected fault is still a crash outcome."""
    assert GEM5Controller._is_crash(
        exit_cause="Page table fault when accessing virtual address 0x1",
        exit_code=1,
        completed=False,
    )


def test_completed_run_with_nonzero_exit_is_NOT_a_crash():
    """gem5 v23 SE-mode teardown segfault - simulation finished, then crashed
    in Py_FinalizeEx. We have stats.txt + 'Exiting @ tick' line. NOT a crash."""
    assert not GEM5Controller._is_crash(
        exit_cause="exiting with last active thread context",
        exit_code=-11,  # SIGSEGV from teardown
        completed=True,
    )


def test_nonzero_exit_without_completion_is_a_crash():
    """No stats, no 'Exiting' line, non-zero exit → genuine crash."""
    assert GEM5Controller._is_crash(
        exit_cause="unknown",
        exit_code=139,
        completed=False,
    )


def test_clean_normal_exit_is_not_a_crash():
    assert not GEM5Controller._is_crash(
        exit_cause="exiting with last active thread context",
        exit_code=0,
        completed=True,
    )


def test_timeout_is_not_a_crash():
    """Timeout (exit_code=None) is reported separately, not as crash."""
    assert not GEM5Controller._is_crash(
        exit_cause="unknown",
        exit_code=None,
        completed=False,
    )
