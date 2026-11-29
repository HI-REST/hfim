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
    from fim.core.gem5_simulator import Gem5SimulatorController
    import inspect
    src = inspect.getsource(Gem5SimulatorController._check_report_mask_agreement)
    assert "instruction_count" in src and "disagrees with the faultlist" in src
