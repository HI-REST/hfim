# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A gem5 worker runs the fault the sequential path would run.

The campaign runs through BaseCampaign.run() with two workers. The worker
executor is replaced by one that records the FaultSpec of every worker and
returns no run, so the loop then stages the same entries on the sequential
path, whose FaultSpec is recorded where the controller hands it to gem5.
Both must be the same fault. No gem5 starts.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
import yaml

from fim.campaigns import gem5_parallel_runner
from fim.campaigns.base_campaign import BaseCampaign, FaultSpec as Entry
from fim.core.gem5_controller import GEM5Controller
from fim.core.simulator_controller import InjectionRun
from fim.core.gem5_simulator import Gem5SimulatorController

FIELDS = ("target_type", "target_name", "fault_model", "fault_mask",
          "instruction_count", "warmup_instructions", "dram_seed",
          "cache_set", "cache_way", "cache_byte", "cache_valid_pick")


class _Campaign(BaseCampaign):
    def inject_fault(self, target, model):
        return (0, 0, 0)

    def _select_injection_target(self):
        return ("register", "x10")

    def _generate_faultlist(self):
        return self.faultlist


def _campaign(tmp_path, fault_target, entries, **extra):
    binary = tmp_path / "gem5.opt"
    binary.write_text("")
    configs = tmp_path / "configs"
    configs.mkdir()
    for name in ("fim_golden.py", "fim_inject.py", "fim_inject_ruby.py"):
        (configs / name).write_text("")
    config = {
        "benchmark": "test", "simulator_backend": "gem5", "fault_target": fault_target,
        "fault_model": "single_bit_flip", "seed": 42, "num_injections": len(entries),
        "num_workers": 2, "output_dir": str(tmp_path / "out"), "timeout": 5,
        "continue_on_error": True, "elf_path": str(tmp_path / "fake.elf"),
        "gem5_binary": str(binary), "inject_config": str(configs / "fim_inject.py"),
        "golden_config": str(configs / "fim_golden.py"), **extra,
    }
    path = tmp_path / "campaign.yaml"
    path.write_text(yaml.safe_dump(config))
    campaign = _Campaign(str(path))
    sim = Gem5SimulatorController()
    sim.setup(config)
    campaign._sim_controller = sim
    campaign._setup_complete = True
    campaign._create_output_directory()
    campaign.faultlist = entries
    return campaign


def _worker_and_sequential(campaign):
    workers, sequential = [], []

    class Recorder:
        def __init__(self, num_workers):
            pass

        def run(self, specs):
            workers.extend(s.fault_spec for s in specs)
            return []

    def run_injection(self, **kwargs):
        sequential.append(kwargs["fault_spec"])
        return InjectionRun(output="", exit_code=0, timed_out=False, crashed=False,
                          execution_time=0.1)

    with patch.object(gem5_parallel_runner, "GEM5ParallelExecutor", Recorder), \
            patch.object(GEM5Controller, "run_injection", run_injection):
        campaign.run()
    return workers, sequential


def _fields(spec):
    return {f: getattr(spec, f) for f in FIELDS}


def _entries(target_type, target_name, bits=(19, 3)):
    return [Entry(index=i, instruction_count=100 * (i + 1), target_type=target_type,
                  target_name=target_name, bit_position=b) for i, b in enumerate(bits)]


@pytest.mark.parametrize("fault_target,target_type,target_name,extra", [
    ("ruby_directory", "ruby_directory", "ruby_directory", {}),
    ("ruby_mshr", "ruby_mshr", "ruby_mshr", {}),
    ("nvm_tags", "nvm_tags", "nvm_tags", {"mem_backend": "nvmain", "fault_mask": 1}),
    ("nvm_tags", "nvm_tags", "nvm_tags", {"mem_backend": "nvmain"}),
    ("phys_reg", "phys_reg", "phys_reg", {}),
    ("rob", "rob", "rob", {}),
    ("dram", "dram", "dram", {}),
    ("cache_l1d", "cache", "l1d", {}),
    ("register", "register", "x10", {"target_types": ["register"],
                                     "target_registers": ["x10"]}),
])
def test_a_worker_runs_the_sequential_fault(tmp_path, fault_target, target_type,
                                             target_name, extra):
    campaign = _campaign(tmp_path, fault_target, _entries(target_type, target_name), **extra)
    workers, sequential = _worker_and_sequential(campaign)
    assert len(workers) == len(sequential) == 2
    assert [_fields(w) for w in workers] == [_fields(s) for s in sequential]


def test_a_ruby_worker_folds_the_mask_to_the_byte(tmp_path):
    campaign = _campaign(tmp_path, "ruby_directory",
                         _entries("ruby_directory", "ruby_directory"))
    workers, _ = _worker_and_sequential(campaign)
    assert [w.fault_mask for w in workers] == [1 << 3, 1 << 3]


def test_an_nvm_tags_worker_keeps_its_target_and_mode(tmp_path):
    campaign = _campaign(tmp_path, "nvm_tags", _entries("nvm_tags", "nvm_tags"),
                         mem_backend="nvmain", fault_mask=1)
    workers, _ = _worker_and_sequential(campaign)
    assert [(w.target_type, w.fault_mask) for w in workers] == [("nvm_tags", 1)] * 2
