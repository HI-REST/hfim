# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""`.stack-live` on QEMU with several harts: the window comes from the sp of
the hart that takes the fault, and only one declared shared stack makes
[sp, top) that hart's own.

GDB stops on the hart that reached the breakpoint. sp was read there, before
the target hart was selected, so with target_core another hart the address
came from the wrong stack pointer.
"""

import pytest
import yaml

from fim.campaigns.base_campaign import CampaignExecutionError, CampaignSetupError
from fim.campaigns.memory_campaign import MemoryCampaign, fold_into_live_stack
from fim.utils.config import ConfigValidationError, load_config, validate_config
from fim.utils.elf_parser import ELFParser
from fim.utils.prng import SeededPRNG
from tests.ovp_support import FIX

ELF = FIX / "slwitness" / "slwitness.elf"            # one [__stack_bottom, __stack_top)
PAIRS_ELF = FIX / "spwitness" / "spwitness_pairs.elf"  # two recognised pairs
BOTTOM, TOP = 0x80000170, 0x80004170
SP = {0: TOP - 32, 1: TOP - 96, 2: TOP - 160}
DECL = {"bottom": "__stack_bottom", "top": "__stack_top", "harts": [0, 1, 2]}
PLACEHOLDER = "0x80000178"


class Gdb:
    """Stopped on hart 0, as after a breakpoint hart 0 reached."""

    def __init__(self, sp=SP):
        self.hart, self.sp, self.selected = 0, sp, []

    def is_connected(self):
        return True

    def select_hart(self, hart, cluster=0):
        self.hart = hart
        self.selected.append(hart)

    def read_register(self, name):
        assert name == "sp"
        return self.sp[self.hart]


def _campaign(tmp_path, elf=ELF, sp=SP, **over):
    cfg = dict(benchmark="slwitness", seed=3, num_injections=4, num_cores=3, target_core=1,
               inject_at_symbol="probe_h0", target_types=["memory"], section=".stack-live",
               memory_access_size=8, injection_mode="breakpoint", fault_model="single_bit_flip",
               timeout=30, stack_live_shared_reservation=DECL)
    cfg.update(over)
    path = tmp_path / "c.yaml"
    path.write_text(yaml.safe_dump({k: v for k, v in cfg.items() if v is not None}))
    c = MemoryCampaign(str(path))
    c.elf_path, c.elf_parser, c.gdb = str(elf), ELFParser(str(elf)), Gdb(sp)
    c.prng = SeededPRNG(3)
    return c


def _live(c):
    """What setup() does for .stack-live, and then one stop."""
    low, size = c.elf_parser.get_stack_region()
    c._stack_top = low + size
    c._check_shared_reservation(low, low + size)
    return c._post_breakpoint_retarget("memory", PLACEHOLDER)


@pytest.mark.parametrize("target_core, row_core, hart", [
    (1, None, 1),            # the campaign's own
    (0, None, 0),
    ("random", 2, 2),        # the hart the row drew
    ([1, 2], 2, 2),
])
def test_the_window_is_the_target_harts(tmp_path, target_core, row_core, hart):
    c = _campaign(tmp_path, target_core=target_core)
    c._spec_target_core = row_core
    expected = fold_into_live_stack(SP[hart], TOP, 8, PLACEHOLDER, None)
    # the harts' windows give different addresses, so the address tells them apart
    assert len({fold_into_live_stack(sp, TOP, 8, PLACEHOLDER, None) for sp in SP.values()}) == 3
    c._stack_top = TOP
    assert c._post_breakpoint_retarget("memory", PLACEHOLDER) == ("memory", hex(expected))
    assert c.gdb.selected == [hart]


def test_one_core_selects_nothing_and_draws_as_before(tmp_path):
    c = _campaign(tmp_path, num_cores=None, target_core=None, stack_live_shared_reservation=None)
    assert _live(c) == ("memory", hex(fold_into_live_stack(SP[0], TOP, 8, PLACEHOLDER, None)))
    assert c.gdb.selected == []


def test_an_sp_outside_the_shared_stack_is_not_folded(tmp_path):
    c = _campaign(tmp_path, sp={0: SP[0], 1: BOTTOM - 0x100})
    with pytest.raises(CampaignExecutionError, match="infrastructure failure: the target hart's sp"):
        _live(c)


def test_the_declaration_is_the_elfs_one_stack(tmp_path):
    assert _live(_campaign(tmp_path)) is not None
    with pytest.raises(CampaignSetupError, match="does not have"):
        _live(_campaign(tmp_path, stack_live_shared_reservation=dict(DECL, bottom="nope")))
    with pytest.raises(CampaignSetupError, match="is not the one stack region"):
        _live(_campaign(tmp_path, stack_live_shared_reservation=dict(DECL, bottom="obs")))
    with pytest.raises(CampaignSetupError, match="recognised pairs"):
        _live(_campaign(tmp_path, elf=PAIRS_ELF))


def _validate(tmp_path, **over):
    """As a campaign loads it (load_config spreads `section`)."""
    cfg = dict(benchmark="t", seed=3, num_injections=4, num_cores=3, target_core=1,
               target_types=["memory"], section=".stack-live", memory_access_size=8,
               injection_mode="breakpoint", fault_model="single_bit_flip", timeout=30)
    cfg.update(over)
    path = tmp_path / "v.yaml"
    path.write_text(yaml.safe_dump({k: v for k, v in cfg.items() if v is not None}))
    validate_config(load_config(str(path)))


@pytest.mark.parametrize("over, why", [
    ({}, "declare stack_live_shared_reservation"),
    ({"section": None, "memory_start": ".stack-live", "memory_end": ".stack-live"}, "declare stack_live_shared_reservation"),
    ({"injection_mode": "timer", "stack_live_shared_reservation": DECL}, "needs injection_mode: breakpoint"),
    ({"stack_live_shared_reservation": dict(DECL, harts=[0, 1])}, "every hart of the campaign"),
    ({"stack_live_shared_reservation": dict(DECL, harts=[False, 1, 2])}, "every hart of the campaign"),
    ({"stack_live_shared_reservation": {"bottom": "a", "top": "b"}}, "every hart of the campaign"),
])
def test_qemu_refuses_what_ovp_refuses(tmp_path, over, why):
    with pytest.raises(ConfigValidationError, match=why):
        _validate(tmp_path, **over)


def test_what_is_still_accepted(tmp_path):
    rows = tmp_path / "f.csv"
    rows.write_text("injection_id,instruction_count,target_type,target_name,bit_position\n")
    _validate(tmp_path, stack_live_shared_reservation=DECL)
    _validate(tmp_path, faultlist_csv=str(rows))              # a row names its address
    _validate(tmp_path, num_cores=None, target_core=None)     # one core
    _validate(tmp_path, section=".stack")                     # the whole reservation
