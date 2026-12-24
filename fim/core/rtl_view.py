# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The RTL View.

What the RTL backend acts on: the package, the fault plan it must refuse or
accept, the targets, the ELF and output, the observables and the cycle budget.
fim.core.rtl_plan and RTLSimulatorController read these fields and no key.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional, Tuple


@dataclass(frozen=True)
class RTLView:
    simulator: Optional[str]
    backend: str
    fault_target: Optional[str]
    target_types: Tuple[str, ...]
    target_registers: Tuple[str, ...]
    fault_model: str
    fault_persistence: str
    multi_bit_count: Any
    bit_width: Any
    num_cores: Any
    num_workers: Any
    checkpoint: Any
    checkpoint_locations: Any
    faultlist_csv: Optional[str]
    injection_icounts: Any
    injection_mode: Optional[str]
    hang_icount_factor: Any
    observable_outputs: Mapping[str, Any]
    elf_path: Optional[str]
    output_dir: str
    max_instructions: Optional[int] = None
    sampling: Any = None
    memory_per_core: Any = None
    include_pruned_targets: Any = None
    rtl_checkpoints: Any = None
    arch: Any = None
    # fault: flop: the state elements drawn from (rtl_plan.select).
    target_elements: Tuple[str, ...] = ()
    # fault: memory: leave out of the draw the accesses the golden never reads.
    prune_unread_memory: Any = None
    # fault: cache_l1i, cache_l1d: valid (the default) or all.
    cache_lines: Any = None
    # Several cores (a design with `cores` above 1, hfim-sim-rtl 0.9.0):
    # the hart a fault lands on (a number, a list or random) and its cluster.
    target_core: Any = None
    target_cluster: Any = None
    # injection_mode: breakpoint: the symbol (and byte offset) whose
    # arrivals in the golden are the instants a fault is drawn from.
    inject_at_symbol: Optional[str] = None
    inject_at_offset: Any = None
    inject_at_addr: Any = None


def rtl_view(config: Mapping[str, Any]) -> RTLView:
    g = config.get
    types = g("target_types") or []
    if isinstance(types, str):
        types = [types]
    regs = g("target_registers") or []
    if isinstance(regs, str):
        regs = [regs]
    elements = g("target_elements") or []
    if isinstance(elements, str):
        elements = [elements]
    return RTLView(
        simulator=g("simulator") or None,
        backend=str(g("simulator_backend") or "qemu"),
        fault_target=g("fault_target") or None,
        target_types=tuple(str(t) for t in types),
        target_registers=tuple(str(r) for r in regs),
        fault_model=str(g("fault_model") or "single_bit_flip"),
        fault_persistence=str(g("fault_persistence") or "transient"),
        multi_bit_count=g("multi_bit_count"),
        bit_width=g("bit_width"),
        num_cores=g("num_cores"),
        num_workers=g("num_workers"),
        checkpoint=g("checkpoint"),
        checkpoint_locations=g("checkpoint_locations"),
        faultlist_csv=g("faultlist_csv") or None,
        injection_icounts=g("injection_icounts") or None,
        injection_mode=g("injection_mode"),
        hang_icount_factor=g("hang_icount_factor"),
        observable_outputs=g("observable_outputs") or {},
        elf_path=g("elf_path") or None,
        output_dir=str(g("output_dir") or "."),
        max_instructions=g("max_instructions"),
        sampling=g("sampling"),
        memory_per_core=g("memory_per_core"),
        include_pruned_targets=g("include_pruned_targets"),
        rtl_checkpoints=g("rtl_checkpoints"),
        arch=g("arch"),
        target_elements=tuple(str(e) for e in elements),
        prune_unread_memory=g("prune_unread_memory"),
        cache_lines=g("cache_lines"),
        target_core=g("target_core"),
        target_cluster=g("target_cluster"),
        inject_at_symbol=g("inject_at_symbol") or None,
        inject_at_offset=g("inject_at_offset"),
        inject_at_addr=g("inject_at_addr"),
    )
