# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""What the core hands gem5 for the targets whose site gem5 used to pick
alone: the cache of a coherence fault, the seed of a DRAM fault, the byte
of a cache fault, and the injection settings of a parallel campaign.

Offline: the gem5 command line is captured, gem5 never runs.
"""

from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from fim.core.gem5_controller import FaultSpec, GEM5Controller

FIM_REPO = Path(__file__).resolve().parents[1]
BOARD = FIM_REPO / "fim" / "configs" / "boards" / "xuantie_c906.yaml"


def _cmdline(tmp_path, spec, **kwargs):
    """The arguments run_injection hands the gem5 config script."""
    controller = GEM5Controller(gem5_binary=str(tmp_path / "gem5.opt"),
                                inject_config="/tmp/fim_inject.py",
                                memory_size="256MB", timeout_seconds=60)
    captured = {}

    def capture(self, config_script, outdir, extra_args, timeout, volume_mounts=None):
        captured["args"] = list(extra_args)
        return (type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})(), False, 0.1)

    with patch.object(GEM5Controller, "_run_subprocess", capture):
        try:
            controller.run_injection(benchmark_elf="/tmp/elf", checkpoint_dir="",
                                     fault_spec=spec, output_dir=str(tmp_path), **kwargs)
        except Exception:
            pass  # only the command line matters here
    return captured["args"]


def _sim(config):
    from fim.core.gem5_simulator import Gem5SimulatorController
    sim = Gem5SimulatorController()
    sim._config = config
    return sim


# -- coherence: gem5 connects the cache named by --fault-target ---------------

def test_a_coherence_fault_names_the_cache_it_faults(tmp_path, stub_gem5_binary):
    sim = _sim({"fault_target": "coherence", "simulator_backend": "gem5"})
    sim.inject_ultra_fault("coherence", {"instruction_count": 100})
    spec = sim._pending_fault
    assert spec.target_type == "coherence"
    args = _cmdline(tmp_path, spec)
    assert "--fault-type=coherence" in args
    assert "--fault-target=l1d" in args, args


def test_other_pool_targets_keep_their_own_name():
    from fim.core.gem5_launch import ultra_fault_target
    for target in ("cache_tag", "branch_pred", "tlb", "dram", "ruby_tbe"):
        assert ultra_fault_target(target) == target


# -- dram: seeded per injection from the campaign seed -----------------------

def test_the_dram_seed_is_a_pure_function_of_seed_and_injection():
    from fim.campaigns.base_campaign import _dram_seed
    seeds = [_dram_seed(7, i) for i in range(1, 201)]
    assert seeds == [_dram_seed(7, i) for i in range(1, 201)]
    assert len(set(seeds)) == len(seeds)
    assert all(0 < s < 2 ** 32 for s in seeds)
    assert _dram_seed(7, 1) != _dram_seed(8, 1)


def test_a_dram_fault_carries_its_seed_to_gem5(tmp_path, stub_gem5_binary):
    sim = _sim({"fault_target": "dram", "simulator_backend": "gem5"})
    sim.inject_ultra_fault("dram", {"instruction_count": 100, "dram_seed": 123456})
    args = _cmdline(tmp_path, sim._pending_fault, dram_error_model="row")
    assert "--dram-seed=123456" in args, args
    assert "--dram-error-model=row" in args


def test_no_dram_seed_no_flag(tmp_path, stub_gem5_binary):
    spec = FaultSpec(target_type="register", target_name="a0", fault_model="bit_flip",
                     fault_mask=1, instruction_count=100)
    assert not any(a.startswith("--dram-seed") for a in _cmdline(tmp_path, spec))


# -- cache: the byte comes from the campaign seed -----------------------------

def _cache_campaign(tmp_path, target="ecc_parity_l1d", **extra):
    from fim.campaigns.cache_campaign import CacheCampaign
    from fim.utils.prng import SeededPRNG
    cfg = {
        "benchmark": "fibonacci_riscv64", "elf_path": str(FIM_REPO / "fim.elf"),
        "seed": 7, "num_injections": 200, "num_workers": 1,
        "fault_model": "single_bit_flip", "target_types": [target], "fault_target": target,
        "timeout": 60, "injection_mode": "timer", "checkpoint_locations": ["main"],
        "output_dir": str(tmp_path), "golden_dir": str(tmp_path),
        "board_spec": str(BOARD), "simulator_backend": "gem5", **extra,
    }
    if target.startswith("ecc_parity_"):
        cfg["cache_ecc_enabled"] = True
    path = tmp_path / "campaign.yaml"
    path.write_text(yaml.safe_dump(cfg))
    campaign = CacheCampaign(str(path))
    campaign.prng = SeededPRNG(seed=7)
    return campaign


def _faultlist(campaign):
    from fim.campaigns.faultlist_builder import FaultlistBuilder
    return FaultlistBuilder(
        campaign=campaign,
        select_point=lambda: campaign.prng.randint(1000, 2000),
        select_target=campaign._select_injection_target,
        backend_bit_width_cap=lambda t: 8,
    ).generate()


@pytest.mark.parametrize("target", ["ecc_parity_l1d", "cache_l1d"])
def test_each_cache_fault_draws_its_byte(tmp_path, target):
    from fim.core.gem5_launch import campaign_caches
    campaign = _cache_campaign(tmp_path, target)
    line = int(campaign_caches(campaign.config)["line_size"])
    faults = _faultlist(campaign)
    drawn = [f.cache_byte for f in faults]
    assert all(b is not None and 0 <= b < line for b in drawn)
    # 200 draws over a 64-byte line reach most bytes, not one.
    assert len(set(drawn)) > line // 2, sorted(set(drawn))
    # Reproducible from the seed.
    again = _faultlist(_cache_campaign(tmp_path, target))
    assert [f.cache_byte for f in again] == drawn


def test_the_byte_is_drawn_after_the_other_draws(tmp_path):
    """Instants and bits keep the stream a campaign drew before the byte."""
    campaign = _cache_campaign(tmp_path)
    faults = _faultlist(campaign)
    from fim.utils.prng import SeededPRNG
    prng = SeededPRNG(seed=7)
    first = (prng.randint(1000, 2000), prng.randint(0, 7))
    assert (faults[0].instruction_count, faults[0].bit_position) == first


def test_the_drawn_byte_reaches_gem5(tmp_path, stub_gem5_binary):
    sim = _sim({"fault_target": "ecc_parity_l1d", "simulator_backend": "gem5"})
    sim.inject_cache_fault("l1d", {"fault_model": "bit_flip", "fault_mask": 8,
                                   "instruction_count": 100, "cache_byte": 37})
    args = _cmdline(tmp_path, sim._pending_fault, cache_ecc_enabled=True,
                    check_bit_fault=True)
    assert "--cache-byte=37" in args, args


def test_the_faultlist_keeps_the_byte(tmp_path):
    from fim.campaigns.base_campaign import FaultSpec as Entry
    entry = Entry(index=0, instruction_count=5, target_type="cache", target_name="l1d",
                  bit_position=3, cache_byte=12)
    assert Entry.from_dict(entry.to_dict()).cache_byte == 12


def test_ultra_and_ruby_leave_the_byte_to_gem5(tmp_path):
    assert all(f.cache_byte is None
               for f in _faultlist(_cache_campaign(tmp_path, "coherence")))
    ruby = _cache_campaign(tmp_path, "cache_l1d", simulator_backend="gem5-ruby")
    assert all(f.cache_byte is None for f in _faultlist(ruby))


# -- ecc_parity_dram: refused at load ----------------------------------------

@pytest.mark.parametrize("key", ["fault_target", "target_types"])
def test_ecc_parity_dram_is_refused_by_name(key):
    from fim.utils.config import ConfigValidationError, validate_config
    cfg = {"benchmark": "x", "num_injections": 1, "seed": 7,
           "fault_model": "single_bit_flip", "timeout": 60, "simulator_backend": "gem5",
           "target_types": ["ecc_parity_dram"]}
    if key == "fault_target":
        cfg["fault_target"] = "ecc_parity_dram"
    with pytest.raises(ConfigValidationError, match="gem5 models no DRAM check bits"):
        validate_config(cfg)


# -- parallel campaigns: the same settings as a sequential one ----------------

def test_a_parallel_worker_runs_with_the_campaign_settings(tmp_path):
    from fim.campaigns import gem5_parallel_runner as runner
    from fim.core.gem5_launch import gem5_launch
    spec = FaultSpec(target_type="dram", target_name="dram", fault_model="bit_flip",
                     fault_mask=0, instruction_count=100, dram_seed=99)
    settings = {"dram_error_model": "row", "dram_ecc_enabled": True,
                "cache_ecc_enabled": False, "fault_persistence": "transient"}
    worker = runner.build_worker_spec(
        injection_id=1, fault_spec=spec, launch=gem5_launch({"fault_target": "dram"}),
        benchmark_elf="/tmp/elf", checkpoint_dir="", timeout=60,
        campaign_output_dir=str(tmp_path), state_dump=False, observable_vars=None,
        fim_init_addr=0, fim_exit_addr=0, settings=settings)
    seen = {}

    class Controller:
        def run_injection(self, **kwargs):
            seen.update(kwargs)
            return "run"

    with patch.object(runner, "controller_for", lambda s: Controller()):
        runner._run_one(worker)
    assert seen["dram_error_model"] == "row" and seen["dram_ecc_enabled"] is True
    assert seen["fault_spec"].dram_seed == 99


def test_the_sequential_and_parallel_settings_are_one(stub_gem5_binary):
    sim = _sim({"fault_target": "cache_l1d", "simulator_backend": "gem5",
                "cache_ecc_enabled": True, "cache_ecc_policy_l1d": "parity",
                "dram_error_model": "none"})
    sim._ruby_target_addr = 0
    settings = sim.injection_settings()
    assert settings["cache_ecc_enabled"] is True
    assert settings["cache_ecc_policy_l1d"] == "parity"
    assert settings["cache_ecc_scope"] == "data"
