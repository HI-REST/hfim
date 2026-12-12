# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A gem5 cache campaign's injections.csv replays the same faults.

The faultlist is drawn by a real CacheCampaign, run through the gem5 loop
with a stub controller, written by the runner's own CSV writer and loaded
back as a faultlist_csv. Each replayed fault must be the drawn one: its
instant, level, bits and cell (set, way, byte, valid-line pick). No gem5
starts.
"""

from __future__ import annotations

import csv
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import yaml

from fim.campaigns.base_campaign import CampaignSetupError
from fim.core.simulator_controller import InjectionRun
from fim.scripts.run_campaign import CampaignRunner

FIM_REPO = Path(__file__).resolve().parents[1]
BOARD = FIM_REPO / "fim" / "configs" / "boards" / "xuantie_c906.yaml"


def _cache_campaign(tmp_path, target, name="campaign", **extra):
    from fim.campaigns.cache_campaign import CacheCampaign
    from fim.utils.prng import SeededPRNG
    cfg = {
        "benchmark": "fibonacci_riscv64", "elf_path": str(FIM_REPO / "fim.elf"),
        "seed": 7, "num_injections": 6, "num_workers": 1,
        "fault_model": "single_bit_flip", "target_types": [target], "fault_target": target,
        "timeout": 60, "injection_mode": "timer", "checkpoint_locations": ["main"],
        "output_dir": str(tmp_path / name), "golden_dir": str(tmp_path),
        "board_spec": str(BOARD), "simulator_backend": "gem5",
        "continue_on_error": True, **extra,
    }
    if target.startswith("ecc_parity_"):
        cfg["cache_ecc_enabled"] = True
    path = tmp_path / f"{name}.yaml"
    path.write_text(yaml.safe_dump(cfg))
    campaign = CacheCampaign(str(path))
    campaign.prng = SeededPRNG(seed=7)
    return campaign


def _draw(campaign):
    from fim.campaigns.faultlist_builder import FaultlistBuilder
    return FaultlistBuilder(
        campaign=campaign,
        select_point=lambda: campaign.prng.randint(1000, 2000),
        select_target=campaign._select_injection_target,
        backend_bit_width_cap=lambda t: 8,
    ).generate()


def _injections_csv(tmp_path, campaign, faults):
    """Run `faults` through the gem5 loop and write injections.csv as the
    runner does."""
    (tmp_path / "m5out").mkdir(exist_ok=True)
    sim = MagicMock()
    sim.last_output_dir.return_value = str(tmp_path / "m5out")
    sim.last_observed_state.return_value = None
    sim.honours_drawn_core = False
    sim.continue_and_wait.return_value = InjectionRun(
        output="ok", exit_code=0, timed_out=False, crashed=False, execution_time=0.1)
    campaign._sim_controller = sim
    campaign._setup_complete = True
    campaign._create_output_directory()
    campaign.faultlist = faults
    results = campaign.run()
    runner = SimpleNamespace(output_dir=campaign.output_dir,
                             logger=MagicMock(), _save_metadata=lambda results: None)
    CampaignRunner._save_results(runner, results)
    return Path(campaign.output_dir) / "injections.csv"


def _fault(spec):
    return (spec.index, spec.instruction_count, spec.target_name, spec.bit_position,
            spec.bit_positions, spec.cache_set, spec.cache_way, spec.cache_byte,
            spec.cache_valid_pick)


@pytest.mark.parametrize("target,extra", [
    ("cache_l1d", {}),
    ("cache_l1i", {"cache_lines": "all"}),
    ("cache_l1d", {"cache_set": 3, "cache_way": 1}),
    ("ecc_parity_l1d", {}),
    ("cache_l1d", {"multi_bit_count": 2}),
])
def test_an_injections_csv_replays_the_drawn_faults(tmp_path, target, extra):
    drawn = _draw(_cache_campaign(tmp_path, target, **extra))
    path = _injections_csv(tmp_path, _cache_campaign(tmp_path, target, **extra), drawn)
    replay = _cache_campaign(tmp_path, target, name="replay", faultlist_csv=str(path), **extra)
    replayed = replay._load_faultlist_from_csv(str(path))
    # The row records the cell gem5 was given: a stated slot fills the
    # coordinates the draw left to the campaign.
    for f in drawn:
        for key in ("cache_set", "cache_way"):
            if getattr(f, key) is None and key in extra:
                setattr(f, key, extra[key])
    assert [_fault(f) for f in replayed] == [_fault(f) for f in drawn]


def test_the_csv_keeps_the_drawn_cell(tmp_path):
    drawn = _draw(_cache_campaign(tmp_path, "cache_l1d"))
    path = _injections_csv(tmp_path, _cache_campaign(tmp_path, "cache_l1d"), drawn)
    rows = list(csv.DictReader(open(path)))
    assert [int(r["cache_byte"]) for r in rows] == [f.cache_byte for f in drawn]
    assert [int(r["cache_valid_pick"]) for r in rows] == [f.cache_valid_pick for f in drawn]


@pytest.mark.parametrize("written,replayed", [
    ("ecc_parity_l1d", "cache_l1d"),
    ("cache_l1d", "ecc_parity_l1d"),
])
def test_a_row_replays_only_its_own_fault_kind(tmp_path, written, replayed):
    path = _injections_csv(tmp_path, _cache_campaign(tmp_path, written),
                           _draw(_cache_campaign(tmp_path, written)))
    replay = _cache_campaign(tmp_path, replayed, name="replay", faultlist_csv=str(path))
    with pytest.raises(CampaignSetupError, match=f"{written} row.*{replayed} campaign"):
        replay._load_faultlist_from_csv(str(path))


def test_a_cache_row_without_its_byte_is_refused(tmp_path):
    """A row written before HFIM recorded the cell names no byte: replaying
    it would leave the byte to gem5, not repeat the fault."""
    path = tmp_path / "old.csv"
    path.write_text("injection_id,instruction_count,target_type,target_name,bit_position,set,way\n"
                    "1,1500,cache_l1d,l1d,3,,\n")
    replay = _cache_campaign(tmp_path, "cache_l1d", name="replay", faultlist_csv=str(path))
    with pytest.raises(CampaignSetupError, match="names no cache_byte"):
        replay._load_faultlist_from_csv(str(path))


def test_other_gem5_targets_stay_refused(tmp_path):
    path = tmp_path / "tag.csv"
    path.write_text("injection_id,instruction_count,target_type,target_name,bit_position\n"
                    "1,1500,cache_tag,cache_tag,3\n")
    replay = _cache_campaign(tmp_path, "cache_l1d", name="replay", faultlist_csv=str(path))
    with pytest.raises(CampaignSetupError, match="target_type"):
        replay._load_faultlist_from_csv(str(path))


def test_a_check_bit_row_replays_where_the_check_bits_are_faulted(tmp_path):
    """check_bit_fault: true on a cache_l1d campaign faults the check bits;
    its rows say so, and replay in an ecc_parity_l1d campaign."""
    source = _cache_campaign(tmp_path, "cache_l1d", check_bit_fault=True, cache_ecc_enabled=True)
    path = _injections_csv(tmp_path, source, _draw(_cache_campaign(
        tmp_path, "cache_l1d", name="draw", check_bit_fault=True, cache_ecc_enabled=True)))
    rows = list(csv.DictReader(open(path)))
    assert {r["cache_check_bit"] for r in rows} == {"True"}
    replay = _cache_campaign(tmp_path, "ecc_parity_l1d", name="replay", faultlist_csv=str(path))
    assert len(replay._load_faultlist_from_csv(str(path))) == len(rows)


def test_a_register_row_keeps_the_columns_it_had():
    from fim.campaigns.base_campaign import CACHE_REPLAY_COLUMNS, InjectionResult
    row = InjectionResult(1, 100, "register", "x10", 1, 2, 0).to_dict()
    assert not set(CACHE_REPLAY_COLUMNS) & set(row)
