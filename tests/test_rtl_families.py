# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The fault families of the RTL backend at load: register (x1..x31),
flop (RTL only) and memory are accepted; every other fault target is
refused with its reason and the family that reaches the same state, and
flop is refused on every other backend."""
import pytest
import yaml

from fim.core import rtl_plan
from fim.core.configuration import schema
from fim.utils.config import ConfigValidationError, load_config

BASE = {"simulator": "hfim-sim-rtl@0.6.0", "simulator_backend": "rtl",
        "fault_model": "single_bit_flip",
        "observable_outputs": {"comparison": "exact", "variables": [{"name": "result"}]}}

# Each fault target RTL has no family for: what its message must say
# (the reason, then the alternative it points to).
REFUSED = {
    "csr": ("a CSR is a group of flip-flops", "fault: flop"),
    "cache_l1d": ("draw over their valid lines is not on RTL yet", "fault: memory"),
    "cache_l1i": ("draw over their valid lines is not on RTL yet", "fault: memory"),
    "cache_l2": ("neither design has an L2 cache", "fault: memory"),
    "dram": ("no DRAM device or error model", "fault: memory"),
    "phys_reg": ("neither design renames registers", "fault: register (x1..x31)"),
    "rename_map": ("neither design renames registers", "fault: flop"),
    "rob": ("has a reorder buffer", "fault: flop"),
    "lsq": ("not a gem5 queue", "fault: flop"),
    "branch_pred": ("BHT) is a memory of the design", "fault: flop"),
    "cache_tag": ("cache tags are memories of the design", "fault: flop"),
    "coherence": ("one core and no coherence protocol", "fault: memory"),
    "tlb": ("JTLB) is state of the design", "fault: flop"),
    "ecc_parity_l1d": ("has check bits on its caches", "fault: flop"),
    "ecc_parity_l1i": ("has check bits on its caches", "fault: flop"),
    "ecc_parity_l2": ("an L2 cache or check bits", "fault: memory"),
    "cache_tag_parity": ("check bits on its cache tags", "fault: flop"),
    "ruby_mshr": ("Ruby is gem5's memory system", "fault: memory"),
    "ruby_tbe": ("Ruby is gem5's memory system", "fault: memory"),
    "ruby_directory": ("Ruby is gem5's memory system", "fault: memory"),
    "ruby_message_buffer": ("Ruby is gem5's memory system", "fault: memory"),
    "nvm_tags": ("no non-volatile memory", "fault: memory"),
}


def test_every_fault_target_is_a_family_or_refused():
    assert set(REFUSED) == set(rtl_plan.UNSUPPORTED)
    assert set(REFUSED) | set(rtl_plan.FAMILIES) == set(schema.FAULT_TARGETS)


@pytest.mark.parametrize("target", sorted(REFUSED))
def test_an_unsupported_family_is_refused_with_its_reason_and_alternative(target):
    why, instead = REFUSED[target]
    with pytest.raises(rtl_plan.PlanRefused) as e:
        rtl_plan.check_config(dict(BASE, fault_target=target, target_types=[target]))
    text = str(e.value)
    assert f"fault: {target} is not on the RTL backend: " in text
    reason, alternative = text.split(f"fault: {target} is not on the RTL backend: ")[1].split(
        ". Instead, ", 1)
    assert why in reason and instead in alternative


def _load(tmp_path, **cfg):
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump(dict({"benchmark": "sum", "seed": 1, "num_injections": 2,
                                         "timeout": 10, "fault_model": "single_bit_flip"}, **cfg)))
    return load_config(str(path))


def test_the_load_refuses_an_unsupported_family_on_rtl(tmp_path):
    with pytest.raises(ConfigValidationError, match="fault: tlb is not on the RTL backend"):
        _load(tmp_path, **dict(BASE, fault="tlb"))


@pytest.mark.parametrize("backend", ["qemu", "gem5", "ovp", "hardware"])
def test_flop_exists_only_on_rtl(tmp_path, backend):
    with pytest.raises(ConfigValidationError,
                       match="fault: flop exists only on simulator_backend: rtl"):
        _load(tmp_path, simulator_backend=backend, fault="flop", target_elements=["all"])


@pytest.mark.parametrize("name,needle", [
    ("all", "use fault: flop with target_elements: [all]"),
    ("pc", "pc is not a register campaign on RTL yet"),
    ("f3", "f3 is not a register campaign on RTL yet"),
    ("fa0", "fa0 is not a register campaign on RTL yet"),
    ("x0", "x0 is hardwired to zero"),
    ("zero", "x0 is hardwired to zero"),
    ("cpuregs[3]", "'cpuregs[3]' is a state element of the design"),
    ("x_cpu_top.x_aq_top_0.retire_vld", "is a state element of the design"),
    ("x32", "is a state element of the design"),
])
def test_a_register_campaign_names_x1_to_x31(name, needle):
    with pytest.raises(rtl_plan.PlanRefused) as e:
        rtl_plan.check_config(dict(BASE, target_types=["register"], target_registers=[name]))
    assert needle in str(e.value)


def test_registers_by_number_and_abi_name():
    rtl_plan.check_config(dict(BASE, target_types=["register"],
                               target_registers=["x1", "x31", "sp", "a0", "s11", "t6", "fp"]))
    assert [rtl_plan.register_name(n) for n in ("ra", "s0", "fp", "a7", "s2", "t3", "x9")] == \
        ["x1", "x8", "x8", "x17", "x18", "x28", "x9"]


def test_a_register_campaign_without_target_registers_is_refused_at_load(tmp_path):
    # auto_registers picks registers from the ELF on QEMU and gem5; on RTL
    # it left target_registers empty and the setup blamed pruning.
    with pytest.raises(ConfigValidationError,
                       match="auto_registers picks them from the ELF on QEMU and gem5 only"):
        _load(tmp_path, **dict(BASE, fault="register", auto_registers=True))
    with pytest.raises(rtl_plan.PlanRefused, match="it names none"):
        rtl_plan.select_registers([rtl_plan.Target("cpuregs[2]", 32, arch_reg="x2")], [])


def test_a_flop_campaign_names_its_elements(tmp_path):
    rtl_plan.check_config(dict(BASE, target_types=["flop"],
                               target_elements=["all", "cpuregs", "reg_pc", "*x_aq_lsu*"]))
    with pytest.raises(rtl_plan.PlanRefused, match="target_elements: a flop campaign names"):
        rtl_plan.check_config(dict(BASE, target_types=["flop"]))
    with pytest.raises(rtl_plan.PlanRefused, match="'a b' is not a state element name"):
        rtl_plan.check_config(dict(BASE, target_types=["flop"], target_elements=["a b"]))
    # One campaign, one family: target_registers is the register family's.
    with pytest.raises(ConfigValidationError, match="fault: flop does not use these keys: "
                                                    "target_registers"):
        _load(tmp_path, **dict(BASE, fault="flop", target_elements=["all"],
                               target_registers=["x5"]))


def test_bit_width_and_several_bits_are_memory_keys():
    rtl_plan.check_config(dict(BASE, target_types=["memory"], bit_width=8, multi_bit_count=2,
                               prune_unread_memory=True))
    for family in ("flop", "register"):
        with pytest.raises(rtl_plan.PlanRefused) as e:
            rtl_plan.check_config(dict(BASE, target_types=[family], target_elements=["all"],
                                       bit_width=8, multi_bit_count=2, prune_unread_memory=True))
        for needle in ("bit_width", "multi_bit_count", "prune_unread_memory: only a memory"):
            assert needle in str(e.value)
