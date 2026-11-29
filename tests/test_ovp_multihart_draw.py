# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""OVP three harts and seeded draws over harts, offline on the protocol-5
fake driver and the three-hart witness ELF; nothing here runs the licensed
simulator."""
import csv
import json
import shutil

import pytest
import yaml

from tests.ovp_support import FIX, PIN, install_package
from tests.test_ovp_outputs import _run

ELF3 = FIX / "mh3witness" / "mh3witness.elf"
PROBE_A, PROBE_B, COMMON = 0x80000044, 0x800000c4, 0x800000ec


@pytest.mark.parametrize("mode,rows", [
    ("breakpoint", [(PROBE_A, 0, 0, 4), (PROBE_B, 1, 0, 8), (COMMON, 0, 2, 8)]),
    ("icount", [(200006, None, 0, 8), (100012, None, 1, 8), (200008, None, 2, 8)])])
def test_three_harts_end_to_end(tmp_path, monkeypatch, mode, rows):
    """A three-hart campaign runs through run_golden and run_campaign
    in both modes with --harts 3, stages and records each row's hart, and
    parses three per-hart counts strictly."""
    rec = tmp_path / "argv.jsonl"
    install_package(tmp_path, monkeypatch, {"original": "0x5a50", "golden_count": 800010,
                                            "record_argv": str(rec)})
    root = tmp_path / "repo"
    (root / "campaigns").mkdir(parents=True)
    (root / "hfim.yaml").write_text("template: t\n")
    (root / "board.yaml").write_text(yaml.safe_dump(
        {"board": {"name": "hfim-ovp-virt", "architecture": "riscv64"}, "cpu": {"cores": 1}}))
    elf = root / "benchmarks" / "mh3witness" / "build" / "mh3witness_riscv64.elf"
    elf.parent.mkdir(parents=True)
    shutil.copy(ELF3, elf)
    (root / "campaigns" / "mh3.csv").write_text(
        "injection_id,instruction_count,target_type,target_name,bit_position,hit_instance,"
        "target_core\n" + "".join(f"{i},{n},register,s1,{b},{'' if k is None else k},{h}\n"
                                  for i, (n, k, h, b) in enumerate(rows, start=1)))
    (root / "campaigns" / "mh3.yaml").write_text(yaml.safe_dump({
        "benchmark": "mh3witness", "seed": 1, "num_injections": len(rows), "timeout": 30,
        "simulator": PIN, "simulator_backend": "ovp", "injection_mode": mode,
        "num_cores": 3, "target_types": ["register"], "target_registers": ["s1"],
        "fault_model": "single_bit_flip", "faultlist_csv": "campaigns/mh3.csv",
        "hang_icount_factor": 3.0,
        "observable_outputs": {"comparison": "exact",
                               "variables": [{"name": "obs", "type": "uint64_t[16]"}]}}))
    g = _run(root, "fim.scripts.run_golden", "mh3witness", "--backend", "ovp",
             "--config", "campaigns/mh3.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stdout[-3000:] + g.stderr[-3000:]
    trace = json.loads(next((root / "golden").rglob("trace.json")).read_text())
    assert trace["harts"]["num_harts"] == 3 and trace["harts"]["mhartids"] == "0,1,2"
    r = _run(root, "fim.scripts.run_campaign", "campaigns/mh3.yaml")
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
    out = next(d for d in (root / "results").iterdir() if (d / "injections.csv").is_file())
    with open(out / "injections.csv", newline="") as f:
        got = list(csv.DictReader(f))
    assert [x["target_core"] for x in got] == [str(h) for _, _, h, _ in rows]
    assert all(x["outcome"] != "infrastructure_failure" for x in got), got
    for n in range(1, len(rows) + 1):
        side = json.loads((out / "ovp_evidence" / f"injection_{n:04d}.json").read_text())
        assert len(side["observed"]["stop_counts"].split(",")) == 3
    argvs = [json.loads(l)["argv"] for l in rec.read_text().splitlines()]
    assert all(a[a.index("--harts") + 1] == "3" for a in argvs)


def _windowed(harts=3, mode="icount", faultlist_csv=None):
    from types import SimpleNamespace
    from fim.core.ovp_simulator import OVPSimulatorController
    c = OVPSimulatorController()
    c._harts, c._mode = harts, mode
    c._view = SimpleNamespace(faultlist_csv=faultlist_csv)
    return c


def test_hart_windows():
    """The windows a seeded draw over harts uses come from the
    golden, both ends included; none for one hart, breakpoint mode or replay
    (the builder's usual draw); a golden without them (measured before OVP
    measurement version 5, so never reused under the same key), with another
    number of harts, or with an empty window is refused."""
    from fim.core.artifacts.records import OVP_MEASUREMENT_VERSION
    from fim.core.ovp_simulator import OVPSetupError
    assert OVP_MEASUREMENT_VERSION >= 5
    w = [[14, 200011], [100001, 300000], [100001, 300000]]
    assert _windowed().hart_windows({"windows": w}) == w
    for c in (_windowed(harts=1), _windowed(mode="breakpoint"), _windowed(faultlist_csv="x.csv")):
        assert c.hart_windows({"windows": w}) is None
    for bad, why in (({}, "no per-hart windows"), ({"windows": w[:2]}, "no per-hart windows"),
                     ({"windows": [[14, 200011], [9, 8], [1, 2]]}, "empty window")):
        with pytest.raises(OVPSetupError, match=why):
            _windowed().hart_windows(bad)


def test_empty_window_of_an_excluded_hart():
    """A hart that retires nothing after the window opens (a
    parked hart) has an empty window; with target_core leaving it out, the
    campaign is generated over the allowed harts only, drawing nothing from
    it; with target_core allowing it, the campaign is refused with the
    reason before any row is drawn."""
    from fim.core.ovp_simulator import OVPSetupError
    w = [[14, 200011], [100001, 100000], [100001, 300000]]   # hart 1 empty
    assert _windowed().hart_windows({"windows": w}, [0, 2]) == [[14, 200011], None,
                                                                  [100001, 300000]]
    with pytest.raises(OVPSetupError, match="hart 1 has an empty window"):
        _windowed().hart_windows({"windows": w}, [0, 1, 2])
    calls = []
    faults, _ = _build([[14, 20], None, [100001, 100010]], 40, [0, 2], calls)
    assert {f.target_core for f in faults} == {0, 2} and calls == []
    assert all((14 <= f.instruction_count <= 20) if f.target_core == 0
               else (100001 <= f.instruction_count <= 100010) for f in faults)


class _CountingPRNG:
    """randint(a, b) returns a, a+1, .., b, a, .. for each range in turn:
    over k·(b-a+1) calls every value of the range comes out k times, so a
    sampler that is uniform on the hart's window gives equal counts and a
    projection from another range does not."""
    def __init__(self):
        self.next = {}
        self.calls = []

    def randint(self, a, b):
        self.calls.append((a, b))
        k = self.next.get((a, b), 0)
        self.next[(a, b)] = k + 1
        return a + k % (b - a + 1)


def _build(windows, num, target_core, select_calls):
    import logging
    from types import SimpleNamespace
    from fim.campaigns.faultlist_builder import FaultlistBuilder
    cfg = {"benchmark": "b", "seed": 1, "num_injections": num, "num_cores": 3,
           "target_core": target_core, "fault_model": "single_bit_flip",
           "target_types": ["register"], "target_registers": ["s1"], "timeout": 10,
           "injection_mode": "icount"}
    prng = _CountingPRNG()
    sim = (SimpleNamespace(hart_windows=lambda harts, cores: windows)
           if windows is not None else None)
    camp = SimpleNamespace(config=cfg, prng=prng, logger=logging.getLogger("t"), window_hits={},
                           _sim_controller=sim, golden_harts={"windows": windows})

    def point():
        select_calls.append(1)
        return prng.randint(100, 104)     # a 5-value summed window
    b = FaultlistBuilder(campaign=camp, select_point=point,
                         select_target=lambda: ("register", "s1"),
                         backend_bit_width_cap=lambda t: None)
    return b.generate(), prng


def test_draw_is_uniform_in_the_harts_window():
    """A discriminating case: with per-hart windows of 3 and 5
    positions (not divisible by the 5-value summed window) every N of each
    hart's window is drawn equally often under a counting sampler, both
    ends included, the summed-window selector is never consulted, and the
    draw stays inside the drawn hart's window; without windows (other
    backends, one hart, replay) the builder draws the instant as before."""
    from collections import Counter
    windows = [[0, 0], [10, 12], [20, 24]]
    calls = []
    faults, prng = _build(windows, 60, [1, 2], calls)
    assert calls == []
    by_hart = {h: Counter(f.instruction_count for f in faults if f.target_core == h) for h in (1, 2)}
    assert set(by_hart[1]) == {10, 11, 12} and len(set(by_hart[1].values())) == 1
    assert set(by_hart[2]) == {20, 21, 22, 23, 24} and len(set(by_hart[2].values())) == 1
    assert (10, 12) in prng.calls and (20, 24) in prng.calls
    # A projection of the 5-value window onto 3 positions would give 2, 2, 1.
    proj = Counter(10 + (u - 100) * 3 // 5 for u in range(100, 105))
    assert sorted(proj.values()) == [1, 2, 2]

    calls = []
    plain, _ = _build(None, 10, [1, 2], calls)
    assert len(calls) == 10 and all(100 <= f.instruction_count <= 104 for f in plain)


def _draw_repo(tmp_path, seed, target_core, n):
    root = tmp_path / "repo"
    (root / "campaigns").mkdir(parents=True)
    (root / "hfim.yaml").write_text("template: t\n")
    (root / "board.yaml").write_text(yaml.safe_dump(
        {"board": {"name": "hfim-ovp-virt", "architecture": "riscv64"}, "cpu": {"cores": 1}}))
    elf = root / "benchmarks" / "mh3witness" / "build" / "mh3witness_riscv64.elf"
    elf.parent.mkdir(parents=True)
    shutil.copy(ELF3, elf)
    (root / "campaigns" / "draw.yaml").write_text(yaml.safe_dump({
        "benchmark": "mh3witness", "seed": seed, "num_injections": n, "timeout": 30,
        "simulator": PIN, "simulator_backend": "ovp", "injection_mode": "icount",
        "num_cores": 3, "target_core": target_core, "target_types": ["register"],
        "target_registers": ["s1"], "fault_model": "single_bit_flip",
        "hang_icount_factor": 3.0,
        "observable_outputs": {"comparison": "exact",
                               "variables": [{"name": "obs", "type": "uint64_t[16]"}]}}))
    return root, elf


def _draw_run(tmp_path, monkeypatch, seed, target_core, n):
    install_package(tmp_path, monkeypatch, {
        "original": "0x5a50", "golden_count": 800010, "init_count": 200013,
        "init_counts": [13, 100000, 100000], "end_counts": [200010, 300000, 300000]})
    root, elf = _draw_repo(tmp_path, seed, target_core, n)
    g = _run(root, "fim.scripts.run_golden", "mh3witness", "--backend", "ovp",
             "--config", "campaigns/draw.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stdout[-3000:] + g.stderr[-3000:]
    trace = json.loads(next((root / "golden").rglob("trace.json")).read_text())
    r = _run(root, "fim.scripts.run_campaign", "campaigns/draw.yaml")
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
    out = next(d for d in (root / "results").iterdir() if (d / "injections.csv").is_file())
    with open(out / "injections.csv", newline="") as f:
        rows = list(csv.DictReader(f))
    reqs = [json.loads((out / "ovp_evidence" / f"injection_{i:04d}.json").read_text())["requested"]
            for i in range(1, n + 1)]
    return trace, rows, reqs


def test_seeded_draw_over_harts(tmp_path, monkeypatch):
    """A generated three-hart icount campaign records each hart's
    window in the golden, draws the hart from the allowed subset and the
    instant inside that hart's window, sends that coordinate to the driver,
    and the same seed gives the same list (a different seed another)."""
    trace, rows, reqs = _draw_run(tmp_path / "a", monkeypatch, 7, [1, 2], 12)
    windows = trace["harts"]["windows"]
    assert windows == [[14, 200011], [100001, 300000], [100001, 300000]]
    assert {r["target_core"] for r in rows} <= {"1", "2"} and len({r["target_core"] for r in rows}) == 2
    for r, q in zip(rows, reqs):
        h, n = int(r["target_core"]), int(r["instruction_count"])
        assert windows[h][0] <= n <= windows[h][1]
        assert q["coordinate"] == n and q["hart"] == h
    _, rows2, _ = _draw_run(tmp_path / "b", monkeypatch, 7, [1, 2], 12)
    key = ("instruction_count", "target_core", "target_name", "bit_position")
    assert [tuple(r[k] for k in key) for r in rows] == [tuple(r[k] for k in key) for r in rows2]
    _, rows3, _ = _draw_run(tmp_path / "c", monkeypatch, 8, [1, 2], 12)
    assert [tuple(r[k] for k in key) for r in rows3] != [tuple(r[k] for k in key) for r in rows]
