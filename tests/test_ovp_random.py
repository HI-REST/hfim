# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""OVP random campaigns, offline on the fake driver. An OVP campaign without faultlist_csv draws its faults
with the shared FaultlistBuilder and the campaign's seeded PRNG, exactly as
a QEMU icount campaign does; nothing here runs the licensed simulator."""
import csv
import json

import pytest
import yaml

from fim.campaigns.memory_campaign import MemoryCampaign
from fim.campaigns.register_campaign import RegisterCampaign
from fim.core.ovp_plan import PlanRefused, check_config
from fim.utils.prng import SeededPRNG
from tests.ovp_support import driver_source, install_package, ovp_config
from tests.test_ovp_outputs import _repo, _run

# The fake driver retires 40 instructions to fim_init and 1200 to fim_exit;
# the golden's window bounds are the coordinates of their first instructions
# (QEMU's plugin convention): fim_init_icount 41, total_instructions 1201.
RETIRED_EXIT, RETIRED_INIT = 1200, 40
GOLDEN, INIT = RETIRED_EXIT + 1, RETIRED_INIT + 1
STABLE = ("instruction_count", "target_type", "target_name", "bit_position", "bit_positions")


def _random_repo(tmp_path, **cfg):
    root, elf = _repo(tmp_path)
    path = root / "campaigns" / "ovp.yaml"
    data = yaml.safe_load(path.read_text())
    data.pop("faultlist_csv")
    data.update(cfg)
    path.write_text(yaml.safe_dump(data))
    return root, elf, path


def _run_campaign(root, elf):
    g = _run(root, "fim.scripts.run_golden", "fibonacci", "--backend", "ovp",
             "--config", "campaigns/ovp.yaml", "--elf", str(elf))
    assert g.returncode == 0, g.stdout + g.stderr
    r = _run(root, "fim.scripts.run_campaign", "campaigns/ovp.yaml")
    assert r.returncode == 0, r.stdout[-4000:] + r.stderr[-4000:]
    out = [d for d in (root / "results").iterdir() if (d / "injections.csv").is_file()]
    assert len(out) == 1
    with open(out[0] / "injections.csv", newline="") as f:
        return out[0], list(csv.DictReader(f))


def _qemu_draw(cls, cfg_path, tmp_path, **attrs):
    """The faultlist a QEMU campaign of the same configuration draws, with
    the same seed and golden counts (no simulator: the QEMU controller has
    no bit-width cap)."""
    data = yaml.safe_load(open(cfg_path))
    for k in ("simulator", "simulator_backend", "hang_icount_factor"):
        data.pop(k, None)
    data["output_dir"] = str(tmp_path / "qemu-out")
    data["elf_path"] = attrs.pop("elf")
    q = tmp_path / "qemu.yaml"
    q.write_text(yaml.safe_dump(data))
    c = cls(str(q))
    c.prng = SeededPRNG(seed=data["seed"])
    c.total_instructions, c.fim_init_icount = GOLDEN, INIT
    for k, v in attrs.items():
        setattr(c, k, v)
    return _rows(f.to_dict() for f in c._generate_faultlist())


def _cell(v):
    if v is None:
        return ""
    if isinstance(v, (list, tuple)):
        return ";".join(str(x) for x in v)
    return str(v)


def _rows(rows):
    return [{k: _cell(r.get(k)) for k in STABLE} for r in rows]


def test_random_plan_accepted(tmp_path):
    """No faultlist_csv (a seeded random campaign), injection_icounts
    and QEMU's bit_width values (8, 16, 32, 64) are accepted; any other
    bit_width is refused by the common rule every backend shares, OVP adds
    none of its own."""
    from fim.utils.config import VALID_BIT_WIDTHS, ConfigValidationError, validate_config
    base = ovp_config(tmp_path, target_registers=["a0", "t6"])
    base.pop("faultlist_csv")
    check_config(base)
    validate_config(dict(base))
    check_config(dict(base, injection_icounts=[50, 60]))
    assert VALID_BIT_WIDTHS == {8, 16, 32, 64}
    for w in sorted(VALID_BIT_WIDTHS):
        check_config(dict(base, bit_width=w))
        validate_config(dict(base, bit_width=w))
    for w in (1, 12, 65):
        with pytest.raises(ConfigValidationError, match="bit_width must be one of"):
            validate_config(dict(base, bit_width=w))


@pytest.mark.parametrize("extra", [
    {},
    {"bit_width": 8},
    {"multi_bit_count": 3},
    {"injection_icounts": [41, 700, 1201]},
])
def test_register_draw_equals_qemu(tmp_path, monkeypatch, extra):
    """A random OVP register campaign draws, through the run path the
    Server uses, the faultlist a QEMU campaign of the same configuration,
    seed and golden counts draws; every coordinate is in [fim_init, total]
    (or the explicit list) and every bit below bit_width."""
    install_package(tmp_path, monkeypatch, {"golden_count": RETIRED_EXIT,
                                            "init_count": RETIRED_INIT})
    cfg = dict({"seed": 7, "num_injections": 6, "target_registers": ["a0", "t6", "ra", "s1"]},
               **extra)
    root, elf, path = _random_repo(tmp_path, **cfg)
    out, rows = _run_campaign(root, elf)
    got = _rows(rows)
    want = _qemu_draw(RegisterCampaign, path, tmp_path, elf=str(elf))
    assert got == want, (got, want)
    counts = [int(r["instruction_count"]) for r in rows]
    allowed = extra.get("injection_icounts")
    assert all((c in allowed) if allowed else INIT <= c <= GOLDEN for c in counts)
    width = extra.get("bit_width", 64)
    for r in rows:
        bits = [int(b) for b in (r.get("bit_positions") or r["bit_position"]).split(";")]
        assert all(0 <= b < width for b in bits)
        assert len(bits) == extra.get("multi_bit_count", 1)
    plan = json.loads((out / "faultlist.json").read_text())
    assert len(plan["faults"] if isinstance(plan, dict) else plan) == 6


def test_memory_draw_equals_qemu(tmp_path, monkeypatch):
    """A random OVP memory campaign over a range draws aligned
    addresses inside it and the faultlist a QEMU memory campaign draws."""
    install_package(tmp_path, monkeypatch, {"golden_count": RETIRED_EXIT,
                                            "init_count": RETIRED_INIT})
    root, elf, path = _random_repo(
        tmp_path, seed=11, num_injections=5, target_types=["memory"], target_registers=None,
        memory_access_size=4, memory_start="0x80001000", memory_end="0x80001040")
    out, rows = _run_campaign(root, elf)
    got = _rows(rows)
    want = _qemu_draw(MemoryCampaign, path, tmp_path, elf=str(elf),
                      _memory_start=0x80001000, _memory_end=0x80001040,
                      _memory_access_size=4)
    assert got == want, (got, want)
    for r in rows:
        a = int(r["target_name"], 16)
        assert 0x80001000 <= a < 0x80001040 and a % 4 == 0
        assert 0 <= int(r["bit_position"]) < 32


def test_window_edges_are_the_entries_of_fim_init_and_fim_exit(tmp_path, monkeypatch):
    """The lowest coordinate the draw can give is the first
    instruction of fim_init and the highest the first instruction of
    fim_exit. Deterministic: a PRNG forced to both ends, and the stop the
    driver makes for each: N-1 retired = exactly the count the golden saw
    at fim_init / fim_exit, never the instruction before (the call). An
    explicit replay row keeps its own coordinate."""
    import os
    from fim.campaigns.injection_point_selector import InjectionPointSelector
    from fim.core.ovp_protocol import run_attempt

    class Ends:
        def __init__(self):
            self.calls = 0

        def randint(self, lo, hi):
            self.calls += 1
            return lo if self.calls == 1 else hi

    class C:
        total_instructions, fim_init_icount = GOLDEN, INIT
        config = {"injection_mode": "icount"}
        fault_plan = None
        logger = None

    c = C()
    c.prng = Ends()
    sel = InjectionPointSelector(c)
    lo, hi = sel.select_point(), sel.select_point()
    assert (lo, hi) == (INIT, GOLDEN)

    paths = install_package(tmp_path, monkeypatch, {"golden_count": RETIRED_EXIT,
                                                    "init_count": RETIRED_INIT})
    argv = [str(paths["driver"]), "--program", "x", "--init-addr", "0x1", "--exit-addr", "0x2"]
    for coord, retired in ((lo, RETIRED_INIT), (hi, RETIRED_EXIT)):
        att = run_attempt(argv, dict(os.environ), str(tmp_path), 30,
                          fault={"id": 1, "target": "reg", "reg": "a0", "coord": coord},
                          write_value=lambda o: o ^ 1)
        assert int(att.stopped["count"]) == retired, (coord, att.stopped)
    # The instruction before fim_init (the call) is coordinate INIT - 1: in
    # no draw, but an explicit replay row may still name it.
    from fim.campaigns.base_campaign import FaultSpec
    from fim.core.ovp_plan import check_replay
    row = FaultSpec(index=0, instruction_count=INIT - 1, target_type="register",
                    target_name="a0", bit_position=0)
    assert check_replay([row]) == ["x10"]


def test_driver_handles_a_fault_at_a_boundary_stop():
    """Source check: the driver treats the stop at N-1 retired as the
    fault stop whichever breakpoint the model reports there (the address
    breakpoint of fim_init/fim_exit coincides with the count at their
    entries), then handles that entry's event at the same instant."""
    src = driver_source()
    assert "(sr == OP_SR_BP_ADDRESS && count == coord - 1)" in src
    tail = src[src.index("if (faultStop) {\n\n"):src.index("if (sr == OP_SR_BP_ICOUNT) {")]
    assert "pc == opt.initAddr && !initSeen" in tail and "pc == opt.exitAddr" in tail


