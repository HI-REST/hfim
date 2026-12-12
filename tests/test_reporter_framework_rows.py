# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The HTML report accounts for every row, framework failures included."""

import csv
import json
import re

from fim.analysis.classifier import outcome_statistics
from fim.analysis.reporter import generate_report
from pathlib import Path
from fim.analysis.reporter import CampaignReporter


def _campaign(tmp_path, outcomes):
    cdir = tmp_path / "c1"
    cdir.mkdir()
    stats = outcome_statistics(outcomes)
    (cdir / "metadata.json").write_text(json.dumps({
        "campaign_id": "c1", "benchmark": "b", "seed": 1,
        "target_types": ["register"], "statistics": stats,
    }))
    with open(cdir / "injections.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["injection_id", "outcome"])
        w.writeheader()
        for i, o in enumerate(outcomes):
            w.writerow({"injection_id": i, "outcome": o})
    return stats


def _chart(html):
    labels = json.loads(re.search(r"const chartLabels = (\[.*?\]);", html).group(1))
    values = json.loads(re.search(r"const chartValues = (\[.*?\]);", html).group(1))
    return dict(zip(labels, values))


def test_report_chart_sums_to_total_with_infrastructure_failure(tmp_path):
    outcomes = ["masked", "masked", "sdc", "infrastructure_failure", "unknown",
                "latent_clean"]
    stats = _campaign(tmp_path, outcomes)
    html = open(generate_report("c1", str(tmp_path))).read()
    chart = _chart(html)
    assert sum(chart.values()) == stats["total"] == len(outcomes)
    assert chart["INFRASTRUCTURE_FAILURE"] == 1
    assert chart["LATENT_CLEAN"] == 1
    # The summary cards name the framework rows and both denominators.
    assert "Infrastructure failure" in html
    assert "of 4 valid runs" in html
    assert "of 6 runs" in html


def test_html_legacy_percentages_match_displayed_denominator(tmp_path):
    # HFIM v1.9.0 OutcomeClassifier.get_statistics divided by total for every outcome.
    d = tmp_path / "old"
    d.mkdir()
    from fim.analysis.classifier import Outcome
    stats = {o.value: {"count":0, "percentage":0.0} for o in Outcome}
    stats.update(total=2, masked={"count":1,"percentage":50.0},
                 unknown={"count":1,"percentage":50.0}, dmr_effectiveness=0.0)
    (d / "metadata.json").write_text(json.dumps({"statistics": stats}))
    (d / "injections.csv").write_text("injection_id,outcome\n1,masked\n2,unknown\n")
    html = Path(CampaignReporter("old",str(tmp_path)).generate_report()).read_text()
    card = [line.strip() for line in html.splitlines() if "% of 1 valid" in line]
    print("legacy report silicon card:", card)
    assert "50.0% of 1 valid runs" not in html
