# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The RTL backend on a design of several cores (hfim-sim-rtl 0.9.0, rocket4:
four Rocket cores on one clock), against a stand-in testbench that answers
with records shaped as PROTOCOL.md says (tests/fixtures/rtl/fake_rocket4.py)
and simulates nothing. These check what HFIM asks for and what it makes of
the answers: the design chosen by the board, num_cores and target_core, the
two instants (a uniform cycle, an arrival at a symbol), the replay checks
and the files a campaign writes. The real testbench's runs are recorded
with the release, not here."""
import csv
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from fim.campaigns.base_campaign import FaultSpec
from fim.core import rtl_plan
from fim.core.rtl_simulator import RTLSetupError, RTLSimulatorController
from tests.rtl_support import FIX, ROOT

STUB = FIX / "rocket4_stub_riscv64.elf"
FAKE = FIX / "fake_rocket4.py"
REGS = ["x1", "x2", "x8", "x9", "x10", "x11", "x12", "x13", "x14", "x15"]
sys.path.insert(0, str(FIX))
import fake_rocket4  # noqa: E402


def _machine(**over):
    entry = {"arch": "riscv64", "machine": "hfim-rtl-rocket4", "cpu": "rocket",
             "cpus": ["rocket"], "design": "rocket4", "binary": "rocket4", "cores": 4,
             "ram_base": "0x80000000", "ram_size": "0x10000000",
             "exit_device": "0x60000800", "uart": "0x60000000",
             "targets": "share/rocket4/targets.json", "families": ["register"],
             "models": ["bitflip"], "exit_addr": True, "crash_addr": True, "arrivals": True,
             "dcache_check": True, "mtime_cycles": 100}
    entry.update(over)
    return entry


def _package(tmp_path, monkeypatch, **entry_over):
    """hfim-sim-rtl 0.9.0's manifest shape, registered for the native form,
    its rocket4 testbench the stand-in (PicoRV32's a stub that never runs)."""
    prefix = tmp_path / "prefix"
    (prefix / "bin").mkdir(parents=True)
    for name, script in (("hfim-rtl-rocket4", f'exec "{sys.executable}" "{FAKE}" "$@"'),
                         ("hfim-rtl-picorv32", "exit 2"), ("hfim-rtl-c906", "exit 2")):
        p = prefix / "bin" / name
        p.write_text(f"#!/bin/sh\n{script}\n")
        p.chmod(0o755)
    for design, rows in (("rocket4", fake_rocket4.targets()),
                         ("picorv32", [{"name": f"cpuregs[{n}]", "width": 32, "kind": "flop",
                                        "arch_reg": f"x{n}"} for n in range(1, 32)])):
        (prefix / "share" / design).mkdir(parents=True)
        (prefix / "share" / design / "targets.json").write_text(json.dumps(rows))
    data = {
        "name": "hfim-sim-rtl", "version": "0.9.0", "core": ">=1.26.0,<2", "backends": ["rtl"],
        "protocol": 1, "batch": False, "read_trace": True, "checkpoints": False,
        "memory_faults": True, "designs": ["picorv32", "c906", "rocket4"],
        "boards": ["hfim-rtl-picorv32", "hfim-rtl-c906", "hfim-rtl-rocket4"],
        "archs": {"riscv32": {"machine": "hfim-rtl-picorv32", "cpu": "picorv32",
                              "design": "picorv32", "ram_base": "0x0", "ram_size": "0x20000",
                              "targets": "share/picorv32/targets.json"},
                  "riscv64": {"machine": "hfim-rtl-c906", "cpu": "c906", "design": "c906",
                              "ram_base": "0x80000000", "ram_size": "0x4000000",
                              "targets": "share/c906/targets.json"}},
        "machines": {"hfim-rtl-rocket4": _machine(**entry_over)},
        "runtime": {"native": {"root": str(prefix), "binary": {
            "riscv32": str(prefix / "bin" / "hfim-rtl-picorv32"),
            "riscv64": str(prefix / "bin" / "hfim-rtl-c906"),
            "rocket4": str(prefix / "bin" / "hfim-rtl-rocket4")}}},
    }
    home = tmp_path / "hfim_home"
    reg = home / "simulators" / "hfim-sim-rtl" / "0.9.0"
    reg.mkdir(parents=True)
    (reg / "manifest.yaml").write_text(yaml.safe_dump(data))
    monkeypatch.setenv("HFIM_HOME", str(home))
    monkeypatch.setenv("HFIM_RUNTIME", "native")
    monkeypatch.setenv("HFIM_SIM_RTL", "")
    monkeypatch.delenv("HFIM_SIM_RTL")
    log = tmp_path / "argv.log"
    monkeypatch.setenv("FAKE_ROCKET4_LOG", str(log))
    return log


def _board(tmp_path, name="hfim-rtl-rocket4", cores=4):
    path = tmp_path / f"board_{name}.yaml"
    path.write_text(yaml.safe_dump({"board": {"name": name, "architecture": "riscv64"},
                                    "cpu": {"cores": cores}}))
    return str(path)


def _config(tmp_path, **over):
    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    cfg = {"benchmark": "zephyr_pi", "seed": 1234, "num_injections": 20, "timeout": 60,
           "simulator": "hfim-sim-rtl@0.9.0", "simulator_backend": "rtl",
           "target_types": ["register"], "target_registers": list(REGS),
           "fault_model": "single_bit_flip", "num_cores": 4, "target_core": "random",
           "hang_icount_factor": 2,
           "observable_outputs": {"comparison": "exact", "variables": [{"name": "result"}]},
           "elf_path": str(STUB), "output_dir": str(out), "board_spec": _board(tmp_path)}
    cfg.update(over)
    return {k: v for k, v in cfg.items() if v is not None}


def _controller(cfg):
    c = RTLSimulatorController()
    c.setup(cfg)
    return c


def _runs(log):
    return [json.loads(l) for l in Path(log).read_text().splitlines()]


def _golden(c, tmp_path):
    g = tmp_path / "golden" / "zephyr_pi"
    g.mkdir(parents=True, exist_ok=True)
    res = c.run_golden(str(STUB), timeout=60)
    (g / "trace.json").write_text(json.dumps(res.trace, default=str))
    c.set_golden_dir(str(g))
    c.set_golden_top(res.total_instructions)
    c.set_instruction_budget(2 * res.total_instructions)
    return res


def _sym(name):
    from fim.utils.elf_parser import ELFParser
    return ELFParser(str(STUB)).get_symbol_address(name)


# -- the design, num_cores, target_core --------------------------------------

def test_the_board_picks_the_design_and_its_binary(tmp_path, monkeypatch):
    _package(tmp_path, monkeypatch)
    c = _controller(_config(tmp_path))
    assert c._machine == "hfim-rtl-rocket4" and c._cores == 4 and c._arch == "riscv64"
    assert c._binary.endswith("hfim-rtl-rocket4")
    assert c.identity["design"] == "rocket4"
    assert (c.identity["machine"], c.identity["cores"]) == ("hfim-rtl-rocket4", 4)
    # The register of a core is the target whose core and arch_reg it is.
    assert c._element("x10", 2) == fake_rocket4._name(2, 10)
    assert c._element("x1", 0).endswith("tile_prci_domain.element_reset_domain_rockettile"
                                        ".core.rf_ext.Memory[30]")
    assert c.draws_own_faults and c.honours_drawn_core


def test_a_campaign_without_the_board_keeps_the_arch_design(tmp_path, monkeypatch):
    _package(tmp_path, monkeypatch)
    c = RTLSimulatorController()
    from fim.core.rtl_view import rtl_view
    c._config = _config(tmp_path, board_spec=_board(tmp_path, "hfim-rtl-picorv32", 1),
                        arch="riscv32", num_cores=None, target_core=None)
    c._view = rtl_view(c._config)
    from fim.core.simulator_manifest import resolve_simulator
    from fim import __version__
    machine, entry, key = c._select_design(resolve_simulator(c._config, __version__))
    assert (machine, entry["design"], key) == (None, "picorv32", "riscv32")


def test_an_arch_that_is_not_the_boards_is_refused(tmp_path, monkeypatch):
    _package(tmp_path, monkeypatch)
    with pytest.raises(RTLSetupError, match="board 'hfim-rtl-rocket4' is the rocket4 design"):
        _controller(_config(tmp_path, arch="riscv32"))


@pytest.mark.parametrize("cores,needle", [
    (None, "num_cores: 1; the rocket4 design of hfim-sim-rtl@0.9.0 has 4 cores"),
    (2, "num_cores: 2; the rocket4 design of hfim-sim-rtl@0.9.0 has 4 cores"),
])
def test_num_cores_must_be_the_designs(tmp_path, monkeypatch, cores, needle):
    _package(tmp_path, monkeypatch)
    with pytest.raises(RTLSetupError, match=needle):
        _controller(_config(tmp_path, num_cores=cores, target_core=None))


def test_a_single_core_design_names_its_one_core(tmp_path, monkeypatch):
    _package(tmp_path, monkeypatch)
    cfg = _config(tmp_path, board_spec=_board(tmp_path, "hfim-rtl-picorv32", 1),
                  arch="riscv32", target_core=None)
    with pytest.raises(RTLSetupError, match="num_cores: 4; the picorv32 design of "
                                            "hfim-sim-rtl@0.9.0 has one core"):
        _controller(cfg)


@pytest.mark.parametrize("over,needle", [
    ({"target_types": ["flop"], "target_elements": ["all"], "target_registers": None},
     "fault: flop: the rocket4 design of hfim-sim-rtl@0.9.0 takes register faults only"),
    ({"target_types": ["memory"], "target_registers": None, "target_symbol": "result"},
     "fault: memory: hfim-sim-rtl@0.9.0 writes no memory faults on the rocket4 design"),
    ({"target_types": ["cache_l1d"], "target_registers": None},
     "fault: cache_l1d: the rocket4 design of hfim-sim-rtl@0.9.0 takes register faults only"),
    ({"fault_model": "stuck_at_0", "fault_persistence": "permanent"},
     "fault_model: stuck_at_0: the rocket4 design of hfim-sim-rtl@0.9.0 takes bit flips"),
])
def test_what_rocket4_does_not_take_is_refused(tmp_path, monkeypatch, over, needle):
    _package(tmp_path, monkeypatch)
    with pytest.raises(RTLSetupError, match=needle):
        _controller(_config(tmp_path, **over))


def test_float_registers_are_refused_at_load():
    cfg = {"simulator": "hfim-sim-rtl@0.9.0", "simulator_backend": "rtl",
           "target_types": ["register"], "target_registers": ["f5"],
           "observable_outputs": {"variables": [{"name": "result"}]}}
    with pytest.raises(rtl_plan.PlanRefused, match="target_registers: f5 is not a register "
                                                   "campaign on RTL yet"):
        rtl_plan.check_config(cfg)


def test_a_target_core_outside_the_design_is_refused(tmp_path, monkeypatch):
    # validate_config refuses it against num_cores; the controller too.
    _package(tmp_path, monkeypatch)
    with pytest.raises(RTLSetupError, match="target_core 5 is not a core of the rocket4"):
        _controller(_config(tmp_path, target_core=[1, 5]))


def test_breakpoint_on_a_design_without_arrivals_is_refused(tmp_path, monkeypatch):
    _package(tmp_path, monkeypatch, arrivals=False)
    with pytest.raises(RTLSetupError, match="records no arrivals at a symbol"):
        _controller(_config(tmp_path, injection_mode="breakpoint",
                            inject_at_symbol="test_thread"))


def test_breakpoint_needs_a_symbol_and_registers():
    base = {"simulator": "hfim-sim-rtl@0.9.0", "simulator_backend": "rtl",
            "target_types": ["register"], "target_registers": ["x1"],
            "observable_outputs": {"variables": [{"name": "result"}]},
            "injection_mode": "breakpoint"}
    with pytest.raises(rtl_plan.PlanRefused, match="name it with inject_at_symbol"):
        rtl_plan.check_config(base)
    rtl_plan.check_config(dict(base, inject_at_symbol="test_thread"))
    with pytest.raises(rtl_plan.PlanRefused, match="breakpoint on RTL injects register faults"):
        rtl_plan.check_config(dict(base, inject_at_symbol="test_thread", target_types=["flop"],
                                   target_elements=["all"]))


# -- the golden ---------------------------------------------------------------

def test_the_golden_asks_for_the_ends_and_records_the_cores(tmp_path, monkeypatch):
    log = _package(tmp_path, monkeypatch)
    c = _controller(_config(tmp_path))
    res = _golden(c, tmp_path)
    argv = _runs(log)[-1]
    assert argv[argv.index("--exit-addr") + 1] == hex(_sym("fim_exit"))
    assert argv[argv.index("--crash-addr") + 1] == hex(_sym("z_fatal_error"))
    assert argv[argv.index("--init-addr") + 1] == hex(_sym("fim_init"))
    assert "--dcache-check" in argv and "--arrival-addr" not in argv
    # rocket4 takes none of the single-core designs' golden options.
    for opt in ("--read-trace", "--sp-min", "--ram-trace", "--cache-trace", "--mhcr-trace"):
        assert opt not in argv
    assert f"{hex(_sym('fim_cpu_hart'))}:16" in argv
    assert (res.total_instructions, res.fim_init_icount) == (6000, 1000)
    rtl = res.trace["rtl"]
    assert len(rtl["cores"]) == 4 and (rtl["fim_init_core"], rtl["exit_core"]) == (1, 1)
    assert rtl["dcache_check"]["equal"] == 3
    assert res.trace["cpu_harts"] == [0, 1, 2, 3]
    assert "window_hits" not in res.trace and "arrivals" not in rtl
    assert res.observable_state["variables"]["result"]["value"][0] == 155
    assert res.output == "pi\n"


def test_a_breakpoint_golden_records_the_arrivals_in_the_window(tmp_path, monkeypatch):
    log = _package(tmp_path, monkeypatch)
    c = _controller(_config(tmp_path, injection_mode="breakpoint",
                            inject_at_symbol="test_thread"))
    assert not c.draws_own_faults
    res = _golden(c, tmp_path)
    argv = _runs(log)[-1]
    point = _sym("test_thread")
    assert argv[argv.index("--arrival-addr") + 1] == hex(point)
    arrivals = res.trace["rtl"]["arrivals"]
    # Cycle 500 is before fim_init (1000) and 6500 after the end (6000).
    assert arrivals["window"] == [[1200, 0], [1800, 1], [1800, 3], [2600, 2], [3100, 0]]
    assert (arrivals["total"], arrivals["per_core"]) == (7, [2, 1, 1, 1])
    assert res.trace["window_hits"] == {hex(point): 5}


def test_a_failed_observed_proof_refuses_the_golden(tmp_path, monkeypatch):
    _package(tmp_path, monkeypatch)
    c = _controller(_config(tmp_path))
    from fim.core import rtl_protocol
    orig = rtl_protocol.run

    def run(cmd, timeout, checkpoints_to=None):
        out = orig(cmd, timeout, checkpoints_to)
        out.record["dcache_check"]["equal"] = 2
        return out
    monkeypatch.setattr(rtl_protocol, "run", run)
    with pytest.raises(RTLSetupError, match="check of the observed reading fails"):
        c.run_golden(str(STUB), timeout=60)


# -- the draw and the replay --------------------------------------------------

def test_the_core_is_drawn_last_so_one_core_keeps_its_draw():
    from fim.utils.prng import SeededPRNG
    targets = [rtl_plan.Target(f"r{n}", 64, arch_reg=f"x{n}") for n in range(1, 4)]
    plain = rtl_plan.draw(SeededPRNG(7), 30, targets, (100, 900))
    fixed = rtl_plan.draw(SeededPRNG(7), 30, targets, (100, 900), cores=[2])
    assert [f + (2,) for f in plain] == fixed
    drawn = rtl_plan.draw(SeededPRNG(7), 200, targets, (100, 900), cores=[0, 1, 2, 3])
    assert {f[3] for f in drawn} == {0, 1, 2, 3}
    assert drawn == rtl_plan.draw(SeededPRNG(7), 200, targets, (100, 900), cores=[0, 1, 2, 3])


def test_the_icount_draw_gives_each_fault_a_core(tmp_path, monkeypatch):
    _package(tmp_path, monkeypatch)
    c = _controller(_config(tmp_path, target_core=[1, 3]))
    _golden(c, tmp_path)
    from fim.utils.prng import SeededPRNG
    faults = c.draw_faultlist(SeededPRNG(1234), 40, (1000, 6000))
    assert {f.target_core for f in faults} == {1, 3}
    assert all(f.target_name in REGS and 1000 <= f.instruction_count < 6000 for f in faults)
    rows = list(csv.DictReader(open(tmp_path / "out" / "faultlist.csv")))
    assert [int(r["target_core"]) for r in rows] == [f.target_core for f in faults]
    record = json.loads((tmp_path / "out" / "rtl_targets.json").read_text())
    assert (record["cores"], record["target_core"]) == (4, [1, 3])
    # The population is the registers of both cores the draw picks from.
    assert (record["bits_per_core"], record["chosen_bits"], record["bits"]) == (640, 1280, 1280)


def test_a_row_runs_on_its_core_at_its_cycle(tmp_path, monkeypatch):
    log = _package(tmp_path, monkeypatch)
    c = _controller(_config(tmp_path))
    _golden(c, tmp_path)
    spec = FaultSpec(0, 2000, "register", "x11", 7, target_core=2)
    c.check_replay([spec])
    c.prepare_injection(spec)
    c.select_injection_core(2)
    c.inject_register_fault("x11", 1 << 7, instruction_count=2000)
    run = c.continue_and_wait(timeout=60)
    assert run.completed and not run.error_message
    argv = _runs(log)[-1]
    assert argv[argv.index("--fault") + 1] == f"{fake_rocket4._name(2, 11)}:7:2000:bitflip"
    assert argv[argv.index("--exit-addr") + 1] == hex(_sym("fim_exit"))
    assert "--dcache-check" not in argv and "--arrival-addr" not in argv
    report = run.stats["injection_report"]
    assert report["cycle"] == 2000 and "arrival_core" not in report
    # Its instret counts from its own core's fim_init; core 2 ran none.
    assert "instret" not in report
    side = json.loads((tmp_path / "out" / "rtl_evidence" / "injection_0001.json").read_text())
    assert side["requested"]["core"] == 2


@pytest.mark.parametrize("row,needle", [
    (FaultSpec(0, 2000, "register", "x11", 7, target_core=4),
     "target_core 4 is not a core of the design \\(it has 4 cores, 0 to 3\\)"),
    (FaultSpec(0, 2000, "register", "x11", 7, target_core=0),
     "target_core 0 is not one the campaign's target_core allows \\(\\[1, 3\\]\\)"),
])
def test_replay_checks_the_target_core(tmp_path, monkeypatch, row, needle):
    _package(tmp_path, monkeypatch)
    c = _controller(_config(tmp_path, target_core=[1, 3]))
    _golden(c, tmp_path)
    with pytest.raises(rtl_plan.PlanRefused, match=needle):
        c.check_replay([row])


def test_a_single_core_design_refuses_a_row_on_another_core():
    targets = [rtl_plan.Target("cpuregs[5]", 32, arch_reg="x5")]
    rows = [FaultSpec(0, 10, "register", "x5", 1, target_core=1),
            FaultSpec(1, 10, "register", "x5", 1, target_core=0),
            FaultSpec(2, 10, "register", "x5", 1)]
    problems = rtl_plan.check_replay(rows, targets, 100, rtl_plan.REGISTER)
    assert problems == ["injection 1: target_core 1 is not a core of the design (it has one "
                        "core, 0)"]


def test_a_breakpoint_row_is_an_arrival_of_the_golden(tmp_path, monkeypatch):
    log = _package(tmp_path, monkeypatch)
    c = _controller(_config(tmp_path, injection_mode="breakpoint",
                            inject_at_symbol="test_thread"))
    _golden(c, tmp_path)
    point = _sym("test_thread")
    with pytest.raises(rtl_plan.PlanRefused, match="hit_instance 5 is not an arrival"):
        c.check_replay([FaultSpec(0, point, "register", "x1", 1, hit_instance=5)])
    with pytest.raises(rtl_plan.PlanRefused, match="is not the campaign's point"):
        c.check_replay([FaultSpec(0, point + 2, "register", "x1", 1, hit_instance=0)])
    # Arrival 2 is core 3 at cycle 1800, where core 1 arrives too; the
    # fault is on core 0.
    spec = FaultSpec(0, point, "register", "x9", 3, hit_instance=2, target_core=0)
    c.check_replay([spec])
    c.prepare_injection(spec)
    c.select_injection_core(0)
    c.inject_register_fault("x9", 1 << 3, instruction_count=point)
    run = c.continue_and_wait(timeout=60)
    argv = _runs(log)[-1]
    assert argv[argv.index("--fault") + 1] == f"{fake_rocket4._name(0, 9)}:3:1800:bitflip"
    report = run.stats["injection_report"]
    assert (report["cycle"], report["arrival_core"], report["harts_at_pc"]) == (1800, 3, "1;3")
    side = json.loads((tmp_path / "out" / "rtl_evidence" / "injection_0001.json").read_text())
    assert side["requested"]["arrival"] == {"hit_instance": 2, "cycle": 1800, "core": 3,
                                            "cores": [1, 3]}


def test_a_golden_of_another_point_is_refused_for_a_breakpoint_replay(tmp_path, monkeypatch):
    _package(tmp_path, monkeypatch)
    c = _controller(_config(tmp_path))
    _golden(c, tmp_path)       # no arrivals
    b = _controller(_config(tmp_path, injection_mode="breakpoint",
                            inject_at_symbol="test_thread"))
    b.set_golden_dir(str(tmp_path / "golden" / "zephyr_pi"))
    b.set_golden_top(6000)
    with pytest.raises(rtl_plan.PlanRefused, match="the golden records no arrivals at "
                                                   "test_thread"):
        b.check_replay([FaultSpec(0, _sym("test_thread"), "register", "x1", 1)])


# -- a campaign end to end ----------------------------------------------------

def _repo(tmp_path, **over):
    root = tmp_path / "repo"
    (root / "campaigns").mkdir(parents=True)
    (root / "hfim.yaml").write_text("template: t\nboard: board.yaml\n")
    (root / "board.yaml").write_text(yaml.safe_dump(
        {"board": {"name": "hfim-rtl-rocket4", "architecture": "riscv64"},
         "cpu": {"cores": 4, "harts": [{"hart": k, "core": f"rocket{k}", "cluster": 0}
                                       for k in range(4)]}}))
    elf = root / "benchmarks" / "zephyr_pi" / "build" / "zephyr_pi_riscv64.elf"
    elf.parent.mkdir(parents=True)
    shutil.copy(STUB, elf)
    cfg = {"benchmark": "zephyr_pi", "arch": "riscv64", "seed": 1234, "num_injections": 12,
           "timeout": 60, "simulator": "hfim-sim-rtl@0.9.0", "simulator_backend": "rtl",
           "target_types": ["register"], "target_registers": REGS,
           "fault_model": "single_bit_flip", "num_cores": 4, "target_core": "random",
           "hang_icount_factor": 2,
           "observable_outputs": {"comparison": "exact", "variables": [{"name": "result"}]}}
    cfg.update(over)
    (root / "campaigns" / "rtl.yaml").write_text(yaml.safe_dump(cfg))
    return root, elf


def _run(root, *argv):
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(
        p for p in (str(ROOT), os.environ.get("PYTHONPATH", "")) if p))
    return subprocess.run([sys.executable, "-m", *argv], cwd=str(root), capture_output=True,
                          text=True, timeout=600, env=env)


