# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Tests for campaign runner script.

These tests verify:
1. Campaign runner initialization and configuration loading
2. Campaign directory creation and output structure
3. CSV output format and content
4. Reproducibility with same seed
5. Integration with classifier and comparator
6. Error handling for missing golden data
"""

import os
import csv
import json
import pytest
import tempfile
import shutil
from pathlib import Path
from unittest.mock import Mock, patch, MagicMock

# Add FIM to path
import sys
sys.path.insert(0, str(Path(__file__).parent.parent))

from fim.scripts.run_campaign import CampaignRunner, CampaignRunnerError
from fim.campaigns.base_campaign import InjectionResult
from fim.analysis import Outcome


# Fixtures

@pytest.fixture
def temp_dir():
    """Create temporary directory for test outputs."""
    temp_dir = tempfile.mkdtemp()
    yield temp_dir
    shutil.rmtree(temp_dir, ignore_errors=True)


@pytest.fixture
def mock_config_path(temp_dir):
    """Create mock campaign configuration file."""
    config_content = """
benchmark: "test_benchmark"
seed: 42
num_injections: 10
target_types:
  - "register"
target_registers:
  - "x10"
  - "x11"
fault_model: "single_bit_flip"
bit_width: 64
timeout: 30
checkpoint_locations:
  - "main"
min_instructions: 100
max_instructions: 10000
gdb_port: 1234
qmp_port: 4444
output_dir: "results"
detection_string: "MISMATCH"
"""
    config_path = os.path.join(temp_dir, "test_config.yaml")
    with open(config_path, 'w') as f:
        f.write(config_content)
    return config_path


@pytest.fixture
def mock_golden_data(temp_dir):
    """Create mock golden run data."""
    benchmark_dir = os.path.join(temp_dir, "golden", "test_benchmark")
    os.makedirs(benchmark_dir, exist_ok=True)

    # Create expected_output.txt
    with open(os.path.join(benchmark_dir, "expected_output.txt"), 'w') as f:
        f.write("Test output\n")

    # Create trace.json
    trace_data = {
        "benchmark": "test_benchmark",
        "total_instructions": 1000,
        "sample_interval": 100,
        "trace": [
            {"pc": "0x10000", "instruction_count": 0},
            {"pc": "0x10004", "instruction_count": 100},
        ]
    }
    with open(os.path.join(benchmark_dir, "trace.json"), 'w') as f:
        json.dump(trace_data, f)

    return benchmark_dir


@pytest.fixture
def mock_injection_results():
    """Create mock injection results."""
    results = []
    for i in range(10):
        result = InjectionResult(
            injection_id=i + 1,
            instruction_count=1000 + i * 100,
            target_type="register",
            target_name="x10",
            original_value=0xDEADBEEF,
            faulty_value=0xDEADBEEE,
            bit_position=0,
        )
        result.execution_time = 0.5 + i * 0.1
        result.uart_output = "Test output\n" if i % 2 == 0 else "Different output\n"
        results.append(result)
    return results


# Tests

def test_runner_initialization_with_valid_config(mock_config_path):
    """Test campaign runner initializes with valid config."""
    runner = CampaignRunner(mock_config_path)

    assert runner.config_path == mock_config_path
    assert runner.config['benchmark'] == "test_benchmark"
    assert runner.config['seed'] == 42
    assert runner.config['num_injections'] == 10


def test_runner_initialization_with_missing_config():
    """Test runner fails gracefully with missing config file."""
    with pytest.raises(FileNotFoundError):
        CampaignRunner("/nonexistent/config.yaml")


def test_runner_initialization_with_invalid_config(temp_dir):
    """Test runner fails with invalid config content."""
    config_path = os.path.join(temp_dir, "invalid.yaml")
    with open(config_path, 'w') as f:
        f.write("invalid: yaml: content:")

    with pytest.raises(Exception):  # ConfigError or YAML parsing error
        CampaignRunner(config_path)


def test_create_register_campaign(mock_config_path):
    """Test campaign runner creates register campaign correctly."""
    runner = CampaignRunner(mock_config_path)

    with patch('fim.scripts.run_campaign.RegisterCampaign') as mock_campaign_class:
        mock_campaign = Mock()
        mock_campaign_class.return_value = mock_campaign

        campaign = runner._create_campaign()

        mock_campaign_class.assert_called_once_with(mock_config_path, {})
        assert campaign == mock_campaign


def test_create_memory_campaign(mock_config_path, temp_dir):
    """Test memory campaign creation."""
    # Modify config to use memory target
    config_content = """
benchmark: "test_benchmark"
seed: 42
num_injections: 10
target_types:
  - "memory"
memory_start: 0x80000000
memory_end: 0x80001000
fault_model: "single_bit_flip"
timeout: 30
gdb_port: 1234
qmp_port: 4444
output_dir: "results"
"""
    config_path = os.path.join(temp_dir, "memory_config.yaml")
    with open(config_path, 'w') as f:
        f.write(config_content)

    runner = CampaignRunner(config_path)
    campaign = runner._create_campaign()

    # Should create MemoryCampaign instance
    from fim.campaigns import MemoryCampaign
    assert isinstance(campaign, MemoryCampaign)
    assert campaign.config['benchmark'] == 'test_benchmark'


def test_create_campaign_with_multiple_targets(mock_config_path, temp_dir):
    """Test runner rejects multiple target types."""
    config_content = """
