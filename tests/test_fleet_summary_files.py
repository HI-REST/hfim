# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A fleet campaign carries the summary files a sequential one does.

The fan-in writes injections.csv, report.tsv and metadata.json; results.txt
and faultlist.json must also come back from a campaign run on a Server, not
only from the sequential runner.
"""
import csv
import json
import logging
import re
from types import SimpleNamespace

import pytest

from fim.analysis import consolidate as consolidate_module
from fim.analysis.classifier import OutcomeClassifier, outcome_statistics
from fim.analysis.consolidate import consolidate
from fim.analysis.results_txt import write_results_txt
from fim.campaigns.base_campaign import CampaignSetupError, FaultSpec
from fim.campaigns.faultlist_builder import FaultlistBuilder
from fim.scripts.run_campaign import CampaignRunner

CONFIG = {"benchmark": "fibonacci", "seed": 7, "fault_model": "single_bit_flip",
          "num_injections": 4, "target_types": ["register"]}
ROWS = [
    {"injection_id": "1", "target_type": "register", "target_name": "x11",
     "outcome": "timeout", "execution_time": "36.385"},
    {"injection_id": "2", "target_type": "register", "target_name": "x10",
     "outcome": "masked", "execution_time": "2.418"},
    {"injection_id": "3", "target_type": "register", "target_name": "x14",
     "outcome": "masked", "execution_time": "2.405"},
    {"injection_id": "4", "target_type": "register", "target_name": "x14",
     "outcome": "sdc", "execution_time": "2.418"},
]
RAN = {"simulator": "hfim-sim-qemu@9.2.4", "form": "native",
       "qemu_path": "/opt/hfim/sim/hfim-sim-qemu/9.2.4/bin/qemu-system-riscv64",
       "gdb_path": "gdb-multiarch", "machine": "virt", "cpu": "rv64"}


def _tree(out_dir, rows=ROWS, ran=None):
    """The tree the fleet leaves: one one-row CSV per injection."""
    for row in rows:
        index_dir = out_dir / "injections" / row["injection_id"].zfill(4)
        index_dir.mkdir(parents=True)
        with open(index_dir / "injections.csv", "w", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(row))
            writer.writeheader()
            writer.writerow(row)
        if ran:
            (index_dir / "provenance.json").write_text(json.dumps(
                {"campaign_id": "worker-id", "toolchain": {"qemu_resolved": ran}}))


def _sequential(tmp_path, rows=ROWS, ran=None):
    """What the sequential runner writes for the same injections."""
    runner = object.__new__(CampaignRunner)
    runner.output_dir = str(tmp_path)
    runner.campaign_id = "cid"
    runner.config = CONFIG
    runner.logger = logging.getLogger("t")
    runner.classifier = OutcomeClassifier(detection_string="DMR MISMATCH")
    runner.campaign = SimpleNamespace(resolved_simulator=ran)
    runner._save_results_txt([
        SimpleNamespace(outcome=r["outcome"], target_name=r["target_name"], target_core=None,
                        target_cluster=None, target_type=r["target_type"],
                        execution_time=float(r["execution_time"]))
        for r in rows])
    return (tmp_path / "results.txt").read_text()


def _undated(text):
    return re.sub(r"Date:  .*", "Date:", text)


def test_fleet_results_txt_equals_the_sequential_one(tmp_path):
    seq, fleet = tmp_path / "seq", tmp_path / "fleet"
    seq.mkdir()
    _tree(fleet, ran=RAN)
    consolidate(str(fleet), config=CONFIG, campaign_id="cid")
    assert _undated((fleet / "results.txt").read_text()) == _undated(_sequential(seq, ran=RAN))


def test_fleet_results_txt_reads_the_csv_text_fields(tmp_path):
    _tree(tmp_path)
    consolidate(str(tmp_path), config=CONFIG, campaign_id="cid")
    text = (tmp_path / "results.txt").read_text()
    assert "Total:           4 injections\n" in text
    assert "Injection time:  43.6s (0.7m), every row's time added\n" in text
    assert "Duration:" not in text  # the test tree records no times
    assert re.search(r"MASKED\s+2\s+50\.0%", text)
    assert re.search(r"x14\s+1\s+1\s+0\s+0\s+0\s+2", text)


def test_a_short_fleet_campaign_says_so(tmp_path):
    _tree(tmp_path, ROWS[:3])
    consolidate(str(tmp_path), config=CONFIG, campaign_id="cid", expected_count=4)
    assert "Total:           3 injections of 4 submitted (partial)\n" in \
        (tmp_path / "results.txt").read_text()


def test_a_whole_fleet_campaign_does_not_say_partial(tmp_path):
    _tree(tmp_path)
    consolidate(str(tmp_path), config=CONFIG, campaign_id="cid", expected_count=4)
    assert "partial" not in (tmp_path / "results.txt").read_text()


def test_an_unreadable_row_does_not_cost_the_summary(tmp_path):
    """consolidate's stand-in row has no target_name."""
    rows = [{"injection_id": "1", "outcome": "infrastructure_failure"}, *ROWS[1:]]
    write_results_txt(str(tmp_path), "cid", CONFIG, rows,
                      outcome_statistics(r["outcome"] for r in rows))
    assert "Total:           4 injections" in (tmp_path / "results.txt").read_text()


