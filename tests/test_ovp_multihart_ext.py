# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""OVP multi-hart extensions, offline on the protocol-5 fake driver and the
four- and two-hart witness ELFs; nothing here runs the licensed simulator."""
import csv
import json
import os
import shutil

import yaml

from fim.campaigns.base_campaign import FaultSpec
from fim.core.fault_models import apply_fault_mask
from fim.core.ovp_protocol import run_attempt
from tests.ovp_support import FIX, PIN, install_package, new_controller, ovp_config
from tests.test_ovp_outputs import _run

ELF4 = FIX / "mh4witness" / "mh4witness.elf"
ELF2 = FIX / "mhwitness" / "mhwitness.elf"
PROBE_A4, PROBE_B4, COMMON4 = 0x80000044, 0x800000c4, 0x800000ec


def test_four_harts_end_to_end(tmp_path, monkeypatch):
    """A four-hart breakpoint replay runs through run_golden and
    run_campaign with --harts 4, stages each row's target_core, records it,
    and parses the four per-hart counts strictly."""
    rec = tmp_path / "argv.jsonl"
    install_package(tmp_path, monkeypatch, {"original": "0x5a50", "stop_hart": 3,
                                            "record_argv": str(rec)})
    root = tmp_path / "repo"
    (root / "campaigns").mkdir(parents=True)
    (root / "hfim.yaml").write_text("template: t\n")
    (root / "board.yaml").write_text(yaml.safe_dump(
        {"board": {"name": "hfim-ovp-virt", "architecture": "riscv64"}, "cpu": {"cores": 1}}))
    elf = root / "benchmarks" / "mh4witness" / "build" / "mh4witness_riscv64.elf"
    elf.parent.mkdir(parents=True)
    shutil.copy(ELF4, elf)
    rows = [(PROBE_A4, 0, 0, 4), (PROBE_B4, 2, 0, 8), (COMMON4, 0, 3, 8)]
    (root / "campaigns" / "mh4.csv").write_text(
        "injection_id,instruction_count,target_type,target_name,bit_position,hit_instance,"
        "target_core\n" + "".join(f"{i},{pc},register,s1,{b},{k},{h}\n"
                                  for i, (pc, k, h, b) in enumerate(rows, start=1)))
    (root / "campaigns" / "mh4.yaml").write_text(yaml.safe_dump({
        "benchmark": "mh4witness", "seed": 1, "num_injections": 3, "timeout": 30,
        "simulator": PIN, "simulator_backend": "ovp", "injection_mode": "breakpoint",
        "num_cores": 4, "target_types": ["register"], "target_registers": ["s1"],
        "fault_model": "single_bit_flip", "faultlist_csv": "campaigns/mh4.csv",
        "hang_icount_factor": 3.0,
        "observable_outputs": {"comparison": "exact",
                               "variables": [{"name": "obs", "type": "uint64_t[16]"}]}}))
    g = _run(root, "fim.scripts.run_golden", "mh4witness", "--backend", "ovp",
             "--config", "campaigns/mh4.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stdout[-3000:] + g.stderr[-3000:]
    trace = json.loads(next((root / "golden").rglob("trace.json")).read_text())
    assert trace["harts"]["num_harts"] == 4 and trace["harts"]["mhartids"] == "0,1,2,3"
    r = _run(root, "fim.scripts.run_campaign", "campaigns/mh4.yaml")
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
    out = next(d for d in (root / "results").iterdir() if (d / "injections.csv").is_file())
    with open(out / "injections.csv", newline="") as f:
        got = list(csv.DictReader(f))
    assert [x["target_core"] for x in got] == ["0", "0", "3"]
    assert all(x["outcome"] != "infrastructure_failure" for x in got), got
    side = json.loads((out / "ovp_evidence" / "injection_0003.json").read_text())
    assert side["observed"]["stop_hart"] == "3" and side["observed"]["write_hart"] == "3"
    assert len(side["observed"]["stop_counts"].split(",")) == 4
    argvs = [json.loads(l)["argv"] for l in rec.read_text().splitlines()]
    assert all(a[a.index("--harts") + 1] == "4" for a in argvs)


def _mem_cfg(tmp_path, mode):
    return ovp_config(tmp_path, elf=ELF2, num_cores=2, injection_mode=mode,
                      target_types=["memory"], target_registers=None, memory_access_size=8,
                      observable_outputs={"comparison": "exact",
                                          "variables": [{"name": "obs", "type": "uint64_t[7]"}]})


def test_memory_with_harts(tmp_path, monkeypatch):
    """A memory fault with several harts names the hart; in breakpoint
    mode a stop on another hart is injected and both harts are recorded; in
    icount mode the stop is the hart's own count; the word is written once
    with the bytes the host derived."""
    install_package(tmp_path, monkeypatch, {"mem_bytes": "c1c3000000000000", "stop_hart": 1,
                                            "golden_count": 300011})
    c = new_controller(_mem_cfg(tmp_path, "breakpoint"))
    c.set_instruction_budget(900036)
    spec = FaultSpec(index=0, instruction_count=0x800000b8, target_type="memory",
                     target_name="0x800000e0", bit_position=0, hit_instance=1, target_core=0)
    c.prepare_injection(spec)
    c.select_injection_core(0)
    c.inject_memory_fault(0x800000e0, 1, size=8, instruction_count=0x800000b8)
    assert c._pending["hart"] == 0 and c._pending["target"] == "mem"
    run = c.continue_and_wait(timeout=30)
    report = run.stats["injection_report"]
    assert (report["write_hart"], report["stop_hart"]) == (0, "1")
    assert report["original_value"] == "0xc3c1" and report["faulty_value"] == "0xc3c0"
    ev = run.stats["ovp"]
    assert ev["written"]["hart"] == "0" and ev["order"].count("WRITTEN") == 1

    paths = install_package(tmp_path / "i", monkeypatch, {"mem_bytes": "c1c3000000000000",
                                                          "golden_count": 300011})
    argv = [str(paths["driver"]), "--program", "x", "--init-addr", "0x1", "--exit-addr", "0x2",
            "--harts", "2"]
    fault = {"id": 3, "target": "mem", "addr": 0x800000e0, "size": 8, "coord": 100007, "hart": 1}
    att = run_attempt(argv, dict(os.environ), str(tmp_path), 30, fault=fault,
                      write_value=lambda o: apply_fault_mask("single_bit_flip", o, 1 << 1))
    assert att.aborted_reason is None and att.end["injected"] == "1"
    assert att.stopped["stop_hart"] == "1" and att.stopped["counts"].split(",")[1] == "100006"
    assert att.written["bytes"] == "c3c3000000000000" and att.written["hart"] == "1"


def _mh4_repo(tmp_path, rows, **cfg):
    root = tmp_path / "repo"
    (root / "campaigns").mkdir(parents=True)
    (root / "hfim.yaml").write_text("template: t\n")
    (root / "board.yaml").write_text(yaml.safe_dump(
        {"board": {"name": "hfim-ovp-virt", "architecture": "riscv64"}, "cpu": {"cores": 1}}))
    elf = root / "benchmarks" / "mh4witness" / "build" / "mh4witness_riscv64.elf"
    elf.parent.mkdir(parents=True)
    shutil.copy(ELF4, elf)
    (root / "campaigns" / "sel.csv").write_text(
        "injection_id,instruction_count,target_type,target_name,bit_position,hit_instance,"
        "target_core\n" + "".join(f"{i},{pc},register,s1,{b},{k},{'' if h is None else h}\n"
                                   for i, (pc, k, h, b) in enumerate(rows, start=1)))
    base = {"benchmark": "mh4witness", "seed": 1, "num_injections": len(rows), "timeout": 30,
            "simulator": PIN, "simulator_backend": "ovp", "injection_mode": "breakpoint",
            "num_cores": 4, "target_types": ["register"], "target_registers": ["s1"],
            "fault_model": "single_bit_flip", "faultlist_csv": "campaigns/sel.csv",
            "hang_icount_factor": 3.0,
            "observable_outputs": {"comparison": "exact",
                                   "variables": [{"name": "obs", "type": "uint64_t[16]"}]}}
    base.update(cfg)
    (root / "campaigns" / "sel.yaml").write_text(yaml.safe_dump(base))
    return root, elf


def test_campaign_selects_the_hart(tmp_path, monkeypatch):
    """A replay row whose target_core is blank is staged on the
    hart the campaign's target_core chooses by the shared injection_core rule
    (2 -> 2, [3, 1] -> 3, random -> 0); a row's own value wins; the results
    and the sidecar record the chosen hart."""
    for i, (target, want) in enumerate(((2, ["2", "2", "1"]), ([3, 1], ["3", "3", "1"]),
                                        ("random", ["0", "0", "1"]))):
        sub = tmp_path / f"c{i}"
        sub.mkdir()
        install_package(sub, monkeypatch, {"original": "0x5a50"})
        root, elf = _mh4_repo(sub, [(PROBE_B4, 1, None, 4), (PROBE_B4, 0, None, 8),
                                    (PROBE_B4, 0, 1, 4)], target_core=target)
        g = _run(root, "fim.scripts.run_golden", "mh4witness", "--backend", "ovp",
                 "--config", "campaigns/sel.yaml", "--elf", str(elf))
        assert g.returncode == 0, g.stdout[-3000:] + g.stderr[-3000:]
        r = _run(root, "fim.scripts.run_campaign", "campaigns/sel.yaml")
        assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
        out = next(d for d in (root / "results").iterdir() if (d / "injections.csv").is_file())
        with open(out / "injections.csv", newline="") as f:
            got = list(csv.DictReader(f))
        assert [x["target_core"] for x in got] == want, (target, got)
        for n, h in enumerate(want, start=1):
            side = json.loads((out / "ovp_evidence" / f"injection_{n:04d}.json").read_text())
            assert side["requested"]["hart"] == int(h) and side["observed"]["write_hart"] == h
