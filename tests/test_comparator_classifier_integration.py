# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Integration tests for GoldenComparator and OutcomeClassifier.

These tests verify that the comparator integrates correctly with the
classifier for SDC detection in fault injection campaigns.
"""

import json
import pytest
import tempfile
from pathlib import Path

from fim.analysis.comparator import GoldenComparator
from fim.analysis.classifier import OutcomeClassifier, Outcome


@pytest.fixture
def golden_dir_with_data():
    """Create temporary golden directory with test data."""
    with tempfile.TemporaryDirectory() as tmpdir:
        golden_dir = Path(tmpdir) / "golden" / "test"
        golden_dir.mkdir(parents=True)

        # Create expected output
        with open(golden_dir / "expected_output.txt", 'w') as f:
            f.write("Expected result: 42\nComputation successful\n")

        # Create trace
        trace_data = {
            "benchmark": "test",
            "total_instructions": 500,
            "sample_interval": 100,
            "trace": [
                {"instruction_count": 0, "pc": 0x10000},
                {"instruction_count": 100, "pc": 0x10100},
                {"instruction_count": 200, "pc": 0x10200},
            ]
        }
        with open(golden_dir / "trace.json", 'w') as f:
            json.dump(trace_data, f)

        yield golden_dir


class TestComparatorClassifierIntegration:
    """Test integration between GoldenComparator and OutcomeClassifier."""

    def test_classifier_uses_comparator_output_for_sdc(self, golden_dir_with_data):
        """Test classifier detects SDC using comparator's golden output."""
        # Load golden data via comparator
        comparator = GoldenComparator(str(golden_dir_with_data))
        golden_output = comparator.get_golden_output()

        # Create classifier with golden output from comparator
        classifier = OutcomeClassifier(
            detection_string="ERROR",
            golden_output=golden_output
        )

        # Test SDC case (output differs from golden)
        faulty_output = "Expected result: 99\nComputation successful\n"
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output=faulty_output,
            error_message=None
        )
        assert outcome == Outcome.SDC

    def test_classifier_uses_comparator_output_for_masked(self, golden_dir_with_data):
        """Test classifier detects MASKED using comparator's golden output."""
        comparator = GoldenComparator(str(golden_dir_with_data))
        golden_output = comparator.get_golden_output()

        classifier = OutcomeClassifier(
            detection_string="ERROR",
            golden_output=golden_output
        )

        # Test MASKED case (output matches golden)
        correct_output = "Expected result: 42\nComputation successful\n"
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output=correct_output,
            error_message=None
        )
        assert outcome == Outcome.MASKED

    def test_classifier_detects_before_sdc_check(self, golden_dir_with_data):
        """Test classifier prioritizes DETECTED over SDC."""
        comparator = GoldenComparator(str(golden_dir_with_data))
        golden_output = comparator.get_golden_output()

        classifier = OutcomeClassifier(
            detection_string="DMR MISMATCH",
            golden_output=golden_output
        )

        # Output differs AND contains detection string
        # Should classify as DETECTED (higher priority than SDC)
        detected_output = "DMR MISMATCH: values differ\nExpected result: 99\n"
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output=detected_output,
            error_message=None
        )
        assert outcome == Outcome.DETECTED

    def test_comparator_output_comparison_mode_matches_classifier(self, golden_dir_with_data):
        """Test comparator's normalized mode matches classifier behavior."""
        comparator = GoldenComparator(str(golden_dir_with_data), enable_strict_mode=False)
        golden_output = comparator.get_golden_output()

        classifier = OutcomeClassifier(
            golden_output=golden_output,
            enable_strict_mode=False
        )

        # Output with trailing whitespace should still MATCH in normalized mode
        output_with_whitespace = "Expected result: 42\nComputation successful\n   \n"

        # Comparator says it matches
        assert comparator.compare_output(output_with_whitespace) is True

        # Classifier should also say MASKED (not SDC)
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output=output_with_whitespace,
            error_message=None
        )
        assert outcome == Outcome.MASKED

    def test_comparator_strict_mode_matches_classifier(self, golden_dir_with_data):
        """Test comparator's strict mode matches classifier strict behavior."""
        comparator = GoldenComparator(str(golden_dir_with_data), enable_strict_mode=True)
        golden_output = comparator.get_golden_output()

        classifier = OutcomeClassifier(
            golden_output=golden_output,
            enable_strict_mode=True
        )

        # Output with trailing space differs in strict mode
        output_with_space = "Expected result: 42\nComputation successful\n "

        # Comparator says it differs
        assert comparator.compare_output(output_with_space) is False

        # Classifier should say SDC
        outcome = classifier.classify(
            timed_out=False,
            crashed=False,
            output=output_with_space,
            error_message=None
        )
        assert outcome == Outcome.SDC

    def test_comparator_provides_debugging_info_for_sdc(self, golden_dir_with_data):
        """Test comparator provides useful debugging info when SDC detected."""
        comparator = GoldenComparator(str(golden_dir_with_data))

        # Faulty output
        faulty_output = "Expected result: 999\nComputation successful\n"

        # Get difference details
        diff = comparator.get_output_difference(faulty_output)
        assert diff is not None
        assert diff.position == 17  # Position where "42" differs from "999"
        assert "42" in diff.golden_excerpt
        assert "999" in diff.actual_excerpt

    def test_comparator_trace_available_for_analysis(self, golden_dir_with_data):
        """Test comparator provides trace for divergence analysis."""
        comparator = GoldenComparator(str(golden_dir_with_data))

        assert comparator.has_golden_trace() is True
        assert comparator.get_golden_instruction_count() == 500

        # Can use trace for divergence analysis
        actual_trace = [
            {"instruction_count": 0, "pc": 0x10000},
            {"instruction_count": 100, "pc": 0x99999},  # Diverged
        ]
        divergence = comparator.compare_trace(actual_trace)
        assert divergence is not None
        assert divergence.instruction_index == 1