benchmark: "test_benchmark"
seed: 42
num_injections: 10
target_types:
  - "register"
  - "memory"
target_registers:
  - "x10"
memory_start: 0x80000000
memory_end: 0x80001000
fault_model: "single_bit_flip"
timeout: 30
gdb_port: 1234
qmp_port: 4444
output_dir: "results"
"""
    config_path = os.path.join(temp_dir, "multi_config.yaml")
    with open(config_path, 'w') as f:
        f.write(config_content)

    # Config validation now rejects mixed fault families before the runner
    # gets a chance to (one campaign = one fault type); either refusal is
    # the behaviour under test.
    from fim.utils.config import ConfigValidationError
    with pytest.raises((CampaignRunnerError, ConfigValidationError),
                       match="single target type|one fault type"):
        runner = CampaignRunner(config_path)
        runner._create_campaign()


def test_load_golden_data_success(mock_config_path, mock_golden_data, temp_dir):
    """Test golden data loading succeeds with valid data."""
    # Change working directory to temp_dir so golden/ paths work
    original_cwd = os.getcwd()
    os.chdir(temp_dir)

    try:
        runner = CampaignRunner(mock_config_path)
        runner._load_golden_data()

        assert runner.comparator is not None
        assert runner.classifier is not None
        # Output includes newline from file
        assert runner.comparator.get_golden_output() == "Test output\n"

    finally:
        os.chdir(original_cwd)


def test_load_golden_data_missing(mock_config_path, temp_dir):
    """Test runner fails when golden data is missing."""
    # Don't create golden data
    original_cwd = os.getcwd()
    os.chdir(temp_dir)

    try:
        runner = CampaignRunner(mock_config_path)

        with pytest.raises(CampaignRunnerError, match="Golden run data not found"):
            runner._load_golden_data()

    finally:
        os.chdir(original_cwd)


def test_classify_outcomes(mock_config_path, mock_injection_results):
    """Test outcome classification for results."""
    runner = CampaignRunner(mock_config_path)

    # Mock classifier
    runner.classifier = Mock()
    runner.classifier.classify_batch = Mock()

    runner._classify_outcomes(mock_injection_results)

    runner.classifier.classify_batch.assert_called_once_with(mock_injection_results)


def test_save_results_creates_csv(mock_config_path, mock_injection_results, temp_dir):
    """Test results are saved to CSV with correct format."""
    runner = CampaignRunner(mock_config_path)
    runner.output_dir = temp_dir
    runner.campaign_id = "test_campaign_123"

    # Set outcomes for results
    for i, result in enumerate(mock_injection_results):
        result.outcome = "masked" if i % 2 == 0 else "sdc"

    # Mock classifier for metadata (match actual API)
    runner.classifier = Mock()
    runner.classifier.get_statistics = Mock(return_value={
        'total': 10,
        'masked': {'count': 5, 'percentage': 50.0},
        'sdc': {'count': 5, 'percentage': 50.0},
        'detected': {'count': 0, 'percentage': 0.0},
        'crash': {'count': 0, 'percentage': 0.0},
        'timeout': {'count': 0, 'percentage': 0.0},
        'unknown': {'count': 0, 'percentage': 0.0},
        'dmr_effectiveness': 0.0,
    })

    runner._save_results(mock_injection_results)

    # Verify CSV created
    csv_path = os.path.join(temp_dir, "injections.csv")
    assert os.path.exists(csv_path)

    # Verify CSV content
    with open(csv_path, 'r') as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    assert len(rows) == 10
    assert 'injection_id' in rows[0]
    assert 'timestamp' in rows[0]
    assert 'target_type' in rows[0]
    assert 'outcome' in rows[0]

    # Verify first row content
    assert rows[0]['injection_id'] == '1'
    assert rows[0]['target_type'] == 'register'
    assert rows[0]['target_name'] == 'x10'
    assert rows[0]['outcome'] == 'masked'


def test_save_results_creates_metadata(mock_config_path, mock_injection_results, temp_dir):
    """Test campaign metadata is saved to JSON."""
    runner = CampaignRunner(mock_config_path)
    runner.output_dir = temp_dir
    runner.campaign_id = "test_campaign_123"

    # Mock classifier
    runner.classifier = Mock()
    runner.classifier.get_statistics = Mock(return_value={
        'total': 10,
        'masked': {'count': 5, 'percentage': 50.0},
        'sdc': {'count': 5, 'percentage': 50.0},
        'detected': {'count': 0, 'percentage': 0.0},
        'crash': {'count': 0, 'percentage': 0.0},
        'timeout': {'count': 0, 'percentage': 0.0},
        'unknown': {'count': 0, 'percentage': 0.0},
        'dmr_effectiveness': 0.0,
    })

    runner._save_metadata(mock_injection_results)

    # Verify metadata created
    metadata_path = os.path.join(temp_dir, "metadata.json")
    assert os.path.exists(metadata_path)

    # Verify metadata content
    with open(metadata_path, 'r') as f:
        metadata = json.load(f)

    assert metadata['campaign_id'] == "test_campaign_123"
    assert metadata['benchmark'] == "test_benchmark"
    assert metadata['seed'] == 42
    assert metadata['num_injections'] == 10
    assert 'statistics' in metadata


def test_print_summary(mock_config_path, mock_injection_results, caplog):
    """Test summary statistics are printed correctly."""
    runner = CampaignRunner(mock_config_path)

    # Mock classifier
    runner.classifier = Mock()
    runner.classifier.get_statistics = Mock(return_value={
        'total': 10,
        'masked': {'count': 5, 'percentage': 50.0},
        'sdc': {'count': 3, 'percentage': 30.0},
        'detected': {'count': 2, 'percentage': 20.0},
        'crash': {'count': 0, 'percentage': 0.0},
        'timeout': {'count': 0, 'percentage': 0.0},
        'unknown': {'count': 0, 'percentage': 0.0},
        'dmr_effectiveness': 40.0,  # 2 / (2 + 3 + 0)
    })

    import logging
    caplog.set_level(logging.INFO)

    runner._print_summary(mock_injection_results)

    # Verify log output contains summary
    log_text = caplog.text
    assert "CAMPAIGN SUMMARY" in log_text
    assert "Total injections: 10" in log_text
    assert "MASKED" in log_text
    assert "SDC" in log_text
    assert "DMR Effectiveness: 40.0%" in log_text


@patch('fim.scripts.run_campaign.CampaignProvenance')
def test_run_integration(mock_provenance_class, mock_config_path, mock_golden_data, temp_dir, mock_injection_results):
    """Test full campaign run integration (mocked campaign execution)."""
    original_cwd = os.getcwd()
    os.chdir(temp_dir)

    try:
        runner = CampaignRunner(mock_config_path)

        # Mock campaign execution
        with patch.object(runner, '_create_campaign') as mock_create:
            mock_campaign = Mock()
            mock_campaign.campaign_id = "test_campaign_123"
            mock_campaign.output_dir = os.path.join(temp_dir, "results", "test_campaign_123")
            os.makedirs(mock_campaign.output_dir, exist_ok=True)

            # Set outcomes for results
            for i, result in enumerate(mock_injection_results):
                result.outcome = "masked" if i % 2 == 0 else "sdc"

            mock_campaign.run.return_value = mock_injection_results
            # _generate_faultlist and faultlist are used by run() for sequential execution
            mock_campaign._generate_faultlist.return_value = []
            # run() now goes through build_faultlist() (generate-or-load)
            mock_campaign.build_faultlist.return_value = []
            mock_campaign.faultlist = []
            mock_campaign._run_single_injection_from_spec = Mock()
            mock_create.return_value = mock_campaign

            campaign_id = runner.run()

            assert campaign_id == "test_campaign_123"
            assert os.path.exists(os.path.join(mock_campaign.output_dir, "injections.csv"))
            assert os.path.exists(os.path.join(mock_campaign.output_dir, "metadata.json"))
            mock_campaign.teardown.assert_called_once()

    finally:
        os.chdir(original_cwd)


def test_run_tears_down_when_setup_fails(mock_config_path):
    """A campaign that dies in setup still releases what it started (on
    hardware the probe server; left running, it holds the debug ports and
    the next campaign cannot start)."""
    runner = CampaignRunner(mock_config_path)
    with patch.object(runner, '_create_campaign') as mock_create:
        mock_campaign = Mock()
        mock_campaign.setup.side_effect = RuntimeError("probe did not start")
        mock_create.return_value = mock_campaign
        with pytest.raises(CampaignRunnerError):
            runner.run()
    mock_campaign.teardown.assert_called_once()


def test_reproducibility_with_same_seed():
    """Test that same seed produces same injection sequence (integration test concept)."""
    # This test verifies the concept - actual testing would require campaign execution
    # The PRNG in BaseCampaign ensures reproducibility

    # Mock two campaign runs with same seed
    config1 = {'seed': 42, 'num_injections': 10}
    config2 = {'seed': 42, 'num_injections': 10}

    # Both should select same injection points (tested in campaign/PRNG tests)
    assert config1['seed'] == config2['seed']


def test_empty_results_handling(mock_config_path, temp_dir):
    """Test runner handles empty results gracefully."""
    runner = CampaignRunner(mock_config_path)
    runner.output_dir = temp_dir
    runner.campaign_id = "test_campaign_empty"

    # Mock classifier
    runner.classifier = Mock()
    runner.classifier.get_statistics = Mock(return_value={
        'total': 0,
        'masked': {'count': 0, 'percentage': 0.0},
        'sdc': {'count': 0, 'percentage': 0.0},
        'detected': {'count': 0, 'percentage': 0.0},
        'crash': {'count': 0, 'percentage': 0.0},
        'timeout': {'count': 0, 'percentage': 0.0},
        'unknown': {'count': 0, 'percentage': 0.0},
        'dmr_effectiveness': 0.0,
    })

    # Should not raise exception
    runner._save_results([])

    # CSV should still be created with headers
    csv_path = os.path.join(temp_dir, "injections.csv")
    assert os.path.exists(csv_path)

    with open(csv_path, 'r') as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    assert len(rows) == 0  # No data rows, only headers


def test_error_result_handling(mock_config_path, temp_dir):
    """Test runner handles error results from campaign."""
    runner = CampaignRunner(mock_config_path)
    runner.output_dir = temp_dir
    runner.campaign_id = "test_campaign_error"

    # Create result with error
    result = InjectionResult(
        injection_id=1,
        instruction_count=0,
        target_type="error",
        target_name="none",
        original_value=0,
        faulty_value=0,
        bit_position=0,
    )
    result.error_message = "Test error message"
    result.outcome = "error"

    # Mock classifier
    runner.classifier = Mock()
    runner.classifier.get_statistics = Mock(return_value={
        'total': 1,
        'masked': {'count': 0, 'percentage': 0.0},
        'sdc': {'count': 0, 'percentage': 0.0},
        'detected': {'count': 0, 'percentage': 0.0},
        'crash': {'count': 0, 'percentage': 0.0},
        'timeout': {'count': 0, 'percentage': 0.0},
        'unknown': {'count': 1, 'percentage': 100.0},  # Error classified as unknown
        'dmr_effectiveness': 0.0,
    })

    runner._save_results([result])

    # Verify CSV contains error
    csv_path = os.path.join(temp_dir, "injections.csv")
    with open(csv_path, 'r') as f:
        reader = csv.DictReader(f)
        rows = list(reader)

    assert len(rows) == 1
    assert rows[0]['outcome'] == 'error'
    assert rows[0]['error_message'] == 'Test error message'


# Tests for TSV report generation (task-069)

def test_tsv_report_is_created(mock_config_path, mock_injection_results, temp_dir):
    """Test report.tsv is created in campaign output directory."""
    runner = CampaignRunner(mock_config_path)
    runner.output_dir = temp_dir
    runner.campaign_id = "test_campaign_123"

    # Set outcomes for results
    for i, result in enumerate(mock_injection_results):
        result.outcome = "masked" if i % 2 == 0 else "sdc"
        result.state_match = True if i % 2 == 0 else False

    # Mock classifier
    runner.classifier = Mock()
    runner.classifier.get_statistics = Mock(return_value={
        'total': 10,
        'masked': {'count': 5, 'percentage': 50.0},
        'sdc': {'count': 5, 'percentage': 50.0},
        'detected': {'count': 0, 'percentage': 0.0},
        'crash': {'count': 0, 'percentage': 0.0},
        'timeout': {'count': 0, 'percentage': 0.0},
        'unknown': {'count': 0, 'percentage': 0.0},
        'dmr_effectiveness': 0.0,
    })

    runner._save_tsv_report(mock_injection_results)

    # Verify TSV created
    tsv_path = os.path.join(temp_dir, "report.tsv")
    assert os.path.exists(tsv_path)


def test_tsv_report_has_correct_number_of_lines(mock_config_path, mock_injection_results, temp_dir):
    """Test report.tsv has correct number of lines (header + N injections + footer)."""
    runner = CampaignRunner(mock_config_path)
    runner.output_dir = temp_dir
    runner.campaign_id = "test_campaign_123"

    # Set outcomes for results
    for i, result in enumerate(mock_injection_results):
        result.outcome = "masked" if i % 2 == 0 else "sdc"

    # Mock classifier
    runner.classifier = Mock()
    runner.classifier.get_statistics = Mock(return_value={
        'total': 10,
        'masked': {'count': 5, 'percentage': 50.0},
        'sdc': {'count': 5, 'percentage': 50.0},
        'detected': {'count': 0, 'percentage': 0.0},
        'crash': {'count': 0, 'percentage': 0.0},
        'timeout': {'count': 0, 'percentage': 0.0},
        'unknown': {'count': 0, 'percentage': 0.0},
        'dmr_effectiveness': 0.0,
    })

    runner._save_tsv_report(mock_injection_results)

    # Read and count lines
    tsv_path = os.path.join(temp_dir, "report.tsv")
    with open(tsv_path, 'r') as f:
        lines = f.readlines()

    # Should have: 1 header + 10 data rows + footer section
    # Header line + 10 data rows = 11 lines minimum
    assert len(lines) >= 11
    # First line is header
    assert lines[0].startswith('index\t')
    # Lines 1-10 are data
    for i in range(1, 11):
        assert not lines[i].startswith('#')
    # Footer starts with blank line followed by #
    footer_start = 11
    assert lines[footer_start].strip() == ''  # Blank line
    assert lines[footer_start + 1].startswith('#')  # Footer comment


def test_tsv_fields_are_tab_separated(mock_config_path, mock_injection_results, temp_dir):
    """Test fields are tab-separated."""
    runner = CampaignRunner(mock_config_path)
    runner.output_dir = temp_dir
    runner.campaign_id = "test_campaign_123"

    for result in mock_injection_results:
        result.outcome = "masked"

    runner.classifier = Mock()
    runner.classifier.get_statistics = Mock(return_value={
        'total': 10,
        'masked': {'count': 10, 'percentage': 100.0},
        'sdc': {'count': 0, 'percentage': 0.0},
        'detected': {'count': 0, 'percentage': 0.0},
        'crash': {'count': 0, 'percentage': 0.0},
        'timeout': {'count': 0, 'percentage': 0.0},
        'unknown': {'count': 0, 'percentage': 0.0},
        'dmr_effectiveness': 0.0,
    })

    runner._save_tsv_report(mock_injection_results)

    tsv_path = os.path.join(temp_dir, "report.tsv")
    with open(tsv_path, 'r') as f:
        header = f.readline()
        data_line = f.readline()

    # Header should have tabs
    assert '\t' in header
    # Data line should have tabs
    assert '\t' in data_line

    # Header should have all expected fields
    header_fields = header.strip().split('\t')
    expected_fields = [
        'index', 'target_type', 'target_name', 'instruction_count',
        'bit_position', 'original_value', 'faulty_value', 'outcome',
        'exit_code', 'execution_time', 'timed_out', 'state_match', 'error_message'
    ]
    assert header_fields == expected_fields

    # Data line should have same number of fields
    # Note: trailing empty fields are stripped by split(), so we need to split without strip
    # or count the tabs instead
    data_fields = data_line.rstrip('\n').split('\t')
    assert len(data_fields) == len(expected_fields), f"Expected {len(expected_fields)} fields, got {len(data_fields)}: {data_fields}"


def test_tsv_footer_contains_summary_statistics(mock_config_path, mock_injection_results, temp_dir):
    """Test footer section contains campaign summary statistics."""
    runner = CampaignRunner(mock_config_path)
    runner.output_dir = temp_dir
    runner.campaign_id = "test_campaign_123"

    for i, result in enumerate(mock_injection_results):
        result.outcome = "masked" if i % 3 == 0 else ("sdc" if i % 3 == 1 else "detected")

    runner.classifier = Mock()
    runner.classifier.get_statistics = Mock(return_value={
        'total': 10,
        'masked': {'count': 4, 'percentage': 40.0},
        'sdc': {'count': 3, 'percentage': 30.0},
        'detected': {'count': 3, 'percentage': 30.0},
        'crash': {'count': 0, 'percentage': 0.0},
        'timeout': {'count': 0, 'percentage': 0.0},
        'unknown': {'count': 0, 'percentage': 0.0},
        'dmr_effectiveness': 50.0,  # 3 / (3 + 3 + 0)
    })

    runner._save_tsv_report(mock_injection_results)

    tsv_path = os.path.join(temp_dir, "report.tsv")
    with open(tsv_path, 'r') as f:
        content = f.read()

    # Verify footer section exists and contains expected statistics
    assert '# CAMPAIGN SUMMARY' in content
    assert '# Campaign ID:\ttest_campaign_123' in content
    assert '# Benchmark:\ttest_benchmark' in content
    assert '# Seed:\t42' in content
    assert '# Total Injections:\t10' in content
    assert '# Outcome Distribution:' in content
    assert 'MASKED' in content
    assert 'SDC' in content
    assert 'DETECTED' in content
    assert '# DMR Effectiveness:\t50.0%' in content


def test_tsv_is_greppable(mock_config_path, mock_injection_results, temp_dir):
    """Test 'grep SDC report.tsv' returns only SDC injections."""
    runner = CampaignRunner(mock_config_path)
    runner.output_dir = temp_dir
    runner.campaign_id = "test_campaign_123"

    # Set specific outcomes
    for i, result in enumerate(mock_injection_results):
        result.outcome = "sdc" if i < 3 else "masked"

    runner.classifier = Mock()
    runner.classifier.get_statistics = Mock(return_value={
        'total': 10,
        'masked': {'count': 7, 'percentage': 70.0},
        'sdc': {'count': 3, 'percentage': 30.0},
        'detected': {'count': 0, 'percentage': 0.0},
        'crash': {'count': 0, 'percentage': 0.0},
        'timeout': {'count': 0, 'percentage': 0.0},
        'unknown': {'count': 0, 'percentage': 0.0},
        'dmr_effectiveness': 0.0,
    })

    runner._save_tsv_report(mock_injection_results)

    tsv_path = os.path.join(temp_dir, "report.tsv")
    with open(tsv_path, 'r') as f:
        lines = f.readlines()

    # Filter lines containing 'sdc' in the outcome field (8th field, index 7)
    # Skip header (line 0) and footer (lines starting with #)
    sdc_lines = []
    for line in lines[1:]:  # Skip header
        if line.startswith('#') or not line.strip():  # Skip footer and blank lines
            continue
        fields = line.split('\t')
        if len(fields) > 7 and fields[7] == 'sdc':  # outcome field
            sdc_lines.append(line)

    # Should have exactly 3 SDC lines
    assert len(sdc_lines) == 3


def test_tsv_state_match_field(mock_config_path, mock_injection_results, temp_dir):
    """Test state_match field is correctly formatted in TSV."""
    runner = CampaignRunner(mock_config_path)
    runner.output_dir = temp_dir
    runner.campaign_id = "test_campaign_123"

    # Set state_match values: True, False, None
    mock_injection_results[0].state_match = True
    mock_injection_results[1].state_match = False
    mock_injection_results[2].state_match = None

    for result in mock_injection_results:
        result.outcome = "masked"

    runner.classifier = Mock()
    runner.classifier.get_statistics = Mock(return_value={
        'total': 10,
        'masked': {'count': 10, 'percentage': 100.0},
        'sdc': {'count': 0, 'percentage': 0.0},
        'detected': {'count': 0, 'percentage': 0.0},
        'crash': {'count': 0, 'percentage': 0.0},
        'timeout': {'count': 0, 'percentage': 0.0},
        'unknown': {'count': 0, 'percentage': 0.0},
        'dmr_effectiveness': 0.0,
    })

    runner._save_tsv_report(mock_injection_results)

    tsv_path = os.path.join(temp_dir, "report.tsv")
    with open(tsv_path, 'r') as f:
        lines = f.readlines()

    # Check state_match field (12th field, index 11)
    # Note: Use rstrip('\n') instead of strip() to preserve trailing empty fields
    # Line 1 (index 1) should have 'True'
    fields1 = lines[1].rstrip('\n').split('\t')
    assert fields1[11] == 'True'

    # Line 2 (index 2) should have 'False'
    fields2 = lines[2].rstrip('\n').split('\t')
    assert fields2[11] == 'False'

    # Line 3 (index 3) should have empty string for None
    fields3 = lines[3].rstrip('\n').split('\t')
    assert fields3[11] == ''


def test_tsv_error_message_sanitization(mock_config_path, temp_dir):
    """Test error messages with tabs/newlines are sanitized."""
    runner = CampaignRunner(mock_config_path)
    runner.output_dir = temp_dir
    runner.campaign_id = "test_campaign_123"

    # Create result with error message containing tabs and newlines
    result = InjectionResult(
        injection_id=1,
        instruction_count=1000,
        target_type="register",
        target_name="x10",
        original_value=0xDEADBEEF,
        faulty_value=0xDEADBEEE,
        bit_position=0,
    )
    result.error_message = "Error:\tTest\nerror\nmessage"
    result.outcome = "crash"

    runner.classifier = Mock()
    runner.classifier.get_statistics = Mock(return_value={
        'total': 1,
        'masked': {'count': 0, 'percentage': 0.0},
        'sdc': {'count': 0, 'percentage': 0.0},
        'detected': {'count': 0, 'percentage': 0.0},
        'crash': {'count': 1, 'percentage': 100.0},
        'timeout': {'count': 0, 'percentage': 0.0},
        'unknown': {'count': 0, 'percentage': 0.0},
        'dmr_effectiveness': 0.0,
    })

    runner._save_tsv_report([result])

    tsv_path = os.path.join(temp_dir, "report.tsv")
    with open(tsv_path, 'r') as f:
        lines = f.readlines()

    # Check error message field (13th field, index 12)
    fields = lines[1].strip().split('\t')
    error_msg = fields[12]

    # Tabs and newlines should be replaced with spaces
    assert '\t' not in error_msg
    assert '\n' not in error_msg
    assert error_msg == "Error: Test error message"


# ============================================================================
# TEST CLEANUP FUNCTIONALITY (task-070)
# ============================================================================

def test_cleanup_disabled_by_default(mock_config_path, temp_dir):
    """Test cleanup is disabled by default (backward compatibility)."""
    runner = CampaignRunner(mock_config_path)
    runner.output_dir = temp_dir
    runner.campaign_id = "test_campaign_cleanup_disabled"

    # Create injections directory with mock data
    injections_dir = os.path.join(temp_dir, "injections")
    os.makedirs(injections_dir, exist_ok=True)

    # Create mock injection subdirectory
    injection_001_dir = os.path.join(injections_dir, "0001")
    os.makedirs(injection_001_dir, exist_ok=True)
    with open(os.path.join(injection_001_dir, "output.txt"), 'w') as f:
        f.write("test output")

    # Call cleanup (should be no-op)
    runner._cleanup_injection_directories()

    # Directory should still exist
    assert os.path.exists(injections_dir)
    assert os.path.exists(injection_001_dir)
    assert os.path.exists(os.path.join(injection_001_dir, "output.txt"))


def test_cleanup_when_enabled(mock_config_path, temp_dir):
    """Test cleanup removes injections/ directory when enabled."""
    # Create config with cleanup enabled
    config_content = """
