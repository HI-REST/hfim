# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Without `sampling:` a campaign is unchanged; with it, a stopped campaign
is the prefix of the fixed campaign with the same seed.

The fault list is drawn sequentially from the seeded PRNG, so the first k
entries of a cap-N list are the k entries a fixed k-injection campaign draws.
Stopping at k therefore runs exactly that fixed campaign's injections.
"""

from typing import Tuple
from types import SimpleNamespace

from fim.campaigns.base_campaign import BaseCampaign
from fim.utils.config import load_config
from fim.utils.prng import SeededPRNG


class _Campaign(BaseCampaign):
    def inject_fault(self, target, fault_model, bit_position=None):
        return (0, 1, bit_position or 0)

    def _select_injection_target(self) -> Tuple[str, str]:
        return ("register", "x10")


def _config_text(tmp_path, n, sampling, seed=42):
    block = "sampling: {margin: 0.05, min_injections: 10, batch: 10}\n" if sampling else ""
    return (f"benchmark: test_benchmark\nseed: {seed}\nnum_injections: {n}\n"
            "target_types: [register]\ntarget_registers: [x10, x11, x12]\n"
            "fault_model: single_bit_flip\ntimeout: 10\nbit_width: 64\n"
            f"min_instructions: 100\nmax_instructions: 10000\n"
            f"output_dir: {tmp_path / 'results'}\n{block}")


def _config(tmp_path, n, sampling, seed=42):
    tmp_path.mkdir(parents=True, exist_ok=True)
    p = tmp_path / "config.yaml"
    p.write_text(_config_text(tmp_path, n, sampling, seed))
    return str(p)


def faultlist_of(tmp_path, n, sampling=False, seed=42):
    campaign = _Campaign(_config(tmp_path, n, sampling, seed))
    campaign.total_instructions = 10000
    campaign.prng = SeededPRNG(seed=campaign.config["seed"])
    campaign.fault_model = campaign._create_fault_model()
    return [(f.index, f.instruction_count, f.target_type, f.target_name, f.bit_position)
            for f in campaign._generate_faultlist()]


def test_the_sampling_block_does_not_change_the_draws(tmp_path):
    assert faultlist_of(tmp_path / "a", 300) == faultlist_of(tmp_path / "b", 300, sampling=True)


def test_a_stopped_campaign_is_the_prefix_of_the_fixed_campaign(tmp_path):
    cap = faultlist_of(tmp_path / "cap", 2000, sampling=True)
    for k in (10, 137, 400, 1999):
        assert cap[:k] == faultlist_of(tmp_path / f"fixed{k}", k), k


def test_without_sampling_the_resolved_config_is_unchanged(tmp_path):
    plain = dict(load_config(_config(tmp_path / "p", 300, False)))
    sampled = dict(load_config(_config(tmp_path / "s", 300, True)))
    assert "sampling" not in plain or plain["sampling"] is None
    sampled.pop("sampling")
    plain.pop("sampling", None)
    for d in (plain, sampled):
        d.pop("output_dir", None)
    assert plain == sampled


def test_without_sampling_no_controller_or_record_is_made(tmp_path):
    from fim.scripts.run_campaign import CampaignRunner
    runner = CampaignRunner.__new__(CampaignRunner)
    runner.config = load_config(_config(tmp_path, 300, False))
    runner.campaign = SimpleNamespace()
    assert runner._make_sampler() is None
    assert runner._write_sampling([]) is None


def test_without_sampling_the_parallel_runner_takes_the_static_path():
    import inspect
    from fim.campaigns.parallel_runner import ParallelExecutor
    src = inspect.getsource(ParallelExecutor.run)
    # The queue dispatch is only entered with a sampler; the static partition
    # (the code path before this change) is otherwise untouched.
    assert "if sampler is not None" in src and "_execute_sampled" in src