def test_driver_rereads_the_pc_before_a_boundary_event():
    """Source check: after the exchange the driver reads the pc
    again before deciding an init or exit event at that instant, so a pc
    fault that redirects the hart at fim_exit's entry is never an exit by
    the address it stopped at (live: ovp-rd-redirect, a timeout)."""
    src = driver_source()
    block = src[src.index("if (faultStop) {\n\n"):src.index("if (sr == OP_SR_BP_ICOUNT) {")]
    reread = block.index("pc = opProcessorPC(cpu);")
    assert reread < block.index("pc == opt.initAddr") < block.index("pc == opt.exitAddr")
    assert reread > block.index('strcmp(rec, "RESUME")')


@pytest.mark.parametrize("version,drawn_ok", [("0.1.0", False), ("0.2.0", False),
                                              ("0.3.0", False), (None, True)])
def test_drawn_campaigns_need_window_edges(tmp_path, monkeypatch, version, drawn_ok):
    """A seeded draw or injection_icounts runs only on a package whose
    manifest declares window_edges (0.3.1); on an earlier package it is
    refused at setup, before any run, and an explicit faultlist still runs."""
    from fim.core.ovp_simulator import OVPSetupError
    from tests.ovp_support import new_controller
    install_package(tmp_path, monkeypatch, version=version)
    pin = {"simulator": f"hfim-sim-ovp@{version}"} if version else {}
    new_controller(ovp_config(tmp_path, **pin))                      # replay: always
    random = ovp_config(tmp_path, target_registers=["a0"], **pin)
    random.pop("faultlist_csv")
    icounts = ovp_config(tmp_path, injection_icounts=[600], **pin)
    for cfg in (random, icounts):
        if drawn_ok:
            new_controller(cfg)
        else:
            with pytest.raises(OVPSetupError, match="does not declare window_edges"):
                new_controller(cfg)


