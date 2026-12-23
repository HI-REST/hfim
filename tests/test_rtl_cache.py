# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""fault: cache_l1i and cache_l1d on the RTL backend: the draw over the
design's cache data arrays (targets.json "kind": "memory", hfim-sim-rtl
0.7.0), cache_lines: all and valid (the golden's cache_trace), the
refusals, and, on the real openC906 testbench (native form, skipped
without it), the golden's line trace and a known fault in a cached
instruction. The program is the template's `sum` for RV64
(fixtures/rtl/sum_riscv64.elf): its loop is the I-cache line at
0x80000040, `c.addw a5,a5,a3` at 0x80000058."""
import json

import pytest
import yaml

from fim.analysis.classifier import Outcome, OutcomeClassifier
from fim.analysis.comparator import StateComparator
from fim.campaigns.base_campaign import FaultSpec
from fim.core import rtl_plan
from fim.core.rtl_simulator import RTLSetupError
from fim.utils.config import ConfigValidationError, load_config
from fim.utils.prng import SeededPRNG
from tests.rtl_support import (FIX, golden_dir_from, install_native, manifest, native_prefix,
                               new_controller, rtl_config)
from tests.rtl_support import testbenches_stopped  # noqa: F401  (fixture)

ELF64 = FIX / "sum_riscv64.elf"
# The same sum with the D-cache on (MHCR 0x7F): result stays in a dirty line.
DCACHE_ELF = FIX / "sum_dcache_riscv64.elf"
DATA = ("x_cpu_top.x_aq_top_0.x_aq_core.x_aq_ifu_top.x_aq_ifu_icache.x_aq_ifu_icache_data_array."
        "x_aq_spsram_2048x32_{}.x_aq_f_spsram_2048x32.ram{}.mem")
BASE = {"simulator": "hfim-sim-rtl@0.7.0", "simulator_backend": "rtl",
        "fault_model": "single_bit_flip",
        "observable_outputs": {"comparison": "exact", "variables": [{"name": "result"}]}}


# -- the draw, on a target list and a trace of the testbench's form ----------

def _targets():
    flops = [{"name": "a.reg", "width": 4, "kind": "flop"},
             {"name": "a.x1", "width": 8, "kind": "flop", "arch_reg": "x1"}]
    mems = [{"name": DATA.format(i, k), "width": 8, "kind": "memory", "depth": 2048,
             "family": "cache_l1i"} for i in range(4) for k in range(4)]
    mems.append({"name": "b.dcache.mem", "width": 1, "kind": "memory", "depth": 1024,
                 "family": "cache_l1d"})
    mems.append({"name": "c.tag.mem", "width": 29, "kind": "memory", "depth": 256,
                 "family": "cache_tag"})
    return rtl_plan.parse_targets(json.dumps(flops + mems))[0]


def _layout():
    """The testbench's I-cache layout (tb_c906.cpp, icache())."""
    ways = []
    for w in range(2):
        cells = []
        for q in range(4):
            for j in range(4):
                for k in range(4):
                    i = j if w == 1 else (j + 2) % 4
                    b = int(i >= 2) if w == 1 else int(i < 2)
                    cells.append([i * 4 + k, q * 2 + b])
        ways.append(cells)
    return {"set_shift": 3, "memories": [DATA.format(i, k) for i in range(4) for k in range(4)],
            "ways": ways}


# Line 2 (set 1, way 0) valid from cycle 100, refilled at 300 (invalid from
# 300, valid again from 320), line 5 (set 2, way 1) valid from 150 to 199.
TRACE = {"l1i": {"sets": 256, "ways": 2, "line_bytes": 64, "tag_low_bit": 12, "initial": [],
                 "events": [[100, 2, 1, "0x80000"], [150, 5, 1, "0x80001"],
                            [200, 5, 0, "0x0"], [300, 2, 0, "0x0"], [320, 2, 1, "0x80002"]],
                 "layout": _layout(), "check": {"valid": 1, "equal": 1}},
         "l1d": {"sets": 64, "ways": 8, "line_bytes": 64, "tag_low_bit": 12, "initial": [],
                 "events": [], "layout": None, "check": None}}


def test_the_memories_are_one_target_each_and_out_of_flop_all():
    targets = _targets()
    mem = next(t for t in targets if t.name == DATA.format(0, 0))
    assert (mem.memory, mem.depth, mem.family, mem.bits) == (True, 2048, "cache_l1i", 16384)
    # target_elements: [all] is every flip-flop, as before the memories.
    assert [t.name for t in rtl_plan.select(targets, ["all"])] == ["a.reg", "a.x1"]
    # A name or a glob reaches a memory (D4): the tags, the BHT, the JTLB.
    assert [t.name for t in rtl_plan.select(targets, ["*tag*"])] == ["c.tag.mem"]
    assert len(rtl_plan.select_cache(targets, "cache_l1i")) == 16
    assert [t.name for t in rtl_plan.select_cache(targets, "cache_l1d")] == ["b.dcache.mem"]


def test_a_memory_is_drawn_word_by_word():
    targets = rtl_plan.select_cache(_targets(), "cache_l1i")
    drawn = rtl_plan.draw(SeededPRNG(seed=3), 300, targets, (10, 20))
    for name, bit, cycle in drawn:
        base, idx = name[:-1].rsplit("[", 1)
        assert base in {t.name for t in targets} and 0 <= int(idx) < 2048
        assert 0 <= bit < 8 and 10 <= cycle <= 20
    # The same seed gives the same draw, and a flop draw is unchanged by
    # the memories in the list.
    assert drawn == rtl_plan.draw(SeededPRNG(seed=3), 300, targets, (10, 20))
    flops = rtl_plan.select(_targets(), ["all"])
    assert rtl_plan.draw(SeededPRNG(seed=5), 50, flops, (0, 9)) == \
        rtl_plan.draw(SeededPRNG(seed=5), 50, [t for t in _targets() if not t.memory], (0, 9))


def test_the_golden_trace_gives_each_line_when_it_is_valid():
    lines = rtl_plan.cache_lines(TRACE, "cache_l1i", rtl_plan.select_cache(_targets(), "cache_l1i"),
                                 999)
    assert lines.valid == {2: ((100, 299, 0x80000), (320, 999, 0x80002)), 5: ((150, 199, 0x80001),)}
    assert lines.valid_at(99) == [] and lines.valid_at(160) == [(2, 0x80000), (5, 0x80001)]
    assert lines.valid_at(310) == [] and lines.valid_at(320) == [(2, 0x80002)]
    assert lines.address(2, 0x80000) == 0x80000040 and lines.line_bits(2) == 512
    # Byte 24 of line 2 (set 1, way 0) is byte 0 of data 0's word 11: the
    # loop's c.addw of the README.
    assert lines.word(2, 24 * 8 + 2) == (f"{DATA.format(0, 0)}[11]", 2, 24)


def test_a_valid_draw_hits_a_line_valid_at_its_cycle():
    targets = rtl_plan.select_cache(_targets(), "cache_l1i")
    lines = rtl_plan.cache_lines(TRACE, "cache_l1i", targets, 999)
    drawn = rtl_plan.draw_valid_lines(SeededPRNG(seed=42), 400, lines, (50, 999))
    assert len(drawn) == 400
    for name, bit, cycle, where in drawn:
        assert (where["line"], where["tag"]) in lines.valid_at(cycle)
        assert lines.word(where["line"], where["byte"] * 8 + bit) == (name, bit, where["byte"])
    # No cycle without a valid line is drawn: before 100, 300 to 319.
    cycles = {c for _, _, c, _ in drawn}
    assert min(cycles) >= 100 and not cycles & set(range(300, 320))
    assert drawn == rtl_plan.draw_valid_lines(SeededPRNG(seed=42), 400, lines, (50, 999))
    # A stuck-at holds from the window's first cycle: a line valid there.
    perm = rtl_plan.draw_valid_lines(SeededPRNG(seed=1), 20, lines, (160, 999), permanent=True)
    assert {c for _, _, c, _ in perm} == {160} and {w["line"] for *_, w in perm} <= {2, 5}
    with pytest.raises(rtl_plan.PlanRefused, match="no line of the l1i cache is valid"):
        rtl_plan.draw_valid_lines(SeededPRNG(seed=1), 2, lines, (300, 319))
    with pytest.raises(rtl_plan.PlanRefused, match="window's first cycle"):
        rtl_plan.draw_valid_lines(SeededPRNG(seed=1), 2, lines, (50, 999), permanent=True)


def test_a_valid_draw_of_the_dcache_says_why_no_line_is_valid():
    lines = rtl_plan.cache_lines(TRACE, "cache_l1d", rtl_plan.select_cache(_targets(), "cache_l1d"),
                                 999)
    note = rtl_plan.dcache_warning({"mhcr": MHCR_OFF})
    with pytest.raises(rtl_plan.PlanRefused) as e:
        rtl_plan.draw_valid_lines(SeededPRNG(seed=1), 2, lines, (0, 999), note=note)
    assert "no line of the l1d cache is valid" in str(e.value)
    assert "the program keeps the D-cache off (MHCR 0x179" in str(e.value)
    assert "start.S" not in str(e.value) and "cache_lines: all" in str(e.value)
    with pytest.raises(rtl_plan.PlanRefused, match="the golden has no line trace"):
        rtl_plan.cache_lines(None, "cache_l1i", [], 9)


# -- the D-cache (hfim-sim-rtl 0.8.0): its line layout, dirty bits, MHCR ------

DDATA = ("x_cpu_top.x_aq_top_0.x_aq_core.x_aq_lsu_top.x_aq_dcache_top.x_aq_dcache_data_array_bank{}"
         ".x_aq_spsram_1024x64.x_aq_f_spsram_1024x64.RAM_DIN_VEC[{}].ram_instance.mem")
DIRTY = ("x_cpu_top.x_aq_top_0.x_aq_core.x_aq_lsu_top.x_aq_dcache_top.x_aq_dcache_dirty_array"
         ".x_aq_spsram_128x8.x_aq_f_spsram_128x8.RAM_DIN_VEC[{}].ram_instance.mem")


def _dtargets():
    mems = [{"name": DDATA.format(k, n), "width": 1, "kind": "memory", "depth": 1024,
             "family": "cache_l1d"} for k in range(4) for n in range(64)]
    return rtl_plan.parse_targets(json.dumps(mems))[0]


def _dlayout():
    """The D-cache layout as PROTOCOL.md (0.8.0) states it: way w is f = w %
    4 of tag bank t = w / 4; bit j of byte 8d + i of quarter q is RAM 8i + j
    of bank 2 * (f / 2) + (d xor f % 2), at word t << 9 | set << 3 | q << 1 | d."""
    ways = []
    for w in range(8):
        f, t = w % 4, w // 4
        cells = []
        for byte in range(64):
            q, d, i = byte // 16, (byte % 16) // 8, byte % 8
            bank = 2 * (f // 2) + (d ^ (f % 2))
            cells += [[bank * 64 + 8 * i + j, t << 9 | q << 1 | d] for j in range(8)]
        ways.append(cells)
    return {"set_shift": 3, "word_bits": 1,
            "memories": [DDATA.format(k, n) for k in range(4) for n in range(64)], "ways": ways}


# Line 9 (set 1, way 1) valid from 100, dirty from 120 to 199 (written back
# at 200), line 33 (set 4, way 1) valid from 150, dirty from 160.
DTRACE = {"l1d": {"sets": 64, "ways": 8, "line_bytes": 64, "tag_low_bit": 12, "initial": [],
                  "events": [[100, 9, 1, "0x80000"], [150, 33, 1, "0x80004"]],
                  "layout": _dlayout(),
                  "dirty": {"set_shift": 0, "memories": [DIRTY.format(n) for n in range(4)],
                            "ways": [[w % 4, (w // 4) << 6] for w in range(8)]},
                  "dirty_events": [[120, 9, 1], [160, 33, 1], [200, 9, 0]],
                  "check": {"valid": 2, "clean": 1, "dirty": 1, "equal": 2,
                            "stored": {"bytes": 8, "equal": 8}}}}
MHCR_ON = {"reset": "0x108", "changes": [[1084, "0x17f"]], "fim_init": "0x17f", "end": "0x17f",
           "de_window": "on"}
MHCR_OFF = {"reset": "0x108", "changes": [[1084, "0x179"]], "fim_init": "0x179", "end": "0x179",
            "de_window": "off"}


def test_a_dcache_line_is_512_one_bit_words():
    lines = rtl_plan.cache_lines(DTRACE, "cache_l1d", _dtargets(), 999)
    assert lines.line_bits(9) == 512 and lines.address(33, 0x80004) == 0x80004100
    # Bit 3 of byte 8 of line 33 (set 4, way 1: f 1, t 0; quarter 0, d 1,
    # i 0): bank 2 * 0 + (1 xor 1) = 0, RAM 3, word 4 << 3 | 1.
    assert lines.word(33, 8 * 8 + 3) == (f"{DDATA.format(0, 3)}[33]", 0, 8)
    # Way 5 is way 1 of tag bank 1: word 1 << 9 | set << 3 | q << 1 | d.
    assert lines.word(5 * 1 + 8 * 2, 63 * 8 + 7) == (f"{DDATA.format(0, 63)}[{512 | 2 << 3 | 7}]",
                                                     0, 63)
    assert [lines.dirty_at(9, c) for c in (119, 120, 199, 200)] == [False, True, True, False]
    assert lines.dirty_at(33, 999) is True and lines.dirty_at(1, 500) is False
    # The I-cache has no dirty bits.
    assert rtl_plan.cache_lines(TRACE, "cache_l1i", rtl_plan.select_cache(_targets(), "cache_l1i"),
                                999).dirty_at(2, 150) is None


def test_a_valid_dcache_draw_hits_clean_and_dirty_lines_valid_at_its_cycle():
    lines = rtl_plan.cache_lines(DTRACE, "cache_l1d", _dtargets(), 999)
    drawn = rtl_plan.draw_valid_lines(SeededPRNG(seed=42), 400, lines, (50, 999))
    assert drawn == rtl_plan.draw_valid_lines(SeededPRNG(seed=42), 400, lines, (50, 999))
    for name, bit, cycle, where in drawn:
        assert (where["line"], where["tag"]) in lines.valid_at(cycle) and bit == 0
        assert lines.word(where["line"], where["byte"] * 8 + where["bit"]) == \
            (name, 0, where["byte"])
        assert where["dirty"] is lines.dirty_at(where["line"], cycle)
    assert min(c for _, _, c, _ in drawn) >= 100
    assert {w["dirty"] for *_, w in drawn} == {True, False}


@pytest.mark.parametrize("check,needle", [
    ({"valid": 2, "clean": 1, "dirty": 1, "equal": 1, "stored": {"bytes": 8, "equal": 8}},
     "1 of the 2 lines valid at the end"),
    ({"valid": 2, "clean": 1, "dirty": 1, "equal": 2, "stored": {"bytes": 8, "equal": 7}},
     "7 of the 8 bytes the core stored"),
])
def test_a_failed_layout_check_refuses_the_valid_draw(check, needle):
    bad = {"l1d": dict(DTRACE["l1d"], check=check)}
    with pytest.raises(rtl_plan.PlanRefused, match=needle):
        rtl_plan.cache_lines(bad, "cache_l1d", _dtargets(), 999)
    bad = {"l1i": dict(TRACE["l1i"], check={"valid": 3, "equal": 2})}
    with pytest.raises(rtl_plan.PlanRefused, match="check of the l1i cache's line layout fails"):
        rtl_plan.cache_lines(bad, "cache_l1i", rtl_plan.select_cache(_targets(), "cache_l1i"), 999)
    assert rtl_plan.cache_lines(DTRACE, "cache_l1d", _dtargets(), 999).check == \
        DTRACE["l1d"]["check"]


def test_the_dcache_warning_is_what_the_golden_measured():
    # The D-cache on over the whole window: no warning.
    assert rtl_plan.dcache_warning({"mhcr": MHCR_ON}) is None
    off = rtl_plan.dcache_warning({"mhcr": MHCR_OFF})
    assert off.startswith("cache_l1d: the program keeps the D-cache off (MHCR 0x179, DE 0 at "
                          "every cycle of the injection window, measured by the golden)")
    mixed = rtl_plan.dcache_warning({"mhcr": dict(MHCR_ON, end="0x179", de_window="mixed")})
    assert "changes the D-cache's enable (DE)" in mixed and "0x17f at fim_init, 0x179 at the end" in mixed
    # Only what the golden measured: DE, not what a fault at DE 0 does.
    assert "masked" not in mixed and "DE is 0 at some cycles of the injection window" in mixed and "the draw picks" not in mixed
    # No MHCR trace (hfim-sim-rtl 0.7.0): only what the line trace shows,
    # no claim about the program's start.S.
    for said in (rtl_plan.dcache_warning({"cache_trace": TRACE}), rtl_plan.dcache_warning(None)):
        assert "start.S" not in said and "MHCR 0x" not in said
    assert "fills no line of the D-cache" in rtl_plan.dcache_warning({"cache_trace": TRACE})
    assert "neither the MHCR nor the D-cache's lines" in rtl_plan.dcache_warning(None)
    assert rtl_plan.mhcr_text(MHCR_ON) == ("0x17f at fim_init and at the end, the D-cache on over "
                                           "the injection window (1 change from reset)")
    assert rtl_plan.mhcr_text(dict(MHCR_ON, end="0x179", de_window="mixed")).startswith(
        "0x17f at fim_init, 0x179 at the end, the D-cache on at some cycles")
    assert rtl_plan.mhcr_text(None) is None


def test_a_result_with_stores_the_testbench_could_not_apply_is_incomplete():
    """fixtures/rtl/golden_evict_c906_0.8.0.json: hfim-sim-rtl 0.8.0's
    golden of its tests/c906/evict_mhcr7f.elf, whose last store is still in
    the store buffer at the end and is applied to `observed`
    (observed_pending stores 1): complete. No program the package has
    leaves an unready or unordered entry, so that record is this one with
    the count changed."""
    record = json.loads((FIX / "golden_evict_c906_0.8.0.json").read_text())
    assert record["observed_pending"] == {"stores": 1, "victim": False, "unready": 0,
                                          "unordered": 0}
    assert rtl_plan.pending_problem(record) is None
    assert rtl_plan.pending_problem({k: v for k, v in record.items()
                                     if k != "observed_pending"}) is None
    for key, said in (("unready", "1 unready, 0 unordered"), ("unordered", "0 unready, 1 unordered")):
        why = rtl_plan.pending_problem(dict(record, observed_pending=dict(
            record["observed_pending"], **{key: 1})))
        assert why == (f"the observed bytes miss 1 store pending at the end that the testbench "
                       f"could not apply ({said}, observed_pending)")


def test_a_dcache_on_golden_of_a_package_that_reads_the_ram_is_refused():
    """The golden of fixtures/rtl/sum_dcache_riscv64.elf (MHCR 0x7F) as
    hfim-sim-rtl 0.7.0 prints it: `result` reads 0 from the RAM where the
    program stored 155 (0x9b), still in a dirty D-cache line. Its line trace
    shows the fills; the template's sum (D-cache off) fills none."""
    record = json.loads((FIX / "golden_sum_dcache_c906_0.7.0.json").read_text())
    assert record["observed"] == {"0x80000250": "00000000"}
    why = rtl_plan.dcache_unread(record["cache_trace"])
    assert why == ("the program turns openC906's D-cache on (the golden fills 4 D-cache lines, "
                   "the first at cycle 1129)")
    assert rtl_plan.dcache_unread(TRACE) == "" and rtl_plan.dcache_unread(None) is None


def test_a_cache_row_is_a_word_of_the_family():
    targets = _targets()
    ok = FaultSpec(0, 50, "cache_l1i", f"{DATA.format(1, 2)}[2047]", 7)
    assert rtl_plan.check_replay([ok], targets, 100, "cache_l1i") == []
    bad = [FaultSpec(1, 50, "cache_l1i", f"{DATA.format(1, 2)}[2048]", 0),
           FaultSpec(2, 50, "cache_l1i", f"{DATA.format(1, 2)}[3]", 8),
           FaultSpec(3, 50, "cache_l1i", "b.dcache.mem[3]", 0),
           FaultSpec(4, 50, "cache_l1i", "a.reg", 0),
           FaultSpec(5, 50, "flop", f"{DATA.format(1, 2)}[3]", 0)]
    problems = rtl_plan.check_replay(bad, targets, 100, "cache_l1i")
    assert len(problems) == 5
    assert "has 2048 words" in problems[0] and "not one bit inside" in problems[1]
    assert "not a word of a memory of family cache_l1i" in problems[2]
    assert "not a word of a memory of family cache_l1i" in problems[3]
    assert "a flop row in a fault: cache_l1i campaign" in problems[4]


@pytest.mark.parametrize("over,needle", [
    ({"cache_lines": "some"}, "cache_lines: 'some' must be valid"),
    ({"include_pruned_targets": True}, "a cache_l1i campaign prunes nothing"),
    ({"bit_width": 8}, "bit_width: on RTL"),
    ({"multi_bit_count": 2}, "multi_bit_count: the RTL testbench writes one bit"),
])
def test_a_cache_campaign_refuses_what_it_cannot_do(over, needle):
    with pytest.raises(rtl_plan.PlanRefused, match=needle):
        rtl_plan.check_config(dict(BASE, target_types=["cache_l1i"], **over))
    rtl_plan.check_config(dict(BASE, target_types=["cache_l1i"], cache_lines="all"))


def _load(tmp_path, **cfg):
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump(dict({"benchmark": "sum", "seed": 1, "num_injections": 2,
                                         "timeout": 10, "fault_model": "single_bit_flip"}, **cfg)))
    return load_config(str(path))


def test_cache_lines_on_each_backend(tmp_path):
    # RTL and gem5 take it; QEMU still refuses it, as before RTL had it.
    _load(tmp_path, **dict(BASE, fault="cache_l1i", cache_lines="all"))
    _load(tmp_path, simulator_backend="gem5", fault="cache_l1d", cache_lines="valid")
    with pytest.raises(ConfigValidationError, match="cache_lines applies to the gem5"):
        _load(tmp_path, fault="register", target_registers=["a0"], cache_lines="all")
    # One family's keys: target_elements is a flop campaign's.
    with pytest.raises(ConfigValidationError, match="does not use these keys: target_elements"):
        _load(tmp_path, **dict(BASE, fault="cache_l1i", target_elements=["all"]))
    with pytest.raises(ConfigValidationError, match="cache_lines"):
        _load(tmp_path, **dict(BASE, fault="flop", target_elements=["all"], cache_lines="all"))


# -- on the real testbench ------------------------------------------------------

def _cache_package():
    arch = (manifest().get("archs") or {}).get("riscv64") or {}
    if arch.get("cache_trace") is not True:
        pytest.skip("needs a package that traces openC906's caches (hfim-sim-rtl 0.7.0)")


def _dcache_package():
    arch = (manifest().get("archs") or {}).get("riscv64") or {}
    if arch.get("dcache") is not True or arch.get("mhcr_trace") is not True:
        pytest.skip("needs a package that reads through openC906's D-cache and traces MHCR "
                    "(hfim-sim-rtl 0.8.0)")


def _as_070(tmp_path):
    """The registered manifest without 0.8.0's D-cache keys: a core reads
    it as hfim-sim-rtl 0.7.0's (the result from the RAM, no MHCR trace)."""
    path = next((tmp_path / "hfim_home" / "simulators").glob("*/*/manifest.yaml"))
    data = yaml.safe_load(path.read_text())
    for key in ("dcache", "mhcr_trace"):
        data["archs"]["riscv64"].pop(key, None)
    path.write_text(yaml.safe_dump(data))


def _controller(tmp_path, monkeypatch, family="cache_l1i", elf=ELF64, as_070=False, **over):
    _cache_package()
    install_native(tmp_path, monkeypatch)
    if as_070:
        _as_070(tmp_path)
    cfg = rtl_config(tmp_path, elf=elf, rows=None, arch="riscv64", target_types=[family],
                     target_elements=None, **over)
    c = new_controller(cfg)
    golden, res = golden_dir_from(c, tmp_path, elf=elf)
    c.set_golden_trace(res.trace["rtl"])
    c.set_instruction_budget(10 * res.total_instructions)
    return c, golden, res


def _run(c, golden, name, bit, cycle, family="cache_l1i"):
    spec = FaultSpec(0, cycle, family, name, bit)
    c.check_replay([spec])
    c.prepare_injection(spec)
    c.inject_register_fault(name, 1 << bit, instruction_count=cycle)
    run = c.continue_and_wait(timeout=120)
    clf = OutcomeClassifier(state_comparator=StateComparator(str(golden)))
    return clf.classify(run.timed_out, run.crashed, run.output, run.error_message, run.exit_code,
                        c.last_observed_state(), run.completed), run


def test_the_golden_traces_the_lines_it_fills(tmp_path, monkeypatch):
    c, _, res = _controller(tmp_path, monkeypatch)
    trace = res.trace["rtl"]["cache_trace"]
    # Three I-cache lines filled (the loop's at 1135), each holding the
    # bytes of its fill (the layout's check); the D-cache is off: no line.
    assert trace["l1i"]["events"] == [[1097, 0, 1, "0x80000"], [1135, 2, 1, "0x80000"],
                                      [1675, 4, 1, "0x80000"]]
    assert trace["l1i"]["check"] == {"valid": 3, "equal": 3}
    assert trace["l1d"]["events"] == []
    targets = {t.name for t in c._chosen}
    assert len(targets) == 16 and set(trace["l1i"]["layout"]["memories"]) == targets
    c.cleanup()


def test_a_flip_in_a_cached_instruction_changes_the_output(tmp_path, monkeypatch):
    """Byte 24 of the loop's line holds the low byte of c.addw a5,a5,a3
    (0xb5): bit 2 flipped in the I-cache once the line is filled (cycle
    1300) makes it c.addw a5,a5,a2, an sdc, where the same flip in the RAM
    is masked (the loop runs from the cache). Before the fill (1100) the
    refill overwrites it: masked, the golden's state."""
    c, golden, res = _controller(tmp_path, monkeypatch)
    word = f"{DATA.format(0, 0)}[11]"
    got, run = _run(c, golden, word, 2, 1300)
    report = run.stats["injection_report"]
    assert got == Outcome.SDC and (report["original_value"], report["faulty_value"]) == \
        ("0xb5", "0xb1")
    with open(f"{c.last_output_dir()}/injection_0001.json") as fh:
        line = json.load(fh)["observed"]["fault"]["cache_line"]
    assert line == {"cache": "l1i", "set": 1, "way": 0, "line": 2, "byte": 24, "valid": True,
                    "tag": "0x80000"}
    got, run = _run(c, golden, word, 2, 1100)
    assert got == Outcome.MASKED and run.stats["injection_report"]["state_equal_at_end"] is True
    c.cleanup()


def test_the_valid_draw_lands_on_lines_the_testbench_finds_valid(tmp_path, monkeypatch):
    c, golden, res = _controller(tmp_path, monkeypatch)
    drawn = c.draw_faultlist(SeededPRNG(seed=42), 6, (res.fim_init_icount, res.total_instructions))
    assert {f.target_type for f in drawn} == {"cache_l1i"}
    for f in drawn:
        _, run = _run(c, golden, f.target_name, f.bit_position, f.instruction_count)
        with open(f"{c.last_output_dir()}/injection_0001.json") as fh:
            assert json.load(fh)["observed"]["fault"]["cache_line"]["valid"] is True
    c.cleanup()


def test_the_dcache_is_off_in_the_template(tmp_path, monkeypatch, caplog):
    """The template's start.S writes MHCR 0x71 (the D-cache off): the
    golden measures it, and the warning and the refusal of the valid draw
    say the value it measured."""
    _dcache_package()
    c, golden, res = _controller(tmp_path, monkeypatch, family="cache_l1d", cache_lines="valid")
    assert res.trace["rtl"]["mhcr"] == {"reset": "0x108", "changes": [[1084, "0x179"]],
                                        "fim_init": "0x179", "end": "0x179", "de_window": "off"}
    assert "the program keeps the D-cache off (MHCR 0x179, DE 0" in caplog.text
    with pytest.raises(RTLSetupError, match=r"no line of the l1d cache is valid.*keeps the "
                                            r"D-cache off \(MHCR 0x179"):
        c.draw_faultlist(SeededPRNG(seed=1), 2, (res.fim_init_icount, res.total_instructions))
    c.cleanup()
    c, golden, res = _controller(tmp_path, monkeypatch, family="cache_l1d", cache_lines="all")
    drawn = c.draw_faultlist(SeededPRNG(seed=1), 2, (res.fim_init_icount, res.total_instructions))
    with open(tmp_path / "out" / "rtl_targets.json") as fh:
        record = json.load(fh)
    assert record["mhcr"]["de_window"] == "off" and "MHCR 0x179" in record["warning"]
    for f in drawn:
        got, _ = _run(c, golden, f.target_name, f.bit_position, f.instruction_count, "cache_l1d")
        assert got == Outcome.MASKED
    c.cleanup()


def test_the_result_is_read_through_the_dcache(tmp_path, monkeypatch, caplog):
    """sum with the D-cache on (MHCR 0x7F): `result` (155) is still in a
    dirty line at the end, where hfim-sim-rtl 0.7.0 read 0 from the RAM
    (fixtures/rtl/golden_sum_dcache_c906_0.7.0.json). The golden reads it
    through the D-cache, measures the MHCR and checks the D-cache's layout:
    no warning."""
    _dcache_package()
    c, golden, res = _controller(tmp_path, monkeypatch, family="cache_l1d", elf=DCACHE_ELF)
    rtl = res.trace["rtl"]
    assert res.observable_state["variables"]["result"]["value"] == 155
    assert rtl["mhcr"]["de_window"] == "on" and rtl["mhcr"]["fim_init"] == "0x17f"
    l1d = rtl["cache_trace"]["l1d"]
    assert l1d["check"]["valid"] == l1d["check"]["equal"] > 0 and l1d["check"]["dirty"] > 0
    assert l1d["check"]["stored"]["bytes"] == l1d["check"]["stored"]["equal"]
    assert l1d["layout"]["word_bits"] == 1 and len(l1d["layout"]["ways"]) == 8
    assert set(l1d["layout"]["memories"]) == {t.name for t in c._chosen}
    assert rtl_plan.dcache_warning(rtl) is None and "cache_l1d:" not in caplog.text
    c.cleanup()


def test_the_valid_dcache_draw_lands_on_lines_the_testbench_finds_valid(tmp_path, monkeypatch):
    """Each drawn row's line, byte, bit and dirty bit as the draw says
    (rtl_targets.json) are the testbench's own view when it writes the
    fault (cache_line)."""
    _dcache_package()
    c, golden, res = _controller(tmp_path, monkeypatch, family="cache_l1d", elf=DCACHE_ELF)
    drawn = c.draw_faultlist(SeededPRNG(seed=42), 8, (res.fim_init_icount, res.total_instructions))
    with open(tmp_path / "out" / "rtl_targets.json") as fh:
        record = json.load(fh)
    assert "warning" not in record and record["lines"]["check"]["equal"] > 0
    dirty = set()
    for f, row in zip(drawn, record["rows"]):
        _, run = _run(c, golden, f.target_name, f.bit_position, f.instruction_count, "cache_l1d")
        with open(f"{c.last_output_dir()}/injection_0001.json") as fh:
            line = json.load(fh)["observed"]["fault"]["cache_line"]
        assert line["cache"] == "l1d" and line["valid"] is True
        assert {k: line[k] for k in ("set", "way", "line", "byte", "bit", "dirty")} == \
            {k: row[k] for k in ("set", "way", "line", "byte", "bit", "dirty")}
        assert line["tag"] == row["tag"]
        dirty.add(row["dirty"])
    assert dirty == {True, False}
    c.cleanup()


def test_a_package_that_reads_the_ram_refuses_a_dcache_on_golden(tmp_path, monkeypatch):
    """The manifest without 0.8.0's keys, as 0.7.0's: cache_l1d valid has no
    layout and is refused at setup, and the golden of a program that turns
    the D-cache on is refused (its line trace shows the fills); with the
    D-cache off it runs as with hfim 1.24.0."""
    _dcache_package()
    with pytest.raises(RTLSetupError, match="gives no layout of the D-cache's lines"):
        _controller(tmp_path, monkeypatch, family="cache_l1d", as_070=True)
    with pytest.raises(RTLSetupError, match="the program turns openC906's D-cache on.*cannot "
                                            "tell whether the program cleans the D-cache"):
        _controller(tmp_path, monkeypatch, family="cache_l1i", elf=DCACHE_ELF, as_070=True)
    # A replay draws nothing: cache_l1d runs its rows, as with hfim 1.24.0,
    # unless the campaign states cache_lines: valid.
    _cache_package()
    install_native(tmp_path, monkeypatch)
    _as_070(tmp_path)
    row = ((1, 1300, f"{DDATA.format(0, 3)}[33]", 0),)
    new_controller(rtl_config(tmp_path, elf=ELF64, rows=row, arch="riscv64",
                              target_types=["cache_l1d"], target_elements=None)).cleanup()
    with pytest.raises(RTLSetupError, match="gives no layout of the D-cache's lines"):
        new_controller(rtl_config(tmp_path, elf=ELF64, rows=row, arch="riscv64",
                                  target_types=["cache_l1d"], target_elements=None,
                                  cache_lines="valid"))
    c, _, res = _controller(tmp_path, monkeypatch, family="cache_l1i", as_070=True)
    assert "mhcr" not in res.trace["rtl"]
    c.cleanup()


def test_picorv32_has_no_cache(tmp_path, monkeypatch):
    native_prefix()
    install_native(tmp_path, monkeypatch)
    for family in rtl_plan.CACHES:
        with pytest.raises(RTLSetupError, match="PicoRV32 has no cache"):
            new_controller(rtl_config(tmp_path, rows=None, target_types=[family],
                                      target_elements=None))


def _filling_cache(n_lines=8, step=1000):
    """A cache that fills one line every `step` cycles: line i is valid
    from cycle i x step to the end, so cycle c has c // step + 1 valid
    lines, 1 at the start and n_lines at the end."""
    end = n_lines * step - 1
    valid = {i: ((i * step, end, 0x100 + i),) for i in range(n_lines)}
    cells = ((("data", 0, 8),),)
    return rtl_plan.CacheLines(key="l1d", sets=n_lines, ways=1, tag_low_bit=12, line_bytes=1,
                               valid=valid, cells=cells), end


def _chi2(observed, expected):
    return sum((o - e) ** 2 / e for o, e in zip(observed, expected))


def test_a_valid_draw_weights_each_cycle_by_its_valid_lines():
    """Each (valid line, cycle) pair is equally likely (AUDIT 5.3): on a
    cache that fills from 1 to 8 lines, a cycle with k valid lines is drawn
    k times as often as one with a single line. Chi-square over the 8
    stretches of the fill (7 degrees of freedom, 24.32 at p = 0.001) and
    over the lines; hfim 1.25.1's draw (the cycle uniform, then a line
    valid at it) fails the same test by far."""
    lines, end = _filling_cache()
    n, step = 40000, 1000
    drawn = rtl_plan.draw_valid_lines(SeededPRNG(seed=11), n, lines, (0, end))
    pairs = sum(8 - i for i in range(8)) * step          # line i is valid for (8 - i) x step cycles
    by_stretch = [0] * 8
    by_line = [0] * 8
    for _, _, cycle, where in drawn:
        assert where["line"] <= cycle // step            # the line is valid at its cycle
        by_stretch[cycle // step] += 1
        by_line[where["line"]] += 1
    assert _chi2(by_stretch, [n * (k + 1) * step / pairs for k in range(8)]) < 24.32
    assert _chi2(by_line, [n * (8 - i) * step / pairs for i in range(8)]) < 24.32
    # The joint table: each (line, stretch) cell with the line valid holds
    # step of the pairs (36 cells, 35 degrees of freedom, 66.62 at p = 0.001).
    joint = {}
    for _, _, cycle, where in drawn:
        key = (where["line"], cycle // step)
        joint[key] = joint.get(key, 0) + 1
    cells = [(i, k) for k in range(8) for i in range(k + 1)]
    assert set(joint) <= set(cells)
    assert _chi2([joint.get(c, 0) for c in cells], [n * step / pairs] * len(cells)) < 66.62
    # hfim 1.25.1: the cycle uniform over the window, then a line valid at it.
    prng, old = SeededPRNG(seed=11), [0] * 8
    for _ in range(n):
        cycle = prng.randint(0, end)
        valid = lines.valid_at(cycle)
        valid[prng.randint(0, len(valid) - 1)]
        prng.randint(0, 7)
        old[cycle // step] += 1
    assert _chi2(old, [n * (k + 1) * step / pairs for k in range(8)]) > 1000


def test_a_valid_draw_refuses_ways_of_different_widths():
    lines, end = _filling_cache()
    lines = rtl_plan.CacheLines(key="l1d", sets=4, ways=2, tag_low_bit=12, line_bytes=1,
                                valid=lines.valid, cells=((("d", 0, 8),), (("d", 0, 16),)))
    with pytest.raises(rtl_plan.PlanRefused, match="different widths"):
        rtl_plan.draw_valid_lines(SeededPRNG(seed=1), 5, lines, (0, end))


def test_a_valid_draw_is_seeded_and_a_stuck_at_keeps_its_line_draw():
    lines, end = _filling_cache()
    assert rtl_plan.draw_valid_lines(SeededPRNG(seed=3), 50, lines, (0, end)) == \
        rtl_plan.draw_valid_lines(SeededPRNG(seed=3), 50, lines, (0, end))
    # A stuck-at: the window's first cycle, a line valid then, as before.
    perm = rtl_plan.draw_valid_lines(SeededPRNG(seed=3), 30, lines, (2500, end), permanent=True)
    assert {c for _, _, c, _ in perm} == {2500} and {w["line"] for *_, w in perm} == {0, 1, 2}
    prng, want = SeededPRNG(seed=3), []
    for _ in range(30):
        line = [0, 1, 2][prng.randint(0, 2)]
        want.append((line, prng.randint(0, 7)))
    assert [(w["line"], b) for _, b, _, w in perm] == want
