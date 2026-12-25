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


# -- cache_lines: which lines a cache fault can hit ---------------------------

def _geometry(campaign, level="l1d"):
    return campaign._cache_geometry(level)


def test_by_default_the_campaign_picks_among_the_valid_lines(tmp_path):
    from fim.campaigns.cache_campaign import VALID_PICK_RANGE
    faults = _faultlist(_cache_campaign(tmp_path, "cache_l1d"))
    picks = [f.cache_valid_pick for f in faults]
    assert all(p is not None and 0 <= p < VALID_PICK_RANGE for p in picks)
    assert len(set(picks)) == len(picks)
    assert all(f.cache_set is None and f.cache_way is None for f in faults)
    again = _faultlist(_cache_campaign(tmp_path, "cache_l1d"))
    assert [f.cache_valid_pick for f in again] == picks


def test_all_lines_draws_set_and_way_over_the_whole_array(tmp_path):
    campaign = _cache_campaign(tmp_path, "cache_l1d", cache_lines="all")
    geom = _geometry(campaign)
    faults = _faultlist(campaign)
    assert all(f.cache_valid_pick is None for f in faults)
    assert all(0 <= f.cache_set < geom["n_sets"] and 0 <= f.cache_way < geom["n_ways"]
               and 0 <= f.cache_byte < geom["line_size"] for f in faults)
    # 200 draws reach every way and many sets, not a handful of cells.
    assert {f.cache_way for f in faults} == set(range(geom["n_ways"]))
    assert len({f.cache_set for f in faults}) > geom["n_sets"] // 4


def test_all_lines_keeps_a_stated_set(tmp_path):
    faults = _faultlist(_cache_campaign(tmp_path, "cache_l1d", cache_lines="all", cache_set=3))
    assert {f.cache_set for f in faults} == {3}
    assert len({f.cache_way for f in faults}) > 1


def test_a_stated_slot_draws_only_the_byte(tmp_path):
    faults = _faultlist(_cache_campaign(tmp_path, "cache_l1d", cache_set=3, cache_way=1))
    assert all(f.cache_valid_pick is None and f.cache_set is None and f.cache_byte is not None
               for f in faults)


@pytest.mark.parametrize("target", ["cache_l1d", "ecc_parity_l1d"])
@pytest.mark.parametrize("stated,drawn", [("cache_set", "cache_way"), ("cache_way", "cache_set")])
def test_one_stated_coordinate_draws_the_other(tmp_path, target, stated, drawn):
    """The half of the slot the campaign leaves open comes from its seed, as
    with cache_lines: all, so the faultlist names the cell gem5 hits."""
    faults = _faultlist(_cache_campaign(tmp_path, target, **{stated: 3}))
    assert {getattr(f, stated) for f in faults} == {3}
    assert len({getattr(f, drawn) for f in faults}) > 1
    assert all(f.cache_valid_pick is None and f.cache_byte is not None for f in faults)
    same = _faultlist(_cache_campaign(tmp_path, target, cache_lines="all", **{stated: 3}))
    assert [f.to_dict() for f in faults] == [f.to_dict() for f in same]


def test_one_stated_coordinate_follows_each_swept_level(tmp_path):
    campaign = _cache_campaign(tmp_path, "cache_l1d", cache_level_sweep=["l1d", "l1i"],
                               cache_way=1)
    faults = _faultlist(campaign)
    for level in ("l1d", "l1i"):
        sets = {f.cache_set for f in faults if f.target_name == level}
        assert len(sets) > 1 and max(sets) < _geometry(campaign, level)["n_sets"]


@pytest.mark.parametrize("key,geometry", [("cache_set", "n_sets"), ("cache_way", "n_ways")])
def test_a_slot_is_checked_against_every_swept_level(tmp_path, key, geometry):
    """A slot that only the first level of the sweep has is refused at load."""
    small = {"l1i_size": "4kB", "l1i_assoc": 2, "l1d_size": "32kB", "l1d_assoc": 8}
    from fim.campaigns.base_campaign import CampaignExecutionError
    config = {"cache_level_sweep": ["l1d", "l1i"], "cache_config": small}
    limit = _geometry(_cache_campaign(tmp_path, "cache_l1d", **config), "l1i")[geometry]
    _cache_campaign(tmp_path, "cache_l1d", **{key: limit - 1}, **config)
    with pytest.raises(CampaignExecutionError, match=f"{key}={limit} out of range for l1i"):
        _cache_campaign(tmp_path, "cache_l1d", **{key: limit}, **config)


def test_valid_lines_refuse_a_stated_slot(tmp_path):
    from fim.campaigns.base_campaign import CampaignExecutionError
    with pytest.raises(CampaignExecutionError, match="cache_lines: valid"):
        _cache_campaign(tmp_path, "cache_l1d", cache_lines="valid", cache_set=3)


