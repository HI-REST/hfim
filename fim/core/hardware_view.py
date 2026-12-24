# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The hardware View.

What the hardware backend acts on besides the `hardware:` section (whose
typed value is fim.core.hardware_spec): the debugger, the arch and register
width, the fault, the PC trigger, the Golden and the output, the
observables and crash patterns. HardwareSimulatorController and its
default GDB session read these fields and no key.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Tuple


@dataclass(frozen=True)
class HardwareView:
    gdb_path: str
    arch: Optional[str]
    xlen: Any
    fault_target: str
    fault_model: str
    elf_path: str
    output_dir: str
    golden_dir: Optional[str]
    hardware_trigger: Optional[str]
    injection_mode: Optional[str]
    inject_at_addr: Any
    inject_at_offset: Any
    inject_at_symbol: Optional[str]
    observable_outputs: Any
    crash_patterns: Tuple[str, ...]
    # the campaign's own hardware: overrides, merged over board.yaml's
    hardware: Mapping[str, Any] = None

    @property
    def trigger(self) -> str:
        """time, or pc when the campaign runs in breakpoint mode."""
        if self.hardware_trigger:
            return self.hardware_trigger
        return "pc" if self.injection_mode == "breakpoint" else "time"


def hardware_view(config: Mapping[str, Any]) -> HardwareView:
    g = config.get
    golden_dir = g("golden_dir")
    if not golden_dir and g("benchmark"):
        golden_dir = os.path.join("golden", g("benchmark"))
    return HardwareView(
        gdb_path=g("gdb_path") or "gdb-multiarch",
        arch=g("arch"),
        xlen=g("xlen"),
        fault_target=g("fault_target") or "register",
        fault_model=g("fault_model", "single_bit_flip"),
        # benchmark_elf is the Run Fact the gem5 path names it; elf_path wins.
        elf_path=g("elf_path") or g("benchmark_elf") or "",
        output_dir=g("output_dir") or "",
        golden_dir=golden_dir,
        hardware_trigger=str(g("hardware_trigger")) if g("hardware_trigger") else None,
        injection_mode=g("injection_mode"),
        inject_at_addr=g("inject_at_addr"),
        inject_at_offset=g("inject_at_offset", 0) or 0,
        inject_at_symbol=g("inject_at_symbol"),
        observable_outputs=g("observable_outputs"),
        crash_patterns=tuple(g("crash_patterns") or ()),
        hardware=g("hardware") or {},
    )
