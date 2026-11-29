# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""OVP memory_per_core with several harts, offline on the fake driver and
the per-CPU witness. The
slices are the shared builder's (QEMU's, tests/test_target_core_draw.py);
here: the golden's map read (cpu_harts) and its limits, the observables kept
apart, the plan and the golden key. Nothing here runs the licensed
simulator."""
import json

import pytest

from fim.core.ovp_simulator import MAX_OBSERVE, OVPSetupError
from tests.ovp_support import FIX, install_package, new_controller, ovp_config

ELF = FIX / "pcwitness" / "pcwitness.elf"
MAP_ADDR, MAP_SIZE = 0x80000100, 8          # fim_cpu_hart = [1, 0]
OBS = {"comparison": "exact", "variables": [{"name": "obs", "type": "uint64_t[6]"}]}
MAP_BYTES = "0100000000000000"


def _cfg(tmp_path, harts=2, replay=False, regions=None, **over):
    out = dict(OBS)
    if regions:
        out = dict(OBS, memory_regions=regions)
    cfg = ovp_config(tmp_path, elf=ELF, num_cores=harts, injection_mode="icount",
                     target_types=["memory"], target_variable="percpu", memory_access_size=8,
                     observable_outputs=out, **over)
    if not replay:
        cfg.pop("faultlist_csv")
    return cfg


def _golden(tmp_path, monkeypatch, cfg, observe_bytes=None):
    rec = tmp_path / "argv.jsonl"
    install_package(tmp_path, monkeypatch, {
        "original": "0x0", "golden_count": 300009, "init_count": 100012,
        "init_counts": [12, 100000], "end_counts": [100009, 200000], "record_argv": str(rec),
        "observe_bytes": observe_bytes or {"fim_cpu_hart": MAP_BYTES}})
    c = new_controller(cfg)
    res = c.run_golden(str(ELF), timeout=30)
    argv = json.loads(rec.read_text().splitlines()[-1])["argv"]
    observes = [argv[i + 1] for i, a in enumerate(argv) if a == "--observe"]
    return c, res, observes


def test_one_hart_reads_no_map(tmp_path, monkeypatch):
    """With one hart the per-CPU split is never used: no map read, no
    extra observable, the trace as before (no cpu_harts)."""
    c, res, observes = _golden(tmp_path, monkeypatch, _cfg(tmp_path, harts=1, replay=True))
    assert c._cpu_hart_map is None
    assert not any(o.startswith("fim_cpu_hart:") for o in observes)
    assert "cpu_harts" not in res.trace


def test_map_read_into_the_trace_only(tmp_path, monkeypatch):
    """With several harts the golden reads fim_cpu_hart as one more
    observe (the golden only), records cpu_harts [1, 0] in the trace, and the
    observable state keeps the declared variables only."""
    c, res, observes = _golden(tmp_path, monkeypatch, _cfg(tmp_path, replay=True))
    assert f"fim_cpu_hart:0x{MAP_ADDR:x}:{MAP_SIZE}" in observes
    assert res.trace["cpu_harts"] == [1, 0]
    assert list(res.observable_state["variables"]) == ["obs"]
    assert "fim_cpu_hart" not in json.dumps(res.observable_state)


def test_declared_cover_alias_and_refusals(tmp_path, monkeypatch):
    """A declared observable that covers the map serves it (sliced, no
    second read: the driver keys bytes by address); every declared one is
    looked at, so a cover after a short alias at the map's address is used;
    a short alias alone makes the map unreadable, which refuses a seeded
    per-core draw only (an explicit replay and a plain campaign run)."""
    cover = {"name": "tail", "address": hex(MAP_ADDR - 8), "size": 16}
    short = {"name": "half", "address": hex(MAP_ADDR), "size": 4}
    c, res, observes = _golden(tmp_path, monkeypatch, _cfg(tmp_path, replay=True, regions=[cover]),
                               observe_bytes={"tail": "1111111111111111" + MAP_BYTES})
    assert not any(o.startswith("fim_cpu_hart:") for o in observes)
    assert res.trace["cpu_harts"] == [1, 0]
    assert "tail" in json.dumps(res.observable_state)            # the declared region kept
    both = _cfg(tmp_path, replay=True, regions=[short, cover])
    assert new_controller(both)._map_read()[1][0] == "declared"
    alone = _cfg(tmp_path, regions=[short], memory_per_core=True)
    with pytest.raises(OVPSetupError, match="cannot read it"):
        new_controller(alone)
    replay = _cfg(tmp_path, replay=True, regions=[short], memory_per_core=True)
    assert new_controller(replay)._map_read()[1][0] == "unreadable"
    new_controller(_cfg(tmp_path, regions=[short]))               # plain: no refusal


def test_observe_limit(tmp_path, monkeypatch):
    """With MAX_OBSERVE observables declared the golden adds none (it
    ran before and still runs), records the map unread, and a seeded per-core
    draw is refused; a declared set below the limit gets the map read."""
    # 31 regions besides obs, apart from obs and the map (two declared
    # observables at one address would collide in the driver's record)
    regions = [{"name": f"r{i}", "address": hex(0x80001000 + 8 * i), "size": 8}
               for i in range(MAX_OBSERVE - 1)]
    c, res, observes = _golden(tmp_path, monkeypatch, _cfg(tmp_path, replay=True, regions=regions))
    assert len(observes) == MAX_OBSERVE and res.trace["cpu_harts"] is None
    assert "at most" in res.trace["cpu_harts_unread"]
    with pytest.raises(OVPSetupError, match="at most 32 observables"):
        new_controller(_cfg(tmp_path, regions=regions, memory_per_core=True))
    c2 = new_controller(_cfg(tmp_path, replay=True, regions=regions[:-1]))
    assert c2._map_read()[1][0] == "own"


def test_golden_key_and_measurement_version(tmp_path, monkeypatch):
    """memory_per_core is not in the golden key: a plain campaign's
    golden (which reads the map) is a per-core campaign's; the key carries
    OVP_MEASUREMENT_VERSION, so a version-5 golden of the same ELF (no map)
    has another key."""
    import yaml
    from fim.core.artifacts import PlanRequest
    from fim.core.artifacts import records
    from fim.core.artifacts.adapters import service_for
    install_package(tmp_path, monkeypatch)
    root = tmp_path / "repo"
    (root / "campaigns").mkdir(parents=True)
    (root / "hfim.yaml").write_text("template: t\n")
    (root / "board.yaml").write_text(yaml.safe_dump(
        {"board": {"name": "hfim-ovp-virt", "architecture": "riscv64"}, "cpu": {"cores": 1}}))
    elf = root / "benchmarks" / "pcwitness" / "build" / "pcwitness_riscv64.elf"
    elf.parent.mkdir(parents=True)
    elf.write_bytes(ELF.read_bytes())

    def key(per_core):
        cfg = _cfg(tmp_path)
        cfg.update(benchmark="pcwitness", memory_per_core=per_core)
        cfg.pop("elf_path"), cfg.pop("output_dir")
        p = root / "campaigns" / f"c{int(per_core)}.yaml"
        p.write_text(yaml.safe_dump(cfg))
        return service_for(str(p)).record("golden", PlanRequest(p)).key
    plain, per_core = key(False), key(True)
    assert plain == per_core
    monkeypatch.setattr(records, "OVP_MEASUREMENT_VERSION", 5)
    assert key(False) != plain


def test_announced_map_not_delivered(tmp_path, monkeypatch):
    """A map the golden planned to read (its own observe, or a declared
    cover) that the driver does not deliver (OBS ok=0) fails the golden: none
    is kept for a per-core campaign to reuse, through the shared key, as "no
    map" (core d11b8aa6 kept it, cpu_harts None, "not read")."""
    install_package(tmp_path, monkeypatch, {
        "original": "0x0", "golden_count": 300009, "init_count": 100012,
        "init_counts": [12, 100000], "end_counts": [100009, 200000],
        "observe_fail": ["fim_cpu_hart"]})
    c = new_controller(_cfg(tmp_path, replay=True))
    with pytest.raises(OVPSetupError, match="publishes fim_cpu_hart at 0x80000100"):
        c.run_golden(str(ELF), timeout=30)


