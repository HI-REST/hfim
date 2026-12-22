# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""fault: memory on the RTL backend, on the real testbench of a package that
writes memory faults (hfim-sim-rtl 0.6.0, manifest memory_faults: true),
native form; skipped with an older package. The program is the template's
`sum` (fixtures/rtl/sum_riscv32.elf): `result` is the word at 0x2e4, the 32
integers it adds are .rodata at 0x264."""
import csv
import json

import pytest
import yaml

from fim.analysis.classifier import Outcome, OutcomeClassifier
from fim.analysis.comparator import StateComparator
from fim.campaigns.base_campaign import FaultSpec
from fim.core import rtl_plan, rtl_protocol
from fim.core.rtl_simulator import STACK_SP_METHOD, RTLSetupError
from fim.utils.prng import SeededPRNG
from tests.rtl_support import (golden_dir_from, install_native, manifest, new_controller,
                               rtl_config)
from tests.rtl_support import testbenches_stopped  # noqa: F401  (fixture)

RESULT = 0x2e4
DATA = 0x264


def _memory_package():
    if manifest().get("memory_faults") is not True:
        pytest.skip("needs a package that writes memory faults (hfim-sim-rtl 0.6.0)")


def _controller(tmp_path, monkeypatch, model="single_bit_flip", **over):
    _memory_package()
    install_native(tmp_path, monkeypatch)
    persistence = "transient" if model == "single_bit_flip" else "permanent"
    cfg = rtl_config(tmp_path, rows=None, target_types=["memory"], target_elements=None,
                     memory_access_size=4, fault_model=model, fault_persistence=persistence,
                     **over)
    c = new_controller(cfg)
    golden, res = golden_dir_from(c, tmp_path)
    c.set_instruction_budget(10 * res.total_instructions)
    return c, golden, res


def _run(c, golden, address, bits, cycle, index=0):
    mask = sum(1 << b for b in bits)
    spec = FaultSpec(index, cycle, "memory", hex(address), bits[0],
                     bit_positions=list(bits) if len(bits) > 1 else None)
    c.check_replay([spec])
    c.prepare_injection(spec)
    c.inject_memory_fault(address, mask, size=4, instruction_count=cycle)
    run = c.continue_and_wait(timeout=60)
    clf = OutcomeClassifier(state_comparator=StateComparator(str(golden)))
    return clf.classify(run.timed_out, run.crashed, run.output, run.error_message, run.exit_code,
                        c.last_observed_state(), run.completed), run


def test_the_golden_gives_the_live_stack_and_the_ram_reads(tmp_path, monkeypatch):
    c, _, res = _controller(tmp_path, monkeypatch)
    t = res.trace
    assert t["stack_sp_method"] == STACK_SP_METHOD and t["stack_sp_initial"] == 0x20000
    assert 0x1c000 < t["stack_sp_min"] <= 0x20000 and t["stack_sp_min"] % 4 == 0
    reads = {r[0]: (r[1], r[2]) for r in t["rtl"]["ram_trace"]["reads"]}
    assert t["rtl"]["ram_trace"]["word"] == 4
    # The 32 integers are read in the loop; result is read at the end (observed).
    assert all(DATA + 4 * i in reads for i in range(32))
    assert reads[RESULT][1] >= res.total_instructions - 1
    c.cleanup()


def test_a_known_fault_in_a_data_word_changes_the_output(tmp_path, monkeypatch):
    """A flip in an integer the loop has not read yet is sdc (the sum
    changes); the same flip after its last read is masked, and a flip in
    `result` before the sum is stored is overwritten."""
    c, golden, res = _controller(tmp_path, monkeypatch)
    first, last = next((r[1], r[2]) for r in res.trace["rtl"]["ram_trace"]["reads"]
                       if r[0] == DATA)
    got, run = _run(c, golden, DATA, [3], res.fim_init_icount)
    assert got == Outcome.SDC and res.fim_init_icount < first
    report = run.stats["injection_report"]
    assert int(report["original_value"], 0) == 3 and int(report["faulty_value"], 0) == 11
    assert report["cycle"] == res.fim_init_icount and "instret" not in report
    assert _run(c, golden, DATA, [3], last + 1, 1)[0] == Outcome.MASKED
    assert _run(c, golden, RESULT, [0, 4], res.fim_init_icount, 2)[0] == Outcome.MASKED
    ev = json.loads((tmp_path / "out" / "rtl_evidence" / "injection_0001.json").read_text())
    assert ev["requested"] == {"name": hex(DATA), "target": "memory", "cycle": res.fim_init_icount,
                               "address": hex(DATA), "size": 4, "bits": [3], "family": "memory",
                               "model": "single_bit_flip", "mask": "0x8",
                               "budget_cycles": 10 * res.total_instructions}
    assert ev["observed"]["fault"]["address"] == hex(DATA)
    c.cleanup()


def test_a_stuck_at_holds_through_the_programs_writes(tmp_path, monkeypatch):
    """result = 155 (0x9b): bit 0 stuck at 0 from the window's start holds
    through the store of the sum, so the program leaves 154."""
    c, golden, res = _controller(tmp_path, monkeypatch, model="stuck_at_0")
    got, run = _run(c, golden, RESULT, [0], res.fim_init_icount)
    assert got == Outcome.SDC
    assert run.stats["rtl"]["reapplied"] >= 1
    c.cleanup()


def test_a_readback_that_is_not_the_fault_is_infrastructure():
    """The check of a memory record: the address and bits it names and
    after == model(before); anything else names what differs."""
    def record(**fault):
        f = dict({"target": "memory", "address": "0x2e4", "size": 4, "bits": [3], "cycle": 300,
                  "model": "bitflip", "width": 32, "applied": True, "before": "0x9b",
                  "after": "0x93", "reapplied": 0}, **fault)
        return rtl_protocol.to_run({"protocol": 1, "status": "completed", "cycles": 851,
                                    "max_cycles": 8510,
                                    "exit_code": 0, "fault": f}, 0.0)
    ok = rtl_protocol.fault_problem(record(), "single_bit_flip", 8, "memory", 300, RESULT)
    assert ok is None
    for fault, needle in [({"after": "0x9b"}, "unchanged after the write"),
                          ({"after": "0x9a"}, "expected 0x93"),
                          ({"address": "0x2e8"}, "not at 0x2e4"),
                          ({"bits": [4]}, "not at 0x2e4")]:
        why = rtl_protocol.fault_problem(record(**fault), "single_bit_flip", 8, "memory", 300,
                                         RESULT)
        assert why and needle in why, (fault, why)


def test_the_memory_draw_is_the_window_of_the_elf(tmp_path, monkeypatch):
    c, _, res = _controller(tmp_path, monkeypatch)
    c.set_golden_trace(res.trace["rtl"])
    c.set_memory_target(DATA, DATA + 128, 4, 32)
    drawn = c.draw_faultlist(SeededPRNG(seed=3), 50, (res.fim_init_icount, res.total_instructions))
    assert {f.target_type for f in drawn} == {"memory"}
    assert all(DATA <= int(f.target_name, 0) < DATA + 128 and int(f.target_name, 0) % 4 == 0
               for f in drawn)
    assert all(res.fim_init_icount <= f.instruction_count < res.total_instructions for f in drawn)
    rows = list(csv.DictReader(open(tmp_path / "out" / "faultlist.csv")))
    assert [r["target_name"] for r in rows] == [f.target_name for f in drawn]
    targets = json.loads((tmp_path / "out" / "rtl_targets.json").read_text())
    assert (targets["chosen_bits"], targets["bits"]) == (32 * 32, 32 * 32)
    with pytest.raises(rtl_plan.PlanRefused, match="not aligned inside the RAM"):
        c.check_replay([FaultSpec(0, 100, "memory", "0x20000", 0)])
    c.cleanup()


def test_prune_unread_memory_leaves_out_the_words_never_read(tmp_path, monkeypatch):
    c, _, res = _controller(tmp_path, monkeypatch, prune_unread_memory=True)
    c.set_golden_trace(res.trace["rtl"])
    # .rodata (read) and the 128 bytes after result (never read).
    c.set_memory_target(DATA, RESULT + 4 + 128, 4, 32)
    drawn = c.draw_faultlist(SeededPRNG(seed=3), 200, (res.fim_init_icount, res.total_instructions))
    assert {int(f.target_name, 0) for f in drawn} <= set(range(DATA, RESULT + 4, 4))
    targets = json.loads((tmp_path / "out" / "rtl_targets.json").read_text())
    assert (targets["chosen_bits"], targets["bits"]) == (65 * 32, 33 * 32)
    c.cleanup()


def test_an_older_package_refuses_a_memory_campaign(tmp_path, monkeypatch):
    install_native(tmp_path, monkeypatch)
    reg = next((tmp_path / "hfim_home" / "simulators").glob("*/*/manifest.yaml"))
    data = yaml.safe_load(reg.read_text())
    data.pop("memory_faults", None)
    reg.write_text(yaml.safe_dump(data))
    with pytest.raises(RTLSetupError, match="writes no memory faults"):
        new_controller(rtl_config(tmp_path, rows=None, target_types=["memory"],
                                  target_elements=None))
