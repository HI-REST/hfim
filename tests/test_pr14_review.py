# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Offline review cases for HI-REST/hfim PR 14.

From the review checkout, run PYTHONPATH=. python -m pytest -q <this file>.
For a comparison on main, copy the PR's test_cache_replay.py,
test_gem5_worker_faults.py and test_instruction_budget.py into its tests
directory first. The budget cases read the released package manifest from
a local hfim-sim-gem5 checkout containing ccc63ceb. Set HFIM_SIM_GEM5_SRC
to that checkout if it is outside the audit's parent directory.
"""

import csv
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import yaml

import fim.core
from fim.campaigns import gem5_parallel_runner
from fim.campaigns.base_campaign import CampaignSetupError, FaultSpec, InjectionResult
from fim.campaigns.register_campaign import RegisterCampaign
from fim.core.gem5_controller import GEM5Controller
from fim.core.gem5_simulator import Gem5SimulatorController
from fim.core.hardware_simulator import HardwareSimulatorController
from fim.core.hardware_station import NullConsole, StationLock
from fim.scripts.run_campaign import CampaignRunner
from tests import test_cache_replay, test_gem5_worker_faults, test_instruction_budget, test_run_campaign
from tests.hardware import conftest as hardware_fixtures
from tests.hardware.fakes import FakeBoard, FakeClock


def run_and_record(campaign):
    """Run the campaign loop and intercept the call that would start gem5."""
    calls = []

    def record(controller, *, config_script, outdir, extra_args, timeout, volume_mounts):
        args = {}
        for argument in extra_args:
            key, separator, value = argument.partition("=")
            args[key] = value if separator else True
        calls.append(args)
        out = Path(outdir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "stats.txt").write_text("simInsts 11\n")
        (out / "injection_report.json").write_text(json.dumps({
            "fault_mask": args["--fault-mask"],
            "instruction_count": int(args["--inject-at-instr"]),
        }))
        return subprocess.CompletedProcess([], 0, stdout="", stderr=""), False, 0.1

    def inline_workers(executor, specs):
        return [gem5_parallel_runner._run_one(spec) for spec in specs]

    with patch.object(GEM5Controller, "_run_subprocess", record), patch.object(
            gem5_parallel_runner.GEM5ParallelExecutor, "run", inline_workers):
        results = campaign.run()
    assert len(calls) == len(results) == len(campaign.faultlist)
    return calls, results


def test_decimal_memory_replay_retains_address_with_two_workers(tmp_path):
    path = tmp_path / "memory.csv"
    path.write_text("injection_id,instruction_count,target_type,target_name,bit_position\n"
                    "1,100,memory,4096,2\n2,200,memory,0x1008,2\n")
    campaign = test_gem5_worker_faults._campaign(
        tmp_path, "memory", [FaultSpec(0, 100, "memory", "4096", 2),
                             FaultSpec(1, 200, "memory", "0x1008", 2)],
        target_types=["memory"], memory_start=4096, memory_end=16384, faultlist_csv=str(path))
    campaign.faultlist = campaign._load_faultlist_from_csv(str(path))
    calls, results = run_and_record(campaign)
    assert [int(arg["--fault-target"], 0) for arg in calls] == [int(row.target_name, 0) for row in results]


@pytest.mark.parametrize("workers", [1, 2])
def test_full_system_budget_is_enforced_or_refused(tmp_path, monkeypatch, workers):
    # The hfim-sim-gem5 23.2.0 manifest's names for the full-system scripts.
    manifest = tmp_path / "manifest.yaml"
    manifest.write_text(yaml.safe_dump({
        "name": "hfim-sim-gem5", "version": "23.2.0", "core": ">=1.1,<2",
        "backends": ["gem5"],
        "configs": {"golden": "integration/configs/fim_golden.py",
                    "inject": "integration/configs/fim_inject.py",
                    "golden_d1": "integration/configs/fim_golden_d1.py",
                    "inject_d1": "integration/configs/fim_inject_d1.py"},
        "runtime": {"docker": {"image": "hfim-sim-gem5:23.2.0",
                               "binary": {"gem5": "/opt/hfim-sim-gem5/gem5/build/RISCV/gem5.opt"},
                               "root": "/opt/hfim-sim-gem5"}},
    }))
    monkeypatch.setattr(test_instruction_budget, "_gem5_paths", lambda root: {})
    (tmp_path / "trace.json").write_text(json.dumps({"total_instructions": 1000, "fim_init_icount": 10}))
    checkpoint = tmp_path / "checkpoints"
    checkpoint.mkdir()
    (checkpoint / "m5.cpt").touch()
    try:
        campaign = test_instruction_budget._campaign(
            tmp_path, monkeypatch, hang_icount_factor=2.0, gem5_platform="d1",
            simulator="hfim-sim-gem5@23.2.0", simulator_manifest=str(manifest),
            runtime="docker", num_workers=workers, num_injections=2)
        campaign.setup()
    except CampaignSetupError as error:
        assert "hang_icount_factor" in str(error)
        return
    assert campaign._hang_icount == 2000
    campaign.faultlist = [FaultSpec(i, 100 + i, "register", "x10", 0) for i in range(2)]
    calls, _ = run_and_record(campaign)
    assert [call.get("--max-insts") for call in calls] == ["2000", "2000"]


def test_station_lock_released_after_context_entry(tmp_path, monkeypatch):
    home = hardware_fixtures.hfim_home.__wrapped__(tmp_path, monkeypatch)
    fixture = hardware_fixtures.station.__wrapped__(tmp_path, home)
    path = tmp_path / "campaign.yaml"
    path.write_text(yaml.safe_dump({
        "benchmark": "bench", "seed": 1, "timeout": 10,
        "simulator_backend": "hardware", "board_spec": fixture["board"],
        "elf_path": fixture["elf"], "output_dir": fixture["out"], "golden_dir": fixture["golden"],
        "fault_target": "register", "target_types": ["register"], "target_registers": ["a0"],
        "num_injections": 1, "num_workers": 1, "fault_model": "single_bit_flip",
        "hang_icount_factor": 2.0,
    }))
    station = yaml.safe_load(Path(fixture["board"]).read_text())["hardware"]["station"]
    clock = FakeClock()
    board = FakeBoard(clock)
    controller = HardwareSimulatorController(session_factory=lambda *args: board,
                                             console_factory=lambda spec: NullConsole(),
                                             sleep=clock.sleep, clock=clock)
    monkeypatch.setattr(fim.core, "create_simulator_controller", lambda config: controller)
    campaign = None
    try:
        try:
            campaign = RegisterCampaign(str(path))
            monkeypatch.setattr(campaign, "_bind_golden", lambda: None)
            monkeypatch.setattr(campaign, "_golden_dir", lambda: fixture["golden"])
            with campaign:
                pass
        except CampaignSetupError as error:
            assert "hang_icount_factor" in str(error)
        # Another campaign from this long-lived process must be able to acquire the station.
        with StationLock(station):
            pass
    finally:
        if campaign is not None:
            campaign.teardown()


def cache_round_trip(tmp_path, source, destination):
    paths = test_instruction_budget._gem5_paths(tmp_path)

    def exercise(campaign, plan):
        controller = Gem5SimulatorController()
        controller.setup({**campaign.config, **paths})
        campaign._sim_controller = controller
        campaign._setup_complete = True
        campaign._create_output_directory()
        campaign.faultlist = plan
        return run_and_record(campaign)

    campaign = test_cache_replay._cache_campaign(tmp_path, "cache_l1d", **source)
    original, results = exercise(campaign, test_cache_replay._draw(campaign))
    writer = SimpleNamespace(output_dir=campaign.output_dir, logger=MagicMock(), _save_metadata=lambda rows: None)
    CampaignRunner._save_results(writer, results)
    path = Path(campaign.output_dir) / "injections.csv"
    replay = test_cache_replay._cache_campaign(tmp_path, "cache_l1d", name="replay",
                                              faultlist_csv=str(path), **destination)
    repeated, _ = exercise(replay, replay._load_faultlist_from_csv(str(path)))
    return original, repeated


@pytest.mark.parametrize("source,destination", [
    ({"cache_set": 3, "cache_way": 1}, {}),
    ({}, {"cache_set": 3, "cache_way": 1}),
], ids=["fixed-to-default", "valid-pick-to-fixed"])
def test_cache_csv_retains_the_effective_selector(tmp_path, source, destination):
    try:
        original, repeated = cache_round_trip(tmp_path, source, destination)
    except CampaignSetupError as error:
        # A specific refusal of a conflicting selector is also a safe outcome.
        assert any(key in str(error) for key in ("cache_set", "cache_way", "cache_valid_pick"))
        return
    fields = ("--cache-set", "--cache-way", "--cache-valid-pick", "--cache-byte")
    def selectors(calls):
        return [tuple(call.get(key) for key in fields) for call in calls]
    assert selectors(repeated) == selectors(original)


def test_check_bit_override_survives_replay_or_is_refused(tmp_path):
    try:
        original, repeated = cache_round_trip(tmp_path, {"check_bit_fault": True, "cache_ecc_enabled": True},
                                              {"cache_ecc_enabled": True})
    except CampaignSetupError as error:
        assert any(key in str(error) for key in ("check_bit_fault", "different faults", "family mismatch"))
        return
    assert [call.get("--check-bit-fault", False) for call in repeated] == [
        call.get("--check-bit-fault", False) for call in original]


def test_qemu_per_index_csv_keeps_previous_header(tmp_path):
    config = test_run_campaign.mock_config_path.__wrapped__(str(tmp_path))
    runner = CampaignRunner(config)
    out = tmp_path / "qemu"
    out.mkdir()
    result = InjectionResult(1, 100, "register", "x10", 1, 2, 0)
    campaign = test_run_campaign._single_index_campaign(str(out), result)
    test_run_campaign._run_one_index(runner, campaign, lambda rows: setattr(rows[0], "outcome", "masked"))
    with (out / "injections/0001/injections.csv").open(newline="") as stream:
        header = next(csv.reader(stream))
    assert {"cache_set", "cache_way", "cache_byte", "cache_valid_pick"}.isdisjoint(header), header
