# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A gem5 worker launches gem5 exactly as the sequential path does.

A cache_l1d campaign with num_workers 2 needs every worker on the CPU model
setup derived (TimingSimpleCPU); a worker built from the configuration as it
was before setup runs AtomicSimpleCPU and fails with `fatal: !targetCache`.
These tests use the real setup (Gem5SimulatorController.setup), a
real manifest resolution and the worker's real controller construction; no
gem5 is started.
"""

from __future__ import annotations

import textwrap
from types import SimpleNamespace

import pytest

from fim.campaigns import gem5_parallel_runner
from fim.campaigns.base_campaign import BaseCampaign
from fim.core.gem5_controller import FaultSpec
from fim.core.gem5_launch import gem5_launch
from fim.core.gem5_simulator import Gem5SimulatorController

# The fields GEM5Controller keeps from its constructor arguments.
CONTROLLER_FIELDS = ("gem5_binary", "golden_config", "inject_config", "cpu_model",
                     "cpu_clock", "cache_config", "memory_size", "max_ticks", "mem_backend",
                     "dramsim3_ini", "nvmain_config", "num_cpus", "_package_image",
                     "_package_env", "execution_mode")

# The hfim-sim-gem5 23.0.2 manifest, as the package ships it.
MANIFEST = textwrap.dedent("""\
    name: hfim-sim-gem5
    version: 23.0.2
    core: ">=1.1,<2"
    backends: [gem5, gem5-ruby]
    sdk:
      build_target: gem5-se
    configs:
      golden: integration/configs/fim_golden.py
      inject: integration/configs/fim_inject.py
      inject_ruby: integration/configs/fim_inject_ruby.py
    runtime:
      docker:
        image: hfim-sim-gem5:23.0.2
        binary:
          gem5: /opt/hfim-sim-gem5/gem5/build/RISCV/gem5.opt
          gem5-ruby: /opt/hfim-sim-gem5/gem5/build/RISCV_MESI_Two_Level/gem5.opt
        root: /opt/hfim-sim-gem5
    env:
      LD_LIBRARY_PATH: ${root}/gem5/ext/dramsim3/DRAMsim3
      FIM_GEM5_CONFIGS: ${root}/gem5/configs
    """)


@pytest.fixture
def no_gem5_env(monkeypatch):
    for var in ("FIM_GEM5_IMAGE", "FIM_GEM5_BINARY", "HFIM_RUNTIME", "HFIM_SIM_GEM5"):
        monkeypatch.delenv(var, raising=False)


def _packaged(tmp_path, **extra):
    manifest = tmp_path / "pkg" / "manifest.yaml"
    manifest.parent.mkdir()
    manifest.write_text(MANIFEST)
    return dict(simulator="hfim-sim-gem5@23.0.2", simulator_manifest=str(manifest),
                runtime="docker", simulator_backend="gem5", **extra)


def _legacy(tmp_path, **extra):
    binary = tmp_path / "gem5.opt"
    binary.write_text("")
    configs = tmp_path / "configs"
    configs.mkdir()
    for name in ("fim_golden.py", "fim_inject.py", "fim_inject_ruby.py"):
        (configs / name).write_text("")
    return dict(simulator_backend="gem5", gem5_binary=str(binary),
                inject_config=str(configs / "fim_inject.py"),
                golden_config=str(configs / "fim_golden.py"), **extra)


def _worker_controller(sim, timeout=300):
    spec = gem5_parallel_runner.build_worker_spec(
        injection_id=1,
        fault_spec=FaultSpec(target_type="cache", target_name="l1d",
                             fault_model="bit_flip", fault_mask=1, instruction_count=10),
        launch=sim.launch, benchmark_elf="", checkpoint_dir="", timeout=timeout,
        campaign_output_dir="/tmp/out", state_dump=False, observable_vars=None,
        fim_init_addr=0, fim_exit_addr=0)
    return gem5_parallel_runner.controller_for(spec)


def _fields(controller):
    return {f: getattr(controller, f) for f in CONTROLLER_FIELDS}


# -- the launch values ---------------------------------------------------------

@pytest.mark.parametrize("target,cpu", [
    ("cache_l1d", "TimingSimpleCPU"),
    ("cache_l2", "TimingSimpleCPU"),
    ("ecc_parity_l1d", "TimingSimpleCPU"),
    ("coherence", "TimingSimpleCPU"),
    ("ecc_parity_dram", "AtomicSimpleCPU"),
    ("register", "AtomicSimpleCPU"),
    ("memory", "AtomicSimpleCPU"),
])
def test_cache_targets_get_a_timing_cpu(target, cpu):
    assert gem5_launch({"fault_target": target}).cpu_model == cpu


def test_an_explicit_cpu_model_is_kept():
    launch = gem5_launch({"fault_target": "cache_l1d", "cpu_model": "MinorCPU"})
    assert launch.cpu_model == "MinorCPU" and launch.cpu_model_reason is None


def test_ruby_swaps_the_inject_script_only_when_it_exists():
    cfg = {"fault_target": "ruby_mshr", "inject_config": "/c/fim_inject.py"}
    assert gem5_launch(cfg, exists=lambda p: True).inject_config == "/c/fim_inject_ruby.py"
    assert gem5_launch(cfg, exists=lambda p: False).inject_config == "/c/fim_inject.py"


def test_a_package_supplies_binary_scripts_and_image(tmp_path, no_gem5_env):
    from fim import __version__
    from fim.core.simulator_manifest import resolve_simulator
    cfg = _packaged(tmp_path, fault_target="cache_l1d")
    launch = gem5_launch(cfg, resolve_simulator(cfg, __version__))
    assert launch.gem5_binary == "/opt/hfim-sim-gem5/gem5/build/RISCV/gem5.opt"
    assert launch.inject_config == "/opt/hfim-sim-gem5/integration/configs/fim_inject.py"
    assert launch.golden_config == "/opt/hfim-sim-gem5/integration/configs/fim_golden.py"
    assert launch.docker_image == "hfim-sim-gem5:23.0.2"
    assert launch.docker_env["FIM_GEM5_CONFIGS"] == "/opt/hfim-sim-gem5/gem5/configs"
    assert launch.cpu_model == "TimingSimpleCPU"


def test_a_platform_takes_its_own_package_scripts(tmp_path, no_gem5_env):
    from fim import __version__
    from fim.core.simulator_manifest import resolve_simulator
    manifest = tmp_path / "pkg" / "manifest.yaml"
    manifest.parent.mkdir()
    manifest.write_text(MANIFEST.replace(
        "  inject_ruby: integration/configs/fim_inject_ruby.py\n",
        "  inject_ruby: integration/configs/fim_inject_ruby.py\n"
        "  golden_d1: integration/configs/fim_golden_d1.py\n"
        "  inject_d1: integration/configs/fim_inject_d1.py\n"))
    cfg = dict(simulator="hfim-sim-gem5@23.0.2", simulator_manifest=str(manifest),
               runtime="docker", simulator_backend="gem5", fault_target="cache_l1i",
               gem5_platform="d1")
    launch = gem5_launch(cfg, resolve_simulator(cfg, __version__))
    assert launch.inject_config == "/opt/hfim-sim-gem5/integration/configs/fim_inject_d1.py"
    assert launch.golden_config == "/opt/hfim-sim-gem5/integration/configs/fim_golden_d1.py"
    se = dict(cfg, gem5_platform="se")
    assert gem5_launch(se, resolve_simulator(se, __version__)).inject_config.endswith("/fim_inject.py")


def test_a_platform_without_a_package_needs_both_scripts():
    with pytest.raises(ValueError, match="golden_d1 and inject_d1"):
        gem5_launch({"fault_target": "cache_l1d", "gem5_platform": "d1"})


def test_gem5_args_reach_the_controller_last():
    launch = gem5_launch({"fault_target": "register", "gem5_args": ["--no-l2", "--poke=x=1@f"]})
    assert launch.gem5_args == ("--no-l2", "--poke=x=1@f")
    assert launch.controller_kwargs()["extra_args"] == ["--no-l2", "--poke=x=1@f"]
    assert gem5_launch({"fault_target": "register"}).gem5_args == ()
    with pytest.raises(ValueError, match="list of strings"):
        gem5_launch({"fault_target": "register", "gem5_args": "--no-l2"})


# -- the worker launches as the sequential path does ----------------------------

@pytest.mark.parametrize("make", [_packaged, _legacy], ids=["package", "legacy"])
@pytest.mark.parametrize("target", ["cache_l1d", "register", "ruby_mshr"])
def test_worker_controller_equals_the_sequential_one(tmp_path, no_gem5_env, make, target):
    sim = Gem5SimulatorController()
    sim.setup(make(tmp_path, fault_target=target, target_types=[target], timeout=300))
    assert _fields(_worker_controller(sim, timeout=300)) == _fields(sim._gem5)


def test_parallel_cache_campaign_workers_use_setup_cpu_model(tmp_path, no_gem5_env):
    """A two-worker cache_l1d campaign: every worker gets the
    TimingSimpleCPU setup chose, not AtomicSimpleCPU."""
    sim = Gem5SimulatorController()
    sim.setup(_legacy(tmp_path, target_types=["cache_l1d"], num_workers=2, timeout=600))
    worker = _worker_controller(sim, timeout=600)
    assert sim._gem5.cpu_model == worker.cpu_model == "TimingSimpleCPU"


def test_the_prerun_hands_every_worker_the_setup_launch(tmp_path, no_gem5_env, monkeypatch):
    """BaseCampaign._gem5_parallel_prerun builds its specs from sim.launch.
    The executor is replaced by one that records the specs instead of
    starting gem5."""
    sim = Gem5SimulatorController()
    sim.setup(_packaged(tmp_path, fault_target="cache_l1d", target_types=["cache_l1d"]))
    seen = []

    class Recorder:
        def __init__(self, num_workers):
            pass

        def run(self, specs):
            seen.extend(specs)
            return []

    monkeypatch.setattr(gem5_parallel_runner, "GEM5ParallelExecutor", Recorder)
    fault = SimpleNamespace(index=0, fault_mask=1, target_name="l1d", instruction_count=5)
    from fim.campaigns.campaign_view import campaign_spec
    campaign = SimpleNamespace(
        _sim_controller=sim, config={"fault_model": "single_bit_flip"},
        campaign_spec=campaign_spec({"fault_model": "single_bit_flip"}),
        faultlist=[fault, SimpleNamespace(**{**fault.__dict__, "index": 1})],
        output_dir=str(tmp_path / "out"),
        logger=SimpleNamespace(info=lambda *a, **k: None))
    BaseCampaign._gem5_parallel_prerun(campaign, fault_target="cache_l1d",
                                       num_workers=2, timeout=600)
    assert len(seen) == 2
    assert all(spec.launch is sim.launch for spec in seen)
    assert all(spec.launch.cpu_model == "TimingSimpleCPU" for spec in seen)
    assert all(spec.launch.docker_image == "hfim-sim-gem5:23.0.2" for spec in seen)


# (fault, mask the faultlist drew) -> what a worker's gem5 is told:
# --fault-type, --fault-target, --fault-mask. The sequential loop stages the
# same, from the same function.
STAGED = {
    "register": ("register", "x10", 1 << 19),
    "memory": ("memory", "0x7de68", 1 << 19),
    "cache_l1d": ("cache", "l1d", 1 << 19),
    "ecc_parity_l2": ("cache", "l2", 1 << 19),
    "cache_tag": ("cache_tag", "cache_tag", 1 << 19),
    "phys_reg": ("phys_reg", "phys_reg", 1 << 19),
    "lsq": ("lsq", "lsq", 1 << 19),
    # one byte at the address: the mask folds into it
    "ruby_mshr": ("ruby_mshr", "ruby_mshr", 1 << 3),
    "ruby_tbe": ("ruby_tbe", "ruby_tbe", 1 << 3),
    "ruby_directory": ("ruby_directory", "ruby_directory", 1 << 3),
    "ruby_message_buffer": ("ruby_message_buffer", "ruby_message_buffer", 1 << 3),
    # these flip no drawn bit, so none is asked for
    "coherence": ("coherence", "l1d", 0),
    "rob": ("rob", "rob", 0),
    "rename_map": ("rename_map", "rename_map", 0),
    "branch_pred": ("branch_pred", "branch_pred", 0),
    "tlb": ("tlb", "tlb", 0),
    "dram": ("dram", "dram", 0),
    "nvm_tags": ("nvm_tags", "nvm_tags", 0),
}


@pytest.mark.parametrize("target", sorted(STAGED))
def test_a_worker_runs_the_fault_the_sequential_loop_stages(
        tmp_path, no_gem5_env, monkeypatch, target):
    from fim.campaigns.campaign_view import campaign_spec
    config = _legacy(tmp_path, fault_target=target, target_types=[target], seed=7,
                     fault_model="single_bit_flip", memory_access_size=4)
    sim = Gem5SimulatorController()
    sim.setup(config)
    seen = []

    class Recorder:
        def __init__(self, num_workers):
            pass

        def run(self, specs):
            seen.extend(specs)
            return []

    monkeypatch.setattr(gem5_parallel_runner, "GEM5ParallelExecutor", Recorder)
    kind, name, mask = STAGED[target]
    fault = SimpleNamespace(index=0, fault_mask=1 << 19, target_name=name, instruction_count=5)
    campaign = SimpleNamespace(
        _sim_controller=sim, config=config, campaign_spec=campaign_spec(config),
        faultlist=[fault], output_dir=str(tmp_path / "out"),
        logger=SimpleNamespace(info=lambda *a, **k: None))
    BaseCampaign._gem5_parallel_prerun(campaign, fault_target=target, num_workers=2, timeout=600)
    worker = seen[0].fault_spec
    assert (worker.target_type, worker.target_name, worker.fault_mask) == (kind, name, mask)
    assert (worker.dram_seed is not None) == (target == "dram")

    BaseCampaign._stage_gem5_fault(campaign, sim, target, fault, 1)
    assert sim.take_staged_fault() == worker


def test_nvm_tags_takes_the_campaigns_own_mask_in_a_worker(tmp_path, no_gem5_env):
    from fim.campaigns.campaign_view import campaign_spec
    config = _legacy(tmp_path, fault_target="nvm_tags", target_types=["nvm_tags"], fault_mask=1)
    sim = Gem5SimulatorController()
    sim.setup(config)
    campaign = SimpleNamespace(config=config, campaign_spec=campaign_spec(config))
    fault = SimpleNamespace(index=0, fault_mask=1 << 6, target_name="x", instruction_count=5)
    BaseCampaign._stage_gem5_fault(campaign, sim, "nvm_tags", fault, 1)
    assert sim.take_staged_fault().fault_mask == 1
