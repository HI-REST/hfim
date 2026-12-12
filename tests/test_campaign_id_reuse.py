# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A full run refuses a campaign ID whose results directory already holds
a run, instead of writing over it and keeping the earlier run's files."""

import os
from unittest.mock import Mock, patch

import pytest

from fim.scripts.run_campaign import CampaignRunner, CampaignRunnerError

from tests.test_run_campaign import mock_config_path, temp_dir  # noqa: F401
import csv
import json
from pathlib import Path
from types import SimpleNamespace
import yaml
from fim.campaigns.base_campaign import FaultSpec, InjectionResult
from fim.scripts import run_campaign
from tests.test_run_campaign import mock_golden_data  # noqa: F401


def _runner(config_path, out_dir):
    runner = CampaignRunner(config_path)
    c = Mock()
    c.campaign_id = "c1"
    c.output_dir = out_dir
    c.setup.side_effect = lambda: os.makedirs(out_dir, exist_ok=True)
    runner._create_campaign = Mock(return_value=c)
    return runner, c


def test_full_run_refuses_an_occupied_campaign_id(mock_config_path, temp_dir):  # noqa: F811
    cwd = os.getcwd()
    os.chdir(temp_dir)
    try:
        out = os.path.join(temp_dir, "results", "c1")
        old = os.path.join(out, "injections", "0002")
        os.makedirs(old)
        with open(os.path.join(old, "uart.txt"), "w") as f:
            f.write("earlier run\n")
        runner, c = _runner(mock_config_path, out)
        with pytest.raises(CampaignRunnerError, match="already holds"):
            runner.run(shared_campaign_id="c1")
        c.setup.assert_not_called()
        # The earlier run is untouched.
        with open(os.path.join(old, "uart.txt")) as f:
            assert f.read() == "earlier run\n"
    finally:
        os.chdir(cwd)


def test_full_run_accepts_a_prepared_empty_tree(mock_config_path, temp_dir):  # noqa: F811
    """A server creates results/<id>/injections/ before the run starts."""
    cwd = os.getcwd()
    os.chdir(temp_dir)
    try:
        out = os.path.join(temp_dir, "results", "c1")
        os.makedirs(os.path.join(out, "injections"))
        runner, c = _runner(mock_config_path, out)
        c.setup.side_effect = RuntimeError("stop after the check")
        with pytest.raises(CampaignRunnerError, match="stop after the check"):
            runner.run(shared_campaign_id="c1")
        c.setup.assert_called_once()
    finally:
        os.chdir(cwd)


def offline_runner(config_path, root, reg="x10", setup=None):
    """Use real results writers. No controller is created or invoked."""
    runner = run_campaign.CampaignRunner(config_path)
    out = Path(root) / "results/c1"
    spec = FaultSpec(0, 100, "register", reg, 0)
    result = InjectionResult(1, 100, "register", reg, 1, 0, 0)
    result.uart_output = "Test output\n"
    result.completed, result.crashed, result.exit_code = True, False, 0
    campaign = Mock()
    campaign.campaign_id = "c1"
    campaign.output_dir = str(out)
    campaign.setup.side_effect = setup or (lambda: out.mkdir(parents=True, exist_ok=True))
    campaign.elf_path = "missing.elf"
    campaign.resolved_simulator = None
    campaign.golden_binding = None
    campaign.lifecycle = None
    campaign.faultlist = [spec]
    campaign.build_faultlist.return_value = [spec]
    campaign._run_single_injection_from_spec.return_value = result
    campaign._run_gem5_campaign.return_value = [result]
    runner._create_campaign = Mock(return_value=campaign)
    return runner


def test_overlapping_full_runs_cannot_replace_the_other_runs_csv(
        mock_config_path, mock_golden_data, temp_dir, monkeypatch):
    # Deterministic scheduling: pause A in setup, let B run to completion,
    # then resume A. This is the interval between the directory check and
    # the first file A writes. The directory is deliberately pre-created,
    # as a server is allowed to do.
    monkeypatch.chdir(temp_dir)
    out = Path(temp_dir) / "results/c1"
    (out / "injections").mkdir(parents=True)
    b = offline_runner(mock_config_path, temp_dir, "x11")
    seen = []

    def advance_b():
        try:
            b.run(shared_campaign_id="c1")
        except run_campaign.CampaignRunnerError as exc:
            seen.append(str(exc))
        else:
            with (out / "injections.csv").open() as f:
                seen.append(next(csv.DictReader(f))["target_name"])

    a = offline_runner(mock_config_path, temp_dir, "x10", setup=advance_b)
    a.run(shared_campaign_id="c1")
    with (out / "injections.csv").open() as f:
        last = next(csv.DictReader(f))["target_name"]
    print("B's result before A resumed:", seen, "final target:", last)
    assert seen != ["x11"] or last == "x11"


