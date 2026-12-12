# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Ctrl-C during a campaign saves the injections that finished. Those rows
must carry the outcomes a completed campaign gives them: the same
classifier and the same outcome overrides (cache ECC, tag parity,
endurance), not the classifier alone."""

from __future__ import annotations

import csv
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from fim.analysis.classifier import OutcomeClassifier
from fim.campaigns.base_campaign import InjectionResult
from fim.scripts import run_campaign
from fim.scripts.run_campaign import CampaignRunner


def _config(tmp_path: Path) -> Path:
    path = tmp_path / "campaign.yaml"
    path.write_text(yaml.safe_dump({
        "benchmark": "test", "simulator_backend": "gem5",
        "fault_target": "cache_l1d", "fault_model": "single_bit_flip",
        "seed": 7, "num_injections": 5, "timeout": 5,
    }))
    return path


def _rows():
    """Finished cache rows whose output equals the golden, each with the
    device evidence of one override."""
    evidence = [
        {"cache_ecc_engaged": True, "cache_ecc_detected_bits": 2},     # detected
        {"cache_ecc_engaged": True, "cache_evicted_unread": True,
         "cache_evicted_dirty": True},                                   # latent_dirty
        {"cache_ecc_engaged": True, "ecc_false_correct": True},         # ecc_false_correct
        {"tag_fault_engaged": True, "tag_verdict_snapshot": "tag_false_hit"},
        {"endurance_failed": True},                                      # stuck_after_wear
    ]
    rows = []
    for i, ev in enumerate(evidence, 1):
        r = InjectionResult(i, 10 * i, "cache_l1d", "l1d", 0, 1, 0)
        r.uart_output, r.exit_code, r.completed = "OK", 0, True
        for k, v in ev.items():
            setattr(r, k, v)
        rows.append(r)
    return rows


def _outcomes(path: Path):
    with path.open(newline="") as fh:
        return [row["outcome"] for row in csv.DictReader(fh)]


def test_interrupted_save_keeps_the_override_outcomes(tmp_path, monkeypatch):
    config = _config(tmp_path)

    # The normal path: a completed campaign classifies and writes.
    done = CampaignRunner(str(config))
    done.campaign_id = "done"
    done.classifier = OutcomeClassifier(golden_output="OK")
    done.output_dir = str(tmp_path / "done")
    Path(done.output_dir).mkdir()
    rows = _rows()
    done._classify_outcomes(rows)
    done._save_results(rows)
    expected = _outcomes(tmp_path / "done" / "injections.csv")
    assert expected == ["detected", "latent_dirty", "ecc_false_correct",
                        "tag_false_hit", "stuck_after_wear"]

    # The interrupted path: the real main() catches Ctrl-C mid-campaign
    # and saves the rows that finished.
    out = tmp_path / "interrupted"
    out.mkdir()

    def run(self, *args, **kwargs):
        self.campaign_id = "interrupted"
        self.output_dir = str(out)
        self.classifier = OutcomeClassifier(golden_output="OK")
        self.campaign = SimpleNamespace(results=_rows())
        raise KeyboardInterrupt

    monkeypatch.setattr(CampaignRunner, "run", run)
    monkeypatch.setattr(sys, "argv", ["run_campaign", str(config)])
    with pytest.raises(SystemExit) as exc:
        run_campaign.main()
    assert exc.value.code == 130
    assert _outcomes(out / "injections.csv") == expected
