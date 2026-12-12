# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""results.txt states the valid share honestly and names the ELF that ran."""
import logging
from types import SimpleNamespace

from fim.analysis.classifier import OutcomeClassifier
from fim.scripts.run_campaign import CampaignRunner


def _row(i, outcome):
    return SimpleNamespace(
        injection_id=i, outcome=outcome, target_core=None, target_cluster=None,
        target_name="x10", target_type="register", execution_time=1.0,
        error_message=None)


def _write(tmp_path, results, elf_path):
    runner = object.__new__(CampaignRunner)
    runner.output_dir = str(tmp_path)
    runner.campaign_id = "c"
    # No elf_path in the configuration: the campaign resolved it (from the
    # Build or the benchmark directory).
    runner.config = {"benchmark": "b", "seed": 1, "fault_model": "single_bit_flip"}
    runner.campaign = SimpleNamespace(elf_path=elf_path, resolved_simulator=None)
    runner.logger = logging.getLogger("t")
    runner.classifier = OutcomeClassifier(detection_string="DMR MISMATCH")
    runner._save_results_txt(results)
    return (tmp_path / "results.txt").read_text()


def _line(text, label):
    return next(l for l in text.splitlines() if l.strip().startswith(label))


def test_no_valid_rows_prints_no_percentage(tmp_path):
    rows = [_row(1, "infrastructure_failure"), _row(2, "infrastructure_failure")]
    text = _write(tmp_path, rows, "/builds/b/bin/b.elf")
    valid = _line(text, "VALID")
    assert valid.split()[1] == "0"
    assert "100.0" not in valid
    assert "n/a" in valid


def test_valid_rows_keep_their_full_share(tmp_path):
    rows = [_row(1, "masked"), _row(2, "infrastructure_failure")]
    valid = _line(_write(tmp_path, rows, "/builds/b/bin/b.elf"), "VALID")
    assert valid.split()[1:3] == ["1", "100.0%"]


def test_elf_line_names_the_resolved_elf(tmp_path):
    text = _write(tmp_path, [_row(1, "masked")], "/builds/b/bin/b.elf")
    assert _line(text, "ELF:").split()[-1] == "b.elf"
