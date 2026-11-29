# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""OVP breakpoint mode, PC exclusions and .stack-live, offline on the
protocol-3 fake driver and the breakpoint witness ELF. The fake is given the
golden the witness listing predicts; nothing here runs the licensed
simulator."""
import csv
import json
import os
import re
import shutil

import pytest
import yaml

from fim.campaigns.base_campaign import FaultSpec
from fim.campaigns.memory_campaign import MemoryCampaign, fold_into_live_stack
from fim.campaigns.register_campaign import RegisterCampaign
from fim.core.ovp_plan import PlanRefused, check_config, check_replay
from fim.core.ovp_protocol import ProtocolError, Record, _stop_problem, run_attempt
from fim.core.ovp_simulator import OVPSetupError
from fim.utils.prng import SeededPRNG
from tests.ovp_support import (
    FIX, PIN, ROOT, VERSION, driver_source, install_package, new_controller, ovp_config,
)
from tests.test_ovp_outputs import _run

ELF = FIX / "bpwitness" / "bpwitness.elf"
# The golden the witness listing predicts.
HITS = {"0x80000050": 1, "0x8000000c": 1, "0x80000010": 1, "0x80000014": 4,
        "0x80000018": 4, "0x8000001c": 4, "0x80000020": 1, "0x8000003c": 1,
        "0x80000040": 1, "0x80000044": 1, "0x80000048": 1, "0x8000004c": 1,
        "0x80000024": 1, "0x80000028": 1, "0x8000002c": 1, "0x80000030": 1,
        "0x80000034": 1}
GOLDEN = {"golden_count": 29, "init_count": 3, "window_hits": HITS, "sp_min": "0x80004060",
          "sp": "0x80004060"}
STACK_LO, STACK_TOP = 0x80000070, 0x80004070
STABLE = ("instruction_count", "target_type", "target_name", "bit_position", "hit_instance")


def _bp_repo(tmp_path, **cfg):
    root = tmp_path / "repo"
    (root / "campaigns").mkdir(parents=True)
    (root / "hfim.yaml").write_text("template: t\n")
    (root / "board.yaml").write_text(yaml.safe_dump(
        {"board": {"name": "hfim-ovp-virt", "architecture": "riscv64"}, "cpu": {"cores": 1}}))
    elf = root / "benchmarks" / "bpwitness" / "build" / "bpwitness_riscv64.elf"
    elf.parent.mkdir(parents=True)
    shutil.copy(ELF, elf)
    base = {"benchmark": "bpwitness", "seed": 3, "num_injections": 6, "timeout": 30,
            "simulator": PIN, "simulator_backend": "ovp", "injection_mode": "breakpoint",
            "target_types": ["register"], "target_registers": ["s0"],
            "fault_model": "single_bit_flip", "hang_icount_factor": 3.0,
            "observable_outputs": {"comparison": "exact",
                                   "variables": [{"name": "result", "type": "uint64_t"}]}}
    base.update(cfg)
    base = {k: v for k, v in base.items() if v is not None}
    (root / "campaigns" / "bp.yaml").write_text(yaml.safe_dump(base))
    return root, elf


def _run_campaign(root, elf, all_infra=False):
    g = _run(root, "fim.scripts.run_golden", "bpwitness", "--backend", "ovp",
             "--config", "campaigns/bp.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stdout[-3000:] + g.stderr[-3000:]
    r = _run(root, "fim.scripts.run_campaign", "campaigns/bp.yaml")
    # A campaign whose every row is an infrastructure failure exits 1.
    assert r.returncode == (1 if all_infra else 0), r.stdout[-3000:] + r.stderr[-3000:]
    out = [d for d in (root / "results").iterdir() if (d / "injections.csv").is_file()]
    assert len(out) == 1
    with open(out[0] / "injections.csv", newline="") as f:
        return out[0], list(csv.DictReader(f))


def _cell(v):
    return "" if v is None else str(v)


def _rows(rows):
    return [{k: _cell(r.get(k)) for k in STABLE} for r in rows]


def _qemu_draw(cls, tmp_path, root, **attrs):
    data = yaml.safe_load((root / "campaigns" / "bp.yaml").read_text())
    for k in ("simulator", "simulator_backend", "hang_icount_factor"):
        data.pop(k, None)
    data.update(output_dir=str(tmp_path / "qemu-out"), elf_path=str(ELF))
    q = tmp_path / "qemu.yaml"
    q.write_text(yaml.safe_dump(data))
    from fim.utils.elf_parser import ELFParser
    c = cls(str(q))
    c.prng = SeededPRNG(seed=data["seed"])
    c.elf_parser = ELFParser(str(ELF))
    c.total_instructions, c.fim_init_icount = 30, 4
    c.window_hits = {int(k, 16): v for k, v in HITS.items()}
    for k, v in attrs.items():
        setattr(c, k, v)
    return [{k: _cell(f.to_dict().get(k)) for k in STABLE} for f in c._generate_faultlist()]


def _row(pc, hit=0, name="s0", bit=0, kind="register"):
    return FaultSpec(index=0, instruction_count=pc, target_type=kind, target_name=name,
                     bit_position=bit, hit_instance=hit)


def test_breakpoint_plan(tmp_path, monkeypatch):
    """Breakpoint mode, inject_at_*, injection_pc_exclude and
    .stack-live are accepted; timer is refused; breakpoint mode and
    .stack-live need a protocol-3 package; in breakpoint mode a row's pc must
    be in the code and aligned, and hit_instance is only a breakpoint column."""
    base = ovp_config(tmp_path, elf=ELF, target_registers=["s0"])
    base.pop("faultlist_csv")
    for over in ({"injection_mode": "breakpoint"},
                 {"injection_mode": "breakpoint", "inject_at_symbol": "leaf_sd"},
                 {"injection_mode": "breakpoint",
                  "injection_pc_exclude": ["0x80000014-0x8000001f"]},
                 {"target_types": ["memory"], "section": ".stack-live",
                  "memory_access_size": 8}):
        check_config(dict(base, **over))
    with pytest.raises(PlanRefused, match="not supported on OVP"):
        check_config(dict(base, injection_mode="timer"))
    install_package(tmp_path, monkeypatch, version="0.3.1")
    old = dict(base, simulator="hfim-sim-ovp@0.3.1")
    for over in ({"injection_mode": "breakpoint"},
                 {"target_types": ["memory"], "section": ".stack-live",
                  "memory_access_size": 8}):
        with pytest.raises(OVPSetupError, match="need protocol 3"):
            new_controller(dict(old, **over))
    code = (0x80000000, 0x80000068)
    assert check_replay([_row(0x80000014, 3)], mode="breakpoint", code=code) == ["x8"]
    for pc, needle in ((0x80001000, "outside the program's code"), (0x80000015, "aligned")):
        with pytest.raises(PlanRefused, match=needle):
            check_replay([_row(pc)], mode="breakpoint", code=code)
    with pytest.raises(PlanRefused, match="breakpoint-mode column"):
        check_replay([_row(10, hit=2)])


def test_pc_hit_exchange(tmp_path, monkeypatch):
    """The (pc, hit) fault is staged as such, the host resumes only on
    a stop at that pc and hit, a hit beyond the pc's window executions never
    lands (an infrastructure diagnostic), and a protocol-2 driver is refused."""
    paths = install_package(tmp_path, monkeypatch, dict(GOLDEN, stop_count=15))
    argv = [str(paths["driver"]), "--program", "x", "--init-addr", "0x1", "--exit-addr", "0x2"]
    fault = {"id": 1, "target": "reg", "reg": "s0", "pc": 0x80000014, "hit": 3}
    att = run_attempt(argv, dict(os.environ), str(tmp_path), 30, fault=fault,
                      write_value=lambda o: o ^ 2)
    assert att.aborted_reason is None and att.end["injected"] == "1"
    assert (att.stopped["pc_target"], att.stopped["hit"], att.stopped["pc"]) == \
        ("0x80000014", "3", "0x80000014")
    rec = Record("STOPPED", {"id": "1", "target": "reg", "reg": "s0", "pc_target": "0x80000014",
                             "hit": "2", "pc": "0x80000014", "count": "12"})
    assert "staged 0x80000014 hit 3" in _stop_problem(rec, fault)
    miss = run_attempt(argv, dict(os.environ), str(tmp_path), 30,
                       fault=dict(fault, hit=4), write_value=lambda o: o ^ 1)
    assert miss.stopped is None and miss.end["landed"] == "0"
    # fim_exit's entry is outside the window [fim_init, fim_exit): never lands.
    out = run_attempt(argv, dict(os.environ), str(tmp_path), 30,
                      fault=dict(fault, pc=0x80000054, hit=0), write_value=lambda o: o ^ 1)
    assert out.stopped is None and out.written is None and out.end["landed"] == "0"
    install_package(tmp_path / "p2", monkeypatch, dict(GOLDEN, protocol=2))
    with pytest.raises(ProtocolError, match="need driver protocol 3"):
        run_attempt([str(tmp_path / "p2" / "sim" / "hfim-sim-ovp" / VERSION / "bin" /
                         "hfim-ovp-driver"), "--program", "x", "--init-addr", "1",
                     "--exit-addr", "2"], dict(os.environ), str(tmp_path), 30, fault=fault,
                    write_value=lambda o: o)


def test_golden_histogram_and_envelope(tmp_path, monkeypatch):
    """The protocol-3 golden's window histogram (hex keys, as QEMU's
    plugin writes them) and SP envelope (sp_min, __stack_top) reach
    trace.json; a protocol-2 package's golden records neither."""
    install_package(tmp_path, monkeypatch, GOLDEN)
    root, elf = _bp_repo(tmp_path)
    g = _run(root, "fim.scripts.run_golden", "bpwitness", "--backend", "ovp",
             "--config", "campaigns/bp.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stdout[-3000:] + g.stderr[-3000:]
    trace = json.loads(next((root / "golden").rglob("trace.json")).read_text())
    assert trace["window_hits"] == HITS
    assert (trace["fim_init_icount"], trace["total_instructions"]) == (4, 30)
    assert (trace["stack_sp_min"], trace["stack_sp_initial"]) == (0x80004060, STACK_TOP)
    argv = [json.loads(l)["argv"] for l in []]  # noqa: F841 (argv recorded below)
    sub = tmp_path / "old"
    sub.mkdir()
    install_package(sub, monkeypatch, dict(GOLDEN, protocol=2), version="0.3.1")
    root2, elf2 = _bp_repo(sub, injection_mode=None, simulator="hfim-sim-ovp@0.3.1")
    g = _run(root2, "fim.scripts.run_golden", "bpwitness", "--backend", "ovp",
             "--config", "campaigns/bp.yaml", "--elf", str(elf2))
    assert g.returncode == 0, g.stdout[-3000:] + g.stderr[-3000:]
    old = json.loads(next((root2 / "golden").rglob("trace.json")).read_text())
    assert "window_hits" not in old and old.get("stack_sp_min") is None


@pytest.mark.parametrize("extra", [
    {},
    {"injection_pc_exclude": ["0x80000014-0x8000001f"]},
    {"inject_at_symbol": "leaf_sd"},
])
def test_breakpoint_draw_equals_qemu(tmp_path, monkeypatch, extra):
    """A breakpoint OVP campaign draws, through run_golden +
    run_campaign, the (pc, hit, bit) faultlist a QEMU campaign draws from
    the same histogram and seed; excluded pcs are never drawn; a pinned
    symbol pins every row."""
    install_package(tmp_path, monkeypatch, GOLDEN)
    root, elf = _bp_repo(tmp_path, **extra)
    out, rows = _run_campaign(root, elf)
    got = _rows(rows)
    want = _qemu_draw(RegisterCampaign, tmp_path, root)
    assert got == want, (got, want)
    pcs = [int(r["instruction_count"]) for r in rows]
    if "injection_pc_exclude" in extra:
        assert not any(0x80000014 <= pc <= 0x8000001f for pc in pcs)
    if "inject_at_symbol" in extra:
        assert set(pcs) == {0x80000040} and {r["hit_instance"] for r in rows} == {"0"}
    for r in rows:
        assert f"0x{int(r['instruction_count']):x}" in HITS
        assert int(r["hit_instance"]) < HITS[f"0x{int(r['instruction_count']):x}"]


def test_stack_live_fold_and_exchange(tmp_path, monkeypatch):
    """The live-stack fold is one function the QEMU path calls too;
    an OVP breakpoint .stack-live campaign folds each row's placeholder into
    [live sp, __stack_top) at the stop, writes there through the deferred
    exchange, and records the injected address; a live sp outside the
    reservation is an infrastructure diagnostic."""
    src = (ROOT / "fim" / "campaigns" / "memory_campaign.py").read_text()
    retarget = src[src.index("def _post_breakpoint_retarget"):src.index("def inject_fault")]
    assert "fold_into_live_stack(" in retarget
    for ph, want in ((0x80000070, 0x80004060), (0x80000078, 0x80004068),
                     (0x80003ff0, 0x80004060), (0x80003ff8, 0x80004068)):
        assert fold_into_live_stack(0x80004060, STACK_TOP, 8, hex(ph), None) == want
    with pytest.raises(ValueError, match="outside the stack reservation"):
        fold_into_live_stack(STACK_TOP, STACK_TOP, 8, "0x80000070", None)

    install_package(tmp_path, monkeypatch, dict(GOLDEN, mem_bytes="0c00000000000000"))
    root, elf = _bp_repo(tmp_path, target_types=["memory"], target_registers=None,
                         section=".stack-live", memory_access_size=8,
                         inject_at_symbol="leaf_ld", num_injections=4)
    out, rows = _run_campaign(root, elf)
    plan = json.loads((out / "faultlist.json").read_text())
    faults = plan["faults"] if isinstance(plan, dict) else plan
    for r, f in zip(rows, faults):
        want = fold_into_live_stack(0x80004060, STACK_TOP, 8, f["target_name"], None)
        assert int(r["target_name"], 16) == want and int(r["instruction_count"]) == 0x80000044
        ev = json.loads(next((out / "ovp_evidence").glob(
            f"injection_{int(r['injection_id']):04d}.json")).read_text())
        assert ev["observed"]["address_injected"] == f"0x{want:x}"
        assert ev["observed"]["stop_sp"] == "0x80004060"
        assert ev["requested"]["address_rule"] == "live stack (deferred)"

    sub = tmp_path / "outside"
    sub.mkdir()
    install_package(sub, monkeypatch, dict(GOLDEN, sp=hex(STACK_TOP)))
    root2, elf2 = _bp_repo(sub, target_types=["memory"], target_registers=None,
                           section=".stack-live", memory_access_size=8,
                           inject_at_symbol="loop", num_injections=1)
    out2, rows2 = _run_campaign(root2, elf2, all_infra=True)
    assert rows2[0]["outcome"] == "infrastructure_failure"
    assert "no live-stack address" in rows2[0]["error_message"]
    assert "outside the stack reservation" in rows2[0]["error_message"]


def test_driver_one_breakpoint_per_address_and_window_envelope():
    """Source checks: the target pc is armed only when it is not already
    the init, exit or vector breakpoint (a second one at fim_init would stay
    pending after the fault and end the run as a stop at the same instant);
    the SP envelope is sampled only inside the
    window, with the histogram (version 3 caught `la sp`'s transient)."""
    src = driver_source()
    assert "if (bpMode && bpPc != opt.initAddr && bpPc != opt.exitAddr && bpPc != vector) {\n" \
           "        opProcessorBreakpointAddrSet(cpu, bpPc);" in src
    assert "if (bpMode) opProcessorBreakpointAddrSet(cpu, bpPc);" not in src
    start = src.index("if (stepping) {")       # the one-hart stepping golden
    step = src[start:src.index("goto finish;", start)]
    window = step[step.index("if (window) {"):]
    assert "hitAdd(pc);" in window[:500] and "spMin = sp;" in window[:900]
    assert step.index('Uns64 sp = regRead("sp");') > step.index("if (window) {")
    from fim.core.artifacts.records import OVP_MEASUREMENT_VERSION
    assert OVP_MEASUREMENT_VERSION >= 4


def test_driver_breakpoint_paths():
    """Source checks: the stepping golden counts from fim_init's
    entry up to fim_exit's; breakpoint hits are counted only in that window,
    never at fim_exit's entry; the deferred address is read after ADDR."""
    src = driver_source()
    assert int(re.search(r"#define PROTOCOL_VERSION (\d+)", src).group(1)) >= 3
    start = src.index("if (stepping) {")       # the one-hart stepping golden
    step = src[start:src.index("goto finish;", start)]
    assert step.index("pc == opt.initAddr") < step.index("pc == opt.exitAddr") \
        < step.index("hitAdd(pc);")
    bp = src[src.index("if (bpMode && phase == PHASE_ARMED"):src.index("char where[96];")]
    assert "initSeen && pc != opt.exitAddr && count != bpLastCount" in bp
    deferred = src[src.index("if (memDeferred) {\n                /* Report sp"):]
    assert deferred.index('"ADDR "') < deferred.index("memRead(memAddr, buf, memSize)")