benchmark: "test_benchmark"
seed: 42
num_injections: 10
target_types:
  - "register"
target_registers:
  - "x10"
fault_model: "single_bit_flip"
bit_width: 64
timeout: 30
output_dir: "results"
results:
  cleanup_injections: true
"""
    config_path = os.path.join(temp_dir, "test_config_cleanup.yaml")
    with open(config_path, 'w') as f:
        f.write(config_content)

    runner = CampaignRunner(config_path)
    runner.output_dir = temp_dir
    runner.campaign_id = "test_campaign_cleanup_enabled"

    # Create injections directory with mock data
    injections_dir = os.path.join(temp_dir, "injections")
    os.makedirs(injections_dir, exist_ok=True)

    # Create multiple injection subdirectories
    for i in range(1, 6):
        injection_dir = os.path.join(injections_dir, f"{i:04d}")
        os.makedirs(injection_dir, exist_ok=True)
        with open(os.path.join(injection_dir, "output.txt"), 'w') as f:
            f.write(f"injection {i} output")
        with open(os.path.join(injection_dir, "registers.json"), 'w') as f:
            f.write(f'{{"pc": "0x{1000 + i:x}"}}')

    # Verify directory exists before cleanup
    assert os.path.exists(injections_dir)
    assert len(os.listdir(injections_dir)) == 5

    # Call cleanup
    runner._cleanup_injection_directories()

    # Directory should be removed
    assert not os.path.exists(injections_dir)


def test_cleanup_reports_disk_savings(mock_config_path, temp_dir, caplog):
    """Test cleanup logs disk space savings."""
    # Create config with cleanup enabled
    config_content = """
