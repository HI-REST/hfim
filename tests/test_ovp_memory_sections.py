# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""OVP memory sections .rodata, .bss and .stack, offline on the section
witness ELF; nothing here runs the licensed simulator."""
import pytest

from fim.campaigns.base_campaign import FaultSpec
from fim.core.ovp_plan import PlanRefused
from tests.ovp_support import FIX, install_package, new_controller, ovp_config

ELF = FIX / "secwitness" / "secwitness.elf"
RCONST, BVAR, SLOT = 0x80000088, 0x80000090, 0x800040b8


def _row(addr, n=7):
    return FaultSpec(index=0, instruction_count=n, target_type="memory",
                     target_name=f"0x{addr:x}", bit_position=0)


def _controller(tmp_path, section):
    return new_controller(ovp_config(
        tmp_path, elf=ELF, target_types=["memory"], target_registers=None,
        memory_access_size=8, section=section,
        observable_outputs={"comparison": "exact",
                            "variables": [{"name": "obs", "type": "uint64_t[4]"}]}))


@pytest.mark.parametrize("section,region,inside,outside", [
    (".rodata", (0x80000088, 0x80000090), RCONST, BVAR),
    (".bss", (0x80000090, 0x800000b8), BVAR, RCONST),
    (".stack", (0x800000c0, 0x800040c0), SLOT, 0x800000b8)])
def test_section_regions_and_refusals(tmp_path, monkeypatch, section, region, inside, outside):
    """Each section resolves from the ELF as on QEMU (.stack from the
    linker pair __stack_bottom/__stack_top when no .stack header exists);
    a row inside it is accepted, a row outside it is refused before any run."""
    install_package(tmp_path, monkeypatch)
    c = _controller(tmp_path, section)
    assert c.memory_region() == region
    assert c.check_replay([_row(inside)]) == [f"0x{inside:x}"]
    with pytest.raises(PlanRefused, match="row 1"):
        c.check_replay([_row(outside)])