def test_unread_golden_refuses_a_per_core_draw():
    """A golden marked unread (cpu_harts_unread: one core d11b8aa6
    kept, or a plain campaign's golden reused through the shared key) refuses
    the shared builder's seeded per-core draw instead of drawing by the
    identity; a golden of a program without the map (no marker) keeps QEMU's
    fallback; explicit replay rows never reach the draw."""
    from fim.campaigns.base_campaign import CampaignSetupError
    from fim.campaigns.faultlist_builder import FaultlistBuilder
    from tests.test_target_core_draw import _Campaign, _cfg as qcfg

    def faults(unread):
        lo, size = 0x800000e0, 32
        c = _Campaign(qcfg(num_cores=2, target_types=["memory"], memory_per_core=True,
                           num_injections=8), "memory")
        c._memory_start, c._memory_end = lo, lo + size
        c.cpu_harts = None
        c.cpu_harts_unread = unread
        return FaultlistBuilder(
            campaign=c, select_point=lambda: c.prng.randint(100, 200),
            select_target=lambda: ("memory", f"0x{lo + 8 * c.prng.randint(0, 3):x}"),
            backend_bit_width_cap=lambda t: None).generate()
    with pytest.raises(CampaignSetupError, match="did not record the program's CPU-to-hart map"):
        faults("not read")
    rows = faults(None)                                  # no map published: QEMU's fallback
    assert {f.target_core for f in rows} == {0, 1}
    assert all(0x800000e0 + 16 * f.target_core <= int(f.target_name, 16)
               < 0x800000e0 + 16 * (f.target_core + 1) for f in rows)
