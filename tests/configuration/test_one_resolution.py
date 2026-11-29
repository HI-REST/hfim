# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""One resolution per run.

`hfim run` resolves the campaign once, writes it to
.hfim/local/resolved/<campaign>-<digest>.json and pins it; run_golden and
run_campaign take it with --resolved. Every load of the campaign in the run
returns that resolution, so an edit of the file after the run started
reaches no process, and a job planned with one digest refuses another.
"""

import json
import shutil
import sys
from pathlib import Path

import pytest
import yaml

from fim.core.configuration import resolver
from fim.utils.config import ConfigValidationError, load_config

FIXTURE = Path(__file__).with_name("fixtures") / "resolution_repo"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    dst = tmp_path / "repo"
    shutil.copytree(FIXTURE, dst)
    monkeypatch.chdir(dst)
    for var in ("OPTFLAG", "HFIM_RUNTIME", "HFIM_RESULTS_STORE"):
        monkeypatch.delenv(var, raising=False)
    yield dst
    resolver.unpin()


def _edit(path: Path, **changes):
    data = yaml.safe_load(path.read_text())
    data.update(changes)
    path.write_text(yaml.safe_dump(data))


def test_hfim_run_resolves_once_and_no_process_sees_a_later_edit(repo):
    from fim.cli import _resolve_for_run
    from fim.campaigns.register_campaign import RegisterCampaign
    from fim.scripts.run_campaign import CampaignRunner
    path = _resolve_for_run("campaigns/register.yaml", ["--workers", "3"])
    written = json.loads(Path(path).read_text())
    assert Path(path).parent == repo / ".hfim" / "local" / "resolved"
    assert written["values"]["seed"] == 7 and written["values"]["num_workers"] == 3

    _edit(repo / "campaigns" / "register.yaml", seed=99)
    assert load_config("campaigns/register.yaml")["seed"] == 7
    runner = CampaignRunner("campaigns/register.yaml", options={"num_workers": 3})
    assert runner.config["seed"] == 7
    assert RegisterCampaign("campaigns/register.yaml").config["seed"] == 7
    resolver.unpin()
    assert load_config("campaigns/register.yaml")["seed"] == 99


def test_a_process_reads_the_runs_resolution(repo, monkeypatch):
    """run_campaign --resolved: the file is not resolved again."""
    config = resolver.resolve("campaigns/register.yaml")
    out = resolver.write_resolved(config, "campaigns/register.yaml", str(repo / "r.json"))
    _edit(repo / "campaigns" / "register.yaml", seed=99)
    again, campaign = resolver.read_resolved(out)
    assert again["seed"] == 7 and again.digest == config.digest
    assert campaign.endswith("campaigns/register.yaml")


def test_a_tampered_resolution_is_refused(repo):
    config = resolver.resolve("campaigns/register.yaml")
    out = Path(resolver.write_resolved(config, "campaigns/register.yaml", str(repo / "r.json")))
    data = json.loads(out.read_text())
    data["values"]["seed"] = 8
    out.write_text(json.dumps(data))
    with pytest.raises(resolver.ResolvedFileError, match="does not match its values"):
        resolver.read_resolved(str(out))
    data["values"]["seed"] = 7
    data["schema_version"] = 999
    out.write_text(json.dumps(data))
    with pytest.raises(resolver.ResolvedFileError, match="Key Schema version 999"):
        resolver.read_resolved(str(out))


def test_a_job_planned_with_another_digest_refuses(repo, monkeypatch, capsys):
    from fim.scripts import run_campaign
    monkeypatch.setattr(sys, "argv", ["run_campaign", "campaigns/register.yaml",
                                      "--config-digest", "sha256:" + "0" * 64])
    with pytest.raises(SystemExit) as e:
        run_campaign.main()
    assert e.value.code == 1
    assert "refused before any injection" in capsys.readouterr().err


def test_a_command_option_against_the_pinned_resolution_is_refused(repo):
    resolver.pin("campaigns/register.yaml", resolver.resolve("campaigns/register.yaml"))
    with pytest.raises(ConfigValidationError, match="one run has one configuration"):
        load_config("campaigns/register.yaml", {"num_workers": 5})