def _package(tmp_path, version):
    """The hfim-sim-gem5 package of `version`, resolved from its manifest."""
    from fim import __version__
    from fim.core.simulator_manifest import resolve_simulator
    manifest = tmp_path / f"pkg-{version}" / "manifest.yaml"
    manifest.parent.mkdir()
    manifest.write_text(yaml.safe_dump({
        "name": "hfim-sim-gem5", "version": version, "core": ">=1.1,<2",
        "backends": ["gem5"],
        "configs": {"golden": "fim_golden.py", "inject": "fim_inject.py"},
        "runtime": {"docker": {"image": f"hfim-sim-gem5:{version}",
                               "binary": {"gem5": "/opt/gem5.opt"}}},
    }))
    return resolve_simulator({"simulator": f"hfim-sim-gem5@{version}",
                              "simulator_manifest": str(manifest), "runtime": "docker"},
                             __version__)


def test_valid_lines_refuse_a_package_without_the_pick(tmp_path):
    from fim.campaigns.base_campaign import CampaignExecutionError
    campaign = _cache_campaign(tmp_path, "cache_l1d")
    with pytest.raises(CampaignExecutionError,
                       match=r"needs hfim-sim-gem5 23\.2\.0 or newer \(installed: 23\.1\.0\)"):
        campaign._check_simulator(_package(tmp_path, "23.1.0"))


@pytest.mark.parametrize("extra", [{"cache_lines": "all"}, {"cache_set": 3, "cache_way": 1}])
def test_all_lines_and_a_slot_run_on_a_package_without_the_pick(tmp_path, extra):
    campaign = _cache_campaign(tmp_path, "cache_l1d", **extra)
    campaign._check_simulator(_package(tmp_path, "23.1.0"))
    assert all(f.cache_valid_pick is None for f in _faultlist(campaign))


def test_valid_lines_run_on_a_package_with_the_pick(tmp_path):
    campaign = _cache_campaign(tmp_path, "cache_l1d")
    campaign._check_simulator(_package(tmp_path, "23.2.0"))
    campaign._check_simulator(None)   # explicit gem5 paths name no version


def test_setup_checks_the_package_the_controller_resolved(tmp_path, monkeypatch):
    import fim.core
    campaign = _cache_campaign(tmp_path, "cache_l1d")
    package = _package(tmp_path, "23.1.0")

    class Controller:
        simulator = package

        def setup(self, config):
            self.config = config

    class Checked(Exception):
        pass

    seen = []

    def check(simulator):
        seen.append(simulator)
        raise Checked

    monkeypatch.setattr(fim.core, "create_simulator_controller", lambda config: Controller())
    monkeypatch.setattr(campaign, "_bind_golden", lambda: None)
    monkeypatch.setattr(campaign, "_golden_dir", lambda: str(tmp_path))
    monkeypatch.setattr(campaign, "_resolve_elf_path", lambda: str(tmp_path / "fim.elf"))
    monkeypatch.setattr(campaign, "_check_simulator", check)
    with pytest.raises(Checked):
        campaign.setup()
    assert seen == [package]


def test_the_valid_pick_reaches_gem5(tmp_path, stub_gem5_binary):
    sim = _sim({"fault_target": "cache_l1i", "simulator_backend": "gem5"})
    sim.inject_cache_fault("l1i", {"fault_model": "bit_flip", "fault_mask": 8,
                                   "instruction_count": 100, "cache_byte": 5,
                                   "cache_valid_pick": 123456})
    args = _cmdline(tmp_path, sim._pending_fault)
    assert "--cache-valid-pick=123456" in args and "--cache-byte=5" in args, args
    assert not any(a.startswith("--cache-set") for a in args)


def test_the_faultlist_keeps_the_cell(tmp_path):
    from fim.campaigns.base_campaign import FaultSpec as Entry
    entry = Entry(index=0, instruction_count=5, target_type="cache", target_name="l1d",
                  bit_position=3, cache_set=9, cache_way=1, cache_byte=12,
                  cache_valid_pick=77)
    back = Entry.from_dict(entry.to_dict())
    assert (back.cache_set, back.cache_way, back.cache_byte, back.cache_valid_pick) == (9, 1, 12, 77)


def test_a_csv_row_replays_the_cell():
    from fim.campaigns.base_campaign import FaultSpec as Entry
    row = {"injection_id": "4", "instruction_count": "900", "target_type": "cache",
           "target_name": "l1i", "bit_position": "6", "cache_set": "17",
           "cache_way": "1", "cache_byte": "40", "cache_valid_pick": ""}
    spec = Entry.from_csv_row(row)
    assert (spec.cache_set, spec.cache_way, spec.cache_byte, spec.cache_valid_pick) == (17, 1, 40, None)
    with pytest.raises(ValueError, match="outside the cache byte"):
        Entry.from_csv_row(dict(row, bit_position="9"))
    with pytest.raises(ValueError, match="non-integer cache_way"):
        Entry.from_csv_row(dict(row, cache_way="x"))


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


# -- replaying the cell a campaign hit ----------------------------------------