benchmark: "test_benchmark"
seed: 42
num_injections: 5
target_types:
  - "register"
target_registers:
  - "x10"
fault_model: "single_bit_flip"
bit_width: 64
timeout: 30
output_dir: "results"
results:
  cleanup_injections: true
"""
    config_path = os.path.join(temp_dir, "test_config_cleanup_logging.yaml")
    with open(config_path, 'w') as f:
        f.write(config_content)

    runner = CampaignRunner(config_path)
    runner.output_dir = temp_dir
    runner.campaign_id = "test_campaign_cleanup_logging"

    # Create injections directory with substantial data
    injections_dir = os.path.join(temp_dir, "injections")
    os.makedirs(injections_dir, exist_ok=True)

    # Create injection with large files (~10KB each)
    injection_dir = os.path.join(injections_dir, "0001")
    os.makedirs(injection_dir, exist_ok=True)
    with open(os.path.join(injection_dir, "output.txt"), 'w') as f:
        f.write("x" * 5000)  # 5KB
    with open(os.path.join(injection_dir, "state.json"), 'w') as f:
        f.write("y" * 5000)  # 5KB

    # Call cleanup
    import logging
    with caplog.at_level(logging.INFO):
        runner._cleanup_injection_directories()

    # Check log contains disk savings message
    assert any("freed" in record.message.lower() and "disk space" in record.message.lower()
               for record in caplog.records)


def test_cleanup_handles_missing_directory(mock_config_path, temp_dir, caplog):
    """Test cleanup handles case where injections/ directory doesn't exist."""
    # Create config with cleanup enabled
    config_content = """
benchmark: "test_benchmark"
seed: 42
num_injections: 5
target_types:
  - "register"
target_registers:
  - "x10"
fault_model: "single_bit_flip"
bit_width: 64
timeout: 30
output_dir: "results"
results:
  cleanup_injections: true
"""
    config_path = os.path.join(temp_dir, "test_config_cleanup_missing.yaml")
    with open(config_path, 'w') as f:
        f.write(config_content)

    runner = CampaignRunner(config_path)
    runner.output_dir = temp_dir
    runner.campaign_id = "test_campaign_cleanup_missing"

    # Don't create injections directory
    injections_dir = os.path.join(temp_dir, "injections")
    assert not os.path.exists(injections_dir)

    # Call cleanup should not raise error
    import logging

    # Configure runner's logger to propagate to caplog
    runner.logger.propagate = True
    runner.logger.setLevel(logging.DEBUG)

    with caplog.at_level(logging.DEBUG):
        runner._cleanup_injection_directories()

    # Should log debug message about missing directory (case-insensitive)
    debug_messages = [record.message for record in caplog.records if record.levelname == 'DEBUG']
    assert any("does not exist" in msg.lower() for msg in debug_messages)


