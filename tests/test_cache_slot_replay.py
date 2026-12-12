# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A replayed cache faultlist takes each row's cache_set and cache_way,
else the campaign's: a row that names the other coordinate keeps running,
and a row left with one coordinate is refused before the first run."""

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from fim.core.gem5_controller import GEM5Controller
from fim.scripts.run_campaign import CampaignRunner
from tests.hardware.fakes import write_elf


def _replay(tmp_path, monkeypatch, plan_rows, yaml_way):
    """A gem5 cache campaign with cache_set: 3 that replays `plan_rows`,
    and the list of (set, way, byte) of its gem5 launches, filled by
    `record`, the launcher to patch in."""
    elf = write_elf(str(tmp_path / "bench.elf"))
    for name in ("gem5.opt", "fim_inject.py", "fim_golden.py"):
        (tmp_path / name).touch()
    plan = tmp_path / "plan.csv"
    plan.write_text(
        "injection_id,instruction_count,target_type,target_name,bit_position,cache_way,cache_byte\n"
        + plan_rows)
    (tmp_path / "trace.json").write_text(json.dumps({"total_instructions": 1000, "fim_init_icount": 5}))
    config = {
        "benchmark": "bench", "seed": 3, "simulator_backend": "gem5", "fault": "cache_l1d",
        "fault_model": "single_bit_flip", "num_injections": 2, "num_workers": 1, "timeout": 10,
        "elf_path": elf, "output_dir": str(tmp_path / "out"), "golden_dir": str(tmp_path),
        "gem5_binary": str(tmp_path / "gem5.opt"), "inject_config": str(tmp_path / "fim_inject.py"),
        "golden_config": str(tmp_path / "fim_golden.py"), "faultlist_csv": str(plan), "cache_set": 3,
    }
    if yaml_way is not None:
        config["cache_way"] = yaml_way
    path = tmp_path / "campaign.yaml"
    path.write_text(yaml.safe_dump(config))
    launched = []

    def record(controller, *, config_script, outdir, extra_args, timeout, volume_mounts):
        args = dict(arg.split("=", 1) for arg in extra_args if "=" in arg)
        launched.append(tuple(args.get(key) for key in ("--cache-set", "--cache-way", "--cache-byte")))
        out = Path(outdir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "stats.txt").write_text("simInsts 11\n")
        (out / "injection_report.json").write_text(json.dumps({
            "instruction_count": int(args["--inject-at-instr"]), "fault_mask": args["--fault-mask"],
        }))
        return subprocess.CompletedProcess([], 0, "", ""), False, 0.01

    monkeypatch.setenv("HFIM_INDEX_URL", "off")
    monkeypatch.setenv("HFIM_HOME", str(tmp_path / "home"))
    return CampaignRunner(str(path))._create_campaign(), launched, record


@pytest.mark.parametrize("yaml_way", [None, 0], ids=["way-from-csv", "paired-yaml-control"])
def test_existing_generic_cache_replay_uses_the_effective_slot(tmp_path, monkeypatch, yaml_way):
    campaign, launched, record = _replay(tmp_path, monkeypatch,
                                 "1,100,cache,l1d,2,1,7\n2,200,cache,l1d,3,2,9\n", yaml_way)
    with patch.object(campaign, "_bind_golden"), patch.object(campaign, "_golden_dir", return_value=str(tmp_path)):
        monkeypatch.setattr(GEM5Controller, "_run_subprocess", record)
        try:
            campaign.setup()
            campaign.faultlist = campaign.build_faultlist()
            results = campaign.run()
            assert [r.error_message for r in results] == [None, None]
            assert launched == [("3", "1", "7"), ("3", "2", "9")]
        finally:
            campaign.teardown()


def test_a_replay_row_without_the_other_coordinate_is_refused(tmp_path, monkeypatch):
    campaign, launched, record = _replay(tmp_path, monkeypatch,
                                 "1,100,cache,l1d,2,1,7\n2,200,cache,l1d,3,,9\n", None)
    with patch.object(campaign, "_bind_golden"), patch.object(campaign, "_golden_dir", return_value=str(tmp_path)):
        monkeypatch.setattr(GEM5Controller, "_run_subprocess", lambda *a, **k: launched.append(a))
        try:
            campaign.setup()
            with pytest.raises(Exception, match="faultlist_csv injection_id 2: cache_set alone does not name a slot"):
                campaign.run()
            assert launched == []
        finally:
            campaign.teardown()