def _hit_row(target="cache_l1d", level="l1d", **extra):
    """One row of a gem5 cache campaign's injections.csv."""
    return {"injection_id": "1", "instruction_count": "1500", "target_type": target,
            "target_name": level, "bit_position": "3", "bit_positions": "3",
            "outcome": "masked", "cache_level": level,
            "set": "0", "way": "1", "block_offset": "12", **extra}


def _replay(campaign, tmp_path, *rows):
    import csv
    path = tmp_path / "injections.csv"
    with open(path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    from fim.campaigns.faultlist_builder import FaultlistBuilder
    return FaultlistBuilder(campaign=campaign, select_point=None, select_target=None,
                            backend_bit_width_cap=lambda t: 8).load_from_csv(str(path))


@pytest.mark.parametrize("target,level", [
    ("cache_l1d", "l1d"), ("cache_l1i", "l1i"), ("cache_l2", "l2"),
    ("ecc_parity_l1d", "l1d"), ("cache_l1d", "l1i")])
def test_a_replayed_row_hits_the_cell_gem5_hit(tmp_path, stub_gem5_binary, target, level):
    extra = {"cache_config": {"l2_size": "256kB", "l2_assoc": 8}} if target == "cache_l2" else {}
    campaign = _cache_campaign(tmp_path, target, **extra)
    fault, = _replay(campaign, tmp_path, _hit_row(target, level))
    assert (fault.target_type, fault.target_name) == ("cache", level)
    assert (fault.cache_set, fault.cache_way, fault.cache_byte, fault.cache_valid_pick) \
        == (0, 1, 12, None)
    sim = _sim({"fault_target": target, "simulator_backend": "gem5"})
    campaign._stage_gem5_fault(sim, target, fault, 1)
    args = _cmdline(tmp_path, sim._pending_fault)
    assert {"--cache-set=0", "--cache-way=1", "--cache-byte=12"} <= set(args), args
    assert not any(a.startswith("--cache-valid-pick") for a in args)


@pytest.mark.parametrize("blank", ["set", "way", "block_offset"])
def test_a_row_without_the_whole_cell_leaves_it_to_the_campaign(tmp_path, blank):
    """The set and way of an older campaign's row are the ones it asked
    for, not a cell gem5 reported, and it has no block_offset."""
    fault, = _replay(_cache_campaign(tmp_path, "cache_l1d"), tmp_path, _hit_row(**{blank: ""}))
    assert (fault.cache_set, fault.cache_way, fault.cache_byte) == (None, None, None)


def test_the_drawn_cell_of_a_row_wins_over_the_one_hit(tmp_path):
    fault, = _replay(_cache_campaign(tmp_path, "cache_l1d"), tmp_path,
                     _hit_row(cache_valid_pick="77", cache_byte="5"))
    assert (fault.cache_set, fault.cache_way, fault.cache_byte, fault.cache_valid_pick) \
        == (None, None, 5, 77)


@pytest.mark.parametrize("theirs,ours", [("ecc_parity_l1d", "cache_l1d"),
                                         ("cache_l1d", "ecc_parity_l1d")])
def test_a_replay_refuses_the_other_array(tmp_path, theirs, ours):
    from fim.campaigns.base_campaign import CampaignSetupError
    with pytest.raises(CampaignSetupError, match=f"replay it with fault: {theirs}"):
        _replay(_cache_campaign(tmp_path, ours), tmp_path, _hit_row(theirs))


def test_an_rtl_cache_row_is_left_as_it_is():
    from fim.campaigns.base_campaign import FaultSpec as Entry
    row = _hit_row(target_name="cpu.dcache.ram0.mem[11]", bit_position="40", bit_positions="40")
    fault = Entry.from_csv_row(row)
    assert (fault.target_type, fault.bit_position, fault.cache_set) == ("cache_l1d", 40, None)


def test_a_merge_keeps_the_cells_and_the_merged_file_replays(tmp_path):
    """A campaign resumed after an upgrade merges rows with a cell and rows
    without one; both replay."""
    import csv
    from fim.analysis.consolidate import consolidate
    old = _hit_row(injection_id="1")
    for column in ("set", "way", "block_offset"):
        del old[column]
    for i, row in enumerate((old, _hit_row(injection_id="2"))):
        d = tmp_path / "injections" / str(i)
        d.mkdir(parents=True)
        with open(d / "injections.csv", "w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(row))
            writer.writeheader()
            writer.writerow(row)
    merged, _, count = consolidate(str(tmp_path))
    assert count == 2
    rows = list(csv.DictReader(open(merged)))
    assert [(r["set"], r["way"], r["block_offset"]) for r in rows] == [("", "", ""), ("0", "1", "12")]
    first, second = _replay(_cache_campaign(tmp_path, "cache_l1d"), tmp_path, *rows)
    assert (first.cache_set, first.cache_way, first.cache_byte) == (None, None, None)
    assert (second.cache_set, second.cache_way, second.cache_byte) == (0, 1, 12)