def _campaign(root, elf):
    g = _run(root, "fim.scripts.run_golden", "zephyr_pi", "--backend", "rtl",
             "--config", "campaigns/rtl.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stdout[-3000:] + g.stderr[-3000:]
    r = _run(root, "fim.scripts.run_campaign", "campaigns/rtl.yaml")
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-4000:]
    out = [d for d in (root / "results").iterdir() if (d / "injections.csv").is_file()]
    assert len(out) == 1, list((root / "results").iterdir())
    with open(out[0] / "injections.csv", newline="") as f:
        return out[0], list(csv.DictReader(f))


def test_a_drawn_campaign_on_four_cores(tmp_path, monkeypatch):
    _package(tmp_path, monkeypatch)
    root, elf = _repo(tmp_path)
    out, rows = _campaign(root, elf)
    assert len(rows) == 12
    assert {r["target_core"] for r in rows} <= {"0", "1", "2", "3"}
    assert all(r["cycle"] == r["instruction_count"] for r in rows)
    for r in rows:
        want = {"x2": "crash", "x10": "sdc"}.get(r["target_name"], "masked")
        assert r["outcome"] == want, r
    assert "arrival_core" not in rows[0] and "inject_symbol" not in rows[0]
    text = (out / "results.txt").read_text()
    assert "PER-HART BREAKDOWN (target_core)" in text and "rocket3 (0/3)" in text
    assert "Bits chosen:     2560" in text and "of each of cores [0, 1, 2, 3]" in text
    assert "faultlist_qemu.csv: not written" in text
    assert not (out / "faultlist_qemu.csv").exists()
    header = (out / "report.tsv").read_text().splitlines()[0].split("\t")
    assert header[-3:] == ["target_core", "target_cluster", "target_pc"]


