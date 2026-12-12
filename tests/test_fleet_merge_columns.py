# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The fleet merge reads one injections.csv per index. A file written by
the campaign runner's own writer drops the columns empty in that file, and
an index can also be unreadable. The merge keeps the core schema and every
column some index recorded, in the order a single-process run writes them,
so the merged file equals the single-process one."""

from __future__ import annotations

import csv
from pathlib import Path

import pytest
import yaml

from fim.analysis.classifier import OutcomeClassifier
from fim.analysis.consolidate import consolidate
from fim.campaigns.base_campaign import InjectionResult
from fim.scripts.run_campaign import CampaignRunner


def _runner(tmp_path: Path) -> CampaignRunner:
    path = tmp_path / "campaign.yaml"
    path.write_text(yaml.safe_dump({
        "benchmark": "test", "simulator_backend": "gem5",
        "fault_target": "cache_l1d", "fault_model": "single_bit_flip",
        "seed": 7, "num_injections": 3, "timeout": 5,
    }))
    runner = CampaignRunner(str(path))
    runner.campaign_id = "merge"
    runner.classifier = OutcomeClassifier(golden_output="OK")
    return runner


def _rows():
    a = InjectionResult(1, 10, "cache_l1d", "l1d", 0, 1, 0)
    a.uart_output, a.exit_code = "OK", 0
    a.actual_pc = 0x1000
    b = InjectionResult(2, 20, "cache_l1d", "l1d", 0, 2, 1)
    b.uart_output, b.exit_code = "OK", 0
    b.error_message = "infrastructure failure: observation unavailable"
    c = InjectionResult(3, 30, "cache_l1d", "l1d", 0, 4, 2)
    c.uart_output, c.exit_code = "Bad", 0
    c.set, c.way = 3, 0
    return [a, b, c]


def _read(path: Path):
    with path.open(newline="") as fh:
        reader = csv.DictReader(fh)
        return list(reader.fieldnames), list(reader)


@pytest.mark.parametrize("order", [(1, 2, 3), (3, 2, 1), (2, 3, 1)])
def test_merge_keeps_every_column_an_index_recorded(tmp_path, order):
    runner = _runner(tmp_path)
    rows = _rows()
    runner._apply_classification(rows)

    # The single-process reference: the whole campaign through one writer.
    single = tmp_path / "single"
    single.mkdir()
    runner.output_dir = str(single)
    runner._save_results(rows)
    want_header, want_rows = _read(single / "injections.csv")
    assert {"actual_pc", "error_message", "set", "way"} <= set(want_header)

    # The fleet: one file per index, written in the given order (the
    # merge's glob order follows the directory, not the index).
    fleet = tmp_path / "fleet"
    for i in order:
        d = fleet / "injections" / str(i)
        d.mkdir(parents=True)
        runner.output_dir = str(d)
        runner._save_results([rows[i - 1]])
    consolidate(str(fleet), config={"num_injections": 3})
    got_header, got_rows = _read(fleet / "injections.csv")

    assert got_header == want_header
    for g, w in zip(got_rows, want_rows):
        for col in ("actual_pc", "error_message", "set", "way", "outcome"):
            assert g[col] == w[col], col


def _unreadable(path: Path, monkeypatch) -> None:
    """A cell over the reader's field limit: csv raises on it on every
    supported Python (a NUL byte stopped raising in 3.11)."""
    import fim.analysis.csv_io as csv_io
    monkeypatch.setattr(csv_io, "INJECTIONS_CSV_FIELD_LIMIT", 64)
    path.write_text("injection_id,outcome,sdc_details\n2,masked," + "x" * 200 + "\n")


def test_an_unreadable_index_keeps_its_diagnostic_in_the_merge(tmp_path, monkeypatch):
    """An index whose CSV cannot be read becomes a stand-in row carrying an
    error_message. Its columns are part of the merge like any written row,
    even when every readable index pruned error_message."""
    runner = _runner(tmp_path)
    ok = _rows()[0]
    runner._apply_classification([ok])
    fleet = tmp_path / "fleet"
    good = fleet / "injections" / "0001"
    good.mkdir(parents=True)
    runner.output_dir = str(good)
    runner._save_results([ok])
    assert "error_message" not in _read(good / "injections.csv")[0]
    bad = fleet / "injections" / "0002"
    bad.mkdir(parents=True)
    _unreadable(bad / "injections.csv", monkeypatch)
    consolidate(str(fleet), config={"num_injections": 2})
    header, rows = _read(fleet / "injections.csv")
    assert "error_message" in header
    stand_in = [r for r in rows if r["outcome"] == "infrastructure_failure"]
    assert len(stand_in) == 1 and stand_in[0]["error_message"]


def test_an_all_unreadable_fleet_keeps_the_core_schema(tmp_path, monkeypatch):
    """When no index could be read, the merged header is still the core
    injections.csv schema, plus the stand-ins' diagnostics."""
    from fim.analysis.consolidate import _CSV_CORE_COLUMNS
    fleet = tmp_path / "fleet"
    for i in (1, 2):
        d = fleet / "injections" / str(i)
        d.mkdir(parents=True)
        _unreadable(d / "injections.csv", monkeypatch)
    consolidate(str(fleet), config={"num_injections": 2})
    header, rows = _read(fleet / "injections.csv")
    assert set(_CSV_CORE_COLUMNS) <= set(header)
    assert "error_message" in header
    assert [c for c in header if c in _CSV_CORE_COLUMNS] == [
        c for c in InjectionResult.csv_columns() if c in _CSV_CORE_COLUMNS]
    assert [r["outcome"] for r in rows] == ["infrastructure_failure"] * 2


def test_an_empty_fleet_writes_the_core_schema(tmp_path):
    from fim.analysis.consolidate import _CSV_CORE_COLUMNS
    fleet = tmp_path / "fleet"
    (fleet / "injections").mkdir(parents=True)
    consolidate(str(fleet), config={"num_injections": 0})
    header, rows = _read(fleet / "injections.csv")
    assert set(_CSV_CORE_COLUMNS) <= set(header) and rows == []


@pytest.mark.parametrize("readable", [True, False])
def test_the_merge_leaves_the_process_csv_limit_as_it_found_it(tmp_path, monkeypatch, readable):
    """consolidate reads long cells under a raised limit, and gives the
    process its own limit back afterwards, also when an index is unreadable."""
    previous = csv.field_size_limit(131072)  # Python's default
    try:
        _merge_one(tmp_path, monkeypatch, readable)
        assert csv.field_size_limit() == 131072
    finally:
        csv.field_size_limit(previous)


def _merge_one(tmp_path, monkeypatch, readable):
    fleet = tmp_path / "fleet"
    d = fleet / "injections" / "1"
    d.mkdir(parents=True)
    if readable:
        (d / "injections.csv").write_text("injection_id,outcome\n1,masked\n")
    else:
        _unreadable(d / "injections.csv", monkeypatch)
    consolidate(str(fleet), config={"num_injections": 1})