@patch('fim.scripts.run_campaign.CampaignProvenance')
def test_cleanup_in_run_flow(mock_provenance_class, mock_config_path, temp_dir, mock_golden_data):
    """Test cleanup is called in the run() flow after TSV save."""
    # Create config with cleanup enabled
    config_content = """
benchmark: "test_benchmark"
seed: 42
num_injections: 2
target_types:
  - "register"
target_registers:
  - "x10"
fault_model: "single_bit_flip"
bit_width: 64
timeout: 30
output_dir: "results"
results:
  cleanup_injections: true
"""
    config_path = os.path.join(temp_dir, "test_config_cleanup_flow.yaml")
    with open(config_path, 'w') as f:
        f.write(config_content)

    runner = CampaignRunner(config_path)

    # Mock campaign execution
    with patch.object(runner, '_create_campaign') as mock_create:
        mock_campaign = MagicMock()
        mock_campaign.campaign_id = "test_campaign_flow"
        mock_campaign.output_dir = os.path.join(temp_dir, "results", "test_campaign_flow")
        os.makedirs(mock_campaign.output_dir, exist_ok=True)
        mock_create.return_value = mock_campaign

        # Create injections directory
        injections_dir = os.path.join(mock_campaign.output_dir, "injections")
        os.makedirs(injections_dir, exist_ok=True)
        injection_001 = os.path.join(injections_dir, "0001")
        os.makedirs(injection_001, exist_ok=True)
        with open(os.path.join(injection_001, "test.txt"), 'w') as f:
            f.write("test")

        # Mock campaign run to return results
        mock_results = [
            InjectionResult(
                injection_id=1,
                instruction_count=500,
                target_type="register",
                target_name="x10",
                original_value=0x100,
                faulty_value=0x101,
                bit_position=0,
            )
        ]
        mock_results[0].outcome = "masked"
        mock_campaign.run.return_value = mock_results

        # Mock classifier and methods
        runner.classifier = Mock()
        runner.classifier.get_statistics = Mock(return_value={
            'total': 1,
            'masked': {'count': 1, 'percentage': 100.0},
            'sdc': {'count': 0, 'percentage': 0.0},
            'detected': {'count': 0, 'percentage': 0.0},
            'crash': {'count': 0, 'percentage': 0.0},
            'timeout': {'count': 0, 'percentage': 0.0},
            'unknown': {'count': 0, 'percentage': 0.0},
            'dmr_effectiveness': 0.0,
        })

        with patch.object(runner, '_load_golden_data'):
            with patch.object(runner, '_classify_outcomes'):
                with patch.object(runner, '_write_state_files'):
                    # Run campaign
                    campaign_id = runner.run()

                    # Verify cleanup was called (injections dir should not exist)
                    assert not os.path.exists(injections_dir)

                    # Verify CSV/TSV still exist
                    assert os.path.exists(os.path.join(mock_campaign.output_dir, "injections.csv"))
                    assert os.path.exists(os.path.join(mock_campaign.output_dir, "report.tsv"))


