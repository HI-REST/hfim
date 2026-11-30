# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Offline tests for sampling_with_replacement: drawing each complete fault
at most once, in generation and in faultlist_csv replay."""

import csv
import json
import logging
from unittest.mock import Mock

import pytest

from fim.campaigns.base_campaign import (
    BaseCampaign, CampaignSetupError, FaultSpec,
)
from fim.utils.config import (
    ConfigValidationError,
    apply_defaults,
    expand_batch,
    load_config,
    validate_config,
)
from fim.utils.prng import SeededPRNG


class _Campaign(BaseCampaign):
    def inject_fault(self, *args, **kwargs):
        raise NotImplementedError

    def _select_injection_target(self):
        raise NotImplementedError


class _FixedPRNG:
    def randint(self, _low, _high):
        return 0


def _campaign(config, points, targets, prng=None):
    campaign = _Campaign.__new__(_Campaign)
    campaign.config = {
        "benchmark": "test_benchmark",
        "seed": 42,
        "num_injections": 2,
        "bit_width": 4,
        "multi_bit_count": 1,
        "injection_mode": "icount",
        **config,
    }
    campaign.logger = logging.getLogger("sampling-tests")
    campaign.prng = prng or _FixedPRNG()
    campaign.window_hits = {}
    campaign._select_injection_point = lambda: next(points)
    campaign._select_injection_target = lambda: next(targets)
    return campaign


def _write_faultlist(path, rows):
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    return str(path)


def _csv_row(injection_id, *, target_type="register", target_name="x10",
             bit_position=2, bit_positions="", instruction_count=10,
             hit_instance=0):
    return {
        "injection_id": injection_id,
        "instruction_count": instruction_count,
        "target_type": target_type,
        "target_name": target_name,
        "bit_position": bit_position,
        "bit_positions": bit_positions,
        "hit_instance": hit_instance,
    }


def _valid_config_text(extra=""):
    return f"""
