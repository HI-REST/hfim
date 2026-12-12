# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The PC trigger of the hardware backend, offline."""

import json
import os
from unittest.mock import MagicMock

import pytest

from tests.hardware.fakes import LOOP


def _pc_controller(make_controller, station, board_kwargs=None, **extra):
    cfg = dict(injection_mode="breakpoint", inject_at_addr=hex(LOOP))
    cfg.update(extra)
    return make_controller(board_kwargs=board_kwargs, **cfg)


def _stage(ctrl, hit, target="t6"):
    spec = MagicMock(hit_instance=hit)
    ctrl.prepare_injection(spec)
    ctrl.inject_register_fault(target, 1 << 2, instruction_count=LOOP)
    return ctrl.continue_and_wait(timeout=10)


def test_pc_trigger_stops_on_hit_k_plus_one(make_controller, station):
    ctrl, board, _ = _pc_controller(make_controller, station)
    assert ctrl.trigger == "pc" and ctrl.injection_pc() == LOOP
    run = _stage(ctrl, hit=2)
    rep = run.stats["injection_report"]
    assert run.error_message is None, rep
    assert rep["trigger"] == "pc" and rep["pc"] == hex(LOOP) and rep["hit_instance"] == 2
    assert board.bp_hits[LOOP] == 3            # two ignored, the third stops
    assert board.writes and run.completed and run.exit_code == 0
    ctrl.cleanup()


def test_hit_past_the_last_execution_is_infrastructure(make_controller, station):
    ctrl, board, _ = _pc_controller(make_controller, station)
    run = _stage(ctrl, hit=7)                  # the PC runs 5 times
    assert run.error_message.startswith("infrastructure failure:")
    assert "before hit 7" in run.error_message and board.writes == []
    ctrl.cleanup()


def test_hit_above_max_pc_hits_is_refused(make_controller, station):
    ctrl, board, _ = _pc_controller(make_controller, station, hardware={"debug": {"max_pc_hits": 3}})
    run = _stage(ctrl, hit=4)
    assert "max_pc_hits" in run.error_message and board.writes == []
    ctrl.cleanup()


def test_golden_counts_the_pc_hits(make_controller, station):
    ctrl, _, _ = _pc_controller(make_controller, station)
    g = ctrl.run_golden(timeout=10)
    assert g.trace["window_hits"] == {hex(LOOP): 5} and g.trace["window_hits_capped"] is False
    # the fake board stops with one thread at the PC
    assert g.trace["window_hits_simultaneous"] is False
    ctrl.cleanup()

    ctrl, _, _ = _pc_controller(make_controller, station, hardware={"debug": {"max_pc_hits": 3}})
    g = ctrl.run_golden(timeout=10)
    assert g.trace["window_hits"] == {hex(LOOP): 3} and g.trace["window_hits_capped"] is True
    ctrl.cleanup()


def test_random_pc_is_refused_on_hardware(make_controller, station):
    ctrl, board, _ = make_controller(injection_mode="breakpoint")
    with pytest.raises(Exception, match="inject_at_symbol or inject_at_addr"):
        ctrl.injection_pc()
    run = _stage(ctrl, hit=0)
    # instruction_count carries the PC, so the run itself still has one
    assert run.stats["injection_report"]["pc"] == hex(LOOP)
    ctrl.cleanup()


def test_campaign_loop_hands_the_hit_instance_over(make_controller, station):
    from fim.campaigns.base_campaign import FaultSpec
    from fim.campaigns.register_campaign import RegisterCampaign
    ctrl, board, _ = _pc_controller(make_controller, station)
    cfg = dict(ctrl.config, target_types=["register"], num_injections=2, seed=1, timeout=10)
    campaign = RegisterCampaign.__new__(RegisterCampaign)
    campaign.config = cfg
    campaign._sim_controller = ctrl
    campaign.faultlist = [FaultSpec(index=i, instruction_count=LOOP, target_type="register",
                                    target_name="t6", bit_position=1, hit_instance=k, target_core=0)
                          for i, k in enumerate([0, 3])]
    campaign.logger = MagicMock()
    campaign.output_dir = station["out"]
    campaign._golden_observable_state = None
    campaign.golden_uart_output = None
    campaign._setup_complete = True
    campaign.results = []
    campaign._last_actual_pc = None
    results = campaign._run_gem5_campaign()
    reports = [json.load(open(os.path.join(station["out"], f"injection_{i:04d}", "injection_report.json")))
               for i in (1, 2)]
    assert [r["hit_instance"] for r in reports] == [0, 3]
    assert [r.hit_instance for r in results] == [0, 3]
    assert all(r.completed for r in results)
    ctrl.cleanup()


def test_a_row_pc_of_zero_is_not_replaced_by_the_configured_pc(make_controller, station):
    """Only a row that names no PC takes inject_at_symbol / inject_at_addr;
    an explicit 0 is the row's PC, not a missing one."""
    ctrl, _, _ = _pc_controller(make_controller, station)
    ctrl.prepare_injection(MagicMock(hit_instance=0))
    ctrl.inject_register_fault("t6", 1 << 2, instruction_count=0)
    assert ctrl.continue_and_wait(timeout=10).stats["injection_report"]["pc"] == "0x0"
    ctrl.prepare_injection(MagicMock(hit_instance=0))
    ctrl.inject_register_fault("t6", 1 << 2)
    assert ctrl.continue_and_wait(timeout=10).stats["injection_report"]["pc"] == hex(LOOP)
    ctrl.cleanup()
