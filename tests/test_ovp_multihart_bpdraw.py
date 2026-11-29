# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""OVP breakpoint draws with several harts, offline on the fake driver and
the two-hart witness; nothing here runs the licensed simulator."""
import json
import shutil

import pytest
import yaml

from fim.campaigns.base_campaign import FaultSpec
from fim.core.ovp_plan import PlanRefused, check_replay
from fim.core.ovp_simulator import OVPSetupError
from tests.ovp_support import FIX, PIN, ROOT, driver_source, install_package, new_controller, ovp_config
from tests.test_ovp_outputs import _run

ELF = FIX / "mhwitness" / "mhwitness.elf"
FIM_INIT, FIM_EXIT, COMMON = 0x800000c0, 0x800000c4, 0x800000b8
OBS = {"comparison": "exact", "variables": [{"name": "obs", "type": "uint64_t[7]"}]}
HITS = {"0x800000c0": 1, "0x80000048": 33328, "0x800000b8": 2, "0x800000b4": 99990}
VISITS = {"0x800000b8": [1, 0]}


def _repo(tmp_path, **over):
    root = tmp_path / "repo"
    (root / "campaigns").mkdir(parents=True)
    (root / "hfim.yaml").write_text("template: t\n")
    (root / "board.yaml").write_text(yaml.safe_dump(
        {"board": {"name": "hfim-ovp-virt", "architecture": "riscv64"}, "cpu": {"cores": 1}}))
    elf = root / "benchmarks" / "mhwitness" / "build" / "mhwitness_riscv64.elf"
    elf.parent.mkdir(parents=True)
    shutil.copy(ELF, elf)
    cfg = {"benchmark": "mhwitness", "seed": 3, "num_injections": 3, "timeout": 30,
           "simulator": PIN, "simulator_backend": "ovp", "injection_mode": "breakpoint",
           "num_cores": 2, "target_types": ["register"], "target_registers": ["s1"],
           "fault_model": "single_bit_flip", "hang_icount_factor": 3.0,
           "observable_outputs": {"comparison": "exact",
                                  "variables": [{"name": "obs", "type": "uint64_t[7]"}]}}
    cfg.update(over)
    (root / "campaigns" / "b.yaml").write_text(yaml.safe_dump(cfg))
    return root, elf


def _key(root):
    from fim.core.artifacts import PlanRequest
    from fim.core.artifacts.adapters import service_for
    path = root / "campaigns" / "b.yaml"
    return service_for(str(path)).record("golden", PlanRequest(path)).key


def test_stepped_golden_and_key(tmp_path, monkeypatch):
    """A breakpoint draw with several harts needs
    hart_histogram (0.6.2 refused, 0.6.3 sets up); its golden is stepped and
    records the histogram over every hart and the visit order of a pc
    several harts visit; a replay campaign's golden is plain; the mode
    enters the golden key with several harts only (one hart unchanged)."""
    rec = tmp_path / "argv.jsonl"
    install_package(tmp_path, monkeypatch, {"original": "0x5a50", "golden_count": 300011,
                                            "window_hits": HITS, "window_visits": VISITS,
                                            "record_argv": str(rec)})
    root, elf = _repo(tmp_path)
    g = _run(root, "fim.scripts.run_golden", "mhwitness", "--backend", "ovp",
             "--config", "campaigns/b.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stdout[-3000:] + g.stderr[-3000:]
    trace = json.loads(next((root / "golden").rglob("trace.json")).read_text())
    assert trace["window_hits"] == HITS and trace["window_visits"] == VISITS
    assert trace["harts"]["measurement_mode"] == "stepped"
    argv = json.loads(rec.read_text().splitlines()[-1])["argv"]
    assert "--window-hits" in argv and "--stack-range" not in argv
    stepped = _key(root)

    (root / "campaigns" / "rows.csv").write_text(
        "injection_id,instruction_count,target_type,target_name,bit_position,hit_instance,"
        "target_core\n1,%d,register,s1,8,0,0\n" % COMMON)
    yml = root / "campaigns" / "b.yaml"
    cfg = yaml.safe_load(yml.read_text())
    yml.write_text(yaml.safe_dump(dict(cfg, faultlist_csv="campaigns/rows.csv")))
    assert _key(root) != stepped                       # plain and stepped never share a golden
    plain = new_controller(ovp_config(tmp_path, elf=ELF, num_cores=2, injection_mode="breakpoint",
                                      target_registers=["s1"], observable_outputs=OBS))
    assert not plain._stepped_multi
    drawn = ovp_config(tmp_path, elf=ELF, num_cores=2, injection_mode="breakpoint",
                       target_registers=["s1"], observable_outputs=OBS)
    drawn.pop("faultlist_csv")
    assert new_controller(drawn)._stepped_multi
    install_package(tmp_path / "old", monkeypatch, version="0.6.2")
    with pytest.raises(OVPSetupError, match="does not declare hart_histogram"):
        new_controller(dict(drawn, simulator="hfim-sim-ovp@0.6.2"))

    from fim.core.artifacts.adapters.simulator import PackageSimulator   # noqa: F401
    one = (ROOT / "fim" / "core" / "artifacts" / "adapters" / "simulator.py").read_text()
    assert 'if isinstance(v.num_cores, int) and v.num_cores > 1:' in one   # one hart: no new part


def test_fim_init_target(tmp_path, monkeypatch):
    """With several harts on 0.6.3 a target at fim_init is
    accepted and one at fim_exit refused (0.6.2 refuses both)."""
    def row(pc):
        return FaultSpec(index=0, instruction_count=pc, target_type="register", target_name="s1",
                         bit_position=0, hit_instance=0, target_core=0)
    code = (0x80000000, 0x800000d8)
    assert check_replay([row(FIM_INIT)], mode="breakpoint", harts=2, code=code,
                        edges=(FIM_EXIT,)) == ["x9"]
    with pytest.raises(PlanRefused, match="is not a target with several harts"):
        check_replay([row(FIM_EXIT)], mode="breakpoint", harts=2, code=code, edges=(FIM_EXIT,))
    with pytest.raises(PlanRefused, match="is not a target with several harts"):
        check_replay([row(FIM_INIT)], mode="breakpoint", harts=2, code=code,
                     edges=(FIM_INIT, FIM_EXIT))


def test_driver_counts_each_hart_and_targets_fim_init():
    """The driver's stepping golden counts each hart's executed
    instruction and writes the visit order of a pc several harts visit; the
    init breakpoint is the target's when the target is fim_init."""
    src = driver_source()
    step = src[src.index("if (stepping && opt.harts > 1) {"):]
    step = step[:step.index("goto finish;")]
    assert "if (!late) { who[n] = h; ran[n] = prev[h]; n++; }" in step
    assert "if (window) hitAddHart(ran[k], who[k]);" in step
    assert "if (next == opt.exitAddr) {" in step
    assert 'fprintf(f, " v=");' in src and "hits[i].seen & (hits[i].seen - 1)" in src
    assert "Bool bpAtInit = bpMode && bpPc == opt.initAddr && phase == PHASE_ARMED;" in src
    assert 'fail("bad_fault", "pc at fim_exit with harts > 1");' in src


