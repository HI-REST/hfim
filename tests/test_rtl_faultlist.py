# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""RTL targets and fault lists: the target list from the package image, the
seeded draw (uniform per bit and per cycle), and the CSV replay."""
import csv
import subprocess
from collections import Counter
from pathlib import Path

import pytest

from fim.campaigns.base_campaign import FaultSpec
from fim.core import rtl_plan, rtl_protocol
from fim.utils.prng import SeededPRNG
from tests.rtl_support import image, manifest

FIX = Path(__file__).parent / "fixtures" / "rtl"
TARGETS = [rtl_plan.Target("flag", 1), rtl_plan.Target("cpuregs[2]", 32, arch_reg="x2"),
           rtl_plan.Target("cpuregs[10]", 32, arch_reg="x10"), rtl_plan.Target("reg_pc", 32)]


def _csv(tmp_path, name, seed, n=50):
    faults = rtl_plan.draw(SeededPRNG(seed=seed), n, sorted(TARGETS, key=rtl_plan._order), (5, 741))
    path = tmp_path / name
    rtl_plan.write_csv(str(path), faults)
    return path


def test_same_seed_same_list_byte_for_byte(tmp_path):
    a, b = _csv(tmp_path, "a.csv", 42), _csv(tmp_path, "b.csv", 42)
    assert a.read_bytes() == b.read_bytes()
    assert _csv(tmp_path, "c.csv", 43).read_bytes() != a.read_bytes()


def test_the_draw_is_uniform_per_bit_and_per_cycle():
    faults = rtl_plan.draw(SeededPRNG(seed=1), 20000, TARGETS, (0, 9))
    per_target = Counter(name for name, _, _ in faults)
    # 97 bits: a 1-bit flag gets 1/97 of the draws, a 32-bit register 32/97.
    assert abs(per_target["flag"] / 20000 - 1 / 97) < 0.004
    assert abs(per_target["reg_pc"] / 20000 - 32 / 97) < 0.015
    cycles = Counter(c for _, _, c in faults)
    assert set(cycles) == set(range(10)) and max(cycles.values()) / min(cycles.values()) < 1.15
    assert all(0 <= bit < 32 for _, bit, _ in faults)


def test_the_csv_is_what_the_hfim_replay_reads(tmp_path):
    path = _csv(tmp_path, "f.csv", 7, n=5)
    rows = list(csv.DictReader(open(path)))
    specs = [FaultSpec.from_csv_row(r) for r in rows]
    assert [s.index for s in specs] == [0, 1, 2, 3, 4]
    assert all(s.target_type == "flop" for s in specs)
    assert rtl_plan.check_replay(specs, TARGETS, 741) == []


def test_a_register_list_names_xn_and_replays():
    """A register campaign's rows name the ISA register, as QEMU's do, and
    replay by it; the state element is the one tagged with it."""
    chosen = rtl_plan.select_registers(TARGETS, ["a0", "x2"])
    assert [t.name for t in chosen] == ["cpuregs[2]", "cpuregs[10]"]
    assert rtl_plan.select_registers(TARGETS, ["sp"]) == [TARGETS[1]]
    with pytest.raises(rtl_plan.PlanRefused, match="x11 is held by no state element"):
        rtl_plan.select_registers(TARGETS, ["a1"])
    with pytest.raises(rtl_plan.PlanRefused, match="tags no state element"):
        rtl_plan.select_registers([rtl_plan.Target("cpuregs[2]", 32)], ["x2"])
    rows = [FaultSpec(0, 10, "register", "x10", 31), FaultSpec(1, 10, "register", "cpuregs[2]", 0),
            FaultSpec(2, 10, "register", "x5", 0), FaultSpec(3, 10, "flop", "reg_pc", 0)]
    problems = rtl_plan.check_replay(rows, TARGETS, 741, rtl_plan.REGISTER)
    assert len(problems) == 3 and not any("injection 1:" in p for p in problems)
    assert "'cpuregs[2]' is not an ISA register" in problems[0]
    assert "a flop row in a fault: register campaign" in problems[2]


def test_target_elements_take_names_files_and_globs():
    regs = rtl_plan.select(TARGETS, ["cpuregs[*]"])
    assert [t.name for t in regs] == ["cpuregs[2]", "cpuregs[10]"]
    # Brackets are literal, so cpuregs[1?] is a word index of two digits.
    assert [t.name for t in rtl_plan.select(TARGETS, ["cpuregs[1?]"])] == ["cpuregs[10]"]
    assert [t.name for t in rtl_plan.select(TARGETS, ["*pc", "flag"])] == ["flag", "reg_pc"]
    with pytest.raises(rtl_plan.PlanRefused, match=r"target_elements: x_\* names no state"):
        rtl_plan.select(TARGETS, ["x_*"])


def test_the_memory_draw_is_aligned_inside_the_window():
    faults = rtl_plan.draw_memory(SeededPRNG(seed=5), 4000, (0x1002, 0x1100), 4, 32, (10, 19))
    addrs = Counter(a for a, _, _ in faults)
    assert min(addrs) == 0x1004 and max(addrs) == 0x10fc and all(a % 4 == 0 for a in addrs)
    assert len(addrs) == 63 and all(len(b) == 1 and 0 <= b[0] < 32 for _, b, _ in faults)
    assert {c for _, _, c in faults} == set(range(10, 20))
    multi = rtl_plan.draw_memory(SeededPRNG(seed=5), 50, (0, 64), 8, 64, (0, 9), multi_bit_count=3)
    assert all(len(set(b)) == 3 and list(b) == sorted(b) for _, b, _ in multi)
    stuck = rtl_plan.draw_memory(SeededPRNG(seed=5), 20, (0, 64), 8, 64, (7, 90), permanent=True)
    assert {c for _, _, c in stuck} == {7}


def test_unread_memory_is_pruned_only_when_asked():
    trace = {"word": 8, "reads": [[0x80000000, 1, 5], [0x80000010, 2, 9]]}
    unread = rtl_plan.unread_accesses(trace, (0x80000000, 0x80000020), 4)
    assert unread == {0x80000008, 0x8000000c, 0x80000018, 0x8000001c}
    faults = rtl_plan.draw_memory(SeededPRNG(seed=1), 200, (0x80000000, 0x80000020), 4, 32, (0, 9),
                                  unread=unread)
    assert {a for a, _, _ in faults} == {0x80000000, 0x80000004, 0x80000010, 0x80000014}
    assert rtl_plan.unread_accesses(None, (0, 8), 4) is None
    with pytest.raises(rtl_plan.PlanRefused, match="reads no word"):
        rtl_plan.draw_memory(SeededPRNG(seed=1), 1, (0, 8), 4, 32, (0, 9), unread={0, 4})


def test_a_memory_list_writes_addresses_and_replays(tmp_path):
    faults = [(0x2e4, (3,), 300), (0x2e8, (1, 9), 301)]
    path = tmp_path / "m.csv"
    rtl_plan.write_csv(str(path), faults, rtl_plan.MEMORY)
    specs = [FaultSpec.from_csv_row(r, 32) for r in csv.DictReader(open(path))]
    assert [(s.target_type, s.target_name, s.bit_positions) for s in specs] == [
        ("memory", "0x2e4", None), ("memory", "0x2e8", [1, 9])]
    assert rtl_plan.check_replay(specs, TARGETS, 741, rtl_plan.MEMORY, (0, 0x20000), 4) == []
    bad = [FaultSpec(0, 1, "memory", "0x2e6", 0), FaultSpec(1, 1, "memory", "0x20000", 0),
           FaultSpec(2, 1, "memory", "0x0", 32), FaultSpec(3, 1, "flop", "reg_pc", 0)]
    problems = rtl_plan.check_replay(bad, TARGETS, 741, rtl_plan.MEMORY, (0, 0x20000), 4)
    assert len(problems) == 4 and "not aligned" in problems[0] and "not aligned" in problems[1]
    assert "inside the 4-byte access" in problems[2]


def test_select_by_name_and_by_register_file():
    assert [t.name for t in rtl_plan.select(TARGETS, ["cpuregs"])] == ["cpuregs[2]", "cpuregs[10]"]
    assert [t.name for t in rtl_plan.select(TARGETS, ["reg_pc"])] == ["reg_pc"]
    assert rtl_plan.select(TARGETS, ["all"]) == TARGETS
    with pytest.raises(rtl_plan.PlanRefused, match="nope"):
        rtl_plan.select(TARGETS, ["nope"])


def test_check_replay_names_every_bad_row():
    rows = [FaultSpec(0, 10, "flop", "reg_pc", 32), FaultSpec(1, 741, "flop", "flag", 0),
            FaultSpec(2, 1, "flop", "x10", 0), FaultSpec(3, 1, "memory", "0x10", 0)]
    problems = rtl_plan.check_replay(rows, TARGETS, 741)
    assert len(problems) == 4
    # cycle 741 is the golden's exit write: no fault lands there
    assert "bit 32 outside reg_pc" in problems[0] and "cycle 741 outside" in problems[1]


# -- with the package image -------------------------------------------------

def _image_targets():
    ref = image()
    path = manifest()["archs"]["riscv32"]["targets"]
    path = str(Path(manifest()["runtime"]["docker"]["root"]) / path)   # under the image's root
    text = subprocess.run(["docker", "run", "--rm", "--name", rtl_protocol.container_name(),
                           ref, "cat", path], capture_output=True, text=True, check=True).stdout
    sums = subprocess.run(["docker", "run", "--rm", "--name", rtl_protocol.container_name(),
                           ref, "cat", str(Path(path).parent / "SHA256SUMS")],
                          capture_output=True, text=True, check=True).stdout
    return text, sums, ref


def test_the_image_lists_the_state_elements_with_a_hash():
    text, sums, _ = _image_targets()
    targets, digest = rtl_plan.parse_targets(text)
    assert f"{digest}  targets.json" in sums
    names = {t.name for t in targets}
    assert {"reg_pc", "reg_next_pc", "cpuregs[1]", "cpuregs[31]", "cpu_state"} <= names
    # x0 is read as 0 and never written: no target.
    assert "cpuregs[0]" not in names
    # Combinational logic and debug-only registers are not targets.
    assert not {"alu_out", "next_pc", "dbg_insn_addr", "q_ascii_instr"} & names
    assert {t.width for t in targets if t.name.startswith("cpuregs[")} == {32}
    assert len([t for t in targets if t.name.startswith("cpuregs[")]) == 31


def test_a_replayed_faultlist_gives_the_same_results_row_by_row(tmp_path):
    text, _, ref = _image_targets()
    targets, _ = rtl_plan.parse_targets(text)
    binary = manifest()["runtime"]["docker"]["binary"]["riscv32"]
    chosen = rtl_plan.select(targets, ["cpuregs", "reg_pc", "reg_next_pc", "cpu_state"])
    faults = rtl_plan.draw(SeededPRNG(seed=3), 12, chosen, (0, 741))
    program = str(FIX / "sum.hex")

    def outcome(target, bit, cycle):
        r = rtl_protocol.run(rtl_protocol.argv(ref, binary, program, max_cycles=7410,
                                               fault=(target, bit, cycle, "bitflip")), timeout=60)
        return r.record

    first = [outcome(*f) for f in faults]
    path = tmp_path / "faultlist.csv"
    rtl_plan.write_csv(str(path), faults)
    specs = [FaultSpec.from_csv_row(r) for r in csv.DictReader(open(path))]
    again = [outcome(s.target_name, s.bit_position, s.instruction_count) for s in specs]
    assert again == first
    assert len({r["status"] for r in first}) >= 1
