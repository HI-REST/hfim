# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Tests for ObservableState class - variable-based SDC detection.

Tests cover:
- State capture from GDB
- Value parsing for different types (scalars, arrays, pointers)
- State comparison with exact and tolerance modes
- Serialization/deserialization (JSON round-trip)
- Diff reporting for different data structures
"""

import pytest
import json
import tempfile
from pathlib import Path
from unittest.mock import Mock, MagicMock, patch

from fim.analysis.observable_state import (
    ObservableState,
    VariableValue,
    MemoryRegion,
    StateDifference,
    ObservableStateError,
    StateCaptureError,
    StateComparisonError
)


class TestVariableValue:
    """Test VariableValue dataclass."""

    def test_creation(self):
        """Test creating VariableValue."""
        var = VariableValue(
            name='test_var',
            address=0x80001000,
            size=4,
            value=42,
            type='int'
        )
        assert var.name == 'test_var'
        assert var.address == 0x80001000
        assert var.size == 4
        assert var.value == 42
        assert var.type == 'int'

    def test_to_dict(self):
        """Test VariableValue to_dict conversion."""
        var = VariableValue(
            name='array_var',
            address=0x80002000,
            size=400,
            value=[1, 2, 3, 4, 5],
            type='int[5]'
        )
        result = var.to_dict()
        assert result['name'] == 'array_var'
        assert result['address'] == '0x80002000'
        assert result['size'] == 400
        assert result['value'] == [1, 2, 3, 4, 5]
        assert result['type'] == 'int[5]'

    def test_from_dict(self):
        """Test VariableValue from_dict deserialization."""
        data = {
            'name': 'result',
            'address': '0x80003000',
            'size': 8,
            'value': 12345,
            'type': 'int64_t'
        }
        var = VariableValue.from_dict(data)
        assert var.name == 'result'
        assert var.address == 0x80003000
        assert var.size == 8
        assert var.value == 12345
        assert var.type == 'int64_t'

    def test_immutability(self):
        """Test that VariableValue is immutable (frozen)."""
        var = VariableValue(
            name='const_var',
            address=0x80001000,
            size=4,
            value=100,
            type='int'
        )
        with pytest.raises(AttributeError):
            var.value = 200  # Should raise due to frozen=True


class TestMemoryRegion:
    """Test MemoryRegion dataclass."""

    def test_creation(self):
        """Test creating MemoryRegion."""
        region = MemoryRegion(
            name='output_buffer',
            address=0x90000000,
            size=64,
            data=b'\x00' * 64
        )
        assert region.name == 'output_buffer'
        assert region.address == 0x90000000
        assert region.size == 64
        assert len(region.data) == 64

    def test_to_dict(self):
        """Test MemoryRegion to_dict conversion."""
        region = MemoryRegion(
            name='stack_region',
            address=0x7FFF0000,
            size=4,
            data=b'\x01\x02\x03\x04'
        )
        result = region.to_dict()
        assert result['name'] == 'stack_region'
        assert result['address'] == '0x7fff0000'
        assert result['size'] == 4
        assert result['data'] == [1, 2, 3, 4]

    def test_from_dict(self):
        """Test MemoryRegion from_dict deserialization."""
        data = {
            'name': 'heap_data',
            'address': '0xA0000000',
            'size': 3,
            'data': [0xAA, 0xBB, 0xCC]
        }
        region = MemoryRegion.from_dict(data)
        assert region.name == 'heap_data'
        assert region.address == 0xA0000000
        assert region.size == 3
        assert region.data == b'\xAA\xBB\xCC'


class TestStateDifference:
    """Test StateDifference dataclass."""

    def test_scalar_diff_str(self):
        """Test StateDifference string representation for scalar."""
        diff = StateDifference(
            variable_name='counter',
            diff_type='value',
            expected=42,
            actual=43
        )
        assert str(diff) == 'counter: expected 42, got 43'

    def test_array_diff_str(self):
        """Test StateDifference string representation for array element."""
        diff = StateDifference(
            variable_name='sorted_array',
            diff_type='array_element',
            expected=100,
            actual=101,
            location='5'
        )
        assert str(diff) == 'sorted_array[5]: expected 100, got 101'


class TestObservableStateCapture:
    """Test ObservableState.capture() classmethod."""

    def test_capture_single_int_variable(self):
        """Test capturing a single integer variable."""
        # Mock GDB controller
        gdb_mock = Mock()
        gdb_mock.read_memory.return_value = b'\x2A\x00\x00\x00'  # 42 little-endian

        # Mock ELF parser
        elf_mock = Mock()
        elf_mock.get_variable_info.return_value = {
            'address': 0x80001000,
            'size': 4,
            'type': 'int'
        }

        variable_specs = [{'name': 'result', 'type': 'int'}]

        state = ObservableState.capture(gdb_mock, elf_mock, variable_specs=variable_specs)

        # Verify GDB was called correctly
        elf_mock.get_variable_info.assert_called_once_with('result')
        gdb_mock.read_memory.assert_called_once_with(0x80001000, 4)

        # Verify captured state
        assert 'result' in state.variables
        var = state.variables['result']
        assert var.address == 0x80001000
        assert var.size == 4
        assert var.value == 42
        assert var.type == 'int'

    def test_capture_int_array(self):
        """Test capturing an integer array."""
        # Mock GDB controller - return 5 integers
        array_bytes = b''
        for val in [10, 20, 30, 40, 50]:
            array_bytes += val.to_bytes(4, byteorder='little', signed=True)

        gdb_mock = Mock()
        gdb_mock.read_memory.return_value = array_bytes

        # Mock ELF parser
        elf_mock = Mock()
        elf_mock.get_variable_info.return_value = {
            'address': 0x80002000,
            'size': 20,  # 5 ints * 4 bytes
            'type': 'int[5]'
        }

        variable_specs = [{'name': 'data', 'type': 'int[5]'}]

        state = ObservableState.capture(gdb_mock, elf_mock, variable_specs=variable_specs)

        assert 'data' in state.variables
        var = state.variables['data']
        assert var.value == [10, 20, 30, 40, 50]
        assert var.type == 'int[5]'

    def test_capture_char_array(self):
        """Test capturing a char array."""
        string_bytes = b'Hello\x00\x00\x00'

        gdb_mock = Mock()
        gdb_mock.read_memory.return_value = string_bytes

        elf_mock = Mock()
        elf_mock.get_variable_info.return_value = {
            'address': 0x80003000,
            'size': 8,
            'type': 'char[8]'
        }

        variable_specs = [{'name': 'message', 'type': 'char[8]'}]

        state = ObservableState.capture(gdb_mock, elf_mock, variable_specs=variable_specs)

        assert 'message' in state.variables
        var = state.variables['message']
        assert var.value == [72, 101, 108, 108, 111, 0, 0, 0]  # 'Hello' + nulls

    def test_capture_pointer(self):
        """Test capturing a pointer variable."""
        # 64-bit address: 0x80001234
        pointer_bytes = (0x80001234).to_bytes(8, byteorder='little', signed=False)

        gdb_mock = Mock()
        gdb_mock.read_memory.return_value = pointer_bytes

        elf_mock = Mock()
        elf_mock.get_variable_info.return_value = {
            'address': 0x80004000,
            'size': 8,
            'type': 'int*'
        }

        variable_specs = [{'name': 'ptr', 'type': 'int*'}]

        state = ObservableState.capture(gdb_mock, elf_mock, variable_specs=variable_specs)

        assert 'ptr' in state.variables
        var = state.variables['ptr']
        assert var.value == 0x80001234

    def test_capture_memory_region(self):
        """Test capturing raw memory region."""
        region_data = b'\xDE\xAD\xBE\xEF'

        gdb_mock = Mock()
        gdb_mock.read_memory.return_value = region_data

        elf_mock = Mock()  # Not used for memory regions

        memory_region_specs = [
            {'name': 'output_buf', 'address': 0x90000000, 'size': 4}
        ]

        state = ObservableState.capture(
            gdb_mock,
            elf_mock,
            memory_region_specs=memory_region_specs
        )

        # Verify GDB was called correctly
        gdb_mock.read_memory.assert_called_once_with(0x90000000, 4)

        # Verify captured memory region
        assert 'output_buf' in state.memory_regions
        region = state.memory_regions['output_buf']
        assert region.address == 0x90000000
        assert region.size == 4
        assert region.data == b'\xDE\xAD\xBE\xEF'

    def test_capture_hex_string_address(self):
        """Test capturing memory region with hex string address."""
        gdb_mock = Mock()
        gdb_mock.read_memory.return_value = b'\x00\x00\x00\x00'

        elf_mock = Mock()

        memory_region_specs = [
            {'name': 'result', 'address': '0xA0000000', 'size': 4}
        ]

        state = ObservableState.capture(
            gdb_mock,
            elf_mock,
            memory_region_specs=memory_region_specs
        )

        # Verify hex string was converted to int
        gdb_mock.read_memory.assert_called_once_with(0xA0000000, 4)
        assert state.memory_regions['result'].address == 0xA0000000

    def test_capture_failure_raises(self):
        """A variable that cannot be read fails the capture. Dropping it
        would leave it out of the golden, where compare() never looks."""
        gdb_mock = Mock()
        gdb_mock.read_memory.side_effect = Exception("GDB read error")

        elf_mock = Mock()
        elf_mock.get_variable_info.return_value = {
            'address': 0x80001000,
            'size': 4,
            'type': 'int'
        }

        variable_specs = [{'name': 'faulty_var', 'type': 'int'}]

        with pytest.raises(StateCaptureError, match="faulty_var"):
            ObservableState.capture(gdb_mock, elf_mock, variable_specs=variable_specs)


class TestObservableStateComparison:
    """Test ObservableState.compare() method."""

    def test_compare_identical_scalars(self):
        """Test comparing identical scalar variables."""
        state1 = ObservableState(variables={
            'counter': VariableValue('counter', 0x80001000, 4, 42, 'int')
        })
        state2 = ObservableState(variables={
            'counter': VariableValue('counter', 0x80001000, 4, 42, 'int')
        })

        match, diffs = state1.compare(state2)
        assert match is True
        assert len(diffs) == 0

    def test_compare_different_scalars(self):
        """Test comparing different scalar variables."""
        state1 = ObservableState(variables={
            'result': VariableValue('result', 0x80001000, 4, 100, 'int')
        })
        state2 = ObservableState(variables={
            'result': VariableValue('result', 0x80001000, 4, 101, 'int')
        })

        match, diffs = state1.compare(state2)
        assert match is False
        assert len(diffs) == 1
        assert diffs[0].variable_name == 'result'
        assert diffs[0].expected == 100
        assert diffs[0].actual == 101

    def test_compare_identical_arrays(self):
        """Test comparing identical array variables."""
        state1 = ObservableState(variables={
            'data': VariableValue('data', 0x80002000, 20, [1, 2, 3, 4, 5], 'int[5]')
        })
        state2 = ObservableState(variables={
            'data': VariableValue('data', 0x80002000, 20, [1, 2, 3, 4, 5], 'int[5]')
        })

        match, diffs = state1.compare(state2)
        assert match is True
        assert len(diffs) == 0

    def test_compare_array_element_diff(self):
        """Test comparing arrays with single element difference."""
        state1 = ObservableState(variables={
            'sorted_array': VariableValue('sorted_array', 0x80002000, 20,
                                         [10, 20, 30, 40, 50], 'int[5]')
        })
        state2 = ObservableState(variables={
            'sorted_array': VariableValue('sorted_array', 0x80002000, 20,
                                         [10, 20, 31, 40, 50], 'int[5]')
        })

        match, diffs = state1.compare(state2)
        assert match is False
        assert len(diffs) == 1
        assert diffs[0].variable_name == 'sorted_array'
        assert diffs[0].diff_type == 'array_element'
        assert diffs[0].location == '2'
        assert diffs[0].expected == 30
        assert diffs[0].actual == 31

    def test_compare_array_multiple_diffs(self):
        """Test comparing arrays with multiple differences."""
        state1 = ObservableState(variables={
            'data': VariableValue('data', 0x80002000, 12, [1, 2, 3], 'int[3]')
        })
        state2 = ObservableState(variables={
            'data': VariableValue('data', 0x80002000, 12, [1, 99, 99], 'int[3]')
        })

        match, diffs = state1.compare(state2)
        assert match is False
        assert len(diffs) == 2
        assert diffs[0].location == '1'
        assert diffs[1].location == '2'

    def test_compare_with_tolerance(self):
        """Test comparison with floating-point tolerance."""
        state1 = ObservableState(variables={
            'value': VariableValue('value', 0x80001000, 4, 100, 'int')
        })
        state2 = ObservableState(variables={
            'value': VariableValue('value', 0x80001000, 4, 101, 'int')
        })

        # Without tolerance: difference detected
        match, diffs = state1.compare(state2, tolerance=None)
        assert match is False
        assert len(diffs) == 1

        # With tolerance: difference masked
        match, diffs = state1.compare(state2, tolerance=2.0)
        assert match is True
        assert len(diffs) == 0

    def test_compare_memory_regions_identical(self):
        """Test comparing identical memory regions."""
        state1 = ObservableState(memory_regions={
            'buffer': MemoryRegion('buffer', 0x90000000, 4, b'\x01\x02\x03\x04')
        })
        state2 = ObservableState(memory_regions={
            'buffer': MemoryRegion('buffer', 0x90000000, 4, b'\x01\x02\x03\x04')
        })

        match, diffs = state1.compare(state2)
        assert match is True
        assert len(diffs) == 0

    def test_compare_memory_regions_different(self):
        """Test comparing different memory regions."""
        state1 = ObservableState(memory_regions={
            'stack': MemoryRegion('stack', 0x7FFF0000, 4, b'\xAA\xBB\xCC\xDD')
        })
        state2 = ObservableState(memory_regions={
            'stack': MemoryRegion('stack', 0x7FFF0000, 4, b'\xAA\xBB\x00\xDD')
        })

        match, diffs = state1.compare(state2)
        assert match is False
        assert len(diffs) == 1
        assert diffs[0].variable_name == 'stack'
        assert diffs[0].diff_type == 'memory_byte'
        assert diffs[0].location == 'offset 2'

    def test_compare_missing_variable(self):
        """Test comparing when variable is missing in other state."""
        state1 = ObservableState(variables={
            'var1': VariableValue('var1', 0x80001000, 4, 42, 'int'),
            'var2': VariableValue('var2', 0x80002000, 4, 100, 'int')
        })
        state2 = ObservableState(variables={
            'var1': VariableValue('var1', 0x80001000, 4, 42, 'int')
        })

        match, diffs = state1.compare(state2)
        assert match is False
        assert len(diffs) == 1
        assert diffs[0].diff_type == 'missing'
        assert diffs[0].variable_name == 'var2'


class TestObservableStateSerialization:
    """Test ObservableState JSON serialization/deserialization."""

    def test_to_dict(self):
        """Test converting state to dictionary."""
        state = ObservableState(
            variables={
                'result': VariableValue('result', 0x80001000, 4, 42, 'int')
            },
            memory_regions={
                'buffer': MemoryRegion('buffer', 0x90000000, 4, b'\x01\x02\x03\x04')
            },
            capture_timestamp=1234567890.0
        )

        result = state.to_dict()

        assert 'variables' in result
        assert 'result' in result['variables']
        assert result['variables']['result']['address'] == '0x80001000'
        assert result['variables']['result']['value'] == 42

        assert 'memory_regions' in result
        assert 'buffer' in result['memory_regions']
        assert result['memory_regions']['buffer']['data'] == [1, 2, 3, 4]

        assert result['capture_timestamp'] == 1234567890.0

    def test_from_dict(self):
        """Test creating state from dictionary."""
        data = {
            'variables': {
                'counter': {
                    'name': 'counter',
                    'address': '0x80001000',
                    'size': 4,
                    'value': 100,
                    'type': 'int'
                }
            },
            'memory_regions': {
                'heap': {
                    'name': 'heap',
                    'address': '0xA0000000',
                    'size': 3,
                    'data': [0xAA, 0xBB, 0xCC]
                }
            },
            'capture_timestamp': 9876543210.0
        }

        state = ObservableState.from_dict(data)

        assert 'counter' in state.variables
        assert state.variables['counter'].value == 100
        assert state.variables['counter'].address == 0x80001000

        assert 'heap' in state.memory_regions
        assert state.memory_regions['heap'].data == b'\xAA\xBB\xCC'

        assert state.capture_timestamp == 9876543210.0

    def test_json_round_trip(self):
        """Test JSON serialization round-trip."""
        original_state = ObservableState(
            variables={
                'array': VariableValue('array', 0x80002000, 20,
                                      [10, 20, 30, 40, 50], 'int[5]')
            },
            memory_regions={
                'output': MemoryRegion('output', 0x90000000, 4, b'\xDE\xAD\xBE\xEF')
            },
            capture_timestamp=1111111111.0
        )

        with tempfile.NamedTemporaryFile(mode='w', delete=False, suffix='.json') as f:
            temp_path = Path(f.name)

        try:
            # Save to JSON
            original_state.to_json(temp_path)

            # Load from JSON
            loaded_state = ObservableState.from_json(temp_path)

            # Verify equality
            assert 'array' in loaded_state.variables
            assert loaded_state.variables['array'].value == [10, 20, 30, 40, 50]

            assert 'output' in loaded_state.memory_regions
            assert loaded_state.memory_regions['output'].data == b'\xDE\xAD\xBE\xEF'

            assert loaded_state.capture_timestamp == 1111111111.0

        finally:
            temp_path.unlink()

    def test_from_json_invalid_file(self):
        """Test loading from non-existent JSON file."""
        with pytest.raises(ObservableStateError):
            ObservableState.from_json(Path('/nonexistent/file.json'))


class TestObservableStateImmutability:
    """Test that ObservableState is truly immutable."""

    def test_state_frozen(self):
        """Test that ObservableState dataclass is frozen."""
        state = ObservableState(variables={
            'var': VariableValue('var', 0x80001000, 4, 42, 'int')
        })

        with pytest.raises(AttributeError):
            state.variables = {}  # Should raise due to frozen=True

    def test_internal_dicts_are_copies(self):
        """Test that modifying internal dicts doesn't affect state."""
        vars_dict = {
            'counter': VariableValue('counter', 0x80001000, 4, 100, 'int')
        }
        state = ObservableState(variables=vars_dict)

        # Modify original dict
        vars_dict['new_var'] = VariableValue('new_var', 0x80002000, 4, 200, 'int')

        # State should remain unchanged
        assert 'new_var' not in state.variables
        assert len(state.variables) == 1


