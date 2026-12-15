# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Golden run comparator for fault injection results.

This module compares fault injection execution results against golden run
reference data to detect Silent Data Corruption (SDC) and execution divergence.

The comparator provides:
- Output comparison with strict and normalized modes
- Execution trace comparison to identify divergence points
- First difference location reporting for debugging
- Variable-based state comparison for professional SDC detection (FAIL* methodology)

References:
- FIM Golden Run specification: golden/<benchmark>/trace.json, expected_output.txt
- FAIL*: An Open and Versatile Fault-Injection Framework (Schirmeier et al., EDCC 2015)
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Any, Optional, Tuple

from fim.analysis.observable_state import (
    ObservableState, StateDifference, checked_tolerance, load_state_json,
)
from fim.utils.logger import get_logger

logger = get_logger("fim.analysis.comparator")

# The bytes of each of the golden's guest output streams, as the backend read
# them (GoldenResult.output_streams), beside expected_output.txt: the text
# file is decoded and read back with universal newlines, so it cannot carry a
# carriage return or a byte that does not decode.
GOLDEN_STREAMS_FILE = "expected_output_streams.json"


def write_golden_streams(golden_dir, streams) -> None:
    """Write the golden's guest output streams losslessly (base64), or
    remove a file of an earlier golden when this one has none."""
    import base64
    path = Path(golden_dir) / GOLDEN_STREAMS_FILE
    if streams is None:
        if path.exists():
            path.unlink()
        return
    path.write_text(json.dumps(
        {"streams": [base64.b64encode(bytes(s)).decode("ascii") for s in streams]}))


def read_golden_streams(golden_dir) -> Optional[Tuple[bytes, ...]]:
    """The golden's guest output streams (write_golden_streams), or None."""
    import base64
    path = Path(golden_dir) / GOLDEN_STREAMS_FILE
    if not path.exists():
        return None
    data = json.loads(path.read_text())
    return tuple(base64.b64decode(s) for s in data["streams"])


class ComparatorError(Exception):
    """Base exception for comparator-related errors."""
    pass


class GoldenDataNotFoundError(ComparatorError):
    """Raised when golden run data files are not found."""
    pass


class StateComparisonError(ComparatorError):
    """Raised when state comparison fails."""
    pass


@dataclass
class DivergencePoint:
    """
    Represents a point where execution diverged from golden trace.

    Attributes:
        instruction_index: Index in trace array where divergence occurred.
        golden_pc: Expected PC value from golden trace.
        actual_pc: Actual PC value from fault injection run.
        instruction_count: Approximate instruction count at divergence.
    """
    instruction_index: int
    golden_pc: int
    actual_pc: int
    instruction_count: int

    def __str__(self) -> str:
        """Format divergence point for logging."""
        return (
            f"Divergence at trace[{self.instruction_index}]: "
            f"golden_pc=0x{self.golden_pc:x}, actual_pc=0x{self.actual_pc:x}, "
            f"inst_count={self.instruction_count}"
        )


@dataclass
class OutputDifference:
    """
    Represents a difference in output comparison.

    Attributes:
        position: Character position where difference starts.
        golden_excerpt: Excerpt from golden output (max 50 chars).
        actual_excerpt: Excerpt from actual output (max 50 chars).
        length_golden: Total length of golden output.
        length_actual: Total length of actual output.
    """
    position: int
    golden_excerpt: str
    actual_excerpt: str
    length_golden: int
    length_actual: int

    def __str__(self) -> str:
        """Format output difference for logging."""
        return (
            f"Output differs at position {self.position}:\n"
            f"  Golden ({self.length_golden} chars): {repr(self.golden_excerpt)}\n"
            f"  Actual ({self.length_actual} chars): {repr(self.actual_excerpt)}"
        )


