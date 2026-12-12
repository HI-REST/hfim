# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Tests for outcome classifier.

Tests verify all classification cases, priority ordering, and batch processing.
"""

import pytest
from fim.analysis.classifier import OutcomeClassifier, Outcome, ClassifierError


class MockInjectionResult:
    """Mock injection result for testing batch classification."""
    def __init__(self, uart_output="", error_message=None):
        self.uart_output = uart_output
        self.error_message = error_message
        self.outcome = None
        self.state_match = None  # Add state_match field for testing


class TestOutcomeEnum:
    """Test the Outcome enum."""

    def test_outcome_values(self):
        """Verify outcome enum values."""
        assert Outcome.MASKED.value == "masked"
        assert Outcome.SDC.value == "sdc"
        assert Outcome.DETECTED.value == "detected"
        assert Outcome.CRASH.value == "crash"
        assert Outcome.TIMEOUT.value == "timeout"
        assert Outcome.UNKNOWN.value == "unknown"

    def test_outcome_string_representation(self):
        """Verify string representation returns lowercase value."""
        assert str(Outcome.MASKED) == "masked"
        assert str(Outcome.SDC) == "sdc"
        assert str(Outcome.DETECTED) == "detected"


class TestClassifierInitialization:
    """Test OutcomeClassifier initialization."""

    def test_init_with_detection_string(self):
        """Classifier should initialize with just detection_string."""
        classifier = OutcomeClassifier(detection_string="MISMATCH")
        assert classifier.detection_string == "MISMATCH"
        assert classifier.golden_output is None

    def test_init_with_golden_output(self):
        """Classifier should initialize with just golden_output."""
        classifier = OutcomeClassifier(golden_output="Result: 42")
        assert classifier.golden_output == "Result: 42"
        assert classifier.detection_string is None

    def test_init_with_both(self):
        """Classifier should initialize with both parameters."""
        classifier = OutcomeClassifier(
            detection_string="MISMATCH",
            golden_output="Result: 42"
        )
        assert classifier.detection_string == "MISMATCH"
        assert classifier.golden_output == "Result: 42"

    def test_init_with_neither_raises_error(self):
        """Classifier should raise error if neither parameter provided."""
        with pytest.raises(ClassifierError) as exc_info:
            OutcomeClassifier()
        assert "at least one" in str(exc_info.value).lower()

    def test_init_strict_mode(self):
        """Classifier should store strict mode flag."""
        classifier = OutcomeClassifier(
            golden_output="test",
            enable_strict_mode=True
        )
        assert classifier.enable_strict_mode is True


class TestClassifyTimeout:
    """Test TIMEOUT classification (highest priority)."""

    def test_timeout_with_detection_string(self):
        """TIMEOUT should have priority over DETECTED."""
        classifier = OutcomeClassifier(
            detection_string="MISMATCH",
            golden_output="correct"
        )
        outcome = classifier.classify(
            timed_out=True,
            crashed=False,
            output="MISMATCH detected",
            error_message=None
        )
        assert outcome == Outcome.TIMEOUT

    def test_timeout_with_crash(self):
        """TIMEOUT should have priority over CRASH."""
        classifier = OutcomeClassifier(golden_output="correct")
        outcome = classifier.classify(
            timed_out=True,
            crashed=True,
            output="",
            error_message="Execution timed out"
        )
        assert outcome == Outcome.TIMEOUT

    def test_timeout_with_different_output(self):
        """TIMEOUT should have priority over SDC."""
        classifier = OutcomeClassifier(golden_output="correct output")
        outcome = classifier.classify(
            timed_out=True,
            crashed=False,
            output="wrong output",
            error_message=None
        )
        assert outcome == Outcome.TIMEOUT


class TestClassifyCrash:
    """Test CRASH classification (second priority)."""

    def test_crash_flag_set(self):
        """CRASH classification when crashed flag is True."""
        classifier = OutcomeClassifier(golden_output="correct")
        outcome = classifier.classify(
            timed_out=False,
            crashed=True,
            output="Segmentation fault",
            error_message=None
        )
        assert outcome == Outcome.CRASH

    def test_crash_with_error_message(self):
        """CRASH classification when error_message is present."""
        classifier = OutcomeClassifier(golden_output="correct")
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="",
            error_message="GDB connection lost"
        )
        assert outcome == Outcome.CRASH

    def test_crash_with_both_indicators(self):
        """CRASH classification with both crash flag and error message."""
        classifier = OutcomeClassifier(golden_output="correct")
        outcome = classifier.classify(
            timed_out=False,
            crashed=True,
            output="",
            error_message="Process terminated unexpectedly"
        )
        assert outcome == Outcome.CRASH

    def test_qemu_launch_flake_is_infrastructure_not_crash(self):
        """A QEMU boot flake must NOT count as a fault-induced crash.

        Regression: a port-allocation TOCTOU race makes QEMU exit immediately
        with code 1; that error_message was classified CRASH, silently
        inflating the crash tally and corrupting SOFIA-vs-FIM statistics.
        """
        classifier = OutcomeClassifier(golden_output="correct")
        msg = ("Failed to start QEMU: QEMU process exited immediately with "
               "code 1\nstdout: b''\nstderr: b''")
        outcome = classifier.classify(
            timed_out=False, crashed=False, output="", error_message=msg
        )
        assert outcome == Outcome.INFRASTRUCTURE_FAILURE

    def test_gdb_connect_failure_is_infrastructure_not_crash(self):
        """Post-launch port theft (QEMU bound, then port stolen before GDB
        connects) surfaces as 'Failed to connect GDB' and must be infra, not
        crash -- the fault was never written."""
        classifier = OutcomeClassifier(golden_output="correct")
        outcome = classifier.classify(
            timed_out=False, crashed=False, output="",
            error_message="Failed to connect GDB: [Errno 111] Connection refused",
        )
        assert outcome == Outcome.INFRASTRUCTURE_FAILURE

    def test_explicit_infrastructure_marker_is_infrastructure(self):
        """The retry-exhausted launch failure carries the explicit marker."""
        classifier = OutcomeClassifier(golden_output="correct")
        outcome = classifier.classify(
            timed_out=False, crashed=False, output="",
            error_message="infrastructure failure: QEMU did not start after 3 attempts: ...",
        )
        assert outcome == Outcome.INFRASTRUCTURE_FAILURE

    def test_real_crash_still_classifies_as_crash(self):
        """A genuine fault-induced crash message must still be CRASH, so the
        infra broadening did not swallow real crashes."""
        classifier = OutcomeClassifier(golden_output="correct")
        outcome = classifier.classify(
            timed_out=False, crashed=False, output="",
            error_message="GDB connection lost",
        )
        assert outcome == Outcome.CRASH

    def test_crash_priority_over_detected(self):
        """CRASH should have priority over DETECTED."""
        classifier = OutcomeClassifier(
            detection_string="MISMATCH",
            golden_output="correct"
        )
        outcome = classifier.classify(
            timed_out=False,
            crashed=True,
            output="MISMATCH before crash",
            error_message=None
        )
        assert outcome == Outcome.CRASH


class TestClassifyDetected:
    """Test DETECTED classification (third priority)."""

    def test_detected_with_detection_string(self):
        """DETECTED when detection_string found in output."""
        classifier = OutcomeClassifier(
            detection_string="DMR MISMATCH",
            golden_output="Expected output"
        )
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="DMR MISMATCH detected at line 42",
            error_message=None
        )
        assert outcome == Outcome.DETECTED

    def test_detected_case_sensitive(self):
        """Detection string matching is case-sensitive."""
        classifier = OutcomeClassifier(
            detection_string="MISMATCH",
            golden_output="correct"
        )
        # Exact match
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="MISMATCH detected",
            error_message=None
        )
        assert outcome == Outcome.DETECTED

        # Different case - should not match
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="mismatch detected",
            error_message=None
        )
        assert outcome != Outcome.DETECTED

    def test_detected_substring_match(self):
        """Detection string can be part of larger output."""
        classifier = OutcomeClassifier(
            detection_string="ERROR",
            golden_output="OK"
        )
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="[ERROR] Fault detected in module X",
            error_message=None
        )
        assert outcome == Outcome.DETECTED

    def test_no_detected_without_detection_string(self):
        """Cannot classify as DETECTED without detection_string configured."""
        classifier = OutcomeClassifier(golden_output="correct output")
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="MISMATCH detected",  # This won't be detected
            error_message=None
        )
        # Should fall through to output comparison
        assert outcome != Outcome.DETECTED


class TestClassifySDC:
    """Test SDC (Silent Data Corruption) classification."""

    def test_sdc_output_differs(self):
        """SDC when output differs from golden and no detection."""
        classifier = OutcomeClassifier(golden_output="Expected: 42")
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="Expected: 43",
            error_message=None
        )
        assert outcome == Outcome.SDC

    def test_sdc_with_detection_string_not_present(self):
        """SDC when detection_string configured but not in output."""
        classifier = OutcomeClassifier(
            detection_string="MISMATCH",
            golden_output="Result: 100"
        )
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="Result: 99",  # Wrong but no detection
            error_message=None
        )
        assert outcome == Outcome.SDC

    def test_sdc_normalized_comparison(self):
        """SDC detection with normalized whitespace comparison."""
        classifier = OutcomeClassifier(
            golden_output="Result: 42",
            enable_strict_mode=False
        )
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="Result: 43",  # Different value
            error_message=None
        )
        assert outcome == Outcome.SDC

    def test_sdc_empty_vs_nonempty(self):
        """SDC when output is empty but golden is not."""
        classifier = OutcomeClassifier(golden_output="Expected output")
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="",
            error_message=None
        )
        assert outcome == Outcome.SDC


class TestClassifyMasked:
    """Test MASKED classification (lowest priority)."""

    def test_masked_exact_match(self):
        """MASKED when output exactly matches golden."""
        classifier = OutcomeClassifier(golden_output="Correct output")
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="Correct output",
            error_message=None
        )
        assert outcome == Outcome.MASKED

    def test_masked_normalized_match(self):
        """MASKED when output matches golden after normalization."""
        classifier = OutcomeClassifier(
            golden_output="Result: 42\n",
            enable_strict_mode=False
        )
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="  Result: 42  \n\n",  # Extra whitespace
            error_message=None
        )
        assert outcome == Outcome.MASKED

    def test_masked_with_detection_string_not_triggered(self):
        """MASKED when detection_string present but not in output."""
        classifier = OutcomeClassifier(
            detection_string="ERROR",
            golden_output="Success"
        )
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="Success",
            error_message=None
        )
        assert outcome == Outcome.MASKED

    def test_masked_empty_outputs(self):
        """MASKED when both outputs are empty."""
        classifier = OutcomeClassifier(golden_output="")
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="",
            error_message=None
        )
        assert outcome == Outcome.MASKED


class TestStrictVsNormalizedComparison:
    """Test strict vs normalized output comparison."""

    def test_strict_mode_requires_exact_match(self):
        """Strict mode requires byte-for-byte match."""
        classifier = OutcomeClassifier(
            golden_output="Result: 42\n",
            enable_strict_mode=True
        )
        # Different whitespace -> SDC in strict mode
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="Result: 42",  # Missing trailing newline
            error_message=None
        )
        assert outcome == Outcome.SDC

    def test_normalized_mode_strips_whitespace(self):
        """Normal mode strips leading/trailing whitespace."""
        classifier = OutcomeClassifier(
            golden_output="  Result: 42\n\n",
            enable_strict_mode=False
        )
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="Result: 42  ",
            error_message=None
        )
        assert outcome == Outcome.MASKED

    def test_normalized_preserves_internal_whitespace(self):
        """Normal mode preserves internal whitespace."""
        classifier = OutcomeClassifier(
            golden_output="Result:  42",  # Two spaces
            enable_strict_mode=False
        )
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="Result: 42",  # One space
            error_message=None
        )
        assert outcome == Outcome.SDC


class TestClassifyUnknown:
    """Test UNKNOWN classification edge cases."""

    def test_unknown_without_golden_output(self):
        """UNKNOWN when no golden output for comparison."""
        classifier = OutcomeClassifier(detection_string="ERROR")
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="Some output",  # No way to compare
            error_message=None
        )
        assert outcome == Outcome.UNKNOWN


class TestBatchClassification:
    """Test batch classification functionality."""

    def test_classify_batch_basic(self):
        """Batch classify multiple results."""
        classifier = OutcomeClassifier(
            detection_string="MISMATCH",
            golden_output="OK"
        )

        results = [
            MockInjectionResult(uart_output="OK", error_message=None),
            MockInjectionResult(uart_output="MISMATCH", error_message=None),
            MockInjectionResult(uart_output="FAIL", error_message=None),
            MockInjectionResult(uart_output="", error_message="Execution timeout"),
            MockInjectionResult(uart_output="", error_message="GDB connection lost"),
        ]

        classified = classifier.classify_batch(results)

        assert classified[0].outcome == "masked"
        assert classified[1].outcome == "detected"
        assert classified[2].outcome == "sdc"
        assert classified[3].outcome == "timeout"
        assert classified[4].outcome == "crash"

    def test_classify_batch_override_golden(self):
        """Batch classify with golden output override."""
        classifier = OutcomeClassifier(golden_output="default")

        results = [
            MockInjectionResult(uart_output="override", error_message=None),
        ]

        classified = classifier.classify_batch(results, golden_output="override")
        assert classified[0].outcome == "masked"

    def test_classify_batch_empty_list(self):
        """Batch classify with empty list."""
        classifier = OutcomeClassifier(golden_output="OK")
        results = []
        classified = classifier.classify_batch(results)
        assert classified == []

    def test_classify_batch_sets_state_match_none_without_comparator(self):
        """Batch classify sets state_match to None when state comparator not configured."""
        classifier = OutcomeClassifier(golden_output="OK")
        results = [
            MockInjectionResult(uart_output="OK"),
            MockInjectionResult(uart_output="FAIL"),
        ]

        classifier.classify_batch(results)

        # Without state_comparator, state_match should remain None
        assert results[0].state_match is None
        assert results[1].state_match is None

    def test_classify_batch_sets_state_match_true_for_masked(self, tmp_path):
        """Batch classify sets state_match=True when state matches and outcome is MASKED."""
        from fim.analysis.comparator import StateComparator
        from fim.analysis.observable_state import ObservableState, VariableValue

        # Create golden state
        golden_dir = tmp_path / "golden"
        golden_dir.mkdir()
        golden_state = ObservableState(
            variables={
                "result": VariableValue(
                    name="result",
                    address=0x80001000,
                    size=4,
                    value=42,
                    type="int"
                )
            },
            memory_regions={}
        )
        with open(golden_dir / "observable_state.json", 'w') as f:
            import json
            json.dump(golden_state.to_dict(), f)

        # Create classifier with state comparator
        state_comp = StateComparator(str(golden_dir))
        classifier = OutcomeClassifier(
            detection_string="MISMATCH",
            state_comparator=state_comp
        )

        # Create result with matching state
        result = MockInjectionResult(uart_output="OK")
        result.observed_state = ObservableState(
            variables={
                "result": VariableValue(
                    name="result",
                    address=0x80001000,
                    size=4,
                    value=42,  # Matches golden
                    type="int"
                )
            },
            memory_regions={}
        )

        classifier.classify_batch([result])

        # Should be MASKED with state_match=True
        assert result.outcome == "masked"
        assert result.state_match is True

    def test_classify_batch_sets_state_match_false_for_sdc(self, tmp_path):
        """Batch classify sets state_match=False when state differs and outcome is SDC."""
        from fim.analysis.comparator import StateComparator
        from fim.analysis.observable_state import ObservableState, VariableValue

        # Create golden state
        golden_dir = tmp_path / "golden"
        golden_dir.mkdir()
        golden_state = ObservableState(
            variables={
                "result": VariableValue(
                    name="result",
                    address=0x80001000,
                    size=4,
                    value=42,
                    type="int"
                )
            },
            memory_regions={}
        )
        with open(golden_dir / "observable_state.json", 'w') as f:
            import json
            json.dump(golden_state.to_dict(), f)

        # Create classifier with state comparator
        state_comp = StateComparator(str(golden_dir))
        classifier = OutcomeClassifier(
            detection_string="MISMATCH",
            state_comparator=state_comp
        )

        # Create result with corrupted state
        result = MockInjectionResult(uart_output="OK")
        result.observed_state = ObservableState(
            variables={
                "result": VariableValue(
                    name="result",
                    address=0x80001000,
                    size=4,
                    value=99,  # Differs from golden
                    type="int"
                )
            },
            memory_regions={}
        )

        classifier.classify_batch([result])

        # Should be SDC with state_match=False
        assert result.outcome == "sdc"
        assert result.state_match is False


class TestStatistics:
    """Test statistics calculation."""

    def test_statistics_basic(self):
        """Calculate statistics from classified results."""
        classifier = OutcomeClassifier(golden_output="OK")

        results = [
            MockInjectionResult(uart_output="OK"),
            MockInjectionResult(uart_output="OK"),
            MockInjectionResult(uart_output="FAIL"),
            MockInjectionResult(uart_output="", error_message="crash"),
        ]

        # Classify first
        classifier.classify_batch(results)

        stats = classifier.get_statistics(results)

        assert stats['total'] == 4
        assert stats['masked']['count'] == 2
        assert stats['masked']['percentage'] == 50.0
        assert stats['sdc']['count'] == 1
        assert stats['crash']['count'] == 1

    def test_statistics_empty(self):
        """Statistics for empty result set."""
        classifier = OutcomeClassifier(golden_output="OK")
        stats = classifier.get_statistics([])

        assert stats['total'] == 0
        assert stats['masked']['count'] == 0
        assert stats['masked']['percentage'] == 0.0

    def test_dmr_effectiveness(self):
        """Calculate DMR effectiveness metric."""
        classifier = OutcomeClassifier(
            detection_string="MISMATCH",
            golden_output="OK"
        )

        results = [
            MockInjectionResult(uart_output="MISMATCH"),  # detected
            MockInjectionResult(uart_output="MISMATCH"),  # detected
            MockInjectionResult(uart_output="WRONG"),     # sdc
            MockInjectionResult(uart_output="", error_message="crash"),  # crash
        ]

        classifier.classify_batch(results)
        stats = classifier.get_statistics(results)

        # DMR effectiveness = 2 / (2 + 1 + 1) = 50%
        assert stats['dmr_effectiveness'] == 50.0

    def test_dmr_effectiveness_no_relevant_outcomes(self):
        """DMR effectiveness when no detected/sdc/crash outcomes."""
        classifier = OutcomeClassifier(golden_output="OK")

        results = [
            MockInjectionResult(uart_output="OK"),
            MockInjectionResult(uart_output="OK"),
        ]

        classifier.classify_batch(results)
        stats = classifier.get_statistics(results)

        # No detected, sdc, or crash -> effectiveness is 0
        assert stats['dmr_effectiveness'] == 0.0


class TestClassificationPriority:
    """Test classification priority ordering."""

    def test_priority_order_complete(self):
        """Verify complete priority order: timeout > crash > detected > sdc > masked."""
        classifier = OutcomeClassifier(
            detection_string="DETECTED",
            golden_output="expected"
        )

        # Timeout beats everything
        assert classifier.classify(
            True, True, "DETECTED wrong", "error"
        ) == Outcome.TIMEOUT

        # Crash beats detected, sdc, masked
        assert classifier.classify(
            False, True, "DETECTED wrong", None
        ) == Outcome.CRASH

        # Detected beats sdc, masked
        assert classifier.classify(
            False, False, "DETECTED wrong", None
        ) == Outcome.DETECTED

        # SDC beats masked
        assert classifier.classify(
            False, False, "wrong", None
        ) == Outcome.SDC

        # Masked (lowest priority)
        assert classifier.classify(
            False, False, "expected", None
        ) == Outcome.MASKED


class TestVariableBasedComparison:
    """Test variable-based SDC detection with StateComparator."""

    def test_variable_based_sdc(self, tmp_path):
        """SDC should be detected when variable state differs from golden."""
        from fim.analysis.comparator import StateComparator
        from fim.analysis.observable_state import ObservableState, VariableValue

        # Create golden state file
        golden_dir = tmp_path / "golden"
        golden_dir.mkdir()
        golden_state_path = golden_dir / "observable_state.json"

        # Golden state: sorted_array = [1, 2, 3, 4, 5]
        golden_state = ObservableState(
            variables={
                "sorted_array": VariableValue(
                    name="sorted_array",
                    address=0x80001000,
                    size=20,  # 5 ints * 4 bytes
                    value=[1, 2, 3, 4, 5],
                    type="int[5]"
                )
            },
            memory_regions={}
        )
        with open(golden_state_path, 'w') as f:
            import json
            json.dump(golden_state.to_dict(), f)

        # Create state comparator
        state_comp = StateComparator(str(golden_dir))

        # Create classifier with state comparator
        classifier = OutcomeClassifier(
            detection_string="MISMATCH",
            state_comparator=state_comp
        )

        # Create corrupted state: sorted_array = [1, 2, 99, 4, 5]
        corrupted_state = ObservableState(
            variables={
                "sorted_array": VariableValue(
                    name="sorted_array",
                    address=0x80001000,
                    size=20,
                    value=[1, 2, 99, 4, 5],  # Element [2] corrupted
                    type="int[5]"
                )
            },
            memory_regions={}
        )

        # Classify with corrupted state - should detect SDC
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="Array sorted successfully",  # UART output looks fine
            error_message=None,
            exit_code=0,
            observed_state=corrupted_state
        )

        assert outcome == Outcome.SDC
        # Verify SDC details available
        sdc_details = classifier.get_sdc_details()
        assert sdc_details is not None
        assert "sorted_array" in sdc_details

    def test_variable_based_masked(self, tmp_path):
        """MASKED should be returned when variable state matches golden."""
        from fim.analysis.comparator import StateComparator
        from fim.analysis.observable_state import ObservableState, VariableValue

        # Create golden state file
        golden_dir = tmp_path / "golden"
        golden_dir.mkdir()
        golden_state_path = golden_dir / "observable_state.json"

        # Golden state
        golden_state = ObservableState(
            variables={
                "result": VariableValue(
                    name="result",
                    address=0x80001000,
                    size=4,
                    value=42,
                    type="int"
                )
            },
            memory_regions={}
        )
        with open(golden_state_path, 'w') as f:
            import json
            json.dump(golden_state.to_dict(), f)

        state_comp = StateComparator(str(golden_dir))
        classifier = OutcomeClassifier(
            detection_string="MISMATCH",
            state_comparator=state_comp
        )

        # Create matching state
        matching_state = ObservableState(
            variables={
                "result": VariableValue(
                    name="result",
                    address=0x80001000,
                    size=4,
                    value=42,  # Matches golden
                    type="int"
                )
            },
            memory_regions={}
        )

        # Classify - should be MASKED
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="Computation complete",
            error_message=None,
            exit_code=0,
            observed_state=matching_state
        )

        assert outcome == Outcome.MASKED
        # No SDC details for masked outcome
        assert classifier.get_sdc_details() is None

    def test_uart_corrupt_state_ok(self, tmp_path):
        """MASKED when UART corrupted but state matches (radiation affected UART)."""
        from fim.analysis.comparator import StateComparator
        from fim.analysis.observable_state import ObservableState, VariableValue

        # Create golden state
        golden_dir = tmp_path / "golden"
        golden_dir.mkdir()
        golden_state_path = golden_dir / "observable_state.json"

        golden_state = ObservableState(
            variables={
                "checksum": VariableValue(
                    name="checksum",
                    address=0x80001000,
                    size=4,
                    value=0xDEADBEEF,
                    type="uint32_t"
                )
            },
            memory_regions={}
        )
        with open(golden_state_path, 'w') as f:
            import json
            json.dump(golden_state.to_dict(), f)

        state_comp = StateComparator(str(golden_dir))
        classifier = OutcomeClassifier(
            golden_output="Checksum: 0xDEADBEEF",  # Expected UART
            state_comparator=state_comp
        )

        # Correct computation, but UART corrupted
        correct_state = ObservableState(
            variables={
                "checksum": VariableValue(
                    name="checksum",
                    address=0x80001000,
                    size=4,
                    value=0xDEADBEEF,  # Computation correct
                    type="uint32_t"
                )
            },
            memory_regions={}
        )

        # UART output corrupted by radiation, but state is correct
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="Checksum: 0xGARBAGE",  # UART corrupted
            error_message=None,
            exit_code=0,
            observed_state=correct_state
        )

        # Variable-based comparison takes precedence - should be MASKED
        assert outcome == Outcome.MASKED

    def test_state_corrupt_uart_ok(self, tmp_path):
        """SDC when UART looks OK but state is corrupted."""
        from fim.analysis.comparator import StateComparator
        from fim.analysis.observable_state import ObservableState, VariableValue

        # Create golden state
        golden_dir = tmp_path / "golden"
        golden_dir.mkdir()
        golden_state_path = golden_dir / "observable_state.json"

        golden_state = ObservableState(
            variables={
                "counter": VariableValue(
                    name="counter",
                    address=0x80001000,
                    size=4,
                    value=100,
                    type="int"
                )
            },
            memory_regions={}
        )
        with open(golden_state_path, 'w') as f:
            import json
            json.dump(golden_state.to_dict(), f)

        state_comp = StateComparator(str(golden_dir))
        classifier = OutcomeClassifier(
            golden_output="Processing complete",
            state_comparator=state_comp
        )

        # Computation corrupted, but UART output appears normal
        corrupted_state = ObservableState(
            variables={
                "counter": VariableValue(
                    name="counter",
                    address=0x80001000,
                    size=4,
                    value=99,  # Corrupted - should be 100
                    type="int"
                )
            },
            memory_regions={}
        )

        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="Processing complete",  # UART output appears correct
            error_message=None,
            exit_code=0,
            observed_state=corrupted_state
        )

        # Variable-based comparison detects corruption - should be SDC
        assert outcome == Outcome.SDC
        assert classifier.get_sdc_details() is not None

    def test_backward_compatible_uart_mode(self):
        """Classifier works in UART-only mode."""
        # No state_comparator - UART-only mode
        classifier = OutcomeClassifier(
            detection_string="MISMATCH",
            golden_output="Expected result: 42"
        )

        # MASKED via UART
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="Expected result: 42",
            error_message=None,
            exit_code=0,
            observed_state=None  # No state provided
        )
        assert outcome == Outcome.MASKED

        # SDC via UART
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="Expected result: 99",  # Wrong output
            error_message=None,
            exit_code=0,
            observed_state=None
        )
        assert outcome == Outcome.SDC

    def test_comparison_mode_reporting(self, tmp_path):
        """get_comparison_mode() should report active mode correctly."""
        from fim.analysis.comparator import StateComparator
        from fim.analysis.observable_state import ObservableState

        # Variable-based mode
        golden_dir = tmp_path / "golden"
        golden_dir.mkdir()
        (golden_dir / "observable_state.json").write_text('{"variables": {}, "memory_regions": {}}')

        state_comp = StateComparator(str(golden_dir))
        classifier = OutcomeClassifier(state_comparator=state_comp)
        assert classifier.get_comparison_mode() == "variable-based"

        # UART-based mode
        classifier = OutcomeClassifier(golden_output="test")
        assert classifier.get_comparison_mode() == "uart-based"

        # Detection-only mode
        classifier = OutcomeClassifier(detection_string="MISMATCH")
        assert classifier.get_comparison_mode() == "detection-only"

    def test_priority_unchanged_with_state_comparator(self, tmp_path):
        """Classification priority should remain unchanged with state comparator."""
        from fim.analysis.comparator import StateComparator
        from fim.analysis.observable_state import ObservableState, VariableValue

        # Create golden state
        golden_dir = tmp_path / "golden"
        golden_dir.mkdir()
        golden_state_path = golden_dir / "observable_state.json"

        golden_state = ObservableState(
            variables={"var": VariableValue("var", 0x1000, 4, 42, "int")},
            memory_regions={}
        )
        with open(golden_state_path, 'w') as f:
            import json
            json.dump(golden_state.to_dict(), f)

        state_comp = StateComparator(str(golden_dir))
        classifier = OutcomeClassifier(
            detection_string="MISMATCH",
            state_comparator=state_comp
        )

        matching_state = ObservableState(
            variables={"var": VariableValue("var", 0x1000, 4, 42, "int")},
            memory_regions={}
        )

        # TIMEOUT beats everything
        assert classifier.classify(
            timed_out=True, crashed=False, output="MISMATCH",
            error_message=None, exit_code=1, observed_state=matching_state
        ) == Outcome.TIMEOUT

        # CRASH beats DETECTED, SDC, MASKED
        assert classifier.classify(
            timed_out=False, crashed=True, output="MISMATCH",
            error_message="Segfault", exit_code=2, observed_state=matching_state
        ) == Outcome.CRASH

        # DETECTED beats SDC, MASKED
        assert classifier.classify(
            timed_out=False, crashed=False, output="MISMATCH",
            error_message=None, exit_code=1, observed_state=matching_state
        ) == Outcome.DETECTED


# ---------------------------------------------------------------------------
# Classifier distinguishes true masking from missed injection
# ---------------------------------------------------------------------------

class TestClassifierInfraFailure:
    """
    Silent-failure gap: when a fault injection step itself fails (e.g. GDB
    write timed out, QEMU crashed before injection), the result that arrives
    at the classifier may be indistinguishable from a genuinely masked fault
    - both produce output that matches the golden reference.

    Tests:
    1. ``test_masked_when_output_matches_golden`` - baseline confirmation that
       matching output -> MASKED.
    2. ``test_infrastructure_failure_outcome_documented`` - if error_message
       contains "infrastructure failure", the classifier returns the
       distinct INFRASTRUCTURE_FAILURE outcome rather than silently
       classifying the run as MASKED.
    """

    def test_masked_when_output_matches_golden(self):
        """
        BASELINE: output matching the golden reference → MASKED.

        The test serves as a reference point for the infrastructure-failure
        test below.
        """
        classifier = OutcomeClassifier(
            golden_output="Result: 42",
            detection_string="MISMATCH"
        )
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="Result: 42",
            error_message=None
        )
        assert outcome == Outcome.MASKED

    def test_infrastructure_failure_outcome_documented(self):
        """
        A result whose error_message indicates an infrastructure failure
        receives a distinct outcome - not MASKED, not generic CRASH - so
        campaign statistics aren't silently polluted.

        Scenario: injection harness detects GDB write didn't land (e.g.
        connection dropped), sets error_message to "infrastructure
        failure: GDB write lost", but UART output still matches golden
        because the benchmark ran unmodified.

        Outcome: Outcome.INFRASTRUCTURE_FAILURE - the named distinct
        class the classifier emits at Priority 2 (before CRASH) when
        error_message contains "infrastructure failure"
        (case-insensitive).
        """
        classifier = OutcomeClassifier(
            golden_output="Result: 42",
            detection_string="MISMATCH"
        )

        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="Result: 42",
            error_message="infrastructure failure: GDB write lost"
        )

        assert outcome == Outcome.INFRASTRUCTURE_FAILURE

    def test_state_comparator_configured_but_no_observed_state(self, tmp_path):
        """
        When a benchmark publishes results via memory variables (no UART, e.g.
        fibonacci), state_comparator is configured but the simulator backend
        may not capture observed_state (e.g. a gem5 run without a
        state_dump). In that case the classifier must NOT silently fall
        back to UART comparison - that path would compare an empty golden
        UART against gem5's framework-noise stdout and always return SDC.

        Instead, the missing state is an INFRASTRUCTURE_FAILURE - the run
        produced no signal we can interpret. This makes the gap visible in
        the CSV (column 'outcome') instead of polluting the SDC bucket.
        """
        from fim.analysis.comparator import StateComparator
        from fim.analysis.observable_state import ObservableState

        # Minimal golden state on disk so StateComparator constructs
        golden_dir = tmp_path / "golden"
        golden_dir.mkdir()
        (golden_dir / "observable_state.json").write_text(
            '{"variables": {"result": {"name": "result", '
            '"address": "0x80000000", "size": 8, "value": 0, '
            '"type": "long unsigned int"}}, "memory_regions": {}, '
            '"capture_timestamp": 0}'
        )
        state_comp = StateComparator(str(golden_dir))

        classifier = OutcomeClassifier(
            golden_output="",  # empty - fibonacci has no UART
            detection_string="MISMATCH",
            state_comparator=state_comp,
        )

        # observed_state=None: simulator backend didn't capture it.
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output="gem5 banner + framework prints",
            error_message=None,
            exit_code=0,
            observed_state=None,
        )

        assert outcome == Outcome.INFRASTRUCTURE_FAILURE


# ── Simulator-abort vs framework-bug disambiguation ──
# A gem5 O3CPU Commit assertion abort leaves no state_dump.json, but it
# is a CRASH (the simulated system aborted; the framework did its job),
# not an INFRASTRUCTURE_FAILURE. The classifier sniffs `output` for
# known simulator-abort signatures and reclassifies. Tests pin the four
# contract corners.


class TestSimulatorAbortVsInfraFailure:
    """Verify that the classifier disambiguates `observed_state is None`
    between simulator-aborted (CRASH) and framework-wiring-missing
    (INFRASTRUCTURE_FAILURE).
    """

    def _classifier_with_state_comparator(self):
        from unittest.mock import MagicMock
        sc = MagicMock()
        return OutcomeClassifier(
            state_comparator=sc,
            golden_output="ignored when state_comparator set",
        )

    def test_o3_commit_assertion_classifies_as_crash(self):
        """gem5 O3CPU Commit::commitInsts assertion -> CRASH, not INFRA.

        Pre-fix behaviour: fibonacci_o3 register campaigns produced
        20/20 infrastructure_failure rows because state_dump.json
        wasn't written. Post-fix: stderr signature 'Assertion ...
        failed' + 'Program aborted at tick' triggers CRASH.
        """
        c = self._classifier_with_state_comparator()
        o3_abort = (
            "gem5.opt: src/cpu/o3/commit.cc:1054: "
            "void gem5::o3::Commit::commitInsts(): "
            "Assertion `!thread[tid]->noSquashFromTC' failed.\n"
            "Program aborted at tick 84349000\n"
            "--- BEGIN LIBC BACKTRACE ---\n"
        )
        outcome = c.classify(
            timed_out=False,
            crashed=False,
            output=o3_abort,
            error_message=None,
            exit_code=0,
            observed_state=None,
        )
        assert outcome == Outcome.CRASH

    def test_gem5_panic_classifies_as_crash(self):
        """gem5 `panic:` lines also count as simulator aborts."""
        c = self._classifier_with_state_comparator()
        outcome = c.classify(
            timed_out=False,
            crashed=False,
            output="panic: Invalid memory access at 0xDEADBEEF",
            error_message=None,
            exit_code=0,
            observed_state=None,
        )
        assert outcome == Outcome.CRASH

    def test_segfault_classifies_as_crash(self):
        """Bare SIGSEGV in output counts too (e.g. NVMain crash)."""
        c = self._classifier_with_state_comparator()
        outcome = c.classify(
            timed_out=False,
            crashed=False,
            output="Segmentation fault (core dumped)",
            error_message=None,
            exit_code=0,
            observed_state=None,
        )
        assert outcome == Outcome.CRASH

    def test_framework_wiring_gap_still_infrastructure_failure(self):
        """Counter-case: no abort signature + observed_state None ->
        INFRASTRUCTURE_FAILURE (don't silently classify framework gaps as masked/sdc).
        """
        c = self._classifier_with_state_comparator()
        outcome = c.classify(
            timed_out=False,
            crashed=False,
            output="gem5 banner; ordinary stdout; no abort markers",
            error_message=None,
            exit_code=0,
            observed_state=None,
        )
        assert outcome == Outcome.INFRASTRUCTURE_FAILURE


def test_a_qemu_crash_printed_before_the_host_signal_stays_a_crash():
    """The guest prints its crash report, then the host kills QEMU. The
    row carries an infrastructure message (the signal), but nothing says the
    fault was not written: the console crash decides, as before."""
    import types
    from fim.campaigns.base_campaign import BaseCampaign, InjectionResult
    row = InjectionResult(1, 150, "register", "a0", 128, 129, 0)
    row.uart_output = "FATAL EXCEPTION\n"
    row.exit_code = -9
    BaseCampaign._flag_qemu_self_exit(types.SimpleNamespace(qemu=None), row)
    assert row.error_message.startswith("infrastructure failure:")
    OutcomeClassifier(golden_output="OK", crash_patterns=["FATAL EXCEPTION"]).classify_batch([row])
    assert row.outcome == "crash"