def test_golden_without_fim_exit_declares_no_exit_coordinate(tmp_path, monkeypatch):
    """A golden that ends through the test device never stopped
    at fim_exit; its trace says so (fim_exit_seen false, no fim_exit_icount)
    and its total is the instructions executed, the window's last one, not
    a fim_exit entry it did not observe. One that stopped at fim_exit has
    the entry coordinate."""
    for outcome, seen, total, exit_icount in (("test_device", False, RETIRED_EXIT, None),
                                              ("exit", True, GOLDEN, GOLDEN)):
        sub = tmp_path / outcome
        sub.mkdir()
        install_package(sub, monkeypatch, {"golden_count": RETIRED_EXIT,
                                           "init_count": RETIRED_INIT, "golden_outcome": outcome})
        root, elf = _repo(sub)
        g = _run(root, "fim.scripts.run_golden", "fibonacci", "--backend", "ovp",
                 "--config", "campaigns/ovp.yaml", "--elf", str(elf))
        assert g.returncode == 0, g.stdout[-3000:] + g.stderr[-3000:]
        trace = json.loads(next((root / "golden").rglob("trace.json")).read_text())
        assert (trace["fim_exit_seen"], trace["total_instructions"],
                trace["fim_exit_icount"], trace["fim_init_icount"]) \
            == (seen, total, exit_icount, INIT), (outcome, trace)
        assert trace["retired_at_end"] == RETIRED_EXIT and trace["end_reason"] == outcome