# ─────────────────────────────────────────────────────────────────────────────
# Array-branch parser
#
# `unsigned long result[64]`, `uint64_t result[N]`, `double result[N]` and
# `float result[N]` must take the array branch, not fall through to the
# giant-int fallback at the end of _parse_value. With the same parser on
# both sides byte-equivalent goldens would still compare equal, but
# state_dump.json would be unreadable and downstream reporting would see
# garbage.
# ─────────────────────────────────────────────────────────────────────────────


def test_parse_value_double_array():
    """double[N] arrays parse as Python list of floats, not single giant int."""
    import struct
    expected = [1.0, 2.5, -3.25, 0.0, 1e10, -1e-10, 3.141592653589793, 42.0]
    raw = b''.join(struct.pack('<d', v) for v in expected)
    parsed = ObservableState._parse_value(raw, 'double[8]', len(raw))

    assert isinstance(parsed, list), (
        "double[8] must parse as list, not single int. "
        f"Got {type(parsed).__name__}: {parsed!r}"
    )
    assert len(parsed) == 8
    for got, want in zip(parsed, expected):
        assert got == pytest.approx(want)


def test_parse_value_float_array():
    """float[N] arrays parse as list of Python floats."""
    import struct
    expected = [1.0, 2.5, -3.25, 0.0]
    raw = b''.join(struct.pack('<f', v) for v in expected)
    parsed = ObservableState._parse_value(raw, 'float[4]', len(raw))

    assert isinstance(parsed, list)
    assert len(parsed) == 4
    for got, want in zip(parsed, expected):
        assert got == pytest.approx(want, rel=1e-6)


