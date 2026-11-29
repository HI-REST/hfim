# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

""".stack-live with several harts, offline: the witness and the QEMU paths
the measurement rests on. Nothing here runs a simulator."""
import logging
from types import SimpleNamespace

from fim.campaigns.fault_plan import fault_plan
from fim.campaigns.faultlist_builder import FaultlistBuilder
from fim.campaigns.memory_campaign import MemoryCampaign, fold_into_live_stack
from fim.core.artifacts.hashing import elf_image_fingerprint
from fim.utils.elf_parser import ELFParser
from fim.utils.prng import SeededPRNG
from tests.ovp_support import FIX, ROOT

W = FIX / "slwitness"
ELF = W / "slwitness.elf"
IMAGE = "elf-image-v1:3577a045c67752de15074764d64142e7a030cda6b9ec5fa0510b117781619810"
BOTTOM, TOP = 0x80000170, 0x80004170
SP = {0: TOP - 32, 1: TOP - 96}
PROBE = {0: 0x80000064, 1: 0x800000c0}


def test_witness():
    """The image both private templates build; one stack reservation
    with one declared top; each probe in its own hart's code, once; each hart
    sets its own sp inside the reservation (top - 32, top - 96); nothing is
    addressed through sp (no push, no race on the stack words); obs holds the
    12 sentinel words and the two sps."""
    assert elf_image_fingerprint(ELF) == IMAGE
    p = ELFParser(str(ELF))
    assert p.get_stack_region() == (BOTTOM, TOP - BOTTOM)
    sym = {n: p.get_symbol_address(n) for n in ("hart0", "probe_h0", "hart1", "probe_h1", "fim_init")}
    assert sym["hart0"] < sym["probe_h0"] < sym["hart1"] < sym["probe_h1"] < sym["fim_init"]
    assert (sym["probe_h0"], sym["probe_h1"]) == (PROBE[0], PROBE[1])
    lst = (W / "slwitness.lst").read_text()
    assert "addi\tsp,t5,-32" in lst and "addi\tsp,t5,-96" in lst
    assert "(sp)" not in lst                               # no load or store through sp
    # RVWMO: the sentinels released before arrive0, obs[13] before done, hart 0
    # acquiring after its wait for done, before it reads them
    fences = ["\t".join(l.split("\t")[-2:]) for l in lst.splitlines() if "\tfence\t" in l]
    assert fences == ["fence\trw,w", "fence\tr,rw", "fence\trw,w"]
    _, size, _ = p.get_object_symbol("obs")
    assert size == 14 * 8


def test_qemu_paths_the_measurement_rests_on():
    """On QEMU a drawn breakpoint .stack-live row reads sp at the
    stop before the access hart is selected (the sp is GDB's current thread's),
    folds with the shared fold into [sp, __stack_top), and a faultlist replay
    keeps its address (no re-fold)."""
    bc = (ROOT / "fim" / "campaigns" / "base_campaign.py").read_text()
    for start in ("retargeted = self._post_breakpoint_retarget(target_type, target_name)",):
        i = bc.index(start)
        assert bc.index("self.inject_fault(", i) > i
    mc = (ROOT / "fim" / "campaigns" / "memory_campaign.py").read_text()
    retarget = mc[mc.index("def _post_breakpoint_retarget"):mc.index("def inject_fault")]
    assert 'self.gdb.read_register("sp")' in retarget and "_select_target_hart" not in retarget
    assert "if self.fault_plan.faultlist_csv:\n            return None" in retarget
    inject = mc[mc.index("def inject_fault"):]
    assert inject.index("self._select_target_hart()") < inject.index("int(target, 0)")
    # the fold: slot = (placeholder // 8) % positions, from the aligned sp
    assert fold_into_live_stack(SP[0], TOP, 8, "0x80001fe0", None) == 0x80004150
    assert fold_into_live_stack(SP[1], TOP, 8, "0x80001fe0", None) == 0x80004130


