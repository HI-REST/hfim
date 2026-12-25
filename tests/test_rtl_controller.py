# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The RTL controller on the real hfim-sim-rtl testbench: golden, injection
and the common classifier's verdict from its evidence. The RTL modules
decide no outcome; every run is the Verilator testbench, in Docker or in
the package's native install."""
import json
import re

import pytest

from fim.analysis.classifier import Outcome, OutcomeClassifier
from fim.analysis.comparator import StateComparator
from fim.campaigns.base_campaign import FaultSpec
from fim.core import rtl_plan
from fim.core.rtl_simulator import RTLSetupError
from tests.rtl_support import (
    DMR_ELF, ROOT, SUM_ELF, golden_dir_from, install_native, install_package, new_controller,
    package_checkout, rtl_config, unset_root,
)
from tests.rtl_support import testbenches_stopped  # noqa: F401  (fixture)


def _verdict(tmp_path, monkeypatch, target, bit, cycle, elf=SUM_ELF, model="single_bit_flip",
             **over):
    install_package(tmp_path, monkeypatch)
    persistence = "transient" if model == "single_bit_flip" else "permanent"
    c = new_controller(rtl_config(tmp_path, elf=elf, rows=((1, cycle, target, bit),),
                                  fault_model=model, fault_persistence=persistence, **over))
    golden, res = golden_dir_from(c, tmp_path, elf=elf)
    c.set_instruction_budget(10 * res.total_instructions)
    c.prepare_injection(FaultSpec(0, cycle, "flop", target, bit))
    c.inject_register_fault(target, 1 << bit, instruction_count=cycle)
    run = c.continue_and_wait(timeout=60)
    clf = OutcomeClassifier(state_comparator=StateComparator(str(golden)))
    outcome = clf.classify(run.timed_out, run.crashed, run.output, run.error_message,
                           run.exit_code, c.last_observed_state(), run.completed)
    return outcome, run, c


def test_the_rtl_modules_decide_no_outcome():
    for name in ("rtl_simulator.py", "rtl_protocol.py", "rtl_plan.py"):
        text = (ROOT / "fim" / "core" / name).read_text()
        assert not re.search(r"\bOutcome\b|def classify|OutcomeClassifier", text), name


@pytest.mark.parametrize("code, want", [
    (0, Outcome.MASKED), (1, Outcome.DETECTED), (16, Outcome.CRASH), (-1, Outcome.CRASH)])
def test_the_exit_code_of_a_run_that_reached_fim_exit(code, want):
    """`sum`, seed 42, row 74: a fault that makes the program end with
    fim_exit(16) and equal observables is a crash, not masked. Needs no
    testbench: the evidence is built from its record."""
    from types import SimpleNamespace
    from fim.core.rtl_protocol import TestbenchRun
    from fim.core.rtl_simulator import RTLSimulatorController as C
    result = TestbenchRun(status="finished", crash_reason=None, exit_code=code, cycles=900,
                          max_cycles=9000, fim_init_cycle=100, mmio_result=None, observed={},
                          fault={"target": "cpuregs[14]", "cycle": 300, "applied": True,
                                 "before": "0x0", "after": "0x10"}, wall_seconds=0.1)
    me = SimpleNamespace(_view=SimpleNamespace(fault_model="single_bit_flip"),
                         _stats=C._stats, _arrival_report=C._arrival_report)
    run = C._verdict_evidence(me, result, {"cycle": 300, "mask": 1 << 4,
                                           "target": "cpuregs[14]"}, 0.1)
    assert run.completed and run.exit_code == code
    clf = OutcomeClassifier(golden_output="")
    assert clf.classify(run.timed_out, run.crashed, run.output, run.error_message,
                        run.exit_code, None, run.completed) == want


@pytest.mark.parametrize("code, pending, want", [
    (0, {"unready": 1}, Outcome.INFRASTRUCTURE_FAILURE),
    (0, {"unordered": 2}, Outcome.INFRASTRUCTURE_FAILURE),
    (0, {"releases": 1}, Outcome.INFRASTRUCTURE_FAILURE),
    (0, {"unready": 0, "unordered": 0, "releases": 0}, Outcome.MASKED),
    (1, {"unready": 1}, Outcome.DETECTED), (16, {"unready": 1}, Outcome.CRASH)])