def test_a_failed_summary_does_not_fail_the_campaign(tmp_path, monkeypatch):
    """The closer stamps the campaign failed when consolidate raises, and
    the rows are already merged by then."""
    def boom(*a, **k):
        raise RuntimeError("no summary")
    monkeypatch.setattr(consolidate_module, "write_results_txt", boom)
    _tree(tmp_path)
    merged, _, count = consolidate(str(tmp_path), config=CONFIG, campaign_id="cid")
    assert count == 4 and (tmp_path / "injections.csv").is_file()


def test_no_config_still_gives_a_summary(tmp_path):
    """The closer reads the config best effort, and consolidate names the
    campaign after its directory when it has no id."""
    out = tmp_path / "fibonacci_1"
    _tree(out)
    consolidate(str(out))
    assert "HFIM Campaign Results: fibonacci_1\n" in (out / "results.txt").read_text()


def test_outcome_statistics_is_what_the_classifier_reports():
    outcomes = ["masked", "masked", "sdc", "detected", "crash", "timeout",
                "infrastructure_failure", "made_up"]
    rows = [SimpleNamespace(outcome=o) for o in outcomes]
    classifier = OutcomeClassifier(detection_string="X")
    assert classifier.get_statistics(rows) == outcome_statistics(outcomes)
    assert classifier.get_statistics([]) == outcome_statistics([])
    assert outcome_statistics(outcomes)["unknown"]["count"] == 1


# -- outcomes only some targets produce ---------------------------------------

LATENT = [{"injection_id": str(i + 1), "target_type": "cache", "target_name": f"cache_l{i % 2 + 1}",
           "outcome": o, "execution_time": "1.0"}
          for i, o in enumerate(["masked"] * 3 + ["sdc"] + ["latent_clean"] * 4
                                + ["latent_dirty"] * 2 + ["infrastructure_failure"])]


def _shares(text, prefix=""):
    """{outcome: (count, percentage)} of a printed distribution."""
    found = re.findall(rf"^{prefix}\s*([A-Z_]+)\s*:?\s+(\d+)\s+\(?\s*([\d.]+)%", text, re.M)
    return {name.lower(): (int(n), float(p)) for name, n, p in found}


def _adds_up(shares):
    chip = {k: v for k, v in shares.items() if k not in ("infrastructure_failure", "valid")}
    assert chip["latent_clean"] == (4, 40.0) and chip["latent_dirty"] == (2, 20.0)
    assert sum(n for n, _ in chip.values()) == 10
    assert sum(p for _, p in chip.values()) == pytest.approx(100.0)
    assert shares["infrastructure_failure"][0] == 1


def test_every_fleet_summary_lists_the_target_specific_outcomes(tmp_path):
    _tree(tmp_path, LATENT)
    consolidate(str(tmp_path), config=CONFIG, campaign_id="cid")
    text = (tmp_path / "results.txt").read_text()
    _adds_up(_shares(text.split("OUTCOME DISTRIBUTION")[1].split("TOTAL")[0]))
    # The breakdown's columns add up to its total.
    row = next(l for l in text.splitlines() if l.split()[:1] == ["cache_l1"])
    assert "OTHER" in text and row.split()[1:] == ["2", "0", "0", "0", "0", "3", "6"]
    _adds_up(_shares((tmp_path / "report.tsv").read_text(), "#"))
    metadata = json.loads((tmp_path / "metadata.json").read_text())
    assert metadata["statistics"] == outcome_statistics(r["outcome"] for r in LATENT)


