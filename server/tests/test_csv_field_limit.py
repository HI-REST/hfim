# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A long injections.csv cell is an injection outcome, not a dead campaign."""

import csv

import pytest

from hfim_server.worker.agent import _read_single_row


def _write_row(path, detail: str) -> None:
    with open(path, "w", newline="") as fh:
        writer = csv.DictWriter(
            fh, fieldnames=["injection_id", "outcome", "sdc_details"])
        writer.writeheader()
        writer.writerow({
            "injection_id": 149, "outcome": "sdc", "sdc_details": detail,
        })


def _outcome(row, rc: int) -> str:
    """The same choice inject() makes after _read_single_row."""
    return (row.get("outcome") if row else None) or (
        "error" if rc else "infrastructure_failure")


def test_long_sdc_row_keeps_its_outcome(tmp_path):
    detail = "result[0]: expected 2, got 2148533280; " * 5000
    assert len(detail) > 131072
    path = tmp_path / "injections.csv"
    _write_row(path, detail)
    previous = csv.field_size_limit()
    try:
        row = _read_single_row(str(path))
    finally:
        csv.field_size_limit(previous)
    assert row is not None
    assert row["sdc_details"] == detail
    assert _outcome(row, rc=0) == "sdc"


def test_field_still_over_the_limit_is_one_injection(tmp_path, monkeypatch):
    import hfim_server.csv_fields as csv_fields
    monkeypatch.setattr(csv_fields, "INJECTIONS_CSV_FIELD_LIMIT", 80)
    path = tmp_path / "injections.csv"
    _write_row(path, "x" * 200)
    previous = csv.field_size_limit()
    try:
        row = _read_single_row(str(path))
    finally:
        csv.field_size_limit(previous)
    assert row is None
    assert _outcome(row, rc=0) == "infrastructure_failure"


def test_missing_csv_is_none(tmp_path):
    assert _read_single_row(str(tmp_path / "missing.csv")) is None


def test_faultlist_rowcount_reads_a_prior_injections_csv_with_a_long_detail(
        tmp_path):
    """A replay of a prior injections.csv is counted, not a gateway 500."""
    from hfim_server.api.snapshot import faultlist_rowcount

    detail = "result[0]: expected 2, got 2148533280; " * 5000
    assert len(detail) > 131072
    path = tmp_path / "injections.csv"
    _write_row(path, detail)
    previous = csv.field_size_limit()
    csv.field_size_limit(64)
    try:
        assert faultlist_rowcount(str(path)) == 1
    finally:
        csv.field_size_limit(previous)