def test_parse_value_uint64_array():
    """uint64_t[N] arrays parse as list of ints, not one packed int."""
    expected = [0, 1, 1, 2, 3, 5, 8, 13, 21, 34]
    raw = b''.join(v.to_bytes(8, 'little', signed=False) for v in expected)
    parsed = ObservableState._parse_value(raw, 'uint64_t[10]', len(raw))

    assert isinstance(parsed, list), (
        "uint64_t[10] must parse as list, not single int. "
        f"Got {type(parsed).__name__}: {parsed!r}"
    )
    assert parsed == expected


def test_parse_value_unsigned_long_array():
    """unsigned long[N] arrays parse as list."""
    expected = [10, 20, 30, 40, 50, 60, 70, 80]
    raw = b''.join(v.to_bytes(8, 'little', signed=False) for v in expected)
    parsed = ObservableState._parse_value(raw, 'unsigned long[8]', len(raw))

    assert isinstance(parsed, list), (
        "unsigned long[8] must parse as list. "
        "Falling through to the int fallback renders the whole "
        "64-byte array as one giant int."
    )
    assert parsed == expected


def test_parse_value_long_unsigned_int_array():
    """`long unsigned int[N]` (alternative DWARF spelling) parses as list."""
    expected = [100, 200, 300, 400]
    raw = b''.join(v.to_bytes(8, 'little', signed=False) for v in expected)
    parsed = ObservableState._parse_value(raw, 'long unsigned int[4]', len(raw))

    assert isinstance(parsed, list)
    assert parsed == expected


