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

from math import isnan, prod
import os
import struct
import time
from typing import Any, Dict, List, Optional, Tuple

from fim.analysis.observable_state import (
    ObservableState,
    ObservableStateError,
    StateCaptureError,
    VariableValue,
    MemoryRegion,
    load_state_json,
)
from fim.core.golden_view import compared_variables, memory_regions
from fim.utils.elf_parser import ELFParser
from fim.utils.logger import get_logger

logger = get_logger("fim.core.gem5_observable")


def _declared_type(name, var_type):
    """Use the state decoder's LP64 widths and dimension parser."""
    normalized = ObservableState._normalise_type(var_type)
    if "*" in normalized and "[" not in normalized:
        return 8, [], "int", False
    try:
        base, dims = ObservableState._split_array_type(normalized)
        width, signed, kind = ObservableState._BASE_TYPE_TABLE[base]
    except (KeyError, ValueError, ObservableStateError) as exc:
        raise StateCaptureError(f"Unusable gem5 output type for {name}: {var_type}") from exc
    if any(n is not None and n <= 0 for n in dims):
        raise StateCaptureError(f"Invalid gem5 output dimensions for {name}")
    return width, dims, kind, signed


def _value_shape(name, var_type, size):
    """All selected bytes must be accounted for, including the last array element."""
    width, dims, kind, signed = _declared_type(name, var_type)
    stride = width * prod(n for n in dims if n is not None)
    if size <= 0 or size % stride or (None not in dims and size != stride):
        raise StateCaptureError(f"Size of gem5 output {name} differs from {var_type}")
    # The shared decoder returns flat values for arrays with an open dimension.
    return ([size // width] if None in dims else dims), kind, width, signed


def _complete_value(saved):
    if not saved.type:
        return isinstance(saved.value, bytes) and len(saved.value) == saved.size
    shape, kind, width, signed = _value_shape(saved.name, saved.type, saved.size)
    limit = 1 << (8 * width - int(signed))

    def matches(value, dims):
        if not dims:
            if kind != "float":
                return type(value) is int and (-limit if signed else 0) <= value < limit
            if type(value) is not float:
                return False
            if width == 8 or isnan(value):
                return True
            try:
                return struct.unpack("<f", struct.pack("<f", value))[0] == value
            except OverflowError:
                return False
        return (isinstance(value, list) and len(value) == dims[0]
                and all(matches(v, dims[1:]) for v in value))

    return matches(saved.value, shape)


def resolve_observable_vars(
    elf_path: str,
    observable_outputs: Dict[str, Any],
    *,
    include_witnesses: bool = False,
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

    # OVP also uses this layout for its run-time observations. Its
    # capture path selects the comparison subset after reading the bytes.
    var_specs = (observable_outputs.get("variables") or [] if include_witnesses
                 else compared_variables(observable_outputs))
    region_specs = memory_regions(observable_outputs)

    if not var_specs and not region_specs:
        return ""

    try:
        parser = ELFParser(elf_path, full_dwarf_extent=not include_witnesses)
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
        st_size = 0
        # The symbol table is the authority for address and size, as on the
        # QEMU path (ObservableState): st_size is the full byte extent of
        # an array, where DWARF reports the element size for a global on
        # some toolchains. Reading DWARF first would dump fibonacci's
        # `result` (unsigned long[64], 512 bytes) as its first 8 bytes, and
        # a later entry's corruption would read as masked.
        try:
            addr, st_size, is_data = parser.get_object_symbol(name)
            size = st_size or None
        except Exception:
            pass
        else:
            # Handwritten assembly can expose a data label without an
            # object type. A function, however, cannot be a result.
            if not include_witnesses and not is_data and name in parser.get_function_addresses():
                raise StateCaptureError(f"gem5 output {name} is a function")
        if addr is None or not size:
            try:
                info = parser.get_variable_info(name)
                addr = info["address"] if addr is None else addr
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
            else:
                if not include_witnesses and addr != info["address"]:
                    raise StateCaptureError(f"Ambiguous DWARF address for gem5 output {name}")
                size = size or info["size"]

        # A declaration can supply an absent extent. Never extend a known
        # object (including a DWARF array) into an adjacent one.
        if cfg_type and (not size or include_witnesses):
            if include_witnesses:
                # Preserve the OVP resolver's existing interpretation.
                type_size = ObservableState._compute_size_from_type(cfg_type)
            else:
                width, dims, _, _ = _declared_type(name, cfg_type)
                type_size = width * prod(dims) if None not in dims else 0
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


def _selection(outputs):
    variables = compared_variables(outputs)
    regions = memory_regions(outputs)
    var_specs = {v["name"]: v for v in variables}
    region_specs = {r["name"]: r for r in regions}
    if len(var_specs.keys() | region_specs.keys()) != len(variables) + len(regions):
        raise StateCaptureError("gem5 requires distinct names for the compared outputs")
    return var_specs, region_specs


def _layout_fields(layout: str) -> Dict[str, Tuple[int, int]]:
    fields = {}
    for entry in layout.split(",") if layout else ():
        name, address, size = entry.split(":")
        if name in fields:
            raise StateCaptureError(f"Duplicated gem5 output {name}")
        fields[name] = (int(address, 16), int(size))
    return fields


def required_layout(elf_path: str, outputs: Dict[str, Any]) -> str:
    """Resolve the complete comparison before starting a golden or worker."""
    variables, regions = _selection(outputs)
    if not variables and not regions:
        raise StateCaptureError("gem5 needs at least one compared output")
    layout = resolve_observable_vars(elf_path, outputs)
    fields = _layout_fields(layout)
    missing = (variables.keys() | regions.keys()) - fields.keys()
    if missing:
        raise StateCaptureError("Unresolved gem5 outputs " + ", ".join(sorted(missing)))
    for name, spec in variables.items():
        if spec.get("type"):
            _value_shape(name, spec["type"], fields[name][1])
    return layout


def require_complete(state: Optional[ObservableState], outputs: Dict[str, Any],
                     *, layout: Optional[str] = None) -> None:
    """Reject partial observations and stale goldens with a different selection."""
    if state is None:
        raise StateCaptureError("Missing or unreadable gem5 output dump")
    variables, regions = _selection(outputs)
    if not variables and not regions:
        raise StateCaptureError("gem5 needs at least one compared output")
    errors = set(state.missing_outputs)
    fields = _layout_fields(layout) if layout is not None else None
    errors.update(variables.keys() ^ state.variables.keys())
    errors.update(regions.keys() ^ state.memory_regions.keys())
    for name in variables.keys() & state.variables.keys():
        spec, saved = variables[name], state.variables[name]
        if (saved.name != name or saved.type != spec.get("type")
                or type(saved.address) is not int or saved.address < 0
                or type(saved.size) is not int or saved.size <= 0
                or (fields is not None and fields.get(name) != (saved.address, saved.size))
                or not _complete_value(saved)):
            errors.add(name)
    for name in regions.keys() & state.memory_regions.keys():
        spec, saved = regions[name], state.memory_regions[name]
        addr = spec["address"]
        if isinstance(addr, str):
            addr = int(addr, 0)
        if (saved.name != name or type(saved.address) is not int or saved.address != addr
                or type(saved.size) is not int or saved.size <= 0 or saved.size != spec["size"]
                or not isinstance(saved.data, bytes) or len(saved.data) != saved.size):
            errors.add(name)
    if errors:
        raise StateCaptureError(
            "Incomplete or incompatible gem5 output selection " + ", ".join(sorted(errors))
        )


def parse_state_dump(
    json_path: str,
    observable_outputs: Optional[Dict[str, Any]] = None,
    *,
    layout: Optional[str] = None,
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
            dump = load_state_json(f)
    except Exception as exc:
        logger.warning("gem5 observable: failed to parse %s: %s", json_path, exc)
        return None

    if not isinstance(dump, dict) or not isinstance(dump.get("variables"), dict):
        logger.warning("gem5 observable dump has no variable map in %s", json_path)
        return None

    specs, regions = _selection(observable_outputs)
    names = specs.keys() | regions.keys()
    if observable_outputs and not names:
        logger.warning("gem5 has no outputs selected for comparison")
        return None
    extents = _layout_fields(layout) if layout is not None else {}

    variables: Dict[str, VariableValue] = {}
    captured_regions: Dict[str, MemoryRegion] = {}
    for name, vdump in dump["variables"].items():
        if observable_outputs and name not in names:
            continue
        try:
            addr_str = vdump["address"]
            if not isinstance(addr_str, str) and type(addr_str) is not int:
                raise ValueError("invalid address")
            addr = int(addr_str, 16) if isinstance(addr_str, str) else int(addr_str)
            size, data = vdump["size"], vdump["data"]
            if addr < 0 or type(size) is not int or size <= 0:
                raise ValueError("invalid extent")
            if not isinstance(data, list) or len(data) != size or any(type(b) is not int for b in data):
                raise ValueError("invalid byte array or length")
            if layout is not None and extents.get(name) != (addr, size):
                raise ValueError("dump extent differs from the requested address and size")
            raw = bytes(data)
            # FIMController uses one map for ELF symbols and raw regions.
            if name in regions:
                region = regions[name]
                start = region["address"]
                if isinstance(start, str):
                    start = int(start, 0)
                if (addr, size) != (start, region["size"]):
                    raise ValueError("wrong memory region")
                captured_regions[name] = MemoryRegion(name, addr, size, raw)
                continue
            var_type = specs.get(name, {}).get("type")
            if var_type:
                _value_shape(name, var_type, size)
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

    missing = names - variables.keys() - captured_regions.keys()
    return ObservableState(
        variables=variables,
        memory_regions=captured_regions,
        capture_timestamp=time.time(),
        missing_outputs=tuple(sorted(missing)),
    )
