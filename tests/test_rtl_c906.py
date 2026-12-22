# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The openC906 design of hfim-sim-rtl (archs.riscv64, 0.4.0), on its real
testbench in both forms: in Docker (skipped without Docker, the image, or an
image without the C906 testbench) and natively (skipped without
HFIM_SIM_RTL_NATIVE, or a native install without bin/hfim-rtl-c906);
tests/rtl_support.py.

The program is the template's `sum` built for RV64 with the
c906-baremetal-rtl template's startup (fixtures/rtl/sum_riscv64.elf): a3
(x13) is the accumulator, a4 (x14) the pointer, a2 (x12) the loop bound.
"""
import json
import os
import subprocess

import pytest

from fim.analysis.classifier import Outcome, OutcomeClassifier
from fim.analysis.comparator import StateComparator
from fim.campaigns.base_campaign import FaultSpec
from fim.core import rtl_plan
from fim.core import rtl_protocol as P
from fim.core.rtl_simulator import CHECKPOINTS_FILE, RTLSetupError
from tests.rtl_support import (
    FIX, SUM_ELF, golden_dir_from, image, install_native, install_package, manifest,
    native_prefix, new_controller, rtl_config,
)
from tests.rtl_support import testbenches_stopped  # noqa: F401  (fixture)

ELF64 = FIX / "sum_riscv64.elf"
OPTS = {"init_addr": 0x80000070, "observe": [(0x80000250, 4)]}
GPR = "x_cpu_top.x_aq_top_0.x_aq_core.x_aq_idu_top.x_aq_idu_id_gpr.x_aq_idu_id_gpr_gated_reg_{}.reg_dout"
X12, X13, X14 = GPR.format(12), GPR.format(13), GPR.format(14)


def _c906_image():
    ref = image()
    binary = manifest()["runtime"]["docker"]["binary"].get("riscv64")
    if not binary:
        pytest.skip("the package has no riscv64 (openC906) design")
    has = subprocess.run(["docker", "run", "--rm", "--network", "none", "--name",
                          P.container_name(), ref, "test", "-x", binary], capture_output=True)
    if has.returncode != 0:
        pytest.skip(f"the image {ref} has no {binary} (built before the C906 design)")
    return ref, binary


def _c906_native():
    binary = native_prefix() / "bin" / "hfim-rtl-c906"
    if not os.access(binary, os.X_OK):
        pytest.skip(f"the native install {native_prefix()} has no bin/hfim-rtl-c906")
    return None, str(binary)


@pytest.fixture(scope="module", params=["docker", "native"])
def form(request):
    return _c906_image() if request.param == "docker" else _c906_native()


def _run(form, fault=None, max_cycles=17020, **opts):
    ref, binary = form
    return P.run(P.argv(ref, binary, str(ELF64), max_cycles=max_cycles, fault=fault,
                        **dict(OPTS, **opts)), timeout=120)


def test_golden(form):
    r = _run(form)
    # 1699 cycles from hfim-sim-rtl 0.8.0 (1702 before): its sysmap patch maps
    # the exit device strongly ordered, which changes the cycles of the exit.
    assert (r.status, r.exit_code, r.cycles, r.fim_init_cycle) == ("completed", 0, 1699, 1142)
    assert r.observed == {0x80000250: bytes.fromhex("9b000000")}
    assert (r.record["instret"], r.record["bus_errors"], r.record["uart"]) == (200, 0, "")


@pytest.mark.parametrize("fault,status,word,reason", [
    ((X13, 4, 1300, "bitflip"), "completed", "8b000000", None),     # the accumulator: sdc
    ((X14, 31, 1300, "bitflip"), "crash", "00000000",                # the pointer: out of the map
     # 0.8.0: below the RAM is strong order, not cacheable: one beat at the
     # load's own address, where 0.7.0 filled the line from 0x1f0.
     "trap: load access fault (mcause 5), first bus error at 0x1f4"),
    ((X12, 20, 1300, "bitflip"), "timeout", "00000000", None),       # the bound: never met
    ((X13, 40, 1300, "stuck1"), "completed", "9b000000", None),      # addw drops the high word
])
def test_known_faults(form, fault, status, word, reason):
    r = _run(form, fault=fault)
    assert (r.status, r.crash_reason, r.observed[0x80000250].hex()) == (status, reason, word)
    assert r.fault["applied"] and r.fault["width"] == 64 and r.fault["instret"] == 72
    model = {"bitflip": "single_bit_flip", "stuck1": "stuck_at_1"}[fault[3]]
    assert P.fault_problem(r, model, 1 << fault[1], fault[0], fault[2]) is None


def test_batch_is_one_process_per_fault(form):
    ref, binary = form
    faults = [(X13, 4, 1300, "bitflip"), (X14, 31, 1300, "bitflip"), ("nope", 1, 1, "bitflip")]
    batch = P.Batch(ref, binary, str(ELF64), max_cycles=17020, **OPTS)
    try:
        got = [batch.run(f, timeout=120).record for f in faults[:2]]
        with pytest.raises(P.TestbenchError, match="no state element nope"):
            batch.run(faults[2], timeout=120)
    finally:
        batch.close()
    assert got == [_run(form, fault=f).record for f in faults[:2]]


def test_checkpoints_give_the_record_from_reset(form, tmp_path):
    ref, binary = form
    path = tmp_path / CHECKPOINTS_FILE
    golden = P.run(P.argv(ref, binary, str(ELF64), max_cycles=10**6, checkpoints_out=True, **OPTS),
                   timeout=120, checkpoints_to=str(path))
    assert golden.status == "completed" and path.stat().st_size > 0
    cuts = {}
    for fault in [(X13, 4, 1300, "bitflip"), (X14, 31, 1300, "bitflip"), (X13, 4, 1150, "bitflip"),
                  (GPR.format(27), 9, 1200, "bitflip")]:
        from_reset = _run(form, fault=fault).record
        ck = P.run(P.argv(ref, binary, str(ELF64), max_cycles=17020, fault=fault,
                          checkpoints=str(path), early_stop=16, **OPTS), timeout=120)
        rec = dict(ck.record)
        assert rec.pop("checkpoint")["restored"] is not None
        assert json.dumps(rec) == json.dumps(from_reset), fault
        cuts[fault] = ck.checkpoint
    # a3 flipped before `li a3, 0` overwrites it: the golden's state again,
    # cut at the next checkpoint. x27 is never written, so its state differs
    # to the end; but the golden never reads it again (hfim-sim-rtl 0.4.0,
    # the unread-register cut), so it is cut there too, naming x27.
    assert cuts[(X13, 4, 1150, "bitflip")]["cut"] is not None
    x27 = cuts[(GPR.format(27), 9, 1200, "bitflip")]
    assert x27["cut"] is not None and x27.get("unread") == ["x27"]


def test_targets_name_the_gprs_and_the_dead():
    from fim.core.rtl_simulator import RTLSimulatorController  # noqa: F401
    prefix = native_prefix()
    path = prefix / "share" / "c906" / "targets.json"
    if not path.is_file():
        pytest.skip(f"the native install {prefix} has no share/c906/targets.json")
    targets, _ = rtl_plan.parse_targets(path.read_text())
    regs = {t.arch_reg: t for t in targets if t.arch_reg}
    assert sorted(regs, key=lambda r: int(r[1:])) == [f"x{i}" for i in range(1, 32)]
    assert all(t.width == 64 and t.element == "flop" for t in regs.values())
    assert rtl_plan.select_registers(targets, ["x13"]) == [regs["x13"]]
    assert all(not t.dead for t in regs.values())
    assert any(t.dead for t in targets)
    # hfim-sim-rtl 0.7.0: every target is a flip-flop or a whole memory of
    # the design with its family (memories.txt); flop's `all` is the
    # flip-flops alone.
    assert all(t.element == "flop" or (t.memory and t.family) for t in targets)
    assert all(t.element == "flop" for t in rtl_plan.select(targets, ["all"]))


# -- through the controller ---------------------------------------------------

def _c906_config(tmp_path, rows, **over):
    return rtl_config(tmp_path, elf=ELF64, rows=rows, arch="riscv64", **over)


def _install(tmp_path, monkeypatch, request):
    if request.param == "docker":
        _c906_image()
        install_package(tmp_path, monkeypatch)
    else:
        _c906_native()
        install_native(tmp_path, monkeypatch)


@pytest.fixture(params=["docker", "native"])
def installed(tmp_path, monkeypatch, request):
    _install(tmp_path, monkeypatch, request)
    return request.param


@pytest.mark.parametrize("reg,bit,want", [
    ("x13", 4, Outcome.SDC), ("x14", 31, Outcome.CRASH), ("x12", 20, Outcome.TIMEOUT),
    ("x27", 9, Outcome.MASKED),
])
def test_controller_classes(installed, tmp_path, reg, bit, want):
    # target_registers names the ISA register, and so does the row; the
    # testbench is asked for the flip-flops that hold it.
    real = GPR.format(reg[1:])
    c = new_controller(_c906_config(tmp_path, rows=((1, 1300, reg, bit),),
                                    target_types=["register"], target_elements=None,
                                    target_registers=[reg]))
    assert [t.name for t in c._chosen] == [real]
    golden, res = golden_dir_from(c, tmp_path, elf=ELF64)
    assert (res.total_instructions, res.fim_init_icount) == (1699, 1142)
    c.set_instruction_budget(10 * res.total_instructions)
    c.prepare_injection(FaultSpec(0, 1300, "register", reg, bit))
    c.inject_register_fault(reg, 1 << bit, instruction_count=1300)
    run = c.continue_and_wait(timeout=120)
    clf = OutcomeClassifier(state_comparator=StateComparator(str(golden)))
    outcome = clf.classify(run.timed_out, run.crashed, run.output, run.error_message,
                           run.exit_code, c.last_observed_state(), run.completed)
    assert outcome == want
    # The row's cycle, and where the fault is in the program: the
    # instructions retired from the first one of fim_init (72 in all from
    # reset at cycle 1300, test_known_faults); the UART is the output.
    report = run.stats["injection_report"]
    assert report["cycle"] == 1300 and 0 <= report["instret"] < 72
    assert run.output == "" and res.output == ""
    with open(os.path.join(c.last_output_dir(), "injection_0001.json")) as fh:
        assert json.load(fh)["requested"]["target"] == real
    # hfim-sim-rtl 0.5.0: a run that did not end as the golden did is not
    # in the golden's state at its end; 0.4.x does not say.
    if want != Outcome.MASKED and "state_equal_at_end" in report:
        assert report["state_equal_at_end"] is False
    c.cleanup()


def test_the_campaign_arch_picks_the_design(installed, tmp_path):
    with pytest.raises(RTLSetupError, match="not a 64-bit RISC-V ELF"):
        new_controller(rtl_config(tmp_path, elf=SUM_ELF, arch="riscv64"))
    with pytest.raises(RTLSetupError, match="verilates no design for it"):
        new_controller(rtl_config(tmp_path, arch="aarch64"))
    # No arch: riscv32 (PicoRV32), as before the C906 design.
    c = new_controller(rtl_config(tmp_path))
    assert c.identity["design"] == "picorv32"
    c = new_controller(_c906_config(tmp_path, rows=((1, 1300, X13, 4),)))
    assert c.identity["design"] == "c906" and c.identity["targets"] > 4000