def test_parse_value_scalar_double_and_float():
    """Scalar double / float parse as Python float, not int."""
    import struct
    raw_d = struct.pack('<d', 3.141592653589793)
    raw_f = struct.pack('<f', 2.5)

    parsed_d = ObservableState._parse_value(raw_d, 'double', 8)
    parsed_f = ObservableState._parse_value(raw_f, 'float', 4)

    assert isinstance(parsed_d, float)
    assert parsed_d == pytest.approx(3.141592653589793)
    assert isinstance(parsed_f, float)
    assert parsed_f == pytest.approx(2.5, rel=1e-6)


def test_parse_value_scalar_long_unsigned_int():
    """Scalar `long unsigned int` parses as unsigned, not signed."""
    # Big enough to flip the sign bit in 64-bit two's complement
    big = 0xFFFFFFFFFFFFFFFE
    raw = big.to_bytes(8, 'little', signed=False)
    parsed = ObservableState._parse_value(raw, 'long unsigned int', 8)
    assert parsed == big


def test_parse_value_int_array_still_works():
    """Regression: the original int[N] code path must still work after the fix."""
    expected = [-3, -2, -1, 0, 1, 2, 3]
    raw = b''.join(v.to_bytes(4, 'little', signed=True) for v in expected)
    parsed = ObservableState._parse_value(raw, 'int[7]', len(raw))

    assert isinstance(parsed, list)
    assert parsed == expected


