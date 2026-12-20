# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The pruned RTL targets: dead by parameter (the package's targets.json,
from its committed designs/picorv32/dead.txt) and never read by the golden
(the testbench's --read-trace), out of the seeded draw unless the campaign
states include_pruned_targets."""
import json
import re
import shutil
import subprocess

import pytest

from fim.core import rtl_plan
from fim.core import rtl_protocol as P
from fim.utils.prng import SeededPRNG
from tests.rtl_support import (SUM_ELF, golden_dir_from, install_native, native_prefix,
                               new_controller, package_checkout, rtl_config)

T = rtl_plan.Target
TARGETS = [T("cpuregs[2]", 32, "memory_word"), T("cpuregs[3]", 32, "memory_word"),
           T("flag", 1), T("irq_mask", 32, dead=tuple(range(32))), T("reg_pc", 32)]
PLAIN = [T(t.name, t.width, t.element) for t in TARGETS]
EVERY = frozenset(rtl_plan.PRUNE_REASONS)
# What sum (tests/fixtures/rtl/sum_riscv32.elf) never reads.
SUM_NEVER_READ = [f"cpuregs[{i}]" for i in (3, 7, 9, 11, 17, 18, 19, 20, 22, 23, 24, 25, 26,
                                            27, 29, 30)] + ["count_cycle", "count_instr"]


def _draw(targets, seed=42, n=300):
    return rtl_plan.draw(SeededPRNG(seed=seed), n, targets, (63, 850))


def test_parse_targets_reads_the_dead_tags():
    text = json.dumps([
        {"name": "reg_pc", "width": 32, "kind": "flop"},
        {"name": "irq_mask", "width": 32, "kind": "flop", "dead": "param"},
        {"name": "half", "width": 8, "kind": "flop", "dead": "param", "dead_bits": [4, 5, 6, 7]},
        {"name": "other", "width": 4, "kind": "flop", "dead": "unknown-reason"}])
    targets = {t.name: t for t in rtl_plan.parse_targets(text)[0]}
    assert targets["reg_pc"].dead == () and targets["other"].dead == ()
    assert targets["irq_mask"].dead == tuple(range(32))
    assert targets["half"].dead == (4, 5, 6, 7)


def test_the_default_draw_leaves_the_pruned_targets_out():
    kept, pruned = rtl_plan.prune(TARGETS, ["cpuregs[3]"], frozenset())
    assert [t.name for t in kept] == ["cpuregs[2]", "flag", "reg_pc"]
    assert pruned == [{"name": "cpuregs[3]", "why": "never_read", "bits": "all"},
                      {"name": "irq_mask", "why": "dead_by_parameter", "bits": "all"}]
    assert {name for name, _, _ in _draw(kept)} == {"cpuregs[2]", "flag", "reg_pc"}


def test_with_every_reason_included_the_draw_is_the_unpruned_one():
    """include_pruned_targets: true draws exactly what a core without pruning
    draws from the same targets and seed."""
    kept, pruned = rtl_plan.prune(TARGETS, ["cpuregs[3]"], EVERY)
    assert pruned == [] and kept == TARGETS
    assert _draw(kept) == _draw(PLAIN)
    assert rtl_plan.include_pruned(True) == EVERY


def test_one_reason_takes_back_only_its_targets():
    kept, _ = rtl_plan.prune(TARGETS, ["cpuregs[3]"], frozenset({"never_read"}))
    assert "cpuregs[3]" in {t.name for t in kept} and "irq_mask" not in {t.name for t in kept}
    kept, _ = rtl_plan.prune(TARGETS, ["cpuregs[3]"], frozenset({"dead_by_parameter"}))
    assert "irq_mask" in {t.name for t in kept} and "cpuregs[3]" not in {t.name for t in kept}
    # A golden without a read trace prunes nothing as never read.
    kept, pruned = rtl_plan.prune(TARGETS, None, frozenset())
    assert [p["why"] for p in pruned] == ["dead_by_parameter"]


def test_a_partly_dead_target_draws_its_live_bits_only():
    kept, pruned = rtl_plan.prune([T("half", 8, dead=(4, 5, 6, 7)), T("flag", 1)], None,
                                  frozenset())
    assert pruned == [{"name": "half", "why": "dead_by_parameter", "bits": [4, 5, 6, 7]}]
    assert kept[0].live == (0, 1, 2, 3)
    bits = {bit for name, bit, _ in _draw(kept, n=2000) if name == "half"}
    assert bits == {0, 1, 2, 3}


def test_a_draw_with_every_target_pruned_is_refused():
    kept, _ = rtl_plan.prune([T("irq_mask", 32, dead=tuple(range(32)))], None, frozenset())
    with pytest.raises(rtl_plan.PlanRefused, match="include_pruned_targets: true"):
        _draw(kept)


@pytest.mark.parametrize("value,ok", [(None, True), (False, True), (True, True),
                                      (["never_read"], True), ("dead_by_parameter", True),
                                      (["dead"], False), (3, False)])
def test_include_pruned_targets_is_checked(value, ok):
    cfg = {"simulator": "hfim-sim-rtl@0.3.0", "simulator_backend": "rtl",
           "target_types": ["register"], "fault_model": "single_bit_flip",
           "observable_outputs": {"variables": [{"name": "result"}]},
           "include_pruned_targets": value}
    if ok:
        rtl_plan.check_config(cfg)
    else:
        with pytest.raises(rtl_plan.PlanRefused, match="include_pruned_targets"):
            rtl_plan.check_config(cfg)


# -- the package -------------------------------------------------------------

def _dead_txt():
    path = package_checkout() / "designs" / "picorv32" / "dead.txt"
    if not path.is_file():
        pytest.skip(f"{path} absent: the checkout predates hfim-sim-rtl 0.3.0")
    return {line.split()[0]: line.split()[1:] for line in path.read_text().splitlines()
            if line.strip() and not line.startswith("#")}


def test_the_native_target_list_tags_what_dead_txt_lists():
    dead = _dead_txt()
    targets = rtl_plan.parse_targets(
        (native_prefix() / "share" / "picorv32" / "targets.json").read_text())[0]
    tagged = {t.name: t for t in targets if t.dead}
    assert set(tagged) == set(dead) & {t.name for t in targets}
    for name, t in tagged.items():
        width, bits = dead[name]
        listed = [b for part in bits.split(",") for b in range(
            int(part.split("-")[0]), int(part.split("-")[-1]) + 1)]
        assert int(width) == t.width and t.dead == tuple(listed)
    # IRQ and PCPI state are dead with ENABLE_IRQ=0 and no PCPI; the
    # datapath is not.
    assert {"irq_mask", "irq_pending", "timer", "eoi", "pcpi_valid", "pcpi_insn"} <= set(tagged)
    assert not {"reg_pc", "cpu_state", "count_cycle", "mem_addr"} & set(tagged)


def test_dead_txt_is_what_yosys_gives():
    """scripts/dead_elements.sh --check reruns Yosys in its pinned image and
    diffs. Runs only where docker has that image (it is not pulled here)."""
    script = package_checkout() / "scripts" / "dead_elements.sh"
    if not script.is_file():
        pytest.skip("the checkout predates hfim-sim-rtl 0.3.0")
    ref = re.search(r"^YOSYS_IMAGE=(\S+)", script.read_text(), re.M).group(1)
    if shutil.which("docker") is None or subprocess.run(
            ["docker", "image", "inspect", ref], capture_output=True).returncode != 0:
        pytest.skip(f"needs docker and the image {ref}")
    got = subprocess.run([str(script), "--check"], capture_output=True, text=True, timeout=600)
    assert got.returncode == 0, got.stdout[-2000:] + got.stderr[-2000:]


def _tb(**kw):
    binary = str(native_prefix() / "bin" / "hfim-rtl-picorv32")
    return P.run(P.argv(None, binary, str(SUM_ELF), max_cycles=8510, init_addr=0x64,
                        observe=[(0x2E4, 4)], **kw), timeout=60)


def test_the_read_trace_of_the_sum_golden():
    record = _tb(read_trace=True).record
    assert record["read_trace"] == {"elements": ["cpuregs", "count_cycle", "count_instr"],
                                    "never_read": SUM_NEVER_READ}
    # Without the option the record is the protocol-1 record of 0.2.0.
    assert "read_trace" not in _tb().record


@pytest.mark.parametrize("target", SUM_NEVER_READ)
def test_a_fault_on_a_target_the_golden_never_reads_changes_nothing(target):
    golden = dict(_tb().record, fault=None)
    width = 64 if target.startswith("count_") else 32
    for bit in (0, width - 1):
        for cycle, model in ((63, "stuck1"), (400, "bitflip"), (849, "bitflip")):
            run = _tb(fault=(target, bit, cycle, model))
            assert run.fault["applied"] and dict(run.record, fault=None) == golden


def test_the_controller_draws_without_the_pruned_targets(tmp_path, monkeypatch):
    install_native(tmp_path, monkeypatch)
    out = {}
    for include in (False, True):
        (tmp_path / str(include)).mkdir()
        cfg = rtl_config(tmp_path / str(include), rows=None, target_registers=["all"],
                         include_pruned_targets=include)
        c = new_controller(cfg)
        _, res = golden_dir_from(c, tmp_path / str(include))
        assert res.trace["rtl"]["read_trace"]["never_read"] == SUM_NEVER_READ
        c.set_golden_trace(res.trace["rtl"])
        drawn = c.draw_faultlist(SeededPRNG(seed=42), 200, (63, 851))
        record = json.loads((tmp_path / str(include) / "out" / "rtl_targets.json").read_text())
        out[include] = ([(f.target_name, f.bit_position, f.instruction_count) for f in drawn],
                        record, c)
    rows, record, c = out[False]
    pruned = {p["name"] for p in record["pruned"]}
    assert pruned == set(SUM_NEVER_READ) | {t.name for t in c._targets if t.dead}
    assert not pruned & {name for name, _, _ in rows}
    assert record["bits"] == sum(t.width for t in c._targets if t.name not in pruned)
    # include_pruned_targets: true is the draw over every target, unpruned.
    rows, record, c = out[True]
    assert record["pruned"] == [] and record["bits"] == sum(t.width for t in c._targets)
    plain = [T(t.name, t.width, t.element) for t in c._targets]
    assert rows == rtl_plan.draw(SeededPRNG(seed=42), 200, plain, (63, 850))