def test_a_result_with_a_store_missing_decides_no_class(code, pending, want):
    """masked or sdc would rest on bytes the program had not finished
    writing; an exit code other than 0 decides the class without them."""
    from types import SimpleNamespace
    from fim.core.rtl_protocol import TestbenchRun
    from fim.core.rtl_simulator import RTLSimulatorController as C
    result = TestbenchRun(status="finished", crash_reason=None, exit_code=code, cycles=900,
                          max_cycles=9000, fim_init_cycle=100, mmio_result=None, observed={},
                          fault={"target": "cpuregs[14]", "cycle": 300, "applied": True,
                                 "before": "0x0", "after": "0x10"}, wall_seconds=0.1,
                          record={"observed_pending": pending})
    me = SimpleNamespace(_view=SimpleNamespace(fault_model="single_bit_flip"),
                         _stats=C._stats, _arrival_report=C._arrival_report)
    run = C._verdict_evidence(me, result, {"cycle": 300, "mask": 1 << 4,
                                           "target": "cpuregs[14]"}, 0.1)
    assert OutcomeClassifier(golden_output="").classify(
        run.timed_out, run.crashed, run.output, run.error_message,
        run.exit_code, None, run.completed) == want


def test_golden_counts_cycles_from_reset(tmp_path, monkeypatch):
    install_package(tmp_path, monkeypatch)
    c = new_controller(rtl_config(tmp_path))
    _, res = golden_dir_from(c, tmp_path)
    assert (res.total_instructions, res.fim_init_icount, res.fim_exit_icount) == (851, 63, 851)
    assert res.observable_state["variables"]["result"]["value"] == 155
    assert res.trace["rtl"]["targets_sha256"] == c.identity["targets_sha256"]


@pytest.mark.parametrize("target,bit,cycle,want", [
    ("cpuregs[27]", 5, 300, Outcome.MASKED),        # s11: never read
    ("cpuregs[14]", 4, 300, Outcome.SDC),           # a4: the accumulator, mid-loop
    ("cpuregs[12]", 1, 300, Outcome.TIMEOUT),       # a2: the loop bound, now never met
    ("reg_next_pc", 31, 300, Outcome.CRASH),        # fetch outside the memory map
])
def test_known_faults_get_the_expected_class(tmp_path, monkeypatch, target, bit, cycle, want):
    outcome, run, _ = _verdict(tmp_path, monkeypatch, target, bit, cycle)
    assert outcome == want, run.error_message
    if want == Outcome.TIMEOUT:
        assert run.timed_out and run.hang_cutoff and run.stats["rtl"]["cycles"] == 8510
    if want == Outcome.CRASH:
        assert "bus error fetch" in run.error_message


def test_a_detected_fault_on_the_duplicated_sum(tmp_path, monkeypatch):
    # a0, the accumulator of sum(), during the first copy: the copies disagree.
    outcome, run, _ = _verdict(tmp_path, monkeypatch, "cpuregs[10]", 3, 400, elf=DMR_ELF)
    assert outcome == Outcome.DETECTED and run.exit_code == 1


@pytest.mark.parametrize("model,want", [
    ("stuck_at_0", Outcome.SDC),
    # Held to the end: fim_exit() builds the exit device's address 0x100000
    # in a4 too, and bit 4 set sends the store to 0x100010.
    ("stuck_at_1", Outcome.CRASH),
])
def test_stuck_at_is_held_and_verified(tmp_path, monkeypatch, model, want):
    outcome, run, _ = _verdict(tmp_path, monkeypatch, "cpuregs[14]", 4, 300, model=model)
    assert outcome == want and run.rejected is None
    assert run.stats["rtl"]["reapplied"] > 0
    if want == Outcome.CRASH:
        assert "bus error store at 0x100010" in run.error_message


