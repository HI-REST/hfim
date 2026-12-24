# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
ObservableState for capturing and comparing program state.

This module implements the Observable Outputs concept from FAIL* methodology,
allowing variable-based SDC detection by comparing specific program state
elements rather than relying solely on UART output.

References:
- FAIL*: An Open and Versatile Fault-Injection Framework (Schirmeier et al., EDCC 2015)
- LLFI: An Intermediate Code Level Fault Injector (Pattabiraman et al., SELSE 2013)
"""

import dataclasses
import math
import json
import copy
from dataclasses import dataclass, field
from typing import Dict, Any, Optional, List, Tuple, ClassVar
from pathlib import Path

from fim.utils.logger import get_logger

logger = get_logger("fim.analysis.observable_state")



def _unique_fields(pairs):
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError(f"Duplicate observable field {key!r}")
        fields[key] = value
    return fields


def _state_float(token: str) -> float:
    # json.dump writes genuine IEEE special values as NaN or signed Infinity.
    # Those take a separate decoder path. A numeric token must never turn
    # into an infinity or silently lose a nonzero significand on input.
    value = float(token)
    if not math.isfinite(value) or (
        value == 0 and any(c in "123456789" for c in token.lower().partition("e")[0])
    ):
        raise ValueError("Observable number outside the floating-point range")
    return value


def load_state_json(stream):
    """Decode saved observations and raw dumps without ambiguous fields."""
    record = json.load(stream, object_pairs_hook=_unique_fields, parse_float=_state_float)
    if not isinstance(record, dict):
        raise ValueError("Expected an observable JSON object")
    return record


def checked_tolerance(value, name=None):
    """Keep NaN and infinity from turning a real difference into a match."""
    if value is None:
        return None
    try:
        result = float(value)
    except (ValueError, TypeError, OverflowError):
        result = math.nan
    if isinstance(value, bool) or not math.isfinite(result) or result < 0:
        suffix = f" for {name}" if name else ""
        raise ValueError(f"Invalid comparison tolerance{suffix}")
    return result


def _numbers_differ(expected: Any, actual: Any, tolerance: Optional[float]) -> bool:
    """Numeric difference with NaN handled explicitly. `abs(x - nan) > tol`
    is False, so a tolerance comparison read a NaN result as a match; and
    without tolerance NaN != NaN made a NaN golden an SDC on every run.
    NaN matches only NaN."""
    exp_nan = isinstance(expected, float) and math.isnan(expected)
    act_nan = isinstance(actual, float) and math.isnan(actual)
    if exp_nan or act_nan:
        return exp_nan != act_nan
    if tolerance:
        return abs(expected - actual) > tolerance
    return expected != actual


class ObservableStateError(Exception):
    """Base exception for ObservableState errors."""
    pass


class StateCaptureError(ObservableStateError):
    """Raised when state capture fails."""
    pass


class StateComparisonError(ObservableStateError):
    """Raised when state comparison fails."""
    pass


def _saved_bytes(data: Dict[str, Any], key: str) -> bytes:
    """Only decode an exact JSON byte list. bytes(n) would invent n zeros."""
    raw, size = data[key], data['size']
    if (type(size) is not int or size < 0 or not isinstance(raw, list)
            or len(raw) != size or any(type(b) is not int or not 0 <= b < 256 for b in raw)):
        raise StateCaptureError(f"Invalid byte list for {data['name']}")
    return bytes(raw)


@dataclass(frozen=True)
class VariableValue:
    """
    Immutable representation of a captured variable value.

    Attributes:
        name: Variable name
        address: Memory address
        size: Size in bytes
        value: Value (int, list of ints for arrays, or bytes for raw data)
        type: Optional type string (e.g., 'int', 'char[100]', 'int*')
    """
    name: str
    address: int
    size: int
    value: Any
    type: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for JSON serialization.

        Untyped variables carry raw ``bytes`` values
        (Tier B). JSON has no bytes, so they serialize as a list of ints
        under ``value`` with ``value_is_bytes: true`` (same convention
        MemoryRegion already uses), and round-trip back in from_dict.
        """
        value = self.value
        is_bytes = isinstance(value, (bytes, bytearray))
        d = {
            'name': self.name,
            'address': hex(self.address),
            'size': self.size,
            'value': list(value) if is_bytes else value,
            'type': self.type
        }
        if is_bytes:
            d['value_is_bytes'] = True
        return d

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'VariableValue':
        """Create from dictionary (JSON deserialization)."""
        value = data['value']
        if type(data.get('value_is_bytes', False)) is not bool:
            raise StateCaptureError(f"Invalid byte flag for {data['name']}")
        if data.get('value_is_bytes'):
            value = _saved_bytes(data, 'value')
        return cls(
            name=data['name'],
            address=int(data['address'], 16) if isinstance(data['address'], str) else data['address'],
            size=data['size'],
            value=value,
            type=data.get('type')
        )