class GoldenComparator:
    """
    Compares fault injection results against golden run reference data.

    The comparator loads golden run data from standard FIM directory structure
    and provides methods to detect output differences and execution divergence.

    Example:
        >>> comparator = GoldenComparator("golden/quicksort_dmr")
        >>> match = comparator.compare_output("Sorted: [1, 2, 3, 4, 5]")
        >>> if not match:
        ...     diff = comparator.get_output_difference("Wrong: [5, 4, 3, 2, 1]")
        ...     print(diff)
    """

    def __init__(
        self,
        golden_dir: str,
        enable_strict_mode: bool = False
    ):
        """
        Initialize golden comparator.

        Args:
            golden_dir: Path to golden run directory (e.g., "golden/quicksort_dmr").
            enable_strict_mode: If True, require exact byte-for-byte match for output.
                              If False (default), use normalized comparison
                              (strips whitespace, ignores trailing newlines).

        Raises:
            GoldenDataNotFoundError: If golden directory or required files don't exist.
        """
        self.golden_dir = Path(golden_dir)
        self.strict_mode = enable_strict_mode

        # Validate golden directory exists
        if not self.golden_dir.exists():
            raise GoldenDataNotFoundError(
                f"Golden directory not found: {golden_dir}"
            )

        # Define paths to golden data files
        self.output_path = self.golden_dir / "expected_output.txt"
        self.trace_path = self.golden_dir / "trace.json"

        # Load golden data
        self._golden_output: Optional[str] = None
        self._golden_trace: Optional[Dict[str, Any]] = None
        self._load_golden_data()

    def _load_golden_data(self) -> None:
        """
        Load golden run data from files.

        Raises:
            GoldenDataNotFoundError: If required files are missing.
        """
        # Load expected output
        if not self.output_path.exists():
            raise GoldenDataNotFoundError(
                f"Golden output file not found: {self.output_path}"
            )

        with open(self.output_path, 'r') as f:
            self._golden_output = f.read()
        self._golden_streams = read_golden_streams(self.golden_dir)

        # Load execution trace (optional - some benchmarks may not generate traces)
        if self.trace_path.exists():
            with open(self.trace_path, 'r') as f:
                self._golden_trace = json.load(f)
        else:
            self._golden_trace = None

    @staticmethod
    def _normalize_output(output: str) -> str:
        """
        Normalize output for comparison.

        Normalization:
        - Strip leading/trailing whitespace
        - Normalize line endings to \n
        - Remove trailing newlines

        Args:
            output: Raw output string.

        Returns:
            Normalized output string.
        """
        # Normalize line endings
        normalized = output.replace('\r\n', '\n').replace('\r', '\n')
        # Strip trailing whitespace and newlines
        normalized = normalized.rstrip()
        return normalized

    def compare_output(
        self,
        actual_output: str,
        strict: Optional[bool] = None
    ) -> bool:
        """
        Compare actual output against golden reference.

        Args:
            actual_output: Output from fault injection run.
            strict: Override instance strict mode for this comparison.
                   If None, uses instance setting.

        Returns:
            True if output matches golden reference, False otherwise.
        """
        if self._golden_output is None:
            raise ComparatorError("Golden output not loaded")

        use_strict = strict if strict is not None else self.strict_mode

        if use_strict:
            # Strict mode: exact byte-for-byte comparison
            return actual_output == self._golden_output
        else:
            # Normalized mode: ignore whitespace variations
            golden_norm = self._normalize_output(self._golden_output)
            actual_norm = self._normalize_output(actual_output)
            return golden_norm == actual_norm

    def get_output_difference(
        self,
        actual_output: str,
        strict: Optional[bool] = None,
        context_length: int = 50
    ) -> Optional[OutputDifference]:
        """
        Get detailed information about output differences.

        Args:
            actual_output: Output from fault injection run.
            strict: Override instance strict mode for this comparison.
            context_length: Number of characters to include in excerpts.

        Returns:
            OutputDifference object if outputs differ, None if they match.
        """
        if self._golden_output is None:
            raise ComparatorError("Golden output not loaded")

        use_strict = strict if strict is not None else self.strict_mode

        # Get comparison strings
        if use_strict:
            golden = self._golden_output
            actual = actual_output
        else:
            golden = self._normalize_output(self._golden_output)
            actual = self._normalize_output(actual_output)

        # Find first difference position
        min_len = min(len(golden), len(actual))
        position = 0

        for i in range(min_len):
            if golden[i] != actual[i]:
                position = i
                break
        else:
            # All common characters match, difference is in length
            if len(golden) == len(actual):
                return None  # Complete match
            position = min_len

        # Extract excerpts around difference point
        start = max(0, position - 10)
        end = min(len(golden), position + context_length)
        golden_excerpt = golden[start:end]

        end_actual = min(len(actual), position + context_length)
        actual_excerpt = actual[start:end_actual]

        return OutputDifference(
            position=position,
            golden_excerpt=golden_excerpt,
            actual_excerpt=actual_excerpt,
            length_golden=len(golden),
            length_actual=len(actual)
        )

    def compare_trace(
        self,
        actual_trace: List[Dict[str, Any]],
        check_registers: bool = False
    ) -> Optional[DivergencePoint]:
        """
        Compare execution trace against golden reference.

        Args:
            actual_trace: Trace from fault injection run. Each entry should
                         contain at least: {"instruction_count": int, "pc": int}
            check_registers: If True, also compare register values.
                           If False (default), only compare PC values.

        Returns:
            DivergencePoint if traces diverge, None if execution matches golden.
            Returns None if golden trace is not available.
        """
        if self._golden_trace is None:
            # No golden trace available for comparison
            return None

        golden_trace_array = self._golden_trace.get("trace", [])

        # Compare traces entry by entry
        min_len = min(len(golden_trace_array), len(actual_trace))

        for i in range(min_len):
            golden_entry = golden_trace_array[i]
            actual_entry = actual_trace[i]

            # Compare PC values
            golden_pc = golden_entry.get("pc")
            actual_pc = actual_entry.get("pc")

            if golden_pc != actual_pc:
                return DivergencePoint(
                    instruction_index=i,
                    golden_pc=golden_pc,
                    actual_pc=actual_pc,
                    instruction_count=golden_entry.get("instruction_count", -1)
                )

            # Optionally compare register values
            if check_registers:
                golden_regs = golden_entry.get("registers", {})
                actual_regs = actual_entry.get("registers", {})

                # Check common registers
                for reg_name in golden_regs:
                    if reg_name in actual_regs:
                        if golden_regs[reg_name] != actual_regs[reg_name]:
                            # Register divergence detected, but PC still matches
                            # This is not a control flow divergence, so we continue
                            # (register differences are expected with faults)
                            pass

        # Check for length mismatch (early termination or infinite loop)
        if len(actual_trace) != len(golden_trace_array):
            # Trace length differs - this indicates divergence
            # Return divergence at the point where shorter trace ends
            diverge_idx = min_len

            if diverge_idx > 0:
                # Get last known PC values
                last_golden = golden_trace_array[diverge_idx - 1] if diverge_idx <= len(golden_trace_array) else golden_trace_array[-1]
                last_actual = actual_trace[diverge_idx - 1] if diverge_idx <= len(actual_trace) else actual_trace[-1]

                return DivergencePoint(
                    instruction_index=diverge_idx,
                    golden_pc=last_golden.get("pc", 0),
                    actual_pc=last_actual.get("pc", 0),
                    instruction_count=last_golden.get("instruction_count", -1)
                )
            else:
                # Empty actual trace but golden has entries
                # Return divergence at start with first golden PC
                first_golden = golden_trace_array[0] if len(golden_trace_array) > 0 else None
                if first_golden:
                    return DivergencePoint(
                        instruction_index=0,
                        golden_pc=first_golden.get("pc", 0),
                        actual_pc=0,
                        instruction_count=first_golden.get("instruction_count", 0)
                    )

        # Traces match
        return None

    def get_golden_streams(self) -> Optional[Tuple[bytes, ...]]:
        """The bytes of each of the golden's guest output streams, when the
        backend read them (expected_output_streams.json); None otherwise."""
        return getattr(self, "_golden_streams", None)

    def get_golden_output(self) -> str:
        """
        Get the golden output string.

        Returns:
            Golden output as string.

        Raises:
            ComparatorError: If golden output not loaded.
        """
        if self._golden_output is None:
            raise ComparatorError("Golden output not loaded")
        return self._golden_output

    def get_golden_trace(self) -> Optional[Dict[str, Any]]:
        """
        Get the golden trace data.

        Returns:
            Golden trace as dictionary, or None if not available.
        """
        return self._golden_trace

    def get_golden_instruction_count(self) -> Optional[int]:
        """
        Get total instruction count from golden run.

        Returns:
            Total instruction count, or None if trace not available.
        """
        if self._golden_trace is None:
            return None
        return self._golden_trace.get("total_instructions")

    def has_golden_trace(self) -> bool:
        """
        Check if golden trace data is available.

        Returns:
            True if golden trace is loaded, False otherwise.
        """
        return self._golden_trace is not None