def test_parse_value_char_array_still_works():
    """Regression: char[N] still returns list of byte ints."""
    raw = b'hello\x00'
    parsed = ObservableState._parse_value(raw, 'char[6]', 6)
    assert isinstance(parsed, list)
    assert parsed == [ord('h'), ord('e'), ord('l'), ord('l'), ord('o'), 0]


# ─────────────────────────────────────────────────────────────────────────────
# No silent fallback; qualifiers stripped
#
# An unknown type string must not fall through to
# `int.from_bytes(raw, 'little', signed=False)`, which would render a
# corrupted verdict as a giant int. `_parse_value` raises
# ObservableStateError on unknown types so the campaign fails loudly at
# parse-time, before wrong verdicts can be reported.
#
# Also: C qualifiers (volatile / const / restrict / _Atomic) are stripped
# before base-type lookup. Real-world fim.yaml entries often mirror the C
# source: `volatile double result[8]`.
# ─────────────────────────────────────────────────────────────────────────────


def test_parse_value_strips_volatile_scalar():
    """`volatile int` is parsed as `int` after qualifier stripping."""
    raw = (-42).to_bytes(4, 'little', signed=True)
    parsed = ObservableState._parse_value(raw, 'volatile int', 4)
    assert parsed == -42


def test_parse_value_strips_volatile_array():
    """`volatile unsigned long[N]` parses as a list."""
    expected = [1, 2, 3, 4]
    raw = b''.join(v.to_bytes(8, 'little', signed=False) for v in expected)
    parsed = ObservableState._parse_value(raw, 'volatile unsigned long[4]', len(raw))
    assert isinstance(parsed, list)
    assert parsed == expected


