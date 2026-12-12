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


@pytest.fixture(autouse=True)
def _csv_limit_restored():
    """csv.field_size_limit is process-wide; whatever a test here or the
    merge sets, the next test starts from the limit it had before."""
    previous = csv.field_size_limit()
    yield
    csv.field_size_limit(previous)


def _unreadable(path: Path) -> None:
    """A cell over INJECTIONS_CSV_FIELD_LIMIT, the floor every reader
    raises the limit to: csv raises on it on every supported Python (a NUL
    byte stopped raising in 3.11)."""
    from fim.analysis.csv_io import INJECTIONS_CSV_FIELD_LIMIT
    path.write_text("injection_id,outcome,sdc_details\n2,masked,"
                    + "x" * (INJECTIONS_CSV_FIELD_LIMIT + 1) + "\n")


def test_an_unreadable_index_keeps_its_diagnostic_in_the_merge(tmp_path):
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
    _unreadable(bad / "injections.csv")
    consolidate(str(fleet), config={"num_injections": 2})
    header, rows = _read(fleet / "injections.csv")
    assert "error_message" in header
    stand_in = [r for r in rows if r["outcome"] == "infrastructure_failure"]
    assert len(stand_in) == 1 and stand_in[0]["error_message"]


def test_an_all_unreadable_fleet_keeps_the_core_schema(tmp_path):
    """When no index could be read, the merged header is still the core
    injections.csv schema, plus the stand-ins' diagnostics."""
    from fim.analysis.consolidate import _CSV_CORE_COLUMNS
    fleet = tmp_path / "fleet"
    for i in (1, 2):
        d = fleet / "injections" / str(i)
        d.mkdir(parents=True)
        _unreadable(d / "injections.csv")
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


LONG_DETAIL = "result[0]: expected 2, got 9; " * 7000  # 210000 characters


@pytest.mark.parametrize("limit_before", [64, 131072])
def test_a_merge_reads_the_long_row_whatever_limit_was_set_before(tmp_path, limit_before):
    """Another test or caller left a low limit: the merge still reads a
    long sdc_details cell as an SDC with its full detail, reads a cell over
    the floor as an infrastructure_failure, and leaves the limit at least
    at the floor."""
    from fim.analysis.csv_io import INJECTIONS_CSV_FIELD_LIMIT
    csv.field_size_limit(limit_before)
    out, tally, _ = consolidate(str(_fleet(tmp_path / "long", 1, LONG_DETAIL)),
                                config={"num_injections": 1})
    assert tally == {"sdc": 1}
    assert csv.field_size_limit() >= INJECTIONS_CSV_FIELD_LIMIT
    with open(out, newline="") as fh:
        assert list(csv.DictReader(fh))[0]["sdc_details"] == LONG_DETAIL

    csv.field_size_limit(limit_before)
    over = tmp_path / "over" / "injections" / "0001"
    over.mkdir(parents=True)
    _unreadable(over / "injections.csv")
    _, tally, _ = consolidate(str(tmp_path / "over"), config={"num_injections": 1})
    assert tally == {"infrastructure_failure": 1}


def _fleet(root: Path, n: int, detail: str = "") -> Path:
    for i in range(1, n + 1):
        d = root / "injections" / f"{i:04d}"
        d.mkdir(parents=True)
        with (d / "injections.csv").open("w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(("injection_id", "outcome", "sdc_details"))
            w.writerow((i, "sdc", detail) if detail and i == n else (i, "masked", ""))
    return root


def test_overlapping_merges_keep_each_others_limit(tmp_path, monkeypatch):
    """Two merges of independent fleets in one process, overlapping: the
    short one finishes while the long one has yet to read its 210 KB
    sdc_details cell. The long one still reads it as an SDC with its full
    detail: no merge lowers the limit under another."""
    import glob as glob_module
    import threading
    import fim.analysis.consolidate as consolidate_module

    detail = LONG_DETAIL
    assert len(detail) > 131072
    short = _fleet(tmp_path / "short", 2)
    long = _fleet(tmp_path / "long", 3, detail)

    # Force the overlap at each merge's glob, inside its read scope: the
    # short merge enters first, the long one enters while it is open, and
    # the long one reads only after the short one has returned.
    short_in, long_in, short_done = (threading.Event() for _ in range(3))
    real_glob = glob_module.glob

    def gated_glob(pattern, *args, **kwargs):
        if pattern.startswith(str(short)):
            short_in.set()
            assert long_in.wait(30)
        elif pattern.startswith(str(long)):
            long_in.set()
            assert short_done.wait(30)
        return real_glob(pattern, *args, **kwargs)

    monkeypatch.setattr(consolidate_module.glob, "glob", gated_glob)
    results = {}

    def merge(name, root, n):
        try:
            results[name] = consolidate(str(root), config={"num_injections": n})
        finally:
            if name == "short":
                short_done.set()

    from fim.analysis.csv_io import INJECTIONS_CSV_FIELD_LIMIT
    csv.field_size_limit(131072)  # Python's default
    first = threading.Thread(target=merge, args=("short", short, 2))
    first.start()
    assert short_in.wait(30)
    second = threading.Thread(target=merge, args=("long", long, 3))
    second.start()
    first.join(60)
    second.join(60)
    assert not first.is_alive() and not second.is_alive()
    assert csv.field_size_limit() >= INJECTIONS_CSV_FIELD_LIMIT

    assert results["short"][1] == {"masked": 2}
    out, tally, count = results["long"]
    assert tally == {"masked": 2, "sdc": 1}
    with open(out, newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert rows[2]["outcome"] == "sdc" and rows[2]["sdc_details"] == detail