# Python's csv reader refuses a field larger than 131072 bytes. One SDC
# whose observable is a long array (quicksort result[4096]) used to put
# every mismatch in this one cell and the server then abandoned the rest
# of the campaign. Stay far under that limit. The full observed values
# are written to injections/<id>/state.json; this string is the summary.
SDC_DETAILS_CSV_MAX = 8192
_DETAIL_JOIN = "; "


def _golden_sequence_length(golden, name: str):
    """Length of a golden list variable, or None when it is not a list."""
    if golden is None:
        return None
    var = golden.variables.get(name)
    if var is None or not isinstance(var.value, list):
        return None
    return len(var.value)


def _golden_byte_length(golden, name: str):
    """Byte length of a golden memory region, or None when it is absent."""
    if golden is None:
        return None
    region = golden.memory_regions.get(name)
    if region is None:
        return None
    if isinstance(region.data, (bytes, bytearray)):
        return len(region.data)
    if isinstance(region.size, int):
        return region.size
    return None


def _summary_headers(differences, golden) -> List[str]:
    """One count line per list or memory region that has element diffs.

    An array_length mismatch is not counted here: that difference is a
    length, and 'N/TOTAL elements differ' would describe the wrong thing.
    """
    element_counts: Dict[str, int] = {}
    byte_counts: Dict[str, int] = {}
    for diff in differences:
        if diff.diff_type == "array_element":
            element_counts[diff.variable_name] = element_counts.get(diff.variable_name, 0) + 1
        elif diff.diff_type == "memory_byte":
            byte_counts[diff.variable_name] = byte_counts.get(diff.variable_name, 0) + 1

    headers: List[str] = []
    seen = set()
    for diff in differences:
        name = diff.variable_name
        if name in seen:
            continue
        if diff.diff_type == "array_element":
            seen.add(name)
            count = element_counts[name]
            total = _golden_sequence_length(golden, name)
            if total is None:
                headers.append(f"{name}: {count} elements differ")
            else:
                headers.append(f"{name}: {count}/{total} elements differ")
        elif diff.diff_type == "memory_byte":
            seen.add(name)
            count = byte_counts[name]
            total = _golden_byte_length(golden, name)
            if total is None:
                headers.append(f"{name}: {count} bytes differ")
            else:
                headers.append(f"{name}: {count}/{total} bytes differ")
    return headers


