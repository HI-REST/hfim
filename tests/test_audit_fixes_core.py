# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Regression tests for the QEMU path.

Each test pins one defect that would produce a clean-looking but wrong
verdict or configuration, so the fix cannot quietly come undone.
"""
import csv
import json
import os
from unittest.mock import MagicMock, Mock, patch

import pytest

from fim.analysis.classifier import Outcome, OutcomeClassifier
from fim.analysis.consolidate import consolidate
from fim.analysis.observable_state import (
    ObservableState, StateCaptureError, VariableValue, MemoryRegion,
)
from fim.campaigns.base_campaign import InjectionResult, _retry_seed
from fim.core.fault_models import SingleBitFlip, StuckAt, StuckAtType
from fim.core.qemu_controller import QEMUController
from fim.utils.config import (
    ConfigValidationError, apply_defaults, expand_batch, load_config,
    pick_benchmark_elf, validate_config,
)


# -- classification -----------------------------------------------------

def _row(**kw):
    r = InjectionResult(injection_id=1, instruction_count=10,
                        target_type=kw.pop('target_type', 'register'),
                        target_name='x10', original_value=0, faulty_value=1,
                        bit_position=0)
    for k, v in kw.items():
        setattr(r, k, v)
    return r


def test_state_comparison_exception_is_infra_not_masked():
    # Empty golden UART + a comparator that raises must not fall back to
    # UART, compare "" == "", and say MASKED.
    comparator = Mock()
    comparator.compare_state.side_effect = RuntimeError("typed vs bytes")
    clf = OutcomeClassifier(golden_output="", state_comparator=comparator)
    out = clf.classify(False, False, "", None, 0, observed_state=Mock(),
                       completed=True)
    assert out is Outcome.INFRASTRUCTURE_FAILURE


@pytest.mark.parametrize("msg", [
    "GDB MI response timeout",
    "Failed to connect GDB: timeout after 10s",
    "KeyError: 'value'",
])
def test_harness_error_rows_are_infra(msg):
    row = _row(target_type='error', error_message=msg, outcome='error')
    OutcomeClassifier(golden_output="ok").classify_batch([row])
    assert row.outcome == 'infrastructure_failure'


def test_statistics_exclude_framework_rows_from_rates():
    rows = [_row(outcome='sdc'), _row(outcome='infrastructure_failure'),
            _row(outcome='unknown'), _row(outcome='masked')]
    stats = OutcomeClassifier(golden_output="").get_statistics(rows)
    assert stats['total'] == 4 and stats['valid_total'] == 2
    assert stats['sdc']['percentage'] == pytest.approx(50.0)
    assert stats['infrastructure_failure']['percentage'] == pytest.approx(25.0)


# -- consolidate ----------------------------------------------------------

def _write_index(out, i, outcome):
    d = out / "injections" / f"{i:04d}"
    d.mkdir(parents=True)
    with open(d / "injections.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["injection_id", "outcome"])
        w.writeheader()
        w.writerow({"injection_id": i, "outcome": outcome})


def test_consolidate_flags_missing_indices(tmp_path):
    for i, o in ((1, "sdc"), (2, "masked"), (4, "masked")):
        _write_index(tmp_path, i, o)
    consolidate(str(tmp_path), config={"num_injections": 4})
    meta = json.loads((tmp_path / "metadata.json").read_text())
    assert meta["partial"] is True
    assert meta["missing_indices"] == [3]
    assert meta["expected_injections"] == 4
    assert meta["statistics"]["sdc"]["percentage"] == pytest.approx(100 / 3)


def test_consolidate_complete_is_not_partial(tmp_path):
    _write_index(tmp_path, 1, "masked")
    consolidate(str(tmp_path), config={"num_injections": 1})
    meta = json.loads((tmp_path / "metadata.json").read_text())
    assert meta["partial"] is False and "missing_indices" not in meta


def test_consolidate_reads_sdc_details_past_the_default_csv_limit(tmp_path):
    """A 200 KB sdc_details cell merges as sdc, not as a failed campaign."""
    detail = "result[0]: expected 2, got 9; " * 7000
    assert len(detail) > 131072
    d = tmp_path / "injections" / "0001"
    d.mkdir(parents=True)
    with open(d / "injections.csv", "w", newline="") as fh:
        writer = csv.DictWriter(
            fh, fieldnames=["injection_id", "outcome", "sdc_details"])
        writer.writeheader()
        writer.writerow({
            "injection_id": 1, "outcome": "sdc", "sdc_details": detail,
        })
    previous = csv.field_size_limit()
    try:
        _merged, tally, count = consolidate(str(tmp_path), config={"num_injections": 1})
        assert count == 1 and tally["sdc"] == 1
        # The merge leaves the limit at least at the floor, so a reader
        # after it reads the long cell too.
        rows = list(csv.DictReader(open(_merged, newline="")))
        assert rows[0]["outcome"] == "sdc"
        assert rows[0]["sdc_details"] == detail
    finally:
        csv.field_size_limit(previous)


def test_consolidate_unreadable_field_stays_one_failed_row(tmp_path):
    """A cell still over the raised limit does not abort the merge."""
    import fim.analysis.csv_io as csv_io
    d = tmp_path / "injections" / "0007"
    d.mkdir(parents=True)
    with open(d / "injections.csv", "w", newline="") as fh:
        writer = csv.DictWriter(
            fh, fieldnames=["injection_id", "outcome", "sdc_details"])
        writer.writeheader()
        writer.writerow({
            "injection_id": 7,
            "outcome": "sdc",
            "sdc_details": "x" * (csv_io.INJECTIONS_CSV_FIELD_LIMIT + 1),
        })
    previous = csv.field_size_limit()
    try:
        _merged, tally, count = consolidate(str(tmp_path), config={"num_injections": 1})
        assert count == 1
        assert tally["infrastructure_failure"] == 1
        rows = list(csv.DictReader(open(_merged, newline="")))
        assert rows[0]["injection_id"] == "7"
        assert rows[0]["outcome"] == "infrastructure_failure"
    finally:
        csv.field_size_limit(previous)


# -- observable state -----------------------------------------------------

def test_capture_failure_raises_instead_of_dropping():
    gdb = Mock()
    gdb.read_memory.side_effect = Exception("read failed")
    elf = Mock()
    elf.get_object_symbol.return_value = (0x1000, 4, True)
    elf.get_variable_info.return_value = {'address': 0x1000, 'size': 4, 'type': 'int'}
    with pytest.raises(StateCaptureError, match="result"):
        ObservableState.capture(gdb, elf, variable_specs=[{'name': 'result'}])


def _vstate(value):
    return ObservableState(variables={'r': VariableValue('r', 0, 8, value, 'double')},
                           memory_regions={}, capture_timestamp=0.0)


def test_nan_result_is_sdc_even_with_tolerance():
    match, _ = _vstate(1.0).compare(_vstate(float('nan')), tolerance=1e-9)
    assert match is False


def test_nan_golden_matches_nan():
    match, _ = _vstate(float('nan')).compare(_vstate(float('nan')))
    assert match is True


def test_short_memory_region_read_is_a_difference():
    golden = ObservableState(variables={}, capture_timestamp=0.0,
                             memory_regions={'buf': MemoryRegion('buf', 0, 8, b'\0' * 8)})
    short = ObservableState(variables={}, capture_timestamp=0.0,
                            memory_regions={'buf': MemoryRegion('buf', 0, 8, b'\0' * 4)})
    match, diffs = golden.compare(short)
    assert match is False and diffs[0].diff_type == 'memory_length'


# -- fault arithmetic -----------------------------------------------------

def test_bitflip_keeps_bits_above_bit_width():
    faulty, bit = SingleBitFlip(seed=1).inject(0xFFFFFFFF80000000, bit_width=32, bit_position=0)
    assert faulty == 0xFFFFFFFF80000001 and bit == 0


def test_stuck_at_keeps_bits_above_bit_width():
    m = StuckAt(StuckAtType.STUCK_AT_1, seed=1)
    faulty, _ = m.inject(0xFFFFFFFF00000000, bit_width=32, bit_position=3)
    assert faulty == 0xFFFFFFFF00000008


@pytest.fixture
def register_campaign(tmp_path):
    from fim.campaigns.register_campaign import RegisterCampaign
    cfg = tmp_path / "c.yaml"
    cfg.write_text(
        "benchmark: t\nseed: 1\nnum_injections: 1\ntarget_types: [register]\n"
        "target_registers: [x10]\nfault_model: single_bit_flip\ntimeout: 30\n"
        "bit_width: 32\n")
    return RegisterCampaign(str(cfg))


def test_register_multi_bit_writes_every_bit(register_campaign):
    gdb = Mock()
    gdb.read_register.return_value = 0
    gdb._effective_arch_bits.return_value = 64
    register_campaign.gdb = gdb
    orig, faulty, first = register_campaign.inject_fault(
        "x10", SingleBitFlip(seed=1), bit_position=2, bit_positions=[2, 5, 9])
    assert faulty == (1 << 2) | (1 << 5) | (1 << 9) and first == 2
    gdb.write_register.assert_called_once_with("x10", faulty)


def test_register_narrow_bit_width_preserves_sign_extension(register_campaign):
    gdb = Mock()
    gdb.read_register.return_value = 0xFFFFFFFF80000000
    gdb._effective_arch_bits.return_value = 64
    register_campaign.gdb = gdb
    _, faulty, _ = register_campaign.inject_fault("x10", SingleBitFlip(seed=1), bit_position=0)
    assert faulty == 0xFFFFFFFF80000001


def test_retry_seed_is_per_injection_and_stable():
    assert _retry_seed(1234, 5) == _retry_seed(1234, 5)
    assert len({_retry_seed(1234, i) for i in range(1, 50)}) == 49


# -- QEMU controller --------------------------------------------------------

@patch('subprocess.Popen')
@patch('fim.core.qemu_controller.QEMUController._connect_qmp')
@patch('fim.core.qemu_controller.QEMUController._read_output_thread', lambda self: None)
@patch('fim.core.qemu_controller.QEMUController._read_stderr_thread', lambda self: None)
def test_uart_buffer_starts_empty_on_each_boot(_qmp, mock_popen, tmp_path):
    elf = tmp_path / "t.elf"
    elf.touch()
    qemu = tmp_path / "qemu"
    qemu.touch()
    proc = MagicMock()
    proc.poll.return_value = None
    mock_popen.return_value = proc
    c = QEMUController(elf_path=str(elf), qemu_binary=str(qemu))
    c._uart_output = ["DMR MISMATCH from the previous injection\n"]
    c.start()
    assert "DMR MISMATCH" not in c.get_uart_output(wait_time=0)
    cmd = mock_popen.call_args[0][0]
    assert any(a.startswith("tcp:127.0.0.1:") for a in cmd)


# -- configuration ------------------------------------------------------------

def test_batch_entry_alias_beats_defaults_canonical():
    out = expand_batch({
        'defaults': {'num_injections': 100, 'target_variable': 'result'},
        'campaigns': [{'injections': 10, 'target_symbol': 'other'}],
    })
    assert out[0]['num_injections'] == 10 and out[0]['target_variable'] == 'other'


_BASE = ("benchmark: b\nseed: 1\nnum_injections: 5\ntimeout: 10\n"
         "fault_model: single_bit_flip\ntarget_types: [register]\n"
         "target_registers: [x10]\n")


def test_misspelled_key_is_rejected(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text(_BASE + "injection_mod: breakpoint\n")
    with pytest.raises(ConfigValidationError, match="injection_mode"):
        load_config(str(p))


@pytest.mark.parametrize("extra", [
    {'continue_on_error': 'no'},
    {'bit_width': '32'}, {'bit_width': 32.9}, {'seed': True},
    {'fault_persistence': 'permanent'},
])
def test_bad_scalar_values_are_rejected(extra):
    cfg = apply_defaults({'benchmark': 'b', 'seed': 1, 'num_injections': 5,
                          'timeout': 10, 'fault_model': 'single_bit_flip',
                          'target_types': ['register'], 'target_registers': ['x10'],
                          **extra})
    with pytest.raises(ConfigValidationError):
        validate_config(cfg)


def test_elf_pick_follows_arch_not_sort_order():
    c = ['b/fib_aarch64.elf', 'b/fib_riscv64.elf', 'b/fib_riscv64_gem5.elf']
    assert pick_benchmark_elf('fib', c) == 'b/fib_riscv64.elf'
    assert pick_benchmark_elf('fib', c, 'aarch64') == 'b/fib_aarch64.elf'


# -- follow-ups: breakpoint window, .stack-live replay, QEMU exit 1, fleet provenance

def test_breakpoint_counts_hits_from_fim_init(register_campaign):
    c = register_campaign
    c.gdb = Mock()
    c.gdb.set_breakpoint.side_effect = [1, 2, 3]
    c.gdb.continue_execution.return_value = "breakpoint-hit"
    c.gdb.get_pc.return_value = 0x80000100
    c.gdb.exit_code_at.return_value = None
    c.elf_parser = Mock()
    c.elf_parser.get_symbol_address.return_value = 0x80000010
    c.qemu = Mock()
    c._restored_from_checkpoint = False
    c._execute_to_injection_point_breakpoint(0x80000100, hit_instance=7)
    calls = c.gdb.set_breakpoint.call_args_list
    assert calls[0].args[0] == "*0x80000010"          # window start first
    assert calls[1].args[0] == "*0x80000100"
    assert calls[1].kwargs["ignore_count"] == 7       # K counted from there


def test_breakpoint_after_checkpoint_skips_window_run(register_campaign):
    c = register_campaign
    c.gdb = Mock()
    c.gdb.set_breakpoint.return_value = 1
    c.gdb.continue_execution.return_value = "breakpoint-hit"
    c.gdb.get_pc.return_value = 0x80000100
    c.elf_parser = Mock()
    c.elf_parser.get_symbol_address.return_value = 0x80000010
    c.qemu = Mock()
    c._restored_from_checkpoint = True
    c.gdb.exit_code_at.return_value = None
    c._execute_to_injection_point_breakpoint(0x80000100, hit_instance=3)
    # The target, and fim_exit (the window's end); no fim_init leg.
    assert [k.args[0] for k in c.gdb.set_breakpoint.call_args_list] == [
        "*0x80000100", "*0x80000010"]


def _stack_live_campaign(tmp_path, extra):
    from fim.campaigns.memory_campaign import MemoryCampaign
    cfg = tmp_path / "m.yaml"
    cfg.write_text(
        "benchmark: t\nseed: 1\nnum_injections: 1\ntarget_types: [memory]\n"
        "section: .stack-live\nfault_model: single_bit_flip\ntimeout: 30\n" + extra)
    c = MemoryCampaign(str(cfg))
    c.gdb = Mock()
    c.gdb.read_register.return_value = 0x80010000
    c._stack_top = 0x80020000
    return c


def test_stack_live_replay_keeps_recorded_address(tmp_path):
    c = _stack_live_campaign(
        tmp_path, "injection_mode: breakpoint\nfaultlist_csv: replay.csv\n")
    assert c._post_breakpoint_retarget("memory", "0x80019000") is None


def test_stack_live_icount_keeps_golden_envelope_draw(tmp_path):
    c = _stack_live_campaign(tmp_path, "injection_mode: icount\n")
    assert c._post_breakpoint_retarget("memory", "0x80019000") is None


def test_qemu_own_error_with_exit_1_is_not_detected(register_campaign):
    c = register_campaign
    c.qemu = Mock()
    c.qemu.qemu_error_line.return_value = "qemu-system-riscv64: loadvm failed"
    row = _row(exit_code=1, error_message=None)
    c._flag_qemu_self_exit(row)
    OutcomeClassifier(golden_output="").classify_batch([row])
    assert row.outcome == 'infrastructure_failure'


def test_qemu_warning_does_not_hide_detection(tmp_path):
    elf = tmp_path / "t.elf"
    elf.touch()
    c = QEMUController(elf_path=str(elf), qemu_binary=str(elf))
    c._stderr_lines = ["qemu-system-riscv64: warning: deprecated option\n"]
    assert c.qemu_error_line() is None


def test_fleet_provenance_flags_mixed_inputs(tmp_path):
    from fim.analysis.consolidate import _write_fleet_provenance
    for i, sha in ((1, "aa"), (2, "aa"), (3, "bb")):
        d = tmp_path / "injections" / f"{i:04d}"
        d.mkdir(parents=True)
        (d / "provenance.json").write_text(json.dumps({
            "inputs": {"benchmark": {"elf_sha256": sha}},
            "toolchain": {"fim": {"version": "1.9.0"}}}))
    _write_fleet_provenance(str(tmp_path))
    prov = json.loads((tmp_path / "provenance.json").read_text())
    assert prov["fleet"]["consistent"] is False
    assert prov["fleet"]["differing_indices"] == [3]
    assert prov["inputs"]["benchmark"]["elf_sha256"] == "aa"


# -- second independent audit

def _dstate(value):
    return ObservableState(
        variables={'pi': VariableValue('pi', 0, 8, value, 'double')},
        memory_regions={}, capture_timestamp=0.0)


def test_per_variable_tolerance_is_applied():
    golden, run = _dstate(3.14159), _dstate(3.14159 + 1e-9)
    assert golden.compare(run)[0] is False
    assert golden.compare(run, None, {'pi': 1e-4})[0] is True


def test_state_match_does_not_leak_from_previous_row():
    comparator = Mock()
    comparator.compare_state.return_value = (False, ["x"])
    comparator.get_sdc_details.return_value = "pi differs"
    clf = OutcomeClassifier(golden_output="", detection_string="DMR",
                            state_comparator=comparator)
    sdc = _row(uart_output="", exit_code=0, observed_state=Mock(), completed=True)
    detected = _row(uart_output="DMR", exit_code=1, observed_state=Mock(), completed=True)
    clf.classify_batch([sdc, detected])
    assert sdc.outcome == 'sdc' and detected.outcome == 'detected'
    assert detected.state_match is None


def test_wide_memory_access_row_replays_on_qemu():
    from fim.campaigns.base_campaign import FaultSpec
    row = {'injection_id': 1, 'instruction_count': 10, 'target_type': 'memory',
           'target_name': '0x80001000', 'bit_position': 12}
    assert FaultSpec.from_csv_row(row, memory_bits=32).bit_position == 12
    with pytest.raises(ValueError, match="outside the 1-byte access"):
        FaultSpec.from_csv_row(row)


def test_qemu_killed_by_signal_is_infra(register_campaign):
    row = _row(exit_code=-6, error_message=None)
    register_campaign.qemu = Mock()
    register_campaign._flag_qemu_self_exit(row)
    OutcomeClassifier(golden_output="").classify_batch([row])
    assert row.outcome == 'infrastructure_failure'


def test_target_at_fim_init_counts_current_stop(register_campaign):
    c = register_campaign
    c.gdb = Mock()
    c.gdb.set_breakpoint.return_value = 1
    c.gdb.continue_execution.return_value = "breakpoint-hit"
    c.gdb.get_pc.return_value = 0x80000010
    c.elf_parser = Mock()
    c.elf_parser.get_symbol_address.return_value = 0x80000010
    c.qemu = Mock()
    c._restored_from_checkpoint = False
    c._execute_to_injection_point_breakpoint(0x80000010, hit_instance=0)
    assert c.gdb.set_breakpoint.call_count == 1      # only the window stop


def test_icount_ignores_checkpoint_locations_restore(tmp_path):
    from fim.campaigns.register_campaign import RegisterCampaign
    cfg = tmp_path / "c.yaml"
    cfg.write_text(
        "benchmark: t\nseed: 1\nnum_injections: 1\ntarget_types: [register]\n"
        "target_registers: [x10]\nfault_model: single_bit_flip\ntimeout: 30\n"
        "injection_mode: icount\ncheckpoint_locations: [main]\n")
    c = RegisterCampaign(str(cfg))
    c.checkpoint_mgr = Mock()
    c._restore_checkpoint()
    c.checkpoint_mgr.restore_checkpoint.assert_not_called()


def test_fleet_tsv_uses_valid_denominator(tmp_path):
    for i, o in ((1, "sdc"), (2, "infrastructure_failure")):
        _write_index(tmp_path, i, o)
    consolidate(str(tmp_path), config={"num_injections": 2})
    tsv = (tmp_path / "report.tsv").read_text()
    assert "SDC" in tsv and "(100.0%)" in tsv


def test_consolidate_expects_only_fanned_out_replay_rows(tmp_path):
    fl = tmp_path / "fl.csv"
    fl.write_text("injection_id,outcome\n5,x\n9,x\n12,x\n")
    _write_index(tmp_path, 5, "masked")
    _write_index(tmp_path, 9, "sdc")
    consolidate(str(tmp_path), config={"faultlist_csv": str(fl)}, expected_count=2)
    meta = json.loads((tmp_path / "metadata.json").read_text())
    assert meta["partial"] is False and meta["expected_injections"] == 2


def test_pause_releases_held_vcpu_before_awaiting_stop_reply(tmp_path):
    # QMP stop only replies once every vCPU has paused, and the icount
    # plugin holds the vCPU until released: the release must come between
    # sending stop and reading its reply, or every injection waits out the
    # plugin's 2 s timeout.
    elf = tmp_path / "t.elf"
    elf.touch()
    c = QEMUController(elf_path=str(elf), qemu_binary=str(elf))
    events = []
    c._qmp_socket = Mock()
    c._qmp_socket.sendall.side_effect = lambda b: events.append(("send", b))
    c._qmp_receive = lambda timeout=30.0: events.append(("recv",)) or {"return": {}}
    c.pause_vm(release=lambda: events.append(("release",)), settle_s=0)
    assert [e[0] for e in events] == ["send", "release", "recv"]
    assert b'"stop"' in events[0][1]