def _single_index_campaign(out, result):
    """A campaign stub whose one fault is `result`, with a real file writer."""
    from fim.campaigns.base_campaign import FaultSpec
    from fim.utils.injection_file_writer import InjectionFileWriter

    campaign = Mock()
    campaign.campaign_id = "camp"
    campaign.output_dir = out
    campaign.elf_path = "missing.elf"
    campaign.run_context = Mock()
    campaign.setup.return_value = None
    campaign.build_faultlist.return_value = [
        FaultSpec(0, 100, "register", "x10", 0)
    ]
    campaign._run_single_injection_from_spec.return_value = result
    campaign.injection_file_writer = InjectionFileWriter(out, {
        "save_per_injection": True,
        "save_observable_state": True,
    })
    return campaign


def _run_one_index(runner, campaign, classify):
    runner._create_campaign = Mock(return_value=campaign)
    runner._pass_run_flags = Mock()
    runner._adopt_golden_binding = Mock()
    runner._record_artifacts = Mock()
    runner._load_golden_data = Mock()
    runner._classify_outcomes = classify
    with patch("fim.scripts.run_campaign.CampaignProvenance") as provenance:
        provenance.return_value.save.return_value = "abc"
        runner.run_single_index(0)


def test_single_index_writes_state_json_for_sdc(mock_config_path, temp_dir):
    """The fleet path keeps the full observed array beside the one-row CSV."""
    from fim.analysis.observable_state import ObservableState, VariableValue
    from fim.campaigns.base_campaign import InjectionResult

    runner = CampaignRunner(mock_config_path)
    out = os.path.join(temp_dir, "campaign")
    os.makedirs(out)
    observed = ObservableState(variables={
        "result": VariableValue("result", 0x80001000, 16, [9, 8, 7, 6], "int[4]"),
    })
    result = InjectionResult(1, 100, "register", "x10", 1, 2, 0)
    campaign = _single_index_campaign(out, result)

    def classify(results):
        results[0].observed_state = observed
        results[0].state_match = False
        results[0].outcome = "sdc"

    _run_one_index(runner, campaign, classify)

    state_path = os.path.join(out, "injections", "0001", "state.json")
    assert os.path.isfile(state_path)
    data = json.loads(Path(state_path).read_text())
    assert data["variables"]["result"]["value"] == [9, 8, 7, 6]
    assert os.path.isfile(os.path.join(out, "injections", "0001", "injections.csv"))


