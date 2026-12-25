# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""results.txt's Duration is the campaign's wall time, never the rows' sum.

With N workers the rows' times added are about N times the wall time, so
that sum has its own line (Injection time). Duration comes from
provenance.json and is left out when it is not known: no times recorded,
rows that did not all run in the recorded interval, a fleet whose indices
lack provenance, or a fleet idle long enough to have been resumed.
"""
import csv
import inspect
import json
import logging
from types import SimpleNamespace

from fim.analysis.classifier import OutcomeClassifier
from fim.analysis.consolidate import consolidate
from fim.analysis.results_txt import RESUMED_GAP_S, campaign_wall_seconds, fleet_span
from fim.scripts.run_campaign import CampaignRunner

CONFIG = {"benchmark": "mmult", "seed": 42, "fault_model": "single_bit_flip",
          "target_types": ["register"]}


def _rows(n, seconds=2.5):
    return [SimpleNamespace(injection_id=i + 1, outcome="masked", target_core=None,
                            target_cluster=None, target_name="x10", target_type="register",
                            execution_time=seconds, error_message=None)
            for i in range(n)]


def _provenance(out, started, completed, done, failed=0):
    (out / "provenance.json").write_text(json.dumps({"execution": {
        "started_at": started, "completed_at": completed,
        "injections_completed": done, "injections_failed": failed}}))


def _write(out, rows, workers=1, config=None):
    runner = object.__new__(CampaignRunner)
    runner.output_dir = str(out)
    runner.campaign_id = "c"
    runner.config = dict(config or CONFIG, num_workers=workers)
    runner.campaign = SimpleNamespace(elf_path=None, resolved_simulator=None)
    runner.logger = logging.getLogger("t")
    runner.classifier = OutcomeClassifier(detection_string="DMR MISMATCH")
    runner._save_results_txt(rows)
    return (out / "results.txt").read_text()


def _line(text, label):
    found = [l.strip() for l in text.splitlines() if l.strip().startswith(label)]
    return found[0] if found else None


def test_four_workers_duration_is_the_wall_time_and_the_sum_its_own_line(tmp_path):
    # 200 rows of 2.5 s on 4 workers: 500 s added, 2 min 5 s of wall time.
    _provenance(tmp_path, "2026-12-22T13:45:40Z", "2026-12-22T13:47:45Z", 200)
    text = _write(tmp_path, _rows(200), workers=4)
    assert _line(text, "Duration:") == "Duration:        125s (2.1m)"
    assert _line(text, "Injection time:") == \
        "Injection time:  500.0s (8.3m), every row's time added over 4 workers"
    assert _line(text, "Avg per inject:") == "Avg per inject:  2.50s"


def test_one_worker_names_no_workers(tmp_path):
    _provenance(tmp_path, "2026-12-22T13:43:38Z", "2026-12-22T13:47:45Z", 4, failed=1)
    text = _write(tmp_path, _rows(5, 49.4))
    assert _line(text, "Duration:") == "Duration:        247s (4.1m)"
    assert _line(text, "Injection time:") == \
        "Injection time:  247.0s (4.1m), every row's time added"


def test_no_provenance_gives_no_duration(tmp_path):
    text = _write(tmp_path, _rows(4), workers=4)
    assert _line(text, "Duration:") is None
    assert _line(text, "Injection time:").startswith("Injection time:  10.0s")
    assert _line(text, "Avg per inject:") == "Avg per inject:  2.50s"


def test_provenance_without_times_gives_no_duration(tmp_path):
    (tmp_path / "provenance.json").write_text(json.dumps({"campaign_id": "c"}))
    assert campaign_wall_seconds(str(tmp_path), 4) is None
    (tmp_path / "provenance.json").write_text("not json")
    assert campaign_wall_seconds(str(tmp_path), 4) is None
    _provenance(tmp_path, "2026-12-22T13:47:45Z", "2026-12-22T13:45:40Z", 4)
    assert campaign_wall_seconds(str(tmp_path), 4) is None  # ends before it starts


def test_rows_not_all_from_the_recorded_run_give_no_duration(tmp_path):
    """Resumed, sequential: the manifest counts the rows of one run, and the
    results hold more (or fewer) rows than that run produced."""
    _provenance(tmp_path, "2026-12-22T13:45:40Z", "2026-12-22T13:47:45Z", 120)
    text = _write(tmp_path, _rows(200), workers=4)
    assert _line(text, "Duration:") is None
    assert _line(text, "Injection time:") is not None


def test_fleet_span_overlaps_parallel_indices():
    span = fleet_span([("2026-12-22T10:00:00Z", "2026-12-22T10:00:30Z"),
                       ("2026-12-22T10:00:05Z", "2026-12-22T10:00:40Z"),
                       ("2026-12-22T10:00:42Z", "2026-12-22T10:01:10Z")])
    assert span == {"started_at": "2026-12-22T10:00:00Z",
                    "completed_at": "2026-12-22T10:01:10Z", "longest_idle_s": 2.0}
    assert fleet_span([("2026-12-22T10:00:00Z", None)]) is None
    assert fleet_span([]) is None


def _fleet(out, spans):
    for i, (start, end) in enumerate(spans, 1):
        index = out / "injections" / f"{i:04d}"
        index.mkdir(parents=True)
        row = {"injection_id": str(i), "target_type": "register", "target_name": "x10",
               "outcome": "masked", "execution_time": "30.0"}
        with open(index / "injections.csv", "w", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(row))
            writer.writeheader()
            writer.writerow(row)
        if start is not None:
            (index / "provenance.json").write_text(json.dumps(
                {"campaign_id": "c", "execution": {"started_at": start, "completed_at": end}}))


def test_fleet_duration_is_the_span_of_its_indices(tmp_path):
    _fleet(tmp_path, [("2026-12-22T10:00:00Z", "2026-12-22T10:00:30Z"),
                      ("2026-12-22T10:00:01Z", "2026-12-22T10:00:31Z"),
                      ("2026-12-22T10:00:31Z", "2026-12-22T10:01:01Z")])
    consolidate(str(tmp_path), config=dict(CONFIG, num_workers=4), campaign_id="c")
    text = (tmp_path / "results.txt").read_text()
    assert _line(text, "Duration:") == "Duration:        61s (1.0m)"
    # A fleet runs one job per injection: num_workers is not what ran.
    assert _line(text, "Injection time:") == \
        "Injection time:  90.0s (1.5m), every row's time added"
    fleet = json.loads((tmp_path / "provenance.json").read_text())["fleet"]
    assert fleet["started_at"] == "2026-12-22T10:00:00Z"
    assert fleet["completed_at"] == "2026-12-22T10:01:01Z"


def test_a_resumed_fleet_gives_no_duration(tmp_path):
    """A job reclaimed after its worker died runs long after the others: the
    span from first to last index includes the time nothing ran."""
    _fleet(tmp_path, [("2026-12-22T10:00:00Z", "2026-12-22T10:00:30Z"),
                      ("2026-12-22T10:00:01Z", "2026-12-22T10:00:31Z"),
                      ("2026-12-22T10:40:00Z", "2026-12-22T10:40:30Z")])
    consolidate(str(tmp_path), config=CONFIG, campaign_id="c")
    fleet = json.loads((tmp_path / "provenance.json").read_text())["fleet"]
    assert fleet["longest_idle_s"] > RESUMED_GAP_S
    text = (tmp_path / "results.txt").read_text()
    assert _line(text, "Duration:") is None
    assert _line(text, "Injection time:").startswith("Injection time:  90.0s")


def test_a_fleet_with_indices_lacking_provenance_gives_no_duration(tmp_path):
    _fleet(tmp_path, [("2026-12-22T10:00:00Z", "2026-12-22T10:00:30Z"),
                      (None, None),
                      ("2026-12-22T10:00:31Z", "2026-12-22T10:01:01Z")])
    consolidate(str(tmp_path), config=CONFIG, campaign_id="c")
    assert _line((tmp_path / "results.txt").read_text(), "Duration:") is None


def test_an_older_fleet_manifest_gives_no_duration(tmp_path):
    (tmp_path / "provenance.json").write_text(json.dumps(
        {"fleet": {"indices_with_provenance": 3, "consistent": True}}))
    assert campaign_wall_seconds(str(tmp_path), 3) is None


def test_the_runner_writes_results_txt_after_provenance_json():
    """Duration reads provenance.json's end time, so the runner writes
    results.txt once provenance.json is saved."""
    source = inspect.getsource(CampaignRunner.run)
    assert source.index("self.provenance.save(") < source.index("self._save_results_txt(")


def test_an_auto_timeout_is_written_without_a_unit(tmp_path):
    # timeout: auto has no number of seconds, so no "s" after it.
    for stated in (None, "auto"):
        config = dict(CONFIG, timeout=stated) if stated else CONFIG
        text = _write(tmp_path, _rows(2), config=config)
        assert _line(text, "Timeout:") == "Timeout:         auto"