def test_parse_value_strips_const_scalar():
    """`const double` parses as a Python float."""
    import struct
    raw = struct.pack('<d', 3.14)
    parsed = ObservableState._parse_value(raw, 'const double', 8)
    assert isinstance(parsed, float)
    assert parsed == pytest.approx(3.14)


def test_parse_value_strips_compound_qualifiers():
    """`const volatile unsigned long[N]` strips both qualifiers."""
    expected = [10, 20, 30]
    raw = b''.join(v.to_bytes(8, 'little', signed=False) for v in expected)
    parsed = ObservableState._parse_value(
        raw, 'const volatile unsigned long[3]', len(raw)
    )
    assert parsed == expected


def test_parse_value_strips_restrict_pointer():
    """`int * restrict` parses as a 64-bit address."""
    raw = (0xdeadbeef).to_bytes(8, 'little', signed=False)
    parsed = ObservableState._parse_value(raw, 'int * restrict', 8)
    assert parsed == 0xdeadbeef


def test_parse_value_tolerates_whitespace_inside_brackets():
    """`uint64_t[ 4 ]` and `uint64_t [ 4 ]` both parse correctly."""
    expected = [11, 22, 33, 44]
    raw = b''.join(v.to_bytes(8, 'little', signed=False) for v in expected)

    parsed_a = ObservableState._parse_value(raw, 'uint64_t[ 4 ]', len(raw))
    assert parsed_a == expected

    parsed_b = ObservableState._parse_value(raw, 'uint64_t [ 4 ]', len(raw))
    assert parsed_b == expected

    parsed_c = ObservableState._parse_value(raw, 'uint64_t  [4]', len(raw))
    assert parsed_c == expected