def test_boundary_trace_is_diagnostic_only():
    """0.6.4's boundary trace is a bounded list of non-record
    lines in the driver's log, written from both multi-hart loops with every
    hart's count and pc; it is not a protocol record, so the host keeps it in
    driver.log and parses nothing from it."""
    src = driver_source()
    body = src[src.index("static void traceStop("):]
    body = body[:body.index("\n}\n")]
    assert "fprintf(stderr" in body and "emit(" not in body and "TRACE_LINES" in body
    assert "opProcessorPC(harts[g])" in body and "opProcessorICount(harts[g])" in body
    step = src[src.index("if (stepping && opt.harts > 1) {"):]
    assert "traceStop(h, sr, initSeen, False," in step[:step.index("goto finish;")]
    assert "traceStop(h, sr, initSeen, stepPending[h]," in src


def test_a_boundary_trace_line_is_no_record():
    """The host parses nothing from a boundary trace line."""
    from fim.core.ovp_protocol import parse_record
    assert parse_record("hfim-trace seq=3 hart=1 reason=addr init=0 step_pending=0 "
                        "counts=0,100000 pcs=0x80000000,0x80000094") is None


def test_slice_edges(tmp_path, monkeypatch):
    """A breakpoint draw with several harts needs
    slice_edges (0.6.3 and 0.6.4 refused, 0.6.5 sets up)."""
    drawn = ovp_config(tmp_path, elf=ELF, num_cores=2, injection_mode="breakpoint",
                       target_registers=["s1"], observable_outputs=OBS)
    drawn.pop("faultlist_csv")
    install_package(tmp_path, monkeypatch)
    assert new_controller(drawn)._stepped_multi
    for old in ("0.6.3", "0.6.4", "0.6.5"):
        install_package(tmp_path / old, monkeypatch, version=old)
        with pytest.raises(OVPSetupError, match="does not declare slice_edges: 2"):
            new_controller(dict(drawn, simulator=f"hfim-sim-ovp@{old}"))


