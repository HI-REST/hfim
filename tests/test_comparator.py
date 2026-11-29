# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Tests for Golden Run Comparator.

These tests verify the comparator's ability to detect output differences
and execution trace divergence in fault injection results.
"""

import json
import pytest
import tempfile
from pathlib import Path

from fim.analysis.comparator import (
    GoldenComparator,
    ComparatorError,
    GoldenDataNotFoundError,
    DivergencePoint,
    OutputDifference
)


@pytest.fixture
def temp_golden_dir():
    """Create temporary golden run directory with test data."""
    with tempfile.TemporaryDirectory() as tmpdir:
        golden_dir = Path(tmpdir) / "golden" / "test_benchmark"
        golden_dir.mkdir(parents=True)

        # Create expected_output.txt
        output_content = "Hello, World!\nTest output line 2\nFinal line"
        with open(golden_dir / "expected_output.txt", 'w') as f:
            f.write(output_content)

        # Create trace.json
        trace_data = {
            "benchmark": "test_benchmark",
            "total_instructions": 1000,
            "sample_interval": 100,
            "trace_entries": 10,
            "trace": [
                {"instruction_count": 0, "pc": 0x10000, "registers": {"ra": 0, "sp": 0x80000}},
                {"instruction_count": 100, "pc": 0x10100, "registers": {"ra": 0x10000, "sp": 0x7fff0}},
                {"instruction_count": 200, "pc": 0x10200, "registers": {"ra": 0x10100, "sp": 0x7ffe0}},
                {"instruction_count": 300, "pc": 0x10300, "registers": {"ra": 0x10200, "sp": 0x7ffd0}},
                {"instruction_count": 400, "pc": 0x10400, "registers": {"ra": 0x10300, "sp": 0x7ffc0}},
            ]
        }
        with open(golden_dir / "trace.json", 'w') as f:
            json.dump(trace_data, f, indent=2)

        yield golden_dir


@pytest.fixture
def temp_golden_dir_no_trace():
    """Create temporary golden run directory without trace.json."""
    with tempfile.TemporaryDirectory() as tmpdir:
        golden_dir = Path(tmpdir) / "golden" / "no_trace"
        golden_dir.mkdir(parents=True)

        # Create only expected_output.txt
        with open(golden_dir / "expected_output.txt", 'w') as f:
            f.write("Output without trace\n")

        yield golden_dir


class TestGoldenComparatorInitialization:
    """Test comparator initialization and data loading."""

    def test_init_valid_directory(self, temp_golden_dir):
        """Test initialization with valid golden directory."""
        comparator = GoldenComparator(str(temp_golden_dir))
        assert comparator.golden_dir == temp_golden_dir
        assert comparator.strict_mode is False
        assert comparator.get_golden_output() == "Hello, World!\nTest output line 2\nFinal line"
        assert comparator.has_golden_trace() is True

    def test_init_nonexistent_directory(self):
        """Test initialization with nonexistent directory raises error."""
        with pytest.raises(GoldenDataNotFoundError) as exc_info:
            GoldenComparator("/nonexistent/golden/dir")
        assert "Golden directory not found" in str(exc_info.value)

    def test_init_missing_output_file(self):
        """Test initialization with missing expected_output.txt raises error."""
        with tempfile.TemporaryDirectory() as tmpdir:
            golden_dir = Path(tmpdir) / "golden" / "missing_output"
            golden_dir.mkdir(parents=True)
            # Don't create expected_output.txt

            with pytest.raises(GoldenDataNotFoundError) as exc_info:
                GoldenComparator(str(golden_dir))
            assert "Golden output file not found" in str(exc_info.value)

    def test_init_without_trace(self, temp_golden_dir_no_trace):
        """Test initialization succeeds without trace.json (optional)."""
        comparator = GoldenComparator(str(temp_golden_dir_no_trace))
        assert comparator.get_golden_output() == "Output without trace\n"
        assert comparator.has_golden_trace() is False
        assert comparator.get_golden_trace() is None

    def test_init_strict_mode(self, temp_golden_dir):
        """Test initialization with strict mode enabled."""
        comparator = GoldenComparator(str(temp_golden_dir), enable_strict_mode=True)
        assert comparator.strict_mode is True


class TestOutputComparison:
    """Test output comparison functionality."""

    def test_compare_output_exact_match(self, temp_golden_dir):
        """Test output comparison with exact match."""
        comparator = GoldenComparator(str(temp_golden_dir))
        actual = "Hello, World!\nTest output line 2\nFinal line"
        assert comparator.compare_output(actual) is True

    def test_compare_output_normalized_match(self, temp_golden_dir):
        """Test output comparison with normalized match (trailing whitespace)."""
        comparator = GoldenComparator(str(temp_golden_dir))
        # Add trailing whitespace and newlines
        actual = "Hello, World!\nTest output line 2\nFinal line   \n\n\n"
        assert comparator.compare_output(actual) is True

    def test_compare_output_line_ending_normalization(self, temp_golden_dir):
        """Test output comparison normalizes line endings."""
        comparator = GoldenComparator(str(temp_golden_dir))
        # Use Windows line endings
        actual = "Hello, World!\r\nTest output line 2\r\nFinal line\r\n"
        assert comparator.compare_output(actual) is True

    def test_compare_output_mismatch(self, temp_golden_dir):
        """Test output comparison detects mismatch."""
        comparator = GoldenComparator(str(temp_golden_dir))
        actual = "Hello, Universe!\nTest output line 2\nFinal line"
        assert comparator.compare_output(actual) is False

    def test_compare_output_strict_mode_fails_on_whitespace(self, temp_golden_dir):
        """Test strict mode fails on whitespace differences."""
        comparator = GoldenComparator(str(temp_golden_dir), enable_strict_mode=True)
        # Exact content but with trailing newline
        actual = "Hello, World!\nTest output line 2\nFinal line\n"
        assert comparator.compare_output(actual) is False

    def test_compare_output_override_strict(self, temp_golden_dir):
        """Test override strict mode per comparison."""
        comparator = GoldenComparator(str(temp_golden_dir), enable_strict_mode=False)
        actual = "Hello, World!\nTest output line 2\nFinal line\n"

        # Override to strict for this comparison
        assert comparator.compare_output(actual, strict=True) is False
        # Use default normalized mode
        assert comparator.compare_output(actual, strict=False) is True


class TestOutputDifference:
    """Test output difference detection."""

    def test_get_output_difference_none_for_match(self, temp_golden_dir):
        """Test get_output_difference returns None for matching output."""
        comparator = GoldenComparator(str(temp_golden_dir))
        actual = "Hello, World!\nTest output line 2\nFinal line"
        diff = comparator.get_output_difference(actual)
        assert diff is None

    def test_get_output_difference_detects_character_change(self, temp_golden_dir):
        """Test output difference detection for character change."""
        comparator = GoldenComparator(str(temp_golden_dir))
        actual = "Hello, Universe!\nTest output line 2\nFinal line"
        diff = comparator.get_output_difference(actual)

        assert diff is not None
        assert diff.position == 7  # Position of 'W' vs 'U'
        assert "World" in diff.golden_excerpt
        assert "Universe" in diff.actual_excerpt

    def test_get_output_difference_detects_truncation(self, temp_golden_dir):
        """Test output difference detection for truncated output."""
        comparator = GoldenComparator(str(temp_golden_dir))
        actual = "Hello, World!"
        diff = comparator.get_output_difference(actual)

        assert diff is not None
        assert diff.position == 13  # End of actual string
        assert diff.length_golden > diff.length_actual

    def test_get_output_difference_detects_extra_content(self, temp_golden_dir):
        """Test output difference detection for extra content."""
        comparator = GoldenComparator(str(temp_golden_dir))
        actual = "Hello, World!\nTest output line 2\nFinal line\nExtra line"
        diff = comparator.get_output_difference(actual)

        assert diff is not None
        assert diff.length_actual > diff.length_golden

    def test_get_output_difference_context_length(self, temp_golden_dir):
        """Test output difference with custom context length."""
        comparator = GoldenComparator(str(temp_golden_dir))
        actual = "Hello, Universe!\nTest output line 2\nFinal line"
        diff = comparator.get_output_difference(actual, context_length=20)

        assert diff is not None
        assert len(diff.golden_excerpt) <= 30  # 10 before + 20 after
        assert len(diff.actual_excerpt) <= 30


class TestTraceComparison:
    """Test execution trace comparison."""

    def test_compare_trace_exact_match(self, temp_golden_dir):
        """Test trace comparison with exact match."""
        comparator = GoldenComparator(str(temp_golden_dir))

        actual_trace = [
            {"instruction_count": 0, "pc": 0x10000},
            {"instruction_count": 100, "pc": 0x10100},
            {"instruction_count": 200, "pc": 0x10200},
            {"instruction_count": 300, "pc": 0x10300},
            {"instruction_count": 400, "pc": 0x10400},
        ]

        divergence = comparator.compare_trace(actual_trace)
        assert divergence is None

    def test_compare_trace_detects_pc_divergence(self, temp_golden_dir):
        """Test trace comparison detects PC divergence."""
        comparator = GoldenComparator(str(temp_golden_dir))

        # Third entry has different PC
        actual_trace = [
            {"instruction_count": 0, "pc": 0x10000},
            {"instruction_count": 100, "pc": 0x10100},
            {"instruction_count": 200, "pc": 0x10999},  # Different PC
            {"instruction_count": 300, "pc": 0x10300},
            {"instruction_count": 400, "pc": 0x10400},
        ]

        divergence = comparator.compare_trace(actual_trace)
        assert divergence is not None
        assert divergence.instruction_index == 2
        assert divergence.golden_pc == 0x10200
        assert divergence.actual_pc == 0x10999
        assert divergence.instruction_count == 200

    def test_compare_trace_detects_length_mismatch(self, temp_golden_dir):
        """Test trace comparison detects length mismatch."""
        comparator = GoldenComparator(str(temp_golden_dir))

        # Shorter trace (early termination)
        actual_trace = [
            {"instruction_count": 0, "pc": 0x10000},
            {"instruction_count": 100, "pc": 0x10100},
            {"instruction_count": 200, "pc": 0x10200},
        ]

        divergence = comparator.compare_trace(actual_trace)
        assert divergence is not None
        assert divergence.instruction_index == 3

    def test_compare_trace_ignores_register_differences(self, temp_golden_dir):
        """Test trace comparison ignores register differences by default."""
        comparator = GoldenComparator(str(temp_golden_dir))

        # Same PC but different registers
        actual_trace = [
            {"instruction_count": 0, "pc": 0x10000, "registers": {"ra": 999, "sp": 0x80000}},
            {"instruction_count": 100, "pc": 0x10100, "registers": {"ra": 888, "sp": 0x7fff0}},
            {"instruction_count": 200, "pc": 0x10200, "registers": {"ra": 777, "sp": 0x7ffe0}},
            {"instruction_count": 300, "pc": 0x10300, "registers": {"ra": 666, "sp": 0x7ffd0}},
            {"instruction_count": 400, "pc": 0x10400, "registers": {"ra": 555, "sp": 0x7ffc0}},
        ]

        # Should match because check_registers=False (default)
        divergence = comparator.compare_trace(actual_trace)
        assert divergence is None

    def test_compare_trace_no_golden_trace(self, temp_golden_dir_no_trace):
        """Test trace comparison returns None when golden trace not available."""
        comparator = GoldenComparator(str(temp_golden_dir_no_trace))

        actual_trace = [
            {"instruction_count": 0, "pc": 0x10000},
        ]

        divergence = comparator.compare_trace(actual_trace)
        assert divergence is None

    def test_compare_trace_empty_actual(self, temp_golden_dir):
        """Test trace comparison with empty actual trace."""
        comparator = GoldenComparator(str(temp_golden_dir))
        actual_trace = []

        divergence = comparator.compare_trace(actual_trace)
        assert divergence is not None
        assert divergence.instruction_index == 0


class TestGoldenDataAccess:
    """Test golden data accessor methods."""

    def test_get_golden_output(self, temp_golden_dir):
        """Test get_golden_output returns correct output."""
        comparator = GoldenComparator(str(temp_golden_dir))
        output = comparator.get_golden_output()
        assert output == "Hello, World!\nTest output line 2\nFinal line"

    def test_get_golden_trace(self, temp_golden_dir):
        """Test get_golden_trace returns trace data."""
        comparator = GoldenComparator(str(temp_golden_dir))
        trace = comparator.get_golden_trace()
        assert trace is not None
        assert trace["benchmark"] == "test_benchmark"
        assert trace["total_instructions"] == 1000
        assert len(trace["trace"]) == 5

    def test_get_golden_instruction_count(self, temp_golden_dir):
        """Test get_golden_instruction_count returns correct count."""
        comparator = GoldenComparator(str(temp_golden_dir))
        count = comparator.get_golden_instruction_count()
        assert count == 1000

    def test_get_golden_instruction_count_no_trace(self, temp_golden_dir_no_trace):
        """Test get_golden_instruction_count returns None without trace."""
        comparator = GoldenComparator(str(temp_golden_dir_no_trace))
        count = comparator.get_golden_instruction_count()
        assert count is None

    def test_has_golden_trace(self, temp_golden_dir, temp_golden_dir_no_trace):
        """Test has_golden_trace returns correct status."""
        comparator_with_trace = GoldenComparator(str(temp_golden_dir))
        assert comparator_with_trace.has_golden_trace() is True

        comparator_no_trace = GoldenComparator(str(temp_golden_dir_no_trace))
        assert comparator_no_trace.has_golden_trace() is False


class TestDivergencePoint:
    """Test DivergencePoint dataclass."""

    def test_divergence_point_str(self):
        """Test DivergencePoint string representation."""
        divergence = DivergencePoint(
            instruction_index=5,
            golden_pc=0x10500,
            actual_pc=0x10999,
            instruction_count=500
        )
        str_repr = str(divergence)
        assert "trace[5]" in str_repr
        assert "0x10500" in str_repr
        assert "0x10999" in str_repr
        assert "500" in str_repr


class TestOutputDifferenceClass:
    """Test OutputDifference dataclass."""

    def test_output_difference_str(self):
        """Test OutputDifference string representation."""
        diff = OutputDifference(
            position=10,
            golden_excerpt="Hello, World",
            actual_excerpt="Hello, Universe",
            length_golden=50,
            length_actual=55
        )
        str_repr = str(diff)
        assert "position 10" in str_repr
        assert "50 chars" in str_repr
        assert "55 chars" in str_repr
        assert "Hello, World" in str_repr
        assert "Hello, Universe" in str_repr


class TestNormalization:
    """Test output normalization."""

    def test_normalize_output_strips_trailing(self, temp_golden_dir):
        """Test normalization strips trailing whitespace."""
        comparator = GoldenComparator(str(temp_golden_dir))
        normalized = comparator._normalize_output("test\n\n\n  ")
        assert normalized == "test"

    def test_normalize_output_line_endings(self, temp_golden_dir):
        """Test normalization converts line endings."""
        comparator = GoldenComparator(str(temp_golden_dir))
        normalized = comparator._normalize_output("line1\r\nline2\rline3\n")
        assert normalized == "line1\nline2\nline3"

    def test_normalize_output_preserves_internal_whitespace(self, temp_golden_dir):
        """Test normalization preserves internal whitespace."""
        comparator = GoldenComparator(str(temp_golden_dir))
        normalized = comparator._normalize_output("  spaces  inside  ")
        assert normalized == "  spaces  inside"

# ============================================================================
# StateComparator Tests
# ============================================================================


@pytest.fixture
def temp_state_golden_dir():
    """Create temporary golden run directory with observable state data."""
    with tempfile.TemporaryDirectory() as tmpdir:
        golden_dir = Path(tmpdir) / "golden" / "test_benchmark"
        golden_dir.mkdir(parents=True)

        # Create observable_state.json with variables and memory regions
        state_data = {
            'variables': {
                'result': {
                    'name': 'result',
                    'address': '0x80001000',
                    'size': 4,
                    'value': 42,
                    'type': 'int'
                },
                'sorted_array': {
                    'name': 'sorted_array',
                    'address': '0x80002000',
                    'size': 20,
                    'value': [1, 2, 3, 4, 5],
                    'type': 'int[5]'
                },
                'checksum': {
                    'name': 'checksum',
                    'address': '0x80003000',
                    'size': 8,
                    'value': 0xDEADBEEF,
                    'type': 'uint64_t'
                }
            },
            'memory_regions': {
                'output_buffer': {
                    'name': 'output_buffer',
                    'address': '0x80010000',
                    'size': 10,
                    'data': [72, 101, 108, 108, 111, 0, 0, 0, 0, 0]  # "Hello\0\0\0\0\0"
                }
            },
            'capture_timestamp': 1234567890.0
        }

        with open(golden_dir / "observable_state.json", 'w') as f:
            json.dump(state_data, f, indent=2)

        # Create minimal expected_output.txt for GoldenComparator compatibility
        with open(golden_dir / "expected_output.txt", 'w') as f:
            f.write("Test output")

        yield golden_dir


class TestStateComparatorInit:
    """Test StateComparator initialization and golden state loading."""

    def test_init_success(self, temp_state_golden_dir):
        """Test successful initialization with valid golden state."""
        from fim.analysis.comparator import StateComparator
        
        comparator = StateComparator(str(temp_state_golden_dir))
        
        assert comparator.has_golden_state()
        assert comparator.get_variable_count() == 3
        assert comparator.get_memory_region_count() == 1

    def test_init_missing_directory(self):
        """Test initialization fails with missing golden directory."""
        from fim.analysis.comparator import StateComparator, GoldenDataNotFoundError
        
        with pytest.raises(GoldenDataNotFoundError, match="Golden directory not found"):
            StateComparator("/nonexistent/path")

    def test_init_missing_state_file(self, temp_golden_dir):
        """Test initialization fails when observable_state.json is missing."""
        from fim.analysis.comparator import StateComparator, GoldenDataNotFoundError
        
        with pytest.raises(GoldenDataNotFoundError, match="observable state file not found"):
            StateComparator(str(temp_golden_dir))

    def test_init_with_tolerance(self, temp_state_golden_dir):
        """Test initialization with tolerance parameter."""
        from fim.analysis.comparator import StateComparator
        
        comparator = StateComparator(str(temp_state_golden_dir), tolerance=0.001)
        assert comparator.tolerance == 0.001

    def test_init_invalid_json(self, temp_state_golden_dir):
        """Test initialization fails with malformed JSON."""
        from fim.analysis.comparator import StateComparator, StateComparisonError
        
        # Overwrite with invalid JSON
        with open(temp_state_golden_dir / "observable_state.json", 'w') as f:
            f.write("{ invalid json }")
        
        with pytest.raises(StateComparisonError, match="Failed to parse"):
            StateComparator(str(temp_state_golden_dir))


class TestStateComparatorComparison:
    """Test StateComparator state comparison functionality."""

    def test_compare_state_exact_match(self, temp_state_golden_dir):
        """Test comparison with exact match."""
        from fim.analysis.comparator import StateComparator
        from fim.analysis.observable_state import ObservableState, VariableValue, MemoryRegion
        
        comparator = StateComparator(str(temp_state_golden_dir))
        
        # Create matching state
        actual_state = ObservableState(
            variables={
                'result': VariableValue('result', 0x80001000, 4, 42, 'int'),
                'sorted_array': VariableValue('sorted_array', 0x80002000, 20, [1, 2, 3, 4, 5], 'int[5]'),
                'checksum': VariableValue('checksum', 0x80003000, 8, 0xDEADBEEF, 'uint64_t')
            },
            memory_regions={
                'output_buffer': MemoryRegion('output_buffer', 0x80010000, 10, 
                                             bytes([72, 101, 108, 108, 111, 0, 0, 0, 0, 0]))
            }
        )
        
        match, differences = comparator.compare_state(actual_state)
        
        assert match is True
        assert len(differences) == 0
        assert comparator.get_sdc_details() == ""

    def test_compare_state_scalar_difference(self, temp_state_golden_dir):
        """Test comparison detects scalar variable difference."""
        from fim.analysis.comparator import StateComparator
        from fim.analysis.observable_state import ObservableState, VariableValue, MemoryRegion
        
        comparator = StateComparator(str(temp_state_golden_dir))
        
        # Create state with different result value
        actual_state = ObservableState(
            variables={
                'result': VariableValue('result', 0x80001000, 4, 99, 'int'),  # Changed from 42 to 99
                'sorted_array': VariableValue('sorted_array', 0x80002000, 20, [1, 2, 3, 4, 5], 'int[5]'),
                'checksum': VariableValue('checksum', 0x80003000, 8, 0xDEADBEEF, 'uint64_t')
            },
            memory_regions={
                'output_buffer': MemoryRegion('output_buffer', 0x80010000, 10,
                                             bytes([72, 101, 108, 108, 111, 0, 0, 0, 0, 0]))
            }
        )
        
        match, differences = comparator.compare_state(actual_state)
        
        assert match is False
        assert len(differences) == 1
        assert differences[0].variable_name == 'result'
        assert differences[0].expected == 42
        assert differences[0].actual == 99
        
        sdc_details = comparator.get_sdc_details()
        assert sdc_details == "result: expected 42, got 99"

    def test_compare_state_array_element_difference(self, temp_state_golden_dir):
        """Test comparison detects array element corruption."""
        from fim.analysis.comparator import StateComparator
        from fim.analysis.observable_state import ObservableState, VariableValue, MemoryRegion
        
        comparator = StateComparator(str(temp_state_golden_dir))
        
        # Create state with corrupted array element
        actual_state = ObservableState(
            variables={
                'result': VariableValue('result', 0x80001000, 4, 42, 'int'),
                'sorted_array': VariableValue('sorted_array', 0x80002000, 20, [1, 2, 99, 4, 5], 'int[5]'),  # Element 2 corrupted
                'checksum': VariableValue('checksum', 0x80003000, 8, 0xDEADBEEF, 'uint64_t')
            },
            memory_regions={
                'output_buffer': MemoryRegion('output_buffer', 0x80010000, 10,
                                             bytes([72, 101, 108, 108, 111, 0, 0, 0, 0, 0]))
            }
        )
        
        match, differences = comparator.compare_state(actual_state)
        
        assert match is False
        assert len(differences) == 1
        assert differences[0].variable_name == 'sorted_array'
        assert differences[0].diff_type == 'array_element'
        assert differences[0].location == '2'
        assert differences[0].expected == 3
        assert differences[0].actual == 99
        
        sdc_details = comparator.get_sdc_details()
        assert 'sorted_array[2]' in sdc_details
        assert 'expected 3' in sdc_details
        assert 'got 99' in sdc_details

    def test_compare_state_multiple_differences(self, temp_state_golden_dir):
        """Test comparison detects multiple differences."""
        from fim.analysis.comparator import StateComparator
        from fim.analysis.observable_state import ObservableState, VariableValue, MemoryRegion
        
        comparator = StateComparator(str(temp_state_golden_dir))
        
        # Create state with multiple corruptions
        actual_state = ObservableState(
            variables={
                'result': VariableValue('result', 0x80001000, 4, 100, 'int'),  # Corrupted
                'sorted_array': VariableValue('sorted_array', 0x80002000, 20, [1, 2, 99, 4, 77], 'int[5]'),  # Two elements corrupted
                'checksum': VariableValue('checksum', 0x80003000, 8, 0xDEADBEEF, 'uint64_t')
            },
            memory_regions={
                'output_buffer': MemoryRegion('output_buffer', 0x80010000, 10,
                                             bytes([72, 101, 108, 108, 111, 0, 0, 0, 0, 0]))
            }
        )
        
        match, differences = comparator.compare_state(actual_state)
        
        assert match is False
        assert len(differences) == 3  # result + 2 array elements
        
        sdc_details = comparator.get_sdc_details()
        assert sdc_details == (
            "result: expected 42, got 100; "
            "sorted_array[2]: expected 3, got 99; "
            "sorted_array[4]: expected 5, got 77"
        )

    def test_compare_state_memory_region_difference(self, temp_state_golden_dir):
        """Test comparison detects memory region corruption."""
        from fim.analysis.comparator import StateComparator
        from fim.analysis.observable_state import ObservableState, VariableValue, MemoryRegion
        
        comparator = StateComparator(str(temp_state_golden_dir))
        
        # Create state with corrupted memory region
        actual_state = ObservableState(
            variables={
                'result': VariableValue('result', 0x80001000, 4, 42, 'int'),
                'sorted_array': VariableValue('sorted_array', 0x80002000, 20, [1, 2, 3, 4, 5], 'int[5]'),
                'checksum': VariableValue('checksum', 0x80003000, 8, 0xDEADBEEF, 'uint64_t')
            },
            memory_regions={
                'output_buffer': MemoryRegion('output_buffer', 0x80010000, 10,
                                             bytes([72, 101, 108, 108, 111, 99, 0, 0, 0, 0]))  # Byte 5 corrupted
            }
        )
        
        match, differences = comparator.compare_state(actual_state)
        
        assert match is False
        assert len(differences) == 1
        assert differences[0].variable_name == 'output_buffer'
        assert differences[0].diff_type == 'memory_byte'
        assert 'offset 5' in differences[0].location
        assert differences[0].expected == 0
        assert differences[0].actual == 99

    def test_compare_state_tolerance(self, temp_state_golden_dir):
        """Test tolerance-based comparison for floating-point values."""
        from fim.analysis.comparator import StateComparator
        from fim.analysis.observable_state import ObservableState, VariableValue, MemoryRegion

        # Update golden state with floating-point value
        golden_state_path = temp_state_golden_dir / "observable_state.json"
        with open(golden_state_path, 'r') as f:
            state_data = json.load(f)

        state_data['variables']['float_val'] = {
            'name': 'float_val',
            'address': '0x80004000',
            'size': 4,
            'value': 3.14159,
            'type': 'float'
        }

        with open(golden_state_path, 'w') as f:
            json.dump(state_data, f, indent=2)

        # Test with tolerance
        comparator = StateComparator(str(temp_state_golden_dir), tolerance=0.001)

        # Create state with slightly different float (within tolerance)
        actual_state = ObservableState(
            variables={
                'result': VariableValue('result', 0x80001000, 4, 42, 'int'),
                'sorted_array': VariableValue('sorted_array', 0x80002000, 20, [1, 2, 3, 4, 5], 'int[5]'),
                'checksum': VariableValue('checksum', 0x80003000, 8, 0xDEADBEEF, 'uint64_t'),
                'float_val': VariableValue('float_val', 0x80004000, 4, 3.14169, 'float')  # 0.0001 difference
            },
            memory_regions={
                'output_buffer': MemoryRegion('output_buffer', 0x80010000, 10,
                                             bytes([72, 101, 108, 108, 111, 0, 0, 0, 0, 0]))
            }
        )

        match, differences = comparator.compare_state(actual_state)

        # Should match within tolerance
        assert match is True
        assert len(differences) == 0

    def test_compare_state_missing_variable(self, temp_state_golden_dir):
        """Test comparison handles missing variable in actual state."""
        from fim.analysis.comparator import StateComparator
        from fim.analysis.observable_state import ObservableState, VariableValue
        
        comparator = StateComparator(str(temp_state_golden_dir))
        
        # Create state missing the 'result' variable
        actual_state = ObservableState(
            variables={
                'sorted_array': VariableValue('sorted_array', 0x80002000, 20, [1, 2, 3, 4, 5], 'int[5]'),
                'checksum': VariableValue('checksum', 0x80003000, 8, 0xDEADBEEF, 'uint64_t')
            },
            memory_regions={}
        )
        
        match, differences = comparator.compare_state(actual_state)
        
        assert match is False
        assert len(differences) >= 1
        # Should report missing variable or memory region

    def test_long_array_sdc_details_summarizes_under_csv_limit(self, tmp_path):
        """A 500-element mismatch stays under the CSV field cap.

        compare_state still returns every element. The CSV text is a
        count plus the first differences and '(+N more)'.
        """
        import json
        from fim.analysis.comparator import SDC_DETAILS_CSV_MAX, StateComparator
        from fim.analysis.observable_state import ObservableState, VariableValue

        count = 500
        golden_dir = tmp_path / "golden"
        golden_dir.mkdir()
        (golden_dir / "observable_state.json").write_text(json.dumps({
            "variables": {
                "result": {
                    "name": "result",
                    "address": "0x80001000",
                    "size": count * 4,
                    "value": list(range(count)),
                    "type": f"int[{count}]",
                }
            },
            "memory_regions": {},
        }))
        comparator = StateComparator(str(golden_dir))
        actual = ObservableState(variables={
            "result": VariableValue(
                "result", 0x80001000, count * 4,
                [value + 1 for value in range(count)], f"int[{count}]"),
        })
        match, differences = comparator.compare_state(actual)
        details = comparator.get_sdc_details()

        assert match is False
        assert len(differences) == count
        assert details.startswith(f"result: {count}/{count} elements differ")
        assert "result[0]: expected 0, got 1" in details
        assert "(+" in details and details.endswith("more)")
        assert "result[499]" not in details
        assert len(details) <= SDC_DETAILS_CSV_MAX

    def test_array_length_mismatch_is_not_an_element_count(self, tmp_path):
        """A shorter array is one length difference, not N/TOTAL elements."""
        import json
        from fim.analysis.comparator import StateComparator
        from fim.analysis.observable_state import ObservableState, VariableValue

        golden_dir = tmp_path / "golden"
        golden_dir.mkdir()
        (golden_dir / "observable_state.json").write_text(json.dumps({
            "variables": {
                "result": {
                    "name": "result",
                    "address": "0x80001000",
                    "size": 2000,
                    "value": list(range(500)),
                    "type": "int[500]",
                }
            },
            "memory_regions": {},
        }))
        comparator = StateComparator(str(golden_dir))
        actual = ObservableState(variables={
            "result": VariableValue("result", 0x80001000, 8, [1, 2], "int[2]"),
        })
        _match, differences = comparator.compare_state(actual)
        details = comparator.get_sdc_details()

        assert len(differences) == 1
        assert differences[0].diff_type == "array_length"
        assert details == "result: expected 500, got 2"
        assert "elements differ" not in details

    def test_short_value_under_the_cap_is_not_summarized(self, tmp_path):
        """A long-but-fitting value stays complete, with no count line."""
        import json
        from fim.analysis.comparator import SDC_DETAILS_CSV_MAX, StateComparator
        from fim.analysis.observable_state import ObservableState, VariableValue

        expected = "E" * 4000
        actual_value = "A" * 4000
        golden_dir = tmp_path / "golden"
        golden_dir.mkdir()
        (golden_dir / "observable_state.json").write_text(json.dumps({
            "variables": {
                "result": {
                    "name": "result",
                    "address": "0x80001000",
                    "size": 4000,
                    "value": expected,
                    "type": "char[]",
                }
            },
            "memory_regions": {},
        }))
        comparator = StateComparator(str(golden_dir))
        actual = ObservableState(variables={
            "result": VariableValue("result", 0x80001000, 4000, actual_value, "char[]"),
        })
        comparator.compare_state(actual)
        details = comparator.get_sdc_details()

        assert details == f"result: expected {expected}, got {actual_value}"
        assert len(details) <= SDC_DETAILS_CSV_MAX
        assert "elements differ" not in details

    def test_memory_byte_summary_uses_region_length(self, tmp_path):
        """A long memory-byte list counts bytes of the golden region."""
        import json
        from fim.analysis.comparator import SDC_DETAILS_CSV_MAX, StateComparator
        from fim.analysis.observable_state import StateDifference

        golden_dir = tmp_path / "golden"
        golden_dir.mkdir()
        (golden_dir / "observable_state.json").write_text(json.dumps({
            "variables": {},
            "memory_regions": {
                "buf": {
                    "name": "buf",
                    "address": "0x80010000",
                    "size": 1000,
                    "data": [0] * 1000,
                }
            },
        }))
        comparator = StateComparator(str(golden_dir))
        comparator._last_differences = [
            StateDifference("buf", "memory_byte", 0, 1, f"offset {i}")
            for i in range(400)
        ]
        details = comparator.get_sdc_details()

        assert details.startswith("buf: 400/1000 bytes differ")
        assert "buf[offset 0]" in details
        assert "(+" in details and "more)" in details
        assert len(details) <= SDC_DETAILS_CSV_MAX


class TestStateComparatorAccessors:
    """Test StateComparator accessor methods."""

    def test_get_golden_state(self, temp_state_golden_dir):
        """Test getting golden state object."""
        from fim.analysis.comparator import StateComparator
        
        comparator = StateComparator(str(temp_state_golden_dir))
        golden_state = comparator.get_golden_state()
        
        assert golden_state is not None
        assert len(golden_state.variables) == 3
        assert 'result' in golden_state.variables
        assert golden_state.variables['result'].value == 42

    def test_get_golden_state_not_loaded(self):
        """Test get_golden_state raises error when not loaded."""
        from fim.analysis.comparator import StateComparator, StateComparisonError
        from unittest.mock import Mock
        
        # Create comparator with mocked failed load
        with tempfile.TemporaryDirectory() as tmpdir:
            golden_dir = Path(tmpdir) / "golden"
            golden_dir.mkdir()
            
            # Create state file
            state_data = {'variables': {}, 'memory_regions': {}}
            with open(golden_dir / "observable_state.json", 'w') as f:
                json.dump(state_data, f)
            
            comparator = StateComparator(str(golden_dir))
            # Force unload state
            comparator._golden_state = None
            
            with pytest.raises(StateComparisonError, match="Golden state not loaded"):
                comparator.get_golden_state()

    def test_has_golden_state(self, temp_state_golden_dir):
        """Test has_golden_state returns correct status."""
        from fim.analysis.comparator import StateComparator
        
        comparator = StateComparator(str(temp_state_golden_dir))
        assert comparator.has_golden_state() is True
        
        # Test when not loaded
        comparator._golden_state = None
        assert comparator.has_golden_state() is False

    def test_get_variable_count(self, temp_state_golden_dir):
        """Test getting variable count."""
        from fim.analysis.comparator import StateComparator
        
        comparator = StateComparator(str(temp_state_golden_dir))
        assert comparator.get_variable_count() == 3
        
        # Test when not loaded
        comparator._golden_state = None
        assert comparator.get_variable_count() == 0

    def test_get_memory_region_count(self, temp_state_golden_dir):
        """Test getting memory region count."""
        from fim.analysis.comparator import StateComparator
        
        comparator = StateComparator(str(temp_state_golden_dir))
        assert comparator.get_memory_region_count() == 1
        
        # Test when not loaded
        comparator._golden_state = None
        assert comparator.get_memory_region_count() == 0

    def test_get_sdc_details_no_differences(self, temp_state_golden_dir):
        """Test get_sdc_details returns empty string when no differences."""
        from fim.analysis.comparator import StateComparator
        from fim.analysis.observable_state import ObservableState, VariableValue, MemoryRegion
        
        comparator = StateComparator(str(temp_state_golden_dir))
        
        # Before any comparison
        assert comparator.get_sdc_details() == ""
        
        # After successful comparison
        actual_state = ObservableState(
            variables={
                'result': VariableValue('result', 0x80001000, 4, 42, 'int'),
                'sorted_array': VariableValue('sorted_array', 0x80002000, 20, [1, 2, 3, 4, 5], 'int[5]'),
                'checksum': VariableValue('checksum', 0x80003000, 8, 0xDEADBEEF, 'uint64_t')
            },
            memory_regions={
                'output_buffer': MemoryRegion('output_buffer', 0x80010000, 10,
                                             bytes([72, 101, 108, 108, 111, 0, 0, 0, 0, 0]))
            }
        )
        
        comparator.compare_state(actual_state)
        assert comparator.get_sdc_details() == ""