def test_parse_value_unknown_type_raises():
    """Unknown type string raises ObservableStateError, not silent garbage."""
    raw = b'\x00' * 8
    with pytest.raises(ObservableStateError) as excinfo:
        ObservableState._parse_value(raw, 'frobnicator_t', 8)
    msg = str(excinfo.value)
    assert 'frobnicator_t' in msg
    assert '_BASE_TYPE_TABLE' in msg


def test_parse_value_unknown_array_base_raises():
    """Unknown array base type raises with both inner + full type in message."""
    raw = b'\x00' * 16
    with pytest.raises(ObservableStateError) as excinfo:
        ObservableState._parse_value(raw, 'frobnicator_t[2]', 16)
    msg = str(excinfo.value)
    assert 'frobnicator_t' in msg
    assert 'frobnicator_t[2]' in msg


def test_parse_value_pointer_returns_address():
    """`T*` returns the 64-bit address, regardless of T."""
    addr = 0x7fff_ffff_dead_beef
    raw = addr.to_bytes(8, 'little', signed=False)

    for type_str in ('int*', 'char*', 'double *', 'void*', 'unsigned long *'):
        parsed = ObservableState._parse_value(raw, type_str, 8)
        assert parsed == addr, f"pointer parse mismatch for {type_str!r}"


def test_parse_value_strips_doubled_volatile_from_dwarf():
    """
    DWARF empirical falsifier.

    The C906 toolchain (`riscv64-unknown-elf-gcc`) emits the C source's
    `volatile unsigned long result[64]` into DWARF as the literal type
    string `"volatile volatile long unsigned int[64]"` - `volatile` is
    DOUBLED. Compiler propagates the qualifier through the typedef
    chain and applies it twice in the rendered DIE name.

    `_normalise_type` is token-wise (splits on whitespace and filters
    out qualifier tokens), so a doubled `volatile` is stripped just like
    a single one. This test locks the behaviour in - a refactor
    that switched to `s.replace('volatile ', '')` would silently break it
    on this exact real-world input.
    """
    real_dwarf_string = "volatile volatile long unsigned int[64]"

    # Normalisation step: doubled qualifier vanishes, base type intact
    norm = ObservableState._normalise_type(real_dwarf_string)
    assert norm == "long unsigned int[64]", (
        f"DWARF type {real_dwarf_string!r} should normalise to "
        f"'long unsigned int[64]'; got {norm!r}. If a refactor changed "
        f"_normalise_type, ensure it remains token-wise so doubled "
        f"qualifiers are handled."
    )

    # End-to-end: parse 512 bytes (64 × 8B uint) round-trips correctly
    values = list(range(64))
    raw = b''.join(v.to_bytes(8, 'little', signed=False) for v in values)
    parsed = ObservableState._parse_value(raw, real_dwarf_string, len(raw))
    assert parsed == values


def test_normalise_type_table_idempotent():
    """Applying _normalise_type twice yields the same string."""
    for s in (
        '  volatile  unsigned  long  [ 4 ]  ',
        'const int [3][4]',
        'restrict double',
    ):
        once = ObservableState._normalise_type(s)
        twice = ObservableState._normalise_type(once)
        assert once == twice


# ─────────────────────────────────────────────────────────────────────────────
# Multi-dimensional arrays (matrices)
#
# `int[3][4]` must not split on the first `[` and read a flat list of 12,
# which would lose the row/column structure. The parser descends through
# every `[...]` chunk and folds the flat list into nested lists.
#
# Layout: row-major / C layout. For dims=[M, N], the buffer holds M rows
# of N values each, contiguous.
# ─────────────────────────────────────────────────────────────────────────────


