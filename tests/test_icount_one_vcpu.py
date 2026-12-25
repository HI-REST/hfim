# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""icount mode needs one vCPU, whatever added the others.

The plugin's counts sum every vCPU and an injection point is compared with
one vCPU's own count. num_cores above 1 is refused at load, but `-smp 4` in
qemu_args with num_cores left at 1 was not: the plugin wrote num_vcpus and
nothing read it.
"""

import json
import logging
from unittest.mock import patch

import pytest

from fim.campaigns.base_campaign import CampaignSetupError
from fim.campaigns.register_campaign import RegisterCampaign
from fim.scripts.run_golden import GoldenRunner

COUNTS = {"total_instructions": 1000, "fim_init_icount": 100, "window_hits": {"0x80000000": 3}}


def _trace(tmp_path, icount):
    """trace.json as the golden run writes it from the plugin's icount.json."""
    runner = GoldenRunner.__new__(GoldenRunner)
    runner.__dict__.update(
        benchmark="t", logger=logging.getLogger("t"), trace=[], instruction_count=0,
        fim_init_icount=0, icount_json_path=tmp_path / "icount.json",
        trace_path=tmp_path / "trace.json", qemu=None, _fim_exit_code=0,
        _checkpoint_continue_time=None, _first_stop_after_checkpoint_time=None,
        _exec_loop_wall_time=1.0, _stack_envelope=lambda: (None, None, None))
    runner.icount_json_path.write_text(json.dumps(icount))
    runner._save_trace()
    return json.loads(runner.trace_path.read_text())


def _load(tmp_path, trace, mode="icount"):
    (tmp_path / "trace.json").write_text(json.dumps(trace))
    cfg = tmp_path / "c.yaml"
    cfg.write_text("benchmark: t\nseed: 1\nnum_injections: 1\ntarget_types: [register]\n"
                   "target_registers: [a0]\nfault_model: single_bit_flip\ntimeout: 10\n"
                   f"injection_mode: {mode}\nqemu_args: ['-smp', '4']\n")
    campaign = RegisterCampaign(str(cfg))
    with patch.object(RegisterCampaign, "_golden_dir", lambda self: str(tmp_path)):
        campaign._load_instruction_counts()
    return campaign


def test_the_golden_keeps_the_plugins_vcpu_count(tmp_path):
    assert _trace(tmp_path, dict(COUNTS, num_vcpus=4))["num_vcpus"] == 4
    old_plugin = _trace(tmp_path, COUNTS)
    assert old_plugin["num_vcpus"] is None and old_plugin["total_instructions"] == 1000


def test_icount_mode_is_refused_with_several_vcpus(tmp_path):
    trace = _trace(tmp_path, dict(COUNTS, num_vcpus=4))
    with pytest.raises(CampaignSetupError, match="ran the golden with 4 vCPUs"):
        _load(tmp_path, trace)
    assert _load(tmp_path, trace, mode="breakpoint").total_instructions == 1000


@pytest.mark.parametrize("said", [{}, {"num_vcpus": None}, {"num_vcpus": 1}])
def test_one_vcpu_or_a_golden_that_does_not_say_is_accepted(tmp_path, said):
    assert _load(tmp_path, dict(COUNTS, **said)).total_instructions == 1000
