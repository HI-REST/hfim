# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Byte-level diff between a golden observable_state.json and a gem5
state_dump.json (or two of either kind).

Used for:
  - masked spot-checks (random masked rows must byte-diff zero against
    golden)
  - masked / SDC spot-checks for memory injection (masked = zero diff;
    SDC = diff localized to the targeted-byte window)

Why a dedicated tool: the two file formats are NOT the same.
  - Golden (Python ObservableState.to_json):
      {"variables": {"result": {"name":..., "address":..., "size":...,
                                "value": <typed Python value>,
                                "type":"unsigned long[64]"}}, ...}
  - gem5 (C++ FIMController::dumpState):
      {"variables": {"result": {"address":..., "size":...,
                                "data": [byte, byte, byte, ...]}}}
  - Plus: a post-processed Python ObservableState round-trip (golden +
    type) renders value as `[int, int, ...]` or `[float, ...]`.

We canonicalise both formats to `(name → raw bytes)` via a small
adapter, then run a per-byte diff. No gem5 dependency: pure stdlib.

Exit code (when invoked as CLI):
  0  - every variable byte-equal
  1  - at least one byte differs (full diff printed to stdout)
  2  - file parse error
"""

from __future__ import annotations

import argparse
import json
import struct
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union


# ─────────────────────────────────────────────────────────────────────────────
# Byte reconstruction
# ─────────────────────────────────────────────────────────────────────────────


def _bytes_from_value(value, type_str: Optional[str], size: int) -> bytes:
    """
    Reconstruct raw bytes from a typed Python value + type string + total size.

    Used to canonicalise the GOLDEN side, where `value` is post-parser
    (e.g. `[0, 1, 1, 2, 3, 5, ...]` for `unsigned long[64]`). We invert
    the same parser so both sides become bytes.

    Falls back to a literal bytes/list-of-int reading when type is None.
    """
    # bytes already - return as-is (truncated to declared size)
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)[:size]

    # raw byte list (e.g. char[N] returns list[int 0-255]) - packs directly
    if isinstance(value, list) and not type_str and all(
        isinstance(x, int) and 0 <= x <= 255 for x in value
    ):
        return bytes(value)[:size]

    # type-driven repack
    if type_str is None:
        # No type info AND not a byte list: best effort - pack int big enough
        if isinstance(value, int):
            return value.to_bytes(size, 'little', signed=value < 0)
        raise ValueError(
            f"_bytes_from_value: cannot reconstruct bytes without type "
            f"for value of kind {type(value).__name__!r}"
        )

    # Strip qualifiers + collapse whitespace (mirror ObservableState._normalise_type)
    t = _normalise_type(type_str)

    # Pointer
    if '*' in t:
        if not isinstance(value, int):
            raise ValueError(f"pointer value must be int, got {type(value)}")
        return value.to_bytes(8, 'little', signed=False)

    # Array (single or multi-dim) - flatten then per-element pack
    if '[' in t and ']' in t:
        base_type, dims = _split_array_type(t)
        elem_size, signed, kind = _BASE_TYPE_TABLE[base_type]
        flat = _flatten(value)
        buf = bytearray()
        for v in flat:
            buf.extend(_pack_scalar(v, elem_size, signed, kind))
        # Pad / truncate to declared size to mirror what FIMController would write
        if len(buf) < size:
            buf.extend(b'\x00' * (size - len(buf)))
        return bytes(buf[:size])

    # Scalar
    elem_size, signed, kind = _BASE_TYPE_TABLE[t]
    return _pack_scalar(value, elem_size, signed, kind)[:size] \
        if elem_size <= size \
        else _pack_scalar(value, elem_size, signed, kind)


def _bytes_from_gem5_dump(vdump: Dict) -> bytes:
    """Pull raw bytes out of FIMController's `{address, size, data:[..]}`."""
    data = vdump.get('data') or []
    return bytes(data)


# ─────────────────────────────────────────────────────────────────────────────
# Helpers (shadow of ObservableState's internal tables - kept here to keep
# this tool runnable as a standalone CLI without importing fim.* heavyweight
# dependencies).
# ─────────────────────────────────────────────────────────────────────────────