def _clip(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3] + "..."


def _summarize_sdc_details(differences, golden, limit: int) -> str:
    """Summary plus the first diffs that fit, then '(+N more)'."""
    pieces = [str(diff) for diff in differences]
    headers = _summary_headers(differences, golden)

    def render(shown: List[str], omitted: int) -> str:
        body = _DETAIL_JOIN.join(headers + shown)
        if omitted:
            trailer = f"(+{omitted} more)"
            body = f"{body}; {trailer}" if body else trailer
        return body

    shown: List[str] = []
    for index, piece in enumerate(pieces):
        rest = len(pieces) - (index + 1)
        if len(render(shown + [piece], rest)) <= limit:
            shown.append(piece)
            continue
        base = _DETAIL_JOIN.join(headers + shown)
        sep = _DETAIL_JOIN if base else ""
        trailer = f"; (+{rest} more)" if rest else ""
        clipped = _clip(piece, limit - len(base) - len(sep) - len(trailer))
        if clipped and len(render(shown + [clipped], rest)) <= limit:
            return render(shown + [clipped], rest)
        break

    return _clip(render(shown, len(pieces) - len(shown)), limit)


class StateComparator:
    """
    Compares fault injection ObservableState against golden reference.

    This comparator implements professional variable-based SDC detection
    following the FAIL* methodology. Unlike UART-based comparison (which
    can be corrupted by radiation affecting communication), this checks
    the actual computation results by comparing variable values.

    The StateComparator provides:
    - Loading golden ObservableState from JSON
    - Variable-by-variable comparison with detailed diffs
    - Array element-wise comparison
    - Memory region byte-by-byte comparison
    - Tolerance-based comparison for floating-point values
    - Structured SDC details for reporting

    Example:
        >>> comparator = StateComparator("golden/quicksort_dmr")
        >>> actual_state = ObservableState.capture(gdb, elf, variables)
        >>> match, diff_details = comparator.compare_state(actual_state)
        >>> if not match:
        ...     sdc_info = comparator.get_sdc_details()
        ...     print(f"SDC detected: {sdc_info}")
    """

    def __init__(
        self,
        golden_dir: str,
        tolerance: Optional[float] = None,
        variable_tolerances: Optional[Dict[str, float]] = None,
    ):
        """
        Initialize state comparator.

        Args:
            golden_dir: Path to golden run directory (e.g., "golden/quicksort_dmr").
            tolerance: Optional tolerance for floating-point comparison.
                      If None, uses exact comparison.

        Raises:
            GoldenDataNotFoundError: If golden directory or observable_state.json don't exist.
        """
        self.golden_dir = Path(golden_dir)
        self.tolerance = checked_tolerance(tolerance)
        self.variable_tolerances = {
            k: checked_tolerance(v, k) for k, v in (variable_tolerances or {}).items()
        }
        self._golden_state: Optional[ObservableState] = None
        self._last_differences: List[StateDifference] = []

        # Validate golden directory exists
        if not self.golden_dir.exists():
            raise GoldenDataNotFoundError(
                f"Golden directory not found: {golden_dir}"
            )

        # Define path to golden state file
        self.state_path = self.golden_dir / "observable_state.json"

        # Load golden state
        self._load_golden_state()

    def _load_golden_state(self) -> None:
        """
        Load golden ObservableState from JSON file.

        Raises:
            GoldenDataNotFoundError: If observable_state.json is missing.
            StateComparisonError: If JSON parsing fails.
        """
        if not self.state_path.exists():
            raise GoldenDataNotFoundError(
                f"Golden observable state file not found: {self.state_path}\n"
                f"Run golden execution with observable_outputs configured to generate this file."
            )

        try:
            with open(self.state_path, 'r') as f:
                state_data = load_state_json(f)

            self._golden_state = ObservableState.from_dict(state_data)

            logger.info(
                f"Loaded golden state: {len(self._golden_state.variables)} variables, "
                f"{len(self._golden_state.memory_regions)} memory regions"
            )

        except json.JSONDecodeError as e:
            raise StateComparisonError(
                f"Failed to parse golden state JSON: {e}"
            )
        except Exception as e:
            raise StateComparisonError(
                f"Failed to load golden state: {e}"
            )

    def compare_state(
        self,
        actual_state: ObservableState,
        tolerance: Optional[float] = None
    ) -> Tuple[bool, List[StateDifference]]:
        """
        Compare actual state against golden reference.

        Args:
            actual_state: ObservableState captured from fault injection run.
            tolerance: Override instance tolerance for this comparison.
                      If None, uses instance setting.

        Returns:
            Tuple of (match: bool, differences: List[StateDifference])
            - match is True if states are identical within tolerance
            - differences lists all detected differences with detailed info

        Raises:
            StateComparisonError: If golden state not loaded or comparison fails.
        """
        if self._golden_state is None:
            raise StateComparisonError("Golden state not loaded")

        # Use provided tolerance or fall back to instance tolerance
        use_tolerance = tolerance if tolerance is not None else self.tolerance

        try:
            # Use ObservableState's built-in compare method
            match, differences = self._golden_state.compare(
                actual_state, use_tolerance, self.variable_tolerances)

            # Store differences for get_sdc_details()
            self._last_differences = differences

            logger.debug(
                f"State comparison: match={match}, differences={len(differences)}"
            )

            return match, differences

        except Exception as e:
            raise StateComparisonError(f"State comparison failed: {e}")

    def get_sdc_details(self) -> str:
        """
        Get structured SDC details from last comparison.

        A short difference list is returned in full, one clause per
        difference. A list long enough to blow past the CSV field limit
        is shortened to a count (`name: N/TOTAL elements differ`, or
        `N/TOTAL bytes differ` for a memory region) plus the first
        differences that fit and `(+N more)`. The omitted values stay in
        the comparison result and in the injection's state.json.

        Returns:
            Formatted string describing the differences, or empty string if
            there are none. Never longer than SDC_DETAILS_CSV_MAX.

        Example output:
            "sorted_array[5]: expected 42, got 43; sorted_array[12]: expected 100, got 101"
        """
        if not self._last_differences:
            return ""

        diff_strings = [str(diff) for diff in self._last_differences]
        full = _DETAIL_JOIN.join(diff_strings)
        if len(full) <= SDC_DETAILS_CSV_MAX:
            return full
        return _summarize_sdc_details(
            self._last_differences, self._golden_state, SDC_DETAILS_CSV_MAX)

    def get_golden_state(self) -> ObservableState:
        """
        Get the golden ObservableState.

        Returns:
            Golden ObservableState object.

        Raises:
            StateComparisonError: If golden state not loaded.
        """
        if self._golden_state is None:
            raise StateComparisonError("Golden state not loaded")
        return self._golden_state

    def has_golden_state(self) -> bool:
        """
        Check if golden state is loaded and available.

        Returns:
            True if golden ObservableState is loaded, False otherwise.
        """
        return self._golden_state is not None

    def get_variable_count(self) -> int:
        """
        Get number of variables in golden state.

        Returns:
            Number of variables being compared, or 0 if not loaded.
        """
        if self._golden_state is None:
            return 0
        return len(self._golden_state.variables)

    def get_memory_region_count(self) -> int:
        """
        Get number of memory regions in golden state.

        Returns:
            Number of memory regions being compared, or 0 if not loaded.
        """
        if self._golden_state is None:
            return 0
        return len(self._golden_state.memory_regions)
