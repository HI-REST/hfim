# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""A fleet campaign writes one injections.csv per index with the campaign
runner's own writer, which drops the columns empty in that file. The merge
must keep every column some index recorded, in the order a single-process
run writes them, so the merged file equals the single-process one."""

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