def test_a_breakpoint_campaign_draws_as_the_other_backends(tmp_path, monkeypatch):
    _package(tmp_path, monkeypatch)
    root, elf = _repo(tmp_path, injection_mode="breakpoint", inject_at_symbol="test_thread")
    out, rows = _campaign(root, elf)
    point = _sym("test_thread")
    arrivals = [[1200, 0], [1800, 1], [1800, 3], [2600, 2], [3100, 0]]
    for r in rows:
        assert int(r["instruction_count"]) == point and r["inject_symbol"] == "test_thread"
        k = int(r["hit_instance"] or 0)
        assert int(r["cycle"]) == arrivals[k][0] and int(r["arrival_core"]) == arrivals[k][1]
        assert r["harts_at_pc"] == ("1;3" if arrivals[k][0] == 1800 else str(arrivals[k][1]))
    # The shared draw: register, bit, hit, core, from the campaign seed, as
    # FaultlistBuilder draws them for QEMU and the hardware.
    from fim.utils.prng import SeededPRNG
    prng = SeededPRNG(1234)
    for r in rows:
        assert r["target_name"] == prng.choice(REGS)
        assert int(r["bit_position"]) == prng.randint(0, 63)
        assert int(r["hit_instance"] or 0) == prng.randint(0, 4)
        assert int(r["target_core"]) == prng.randint(0, 3)
    header = (out / "report.tsv").read_text().splitlines()[0].split("\t")
    assert header[-2:] == ["arrival_core", "harts_at_pc"]
    text = (out / "results.txt").read_text()
    assert f"Point:           test_thread ({hex(point)}), 5 arrivals in the golden's window " \
           f"(by core: 0: 2, 1: 1, 2: 1, 3: 1)" in text
    assert "Population:      12800 faults (arrival x core x register x bit)" in text
    assert "a replayed faultlist" not in text

    # Its injections.csv, with instruction_count blanked, replays the same
    # rows by symbol (the form a list shared with another ELF takes).
    listed = root / "campaigns" / "list.csv"
    with open(listed, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["injection_id", "inject_symbol", "instruction_count", "target_type",
                    "target_name", "bit_position", "hit_instance", "target_core"])
        for r in rows:
            w.writerow([r["injection_id"], "test_thread", "", "register", r["target_name"],
                        r["bit_position"], r["hit_instance"] or 0, r["target_core"]])
    cfg = yaml.safe_load((root / "campaigns" / "rtl.yaml").read_text())
    cfg["faultlist_csv"] = "campaigns/list.csv"
    (root / "campaigns" / "rtl.yaml").write_text(yaml.safe_dump(cfg))
    shutil.move(str(out), str(tmp_path / "first"))
    again, replayed = _campaign(root, elf)
    assert "Population:      a replayed faultlist at these arrivals" in (again / "results.txt").read_text()
    keep = ("injection_id", "instruction_count", "cycle", "target_name", "bit_position",
            "hit_instance", "target_core", "arrival_core", "harts_at_pc", "outcome")
    assert [{k: r[k] for k in keep} for r in replayed] == [{k: r[k] for k in keep}
                                                           for r in rows]


