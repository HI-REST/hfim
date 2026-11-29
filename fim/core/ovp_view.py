# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The OVP View.

What the OVP backend acts on: the package, the fault plan it must refuse
or accept, the ELF and output, the observables and the instruction budget.
fim.core.ovp_plan and OVPSimulatorController read these fields and no key.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional, Tuple


@dataclass(frozen=True)
class OVPView:
    simulator: Optional[str]
    backend: str
    fault_target: Optional[str]
    target_types: Tuple[str, ...]
    fault_model: str
    multi_bit_count: Any
    bit_width: Any
    num_cores: Any
    target_cluster: Any
    target_core: Any
    num_workers: Any
    checkpoint: Any
    checkpoint_locations: Any
    faultlist_csv: Optional[str]
    injection_icounts: Any
    fault_persistence: str
    ovp_permanent_model: Optional[str]
    injection_mode: Optional[str]
    hang_icount_factor: Any
    observable_outputs: Mapping[str, Any]
    elf_path: Optional[str]
    output_dir: str
    max_instructions: Optional[int]
    # QEMU's default bottom of a stepi/timer draw (schema default 0)
    min_instructions: Any = 0
    # Memory faults.
    memory_access_size: int = 1
    section: Optional[str] = None
    target_variable: Optional[str] = None
    memory_start: Any = None
    memory_end: Any = None
    memory_random_fallback: Any = None
    memory_per_core: Any = None
    # The program's shared stack reservation,
    # declared for a generated multi-hart .stack-live campaign.
    stack_live_shared_reservation: Any = None
    # The steps of the reference reset before the ELF
    # entry that a stepi count includes (an explicit declaration, no default).
    stepi_reset_steps: Any = None


def ovp_view(config: Mapping[str, Any]) -> OVPView:
    g = config.get
    types = g("target_types") or []
    if isinstance(types, str):
        types = [types]
    return OVPView(
        simulator=g("simulator") or None,
        backend=str(g("simulator_backend") or "qemu"),
        fault_target=g("fault_target") or None,
        target_types=tuple(str(t) for t in types),
        fault_model=str(g("fault_model") or "single_bit_flip"),
        multi_bit_count=g("multi_bit_count"),
        bit_width=g("bit_width"),
        num_cores=g("num_cores"),
        target_cluster=g("target_cluster"),
        target_core=g("target_core"),
        num_workers=g("num_workers"),
        checkpoint=g("checkpoint"),
        checkpoint_locations=g("checkpoint_locations"),
        faultlist_csv=g("faultlist_csv") or None,
        injection_icounts=g("injection_icounts") or None,
        fault_persistence=str(g("fault_persistence") or "transient"),
        ovp_permanent_model=g("ovp_permanent_model") or None,
        injection_mode=g("injection_mode"),
        hang_icount_factor=g("hang_icount_factor"),
        observable_outputs=g("observable_outputs") or {},
        elf_path=g("elf_path") or None,
        output_dir=str(g("output_dir") or "."),
        max_instructions=g("max_instructions"),
        min_instructions=g("min_instructions", 0),
        memory_access_size=int(g("memory_access_size") or 1),
        stack_live_shared_reservation=g("stack_live_shared_reservation") or None,
        stepi_reset_steps=g("stepi_reset_steps"),
        section=g("section") or None,
        target_variable=g("target_variable") or None,
        memory_start=g("memory_start"),
        memory_end=g("memory_end"),
        memory_random_fallback=g("memory_random_fallback"),
        memory_per_core=g("memory_per_core"),
    )