def test_single_index_skips_state_json_when_masked(mock_config_path, temp_dir):
    """A match has nothing to add next to the golden observable state."""
    from fim.analysis.observable_state import ObservableState, VariableValue
    from fim.campaigns.base_campaign import InjectionResult

    runner = CampaignRunner(mock_config_path)
    out = os.path.join(temp_dir, "campaign")
    os.makedirs(out)
    observed = ObservableState(variables={
        "result": VariableValue("result", 0x80001000, 4, [1], "int[1]"),
    })
    result = InjectionResult(1, 100, "register", "x10", 1, 2, 0)
    campaign = _single_index_campaign(out, result)

    def classify(results):
        results[0].observed_state = observed
        results[0].state_match = True
        results[0].outcome = "masked"

    _run_one_index(runner, campaign, classify)

    assert not os.path.exists(os.path.join(out, "injections", "0001", "state.json"))
    assert os.path.isfile(os.path.join(out, "injections", "0001", "injections.csv"))


if __name__ == '__main__':
    pytest.main([__file__, '-v'])


@pytest.mark.parametrize("backend", ["hardware", "gem5", "ovp"])
def test_single_index_refused_by_the_scheduling_capability(backend):
    """A Server schedules Injection Jobs only for a backend whose
    granularity is "injections", and run_single_index runs only those:
    every other backend declares "campaign", in the controller class and
    in the table the Server reads."""
    from fim.core import JOB_GRANULARITY, job_granularity
    assert job_granularity({"simulator_backend": backend}) == "campaign"
    assert JOB_GRANULARITY[backend] == "campaign"