def test_the_sequential_summaries_list_the_target_specific_outcomes(tmp_path, caplog):
    from fim.campaigns.base_campaign import InjectionResult
    rows = []
    for r in LATENT:
        row = InjectionResult(injection_id=int(r["injection_id"]), instruction_count=1,
                              target_type="cache", target_name=r["target_name"],
                              original_value=0, faulty_value=1, bit_position=0)
        row.outcome = r["outcome"]
        rows.append(row)
    runner = object.__new__(CampaignRunner)
    runner.output_dir, runner.campaign_id, runner.config = str(tmp_path), "cid", CONFIG
    runner.logger = logging.getLogger("t")
    runner.classifier = OutcomeClassifier(detection_string="X")
    runner.campaign = SimpleNamespace(resolved_simulator=None)
    runner._save_tsv_report(rows)
    footer = (tmp_path / "report.tsv").read_text()
    assert "# Valid Injections:\t10\n" in footer
    _adds_up(_shares(footer, "#"))
    with caplog.at_level(logging.INFO, logger="t"):
        runner._print_summary(rows)
    _adds_up(_shares("\n".join(r.getMessage() for r in caplog.records)))


def test_a_campaign_without_them_has_no_extra_column(tmp_path):
    _tree(tmp_path)
    consolidate(str(tmp_path), config=CONFIG, campaign_id="cid")
    text = (tmp_path / "results.txt").read_text()
    assert "OTHER" not in text and "LATENT" not in text


# -- faultlist.json -----------------------------------------------------------

def _builder(tmp_path):
    campaign = SimpleNamespace(output_dir=str(tmp_path), campaign_id="process-id",
                               config=CONFIG, logger=logging.getLogger("t"))
    return FaultlistBuilder(campaign, None, None, None)


FAULT = FaultSpec(index=0, instruction_count=606, target_type="register",
                  target_name="x11", bit_position=50)


def test_faultlist_records_the_id_it_is_given(tmp_path):
    _builder(tmp_path).save([FAULT], "shared-id")
    data = json.loads((tmp_path / "faultlist.json").read_text())
    assert data["campaign_id"] == "shared-id" and data["num_injections"] == 1
    assert data["faults"][0]["target_name"] == "x11"


def test_faultlist_keeps_the_process_id_without_one(tmp_path):
    _builder(tmp_path).save([FAULT])
    assert json.loads((tmp_path / "faultlist.json").read_text())["campaign_id"] == "process-id"


def test_faultlist_leaves_no_temporary_file(tmp_path):
    _builder(tmp_path).save([FAULT])
    assert [p.name for p in tmp_path.iterdir()] == ["faultlist.json"]


def _runner(tmp_path, save):
    runner = object.__new__(CampaignRunner)
    runner.output_dir = str(tmp_path)
    runner.logger = logging.getLogger("t")
    runner.campaign = SimpleNamespace(faultlist=[FAULT], _save_faultlist=save)
    return runner


def test_the_first_fleet_index_writes_the_faultlist_under_the_shared_id(tmp_path):
    calls = []
    _runner(tmp_path, lambda faults, campaign_id: calls.append(campaign_id)) \
        ._save_fleet_faultlist("shared-id")
    assert calls == ["shared-id"]


def test_a_later_fleet_index_leaves_the_faultlist_alone(tmp_path):
    (tmp_path / "faultlist.json").write_text("{}")
    calls = []
    _runner(tmp_path, lambda faults, campaign_id: calls.append(campaign_id)) \
        ._save_fleet_faultlist("shared-id")
    assert calls == []


def test_a_faultlist_that_cannot_be_written_does_not_lose_the_injection(tmp_path):
    def refuse(faults, campaign_id):
        raise CampaignSetupError("disk full")
    _runner(tmp_path, refuse)._save_fleet_faultlist("shared-id")   # no exception
