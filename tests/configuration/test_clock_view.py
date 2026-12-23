# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The injection clock View.

The campaign, the golden run and the campaign runner take the injection mode,
the breakpoint kind, the timer scale, the precise-stop margin, the icount hang
cutoff and the per-injection cap from an InjectionClock and read none of those
keys. The behaviour is covered by tests/test_icount_hang_cutoff.py,
tests/test_precise_stop_margin.py, tests/test_base_campaign.py and
tests/configuration/test_run_context.py, which drive these paths.
"""
import dataclasses

import pytest

from fim.core.clock_view import AUTO_TIMEOUT_FLOOR_S, InjectionClock, injection_clock
from fim.core.configuration import schema
from tests.configuration import inventory

CLOCK_KEYS = {"injection_mode", "breakpoint_kind", "timer_scale_factor", "precise_stop_margin",
              "precise_stop_margin_i_know_it_is_broken", "hang_icount_factor", "timeout",
              "timeout_factor", "timeout_floor"}
CONSUMERS = ("fim/campaigns/base_campaign.py", "fim/scripts/run_campaign.py",
             "fim/scripts/run_golden.py")


def test_the_consumers_read_no_clock_key():
    rows = [r for r in inventory.scan() if r[0] in CONSUMERS and r[2] in CLOCK_KEYS]
    assert not rows, rows


def test_every_field_is_a_setting():
    """Every field is a key, but those derived from keys: the forced margin,
    and auto_budget, from the backend's hang factor (hfim 1.25.2)."""
    names = {f.name for f in dataclasses.fields(InjectionClock)}
    assert names - {"precise_stop_margin_forced", "auto_budget"} <= set(schema.BY_KEY)


def test_the_auto_cap_is_factor_times_golden_above_the_floor():
    clock = injection_clock({"timeout": "auto", "timeout_factor": 2})
    assert clock.timeout_auto
    assert clock.auto_timeout(100.2) == (201.0, True)
    assert clock.auto_timeout(1.0) == (AUTO_TIMEOUT_FLOOR_S, True)
    assert clock.auto_timeout(None) == (AUTO_TIMEOUT_FLOOR_S, False)
    assert injection_clock({"timeout": "auto", "timeout_floor": 5}).auto_timeout(None) == (5.0, False)


def test_a_stated_cap_is_used_as_is():
    clock = injection_clock({"timeout": 42})
    assert not clock.timeout_auto and clock.timeout_seconds() == 42.0
    assert injection_clock({}).timeout_seconds(7) == 7.0


@pytest.mark.parametrize("factor,icount,cutoff", [(None, 1000, None), (1.5, 0, None),
                                                   (1.5, None, None), (1.5, 1001, 1502)])
def test_the_hang_cutoff(factor, icount, cutoff):
    assert injection_clock({"hang_icount_factor": factor}).hang_cutoff(icount) == cutoff


def test_defaults():
    clock = injection_clock({})
    assert clock.injection_mode == "icount"
    assert not clock.hardware_breakpoints
    assert clock.precise_stop_margin == 0 and not clock.precise_stop_margin_forced
    assert injection_clock({"breakpoint_kind": "hardware"}).hardware_breakpoints
