# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The fault plan View.

Every Setting the faultlist builder, the injection point selector and the
register, memory and cache campaigns act on, derived once from the resolved
configuration. Those modules read these fields and no key, so every
reader of one key gets the same default: bit_width, for example, has one
rule, derived_bit_width, instead of 64 in one module and
memory_access_size * 8 in another.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional


@dataclass(frozen=True)
class FaultPlan:
    benchmark: str
    arch: Optional[str]
    seed: Any
    num_injections: Any
    fault_target: Optional[str]
    target_types: Any
    bit_width: int
    bit_width_stated: bool
    faultlist_csv: Optional[str]
    multi_bit_count: int
    memory_per_core: Any
    memory_random_fallback: bool
    sampling_with_replacement: bool
    memory_access_size: int
    memory_start: Any
    memory_end: Any
    section: Any
    stack_live_shared_reservation: Any
    target_variable: Any
    target_registers: Any
    auto_registers: bool
    include_int: bool
    include_floats: bool
    allow_zero_register: bool
    verify_injection: bool
    cache_set: Any
    cache_way: Any
    cache_lines: Any
    cache_level_sweep: Any
    num_cores: int
    target_cluster: int
    injection_mode: str
    simulator_backend: str
    injection_icounts: Any
    injection_pc_exclude: Any
    max_instructions: Any
    min_instructions: Any
    inject_at_addr: Any
    inject_at_offset: Any
    inject_at_symbol: Any
    serial_pty: bool
    elf_path: Optional[str]


def fault_plan(config: Mapping[str, Any]) -> FaultPlan:
    from fim.utils.config import (DEFAULT_MEMORY_ACCESS_SIZE, INJECTION_MODE_DEFAULT,
                                  derived_bit_width)
    g = config.get
    return FaultPlan(
        benchmark=g("benchmark"),
        arch=g("arch"),
        seed=g("seed"),
        num_injections=g("num_injections"),
        fault_target=g("fault_target"),
        target_types=g("target_types"),
        bit_width=derived_bit_width(config),
        bit_width_stated=g("bit_width") is not None,
        faultlist_csv=g("faultlist_csv"),
        multi_bit_count=int(g("multi_bit_count", 1) or 1),
        memory_per_core=g("memory_per_core"),
        memory_random_fallback=bool(g("memory_random_fallback", False)),
        sampling_with_replacement=g("sampling_with_replacement", True) is not False,
        memory_access_size=int(g("memory_access_size", DEFAULT_MEMORY_ACCESS_SIZE)),
        memory_start=g("memory_start"),
        memory_end=g("memory_end"),
        section=g("section"),
        stack_live_shared_reservation=g("stack_live_shared_reservation") or None,
        target_variable=g("target_variable"),
        target_registers=g("target_registers"),
        auto_registers=bool(g("auto_registers", False)),
        include_int=bool(g("include_int", True)),
        include_floats=bool(g("include_floats", False)),
        allow_zero_register=bool(g("allow_zero_register", False)),
        verify_injection=bool(g("verify_injection", False)),
        cache_set=g("cache_set"),
        cache_way=g("cache_way"),
        cache_lines=g("cache_lines"),
        cache_level_sweep=g("cache_level_sweep"),
        num_cores=int(g("num_cores", 1) or 1),
        target_cluster=int(g("target_cluster", 0) or 0),
        injection_mode=g("injection_mode", INJECTION_MODE_DEFAULT),
        simulator_backend=g("simulator_backend", "qemu") or "qemu",
        injection_icounts=g("injection_icounts"),
        injection_pc_exclude=g("injection_pc_exclude"),
        max_instructions=g("max_instructions"),
        min_instructions=g("min_instructions", 0),
        inject_at_addr=g("inject_at_addr"),
        inject_at_offset=g("inject_at_offset", 0),
        inject_at_symbol=g("inject_at_symbol"),
        serial_pty=bool(g("serial_pty", False)),
        elf_path=g("elf_path"),
    )


STACK_LIVE_SECTION = ".stack-live"


def needs_stack_envelope(config: Mapping[str, Any]) -> bool:
    """Whether this campaign's QEMU Golden must carry the exact sp envelope.

    A `.stack-live` memory campaign in icount or timer mode has no stop at
    which to read sp, so it draws from [stack_sp_min, stack_sp_initial] as
    the Golden measured them. Only sp probes measure that minimum exactly,
    so the Golden runs them for such a campaign, and its Input Record says
    so (a Golden without the envelope is a different Golden). breakpoint
    mode reads sp live, and memory_random_fallback ignores the window. OVP
    steps every instruction and gem5 and hardware have Goldens of their own.

    It takes the configuration, not a FaultPlan, because the Golden's Input
    Record asks it of any resolved configuration, complete or not.
    """
    from fim.utils.config import INJECTION_MODE_DEFAULT
    g = config.get
    backend = str(g("simulator_backend") or "qemu")
    if backend.startswith("gem5") or backend in ("hardware", "ovp", "rtl"):
        return False
    target_types = g("target_types")
    if isinstance(target_types, str):
        target_types = [target_types]
    if not isinstance(target_types, (list, tuple)):
        return False
    return ("memory" in target_types
            and STACK_LIVE_SECTION in (g("section"), g("memory_start"))
            and g("injection_mode", INJECTION_MODE_DEFAULT) in ("icount", "timer")
            and g("memory_random_fallback") is not True)