_C_QUALIFIERS = ('volatile', 'const', 'restrict', '_Atomic')

# kind ∈ {'int', 'float'}
_BASE_TYPE_TABLE: Dict[str, Tuple[int, bool, str]] = {
    'char': (1, True, 'int'), 'signed char': (1, True, 'int'),
    'int8_t': (1, True, 'int'),
    'unsigned char': (1, False, 'int'), 'uint8_t': (1, False, 'int'),
    'short': (2, True, 'int'), 'signed short': (2, True, 'int'),
    'short int': (2, True, 'int'), 'int16_t': (2, True, 'int'),
    'unsigned short': (2, False, 'int'),
    'unsigned short int': (2, False, 'int'), 'uint16_t': (2, False, 'int'),
    'int': (4, True, 'int'), 'signed': (4, True, 'int'),
    'signed int': (4, True, 'int'), 'int32_t': (4, True, 'int'),
    'unsigned': (4, False, 'int'),
    'unsigned int': (4, False, 'int'), 'uint32_t': (4, False, 'int'),
    'long': (8, True, 'int'), 'long int': (8, True, 'int'),
    'signed long': (8, True, 'int'), 'signed long int': (8, True, 'int'),
    'long long': (8, True, 'int'), 'long long int': (8, True, 'int'),
    'signed long long': (8, True, 'int'),
    'int64_t': (8, True, 'int'),
    'unsigned long': (8, False, 'int'),
    'unsigned long int': (8, False, 'int'),
    'long unsigned int': (8, False, 'int'),
    'unsigned long long': (8, False, 'int'),
    'long long unsigned int': (8, False, 'int'),
    'unsigned long long int': (8, False, 'int'),
    'uint64_t': (8, False, 'int'),
    'float': (4, True, 'float'),
    'double': (8, True, 'float'),
}


def _normalise_type(s: str) -> str:
    tokens = [t for t in s.replace('[', ' [ ').replace(']', ' ] ').split()
              if t not in _C_QUALIFIERS]
    out = ' '.join(tokens)
    for a, b in ((' [ ', '['), (' ] ', ']'), ('[ ', '['),
                 (' ]', ']'), (' [', '['), ('] ', ']')):
        out = out.replace(a, b)
    return out.strip()


def _split_array_type(s: str) -> Tuple[str, List[Optional[int]]]:
    base = s.split('[', 1)[0].strip()
    rest = s[len(s.split('[', 1)[0]):]
    dims: List[Optional[int]] = []
    while '[' in rest and ']' in rest:
        o, c = rest.index('['), rest.index(']', rest.index('['))
        inner = rest[o+1:c].strip()
        dims.append(int(inner) if inner else None)
        rest = rest[c+1:]
    return base, dims


def _flatten(v):
    out = []
    if isinstance(v, list):
        for item in v:
            out.extend(_flatten(item))
    else:
        out.append(v)
    return out


def _pack_scalar(v, elem_size: int, signed: bool, kind: str) -> bytes:
    if kind == 'int':
        return int(v).to_bytes(elem_size, 'little', signed=signed)
    if kind == 'float':
        return struct.pack('<f' if elem_size == 4 else '<d', float(v))
    raise ValueError(f"_pack_scalar: unknown kind {kind!r}")


# ─────────────────────────────────────────────────────────────────────────────
# File loaders
# ─────────────────────────────────────────────────────────────────────────────


