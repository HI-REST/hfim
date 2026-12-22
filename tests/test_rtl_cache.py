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


def test_a_valid_draw_of_the_dcache_says_it_is_off():
    lines = rtl_plan.cache_lines(TRACE, "cache_l1d", rtl_plan.select_cache(_targets(), "cache_l1d"),
                                 999)
    with pytest.raises(rtl_plan.PlanRefused) as e:
        rtl_plan.draw_valid_lines(SeededPRNG(seed=1), 2, lines, (0, 999))
    assert "no line of the l1d cache is valid" in str(e.value)
    assert "turns openC906's D-cache off" in str(e.value) and "cache_lines: all" in str(e.value)
    with pytest.raises(rtl_plan.PlanRefused, match="the golden has no line trace"):
        rtl_plan.cache_lines(None, "cache_l1i", [], 9)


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


def _controller(tmp_path, monkeypatch, family="cache_l1i", **over):
    _cache_package()
    install_native(tmp_path, monkeypatch)
    cfg = rtl_config(tmp_path, elf=ELF64, rows=None, arch="riscv64", target_types=[family],
                     target_elements=None, **over)
    c = new_controller(cfg)
    golden, res = golden_dir_from(c, tmp_path, elf=ELF64)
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
    # RAM's bytes at the end (the layout's check); the D-cache is off.
    assert trace["l1i"]["events"] == [[1097, 0, 1, "0x80000"], [1135, 2, 1, "0x80000"],
                                      [1675, 4, 1, "0x80000"]]
    assert trace["l1i"]["check"] == {"valid": 3, "equal": 3}
    assert trace["l1d"]["events"] == [] and trace["l1d"]["layout"] is None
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


def test_the_dcache_is_off_in_the_template(tmp_path, monkeypatch):
    c, golden, res = _controller(tmp_path, monkeypatch, family="cache_l1d", cache_lines="valid")
    with pytest.raises(RTLSetupError, match="no line of the l1d cache is valid"):
        c.draw_faultlist(SeededPRNG(seed=1), 2, (res.fim_init_icount, res.total_instructions))
    c.cleanup()
    c, golden, res = _controller(tmp_path, monkeypatch, family="cache_l1d", cache_lines="all")
    drawn = c.draw_faultlist(SeededPRNG(seed=1), 2, (res.fim_init_icount, res.total_instructions))
    for f in drawn:
        got, _ = _run(c, golden, f.target_name, f.bit_position, f.instruction_count, "cache_l1d")
        assert got == Outcome.MASKED
    c.cleanup()


def test_picorv32_has_no_cache(tmp_path, monkeypatch):
    native_prefix()
    install_native(tmp_path, monkeypatch)
    for family in rtl_plan.CACHES:
        with pytest.raises(RTLSetupError, match="PicoRV32 has no cache"):
            new_controller(rtl_config(tmp_path, rows=None, target_types=[family],
                                      target_elements=None))