def test_an_unchanged_readback_is_infrastructure_never_masked(tmp_path, monkeypatch):
    # A parameter takes no write. The run itself is the golden's; only the
    # readback check keeps it out of masked.
    outcome, run, _ = _verdict(tmp_path, monkeypatch, "regfile_size", 1, 100)
    assert outcome == Outcome.INFRASTRUCTURE_FAILURE
    assert run.rejected and "unchanged" in run.rejected


def test_a_fault_after_the_end_never_landed(tmp_path, monkeypatch):
    outcome, run, _ = _verdict(tmp_path, monkeypatch, "cpuregs[14]", 4, 5000)
    assert outcome == Outcome.INFRASTRUCTURE_FAILURE and "never landed" in run.error_message


def test_evidence_sidecar(tmp_path, monkeypatch):
    _, run, c = _verdict(tmp_path, monkeypatch, "cpuregs[14]", 4, 300)
    ev = json.loads((tmp_path / "out" / "rtl_evidence" / "injection_0001.json").read_text())
    assert ev["requested"] == {"name": "cpuregs[14]", "target": "cpuregs[14]", "bit": 4,
                               "cycle": 300, "family": "flop",
                               "model": "single_bit_flip", "mask": "0x10", "budget_cycles": 8510}
    assert ev["observed"]["fault"]["applied"] is True
    report = run.stats["injection_report"]
    assert int(report["faulty_value"], 0) == int(report["original_value"], 0) ^ 0x10


def test_a_missing_image_is_refused_at_setup(tmp_path, monkeypatch):
    from tests.rtl_support import manifest
    data = manifest()
    data["runtime"] = {"docker": dict(data["runtime"]["docker"], image="rtl_hfim_absent:0")}
    install_package(tmp_path, monkeypatch, data)
    with pytest.raises(RTLSetupError, match="rtl_hfim_absent:0 .* is not on this host"):
        new_controller(rtl_config(tmp_path))


def test_a_container_that_dies_is_infrastructure(tmp_path, monkeypatch):
    install_package(tmp_path, monkeypatch)
    c = new_controller(rtl_config(tmp_path))
    golden_dir_from(c, tmp_path)
    c.set_instruction_budget(8510)
    c._binary = "/bin/false"          # the testbench exits without a record
    c.prepare_injection(FaultSpec(0, 300, "flop", "cpuregs[14]", 4))
    c.inject_register_fault("cpuregs[14]", 1 << 4, instruction_count=300)
    run = c.continue_and_wait(timeout=60)
    outcome = OutcomeClassifier(golden_output="").classify(run.timed_out, run.crashed, run.output,
                                           run.error_message, run.exit_code, None, run.completed)
    assert outcome == Outcome.INFRASTRUCTURE_FAILURE
    assert "container exited with 1" in run.error_message


def test_check_replay_refuses_unknown_targets_before_any_run(tmp_path, monkeypatch):
    install_package(tmp_path, monkeypatch)
    c = new_controller(rtl_config(tmp_path))
    c.set_golden_top(851)
    with pytest.raises(rtl_plan.PlanRefused, match="'x10' is not a state element"):
        c.check_replay([FaultSpec(0, 10, "flop", "x10", 0)])
    with pytest.raises(rtl_plan.PlanRefused, match="a register row in a fault: flop campaign"):
        c.check_replay([FaultSpec(0, 10, "register", "x10", 0)])


def test_config_refusals_name_every_problem():
    cfg = {"simulator_backend": "rtl", "target_types": ["tlb"], "fault_model": "stuck_at_0",
           "num_cores": 2, "injection_mode": "breakpoint"}
    with pytest.raises(rtl_plan.PlanRefused) as e:
        rtl_plan.check_config(cfg)
    text = str(e.value)
    for needle in ("simulator:", "fault: tlb is not on the RTL backend",
                   "fault_persistence: permanent",
                   "injection_mode: breakpoint on RTL injects at the arrivals",
                   "observable_outputs"):
        assert needle in text
    # num_cores is the design's to judge: setup refuses it with the count
    # of cores the design has (tests/test_rtl_multicore.py).
    assert "num_cores" not in text


