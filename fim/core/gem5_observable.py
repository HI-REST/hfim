# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
gem5 observable-state pipeline.

QEMU captures observable state via live GDB after the program halts.
gem5 runs as a one-shot subprocess and cannot be GDB-attached after the run,
so the FIMController C++ SimObject dumps state to a JSON file at simulation
exit (see hfim-sim-gem5/integration/simobjects-fim/fim/fim_controller.cc :: dumpState).

This module bridges the gem5-side JSON output (raw byte arrays) to the
ObservableState shape the OutcomeClassifier expects (parsed values).

Two responsibilities:
1. resolve_observable_vars  -> build the `--observable-vars name:addr:size,...`
   CLI arg that fim_inject.py forwards to FIMController.
2. parse_state_dump          -> read FIMController's state_dump.json and return
   an ObservableState that StateComparator can compare against the golden.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, List, Optional

from fim.analysis.observable_state import (
    ObservableState,
    VariableValue,
    MemoryRegion,
)
from fim.utils.elf_parser import ELFParser
from fim.utils.logger import get_logger

logger = get_logger("fim.core.gem5_observable")


def resolve_observable_vars(
    elf_path: str,
    observable_outputs: Dict[str, Any],
) -> str:
    """Build the --observable-vars CLI arg for fim_inject.py.

    fim_inject.py expects a comma-separated list of `name:address:size`
    triples where address is hex (with or without 0x) and size is decimal.
    See hfim-sim-gem5/integration/configs/fim_inject.py:101.

    Variable specs come from the benchmark's fim.yaml
    (observable_outputs.variables). Each spec has at minimum a `name`; an
    optional `type` lets us compute size when the ELF lacks DWARF or the
    DWARF size is wrong.

    Returns "" when there are no variables to dump (caller should skip the
    --observable-vars flag entirely in that case).
    """
    if not observable_outputs:
        return ""

    var_specs: List[Dict[str, Any]] = observable_outputs.get("variables", []) or []
    region_specs: List[Dict[str, Any]] = observable_outputs.get("memory_regions", []) or []

    if not var_specs and not region_specs:
        return ""

    try:
        parser = ELFParser(elf_path)
    except Exception as exc:
        logger.warning("gem5 observable: failed to open ELF %s: %s", elf_path, exc)
        return ""

    pieces: List[str] = []

    for spec in var_specs:
        name = spec.get("name")
        if not name:
            continue
        cfg_type = spec.get("type")

        addr: Optional[int] = None
        size: Optional[int] = None
        # The symbol table is the authority for address and size, as on the
        # QEMU path (ObservableState): st_size is the full byte extent of
        # an array, where DWARF reports the element size for a global on
        # some toolchains. Reading DWARF first would dump fibonacci's
        # `result` (unsigned long[64], 512 bytes) as its first 8 bytes, and
        # a later entry's corruption would read as masked.
        try:
            addr, st_size, _ = parser.get_object_symbol(name)
            size = st_size or None
        except Exception:
            pass
        if addr is None or not size:
            try:
                info = parser.get_variable_info(name)
                addr = info["address"] if addr is None else addr
                size = size or info["size"]
            except Exception:
                if addr is None:
                    try:
                        addr = parser.get_symbol_address(name)
                    except Exception as exc:
                        logger.warning(
                            "gem5 observable: variable '%s' not in the symbol table or "
                            "DWARF (%s)", name, exc,
                        )
                        continue

        # A declared type wins when it implies a larger size than the ELF
        # gave (a symbol without st_size, read through DWARF alone).
        type_size = ObservableState._compute_size_from_type(cfg_type) if cfg_type else 0
        if type_size and (not size or size < type_size):
            size = type_size

        if not size:
            logger.warning(
                "gem5 observable: cannot determine size for '%s' (type=%s); skipping",
                name, cfg_type,
            )
            continue

        pieces.append(f"{name}:0x{addr:x}:{size}")

    for spec in region_specs:
        name = spec.get("name")
        addr = spec.get("address")
        size = spec.get("size")
        if not name or addr is None or not size:
            continue
        if isinstance(addr, str):
            addr = int(addr, 16) if addr.startswith("0x") else int(addr, 0)
        pieces.append(f"{name}:0x{addr:x}:{size}")

    return ",".join(pieces)


def parse_state_dump(
    json_path: str,
    observable_outputs: Optional[Dict[str, Any]] = None,
) -> Optional[ObservableState]:
    """Convert FIMController::dumpState output to an ObservableState.

    gem5 emits each variable as `{name: {address, size, data: [byte, ...]}}`
    with raw bytes. We turn that into a `VariableValue(name, address, size,
    value, type)` where `value` is parsed according to the type from
    observable_outputs (so the result is shaped to compare against the
    QEMU-produced golden).

    Returns None if the dump file doesn't exist or can't be read - callers
    treat that as "no state captured" and the classifier will surface it
    as INFRASTRUCTURE_FAILURE.
    """
    if not json_path or not os.path.isfile(json_path):
        return None

    try:
        with open(json_path, "r") as f:
            dump = json.load(f)
    except Exception as exc:
        logger.warning("gem5 observable: failed to parse %s: %s", json_path, exc)
        return None

    type_by_name: Dict[str, str] = {}
    if observable_outputs:
        for spec in observable_outputs.get("variables", []) or []:
            n = spec.get("name")
            t = spec.get("type")
            if n and t:
                type_by_name[n] = t

    variables: Dict[str, VariableValue] = {}
    for name, vdump in (dump.get("variables") or {}).items():
        try:
            addr_str = vdump.get("address", "0x0")
            addr = int(addr_str, 16) if isinstance(addr_str, str) else int(addr_str)
            size = int(vdump.get("size", 0))
            raw = bytes(vdump.get("data") or [])
            var_type = type_by_name.get(name)
            value = ObservableState._parse_value(raw, var_type, size)
            variables[name] = VariableValue(
                name=name,
                address=addr,
                size=size,
                value=value,
                type=var_type,
            )
        except Exception as exc:
            logger.warning(
                "gem5 observable: failed to parse variable '%s' from dump: %s",
                name, exc,
            )

    memory_regions: Dict[str, MemoryRegion] = {}
    # gem5 currently dumps variables only; if/when memory_regions are added
    # to fim_controller.cc, mirror them here.

    return ObservableState(
        variables=variables,
        memory_regions=memory_regions,
        capture_timestamp=time.time(),
    )