def test_the_plan_is_the_shared_builders():
    """The witness's plan is the shared builder's own
    draw: the pc pinned (inject_at_symbol), the probe one golden trip (K = 0,
    nothing drawn), the placeholder over [__stack_bottom, __stack_top) by
    MemoryCampaign's draw, then the bit; the access hart as configured."""
    frozen = {3: [(0x80001fe0, 16), (0x800030c8, 60), (0x800009d0, 1), (0x80003d78, 33)],
              32: [(0x80000b58, 27), (0x800013f0, 38), (0x80001fe0, 63), (0x80000488, 4)]}
    for seed, hart, core in ((3, 0, 1), (32, 1, 0)):
        cfg = {"benchmark": "slwitness", "seed": seed, "num_injections": 4, "num_cores": 2,
               "target_core": core, "target_types": ["memory"], "section": ".stack-live",
               "memory_access_size": 8, "injection_mode": "breakpoint",
               "fault_model": "single_bit_flip", "timeout": 30}
        c = SimpleNamespace(config=cfg, prng=SeededPRNG(seed), logger=logging.getLogger("t"),
                            window_hits={PROBE[hart]: 1}, _memory_start=BOTTOM, _memory_end=TOP,
                            _memory_access_size=8, fault_plan=fault_plan(cfg))
        c._draw_aligned_address = lambda s, e, c=c: MemoryCampaign._draw_aligned_address(c, s, e)
        faults = FaultlistBuilder(
            campaign=c, select_point=lambda h=hart: PROBE[h],
            select_target=lambda c=c: MemoryCampaign._select_injection_target(c),
            backend_bit_width_cap=lambda t: None).generate()
        assert [(f.instruction_count, f.hit_instance, f.target_core) for f in faults] == [(PROBE[hart], 0, core)] * 4
        assert [(int(f.target_name, 16), f.bit_position) for f in faults] == frozen[seed]
        # the crossed case: the fold with the stopping hart's sp differs from the
        # fold with the access hart's, row by row (the address discriminates them)
        assert hart != core
        for f in faults:
            assert (fold_into_live_stack(SP[hart], TOP, 8, f.target_name, None)
                    != fold_into_live_stack(SP[core], TOP, 8, f.target_name, None))


# -- OVP, offline on the fake driver -----------------------------------------

import json  # noqa: E402
import os  # noqa: E402

import pytest  # noqa: E402

from fim.campaigns.base_campaign import FaultSpec  # noqa: E402
from fim.core.fault_models import apply_fault_mask  # noqa: E402
from fim.core.ovp_plan import PlanRefused, check_config  # noqa: E402
from fim.core.ovp_protocol import run_attempt  # noqa: E402
from fim.core.ovp_simulator import OVPSetupError  # noqa: E402
from tests.ovp_support import driver_source, install_package, new_controller, ovp_config  # noqa: E402

SP_ELF = FIX / "spwitness" / "spwitness.elf"
PAIRS_ELF = FIX / "spwitness" / "spwitness_pairs.elf"
DECL = {"bottom": "__stack_bottom", "top": "__stack_top", "harts": [0, 1]}


def _ovp(tmp_path, elf=ELF, **over):
    """A generated (no faultlist) multi-hart breakpoint .stack-live OVP campaign."""
    cfg = ovp_config(tmp_path, elf=elf, num_cores=2, injection_mode="breakpoint",
                     target_types=["memory"], section=".stack-live", memory_access_size=8,
                     faultlist_csv=None, stack_live_shared_reservation=DECL,
                     observable_outputs={"comparison": "exact",
                                         "variables": [{"name": "obs", "type": "uint64_t[14]"}]})
    cfg.update(over)
    return {k: v for k, v in cfg.items() if v is not None}


def _stage(c, placeholder, pc, core, bit=5):
    c.set_instruction_budget(4000)
    c.prepare_injection(FaultSpec(index=0, instruction_count=pc, target_type="memory",
                                  target_name=hex(placeholder), bit_position=bit, hit_instance=0,
                                  target_core=core))
    c.select_injection_core(core)
    c.inject_memory_fault(placeholder, 1 << bit, 8, instruction_count=pc)


def _evidence(tmp_path):
    return json.loads(next((tmp_path / "out").rglob("injection_0001.json")).read_text())["observed"]