def test_parse_value_int_matrix_2d():
    """`int[3][4]` returns a 3×4 nested list (rows of 4)."""
    # 12 ints in row-major order
    flat = list(range(1, 13))
    raw = b''.join(v.to_bytes(4, 'little', signed=True) for v in flat)
    parsed = ObservableState._parse_value(raw, 'int[3][4]', len(raw))

    assert isinstance(parsed, list)
    assert len(parsed) == 3, "outer dim should be 3"
    assert all(isinstance(row, list) and len(row) == 4 for row in parsed), \
        "each inner row should have 4 elements"
    assert parsed == [[1, 2, 3, 4], [5, 6, 7, 8], [9, 10, 11, 12]]


def test_parse_value_double_matrix_2d():
    """`double[2][2]` returns a 2×2 nested float list."""
    import struct
    flat = [1.0, 2.0, 3.0, 4.0]
    raw = b''.join(struct.pack('<d', v) for v in flat)
    parsed = ObservableState._parse_value(raw, 'double[2][2]', len(raw))

    assert parsed == [[pytest.approx(1.0), pytest.approx(2.0)],
                      [pytest.approx(3.0), pytest.approx(4.0)]]


def test_parse_value_uint64_matrix_3d():
    """`uint64_t[2][2][2]` returns a 2×2×2 nested list (8 elems total)."""
    flat = list(range(1, 9))
    raw = b''.join(v.to_bytes(8, 'little', signed=False) for v in flat)
    parsed = ObservableState._parse_value(raw, 'uint64_t[2][2][2]', len(raw))

    assert parsed == [[[1, 2], [3, 4]], [[5, 6], [7, 8]]]


def test_parse_value_flat_array_still_works_with_matrix_workaround():
    """Existing benchmarks that flatten matrices to T[M*N] still get a flat list."""
    flat = list(range(1, 13))
    raw = b''.join(v.to_bytes(4, 'little', signed=True) for v in flat)
    parsed = ObservableState._parse_value(raw, 'int[12]', len(raw))
    # Flat list of 12, NOT nested
    assert parsed == flat
    assert all(isinstance(v, int) for v in parsed)


def test_parse_value_matrix_with_dim_buffer_mismatch_falls_back_to_flat():
    """If dims imply N elems but buffer holds M, return flat (no silent shape lie)."""
    # Declared as 3×4 = 12, but buffer holds only 10 ints (40 bytes)
    flat = list(range(1, 11))
    raw = b''.join(v.to_bytes(4, 'little', signed=True) for v in flat)
    parsed = ObservableState._parse_value(raw, 'int[3][4]', len(raw))
    # Should fall back to flat - better to show the truth than to lie
    # about shape.
    assert parsed == flat
    assert not any(isinstance(v, list) for v in parsed), \
        "should not nest when buffer doesn't match declared dims"


def test_split_array_type_basic():
    """Helper sanity check: _split_array_type splits dims correctly."""
    assert ObservableState._split_array_type('double[8]') == ('double', [8])
    assert ObservableState._split_array_type('int[3][4]') == ('int', [3, 4])
    assert ObservableState._split_array_type('uint64_t[2][2][2]') == (
        'uint64_t', [2, 2, 2]
    )
    assert ObservableState._split_array_type('unsigned long[]') == (
        'unsigned long', [None]
    )


@pytest.mark.parametrize("declared, size", [
    ("int", 4), ("int[8192]", 32768), ("char[100]", 100), ("double *", 8),
    ("int[3][4]", 48), ("double[2][3][4]", 192), ("uint8_t[16][ 16 ]", 256),
    ("int[]", 0), ("int[3][]", 0), ("struct s[2][3]", 0),
])
def test_the_size_of_a_declared_type_counts_every_dimension(declared, size):
    assert ObservableState._compute_size_from_type(declared) == size


def test_a_declared_array_of_arrays_agrees_with_its_symbol():
    """float m[3][4] is 48 bytes in the ELF; read as float[3], the declared
    type was 12 and the capture refused a correct campaign."""
    elf = Mock()
    elf.get_object_symbol.return_value = (0x80001000, 48, True)
    elf.get_variable_info.side_effect = KeyError("no DWARF")
    gdb = Mock()
    gdb.read_memory.return_value = bytes(48)
    state = ObservableState.capture(gdb, elf, [{"name": "m", "type": "float[3][4]"}])
    gdb.read_memory.assert_called_once_with(0x80001000, 48)
    assert state.variables["m"].size == 48
