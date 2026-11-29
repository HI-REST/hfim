# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Pins: the campaign layer talks to backends through
SimulatorController, never through private attributes or the backend's
config-string name.
"""

from __future__ import annotations

import inspect
import re

from fim.core.simulator_controller import SimulatorController
from fim.core.gem5_simulator import Gem5SimulatorController
from fim.core.qemu_simulator import QEMUSimulatorController


def test_ultra_fault_is_part_of_the_interface():
    assert hasattr(SimulatorController, "inject_ultra_fault")
    q = QEMUSimulatorController()
    try:
        q.inject_ultra_fault("rob", {})
    except NotImplementedError as e:
        assert "rob" in str(e)
    else:  # pragma: no cover
        raise AssertionError("QEMU must refuse tier-3 targets explicitly")


def test_register_access_is_a_capability_not_an_abstract_hole():
    abstract = SimulatorController.__abstractmethods__
    assert "read_register" not in abstract and "dump_registers" not in abstract
    g = Gem5SimulatorController()
    for fn in (lambda: g.read_register("a0"), g.dump_registers):
        try:
            fn()
        except NotImplementedError:
            pass
        else:  # pragma: no cover
            raise AssertionError("gem5 has no live register access")


def test_signatures_agree_across_backends():
    abc_sig = inspect.signature(SimulatorController.inject_register_fault)
    for cls in (QEMUSimulatorController, Gem5SimulatorController):
        sig = inspect.signature(cls.inject_register_fault)
        assert list(sig.parameters) == list(abc_sig.parameters), cls


def test_capability_surface_answers_per_backend():
    g, q = Gem5SimulatorController(), QEMUSimulatorController()
    assert g.bit_width_cap("cache_l1d") == 8 and g.bit_width_cap("register") is None
    assert q.bit_width_cap("cache_l1d") is None
    assert g.supports_pc_exclude is False and q.supports_pc_exclude is True
    assert g.derives_timer_window_from_probes is True
    assert q.derives_timer_window_from_probes is False
    assert q.last_observed_state() is None and q.last_output_dir() == ""


def test_campaign_layer_uses_no_private_backend_state():
    from fim.campaigns import base_campaign
    src = inspect.getsource(base_campaign)
    assert 'getattr(sim, "_last_observed_state"' not in src
    assert "getattr(sim, '_last_output_dir'" not in src
    assert "sim._last_output_dir =" not in src
    assert "sim._last_observed_state =" not in src


def test_campaign_layer_does_not_branch_on_backend_name_for_capabilities():
    """Dispatch (which backend to construct / which loop to run) may read
    simulator_backend; capability decisions may not."""
    from fim.campaigns import base_campaign
    src = inspect.getsource(base_campaign)
    hits = [m.start() for m in re.finditer(r"== ?'gem5'", src)]
    assert hits == [], f"backend-name capability branches remain: {len(hits)}"
