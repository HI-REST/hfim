# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The injection clock is absolute, single-shot, and cross-checked against
the report.

With warmup_instructions=N the retired-instruction counter must not reset
after warmup, or every injection lands N instructions later than
injections.csv says (on a short benchmark it never lands while the rows
read "masked"). A failed attempt (no valid block, no holder, empty slot)
must not be retried on later instructions, or the fault lands at a later
instant than documented.
"""

from __future__ import annotations

import pytest

from fim.core.simulator_manifest import find_package_source

PKG = find_package_source()
needs_pkg = pytest.mark.skipif(
    PKG is None,
    reason="hfim-sim-gem5 source not available: clone it next to core or set HFIM_SIM_GEM5",
)
CC = (
    PKG / "integration" / "simobjects-fim" / "fim" / "fim_controller.cc"
    if PKG else None
)


@needs_pkg
def test_warmup_never_rebases_the_clock():
    src = CC.read_text()
    assert "committedInsts = 0;" not in src.split("FIMController::onInstCommit")[1].split("FIMController::onInstCommitPC")[0]
    assert "Warmup now only GATES injection; it never rebases the clock" in src


@needs_pkg
def test_trigger_is_single_shot():
    src = CC.read_text()
    assert "if (committedInsts >= injectAtInstruction && !injectAttempted)" in src
    assert "injectAttempted = true;" in src


def test_report_icount_is_cross_checked_in_python():
    """The report's instruction_count is checked against the faultlist's,
    the check GEM5Controller.run_injection runs on every gem5 run."""
    import inspect
    from fim.core import gem5_controller
    from fim.core.gem5_controller import FaultSpec
    from fim.core.injection_integrity import report_rejection
    assert "report_rejection(fault_spec, report)" in inspect.getsource(
        gem5_controller.GEM5Controller.run_injection)
    fault = FaultSpec(target_type="register", target_name="x10",
                      fault_model="bit_flip", fault_mask=1, instruction_count=6191)
    assert report_rejection(fault, {"fault_mask": "0x1", "instruction_count": 6191}) is None
    msg = report_rejection(fault, {"fault_mask": "0x1", "instruction_count": 7191})
    assert "instruction_count" in msg and "disagrees with the faultlist" in msg