def _canonicalise(path: Path) -> Dict[str, bytes]:
    """
    Load any of the supported JSON shapes and return `{var_name: raw_bytes}`.

    Auto-detects the shape:
      - gem5 shape: variable dict has a `data` field (list of bytes)
      - golden shape: variable dict has a `value` field (typed)
    """
    with path.open('r') as f:
        doc = json.load(f)

    out: Dict[str, bytes] = {}
    for name, vdump in (doc.get('variables') or {}).items():
        if 'data' in vdump:
            out[name] = _bytes_from_gem5_dump(vdump)
        elif 'value' in vdump:
            size = int(vdump.get('size', 0))
            tstr = vdump.get('type')
            out[name] = _bytes_from_value(vdump['value'], tstr, size)
        else:
            raise ValueError(
                f"{path}: variable {name!r} has neither 'data' nor 'value'"
            )
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Diff
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class ByteDiff:
    """One per-variable diff result."""
    name: str
    size_a: int
    size_b: int
    differing_byte_indices: List[int]
    a_bytes_at_diff: bytes
    b_bytes_at_diff: bytes

    @property
    def is_clean(self) -> bool:
        return (
            self.size_a == self.size_b
            and not self.differing_byte_indices
        )

    def summary(self) -> str:
        if self.is_clean:
            return f"  {self.name}: clean ({self.size_a}B)"
        if self.size_a != self.size_b:
            return (
                f"  {self.name}: SIZE MISMATCH {self.size_a}B vs {self.size_b}B"
            )
        return (
            f"  {self.name}: {len(self.differing_byte_indices)} of "
            f"{self.size_a} bytes differ "
            f"(first @ offset {self.differing_byte_indices[0]}: "
            f"{self.a_bytes_at_diff[:8].hex()} vs {self.b_bytes_at_diff[:8].hex()})"
        )


def diff_state_dumps(path_a: Path, path_b: Path) -> List[ByteDiff]:
    """
    Compare two state dumps (in any combination of golden / gem5 shape).

    Returns one ByteDiff per variable. Missing variables on either side
    are surfaced as a separate "MISSING" entry (size 0 / -1).
    """
    a = _canonicalise(path_a)
    b = _canonicalise(path_b)
    out: List[ByteDiff] = []

    all_names = sorted(set(a) | set(b))
    for name in all_names:
        if name not in a:
            out.append(ByteDiff(name=name, size_a=-1, size_b=len(b[name]),
                                differing_byte_indices=[],
                                a_bytes_at_diff=b'', b_bytes_at_diff=b''))
            continue
        if name not in b:
            out.append(ByteDiff(name=name, size_a=len(a[name]), size_b=-1,
                                differing_byte_indices=[],
                                a_bytes_at_diff=b'', b_bytes_at_diff=b''))
            continue

        buf_a, buf_b = a[name], b[name]
        if len(buf_a) != len(buf_b):
            out.append(ByteDiff(name=name, size_a=len(buf_a), size_b=len(buf_b),
                                differing_byte_indices=[],
                                a_bytes_at_diff=buf_a, b_bytes_at_diff=buf_b))
            continue

        diffs = [i for i in range(len(buf_a)) if buf_a[i] != buf_b[i]]
        first = diffs[0] if diffs else 0
        out.append(ByteDiff(
            name=name,
            size_a=len(buf_a), size_b=len(buf_b),
            differing_byte_indices=diffs,
            a_bytes_at_diff=buf_a[first:first+8],
            b_bytes_at_diff=buf_b[first:first+8],
        ))
    return out


def all_clean(diffs: List[ByteDiff]) -> bool:
    """True iff every variable byte-equal across the two dumps."""
    return all(d.is_clean for d in diffs)


# ─────────────────────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────────────────────


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(
        description="Byte-diff a golden observable_state.json against a "
                    "gem5 state_dump.json (either order accepted).",
    )
    p.add_argument("path_a", type=Path, help="first JSON file")
    p.add_argument("path_b", type=Path, help="second JSON file")
    p.add_argument("--quiet", action='store_true',
                   help="only print summary lines that differ")
    args = p.parse_args(argv)

    try:
        diffs = diff_state_dumps(args.path_a, args.path_b)
    except Exception as e:
        print(f"PARSE ERROR: {e}", file=sys.stderr)
        return 2

    clean = all_clean(diffs)
    header = "CLEAN" if clean else "DIFFER"
    print(f"{header}: {args.path_a} vs {args.path_b}")
    for d in diffs:
        if d.is_clean and args.quiet:
            continue
        print(d.summary())

    return 0 if clean else 1


if __name__ == "__main__":
    sys.exit(main())