def test_a_campaign_without_observables_is_refused():
    # Without observables a wrong sum would be counted masked.
    base = {"simulator": "rtl@0.1.0", "simulator_backend": "rtl", "target_types": ["register"],
            "target_registers": ["x5"],
            "fault_model": "single_bit_flip"}
    for outputs in (None, {}, {"comparison": "exact", "variables": []}):
        cfg = dict(base, **({} if outputs is None else {"observable_outputs": outputs}))
        with pytest.raises(rtl_plan.PlanRefused, match="observable_outputs: an RTL campaign"):
            rtl_plan.check_config(cfg)
    rtl_plan.check_config(dict(base, observable_outputs={"variables": [{"name": "result"}]}))
    rtl_plan.check_config(dict(base, observable_outputs={
        "memory_regions": [{"name": "r", "address": "0x2e4", "size": 4}]}))


def test_a_container_killed_mid_run_is_infrastructure(tmp_path, monkeypatch):
    import subprocess
    import threading
    import time
    from fim.core import rtl_protocol
    install_package(tmp_path, monkeypatch)
    c = new_controller(rtl_config(tmp_path, rows=((1, 492, "cpu_state", 2),)))
    golden_dir_from(c, tmp_path)
    # The core's state machine knocked off its path: still running at 20
    # million cycles, so the budget here is hours of simulation.
    c.set_instruction_budget(10**10)
    c.prepare_injection(FaultSpec(0, 492, "flop", "cpu_state", 2))
    c.inject_register_fault("cpu_state", 1 << 2, instruction_count=492)

    def kill():
        # Until docker kill finds the container running (its client may
        # still be creating it).
        for _ in range(300):
            time.sleep(0.1)
            with rtl_protocol._lock:
                names = list(rtl_protocol._live)
            if names and subprocess.run(["docker", "kill", names[0]],
                                        capture_output=True).returncode == 0:
                return
    threading.Thread(target=kill).start()
    run = c.continue_and_wait(timeout=120)
    outcome = OutcomeClassifier(golden_output="").classify(
        run.timed_out, run.crashed, run.output, run.error_message, run.exit_code, None,
        run.completed)
    assert outcome == Outcome.INFRASTRUCTURE_FAILURE and not run.timed_out
    assert "container exited with 137" in run.error_message
    assert rtl_protocol.kill_live() == []


def test_the_native_form_gives_the_known_faults_their_class(tmp_path, monkeypatch):
    prefix = install_native(tmp_path, monkeypatch)
    c = new_controller(rtl_config(tmp_path))
    assert c.identity["form"] == "native" and c.identity["image"] is None
    assert len(c.identity["binary_sha256"]) == 64
    assert c._binary == str(prefix / "bin" / "hfim-rtl-picorv32")
    golden, res = golden_dir_from(c, tmp_path)
    assert (res.total_instructions, res.fim_init_icount) == (851, 63)
    c.set_instruction_budget(8510)
    clf = OutcomeClassifier(state_comparator=StateComparator(str(golden)))
    got = []
    for i, (target, bit) in enumerate([("cpuregs[27]", 5), ("cpuregs[14]", 4),
                                       ("cpuregs[12]", 1), ("reg_next_pc", 31)]):
        c.prepare_injection(FaultSpec(i, 300, "flop", target, bit))
        c.inject_register_fault(target, 1 << bit, instruction_count=300)
        run = c.continue_and_wait(timeout=60)
        got.append(clf.classify(run.timed_out, run.crashed, run.output, run.error_message,
                                run.exit_code, c.last_observed_state(), run.completed))
    assert got == [Outcome.MASKED, Outcome.SDC, Outcome.TIMEOUT, Outcome.CRASH]