@dataclass(frozen=True)
class MemoryRegion:
    """
    Immutable representation of a captured memory region.

    Attributes:
        name: Region name (descriptive)
        address: Start address
        size: Size in bytes
        data: Raw bytes data
    """
    name: str
    address: int
    size: int
    data: bytes

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for JSON serialization."""
        return {
            'name': self.name,
            'address': hex(self.address),
            'size': self.size,
            'data': list(self.data)  # Convert bytes to list of ints for JSON
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'MemoryRegion':
        """Create from dictionary (JSON deserialization)."""
        return cls(
            name=data['name'],
            address=int(data['address'], 16) if isinstance(data['address'], str) else data['address'],
            size=data['size'],
            data=_saved_bytes(data, 'data')
        )


@dataclass(frozen=True)
class StateDifference:
    """
    Detailed description of a state difference.

    Attributes:
        variable_name: Name of variable/region that differs
        diff_type: Type of difference ('value', 'array_element', 'memory_byte')
        expected: Expected value
        actual: Actual value
        location: Optional location details (e.g., array index, byte offset)
    """
    variable_name: str
    diff_type: str
    expected: Any
    actual: Any
    location: Optional[str] = None

    def __str__(self) -> str:
        """Human-readable string representation."""
        if self.location:
            return f"{self.variable_name}[{self.location}]: expected {self.expected}, got {self.actual}"
        return f"{self.variable_name}: expected {self.expected}, got {self.actual}"


@dataclass(frozen=True)
class ObservableState:
    """
    Immutable snapshot of observable program outputs.

    This class captures specific program state elements (variables, memory regions)
    that define correctness. Unlike UART-based comparison (which can be corrupted
    independently by radiation), this captures the actual computation results.

    Attributes:
        variables: Dict mapping variable names to VariableValue objects
        memory_regions: Dict mapping region names to MemoryRegion objects
        capture_timestamp: Optional timestamp of capture
    """
    variables: Dict[str, VariableValue] = field(default_factory=dict)
    memory_regions: Dict[str, MemoryRegion] = field(default_factory=dict)
    capture_timestamp: Optional[float] = None
    # A partial capture can retain useful evidence. Two identical partial
    # captures do not establish that the requested outputs agree.
    missing_outputs: Tuple[str, ...] = ()

    def __post_init__(self):
        """Ensure internal dicts are copies to maintain immutability."""
        # Frozen dataclass requires using object.__setattr__
        if self.variables is not None:
            object.__setattr__(self, 'variables', copy.copy(self.variables))
        if self.memory_regions is not None:
            object.__setattr__(self, 'memory_regions', copy.copy(self.memory_regions))
        if self.missing_outputs:
            object.__setattr__(self, 'missing_outputs', tuple(self.missing_outputs))

    @classmethod
    def capture(
        cls,
        gdb_controller,
        elf_parser,
        variable_specs: Optional[List[Dict[str, Any]]] = None,
        memory_region_specs: Optional[List[Dict[str, Any]]] = None
    ) -> 'ObservableState':
        """
        Capture observable state from running program via GDB.

        Args:
            gdb_controller: GDBController instance for reading values
            elf_parser: ELFParser instance for resolving variable addresses
            variable_specs: List of variable specifications:
                           [{'name': 'sorted_array', 'type': 'int[100]'}, ...]
            memory_region_specs: List of memory region specifications:
                                [{'address': 0x80001000, 'size': 400, 'name': 'result'}, ...]

        Returns:
            ObservableState with captured values

        Raises:
            StateCaptureError: If capture fails
        """
        import time

        logger.debug(f"Capturing observable state: {len(variable_specs or [])} variables, "
                    f"{len(memory_region_specs or [])} memory regions")

        variables = {}
        memory_regions = {}
        failures: List[str] = []

        # Capture variables using DWARF debug info (with symbol table fallback)
        if variable_specs:
            for var_spec in variable_specs:
                try:
                    var_name = var_spec['name']
                    var_type = var_spec.get('type')

                    # User-declared type from fim.yaml. Some toolchains report
                    # the element size in DWARF for global arrays (e.g.
                    # `unsigned long result[64]` shows up as size=8, not 512).
                    # Keep the user's type around to override DWARF's wrong
                    # size below.
                    user_type = var_type

                    # Tiered resolution.
                    # Tier B (authority for SIZE and address): the symbol
                    # table. st_size is the full byte extent, correct for
                    # arrays; DWARF 'size' is known to report ELEMENT size
                    # for globals on some toolchains, so it never overrides
                    # a nonzero st_size.
                    address = None
                    size = None
                    dwarf_type = None
                    dwarf_size = None
                    try:
                        address, st_size, _isdata = elf_parser.get_object_symbol(var_name)
                        if st_size:
                            size = st_size
                    except Exception:
                        pass
                    # Tier D: DWARF contributes the auto type string for
                    # RENDERING, plus address/size fallback when the symbol
                    # table lacks them.
                    try:
                        var_info = elf_parser.get_variable_info(var_name)
                        dwarf_type = var_info.get('type')
                        dwarf_size = var_info.get('size')
                        if address is None:
                            address = var_info['address']
                    except Exception:
                        pass
                    if address is None:
                        raise StateCaptureError(
                            f"Variable '{var_name}' not found in symbol table or DWARF"
                        )
                    if size and dwarf_size and dwarf_size != size:
                        logger.debug(
                            "Variable '%s': DWARF size %d disagrees with "
                            "symtab st_size %d; trusting st_size",
                            var_name, dwarf_size, size)
                    if size is None and dwarf_size:
                        size = dwarf_size

                    # Tier T: a declared type is a CONTRACT. It renders the
                    # value, and its implied size must AGREE with the ELF;
                    # a mismatch means a stale config or the wrong type and
                    # aborts loudly instead of misreading memory.
                    if user_type:
                        type_size = cls._compute_size_from_type(user_type)
                        if type_size and size and type_size != size:
                            raise StateCaptureError(
                                f"declared type '{user_type}' for variable "
                                f"'{var_name}' is {type_size} bytes but the "
                                f"ELF says the symbol is {size} bytes: stale "
                                f"config or wrong type. Fix the type: entry "
                                f"(or remove it to compare raw bytes)."
                            )
                        if not size:
                            size = type_size
                        var_type = user_type
                    else:
                        # No declaration: DWARF type renders if present,
                        # else var_type stays None and _parse_value returns
                        # raw bytes (byte-exact comparison, hex reporting).
                        var_type = dwarf_type

                    if not size:
                        raise StateCaptureError(
                            f"Cannot determine size for variable '{var_name}': "
                            f"zero-size symbol, no DWARF size, no declared "
                            f"type. Declare type: in the config."
                        )

                    # Read value from memory via GDB
                    raw_value = gdb_controller.read_memory(address, size)

                    # Parse value based on type
                    value = cls._parse_value(raw_value, var_type, size)

                    variables[var_name] = VariableValue(
                        name=var_name,
                        address=address,
                        size=size,
                        value=value,
                        type=var_type
                    )

                    logger.debug(f"Captured variable '{var_name}' at {hex(address)}: "
                               f"{len(value) if isinstance(value, list) else value}")

                except Exception as e:
                    logger.warning(f"Failed to capture variable '{var_spec.get('name')}': {e}")
                    failures.append(f"variable '{var_spec.get('name')}': {e}")

        # Capture raw memory regions
        if memory_region_specs:
            for region_spec in memory_region_specs:
                try:
                    region_name = region_spec['name']
                    address = region_spec['address']
                    size = region_spec['size']

                    # Handle hex string addresses
                    if isinstance(address, str):
                        address = int(address, 16)

                    # Read raw bytes from memory
                    data = gdb_controller.read_memory(address, size)

                    memory_regions[region_name] = MemoryRegion(
                        name=region_name,
                        address=address,
                        size=size,
                        data=data
                    )

                    logger.debug(f"Captured memory region '{region_name}' at {hex(address)}: {size} bytes")

                except Exception as e:
                    logger.warning(f"Failed to capture memory region '{region_spec.get('name')}': {e}")
                    failures.append(f"memory region '{region_spec.get('name')}': {e}")

        # Every declared observable is part of the comparison. Dropping one
        # that failed to read would leave it out of the golden, and compare()
        # only walks the golden's entries, so a corrupted value there could
        # never be seen. All of them are tried first so the error lists
        # every failure at once.
        if failures:
            raise StateCaptureError(
                "observable capture failed for " + "; ".join(failures))

        return cls(
            variables=variables,
            memory_regions=memory_regions,
            capture_timestamp=time.time()
        )

    @staticmethod
    def _compute_size_from_type(var_type: Optional[str]) -> int:
        """
        Compute variable size in bytes from a type string.

        Used when DWARF info is unavailable and size must be inferred from the
        type specified in config (e.g., "int[8192]" → 32768 bytes).

        Args:
            var_type: Type string (e.g., 'int', 'int[8192]', 'float[3][4]')

        Returns:
            Size in bytes, or 0 if type cannot be parsed.
        """
        if not var_type:
            return 0

        # Base type sizes (RISC-V 64-bit, LP64 ABI)
        base_sizes = {
            'int': 4, 'int32_t': 4, 'uint32_t': 4,
            'long': 8, 'int64_t': 8, 'uint64_t': 8,
            'char': 1, 'uint8_t': 1, 'unsigned char': 1,
            'short': 2, 'int16_t': 2, 'uint16_t': 2,
            'float': 4, 'double': 8,
        }

        # Array types: type[N], type[N][M], ...
        if '[' in var_type and ']' in var_type:
            base_type, *dims = var_type.split('[')
            size = base_sizes.get(base_type.strip(), 0)
            try:
                for dim in dims:
                    size *= int(dim.split(']')[0])
            except ValueError:
                return 0
            return size

        # Pointer types
        if '*' in var_type:
            return 8  # 64-bit pointers

        # Scalar types
        return base_sizes.get(var_type, 0)

    # ─────────────────────────────────────────────────────────────────────
    # Type-string parsing tables (single source of truth)
    #
    # Keys are *normalised* type strings (qualifiers stripped, whitespace
    # collapsed). The normalisation step in `_normalise_type` runs before
    # any lookup. Adding a new base type is one line - please also add a
    # round-trip test in tests/test_observable_state.py.
    #
    # NOTE: Endianness is little-endian only. This is correct for RV64
    # (the project's primary target) and for x86. A big-endian target
    # needs endianness threaded through here.
    # ─────────────────────────────────────────────────────────────────────

    _C_QUALIFIERS: ClassVar[Tuple[str, ...]] = ('volatile', 'const', 'restrict', '_Atomic')

    # base_type → (size_bytes, signedness, kind)
    #   kind in {'int', 'float'}
    _BASE_TYPE_TABLE: ClassVar[Dict[str, Tuple[int, bool, str]]] = {
        # 1-byte
        'char':              (1, True,  'int'),
        'signed char':       (1, True,  'int'),
        'int8_t':            (1, True,  'int'),
        'unsigned char':     (1, False, 'int'),
        'uint8_t':           (1, False, 'int'),
        # 2-byte
        'short':             (2, True,  'int'),
        'signed short':      (2, True,  'int'),
        'short int':         (2, True,  'int'),
        'int16_t':           (2, True,  'int'),
        'unsigned short':    (2, False, 'int'),
        'unsigned short int':(2, False, 'int'),
        'uint16_t':          (2, False, 'int'),
        # 4-byte
        'int':               (4, True,  'int'),
        'signed':            (4, True,  'int'),
        'signed int':        (4, True,  'int'),
        'int32_t':           (4, True,  'int'),
        'unsigned':          (4, False, 'int'),
        'unsigned int':      (4, False, 'int'),
        'uint32_t':          (4, False, 'int'),
        # 8-byte (RV64 / LP64 ABI: long == 8)
        'long':              (8, True,  'int'),
        'long int':          (8, True,  'int'),
        'signed long':       (8, True,  'int'),
        'signed long int':   (8, True,  'int'),
        'long long':         (8, True,  'int'),
        'long long int':     (8, True,  'int'),
        'signed long long':  (8, True,  'int'),
        'int64_t':           (8, True,  'int'),
        'unsigned long':     (8, False, 'int'),
        'unsigned long int': (8, False, 'int'),
        'long unsigned int': (8, False, 'int'),
        'unsigned long long':(8, False, 'int'),
        'long long unsigned int': (8, False, 'int'),
        'unsigned long long int': (8, False, 'int'),
        'uint64_t':          (8, False, 'int'),
        # IEEE 754
        'float':             (4, True,  'float'),
        'double':            (8, True,  'float'),
    }

    @classmethod
    def _normalise_type(cls, var_type: str) -> str:
        """
        Strip C qualifiers and collapse whitespace.

        >>> ObservableState._normalise_type('volatile unsigned long')
        'unsigned long'
        >>> ObservableState._normalise_type('  const  int  ')
        'int'
        >>> ObservableState._normalise_type('volatile  double [ 8 ]')
        'double[8]'
        """
        s = var_type
        # Strip qualifiers (token-wise to avoid eating substrings)
        tokens = [t for t in s.replace('[', ' [ ').replace(']', ' ] ').split()
                  if t not in cls._C_QUALIFIERS]
        s = ' '.join(tokens)
        # Collapse the spaces around brackets we just introduced.
        s = s.replace(' [ ', '[').replace(' ] ', ']')
        s = s.replace('[ ', '[').replace(' ]', ']')
        s = s.replace(' [', '[').replace('] ', ']')
        return s.strip()

    @classmethod
    def _parse_value(cls, raw_bytes: bytes, var_type: Optional[str], size: int) -> Any:
        """
        Parse raw bytes into a typed Python value.

        Args:
            raw_bytes: Raw bytes from memory.
            var_type: Variable type string (e.g., 'int', 'char[100]',
                      'double[8]', 'int*'). C qualifiers (volatile/const/
                      restrict/_Atomic) are stripped before lookup.
            size: Total size in bytes.

        Returns:
            Parsed value:
              - int / float for scalars
              - list[int | float] for arrays
              - int for pointer types (the address value, 64-bit)
              - bytes when `var_type` is None (no type info)

        Raises:
            ObservableStateError: if `var_type` is not None but its
                normalised form does not name a known base type. A silent
                int.from_bytes fallback would turn an unparseable type into
                a garbage verdict, so it fails loudly instead.
        """
        if not var_type:
            # No type info - return raw bytes. Callers that store goldens
            # without a type get byte-equivalent comparison, no parsing.
            return raw_bytes

        var_type = cls._normalise_type(var_type)

        # Pointer types: `T *`, `T*` → store as 64-bit address (RV64)
        if '*' in var_type:
            return int.from_bytes(raw_bytes[:8], byteorder='little', signed=False)

        # Array types: `BASE[N]` or multi-dim `BASE[M][N]...`.
        # We split the type into (base_type, [dim0, dim1, ...]) and fold the
        # innermost dim first to produce nested lists. The total byte count
        # we trust is `size`; the bracket dims may be `''` (e.g. `int[]`)
        # in which case we infer from `size`.
        if '[' in var_type and ']' in var_type:
            base_type, dims = cls._split_array_type(var_type)
            spec = cls._BASE_TYPE_TABLE.get(base_type)
            if spec is None:
                raise ObservableStateError(
                    f"_parse_value: unknown array base type {base_type!r} "
                    f"(from {var_type!r}). Add it to "
                    f"fim.analysis.observable_state.ObservableState."
                    f"_BASE_TYPE_TABLE and add a round-trip test."
                )
            elem_size, signed, kind = spec
            total_elems = size // elem_size
            return cls._unpack_array(raw_bytes, elem_size, signed, kind,
                                     dims, total_elems)

        # Scalar types
        spec = cls._BASE_TYPE_TABLE.get(var_type)
        if spec is None:
            raise ObservableStateError(
                f"_parse_value: unknown scalar type {var_type!r}. Add it to "
                f"fim.analysis.observable_state.ObservableState."
                f"_BASE_TYPE_TABLE and add a round-trip test."
            )
        elem_size, signed, kind = spec
        # If `size` is wider than the scalar (e.g. DWARF padding), use
        # the first `elem_size` bytes - caller asked for a scalar.
        return cls._unpack_scalar(raw_bytes[:elem_size], elem_size, signed, kind)

    @staticmethod
    def _split_array_type(var_type: str) -> Tuple[str, List[Optional[int]]]:
        """
        Split `BASE[D0][D1]...[Dn]` into (BASE, [D0, D1, ..., Dn]).

        Each Di is an int when the bracket is non-empty, or None when empty
        (`int[]` → dim = None). Whitespace inside brackets is tolerated.

        >>> ObservableState._split_array_type('double[8]')
        ('double', [8])
        >>> ObservableState._split_array_type('int[3][4]')
        ('int', [3, 4])
        >>> ObservableState._split_array_type('unsigned long[]')
        ('unsigned long', [None])
        """
        # Base type: everything before the first '['
        base_type = var_type.split('[', 1)[0].strip()
        # Remaining: the bracket chunks, in order
        rest = var_type[len(var_type.split('[', 1)[0]):]
        dims: List[Optional[int]] = []
        while '[' in rest and ']' in rest:
            open_idx = rest.index('[')
            close_idx = rest.index(']', open_idx)
            inner = rest[open_idx+1:close_idx].strip()
            if inner == '':
                dims.append(None)
            else:
                try:
                    dims.append(int(inner))
                except ValueError as e:
                    raise ObservableStateError(
                        f"_split_array_type: non-integer array dim {inner!r} "
                        f"in {var_type!r}"
                    ) from e
            rest = rest[close_idx+1:]
        return base_type, dims

    @classmethod
    def _unpack_array(cls, buf: bytes, elem_size: int, signed: bool, kind: str,
                       dims: List[Optional[int]], total_elems: int) -> Any:
        """
        Unpack `total_elems` scalars from `buf` into nested lists shaped by `dims`.

        Dim semantics:
          - Single dim `[N]` → flat list of length `total_elems`.
          - Multi dim `[M][N]` → outer list of length M, each entry a list of N.
          - The innermost dim is the fastest-varying axis (row-major / C layout).

        If `dims` has any None (e.g. `int[]`), we treat the flat length as
        `total_elems` and don't reshape. If `dims` is multi but total doesn't
        match prod(dims), we fall back to flat to avoid silent shape lies.
        """
        # Flat unpack first.
        flat = [
            cls._unpack_scalar(buf[i*elem_size:(i+1)*elem_size],
                               elem_size, signed, kind)
            for i in range(total_elems)
        ]

        # Single or empty-dim → return flat.
        if len(dims) <= 1:
            return flat

        # Multi-dim. If any None or product mismatches `total_elems`, log + flat.
        if any(d is None for d in dims):
            return flat
        prod = 1
        for d in dims:
            prod *= d
        if prod != total_elems:
            logger.warning(
                "Array dims %r imply %d elems but buffer holds %d. "
                "Returning flat list to avoid lying about shape.",
                dims, prod, total_elems
            )
            return flat

        # Fold innermost-first. For dims=[M, N], we group into rows of N.
        def fold(items: List[Any], shape: List[int]) -> Any:
            if len(shape) == 1:
                return items
            row_len = 1
            for d in shape[1:]:
                row_len *= d
            return [
                fold(items[i*row_len:(i+1)*row_len], shape[1:])
                for i in range(shape[0])
            ]

        return fold(flat, dims)

    @staticmethod
    def _unpack_scalar(buf: bytes, elem_size: int, signed: bool, kind: str) -> Any:
        """Single-scalar unpacker dispatched from _parse_value."""
        if kind == 'int':
            return int.from_bytes(buf, byteorder='little', signed=signed)
        if kind == 'float':
            import struct
            fmt = '<f' if elem_size == 4 else '<d'
            return struct.unpack(fmt, buf)[0]
        raise ObservableStateError(
            f"_unpack_scalar: unknown kind {kind!r} (internal bug - "
            f"_BASE_TYPE_TABLE entry has invalid third tuple element)"
        )

    def compare(
        self,
        other: 'ObservableState',
        tolerance: Optional[float] = None,
        variable_tolerances: Optional[Dict[str, float]] = None,
    ) -> Tuple[bool, List[StateDifference]]:
        """
        Compare this state against another state.

        Args:
            other: Other ObservableState to compare against
            tolerance: Optional tolerance for floating-point comparison

        Returns:
            Tuple of (match: bool, differences: List[StateDifference])
            - match is True if states are identical within tolerance
            - differences lists all detected differences

        Raises:
            StateComparisonError: If comparison fails
        """
        tolerance = checked_tolerance(tolerance)
        variable_tolerances = {
            k: checked_tolerance(v, k) for k, v in (variable_tolerances or {}).items()
        }
        for side, state in (("golden", self), ("observed", other)):
            if state.missing_outputs:
                raise StateComparisonError(
                    f"Incomplete {side} capture, unavailable outputs "
                    + ", ".join(state.missing_outputs)
                )
        differences = []

        # Compare variables
        for var_name, expected_var in self.variables.items():
            if var_name not in other.variables:
                differences.append(StateDifference(
                    variable_name=var_name,
                    diff_type='missing',
                    expected=expected_var.value,
                    actual=None
                ))
                continue

            actual_var = other.variables[var_name]

            # Compare values
            # A variable's own tolerance (observable_outputs.variables[i]
            # .tolerance) wins over the campaign-wide one.
            var_tol = variable_tolerances.get(var_name, tolerance)
            var_diffs = self._compare_values(
                var_name,
                expected_var.value,
                actual_var.value,
                var_tol
            )
            differences.extend(var_diffs)

        # Compare memory regions
        for region_name, expected_region in self.memory_regions.items():
            if region_name not in other.memory_regions:
                differences.append(StateDifference(
                    variable_name=region_name,
                    diff_type='missing',
                    expected=f"{expected_region.size} bytes",
                    actual=None
                ))
                continue

            actual_region = other.memory_regions[region_name]

            # A short read is a difference, not a match on the common prefix.
            if len(expected_region.data) != len(actual_region.data):
                differences.append(StateDifference(
                    variable_name=region_name,
                    diff_type='memory_length',
                    expected=len(expected_region.data),
                    actual=len(actual_region.data),
                ))
                continue

            # Byte-by-byte comparison
            if expected_region.data != actual_region.data:
                # Find first differing byte
                for offset in range(min(len(expected_region.data), len(actual_region.data))):
                    if expected_region.data[offset] != actual_region.data[offset]:
                        differences.append(StateDifference(
                            variable_name=region_name,
                            diff_type='memory_byte',
                            expected=expected_region.data[offset],
                            actual=actual_region.data[offset],
                            location=f"offset {offset}"
                        ))
                        break

        match = len(differences) == 0
        return match, differences

    @staticmethod
    def _compare_values(
        var_name: str,
        expected: Any,
        actual: Any,
        tolerance: Optional[float]
    ) -> List[StateDifference]:
        """
        Compare two values (scalar or array) with optional tolerance.

        Returns:
            List of StateDifference objects for any differences found
        """
        differences = []

        # Array comparison
        if isinstance(expected, list) and isinstance(actual, list):
            if len(expected) != len(actual):
                differences.append(StateDifference(
                    variable_name=var_name,
                    diff_type='array_length',
                    expected=len(expected),
                    actual=len(actual)
                ))
                return differences

            # Element-wise comparison
            for i, (exp_elem, act_elem) in enumerate(zip(expected, actual)):
                if isinstance(exp_elem, list) and isinstance(act_elem, list):
                    # Multi-dimensional array: recurse so inner elements get
                    # the same tolerance and NaN handling as a flat array.
                    for d in ObservableState._compare_values(
                            var_name, exp_elem, act_elem, tolerance):
                        differences.append(dataclasses.replace(
                            d, location=f"{i}" + (f",{d.location}" if d.location else "")))
                elif isinstance(exp_elem, (int, float)) and isinstance(act_elem, (int, float)):
                    if _numbers_differ(exp_elem, act_elem, tolerance):
                        differences.append(StateDifference(
                            variable_name=var_name,
                            diff_type='array_element',
                            expected=exp_elem,
                            actual=act_elem,
                            location=str(i)
                        ))
                elif exp_elem != act_elem:
                    differences.append(StateDifference(
                        variable_name=var_name,
                        diff_type='array_element',
                        expected=exp_elem,
                        actual=act_elem,
                        location=str(i)
                    ))

        # Scalar comparison
        elif isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
            if _numbers_differ(expected, actual, tolerance):
                differences.append(StateDifference(
                    variable_name=var_name,
                    diff_type='value',
                    expected=expected,
                    actual=actual
                ))

        # Bytes comparison (Tier B verdict path)
        elif isinstance(expected, bytes) and isinstance(actual, bytes):
            if tolerance:
                raise StateComparisonError(
                    f"tolerance comparison requires a typed variable, but "
                    f"'{var_name}' compares as raw bytes: declare type: in "
                    f"the config (bytes cannot express an epsilon)."
                )
            if expected != actual:
                differences.append(StateDifference(
                    variable_name=var_name,
                    diff_type='value',
                    expected=expected.hex(),
                    actual=actual.hex()
                ))

        # Mixed representation: one side bytes, the other typed. This means
        # golden and capture were taken under DIFFERENT configs (typed vs
        # untyped) - silently reporting a diff here would manufacture a
        # false SDC (the 2026-06 array-length incident class). Fail loudly.
        elif isinstance(expected, (bytes, bytearray)) != isinstance(actual, (bytes, bytearray)):
            raise StateComparisonError(
                f"golden and captured state disagree on representation for "
                f"'{var_name}' (typed vs raw bytes): the golden was taken "
                f"with a different type: configuration. Re-run the golden."
            )

        # Generic comparison
        elif expected != actual:
            differences.append(StateDifference(
                variable_name=var_name,
                diff_type='value',
                expected=expected,
                actual=actual
            ))

        return differences

    def to_dict(self) -> Dict[str, Any]:
        """
        Convert state to dictionary for JSON serialization.

        Returns:
            Dictionary representation suitable for JSON
        """
        return {
            'variables': {
                name: var.to_dict() for name, var in self.variables.items()
            },
            'memory_regions': {
                name: region.to_dict() for name, region in self.memory_regions.items()
            },
            'capture_timestamp': self.capture_timestamp,
            **({'missing_outputs': list(self.missing_outputs)} if self.missing_outputs else {}),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'ObservableState':
        """
        Create ObservableState from dictionary (JSON deserialization).

        Args:
            data: Dictionary containing state data

        Returns:
            ObservableState instance
        """
        variables = {
            name: VariableValue.from_dict(var_data)
            for name, var_data in data.get('variables', {}).items()
        }

        memory_regions = {
            name: MemoryRegion.from_dict(region_data)
            for name, region_data in data.get('memory_regions', {}).items()
        }

        return cls(
            variables=variables,
            memory_regions=memory_regions,
            capture_timestamp=data.get('capture_timestamp'),
            missing_outputs=tuple(data.get('missing_outputs', ())),
        )

    def to_json(self, path: Path) -> None:
        """
        Save state to JSON file.

        Args:
            path: Path to JSON file
        """
        with open(path, 'w') as f:
            json.dump(self.to_dict(), f, indent=2)
        logger.debug(f"Saved observable state to {path}")

    @classmethod
    def from_json(cls, path: Path) -> 'ObservableState':
        """
        Load state from JSON file.

        Args:
            path: Path to JSON file

        Returns:
            ObservableState instance

        Raises:
            ObservableStateError: If file cannot be read or parsed
        """
        try:
            with open(path, 'r') as f:
                data = load_state_json(f)
            return cls.from_dict(data)
        except Exception as e:
            raise ObservableStateError(f"Failed to load state from {path}: {e}")
