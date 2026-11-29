# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Issue #10: paying for precise stops only near the injection point.

One instruction per translation block is what makes a stop land on the
instruction that was asked for instead of at the end of its block, and it
costs roughly a quarter of the run time. Almost all of that is spent getting
to the injection point, where nothing stops, so the mode only has to be on
for the last stretch.

What makes this safe is that the instruction count does not move when the
mode changes: the plugin counts instructions, not blocks. Measured on mmult,
both ways report total_instructions=60091 and fim_init_icount=4185 with
identical per-PC histograms, so a seed picks the same targets either way.
"""
import os
import sys

import pytest

from fim.core.qemu_controller import QEMUController, QMPError


def _controller(plugin_args):
    c = QEMUController.__new__(QEMUController)
    c.plugin_args = plugin_args
    return c


# -- when the mode is on from the start ----------------------------------

def test_targeted_run_without_margin_starts_precise():
    """No margin asked for: the whole run is precise, as before."""
    assert _controller("target_icount=500,trigger=/tmp/t")._icount_targeted()


def test_targeted_run_with_margin_starts_fast():
    """A margin means the mode gets switched on partway through, so starting
    with it on would pay for it twice."""
    args = "target_icount=500,trigger=/tmp/t,prearm_icount=400,prearm_file=/tmp/p"
    assert not _controller(args)._icount_targeted()


def test_golden_run_is_never_precise():
    """The golden run loads the same plugin only to count, and never stops
    mid-run, so it has nothing to gain and a quarter of its time to lose."""
    assert not _controller("output=/tmp/icount.json")._icount_targeted()
    assert not _controller(None)._icount_targeted()


# -- the monitor command -------------------------------------------------

class _Qmp:
    """Stands in for the monitor. QEMU answers an accepted HMP command with
    an empty string and a rejected one with the complaint itself, which is
    what the real 9.2.2 monitor does:
        one-insn-per-tb on    -> ''
        one-insn-per-tb bogus -> 'unexpected option bogus'
    """
    def __init__(self, answer=""):
        self.answer = answer
        self.sent = []

    def __call__(self, command, arguments=None):
        self.sent.append((command, arguments))
        return {"return": self.answer}


def _with_monitor(answer=""):
    """A REAL controller, constructed the way a campaign constructs one.

    Building it with __new__ and then attaching whatever the method happens
    to touch is what let a call to a non-existent self.logger ship: the stub
    grew the attribute, the real object never had one, and it only surfaced
    mid-campaign as a warning saying the switch had failed.
    """
    c = QEMUController(qemu_binary=sys.executable, elf_path=__file__,
                       machine="virt", cpu="rv64")
    c._qmp_command = _Qmp(answer)
    return c


def test_enabling_sends_the_monitor_command():
    c = _with_monitor()
    c.set_one_insn_per_tb(True)
    assert c._qmp_command.sent == [
        ("human-monitor-command", {"command-line": "one-insn-per-tb on"})]


def test_disabling_sends_the_monitor_command():
    c = _with_monitor()
    c.set_one_insn_per_tb(False)
    assert c._qmp_command.sent[-1][1]["command-line"] == "one-insn-per-tb off"


def test_a_complaint_from_the_monitor_is_an_error():
    """An empty answer means it worked, so anything else has to be raised
    rather than passed over as success."""
    c = _with_monitor("unexpected option bogus")
    with pytest.raises(QMPError, match="unexpected option"):
        c.set_one_insn_per_tb(True)


# -- the margin is only honoured by a simulator that can signal ----------

def _campaign(features=(), margin=50_000, opt_in=True):
    """A campaign carrying just what the margin decision reads."""
    import logging
    from fim.campaigns.base_campaign import BaseCampaign

    class _C(BaseCampaign):
        def inject_fault(self, *a, **k):  # pragma: no cover
            raise NotImplementedError

        def _select_injection_target(self):  # pragma: no cover
            raise NotImplementedError

    c = object.__new__(_C)
    c.config = {"injection_mode": "icount", "precise_stop_margin": margin,
                "precise_stop_margin_i_know_it_is_broken": opt_in}
    c.logger = logging.getLogger("t")
    c._plugin_features = set(features)
    return c


def test_margin_is_dropped_when_the_plugin_cannot_signal():
    """An older plugin discards an argument it does not know without
    complaining. Sending prearm_icount to one would leave nothing to switch
    the precise mode on, so the run would end up LESS precise than if the
    key had never been set."""
    c = _campaign(features=())
    assert c._effective_precise_stop_margin(1_000_000) == 0


def test_margin_is_inert_unless_explicitly_opted_into():
    """Measured on a real campaign, the margin made stops collapse onto one
    address: turning the mode on mid-run leaves the chaining between already
    translated blocks in place, so the hot loop keeps running the blocks it
    built before. The key does nothing until someone says they know that."""
    c = _campaign(features=("prearm_icount",), opt_in=False)
    assert c._effective_precise_stop_margin(1_000_000) == 0


def test_margin_is_kept_when_opted_into_and_the_plugin_can_signal():
    c = _campaign(features=("prearm_icount",))
    assert c._effective_precise_stop_margin(1_000_000) == 50_000


def test_margin_is_dropped_when_the_target_is_already_close():
    """Nothing to save: the whole run is inside the margin anyway."""
    c = _campaign(features=("prearm_icount",))
    assert c._effective_precise_stop_margin(40_000) == 0
    assert c._effective_precise_stop_margin(50_000) == 0


def test_no_margin_configured_changes_nothing():
    c = _campaign(features=("prearm_icount",), margin=0)
    assert c._effective_precise_stop_margin(1_000_000) == 0


# -- the escape hatch ----------------------------------------------------

def test_precise_stops_can_be_turned_off_for_measurement(monkeypatch):
    """Comparing the mode against itself needs a way to run without it.
    Measured through this: emulation alone goes 7ms to 11ms at 60k
    instructions and 617ms to 1071ms at 69M, but a whole fibonacci
    injection takes 11.8s either way, because almost none of that is
    emulation."""
    c = _controller("target_icount=500,trigger=/tmp/t")
    assert c._icount_targeted()
    monkeypatch.setenv("HFIM_NO_ONE_INSN_PER_TB", "1")
    assert not c._icount_targeted()


def test_the_hatch_is_shut_unless_set_to_one():
    c = _controller("target_icount=500,trigger=/tmp/t")
    for value in ("0", "", "yes", "true"):
        os.environ["HFIM_NO_ONE_INSN_PER_TB"] = value
        try:
            assert c._icount_targeted(), f"{value!r} should not disable it"
        finally:
            del os.environ["HFIM_NO_ONE_INSN_PER_TB"]