def test_driver_slice_edges():
    """The driver derives a slice's instructions from the time slice and
    the harts' MIPS rate, finite and whole to the rounding of the product,
    and only the paths that use it refuse a run without it; the stepping
    golden counts a hart's last instruction of a slice at the change of
    hart, checked to be a multiple of the slice; breakpoint mode steps that
    instruction with no address breakpoint armed and arms them again on the
    resume, checked to follow another hart's run; the plain golden and the
    coordinate mode keep no edge before 0.6.7, which adds them."""
    src = driver_source()
    setup = src[src.index("Flt64 slice = opRootModuleGetSimulationTimeSlice(mi)"):]
    setup = setup[:setup.index("snprintf(hartInfo")]
    assert "OP_FP_MIPS" in setup and "fail(" not in setup            # computed, not refused
    assert "q >= 2.0 && q < 9007199254740992.0" in setup and "8.0 * DBL_EPSILON * q" in setup
    assert "slice_instructions=%" in src
    step = src[src.index("if (stepping && opt.harts > 1) {"):]
    step = step[:step.index("goto finish;")]
    assert 'if (!sliceQ) fail("slice", sliceWhy);' in step
    assert "if (c % sliceQ) {" in step and "done[last] = True;" in step
    assert "Bool late = done[h] && opProcessorICount(harts[h]) == rep[h] + 1;" in step
    loop = src[src.index("Bool stepPending[MAX_HARTS] = {0};"):]
    loop = loop[:loop.index("goto finish;")]
    # 0.6.7 keeps the edges in every mode; 0.6.5/0.6.6
    # in breakpoint mode only
    assert "Bool  edges = True;" in loop and "if (edges && !sliceQ) fail(\"slice\", sliceWhy);" in loop
    assert "if (othersCount((Uns32)h) == edgeOthers[h]) {" in loop
    edge = src[src.index("static Bool edgeContinue("):]
    edge = edge[:edge.index("\n}\n")]
    assert "if (now % sliceQ == sliceQ - 1) {" in edge and "bpSet(h, k, a, False);" in edge
    assert "opProcessorBreakpointICountSet(harts[h], 1);" in edge
    # 0.6.6: a step over the target ending on the edge judges the pc
    # reached before the edge step, once
    blk = loop[loop.index("Bool stepDone = stepPending[h];"):]
    blk = blk[:blk.index("if (!faultStop) {")]
    assert blk.index("if (now % sliceQ == sliceQ - 1") < blk.index("} else if (stepDone) {")
    assert "if (atBp && !seen) {" in blk


def test_relay_edges_every_mode():
    """From 0.6.7 the multi-hart loop keeps the
    slice edges in every mode (the plain golden and the coordinate mode too);
    the coordinate's stop is one of the staged hart's count-breakpoint
    targets, cleared with its pending edge when the fault is written, after
    which the instant's fim_init/fim_exit/vector checks run and the hart goes
    back to its edges."""
    src = driver_source()
    loop = src[src.index("Bool stepPending[MAX_HARTS] = {0};"):]
    loop = loop[:loop.index("goto finish;")]
    assert "Bool  edges = True;" in loop
    assert "opProcessorBreakpointICountSet(harts[faultHart], to);" not in loop
    assert "coordStop = coord - 1;" in loop
    coord = loop[loop.index("/* Coordinate: the staged hart's count breakpoint goes back"):]
    assert coord.index("coordStop = 0;") < coord.index("edgePending[faultHart] = False;") \
        < coord.index("if (pc == opt.initAddr && !initSeen) {") \
        < coord.index("if (!edgeContinue(faultHart, !initSeen, False, False,")
    edge = src[src.index("static Bool edgeContinue("):]
    edge = edge[:edge.index("\n}\n")]
    assert "if (coordStop && h == coordHart && coordStop > now && coordStop - now < d)" in edge