def _deferred_attempt(tmp_path, monkeypatch, stop, access, placeholder, **scenario):
    """One generated multi-hart .stack-live row through the real exchange
    (run_attempt) on the fake driver, stopping on `stop`, staged on `access`."""
    sentinel = (0x5E170000 + (fold_into_live_stack(SP[stop], TOP, 8, hex(placeholder), None)
                              - (TOP - 96)) // 8).to_bytes(8, "little").hex()
    paths = install_package(tmp_path, monkeypatch, dict(
        {"stop_hart": stop, "mem_bytes": sentinel,
         "sp_by_hart": {"0": hex(SP[0]), "1": hex(SP[1])}}, **scenario))
    argv = [str(paths["driver"]), "--program", "x", "--init-addr", "0x1", "--exit-addr", "0x2",
            "--harts", "2"]
    fault = {"id": 1, "target": "mem", "addr": "deferred", "size": 8, "pc": PROBE[stop],
             "hit": 0, "hart": access}
    addr_rule = lambda sp: fold_into_live_stack(sp, TOP, 8, hex(placeholder), None)  # noqa: E731
    return run_attempt(argv, dict(os.environ), str(tmp_path), 30, fault=fault,
                       write_value=lambda o: o ^ (1 << 5), address_for=addr_rule)


def test_ovp_deferred_sp_of_the_stopping_hart(tmp_path, monkeypatch):
    """With several harts a generated .stack-live row's address
    is deferred to the stop and folded from the stopping hart's sp, never the
    access hart's, and the row is written: STOPPED reports sp and sp_hart =
    stop_hart, the host names the address, BYTES names the staged hart (0.6.9;
    0.6.8 omitted it and every row aborted before the write), WRITTEN reads back.
    Both directions (stop 0 / access 1, stop 1 / access 0); BYTES without a
    hart or for another hart is refused (no write); a 0.6.8 pin is refused at
    setup."""
    for stop, access, ph in ((0, 1, 0x80001fe0), (1, 0, 0x80000b58)):
        att = _deferred_attempt(tmp_path / f"s{stop}", monkeypatch, stop, access, ph)
        want = fold_into_live_stack(SP[stop], TOP, 8, hex(ph), None)
        assert want != fold_into_live_stack(SP[access], TOP, 8, hex(ph), None)
        assert att.aborted_reason is None and att.end["injected"] == "1"
        assert (att.stopped["sp"], att.stopped["sp_hart"], att.stopped["stop_hart"],
                att.stopped["hart"]) == (hex(SP[stop]), str(stop), str(stop), str(access))
        assert att.chosen_addr == want and att.bytes_at["hart"] == str(access)
        assert att.written["hart"] == str(access) and att.written.get("readback")
    for scenario, why in (({"bytes_hart": "absent"}, "BYTES for hart None, staged 1"),
                          ({"bytes_hart": 0}, "BYTES for hart '0', staged 1")):
        bad = _deferred_attempt(tmp_path / str(scenario["bytes_hart"]), monkeypatch, 0, 1,
                                0x80001fe0, **scenario)
        assert why in (bad.aborted_reason or "") and bad.end["injected"] == "0"
        assert bad.written is None

    install_package(tmp_path / "c", monkeypatch, {"stop_hart": 1, "mem_bytes": "0700175e00000000",
                                                  "sp_by_hart": {"0": hex(SP[0]), "1": hex(SP[1])}})
    c = new_controller(_ovp(tmp_path / "c"))
    _stage(c, 0x80000b58, PROBE[1], core=0, bit=27)
    assert c._pending["addr"] == "deferred"
    run = c.continue_and_wait(timeout=30)
    ob = _evidence(tmp_path / "c")
    assert (ob["address_injected"], ob["stop_sp"], ob["stop_sp_hart"], ob["stop_hart"],
            ob["write_hart"], ob["written_hart"]) == ("0x80004148", hex(SP[1]), "1", "1", "0", "0")
    assert ob["readback"] and run.stats["injection_report"]["write_hart"] == 0

    old = tmp_path / "v068"
    old.mkdir()
    install_package(old, monkeypatch, {}, version="0.6.8")
    with pytest.raises(OVPSetupError, match="stack_live_sp: 'stop', not revision 2"):
        new_controller(_ovp(old, simulator="hfim-sim-ovp@0.6.8"))


def test_driver_reads_sp_on_the_stopping_hart():
    """The driver reads sp on harts[stop_hart] for a deferred address
    and names faultHart on BYTES."""
    src = driver_source()
    branch = src[src.index("if (memFault && memDeferred) {"):]
    branch = branch[:branch.index("if (memFault) {")]
    assert 'spNow = regReadOn(harts[h], "sp");' in branch and "sp_hart=%d" in branch
    assert 'fail("no_stop_hart"' in branch and "hart=%u bytes=%s" in branch
    assert "faultId, (uint64_t)memAddr, memSize, faultHart, atHex" in branch
    assert "deferred address with harts > 1" not in src


def test_ovp_shared_reservation_checked(tmp_path, monkeypatch):
    """A generated multi-hart .stack-live OVP
    campaign needs the shared reservation declared; the declaration's harts
    are strict integer ids (True == 1 and 1.0 == 1 in Python are refused);
    it is checked against the ELF (the symbols, the one region, no second
    pair) and the package (stack_live_sp: stop); at a stop the stopping
    hart's sp must lie in it. The negative witness spwitness (private
    sub-stacks inside one interval, every sp inside it) passes every
    geometric check and is refused without the declaration. QEMU's path is
    unchanged."""
    for elf in (ELF, SP_ELF):
        cfg = _ovp(tmp_path, elf=elf)
        check_config(cfg)
        with pytest.raises(PlanRefused, match="declare stack_live_shared_reservation"):
            check_config({k: v for k, v in cfg.items() if k != "stack_live_shared_reservation"})
    for harts in ([False, True], [0.0, 1.0], [0], [0, 1, 2], [1, 0], "0,1", None):
        bad = dict(DECL, harts=harts)
        with pytest.raises(PlanRefused, match="must be"):
            check_config(_ovp(tmp_path, stack_live_shared_reservation=bad))
    with pytest.raises(PlanRefused, match="must be"):
        check_config(_ovp(tmp_path, stack_live_shared_reservation={"bottom": "__stack_bottom"}))

    install_package(tmp_path, monkeypatch, {})
    new_controller(_ovp(tmp_path, elf=SP_ELF))       # declared: accepted (the author's statement)
    with pytest.raises(OVPSetupError, match="does not resolve"):
        new_controller(_ovp(tmp_path, elf=SP_ELF,
                            stack_live_shared_reservation=dict(DECL, bottom="no_such_symbol")))
    with pytest.raises(OVPSetupError, match="is not .*stack region"):
        new_controller(_ovp(tmp_path, elf=SP_ELF,
                            stack_live_shared_reservation=dict(DECL, bottom="obs")))
    with pytest.raises(OVPSetupError, match="ambiguous stack region"):
        new_controller(_ovp(tmp_path, elf=PAIRS_ELF))
    old = tmp_path / "old"
    old.mkdir()
    install_package(old, monkeypatch, {}, version="0.6.7")
    with pytest.raises(OVPSetupError, match="not revision 2"):
        new_controller(_ovp(old, simulator="hfim-sim-ovp@0.6.7"))

    out = tmp_path / "outside"
    out.mkdir()
    install_package(out, monkeypatch, {"stop_hart": 1, "sp_by_hart": {"1": "0x80000100"}})
    c = new_controller(_ovp(out, elf=SP_ELF))
    _stage(c, 0x80001000, PROBE[1], core=0)
    run = c.continue_and_wait(timeout=30)
    assert "outside the declared shared reservation" in (run.error_message or "")
    assert "address_injected" not in _evidence(out) or _evidence(out)["address_injected"] is None

    mc = (ROOT / "fim" / "campaigns" / "memory_campaign.py").read_text()
    bc = (ROOT / "fim" / "campaigns" / "base_campaign.py").read_text()
    assert "stack_live_shared_reservation" not in mc + bc
    # QEMU loads and validates the same multi-hart .stack-live campaign with no
    # declaration, as before (no check added on QEMU)
    from fim.utils.config import load_config, validate_config
    q = tmp_path / "qemu-sl.yaml"
    q.write_text("benchmark: slwitness\nseed: 3\nnum_injections: 4\nnum_cores: 2\n"
                 "target_core: 1\ninject_at_symbol: probe_h0\ntarget_types: [memory]\n"
                 "section: .stack-live\nmemory_access_size: 8\ninjection_mode: breakpoint\n"
                 "fault_model: single_bit_flip\ntimeout: 30\nsimulator_backend: qemu\n")
    validate_config(load_config(str(q)))


def test_ovp_refusals_kept(tmp_path):
    """With several harts, .stack-live in icount or timer mode is
    refused on OVP, declared or not, naming the mode."""
    for mode in ("icount", "timer"):
        for decl in (DECL, None):
            with pytest.raises(PlanRefused, match=f"needs injection_mode: breakpoint .*{mode}"):
                check_config(_ovp(tmp_path, injection_mode=mode, stack_live_shared_reservation=decl))


def test_ovp_literal_replay_not_refolded(tmp_path, monkeypatch):
    """A literal replay row with several harts keeps its address (no
    deferred address, no fold), declared or not, as QEMU's replay."""
    csv_rows = tmp_path / "rows.csv"
    csv_rows.write_text("injection_id,instruction_count,target_type,target_name,bit_position,"
                        f"bit_positions,hit_instance,target_core\n1,{PROBE[0]},memory,0x80004120,7,,0,1\n")
    cfg = _ovp(tmp_path, faultlist_csv=str(csv_rows), stack_live_shared_reservation=None)
    check_config(cfg)
    install_package(tmp_path, monkeypatch, {"stop_hart": 0, "mem_bytes": "0200175e00000000"})
    c = new_controller(cfg)
    _stage(c, 0x80004120, PROBE[0], core=1, bit=7)
    assert c._pending["addr"] == 0x80004120
    c.continue_and_wait(timeout=30)
    assert _evidence(tmp_path)["address_injected"] in (None, "0x80004120")