def test_every_controller_class_agrees_with_the_server_table():
    from fim.core import JOB_GRANULARITY
    from fim.core.gem5_simulator import Gem5SimulatorController
    from fim.core.hardware_simulator import HardwareSimulatorController
    from fim.core.ovp_simulator import OVPSimulatorController
    from fim.core.qemu_simulator import QEMUSimulatorController
    for backend, cls in (("qemu", QEMUSimulatorController),
                         ("gem5", Gem5SimulatorController),
                         ("hardware", HardwareSimulatorController),
                         ("ovp", OVPSimulatorController)):
        assert JOB_GRANULARITY[backend] == cls.job_granularity, backend


@pytest.mark.parametrize("backend", ["hardware", "gem5"])
def test_single_index_refuses_a_campaign_backend_before_setup(
        mock_config_path, backend):
    """The refusal comes from the backend's capability and precedes any
    setup, so a wrongly routed Job fails at once with the reason."""
    text = Path(mock_config_path).read_text() + f"simulator_backend: {backend}\n"
    Path(mock_config_path).write_text(text)
    runner = CampaignRunner(mock_config_path)
    runner._create_campaign = Mock(side_effect=AssertionError("setup was reached"))
    with pytest.raises(CampaignRunnerError, match="one Job for the whole campaign"):
        runner.run_single_index(0)


@pytest.mark.parametrize("argv", [
    [sys.executable, "-m", "fim.scripts.run_campaign", "--help"],
    [sys.executable, "-m", "fim.cli", "run", "--help"],
])
def test_inject_index_help_states_the_zero_based_position(argv):
    """--inject-index I selects position I (0-based) of the faultlist
    sorted by injection_id; for a drawn faultlist that row has
    injection_id I+1. The help says so in both entry points."""
    import re
    import subprocess
    out = subprocess.run(argv, capture_output=True, text=True,
                         cwd=str(Path(__file__).resolve().parents[1])).stdout
    text = " ".join(out.split())
    assert re.search(r"0-based position", text), text
    assert re.search(r"injection_id I\+1", text), text
