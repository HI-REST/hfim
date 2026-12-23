# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""timeout: auto on RTL covers the cycle budget (AUDIT 4).

auto was max(30 s, 1.5 x the golden's wall time) on every backend, and an
RTL run that hangs goes on to its budget, hang_icount_factor (10) x the
golden's cycles: on openC906 mmult (golden about 7 s) a hang takes 45 to
150 s, so every one ended as infrastructure_failure, out of the rates. On
RTL auto is now timeout_factor x hang factor x a margin for a loaded host x
the golden; QEMU, gem5, OVP and the boards keep 1.5 x the golden. A row the
cap still stops says to raise timeout, and results.txt counts such rows.
"""
import pytest

from fim.analysis import rtl_report
from fim.core import rtl_protocol
from fim.core.clock_view import injection_clock
from fim.core.rtl_simulator import RTLSimulatorController, WALL_CAP_HINT


def test_auto_on_rtl_covers_the_cycle_budget_with_a_margin():
    clock = injection_clock({"simulator_backend": "rtl", "timeout": "auto"})
    assert clock.auto_budget == 10.0 * RTLSimulatorController.auto_timeout_load_margin == 20.0
    # openC906 mmult: golden 7.3 s -> 1.5 x 10 x 2 x 7.3 = 219 s (was 30 s).
    assert clock.auto_timeout(7.3) == (219.0, True)
    # A stated hang factor scales it; the floor still holds.
    assert injection_clock({"simulator_backend": "rtl", "timeout": "auto",
                            "hang_icount_factor": 3}).auto_timeout(7.3) == (66.0, True)
    assert clock.auto_timeout(0.01) == (30.0, True)
    assert clock.auto_timeout(None) == (30.0, False)


@pytest.mark.parametrize("backend", [None, "qemu", "gem5", "ovp", "hardware"])
def test_auto_elsewhere_is_unchanged(backend):
    config = {"timeout": "auto"}
    if backend:
        config["simulator_backend"] = backend
    clock = injection_clock(config)
    assert clock.auto_budget is None
    assert clock.auto_timeout(7.3) == (30.0, True)
    assert clock.auto_timeout(100.0) == (150.0, True)


def test_a_row_the_cap_stops_says_to_raise_timeout(tmp_path):
    ctl = object.__new__(RTLSimulatorController)
    err = rtl_protocol.TestbenchError(f"{rtl_protocol.WALL_TIMEOUT} after 30s (testbench removed)")
    run = ctl._verdict_evidence(err, {"cycle": 5}, 30.2)
    assert run.error_message.startswith("infrastructure failure: RTL testbench: wall-clock timeout")
    assert run.error_message.endswith(WALL_CAP_HINT) and "raise timeout" in WALL_CAP_HINT
    other = ctl._verdict_evidence(rtl_protocol.TestbenchError("the testbench printed no result "
                                                              "line"), {"cycle": 5}, 1.0)
    assert WALL_CAP_HINT not in other.error_message


def test_results_txt_says_the_capped_rows_may_be_hangs(tmp_path):
    capped = (f"infrastructure failure: RTL testbench: {rtl_protocol.WALL_TIMEOUT} after 30s "
              f"(testbench removed); {WALL_CAP_HINT}")
    rows = ([{"injection_id": 1, "outcome": "infrastructure_failure", "error_message": capped},
             {"injection_id": 2, "outcome": "infrastructure_failure",
              "error_message": "infrastructure failure: RTL testbench: exited with 139"}]
            + [{"injection_id": i, "outcome": "masked"} for i in range(3, 6)])
    text = rtl_report.section(str(tmp_path), rows)
    assert ("1 row stopped by the wall-clock cap (timeout) before the cycle budget: "
            "infrastructure_failure, left out of the rates above, and each may be a hang") in text
    assert text.rstrip().endswith("num_injections is the sample.")
    assert "injection 1\n" in text
    only = rtl_report.section(str(tmp_path), rows[:1])
    assert "every row is infrastructure_failure; 1 of them stopped by the wall-clock cap" in only
    assert "wall-clock" not in rtl_report.section(str(tmp_path), rows[1:])