def test_a_replayed_symbol_row_must_be_its_symbol(tmp_path, monkeypatch):
    _package(tmp_path, monkeypatch)
    root, elf = _repo(tmp_path, injection_mode="breakpoint", inject_at_symbol="test_thread",
                      faultlist_csv="campaigns/list.csv")
    (root / "campaigns" / "list.csv").write_text(
        "injection_id,inject_symbol,instruction_count,target_type,target_name,bit_position,"
        "hit_instance,target_core\n"
        f"1,test_thread,{_sym('test_thread') + 4},register,x1,1,0,0\n"
        "2,no_such_symbol,,register,x1,1,0,0\n"
        "3,test_thread,,register,x1,1,9,0\n")
    g = _run(root, "fim.scripts.run_golden", "zephyr_pi", "--backend", "rtl",
             "--config", "campaigns/rtl.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stderr[-2000:]
    r = _run(root, "fim.scripts.run_campaign", "campaigns/rtl.yaml")
    text = r.stdout + r.stderr
    assert r.returncode != 0
    assert "is not test_thread" in text and "'no_such_symbol' is not in the ELF" in text


# -- target_core: arriving ----------------------------------------------------

def test_arriving_puts_each_fault_on_the_arriving_core(tmp_path, monkeypatch):
    log = _package(tmp_path, monkeypatch)
    c = _controller(_config(tmp_path, injection_mode="breakpoint",
                            inject_at_symbol="test_thread", target_core="arriving"))
    _golden(c, tmp_path)
    point = _sym("test_thread")
    # Arrival 3 is core 3 at cycle 1800 (core 1 arrives on that cycle too).
    spec = FaultSpec(0, point, "register", "x9", 3, hit_instance=2)
    c.check_replay([spec])
    c.prepare_injection(spec)
    c.select_injection_core(0)         # what injection_core picks; arriving overrides it
    c.inject_register_fault("x9", 1 << 3, instruction_count=point)
    run = c.continue_and_wait(timeout=60)
    argv = _runs(log)[-1]
    assert argv[argv.index("--fault") + 1] == f"{fake_rocket4._name(3, 9)}:3:1800:bitflip"
    report = run.stats["injection_report"]
    assert (report["target_core"], report["arrival_core"], report["harts_at_pc"]) == (3, 3, "1;3")
    with pytest.raises(rtl_plan.PlanRefused, match="target_core 1 is not the core of arrival 2 "
                                                   "\\(3\\), which target_core: arriving injects"):
        c.check_replay([FaultSpec(0, point, "register", "x9", 3, hit_instance=2, target_core=1)])
    c.check_replay([FaultSpec(0, point, "register", "x9", 3, hit_instance=2, target_core=3)])


def test_an_arriving_campaign_records_the_arrival_as_target_core(tmp_path, monkeypatch):
    _package(tmp_path, monkeypatch)
    root, elf = _repo(tmp_path, injection_mode="breakpoint", inject_at_symbol="test_thread",
                      target_core="arriving")
    out, rows = _campaign(root, elf)
    arrivals = [[1200, 0], [1800, 1], [1800, 3], [2600, 2], [3100, 0]]
    for r in rows:
        k = int(r["hit_instance"] or 0)
        assert r["target_core"] == r["arrival_core"] == str(arrivals[k][1])
    # No hart is drawn: register, bit and hit as the shared draw gives them.
    from fim.utils.prng import SeededPRNG
    prng = SeededPRNG(1234)
    for r in rows:
        assert (r["target_name"], int(r["bit_position"]), int(r["hit_instance"] or 0)) == \
               (prng.choice(REGS), prng.randint(0, 63), prng.randint(0, 4))
    text = (out / "results.txt").read_text()
    assert "target_core arriving: each fault on the core of its arrival" in text
    assert "Population:      3200 faults (arrival x register x bit)" in text


def test_an_rtl_golden_gets_the_campaigns_wall_cap_not_60_s(tmp_path, monkeypatch):
    # A rocket4 golden takes minutes: `hfim run` passes no --timeout, so the
    # cap is the campaign's numeric timeout, else RTL_GOLDEN_CAP_S.
    from fim.core.clock_view import injection_clock
    from fim.scripts.run_golden import RTL_GOLDEN_CAP_S
    assert injection_clock({"timeout": "auto"}).golden_cap(RTL_GOLDEN_CAP_S) == RTL_GOLDEN_CAP_S
    assert injection_clock({"timeout": 900}).golden_cap(RTL_GOLDEN_CAP_S) == 900
    _package(tmp_path, monkeypatch)
    root, elf = _repo(tmp_path, timeout=900)
    g = _run(root, "fim.scripts.run_golden", "zephyr_pi", "--backend", "rtl",
             "--config", "campaigns/rtl.yaml", "--elf", str(elf))
    assert g.returncode == 0 and "Golden wall cap: 900s" in g.stdout + g.stderr


def test_a_read_trace_prunes_nothing_on_several_cores(tmp_path, monkeypatch, caplog):
    # The draw picks one core's registers for every core: a read trace of
    # one core would leave out a register another core reads.
    _package(tmp_path, monkeypatch)
    c = _controller(_config(tmp_path))
    _golden(c, tmp_path)
    c.set_golden_trace({"read_trace": {"elements": [], "never_read": [fake_rocket4._name(0, 1)]}})
    from fim.utils.prng import SeededPRNG
    c.draw_faultlist(SeededPRNG(1), 10, (1000, 6000))
    record = json.loads((tmp_path / "out" / "rtl_targets.json").read_text())
    assert record["pruned"] == [] and record["bits"] == record["chosen_bits"]
    assert "nothing is pruned as never read" in caplog.text


def test_a_malformed_breakpoint_offset_names_its_key(tmp_path, monkeypatch):
    _package(tmp_path, monkeypatch)
    # Up to now the message named inject_at_symbol, which is in the ELF.
    with pytest.raises(RTLSetupError, match=r"inject_at_offset '0x1g' is not a number"):
        _controller(_config(tmp_path, injection_mode="breakpoint",
                            inject_at_symbol="test_thread", inject_at_offset="0x1g"))
