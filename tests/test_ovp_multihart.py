# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""OVP multi-hart campaigns, offline on the protocol-5 fake driver and the
two-hart witness ELF. Whether the licensed model builds the harts, which hart
stops and which is written is not exercised here; nothing here runs the
licensed simulator."""
import csv
import json
import os
import shutil

import pytest
import yaml

from fim.campaigns.base_campaign import FaultSpec
from fim.core.fault_models import apply_fault_mask
from fim.core.ovp_plan import PlanRefused, check_config, check_replay
from fim.core.ovp_protocol import ProtocolError, run_attempt
from fim.core.ovp_simulator import OVPSetupError
from tests.ovp_support import FIX, PIN, driver_source, install_package, new_controller, ovp_config
from tests.test_ovp_outputs import _run

ELF = FIX / "mhwitness" / "mhwitness.elf"
PROBE_A, PROBE_B, COMMON, FIM_INIT = 0x80000040, 0x8000009c, 0x800000b8, 0x800000c0


def _row(pc, core, bit=4, hit=0, i=0):
    return FaultSpec(index=i, instruction_count=pc, target_type="register", target_name="s1",
                     bit_position=bit, hit_instance=hit, target_core=core)


def _mh(tmp_path, **over):
    cfg = ovp_config(tmp_path, elf=ELF, num_cores=2, injection_mode="breakpoint",
                     target_registers=["s1"],
                     observable_outputs={"comparison": "exact",
                                         "variables": [{"name": "obs", "type": "uint64_t[7]"}]})
    cfg.update(over)
    return cfg


def test_multihart_plan(tmp_path, monkeypatch):
    """num_cores > 1 on OVP is replay of an explicit faultlist, on a
    package declaring enough harts (protocol 5), in breakpoint mode or (on
    a package declaring hart_coordinate: own) icount; draws, permanent, CSR
    and .stack-live are refused with the reason; each
    row's target_core is a hart of the board; a pc at fim_init or fim_exit
    is refused with several harts."""
    cfg = _mh(tmp_path)
    check_config(cfg)
    check_config(dict(cfg, injection_mode="icount"))
    check_config({k: v for k, v in dict(cfg, faultlist_csv=None).items() if v is not None})
    for over, why in (({"injection_icounts": [5, 9]}, "names no hart"),
                      ({"fault_persistence": "permanent", "fault_model": "stuck_at_0"},
                       "permanent with num_cores > 1"),
                      ({"target_types": ["csr"]}, "csr with num_cores > 1"),
                      ({"num_cores": 5}, "up to 4"),
                      ({"target_cluster": 1}, "cluster 0")):
        with pytest.raises(PlanRefused, match=why):
            check_config({k: v for k, v in dict(cfg, **over).items() if v is not None})
    with pytest.raises(PlanRefused, match="with one hart"):
        check_config(ovp_config(tmp_path, target_core=1))

    assert check_replay([_row(PROBE_A, 0), _row(PROBE_B, 1, i=1)], mode="breakpoint",
                        harts=2, code=(0x80000000, 0x800000d8)) == ["x9", "x9"]
    with pytest.raises(PlanRefused, match="not a hart of this board"):
        check_replay([_row(PROBE_A, 2)], mode="breakpoint", harts=2, code=(0x80000000, 0x800000d8))
    with pytest.raises(PlanRefused, match="not a hart of this board"):
        check_replay([_row(PROBE_A, 1)], mode="breakpoint", code=(0x80000000, 0x800000d8))
    with pytest.raises(PlanRefused, match="is not a target with several harts"):
        check_replay([_row(FIM_INIT, 0)], mode="breakpoint", harts=2,
                     code=(0x80000000, 0x800000d8), edges=(FIM_INIT, 0x800000c4))

    install_package(tmp_path, monkeypatch)
    c = new_controller(cfg)
    assert c.honours_drawn_core
    assert "--harts" in c._argv("console.txt", 100) and "2" in c._argv("console.txt", 100)
    drawn = {k: v for k, v in cfg.items() if k != "faultlist_csv"}
    new_controller(drawn)                         # a breakpoint draw: 0.6.3 has the histogram
    install_package(tmp_path / "m2", monkeypatch, version="0.6.2")
    with pytest.raises(OVPSetupError, match="does not declare hart_histogram"):
        new_controller(dict(drawn, simulator="hfim-sim-ovp@0.6.2"))
    new_controller(dict(cfg, simulator="hfim-sim-ovp@0.6.2"))            # replay: runs
    install_package(tmp_path / "m1", monkeypatch, version="0.6.0")
    new_controller(dict(cfg, simulator="hfim-sim-ovp@0.6.0"))            # breakpoint: runs
    with pytest.raises(OVPSetupError, match="does not declare hart_coordinate"):
        new_controller(dict(cfg, simulator="hfim-sim-ovp@0.6.0", injection_mode="icount"))
    install_package(tmp_path / "old", monkeypatch, version="0.5.1")
    with pytest.raises(OVPSetupError, match="needs a package with harts >= 2"):
        new_controller(dict(cfg, simulator="hfim-sim-ovp@0.5.1"))
    one = new_controller(ovp_config(tmp_path, simulator="hfim-sim-ovp@0.5.1"))
    assert not one.honours_drawn_core and "--harts" not in one._argv("console.txt", 100)


def _exchange(tmp_path, monkeypatch, scenario, hart=1):
    paths = install_package(tmp_path, monkeypatch, dict({"original": "0xc3c1"}, **scenario))
    argv = [str(paths["driver"]), "--program", "x", "--init-addr", "0x1", "--exit-addr", "0x2",
            "--harts", "2"]
    fault = {"id": 3, "target": "reg", "reg": "s1", "pc": PROBE_A, "hit": 0, "hart": hart}
    return run_attempt(argv, dict(os.environ), str(tmp_path), 30, fault=fault,
                       write_value=lambda o: apply_fault_mask("single_bit_flip", o, 1 << 8))


def test_hart_exchange(tmp_path, monkeypatch):
    """The fault names the hart written; STOPPED and WRITTEN must be
    for that hart, or the run is aborted; a package below protocol 5 is
    refused for a fault on a named hart."""
    att = _exchange(tmp_path / "a", monkeypatch, {})
    assert att.aborted_reason is None and att.end["injected"] == "1"
    assert att.stopped["hart"] == "1" and att.written["hart"] == "1"
    assert int(att.written["readback"], 0) == 0xc3c1 ^ (1 << 8)

    bad = _exchange(tmp_path / "b", monkeypatch, {"written_hart": 0})
    assert "WRITTEN for hart '0', staged 1" in bad.aborted_reason

    with pytest.raises(ProtocolError, match="needs driver protocol 5"):
        _exchange(tmp_path / "c", monkeypatch, {"protocol": 4})


def test_stop_on_another_hart_is_valid(tmp_path, monkeypatch):
    """The hart that made the K-th execution of pc (stop_hart)
    may differ from the hart written; that stop is injected, never refused
    for it, and both harts and the per-hart counts are kept apart in the
    attempt, the injection report and the sidecar."""
    att = _exchange(tmp_path / "x", monkeypatch, {"stop_hart": 0, "hart_counts": [40, 75]})
    assert att.aborted_reason is None and att.end["injected"] == "1"
    assert (att.stopped["stop_hart"], att.stopped["hart"], att.written["hart"]) == ("0", "1", "1")
    assert att.stopped["counts"] == "40,75"

    install_package(tmp_path, monkeypatch, {"original": "0x5a50", "stop_hart": 1,
                                            "hart_counts": [52, 61]})
    c = new_controller(_mh(tmp_path))
    c.set_instruction_budget(4000)
    c.prepare_injection(_row(PROBE_B, 0, bit=8))
    c.select_injection_core(0)
    c.inject_register_fault("s1", 1 << 8, instruction_count=PROBE_B)
    assert c._pending["hart"] == 0
    run = c.continue_and_wait(timeout=30)
    report = run.stats["injection_report"]
    assert (report["write_hart"], report["stop_hart"], report["stop_counts"]) == (0, "1", "52,61")
    side = json.loads((tmp_path / "out" / "ovp_evidence" / "injection_0001.json").read_text()
                      if (tmp_path / "out" / "ovp_evidence").is_dir() else
                      next((tmp_path / "out").rglob("injection_0001.json")).read_text())
    assert side["requested"]["hart"] == 0
    assert (side["observed"]["stop_hart"], side["observed"]["write_hart"],
            side["observed"]["written_hart"]) == ("1", "0", "0")

    c.prepare_injection(_row(PROBE_B, None))
    c.select_injection_core(None)
    with pytest.raises(OVPSetupError, match="no hart"):
        c.inject_register_fault("s1", 1, instruction_count=PROBE_B)


def _mh_repo(tmp_path, rows):
    root = tmp_path / "repo"
    (root / "campaigns").mkdir(parents=True)
    (root / "hfim.yaml").write_text("template: t\n")
    (root / "board.yaml").write_text(yaml.safe_dump(
        {"board": {"name": "hfim-ovp-virt", "architecture": "riscv64"}, "cpu": {"cores": 2}}))
    elf = root / "benchmarks" / "mhwitness" / "build" / "mhwitness_riscv64.elf"
    elf.parent.mkdir(parents=True)
    shutil.copy(ELF, elf)
    (root / "campaigns" / "mh.csv").write_text(
        "injection_id,instruction_count,target_type,target_name,bit_position,hit_instance,"
        "target_core\n" + "".join(f"{i},{pc},register,s1,{b},{k},{h}\n"
                                  for i, (pc, k, h, b) in enumerate(rows, start=1)))
    cfg = {"benchmark": "mhwitness", "seed": 1, "num_injections": len(rows), "timeout": 30,
           "simulator": PIN, "simulator_backend": "ovp", "injection_mode": "breakpoint",
           "num_cores": 2, "target_types": ["register"], "target_registers": ["s1"],
           "fault_model": "single_bit_flip",
           "faultlist_csv": "campaigns/mh.csv", "hang_icount_factor": 3.0,
           "observable_outputs": {"comparison": "exact",
                                  "variables": [{"name": "obs", "type": "uint64_t[7]"}]}}
    (root / "campaigns" / "mh.yaml").write_text(yaml.safe_dump(cfg))
    return root, elf


def test_multihart_campaign_end_to_end(tmp_path, monkeypatch):
    """Through the campaign, run_golden + run_campaign on two harts replay each
    row on its target_core, record it in the results, and pass the hart to
    the driver; the golden records the harts the model reports."""
    rec = tmp_path / "argv.jsonl"
    install_package(tmp_path, monkeypatch, {"original": "0xc3c1", "stop_hart": 0,
                                            "record_argv": str(rec)})
    root, elf = _mh_repo(tmp_path, [(PROBE_A, 0, 1, 8), (PROBE_B, 0, 0, 8)])
    g = _run(root, "fim.scripts.run_golden", "mhwitness", "--backend", "ovp",
             "--config", "campaigns/mh.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stdout[-3000:] + g.stderr[-3000:]
    trace = json.loads(next((root / "golden").rglob("trace.json")).read_text())
    assert trace["harts"]["num_harts"] == 2 and trace["harts"]["mhartids"] == "0,1"
    assert "window_hits" not in json.dumps(trace).replace("window_hits_file", "")
    r = _run(root, "fim.scripts.run_campaign", "campaigns/mh.yaml")
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
    out = [d for d in (root / "results").iterdir() if (d / "injections.csv").is_file()]
    with open(out[0] / "injections.csv", newline="") as f:
        rows = list(csv.DictReader(f))
    assert [r["target_core"] for r in rows] == ["1", "0"]
    argvs = [json.loads(l)["argv"] for l in rec.read_text().splitlines()]
    assert all(a[a.index("--harts") + 1] == "2" for a in argvs)
    assert not any("--window-hits" in a for a in argvs)


def test_driver_multihart_rules():
    """In the driver, with several harts it builds numHarts, refuses what
    it does not run with several harts, counts hits over every hart and
    writes the staged hart; one hart keeps the single-processor path."""
    src = driver_source()
    assert 'OP_PARAM_UNS32_SET("numHarts", opt.harts)' in src
    assert "if (opt.harts == 1) {\n        cpu = opProcessorNew(" in src
    # A deferred address with several harts is accepted from 0.6.8 (named
    # from the stopping hart's sp).
    for why in ("persist with harts > 1", "--stack-range with --harts > 1"):
        assert why in src
    assert "deferred address with harts > 1" not in src
    multi = src[src.index("if (opt.harts > 1) {\n        /* Every hart stops at fim_init"):
                src.index("opProcessorBreakpointAddrSet(cpu, opt.initAddr);")]
    assert "stop_hart=%d" in multi and "hart=%u" in multi
    assert "bpHits == bpHit" in multi and "stepPending[h] = True" in multi
    # A coordinate is the staged hart's own count, handled at the edges.
    assert "opProcessorICount(harts[faultHart]) == coord - 1" in multi
    assert "coord=%" in multi and "pc == opt.exitAddr" in multi[multi.index("the vector on that hart"):]


def test_golden_key_distinguishes_harts_and_quantum(tmp_path, monkeypatch):
    """The same ELF and package give different Golden keys with 1
    and 2 harts (num_cores is an Execution Setup setting), and the package's
    scheduling quantum is in the key through its manifest; the driver is
    given that quantum and a run whose effective time slice differs is
    refused, so the key names the quantum the run had."""
    from tests.test_ovp_golden import _golden_key
    from tests.test_ovp_outputs import _repo
    paths = install_package(tmp_path, monkeypatch)
    root, _ = _repo(tmp_path)
    yml = root / "campaigns" / "ovp.yaml"
    text = yml.read_text()
    keys = {}
    for n in (1, 2):
        yml.write_text(text + f"num_cores: {n}\ninjection_mode: breakpoint\n")
        keys[n] = _golden_key(root)
    assert keys[1] != keys[2]
    yml.write_text(text + "num_cores: 2\ninjection_mode: breakpoint\n")
    assert _golden_key(root) == keys[2]                  # stable
    manifest = paths["manifest"]
    m = manifest.read_text()
    assert "quantum: 0.001" in m
    manifest.write_text(m.replace("quantum: 0.001", "quantum: 0.0001"))
    assert _golden_key(root) != keys[2]
    manifest.write_text(m)
    assert _golden_key(root) == keys[2]

    c = new_controller(_mh(tmp_path))
    argv = c._argv("console.txt", 100)
    assert argv[argv.index("--time-slice") + 1] == "0.001"
    c.run_golden(str(ELF), timeout=30)                    # effective slice = quantum
    from tests.ovp_support import set_scenario
    set_scenario(tmp_path, monkeypatch, {"time_slice": "0.01"})
    with pytest.raises(OVPSetupError, match="not the package's quantum"):
        c.run_golden(str(ELF), timeout=30)
    c.set_instruction_budget(4000)
    c.prepare_injection(_row(PROBE_A, 0))
    c.select_injection_core(0)
    c.inject_register_fault("s1", 1 << 4, instruction_count=PROBE_A)
    run = c.continue_and_wait(timeout=30)
    assert "not the package's quantum" in run.error_message


def test_hart_coordinate(tmp_path, monkeypatch):
    """An icount coordinate on a hart is that hart's own count:
    the fault names the hart, the stop must be on it with N-1 of its own
    instructions retired (the summed count is reported, not checked); a stop
    on another hart or at another own count is aborted, never injected."""
    from fim.core.ovp_protocol import Record, _stop_problem
    long = {"original": "0x5a50", "golden_count": 300011}
    paths = install_package(tmp_path, monkeypatch, long)
    argv = [str(paths["driver"]), "--program", "x", "--init-addr", "0x1", "--exit-addr", "0x2",
            "--harts", "2"]
    fault = {"id": 5, "target": "reg", "reg": "s1", "coord": 100007, "hart": 0}
    att = run_attempt(argv, dict(os.environ), str(tmp_path), 30, fault=fault,
                      write_value=lambda o: apply_fault_mask("single_bit_flip", o, 1 << 8))
    assert att.aborted_reason is None and att.end["injected"] == "1"
    assert att.stopped["coord"] == "100007" and att.stopped["counts"].split(",")[0] == "100006"
    assert att.stopped["stop_hart"] == "0" and att.written["hart"] == "0"

    def rec(**f):
        base = {"id": "5", "target": "reg", "reg": "s1", "hart": "0", "stop_hart": "0",
                "coord": "100007", "count": "300006", "counts": "100006,200000"}
        base.update(f)
        return Record("STOPPED", base)
    assert _stop_problem(rec(), fault) is None
    assert "stopped on hart 1;" in _stop_problem(rec(stop_hart="1"), fault)
    assert "needs 100006" in _stop_problem(rec(counts="100005,200000", count="300005"), fault)
    skew = install_package(tmp_path / "s", monkeypatch, dict(long, stop_skew=1))
    bad = run_attempt([str(skew["driver"])] + argv[1:], dict(os.environ), str(tmp_path), 30,
                      fault=fault, write_value=lambda o: o ^ 1)
    assert "missed breakpoint" in bad.aborted_reason and bad.end["injected"] == "0"


@pytest.mark.parametrize("counts,count,stop_hart,why", [
    ("17,,100002", "100019", "0", "3 components for 2 harts"),
    ("100006", "100006", "0", "1 components for 2 harts"),
    ("100006,200000,0", "300006", "0", "3 components for 2 harts"),
    ("100006,-1", "100005", "0", "not a non-negative decimal integer"),
    ("100006,2e5", "300006", "0", "not a non-negative decimal integer"),
    ("100006,200000", "300007", "0", "is not count 300007"),
    ("100006,200000", "300006", "2", "announced 2 harts"),
    ("100006,200000", "300006", "x", "malformed stop_hart"),
    (None, "300006", "0", "without counts"),
])
def test_malformed_hart_counts_are_protocol_errors(tmp_path, monkeypatch, counts, count,
                                                   stop_hart, why):
    """A STOPPED on a named hart whose per-hart counts are incomplete,
    too long, not non-negative integers, or do not sum to count, or whose
    stop_hart is not an announced hart, is a protocol error raised before
    any WRITE (so nothing is written), in icount and breakpoint mode."""
    from fim.core.ovp_protocol import Record, hart_stop
    fields = {"id": "5", "target": "reg", "reg": "s1", "hart": "0", "stop_hart": stop_hart,
              "coord": "100007", "count": count}
    if counts is not None:
        fields["counts"] = counts
    with pytest.raises(ProtocolError, match=why):
        hart_stop(Record("STOPPED", fields), 2)

    # The whole exchange: the fake announces 2 harts and reports `counts`.
    if counts is None or stop_hart not in ("0", "1"):
        return
    paths = install_package(tmp_path, monkeypatch, {"original": "0x5a50", "golden_count": 300011,
                                                    "hart_counts": [c for c in counts.split(",")],
                                                    "summed_count": count})
    argv = [str(paths["driver"]), "--program", "x", "--init-addr", "0x1", "--exit-addr", "0x2",
            "--harts", "2"]
    sent = []
    for fault in ({"id": 5, "target": "reg", "reg": "s1", "coord": 100007, "hart": 0},
                  {"id": 5, "target": "reg", "reg": "s1", "pc": PROBE_A, "hit": 0, "hart": 0}):
        with pytest.raises(ProtocolError) as e:
            run_attempt(argv, dict(os.environ), str(tmp_path), 30, fault=fault,
                        write_value=lambda o: sent.append(o) or o ^ 1)
        assert e.value.attempt.written is None and "WRITTEN" not in e.value.attempt.order
    assert sent == []


def test_never_landed_names_the_harts_own_count(tmp_path, monkeypatch):
    """The message: a coordinate beyond the hart's own end is an
    infrastructure 'never landed' that names the hart's own coordinate and
    the per-hart counts, not only the summed count."""
    install_package(tmp_path, monkeypatch, {"original": "0x5a50", "golden_count": 300011,
                                            "outcome": "no_land"})
    c = new_controller(_mh(tmp_path, injection_mode="icount"))
    c.set_instruction_budget(900036)
    c.prepare_injection(_row(200002, 1))
    c.select_injection_core(1)
    c.inject_register_fault("s1", 1 << 8, instruction_count=200002)
    run = c.continue_and_wait(timeout=30)
    assert "never landed" in run.error_message
    assert "coordinate 200002 of hart 1's own count" in run.error_message
    assert "per hart" in run.error_message