benchmark: test_benchmark
seed: 42
num_injections: 2
target_types: [register]
target_registers: [x10]
fault_model: single_bit_flip
timeout: 10
{extra}
"""


def _stream(faults):
    return [
        (f.instruction_count, f.target_type, f.target_name, f.bit_position,
         f.bit_positions, f.hit_instance)
        for f in faults
    ]


def _seeded_campaign(**config):
    campaign = _campaign(config, points=iter(()), targets=iter(()),
                         prng=SeededPRNG(42))
    campaign._select_injection_point = lambda: campaign.prng.randint(100, 110)
    campaign._select_injection_target = lambda: (
        "register", campaign.prng.choice(["x10", "x11"]))
    campaign.config["num_injections"] = 5
    return campaign


def test_default_sampling_is_unchanged_by_the_option():
    implicit = _stream(_seeded_campaign()._generate_faultlist())
    explicit = _stream(_seeded_campaign(
        sampling_with_replacement=True)._generate_faultlist())
    assert implicit == explicit
    assert len(implicit) == 5


def test_false_draws_distinct_complete_faults_from_a_small_support():
    campaign = _seeded_campaign(sampling_with_replacement=False, bit_width=1)
    campaign.config["num_injections"] = 20
    faults = campaign._generate_faultlist()
    assert [f.index for f in faults] == list(range(20))
    assert len({(f.instruction_count, f.target_name) for f in faults}) == 20


def test_false_allows_same_bit_at_another_instruction():
    campaign = _campaign(
        {"sampling_with_replacement": False},
        points=iter([10, 11]),
        targets=iter([("register", "a0"), ("register", "x10")]),
    )
    faults = campaign._generate_faultlist()
    assert [f.bit_position for f in faults] == [0, 0]
    assert [f.instruction_count for f in faults] == [10, 11]


def test_false_treats_a_register_alias_as_the_same_fault():
    campaign = _campaign(
        {"sampling_with_replacement": False},
        points=iter([10, 10, 11]),
        targets=iter([("register", "a0"), ("register", "x10"),
                      ("register", "x10")]),
    )
    faults = campaign._generate_faultlist()
    assert [f.instruction_count for f in faults] == [10, 11]


def test_false_bounds_rejection_when_support_cannot_supply_another_fault():
    campaign = _campaign(
        {"sampling_with_replacement": False, "bit_width": 1},
        points=iter([10] * 2000),
        targets=iter([("register", "x10")] * 2000),
    )
    with pytest.raises(CampaignSetupError, match="bounded rejection limit"):
        campaign._generate_faultlist()


def test_csv_replay_rejects_canonical_multibit_duplicates_only_when_false(tmp_path):
    rows = [
        _csv_row(1, target_name="a0", bit_position=3,
                 bit_positions="3;7", instruction_count=10),
        _csv_row(2, target_name="x10", bit_position=3,
                 bit_positions="7;3", instruction_count=10),
    ]
    path = _write_faultlist(tmp_path / "faults.csv", rows)
    campaign = _campaign(
        {"sampling_with_replacement": False, "faultlist_csv": path},
        points=iter(()), targets=iter(()),
    )
    with pytest.raises(CampaignSetupError, match="duplicate complete faults"):
        campaign._load_faultlist_from_csv(path)

    campaign.config = {**campaign.config, "sampling_with_replacement": True}
    assert len(campaign._load_faultlist_from_csv(path)) == 2


def test_csv_identity_includes_bit_set_instruction_and_hit_instance(tmp_path):
    rows = [
        _csv_row(1, target_name="x10", bit_position=3,
                 bit_positions="3;7", instruction_count=10, hit_instance=0),
        _csv_row(2, target_name="a0", bit_position=3,
                 bit_positions="7;3", instruction_count=11, hit_instance=0),
        _csv_row(3, target_name="x10", bit_position=3,
                 bit_positions="3;7", instruction_count=10, hit_instance=1),
        _csv_row(4, target_name="x10", bit_position=3,
                 bit_positions="3;6", instruction_count=10, hit_instance=0),
        _csv_row(5, target_type="memory", target_name="16", bit_position=3,
                 bit_positions="3;7", instruction_count=10, hit_instance=0),
    ]
    path = _write_faultlist(tmp_path / "faults.csv", rows)
    campaign = _campaign({"sampling_with_replacement": False},
                         points=iter(()), targets=iter(()))
    assert len(campaign._load_faultlist_from_csv(path)) == 5


@pytest.mark.parametrize("value", ['"false"', "0", "1", '"yes"'])
def test_sampling_option_requires_real_yaml_boolean(tmp_path, value):
    path = tmp_path / "config.yaml"
    path.write_text(_valid_config_text(f"sampling_with_replacement: {value}\n"))
    with pytest.raises(ConfigValidationError, match="sampling_with_replacement"):
        load_config(str(path))


def test_sampling_option_defaults_to_true(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(_valid_config_text())
    assert load_config(str(path))["sampling_with_replacement"] is True


def test_batch_entry_can_override_sampling_default():
    expanded = expand_batch({
        "defaults": {"sampling_with_replacement": True},
        "campaigns": [
            {"benchmark": "first", "sampling_with_replacement": False},
            {"benchmark": "second"},
        ],
    })
    assert expanded[0]["sampling_with_replacement"] is False
    assert expanded[1]["sampling_with_replacement"] is True
    for campaign in expanded:
        validate_config(apply_defaults({
            **campaign,
            "seed": 1,
            "num_injections": 1,
            "target_types": ["register"],
            "target_registers": ["x10"],
            "fault_model": "single_bit_flip",
            "timeout": 10,
        }))


def test_false_rejects_post_generation_random_retargeting():
    base = {
        "benchmark": "test",
        "seed": 1,
        "num_injections": 1,
        "target_types": ["memory"],
        "fault_model": "single_bit_flip",
        "timeout": 10,
        "sampling_with_replacement": False,
    }
    fallback = apply_defaults({
        **base,
        "memory_start": 4096,
        "memory_end": 8192,
        "memory_random_fallback": True,
    })
    with pytest.raises(ConfigValidationError, match="memory_random_fallback"):
        validate_config(fallback)

    stack_live = apply_defaults({
        **base,
        "section": ".stack-live",
        "injection_mode": "breakpoint",
    })
    with pytest.raises(ConfigValidationError, match="live stack address"):
        validate_config(stack_live)


def test_sampling_mode_is_recorded_in_metadata_faultlist_and_provenance(tmp_path):
    from fim.scripts.run_campaign import CampaignRunner
    from fim.utils.provenance import CampaignProvenance

    runner = CampaignRunner.__new__(CampaignRunner)
    runner.output_dir = str(tmp_path)
    runner.campaign_id = "sampling-test"
    runner.config_path = "campaign.yaml"
    runner.config = {
        "benchmark": "test",
        "seed": 1,
        "num_injections": 2,
        "sampling_with_replacement": False,
        "fault_model": "single_bit_flip",
        "target_types": ["register"],
    }
    runner.classifier = Mock()
    runner.classifier.get_statistics.return_value = {}
    runner.logger = Mock()
    runner._build_target_block = lambda _results: None
    runner._save_metadata([])
    metadata = json.loads((tmp_path / "metadata.json").read_text())
    assert metadata["sampling_with_replacement"] is False

    fault_campaign = _campaign({"sampling_with_replacement": False},
                               points=iter(()), targets=iter(()))
    fault_campaign.output_dir = str(tmp_path)
    fault_campaign.campaign_id = "sampling-test"
    fault_campaign._save_faultlist([FaultSpec(0, 10, "register", "x10", bit_position=2)])
    saved = json.loads((tmp_path / "faultlist.json").read_text())
    assert saved["sampling_with_replacement"] is False

    provenance = CampaignProvenance(
        campaign_id="sampling-test",
        config=runner.config,
        config_path=str(tmp_path / "missing.yaml"),
        elf_path=str(tmp_path / "missing.elf"),
    )
    assert provenance.finalize()["parameters"]["sampling_with_replacement"] is False
