# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""results.txt shows where a multicore campaign's faults landed, per hart,
named as the board names them."""
import logging
from types import SimpleNamespace

from fim.analysis.classifier import OutcomeClassifier
from fim.scripts.run_campaign import CampaignRunner


def _row(i, outcome, core, cluster=1, reg="x10", kind="register"):
    return SimpleNamespace(
        injection_id=i, outcome=outcome, target_core=core, target_cluster=cluster,
        target_name=reg, target_type=kind, execution_time=10.0,
        error_message=None)


def _write(tmp_path, results, config):
    runner = object.__new__(CampaignRunner)
    runner.output_dir = str(tmp_path)
    runner.campaign_id = "c"
    runner.config = config
    runner.logger = logging.getLogger("t")
    runner.classifier = OutcomeClassifier(detection_string="DMR MISMATCH")
    runner._save_results_txt(results)
    return (tmp_path / "results.txt").read_text()


def test_per_hart_breakdown_uses_board_names(tmp_path):
    board = tmp_path / "board.yaml"
    board.write_text("cpu:\n  harts:\n"
                     "    - {hart: 0, core: E51, cluster: 0}\n"
                     "    - {hart: 1, core: U54_1, cluster: 1}\n"
                     "    - {hart: 2, core: U54_2, cluster: 1}\n")
    rows = [_row(1, "masked", 0), _row(2, "sdc", 1), _row(3, "crash", 1)]
    text = _write(tmp_path, rows, {"benchmark": "b", "seed": 1, "board_spec": str(board),
                                   "fault_model": "single_bit_flip"})
    assert "PER-HART BREAKDOWN" in text
    line = next(l for l in text.splitlines() if l.strip().startswith("U54_2"))
    assert line.split()[-1] == "2"


def test_single_core_has_no_hart_table(tmp_path):
    rows = [_row(1, "masked", None, cluster=None)]
    text = _write(tmp_path, rows, {"benchmark": "b", "seed": 1, "fault_model": "single_bit_flip"})
    assert "PER-HART BREAKDOWN" not in text


def test_a_memory_campaign_has_no_hart_table(tmp_path):
    """Memory is shared: a multicore memory campaign's rows name the first
    hart, which says nothing about where the fault mattered."""
    rows = [_row(i, "masked", 0, reg="0x80001000", kind="memory") for i in range(1, 4)]
    text = _write(tmp_path, rows, {"benchmark": "b", "seed": 1, "fault_model": "single_bit_flip"})
    assert "PER-HART BREAKDOWN" not in text


# -- report.tsv ---------------------------------------------------------------

def _tsv_row(i, core, pc=0x80000340):
    r = _row(i, "masked", core)
    r.instruction_count, r.bit_position = 100, 3
    r.original_value, r.faulty_value = 0, 8
    r.exit_code, r.timed_out, r.state_match = 0, False, True
    r.target_pc = pc
    return r


def _tsv(tmp_path, results, config):
    runner = object.__new__(CampaignRunner)
    runner.output_dir = str(tmp_path)
    runner.config = config
    runner.campaign_id = "c"
    runner.logger = logging.getLogger("t")
    runner.classifier = OutcomeClassifier(detection_string="DMR MISMATCH")
    runner._save_tsv_report(results)
    return (tmp_path / "report.tsv").read_text().splitlines()


SINGLE_CORE_HEADER = ("index\ttarget_type\ttarget_name\tinstruction_count\tbit_position\t"
                      "original_value\tfaulty_value\toutcome\texit_code\texecution_time\t"
                      "timed_out\tstate_match\terror_message")


def test_single_core_tsv_columns_are_unchanged(tmp_path):
    lines = _tsv(tmp_path, [_tsv_row(1, None, pc=None)], {"num_cores": 1, "benchmark": "b", "seed": 1, "fault_model": "f"})
    assert lines[0] == SINGLE_CORE_HEADER


def test_multicore_tsv_appends_the_hart(tmp_path):
    lines = _tsv(tmp_path, [_tsv_row(1, 0)], {"num_cores": 5, "benchmark": "b", "seed": 1, "fault_model": "f"})
    assert lines[0] == SINGLE_CORE_HEADER + "\ttarget_core\ttarget_cluster\ttarget_pc"
    assert lines[1].split("\t")[-3:] == ["0", "1", "0x80000340"]


def test_the_distributed_tsv_matches(tmp_path):
    from fim.analysis.consolidate import _write_report_tsv
    row = {"injection_id": "1", "target_type": "register", "target_name": "x10",
           "outcome": "masked", "target_core": "0", "target_cluster": "1",
           "target_pc": "0x80000340"}
    _write_report_tsv(str(tmp_path), [row], {"masked": 1}, {"num_cores": 5}, "c")
    lines = (tmp_path / "report.tsv").read_text().splitlines()
    assert lines[0] == SINGLE_CORE_HEADER + "\ttarget_core\ttarget_cluster\ttarget_pc"
    assert lines[1].split("\t")[-3:] == ["0", "1", "0x80000340"]
    _write_report_tsv(str(tmp_path), [row], {"masked": 1}, {"num_cores": 1}, "c")
    assert (tmp_path / "report.tsv").read_text().splitlines()[0] == SINGLE_CORE_HEADER


def test_a_hart_no_injection_hit_shows_zero(tmp_path):
    board = tmp_path / "board.yaml"
    board.write_text("cpu:\n  clusters: 2\n  harts:\n"
                     "    - {hart: 0, core: E51, cluster: 0}\n"
                     "    - {hart: 1, core: U54_1, cluster: 1}\n"
                     "    - {hart: 2, core: U54_2, cluster: 1}\n"
                     "    - {hart: 3, core: U54_3, cluster: 1}\n")
    rows = [_row(1, "masked", 0), _row(2, "sdc", 2)]
    text = _write(tmp_path, rows, {"benchmark": "b", "seed": 1, "board_spec": str(board),
                                   "fault_model": "single_bit_flip", "num_cores": 4,
                                   "target_cluster": 1, "target_core": "random"})
    line = next(l for l in text.splitlines() if l.strip().startswith("U54_2"))
    assert line.split()[-1] == "0"
    assert "E51" not in text