def test_a_missing_native_install_is_refused_at_setup(tmp_path, monkeypatch):
    """The native form registered, its prefix empty: refused before any run,
    naming the testbench it looked for."""
    import yaml
    text = (package_checkout() / "manifest.yaml").read_text().replace(
        "${HFIM_SIM_RTL}", str(tmp_path / "empty"))
    data = yaml.safe_load(text)
    reg = tmp_path / "hfim_home" / "simulators" / data["name"] / str(data["version"])
    reg.mkdir(parents=True)
    (reg / "manifest.yaml").write_text(text)
    monkeypatch.setenv("HFIM_HOME", str(tmp_path / "hfim_home"))
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    unset_root(monkeypatch)
    with pytest.raises(RTLSetupError, match="empty/bin/hfim-rtl-picorv32 .* not an executable"):
        new_controller(rtl_config(tmp_path))


def _tagged_picorv32(tmp_path):
    """The registered package's PicoRV32 target list with cpuregs[N] tagged
    xN, as hfim-sim-rtl 0.6.0 tags it; a package that tags them already is
    left as it is."""
    import os
    import yaml
    reg = next((tmp_path / "hfim_home" / "simulators").glob("*/*/manifest.yaml"))
    data = yaml.safe_load(reg.read_text())
    arch = data["archs"]["riscv32"]
    root = data["runtime"]["native"]["root"]
    path = arch["targets"] if os.path.isabs(arch["targets"]) else os.path.join(root, arch["targets"])
    targets = json.loads(open(path).read())
    if not any(t.get("arch_reg") for t in targets):
        for t in targets:
            m = re.match(r"^cpuregs\[(\d+)\]$", t["name"])
            if m:
                t["arch_reg"] = f"x{m.group(1)}"
        tagged = tmp_path / "targets_tagged.json"
        tagged.write_text(json.dumps(targets))
        arch["targets"] = str(tagged)
        reg.write_text(yaml.safe_dump(data))


def test_a_register_row_names_xn_and_writes_its_element(tmp_path, monkeypatch):
    """fault: register on PicoRV32: target_registers by ISA or ABI name, the
    row names xN, the testbench writes cpuregs[N], and the run is the one a
    flop row on cpuregs[N] gives."""
    install_native(tmp_path, monkeypatch)
    _tagged_picorv32(tmp_path)
    c = new_controller(rtl_config(tmp_path, rows=((1, 300, "x14", 4),), target_types=["register"],
                                  target_elements=None, target_registers=["a4", "x27"]))
    assert [t.name for t in c._chosen] == ["cpuregs[14]", "cpuregs[27]"]
    golden, res = golden_dir_from(c, tmp_path)
    c.set_instruction_budget(10 * res.total_instructions)
    c.check_replay([FaultSpec(0, 300, "register", "x14", 4)])
    with pytest.raises(rtl_plan.PlanRefused, match="'cpuregs\\[14\\]' is not an ISA register"):
        c.check_replay([FaultSpec(0, 300, "register", "cpuregs[14]", 4)])
    c.prepare_injection(FaultSpec(0, 300, "register", "x14", 4))
    c.inject_register_fault("x14", 1 << 4, instruction_count=300)
    run = c.continue_and_wait(timeout=60)
    clf = OutcomeClassifier(state_comparator=StateComparator(str(golden)))
    assert clf.classify(run.timed_out, run.crashed, run.output, run.error_message, run.exit_code,
                        c.last_observed_state(), run.completed) == Outcome.SDC
    ev = json.loads((tmp_path / "out" / "rtl_evidence" / "injection_0001.json").read_text())
    assert (ev["requested"]["name"], ev["requested"]["target"]) == ("x14", "cpuregs[14]")
    # The seeded draw names xN in its rows and faultlist.csv.
    c.set_golden_trace(res.trace["rtl"])
    from fim.utils.prng import SeededPRNG
    drawn = c.draw_faultlist(SeededPRNG(seed=4), 20, (res.fim_init_icount, res.total_instructions))
    assert {f.target_type for f in drawn} == {"register"}
    assert {f.target_name for f in drawn} <= {"x14", "x27"}
    rows = (tmp_path / "out" / "faultlist.csv").read_text().splitlines()
    assert all(",register,x" in r for r in rows[1:])
    c.cleanup()