def test_whole_campaign_redelivery_can_finish_after_faultlist_is_written(
        mock_config_path, mock_golden_data, temp_dir, monkeypatch):
    # The server's own job runner: skipped where the server is not installed.
    pytest.importorskip("hfim_server")
    from hfim_server.v1 import jobs
    from hfim_server.v1.ledger import V1Ledger
    monkeypatch.chdir(temp_dir)
    # Use the same backend-to-job-shape decision as a real submission.
    from hfim_server.v1.api import _job_shape
    cfg = {"benchmark":"test_benchmark", "simulator_backend":"gem5", "seed":42,
           "num_injections":1, "fault_model":"single_bit_flip", "timeout":30,
           "target_types":["register"], "target_registers":["x10"], "output_dir":"results"}
    Path(mock_config_path).write_text(yaml.safe_dump(cfg))
    assert _job_shape(cfg) == "campaign"
    # A worker died after writing its plan and before updating the ledger.
    ledger = V1Ledger(":memory:")
    camp = dict(campaign_id="c1", config_path=Path(mock_config_path).name,
                output_dir="results", job_shape="campaign")
    ledger.create("s1", "m", "w", "hash", {}, {}, "direct", [camp])
    ledger.set_campaign("c1", state="running")
    assert ledger.job_start("c1-campaign", "s1", "c1", "campaign", None)
    root = Path(temp_dir) / "results/c1"
    root.mkdir(parents=True)
    (root / "faultlist.json").write_text(json.dumps({"campaign_id":"c1","seed":42,
        "faults":[FaultSpec(0,100,"register","x10",0).to_dict()]}))
    ctx = SimpleNamespace(ledger=ledger, sid="s1", sub={"member": "m"}, run=Path(temp_dir),
                          env=lambda: {}, cancelled=lambda: False, log_line=lambda *_: None,
                          state=lambda *a, **k: None)
    messages = []
    def run_job(job, _, on_line, cancelled):
        cid = job["extra_args"][job["extra_args"].index("--campaign-id") + 1]
        try:
            offline_runner(job["config_path"], temp_dir).run(shared_campaign_id=cid)
        except run_campaign.CampaignRunnerError as exc:
            on_line(str(exc))
            messages.append(str(exc))
            return 1
        return 0
    with patch.object(jobs, "maybe_finish"):
        jobs.whole_campaign(SimpleNamespace(_run_job=run_job), ctx, {"campaign_id":"c1"})
    state = ledger.campaign("c1")["state"]
    print("redelivered whole Campaign Job:", state, messages)
    assert state == "succeeded"


def test_normal_reruns_get_distinct_ids_and_keep_both_csvs(
        mock_config_path,mock_golden_data,temp_dir,monkeypatch):
    from fim.campaigns.register_campaign import RegisterCampaign
    monkeypatch.chdir(temp_dir)
    outputs = []
    for reg in ("x10","x11"):
        runner = offline_runner(mock_config_path,temp_dir,reg)
        c = runner._create_campaign()
        c.campaign_id = RegisterCampaign(mock_config_path).campaign_id
        path = Path(temp_dir)/"results"/c.campaign_id
        c.output_dir = str(path)
        c.setup.side_effect = lambda folder=path: folder.mkdir(parents=True,exist_ok=True)
        assert runner.run() == c.campaign_id
        outputs.append(path/"injections.csv")
    assert outputs[0] != outputs[1]
    for output,expected in zip(outputs,("x10","x11")):
        with output.open() as f:
            assert next(csv.DictReader(f))["target_name"] == expected


def test_the_claim_is_released_when_its_holder_dies(tmp_path):
    """A run that died leaves no claim behind: the kernel drops the lock,
    so a retry is not blocked by it (only by results the run wrote)."""
    import subprocess
    import sys
    from fim.scripts.run_campaign import _claim_campaign_dir
    out = tmp_path / "results" / "c1"
    code = ("import os, sys\n"
            "from fim.scripts.run_campaign import _claim_campaign_dir\n"
            f"_claim_campaign_dir({str(out)!r})\n"
            "os._exit(0)\n")
    subprocess.run([sys.executable, "-c", code], check=True, timeout=30)
    fd = _claim_campaign_dir(str(out))
    with pytest.raises(CampaignRunnerError, match="another run"):
        _claim_campaign_dir(str(out))
    os.close(fd)
