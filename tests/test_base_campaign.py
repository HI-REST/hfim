# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Tests for BaseCampaign class.

Verifies abstract methods enforcement, configuration loading, lifecycle management,
and error handling.
"""

import os
import tempfile
import json
import pytest

from fim.core.configuration.frozen import with_changes
from pathlib import Path
from typing import Tuple, Optional
from unittest.mock import Mock, MagicMock, patch

from fim.campaigns.base_campaign import (
    BaseCampaign,
    InjectionResult,
    FaultSpec,
    CampaignError,
    CampaignSetupError,
    CampaignExecutionError,
)
from fim.core.fault_models import FaultModel


# ============================================================================
# Test Fixtures
# ============================================================================

@pytest.fixture
def temp_config_file(tmp_path):
    """Create a temporary valid config file."""
    config_content = """
benchmark: "test_benchmark"
injection_mode: "timer"  # unit test: no icount plugin, clock is not under test
seed: 42
num_injections: 10
target_types:
  - "register"
target_registers:
  - "x10"
  - "x11"
fault_model: "single_bit_flip"
timeout: 10
bit_width: 64
checkpoint_locations:
  - "main"
min_instructions: 100
max_instructions: 10000
qemu_path: "/usr/bin/qemu-system-riscv64"
gdb_path: "/usr/bin/riscv64-unknown-linux-gnu-gdb"
gdb_port: 1234
qmp_port: 4444
output_dir: "results"
continue_on_error: true
injection_mode: "timer"
"""
    # These tests exercise the campaign machinery, not the injection clock,
    # and they mock the golden run away. icount is the default and reads
    # instruction counts a golden records, so a fixture with no golden must
    # name the clock it actually wants rather than inherit one it cannot
    # satisfy. Tests about icount set it themselves and ship a trace.json.
    config_file = tmp_path / "test_config.yaml"
    config_file.write_text(config_content)
    return str(config_file)


@pytest.fixture
def temp_elf_file(tmp_path):
    """Create a temporary ELF file at the expected path."""
    # Code looks for build/<benchmark>/bin/<benchmark>.elf
    build_dir = tmp_path / "build" / "test_benchmark" / "bin"
    build_dir.mkdir(parents=True, exist_ok=True)
    elf_file = build_dir / "test_benchmark.elf"
    elf_file.write_bytes(b'\x7fELF')  # Minimal ELF header
    return str(elf_file)


@pytest.fixture
def concrete_campaign_class():
    """Create a concrete campaign class for testing."""

    class TestCampaign(BaseCampaign):
        """Concrete test campaign implementation."""

        def inject_fault(
            self, target: str, fault_model: FaultModel, bit_position: Optional[int] = None
        ) -> Tuple[int, int, int]:
            """Dummy implementation for testing."""
            # If bit_position specified, use it; otherwise default to 0
            actual_bit = bit_position if bit_position is not None else 0
            return (0x1234, 0x1235, actual_bit)

        def _select_injection_target(self) -> Tuple[str, str]:
            """Dummy implementation for testing."""
            return ("register", "x10")

    return TestCampaign


# ============================================================================
# Test Abstract Class Enforcement
# ============================================================================

def test_cannot_instantiate_base_campaign_directly(temp_config_file):
    """BaseCampaign is abstract and cannot be instantiated."""
    with pytest.raises(TypeError) as exc_info:
        BaseCampaign(temp_config_file)

    assert "abstract" in str(exc_info.value).lower()


def test_concrete_campaign_must_implement_inject_fault(temp_config_file):
    """Concrete campaign must implement inject_fault()."""

    class IncompleteCampaign(BaseCampaign):
        """Missing inject_fault implementation."""

        def _select_injection_target(self) -> Tuple[str, str]:
            return ("register", "x10")

    with pytest.raises(TypeError) as exc_info:
        IncompleteCampaign(temp_config_file)

    assert "inject_fault" in str(exc_info.value) or "abstract" in str(exc_info.value).lower()


def test_concrete_campaign_must_implement_select_injection_target(temp_config_file):
    """Concrete campaign must implement _select_injection_target()."""

    class IncompleteCampaign(BaseCampaign):
        """Missing _select_injection_target implementation."""

        def inject_fault(
            self, target: str, fault_model: FaultModel
        ) -> Tuple[int, int, int]:
            return (0, 0, 0)

    with pytest.raises(TypeError) as exc_info:
        IncompleteCampaign(temp_config_file)

    assert "_select_injection_target" in str(exc_info.value) or "abstract" in str(exc_info.value).lower()


# ============================================================================
# Test Configuration Loading
# ============================================================================

def test_campaign_loads_valid_config(temp_config_file, concrete_campaign_class, tmp_path, monkeypatch):
    """Campaign successfully loads valid configuration."""
    # Change to temp directory to resolve relative paths
    monkeypatch.chdir(tmp_path)

    campaign = concrete_campaign_class(temp_config_file)

    assert campaign.config is not None
    assert campaign.config['benchmark'] == 'test_benchmark'
    assert campaign.config['seed'] == 42
    assert campaign.config['num_injections'] == 10


def test_campaign_fails_on_missing_config(concrete_campaign_class):
    """Campaign raises error if config file doesn't exist."""
    with pytest.raises(CampaignSetupError) as exc_info:
        concrete_campaign_class("/nonexistent/config.yaml")

    assert "not found" in str(exc_info.value).lower()


def test_campaign_fails_on_invalid_config(tmp_path, concrete_campaign_class):
    """Campaign raises error on invalid YAML."""
    invalid_config = tmp_path / "invalid.yaml"
    invalid_config.write_text("invalid: yaml: content: [")

    with pytest.raises(CampaignSetupError) as exc_info:
        concrete_campaign_class(str(invalid_config))

    assert "parse" in str(exc_info.value).lower() or "yaml" in str(exc_info.value).lower()


# ============================================================================
# Test Campaign ID Generation
# ============================================================================

def test_campaign_id_generation(temp_config_file, concrete_campaign_class, tmp_path, monkeypatch):
    """Campaign ID is generated with benchmark name and timestamp."""
    monkeypatch.chdir(tmp_path)

    campaign = concrete_campaign_class(temp_config_file)

    assert campaign.campaign_id is not None
    assert "test_benchmark" in campaign.campaign_id
    # Should contain a timestamp (8 digits for date + 6 for time)
    assert any(c.isdigit() for c in campaign.campaign_id)


def test_campaign_ids_are_unique(temp_config_file, concrete_campaign_class, tmp_path, monkeypatch):
    """Multiple campaigns have unique IDs."""
    monkeypatch.chdir(tmp_path)

    campaign1 = concrete_campaign_class(temp_config_file)
    campaign2 = concrete_campaign_class(temp_config_file)

    # IDs should differ (at least in timestamp)
    assert campaign1.campaign_id != campaign2.campaign_id


# ============================================================================
# Test Setup and Teardown
# ============================================================================

@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_setup_initializes_components(
    mock_checkpoint, mock_gdb, mock_qemu,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """Setup initializes QEMU, GDB, and checkpoint managers."""
    monkeypatch.chdir(tmp_path)

    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()

    # Verify components initialized
    assert campaign.qemu is not None
    assert campaign.gdb is not None
    assert campaign.checkpoint_mgr is not None
    assert campaign.prng is not None
    assert campaign.fault_model is not None

    # Verify setup flag set
    assert campaign._setup_complete is True


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_setup_creates_output_directory(
    mock_checkpoint, mock_gdb, mock_qemu,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """Setup creates output directory for campaign results."""
    monkeypatch.chdir(tmp_path)

    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()

    # Output directory should exist
    assert hasattr(campaign, 'output_dir')
    assert os.path.isdir(campaign.output_dir)
    assert campaign.campaign_id in campaign.output_dir


def test_setup_fails_on_missing_elf(temp_config_file, concrete_campaign_class, tmp_path, monkeypatch):
    """Setup raises error if ELF file not found."""
    monkeypatch.chdir(tmp_path)

    campaign = concrete_campaign_class(temp_config_file)

    with pytest.raises(CampaignSetupError) as exc_info:
        campaign.setup()

    assert "elf" in str(exc_info.value).lower() and "not found" in str(exc_info.value).lower()


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_setup_idempotent(
    mock_checkpoint, mock_gdb, mock_qemu,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """Calling setup multiple times is safe (idempotent)."""
    monkeypatch.chdir(tmp_path)

    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()
    campaign.setup()  # Should not raise or duplicate setup

    assert campaign._setup_complete is True


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_teardown_cleans_up_resources(
    mock_checkpoint, mock_gdb, mock_qemu,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """Teardown disconnects GDB and stops QEMU."""
    monkeypatch.chdir(tmp_path)

    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()

    # Mock instances
    mock_gdb_instance = Mock()
    mock_qemu_instance = Mock()
    campaign.gdb = mock_gdb_instance
    campaign.qemu = mock_qemu_instance

    campaign.teardown()

    # Verify cleanup calls
    mock_gdb_instance.disconnect_without_detach.assert_called_once()
    mock_gdb_instance.disconnect.assert_not_called()
    mock_qemu_instance.stop.assert_called_once()


def test_teardown_releases_the_simulator_controller(
    temp_config_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """setup() creates the controller, so teardown() releases it, even when
    its cleanup fails."""
    monkeypatch.chdir(tmp_path)
    campaign = concrete_campaign_class(temp_config_file)
    sim = Mock()
    sim.cleanup.side_effect = Exception("probe already gone")
    campaign._sim_controller = sim
    campaign.teardown()
    sim.cleanup.assert_called_once()
    assert campaign._sim_controller is None


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_teardown_handles_errors_gracefully(
    mock_checkpoint, mock_gdb, mock_qemu,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """Teardown handles errors during cleanup without raising."""
    monkeypatch.chdir(tmp_path)

    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()

    # Mock instances that raise errors
    mock_gdb_instance = Mock()
    mock_gdb_instance.disconnect.side_effect = Exception("GDB error")
    mock_qemu_instance = Mock()
    mock_qemu_instance.stop.side_effect = Exception("QEMU error")

    campaign.gdb = mock_gdb_instance
    campaign.qemu = mock_qemu_instance

    # Should not raise
    campaign.teardown()


# ============================================================================
# Test Fault Model Creation
# ============================================================================

@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_creates_single_bit_flip_model(
    mock_checkpoint, mock_gdb, mock_qemu,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """Setup creates SingleBitFlip fault model when configured."""
    monkeypatch.chdir(tmp_path)

    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()

    from fim.core.fault_models import SingleBitFlip
    assert isinstance(campaign.fault_model, SingleBitFlip)


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_creates_stuck_at_0_model(
    mock_checkpoint, mock_gdb, mock_qemu,
    tmp_path, temp_elf_file, concrete_campaign_class, monkeypatch
):
    """Setup creates StuckAt-0 fault model when configured."""
    monkeypatch.chdir(tmp_path)

    # Create config with stuck_at_0
    config_content = """
benchmark: "test_benchmark"
injection_mode: "timer"  # unit test: no icount plugin, clock is not under test
seed: 42
num_injections: 10
target_types: ["register"]
target_registers: ["x10"]
fault_model: "stuck_at_0"
timeout: 10
"""
    config_file = tmp_path / "stuck_at_0.yaml"
    config_file.write_text(config_content)

    campaign = concrete_campaign_class(str(config_file))
    campaign.setup()

    from fim.core.fault_models import StuckAt, StuckAtType
    assert isinstance(campaign.fault_model, StuckAt)
    assert campaign.fault_model._stuck_at_type == StuckAtType.STUCK_AT_0


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_creates_stuck_at_1_model(
    mock_checkpoint, mock_gdb, mock_qemu,
    tmp_path, temp_elf_file, concrete_campaign_class, monkeypatch
):
    """Setup creates StuckAt-1 fault model when configured."""
    monkeypatch.chdir(tmp_path)

    # Create config with stuck_at_1
    config_content = """
benchmark: "test_benchmark"
injection_mode: "timer"  # unit test: no icount plugin, clock is not under test
seed: 42
num_injections: 10
target_types: ["register"]
target_registers: ["x10"]
fault_model: "stuck_at_1"
timeout: 10
"""
    config_file = tmp_path / "stuck_at_1.yaml"
    config_file.write_text(config_content)

    campaign = concrete_campaign_class(str(config_file))
    campaign.setup()

    from fim.core.fault_models import StuckAt, StuckAtType
    assert isinstance(campaign.fault_model, StuckAt)
    assert campaign.fault_model._stuck_at_type == StuckAtType.STUCK_AT_1


# ============================================================================
# Test Injection Point Selection
# ============================================================================

@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_select_injection_point_respects_bounds(
    mock_checkpoint, mock_gdb, mock_qemu,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """Injection point selection respects min/max instruction bounds."""
    monkeypatch.chdir(tmp_path)

    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()

    # Generate multiple injection points
    for _ in range(10):
        instr_count = campaign._select_injection_point()
        assert campaign.config['min_instructions'] <= instr_count <= campaign.config['max_instructions']


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_select_injection_point_deterministic_with_seed(
    mock_checkpoint, mock_gdb, mock_qemu,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """Same seed produces same injection point sequence."""
    monkeypatch.chdir(tmp_path)

    campaign1 = concrete_campaign_class(temp_config_file)
    campaign1.setup()
    points1 = [campaign1._select_injection_point() for _ in range(5)]

    campaign2 = concrete_campaign_class(temp_config_file)
    campaign2.setup()
    points2 = [campaign2._select_injection_point() for _ in range(5)]

    assert points1 == points2


@patch('fim.campaigns.base_campaign.time.sleep')
@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_execute_to_injection_point_timer_mode(
    mock_checkpoint, mock_gdb_class, mock_qemu_class, mock_sleep,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """Timer mode uses continue + sleep + interrupt instead of stepi loop."""
    monkeypatch.chdir(tmp_path)

    # Setup mocks
    mock_gdb = MagicMock()
    mock_gdb_class.return_value = mock_gdb
    mock_gdb.is_connected.return_value = True
    mock_gdb.interrupt_execution.return_value = {'reason': 'signal-received'}
    mock_gdb.get_pc.return_value = 0x80001234

    mock_qemu = MagicMock()
    mock_qemu_class.return_value = mock_qemu
    mock_qemu.get_exit_status.return_value = (False, None)  # Not exited

    # Create campaign with timer mode
    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()
    campaign.config = with_changes(campaign.config, injection_mode='timer')
    campaign.config = with_changes(campaign.config, timer_scale_factor=0.00001)

    # Execute to injection point with 5000 instructions
    campaign._execute_to_injection_point(5000)

    # Verify async continue was called once (not stepi loop)
    mock_gdb.continue_async.assert_called_once()

    # Verify sleep was called with correct duration (5000 * 0.00001 = 0.05s)
    mock_sleep.assert_called_once()
    sleep_duration = mock_sleep.call_args[0][0]
    assert abs(sleep_duration - 0.05) < 0.001  # Within 1ms tolerance

    # Verify interrupt was called
    mock_gdb.interrupt_execution.assert_called_once()

    # Verify stepi was NOT called
    mock_gdb.step_instruction.assert_not_called()


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_execute_to_injection_point_timer_mode_handles_early_exit(
    mock_checkpoint, mock_gdb_class, mock_qemu_class,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """Timer mode raises CampaignExecutionError when QEMU exits during continue."""
    monkeypatch.chdir(tmp_path)

    # Setup mocks
    mock_gdb = MagicMock()
    mock_gdb_class.return_value = mock_gdb
    mock_gdb.is_connected.return_value = True

    mock_qemu = MagicMock()
    mock_qemu_class.return_value = mock_qemu
    # QEMU exits during continue (before interrupt)
    mock_qemu.get_exit_status.return_value = (True, 0)

    # Create campaign with timer mode
    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()
    campaign.config = with_changes(campaign.config, injection_mode='timer')

    # Execute should raise error when QEMU exits early
    with pytest.raises(CampaignExecutionError) as exc_info:
        campaign._execute_to_injection_point(5000)

    assert "Program exited" in str(exc_info.value)
    assert "during timer continue" in str(exc_info.value)


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_execute_to_injection_point_stepi_mode_backward_compatible(
    mock_checkpoint, mock_gdb_class, mock_qemu_class,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """Stepi mode preserves old behavior when configured."""
    monkeypatch.chdir(tmp_path)

    # Setup mocks
    mock_gdb = MagicMock()
    mock_gdb_class.return_value = mock_gdb
    mock_gdb.is_connected.return_value = True
    mock_gdb.get_pc.return_value = 0x80001234

    mock_qemu = MagicMock()
    mock_qemu_class.return_value = mock_qemu
    mock_qemu.get_exit_status.return_value = (False, None)

    # Create campaign with stepi mode
    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()
    campaign.config = with_changes(campaign.config, injection_mode='stepi')

    # Execute to injection point with 10 instructions
    campaign._execute_to_injection_point(10)

    # Verify step_instruction was called 10 times (stepi loop)
    assert mock_gdb.step_instruction.call_count == 10

    # Verify continue_async and interrupt were NOT called
    mock_gdb.continue_async.assert_not_called()
    mock_gdb.interrupt_execution.assert_not_called()


@patch('fim.campaigns.base_campaign.time.sleep')
@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_injection_timing_is_reproducible_timer_mode(
    mock_checkpoint, mock_gdb_class, mock_qemu_class, mock_sleep,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """Same seed produces same timing in timer mode (via same instruction count)."""
    monkeypatch.chdir(tmp_path)

    # Setup mocks
    mock_gdb = MagicMock()
    mock_gdb_class.return_value = mock_gdb
    mock_gdb.is_connected.return_value = True
    mock_gdb.interrupt_execution.return_value = {'reason': 'signal-received'}
    mock_gdb.get_pc.return_value = 0x80001234  # Return valid integer for formatting

    mock_qemu = MagicMock()
    mock_qemu_class.return_value = mock_qemu
    mock_qemu.get_exit_status.return_value = (False, None)

    # Campaign 1: generate instruction counts and sleep times
    campaign1 = concrete_campaign_class(temp_config_file)
    campaign1.setup()
    campaign1.config = with_changes(campaign1.config, injection_mode='timer')
    campaign1.config = with_changes(campaign1.config, timer_scale_factor=0.00001)

    mock_sleep.reset_mock()
    points1 = []
    for _ in range(3):
        instr_count = campaign1._select_injection_point()
        points1.append(instr_count)
        campaign1._execute_to_injection_point(instr_count)

    sleep_times1 = [call[0][0] for call in mock_sleep.call_args_list]

    # Campaign 2: same seed, should produce identical sequence
    campaign2 = concrete_campaign_class(temp_config_file)
    campaign2.setup()
    campaign2.config = with_changes(campaign2.config, injection_mode='timer')
    campaign2.config = with_changes(campaign2.config, timer_scale_factor=0.00001)

    mock_sleep.reset_mock()
    points2 = []
    for _ in range(3):
        instr_count = campaign2._select_injection_point()
        points2.append(instr_count)
        campaign2._execute_to_injection_point(instr_count)

    sleep_times2 = [call[0][0] for call in mock_sleep.call_args_list]

    # Verify reproducibility
    assert points1 == points2
    assert sleep_times1 == sleep_times2


# ============================================================================
# Test InjectionResult
# ============================================================================

def test_injection_result_initialization():
    """InjectionResult initializes with correct fields."""
    result = InjectionResult(
        injection_id=1,
        instruction_count=1000,
        target_type="register",
        target_name="x10",
        original_value=0x1234,
        faulty_value=0x1235,
        bit_position=0,
    )

    assert result.injection_id == 1
    assert result.instruction_count == 1000
    assert result.target_type == "register"
    assert result.target_name == "x10"
    assert result.original_value == 0x1234
    assert result.faulty_value == 0x1235
    assert result.bit_position == 0
    assert result.outcome is None
    assert result.execution_time == 0.0
    assert result.error_message is None


def test_injection_result_to_dict():
    """InjectionResult converts to dictionary correctly."""
    result = InjectionResult(
        injection_id=1,
        instruction_count=1000,
        target_type="register",
        target_name="x10",
        original_value=0x1234,
        faulty_value=0x1235,
        bit_position=0,
    )
    result.outcome = "masked"
    result.execution_time = 1.234

    result_dict = result.to_dict()

    assert result_dict['injection_id'] == 1
    assert result_dict['instruction_count'] == 1000
    assert result_dict['target_type'] == "register"
    assert result_dict['target_name'] == "x10"
    assert result_dict['original_value'] == "0x1234"
    assert result_dict['faulty_value'] == "0x1235"
    assert result_dict['bit_position'] == 0
    assert result_dict['outcome'] == "masked"
    assert result_dict['execution_time'] == "1.234"


def test_injection_result_to_dict_includes_state_match_true():
    """InjectionResult.to_dict() includes state_match when True."""
    result = InjectionResult(
        injection_id=1,
        instruction_count=1000,
        target_type="register",
        target_name="x10",
        original_value=0x1234,
        faulty_value=0x1235,
        bit_position=0,
    )
    result.state_match = True
    result_dict = result.to_dict()

    assert 'state_match' in result_dict
    assert result_dict['state_match'] is True


def test_injection_result_to_dict_includes_state_match_false():
    """InjectionResult.to_dict() includes state_match when False."""
    result = InjectionResult(
        injection_id=1,
        instruction_count=1000,
        target_type="register",
        target_name="x10",
        original_value=0x1234,
        faulty_value=0x1235,
        bit_position=0,
    )
    result.state_match = False
    result_dict = result.to_dict()

    assert 'state_match' in result_dict
    assert result_dict['state_match'] is False


def test_injection_result_to_dict_includes_state_match_none():
    """InjectionResult.to_dict() includes state_match as empty string when None."""
    result = InjectionResult(
        injection_id=1,
        instruction_count=1000,
        target_type="register",
        target_name="x10",
        original_value=0x1234,
        faulty_value=0x1235,
        bit_position=0,
    )
    # state_match defaults to None
    assert result.state_match is None

    result_dict = result.to_dict()

    assert 'state_match' in result_dict
    assert result_dict['state_match'] == ''  # Empty string for CSV compatibility


# ============================================================================
# Test Context Manager
# ============================================================================

@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_context_manager_calls_setup_and_teardown(
    mock_checkpoint, mock_gdb, mock_qemu,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """Context manager calls setup on entry and teardown on exit."""
    monkeypatch.chdir(tmp_path)

    campaign = concrete_campaign_class(temp_config_file)

    # Mock instances
    mock_gdb_instance = Mock()
    mock_qemu_instance = Mock()

    with patch.object(campaign, 'setup') as mock_setup:
        with patch.object(campaign, 'teardown') as mock_teardown:
            campaign.gdb = mock_gdb_instance
            campaign.qemu = mock_qemu_instance

            with campaign:
                pass

            mock_setup.assert_called_once()
            mock_teardown.assert_called_once()


# ============================================================================
# Test Checkpoint Restoration with GDB Reconnection
# ============================================================================

@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_restore_checkpoint_reconnects_gdb(
    mock_checkpoint_cls, mock_gdb_cls, mock_qemu_cls,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """After checkpoint restore, GDB is disconnected without detach and reconnected."""
    monkeypatch.chdir(tmp_path)

    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()

    # Mock the checkpoint manager and GDB controller
    mock_checkpoint_mgr = Mock()
    mock_gdb = Mock()
    mock_gdb.get_pc.return_value = 0x80000000

    campaign.checkpoint_mgr = mock_checkpoint_mgr
    campaign.gdb = mock_gdb

    # Call _restore_checkpoint
    campaign._restore_checkpoint()

    # Verify checkpoint was restored
    mock_checkpoint_mgr.restore_checkpoint.assert_called_once_with("main")

    # Verify GDB was disconnected without detach and reconnected
    mock_gdb.disconnect_without_detach.assert_called_once()
    mock_gdb.connect.assert_called_once_with(elf_path=campaign.elf_path)


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_restore_checkpoint_verifies_gdb_state(
    mock_checkpoint_cls, mock_gdb_cls, mock_qemu_cls,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """After checkpoint restore and reconnect, PC is verified readable."""
    monkeypatch.chdir(tmp_path)

    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()

    # Mock the checkpoint manager and GDB controller
    mock_checkpoint_mgr = Mock()
    mock_gdb = Mock()
    mock_gdb.get_pc.return_value = 0x80001234

    campaign.checkpoint_mgr = mock_checkpoint_mgr
    campaign.gdb = mock_gdb

    # Call _restore_checkpoint
    campaign._restore_checkpoint()

    # Verify PC was read to verify GDB state
    mock_gdb.get_pc.assert_called_once()


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_restore_checkpoint_handles_missing_checkpoint(
    mock_checkpoint_cls, mock_gdb_cls, mock_qemu_cls,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """When checkpoint doesn't exist, GDB reconnect is skipped."""
    monkeypatch.chdir(tmp_path)

    from fim.core.checkpoint import CheckpointError

    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()

    # Mock the checkpoint manager to raise CheckpointError
    mock_checkpoint_mgr = Mock()
    mock_checkpoint_mgr.restore_checkpoint.side_effect = CheckpointError("not found")
    mock_gdb = Mock()

    campaign.checkpoint_mgr = mock_checkpoint_mgr
    campaign.gdb = mock_gdb

    # Call _restore_checkpoint - should not raise
    campaign._restore_checkpoint()

    # Verify GDB reconnect was NOT called (checkpoint restore failed)
    mock_gdb.reconnect.assert_not_called()


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_restore_checkpoint_raises_on_gdb_reconnect_failure(
    mock_checkpoint_cls, mock_gdb_cls, mock_qemu_cls,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """When GDB reconnect fails, CampaignExecutionError is raised."""
    monkeypatch.chdir(tmp_path)

    from fim.core.gdb_controller import GDBError

    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()

    # Mock the checkpoint manager (success) and GDB controller (reconnect fails)
    mock_checkpoint_mgr = Mock()
    mock_gdb = Mock()
    # Make connect() (which is called after disconnect_without_detach) raise error
    mock_gdb.connect.side_effect = GDBError("Connection refused")

    campaign.checkpoint_mgr = mock_checkpoint_mgr
    campaign.gdb = mock_gdb

    # Call _restore_checkpoint - should raise CampaignExecutionError
    with pytest.raises(CampaignExecutionError) as exc_info:
        campaign._restore_checkpoint()

    # The error occurs when trying to verify the checkpoint restore (read PC)
    # after reconnection, so it mentions "verify checkpoint restore"
    assert "checkpoint restore" in str(exc_info.value).lower()


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_restore_checkpoint_skipped_when_no_checkpoint_locations(
    mock_checkpoint_cls, mock_gdb_cls, mock_qemu_cls,
    tmp_path, temp_elf_file, concrete_campaign_class, monkeypatch
):
    """When checkpoint_locations is empty, nothing is restored."""
    monkeypatch.chdir(tmp_path)

    # Create config without checkpoint_locations
    config_content = """
benchmark: "test_benchmark"
injection_mode: "timer"  # unit test: no icount plugin, clock is not under test
seed: 42
num_injections: 10
target_types: ["register"]
target_registers: ["x10"]
fault_model: "single_bit_flip"
timeout: 10
qemu_path: "/usr/bin/qemu-system-riscv64"
gdb_path: "/usr/bin/gdb"
gdb_port: 1234
qmp_port: 4444
output_dir: "results"
"""
    config_file = tmp_path / "no_checkpoints.yaml"
    config_file.write_text(config_content)

    campaign = concrete_campaign_class(str(config_file))
    campaign.setup()

    # Mock the checkpoint manager and GDB controller
    mock_checkpoint_mgr = Mock()
    mock_gdb = Mock()

    campaign.checkpoint_mgr = mock_checkpoint_mgr
    campaign.gdb = mock_gdb

    # Call _restore_checkpoint
    campaign._restore_checkpoint()

    # Verify no checkpoint restore attempted
    mock_checkpoint_mgr.restore_checkpoint.assert_not_called()
    mock_gdb.reconnect.assert_not_called()


# ============================================================================
# Test Hybrid Execution Model
# ============================================================================

def _exit_status_after_a_paused_start(mock_qemu, final=(True, 0)):
    """A launched QEMU is paused (-S) and alive right after start(); it
    reports `final` once the injection has run."""
    state = {"just_started": False}

    def start():
        state["just_started"] = True

    def exit_status():
        if state["just_started"]:
            state["just_started"] = False
            return (False, None)
        return final

    mock_qemu.start.side_effect = start
    mock_qemu.get_exit_status.side_effect = exit_status


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_hybrid_model_starts_fresh_qemu_per_injection(
    mock_checkpoint_cls, mock_gdb_cls, mock_qemu_cls,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """Each injection starts a fresh QEMU instance."""
    monkeypatch.chdir(tmp_path)

    # Create campaign with 3 injections
    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()

    # Mock components
    mock_qemu = Mock()
    mock_qemu.is_running.return_value = False
    _exit_status_after_a_paused_start(mock_qemu)
    mock_qemu.get_uart_output.return_value = "test output"

    mock_gdb = Mock()
    mock_gdb.is_connected.return_value = False
    mock_gdb.continue_execution.return_value = "qemu-exited"
    mock_gdb.get_pc.return_value = 0x80000000

    mock_checkpoint_mgr = Mock()

    campaign.qemu = mock_qemu
    campaign.gdb = mock_gdb
    campaign.checkpoint_mgr = mock_checkpoint_mgr
    campaign.config = with_changes(campaign.config, num_injections=3)
    campaign.config = with_changes(campaign.config, checkpoint_locations=[])  # Skip checkpoint restore

    # Run campaign
    results = campaign.run()

    # Verify QEMU was started 3 times (once per injection)
    assert mock_qemu.start.call_count == 3

    # Verify GDB was connected 3 times
    assert mock_gdb.connect.call_count == 3

    # Verify 3 results
    assert len(results) == 3


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_hybrid_model_cleanup_after_each_injection(
    mock_checkpoint_cls, mock_gdb_cls, mock_qemu_cls,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """Cleanup is called after each injection."""
    monkeypatch.chdir(tmp_path)

    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()

    # Mock components
    mock_qemu = Mock()
    mock_qemu.is_running.side_effect = [False, True, False, True, False, True, False]
    _exit_status_after_a_paused_start(mock_qemu)
    mock_qemu.get_uart_output.return_value = "test output"

    mock_gdb = Mock()
    mock_gdb.is_connected.side_effect = [False, True, False, True, False, True, False]
    mock_gdb.continue_execution.return_value = "qemu-exited"
    mock_gdb.get_pc.return_value = 0x80000000

    campaign.qemu = mock_qemu
    campaign.gdb = mock_gdb
    campaign.config = with_changes(campaign.config, num_injections=3)
    campaign.config = with_changes(campaign.config, checkpoint_locations=[])

    # Run campaign
    campaign.run()

    # Verify the GDB session ended during each cleanup, without a detach
    # (a detach resumes the target)
    assert mock_gdb.disconnect_without_detach.call_count >= 3
    mock_gdb.disconnect.assert_not_called()


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_hybrid_model_continues_after_qemu_exit(
    mock_checkpoint_cls, mock_gdb_cls, mock_qemu_cls,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """Campaign continues after QEMU exits (fim_exit called)."""
    monkeypatch.chdir(tmp_path)

    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()

    # Mock components - simulate QEMU exiting via fim_exit after continue_execution
    mock_qemu = Mock()
    mock_qemu.is_running.return_value = False  # QEMU exits after fim_exit
    # Return (False, None) during stepi, (True, 0) after continue_execution
    mock_qemu.get_exit_status.side_effect = lambda: (False, None)
    mock_qemu.get_uart_output.return_value = "benchmark complete"

    mock_gdb = Mock()
    mock_gdb.is_connected.return_value = False  # GDB disconnected when QEMU exits
    # After continue_execution, QEMU exits
    def continue_side_effect(timeout=None, uart_patterns=None):
        mock_qemu.get_exit_status.side_effect = lambda: (True, 0)
        return "qemu-exited"
    mock_gdb.continue_execution.side_effect = continue_side_effect
    mock_gdb.get_pc.return_value = 0x80000000
    # Reset exit status after each QEMU start
    def start_side_effect():
        mock_qemu.get_exit_status.side_effect = lambda: (False, None)
    mock_qemu.start.side_effect = start_side_effect

    campaign.qemu = mock_qemu
    campaign.gdb = mock_gdb
    campaign.config = with_changes(campaign.config, num_injections=5)
    campaign.config = with_changes(campaign.config, checkpoint_locations=[])
    campaign.config = with_changes(campaign.config, injection_mode='stepi')  # Use stepi mode for this test (program exits early)

    # Run campaign
    results = campaign.run()

    # All 5 injections should complete successfully
    assert len(results) == 5

    # QEMU should be started 5 times (fresh instance per injection)
    assert mock_qemu.start.call_count == 5

    # All results should have captured exit code
    for result in results:
        assert result.exit_code == 0

@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_a_failed_gdb_connection_boots_the_injection_again(
    mock_checkpoint_cls, mock_gdb_cls, mock_qemu_cls,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """gdb failing to connect happens before anything is injected: the same
    injection gets a fresh QEMU instead of becoming an infrastructure failure."""
    monkeypatch.chdir(tmp_path)
    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()

    mock_qemu = Mock()
    mock_qemu.get_exit_status.side_effect = lambda: (False, None)
    mock_qemu.get_uart_output.return_value = "benchmark complete"
    def start_side_effect():
        mock_qemu.get_exit_status.side_effect = lambda: (False, None)
    mock_qemu.start.side_effect = start_side_effect
    mock_gdb = Mock()
    mock_gdb.is_connected.return_value = False
    mock_gdb.connect.side_effect = [Exception("Failed to connect to GDB server"), None, None]
    def continue_side_effect(timeout=None, uart_patterns=None):
        mock_qemu.get_exit_status.side_effect = lambda: (True, 0)
        return "qemu-exited"
    mock_gdb.continue_execution.side_effect = continue_side_effect
    mock_gdb.get_pc.return_value = 0x80000000

    campaign.qemu = mock_qemu
    campaign.gdb = mock_gdb
    campaign.config = with_changes(campaign.config, num_injections=2)
    campaign.config = with_changes(campaign.config, checkpoint_locations=[])
    campaign.config = with_changes(campaign.config, injection_mode='stepi')

    results = campaign.run()

    assert len(results) == 2
    assert all(not r.error_message for r in results)
    assert mock_qemu.start.call_count == 3      # one extra boot for injection 1



@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_hybrid_model_handles_injection_error(
    mock_checkpoint_cls, mock_gdb_cls, mock_qemu_cls,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """When an injection fails, cleanup still happens and next injection proceeds."""
    monkeypatch.chdir(tmp_path)

    # Create a campaign that fails on injection 2
    class FailingCampaign(concrete_campaign_class):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._injection_count = 0

        def inject_fault(self, target, fault_model, bit_position: Optional[int] = None):
            self._injection_count += 1
            if self._injection_count == 2:
                raise RuntimeError("Simulated fault injection failure")
            actual_bit = bit_position if bit_position is not None else 0
            return (0x1234, 0x1235, actual_bit)

    campaign = FailingCampaign(temp_config_file)
    campaign.setup()

    # Mock components
    mock_qemu = Mock()
    mock_qemu.is_running.return_value = False
    # Return (False, None) during stepi, (True, 0) after continue_execution
    mock_qemu.get_exit_status.side_effect = lambda: (False, None)
    mock_qemu.get_uart_output.return_value = "output"

    mock_gdb = Mock()
    mock_gdb.is_connected.return_value = False
    # After continue_execution, QEMU exits
    def continue_side_effect(timeout=None, uart_patterns=None):
        mock_qemu.get_exit_status.side_effect = lambda: (True, 0)
        return "qemu-exited"
    mock_gdb.continue_execution.side_effect = continue_side_effect
    mock_gdb.get_pc.return_value = 0x80000000
    # Reset exit status after each QEMU start
    def start_side_effect():
        mock_qemu.get_exit_status.side_effect = lambda: (False, None)
    mock_qemu.start.side_effect = start_side_effect

    campaign.qemu = mock_qemu
    campaign.gdb = mock_gdb
    campaign.config = with_changes(campaign.config, num_injections=3)
    campaign.config = with_changes(campaign.config, checkpoint_locations=[])
    campaign.config = with_changes(campaign.config, continue_on_error=True)
    campaign.config = with_changes(campaign.config, injection_mode='stepi')  # Use stepi mode for this test (program exits early)

    # Run campaign
    results = campaign.run()

    # All 3 injections should have results
    assert len(results) == 3

    # Injection 2 should be an error
    assert results[1].outcome == "error"
    assert "Simulated fault injection failure" in results[1].error_message

    # Injections 1 and 3 should succeed
    assert results[0].error_message is None or results[0].error_message == ''
    assert results[2].error_message is None or results[2].error_message == ''


# ===== Tests for ObservableState capture (task-039) =====


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_captures_observable_state_when_configured(
    mock_checkpoint_cls, mock_gdb_cls, mock_qemu_cls,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """Campaign captures ObservableState via UART polling when observable_outputs is configured."""
    monkeypatch.chdir(tmp_path)

    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()

    # Add observable_outputs and completion_patterns configuration
    campaign.config = with_changes(campaign.config, observable_outputs={
        'variables': [
            {'name': 'test_var', 'type': 'int'}
        ]
    })
    campaign.config = with_changes(campaign.config, completion_patterns=['VERIFICATION PASSED', 'MISMATCH'])

    # Mock components
    mock_qemu = Mock()
    mock_qemu.is_running.return_value = False
    # Return (False, None) during stepi, (True, 0) after continue_execution
    mock_qemu.get_exit_status.side_effect = lambda: (False, None)
    mock_qemu.get_uart_output.return_value = "VERIFICATION PASSED\n"

    mock_gdb = Mock()
    mock_gdb.is_connected.return_value = True  # Important: GDB still connected for capture
    # First continue_execution: UART pattern detected (CPU paused), second: program exits
    continue_call_count = [0]
    def continue_side_effect(timeout=None, uart_patterns=None):
        continue_call_count[0] += 1
        if continue_call_count[0] == 1:
            # First call: UART pattern detected (CPU paused for state capture)
            return "uart-pattern-detected"
        else:
            # Second call: program exits
            mock_qemu.get_exit_status.side_effect = lambda: (True, 0)
            return "qemu-exited"
    mock_gdb.continue_execution.side_effect = continue_side_effect
    mock_gdb.get_pc.return_value = 0x80000000
    # Reset exit status after each QEMU start
    def start_side_effect():
        mock_qemu.get_exit_status.side_effect = lambda: (False, None)
        continue_call_count[0] = 0
    mock_qemu.start.side_effect = start_side_effect

    # Mock ELF parser
    mock_elf = Mock()
    mock_elf.get_variable_info.return_value = {
        'address': 0x80001000,
        'size': 4,
        'type': 'int'
    }

    campaign.qemu = mock_qemu
    campaign.gdb = mock_gdb
    campaign.elf_parser = mock_elf
    campaign.config = with_changes(campaign.config, num_injections=1)
    campaign.config = with_changes(campaign.config, checkpoint_locations=[])

    # Mock ObservableState.capture to return a mock state
    # Patch at the location where it's imported (inside the method)
    with patch('fim.analysis.observable_state.ObservableState') as mock_obs_state_cls:
        mock_state = Mock()
        mock_state.variables = {'test_var': Mock()}
        mock_state.memory_regions = {}
        mock_obs_state_cls.capture.return_value = mock_state

        # Run campaign
        results = campaign.run()

        # Verify ObservableState.capture was called
        mock_obs_state_cls.capture.assert_called_once()
        call_kwargs = mock_obs_state_cls.capture.call_args.kwargs
        assert call_kwargs['gdb_controller'] == mock_gdb
        assert call_kwargs['elf_parser'] == mock_elf
        assert call_kwargs['variable_specs'] == campaign.config['observable_outputs']['variables']

        # Verify state capture breakpoint was attempted (fim_exit auto-resolution)
        # The code tries to set a breakpoint for state capture, then falls back to UART polling if it fails
        mock_gdb.set_breakpoint.assert_called_once_with('fim_exit')

        # Verify result has observed_state
        assert len(results) == 1
        assert results[0].observed_state is not None
        assert results[0].observed_state == mock_state


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_no_observable_state_without_config(
    mock_checkpoint_cls, mock_gdb_cls, mock_qemu_cls,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """Campaign doesn't capture ObservableState when not configured."""
    monkeypatch.chdir(tmp_path)

    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()

    # No observable_outputs configuration
    campaign.config = with_changes(campaign.config, drop=('observable_outputs',))

    # Mock components
    mock_qemu = Mock()
    mock_qemu.is_running.return_value = False
    # Return (False, None) during stepi, (True, 0) after continue_execution
    mock_qemu.get_exit_status.side_effect = lambda: (False, None)
    mock_qemu.get_uart_output.return_value = "output"

    mock_gdb = Mock()
    mock_gdb.is_connected.return_value = True
    def continue_side_effect(timeout=None, uart_patterns=None):
        mock_qemu.get_exit_status.side_effect = lambda: (True, 0)
        return "qemu-exited"
    mock_gdb.continue_execution.side_effect = continue_side_effect
    mock_gdb.get_pc.return_value = 0x80000000
    # Reset exit status after each QEMU start
    def start_side_effect():
        mock_qemu.get_exit_status.side_effect = lambda: (False, None)
    mock_qemu.start.side_effect = start_side_effect

    campaign.qemu = mock_qemu
    campaign.gdb = mock_gdb
    campaign.config = with_changes(campaign.config, num_injections=1)
    campaign.config = with_changes(campaign.config, checkpoint_locations=[])

    # Run campaign
    results = campaign.run()

    # Verify result has no observed_state
    assert len(results) == 1
    assert results[0].observed_state is None


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_observable_state_capture_handles_failures(
    mock_checkpoint_cls, mock_gdb_cls, mock_qemu_cls,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """Campaign handles ObservableState capture failures gracefully."""
    monkeypatch.chdir(tmp_path)

    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()

    # Add observable_outputs and completion_patterns configuration
    campaign.config = with_changes(campaign.config, observable_outputs={
        'variables': [{'name': 'test_var', 'type': 'int'}]
    })
    campaign.config = with_changes(campaign.config, completion_patterns=['VERIFICATION PASSED'])

    # Mock components
    mock_qemu = Mock()
    mock_qemu.is_running.return_value = False
    # Return (False, None) during stepi, (True, 0) after continue_execution
    mock_qemu.get_exit_status.side_effect = lambda: (False, None)
    mock_qemu.get_uart_output.return_value = "VERIFICATION PASSED\n"

    mock_gdb = Mock()
    mock_gdb.is_connected.return_value = True
    # First continue: UART pattern detected, second: program exits
    continue_call_count = [0]
    def continue_side_effect(timeout=None, uart_patterns=None):
        continue_call_count[0] += 1
        if continue_call_count[0] == 1:
            return "uart-pattern-detected"
        else:
            mock_qemu.get_exit_status.side_effect = lambda: (True, 0)
            return "qemu-exited"
    mock_gdb.continue_execution.side_effect = continue_side_effect
    mock_gdb.get_pc.return_value = 0x80000000
    # Reset exit status after each QEMU start
    def start_side_effect():
        mock_qemu.get_exit_status.side_effect = lambda: (False, None)
        continue_call_count[0] = 0
    mock_qemu.start.side_effect = start_side_effect

    campaign.qemu = mock_qemu
    campaign.gdb = mock_gdb
    campaign.elf_parser = Mock()
    campaign.config = with_changes(campaign.config, num_injections=1)
    campaign.config = with_changes(campaign.config, checkpoint_locations=[])

    # Mock ObservableState.capture to raise an error
    # Patch at the location where it's imported (inside the method)
    with patch('fim.analysis.observable_state.ObservableState') as mock_obs_state_cls:
        mock_obs_state_cls.capture.side_effect = Exception("Capture failed")

        # Run campaign - should not crash
        results = campaign.run()

        # Campaign should complete despite capture failure
        assert len(results) == 1
        # observed_state should be None due to failure
        assert results[0].observed_state is None


def test_writes_per_injection_files(temp_config_file, concrete_campaign_class, tmp_path, monkeypatch):
    """Test that InjectionFileWriter is integrated and writes files per injection."""
    from unittest.mock import Mock, patch, call
    from pathlib import Path

    # Create output directory
    output_dir = tmp_path / "results"
    output_dir.mkdir()

    # Patch config to use tmp_path
    config_data = {
        'benchmark': 'test',
        # unit test: no icount plugin, and the clock is not what is under test
        'injection_mode': 'timer',
        'seed': 42,
        'num_injections': 2,
        'target_types': ['register'],
        'target_registers': ['x10', 'x11'],
        'fault_model': 'single_bit_flip',
        'timeout': 10,
        # Explicit injection-window upper bound. There is no
        # magic-number fallback; without an
        # explicit max_instructions AND without a real golden trace,
        # _select_injection_point raises CampaignSetupError.
        'max_instructions': 10000,
        'gdb_port': 1234,
        'qmp_port': 4444,
        'output_dir': str(output_dir),
        'checkpoint_locations': ['main'],
        'results': {
            'save_per_injection': True,
            'save_uart_output': True,
            'save_register_dump': False,
            'save_observable_state': True
        }
    }

    # Write config
    import yaml
    with open(temp_config_file, 'w') as f:
        yaml.dump(config_data, f)

    # Mock ELF parser
    mock_elf_parser = Mock()
    monkeypatch.setattr('fim.campaigns.base_campaign.ELFParser', Mock(return_value=mock_elf_parser))

    # Create campaign
    campaign = concrete_campaign_class(temp_config_file)

    # Mock QEMU, GDB, CheckpointManager
    mock_qemu = Mock()
    mock_qemu.start = Mock()
    mock_qemu.stop = Mock()
    mock_qemu.is_running = Mock(return_value=False)
    mock_qemu.get_exit_status = Mock(return_value=(False, None))
    mock_qemu.get_output = Mock(return_value="test output")
    mock_qemu.get_uart_output = Mock(return_value="test output")

    mock_gdb = Mock()
    mock_gdb.connect = Mock()
    mock_gdb.disconnect = Mock()
    mock_gdb.is_connected = Mock(return_value=True)
    mock_gdb.get_pc = Mock(return_value=0x1000)
    mock_gdb.continue_execution = Mock(return_value={'reason': 'exited', 'exit-code': '0'})

    mock_checkpoint_mgr = Mock()
    mock_checkpoint_mgr.restore_checkpoint = Mock()

    # Initialize PRNG and fault model (normally done in setup())
    from fim.utils.prng import SeededPRNG
    from fim.core.fault_models import SingleBitFlip
    campaign.prng = SeededPRNG(seed=42)
    campaign.fault_model = SingleBitFlip(prng=campaign.prng)
    campaign.elf_path = "/tmp/test.elf"  # Set ELF path

    campaign.qemu = mock_qemu
    campaign.gdb = mock_gdb
    campaign.checkpoint_mgr = mock_checkpoint_mgr
    campaign.elf_parser = mock_elf_parser

    # Initialize InjectionFileWriter (normally done in setup())
    from fim.utils.injection_file_writer import InjectionFileWriter
    campaign.output_dir = str(output_dir / campaign.campaign_id)
    campaign.injection_file_writer = InjectionFileWriter(
        campaign.output_dir,
        config_data['results']
    )
    campaign._setup_complete = True

    # Mock _execute_with_timeout and _execute_to_injection_point
    from unittest.mock import patch
    with patch.object(campaign, '_execute_with_timeout', return_value=("test output", 0, False)), \
         patch.object(campaign, '_execute_to_injection_point'):
        # Mock InjectionFileWriter methods to verify they're called
        with patch.object(campaign, 'injection_file_writer') as mock_writer:
            # Run campaign (2 injections)
            results = campaign.run()

            # NOTE: write_fault verification removed in task-066.
            # write_fault() was removed because fault.json is write-only.
            # All fault data is in injections.csv.

            # Verify write_output was called for both injections
            assert mock_writer.write_output.call_count == 2
            for call_args in mock_writer.write_output.call_args_list:
                injection_id, uart_output = call_args[0]
                assert isinstance(uart_output, str)

            # Verify write_state was called (observable state capture)
            # Note: This depends on whether observable_outputs is configured
            # For this test, we're not capturing state, so call_count may be 0
            # But the method should exist and be callable
            assert hasattr(mock_writer, 'write_state')

            # Verify results
            assert len(results) == 2
            assert all(r.injection_id in [1, 2] for r in results)


def test_respects_save_config(temp_config_file, concrete_campaign_class, tmp_path, monkeypatch):
    """Test that InjectionFileWriter respects save configuration options."""
    from unittest.mock import Mock, patch

    # Create output directory
    output_dir = tmp_path / "results"
    output_dir.mkdir()

    # Config with save options disabled
    config_data = {
        'benchmark': 'test',
        # unit test: no icount plugin, and the clock is not what is under test
        'injection_mode': 'timer',
        'seed': 42,
        'num_injections': 1,
        'target_types': ['register'],
        'target_registers': ['x10'],
        'fault_model': 'single_bit_flip',
        'timeout': 10,
        # Explicit injection-window upper bound. There is no
        # magic-number fallback; without an
        # explicit max_instructions AND without a real golden trace,
        # _select_injection_point raises CampaignSetupError.
        'max_instructions': 10000,
        'gdb_port': 1234,
        'qmp_port': 4444,
        'output_dir': str(output_dir),
        'checkpoint_locations': ['main'],
        'results': {
            'save_per_injection': False,  # Disabled
            'save_uart_output': False,
            'save_register_dump': False,
            'save_observable_state': False
        }
    }

    import yaml
    with open(temp_config_file, 'w') as f:
        yaml.dump(config_data, f)

    # Mock ELF parser
    mock_elf_parser = Mock()
    monkeypatch.setattr('fim.campaigns.base_campaign.ELFParser', Mock(return_value=mock_elf_parser))

    # Create campaign
    campaign = concrete_campaign_class(temp_config_file)

    # Mock QEMU, GDB
    mock_qemu = Mock()
    mock_qemu.start = Mock()
    mock_qemu.stop = Mock()
    mock_qemu.is_running = Mock(return_value=False)
    mock_qemu.get_exit_status = Mock(return_value=(False, None))
    mock_qemu.get_output = Mock(return_value="test output")
    mock_qemu.get_uart_output = Mock(return_value="test output")

    mock_gdb = Mock()
    mock_gdb.connect = Mock()
    mock_gdb.disconnect = Mock()
    mock_gdb.is_connected = Mock(return_value=True)
    mock_gdb.get_pc = Mock(return_value=0x1000)
    mock_gdb.continue_execution = Mock(return_value={'reason': 'exited', 'exit-code': '0'})

    # Initialize PRNG and fault model (normally done in setup())
    from fim.utils.prng import SeededPRNG
    from fim.core.fault_models import SingleBitFlip
    campaign.prng = SeededPRNG(seed=42)
    campaign.fault_model = SingleBitFlip(prng=campaign.prng)
    campaign.elf_path = "/tmp/test.elf"  # Set ELF path

    campaign.qemu = mock_qemu
    campaign.gdb = mock_gdb
    campaign.checkpoint_mgr = Mock()
    campaign.elf_parser = mock_elf_parser

    # Initialize InjectionFileWriter (normally done in setup())
    from fim.utils.injection_file_writer import InjectionFileWriter
    campaign.output_dir = str(output_dir / campaign.campaign_id)
    # Create the directory
    Path(campaign.output_dir).mkdir(parents=True, exist_ok=True)
    campaign.injection_file_writer = InjectionFileWriter(
        campaign.output_dir,
        config_data['results']
    )
    campaign._setup_complete = True

    # Mock _execute_with_timeout and _execute_to_injection_point
    with patch.object(campaign, '_execute_with_timeout', return_value=("test output", 0, False)), \
         patch.object(campaign, '_execute_to_injection_point'):
        # Run campaign - with save_per_injection=False, no files should be written
        with patch.object(campaign, 'injection_file_writer') as mock_writer:
            # Configure write methods to return immediately (simulating save_per_injection=False)
            mock_writer.save_per_injection = False

            results = campaign.run()

            # Even though methods are called, they should return early when save_per_injection=False
            # The InjectionFileWriter itself handles this logic
            assert len(results) == 1


def test_handles_write_failure(temp_config_file, concrete_campaign_class, tmp_path, monkeypatch):
    """Test that write failures are handled gracefully without failing the campaign."""
    from unittest.mock import Mock, patch
    from fim.utils.injection_file_writer import InjectionFileWriterError

    # Create output directory
    output_dir = tmp_path / "results"
    output_dir.mkdir()

    config_data = {
        'benchmark': 'test',
        # unit test: no icount plugin, and the clock is not what is under test
        'injection_mode': 'timer',
        'seed': 42,
        'num_injections': 2,
        'target_types': ['register'],
        'target_registers': ['x10', 'x11'],
        'fault_model': 'single_bit_flip',
        'timeout': 10,
        # Explicit injection-window upper bound. There is no
        # magic-number fallback; without an
        # explicit max_instructions AND without a real golden trace,
        # _select_injection_point raises CampaignSetupError.
        'max_instructions': 10000,
        'gdb_port': 1234,
        'qmp_port': 4444,
        'output_dir': str(output_dir),
        'checkpoint_locations': ['main'],
        'results': {
            'save_per_injection': True,
            'save_uart_output': True,
            'save_register_dump': False,
            'save_observable_state': True
        }
    }

    import yaml
    with open(temp_config_file, 'w') as f:
        yaml.dump(config_data, f)

    # Mock ELF parser
    mock_elf_parser = Mock()
    monkeypatch.setattr('fim.campaigns.base_campaign.ELFParser', Mock(return_value=mock_elf_parser))

    # Create campaign
    campaign = concrete_campaign_class(temp_config_file)

    # Mock QEMU, GDB
    mock_qemu = Mock()
    mock_qemu.start = Mock()
    mock_qemu.stop = Mock()
    mock_qemu.is_running = Mock(return_value=False)
    mock_qemu.get_exit_status = Mock(return_value=(False, None))
    mock_qemu.get_output = Mock(return_value="test output")
    mock_qemu.get_uart_output = Mock(return_value="test output")

    mock_gdb = Mock()
    mock_gdb.connect = Mock()
    mock_gdb.disconnect = Mock()
    mock_gdb.is_connected = Mock(return_value=True)
    mock_gdb.get_pc = Mock(return_value=0x1000)
    mock_gdb.continue_execution = Mock(return_value={'reason': 'exited', 'exit-code': '0'})

    # Initialize PRNG and fault model (normally done in setup())
    from fim.utils.prng import SeededPRNG
    from fim.core.fault_models import SingleBitFlip
    campaign.prng = SeededPRNG(seed=42)
    campaign.fault_model = SingleBitFlip(prng=campaign.prng)
    campaign.elf_path = "/tmp/test.elf"  # Set ELF path

    campaign.qemu = mock_qemu
    campaign.gdb = mock_gdb
    campaign.checkpoint_mgr = Mock()
    campaign.elf_parser = mock_elf_parser

    # Initialize InjectionFileWriter (normally done in setup())
    from fim.utils.injection_file_writer import InjectionFileWriter
    campaign.output_dir = str(output_dir / campaign.campaign_id)
    campaign.injection_file_writer = InjectionFileWriter(
        campaign.output_dir,
        config_data['results']
    )
    campaign._setup_complete = True

    # Mock _execute_with_timeout and _execute_to_injection_point
    with patch.object(campaign, '_execute_with_timeout', return_value=("test output", 0, False)), \
         patch.object(campaign, '_execute_to_injection_point'):
        # Mock InjectionFileWriter to raise errors
        with patch.object(campaign, 'injection_file_writer') as mock_writer:
            # NOTE: write_fault mock removed in task-066
            mock_writer.write_output.side_effect = InjectionFileWriterError("Permission denied")
            mock_writer.write_state.side_effect = InjectionFileWriterError("IO error")

            # Campaign should continue despite write failures
            results = campaign.run()

            # Both injections should complete
            assert len(results) == 2

            # Write methods were called despite failures
            # NOTE: write_fault removed in task-066, only write_output remains
            assert mock_writer.write_output.call_count == 2


def test_select_injection_point_breakpoint_mode(temp_config_file, concrete_campaign_class, tmp_path, monkeypatch):
    """Test that _select_injection_point returns address in breakpoint mode."""
    from unittest.mock import Mock, MagicMock
    from fim.core.qemu_controller import QEMUController
    from fim.core.gdb_controller import GDBController
    from fim.core.checkpoint import CheckpointManager
    from fim.utils.config import load_config
    import yaml

    # Update config for breakpoint mode with window addresses
    config = load_config(temp_config_file).copy()
    config['injection_mode'] = 'breakpoint'
    config['state_capture_function'] = '*0x80000800'  # fim_exit address

    # Save updated config
    with open(temp_config_file, 'w') as f:
        yaml.dump(config, f)

    # Setup campaign with mocks
    campaign = concrete_campaign_class(temp_config_file)

    # Mock ELF parser to return fim_init/fim_exit addresses and .text
    # section. The injection window is [fim_init, fim_exit) (the code-
    # under-test), not [fim_init, .text end) - .text end is only the
    # fallback when fim_exit isn't instrumented (see base_campaign.py's
    # _select_injection_point). side_effect (not return_value) is
    # required here because the two symbols must resolve to DIFFERENT
    # addresses, or window_end <= window_start and the campaign raises
    # CampaignExecutionError.
    mock_elf_parser = MagicMock()

    def _symbol_address(name):
        return {'fim_init': 0x80000200, 'fim_exit': 0x80000900}[name]
    mock_elf_parser.get_symbol_address.side_effect = _symbol_address
    mock_elf_parser.get_section_info.return_value = (0x80000000, 0x1000)  # .text from 0x80000000, size 0x1000
    campaign.elf_parser = mock_elf_parser

    # Mock PRNG for reproducibility
    from fim.utils.prng import SeededPRNG
    campaign.prng = SeededPRNG(seed=42)

    # Select injection point
    address = campaign._select_injection_point()

    # Should return address between fim_init (0x80000200) and fim_exit (0x80000900)
    assert isinstance(address, int)
    assert 0x80000200 <= address <= 0x80000900
    # Should be 2-byte aligned (RISC-V compressed instructions)
    assert address % 2 == 0


def test_select_injection_address_validates_window(temp_config_file, concrete_campaign_class, tmp_path, monkeypatch):
    """Test that _select_injection_address validates injection window."""
    from unittest.mock import MagicMock
    from fim.campaigns.base_campaign import CampaignExecutionError

    # Setup campaign
    campaign = concrete_campaign_class(temp_config_file)

    # Mock config with invalid window (end <= start)
    campaign.config = with_changes(campaign.config, injection_mode='breakpoint')

    # Mock ELF parser to return fim_init AFTER .text section end (invalid)
    mock_elf_parser = MagicMock()
    mock_elf_parser.get_symbol_address.return_value = 0x80001200  # fim_init at 0x1200
    mock_elf_parser.get_section_info.return_value = (0x80000000, 0x1000)  # .text ends at 0x80001000
    campaign.elf_parser = mock_elf_parser

    from fim.utils.prng import SeededPRNG
    campaign.prng = SeededPRNG(seed=42)

    # Should raise error about invalid window
    with pytest.raises(CampaignExecutionError) as exc_info:
        campaign._select_injection_address()

    assert "Invalid injection window" in str(exc_info.value)


def test_execute_to_injection_point_breakpoint_mode(temp_config_file, concrete_campaign_class, tmp_path, monkeypatch):
    """Test breakpoint mode sets breakpoint, continues, and removes breakpoint."""
    from unittest.mock import Mock, MagicMock, call
    from fim.core.qemu_controller import QEMUController
    from fim.core.gdb_controller import GDBController

    # Setup campaign with breakpoint mode
    campaign = concrete_campaign_class(temp_config_file)
    campaign.config = with_changes(campaign.config, injection_mode='breakpoint')

    # Mock GDB controller
    mock_gdb = MagicMock(spec=GDBController)
    mock_gdb.set_breakpoint.return_value = 1  # Breakpoint number
    mock_gdb.continue_execution.return_value = "breakpoint-hit"
    mock_gdb.get_pc.return_value = 0x80000300
    mock_gdb.delete_breakpoint.return_value = None
    campaign.gdb = mock_gdb

    # Mock QEMU controller
    mock_qemu = MagicMock(spec=QEMUController)
    mock_qemu.get_exit_status.return_value = (False, None)
    campaign.qemu = mock_qemu

    # Execute to injection point at address 0x80000300
    target_address = 0x80000300
    campaign._execute_to_injection_point_breakpoint(target_address)

    # Verify breakpoint was set at correct address, with the ignore_count
    # (loop-iteration spread, hit_instance defaults to 0 = first hit
    # here) and hardware (checkpoint/config-driven, both false in this
    # unmocked scenario) kwargs the real call always passes - see
    # _execute_to_injection_point_breakpoint's own call site.
    mock_gdb.set_breakpoint.assert_called_once_with(
        "*0x80000300", ignore_count=0, hardware=False)

    # Verify continue was called
    mock_gdb.continue_execution.assert_called_once()

    # Verify breakpoint was removed
    mock_gdb.delete_breakpoint.assert_called_once_with(1)

    # Verify PC was read
    mock_gdb.get_pc.assert_called()


def test_execute_to_injection_point_breakpoint_mode_dead_code(temp_config_file, concrete_campaign_class, tmp_path, monkeypatch):
    """Test breakpoint mode raises error when program exits without hitting breakpoint (dead code)."""
    from unittest.mock import MagicMock
    from fim.core.gdb_controller import GDBController
    from fim.core.qemu_controller import QEMUController
    from fim.campaigns.base_campaign import CampaignExecutionError

    # Setup campaign with breakpoint mode
    campaign = concrete_campaign_class(temp_config_file)
    campaign.config = with_changes(campaign.config, injection_mode='breakpoint')

    # Mock GDB controller - program exits without hitting breakpoint
    mock_gdb = MagicMock(spec=GDBController)
    mock_gdb.set_breakpoint.return_value = 1  # Breakpoint number
    mock_gdb.continue_execution.return_value = "exited-normally"  # Program exited
    campaign.gdb = mock_gdb

    # Mock QEMU controller - reports program exited
    mock_qemu = MagicMock(spec=QEMUController)
    mock_qemu.get_exit_status.return_value = (True, 0)  # Exited with code 0
    campaign.qemu = mock_qemu

    # Should raise error about dead code path
    with pytest.raises(CampaignExecutionError) as exc_info:
        campaign._execute_to_injection_point_breakpoint(0x80000300)

    assert "without hitting breakpoint" in str(exc_info.value)
    assert "dead code path" in str(exc_info.value)

    # Verify breakpoint was cleaned up
    mock_gdb.delete_breakpoint.assert_called_with(1)


def test_execute_to_injection_point_breakpoint_mode_address_alignment(temp_config_file, concrete_campaign_class, tmp_path, monkeypatch):
    """Test that selected addresses are 2-byte aligned for RISC-V compressed instructions."""
    from unittest.mock import MagicMock
    from fim.utils.prng import SeededPRNG

    # Setup campaign with breakpoint mode
    campaign = concrete_campaign_class(temp_config_file)
    campaign.config = with_changes(campaign.config, injection_mode='breakpoint')

    # Mock ELF parser. side_effect (not return_value) is required so
    # fim_init and fim_exit resolve to DIFFERENT addresses - see the
    # matching comment in test_select_injection_point_breakpoint_mode
    # for why a single fixed return_value collapses the injection window.
    mock_elf_parser = MagicMock()

    def _symbol_address(name):
        return {'fim_init': 0x80000000, 'fim_exit': 0x80000FFE}[name]
    mock_elf_parser.get_symbol_address.side_effect = _symbol_address
    mock_elf_parser.get_section_info.return_value = (0x80000000, 0x0FFF)  # .text ends at 0x80000FFF
    campaign.elf_parser = mock_elf_parser

    # Mock PRNG with deterministic seed
    campaign.prng = SeededPRNG(seed=123)

    # Select multiple addresses and verify all are 2-byte aligned
    for _ in range(10):
        address = campaign._select_injection_address()
        assert address % 2 == 0, f"Address 0x{address:x} is not 2-byte aligned"
        assert 0x80000000 <= address <= 0x80000FFF


def test_select_injection_point_icount_mode(temp_config_file, concrete_campaign_class, tmp_path, monkeypatch):
    """Test that icount mode selects instruction count from [fim_init_icount, total_instructions]."""
    import json
    from fim.utils.prng import SeededPRNG

    # Create golden directory with trace.json
    benchmark = "test_benchmark"
    golden_dir = tmp_path / "golden" / benchmark
    golden_dir.mkdir(parents=True, exist_ok=True)

    trace_data = {
        "benchmark": benchmark,
        "total_instructions": 1000000,
        "fim_init_icount": 100000,
        "trace_entries": 100,
        "exit_code": 0
    }
    trace_file = golden_dir / "trace.json"
    trace_file.write_text(json.dumps(trace_data))

    # Mock os.path.isfile to find ELF
    def mock_isfile(path):
        if "test_benchmark.elf" in path:
            return True
        if "trace.json" in path:
            return True
        return False

    monkeypatch.setattr("os.path.isfile", mock_isfile)
    monkeypatch.setattr("os.path.abspath", lambda p: str(tmp_path / p))

    # Setup campaign with icount mode
    campaign = concrete_campaign_class(temp_config_file)
    campaign.config = with_changes(campaign.config, injection_mode='icount')
    campaign.config = with_changes(campaign.config, benchmark=benchmark)
    campaign.prng = SeededPRNG(seed=42)

    # Load instruction counts
    monkeypatch.chdir(tmp_path)
    campaign._load_instruction_counts()

    assert campaign.total_instructions == 1000000
    assert campaign.fim_init_icount == 100000

    # Select injection points and verify they're in valid range
    for _ in range(20):
        instr_count = campaign._select_injection_point()
        assert 100000 <= instr_count <= 1000000, \
            f"Instruction count {instr_count} outside valid range [100000, 1000000]"


def test_load_instruction_counts_fails_without_trace_json(temp_config_file, concrete_campaign_class, tmp_path, monkeypatch):
    """Test that icount mode raises error if trace.json is missing."""
    from fim.campaigns.base_campaign import CampaignSetupError

    # No golden directory created
    monkeypatch.chdir(tmp_path)

    campaign = concrete_campaign_class(temp_config_file)
    campaign.config = with_changes(campaign.config, injection_mode='icount')
    campaign.config = with_changes(campaign.config, benchmark='missing_benchmark')

    # Should raise error for icount mode without trace.json
    with pytest.raises(CampaignSetupError, match="Icount mode requires golden run data"):
        campaign._load_instruction_counts()


def test_load_instruction_counts_validates_zero_total(temp_config_file, concrete_campaign_class, tmp_path, monkeypatch):
    """Test that icount mode raises error if total_instructions is 0."""
    import json
    from fim.campaigns.base_campaign import CampaignSetupError

    benchmark = "test_benchmark"
    golden_dir = tmp_path / "golden" / benchmark
    golden_dir.mkdir(parents=True, exist_ok=True)

    # Invalid trace with total_instructions=0
    trace_data = {
        "benchmark": benchmark,
        "total_instructions": 0,
        "fim_init_icount": 0,
    }
    trace_file = golden_dir / "trace.json"
    trace_file.write_text(json.dumps(trace_data))

    monkeypatch.chdir(tmp_path)

    campaign = concrete_campaign_class(temp_config_file)
    campaign.config = with_changes(campaign.config, injection_mode='icount')
    campaign.config = with_changes(campaign.config, benchmark=benchmark)

    with pytest.raises(CampaignSetupError, match="non-zero total_instructions"):
        campaign._load_instruction_counts()


def test_execute_to_injection_point_dispatches_to_icount(temp_config_file, concrete_campaign_class, tmp_path, monkeypatch):
    """Test that _execute_to_injection_point dispatches to icount handler when mode is 'icount'."""
    from unittest.mock import MagicMock

    campaign = concrete_campaign_class(temp_config_file)
    campaign.config = with_changes(campaign.config, injection_mode='icount')
    campaign.config = with_changes(campaign.config, timeout=30)

    # Mock the icount execution method
    campaign._execute_to_injection_point_icount = MagicMock()

    # Call dispatcher
    target_instruction = 500000
    campaign._execute_to_injection_point(target_instruction)

    # Verify icount handler was called with correct argument
    campaign._execute_to_injection_point_icount.assert_called_once_with(target_instruction)


# ============================================================================
# Test Faultlist Generation (Task-068)
# ============================================================================

def test_generate_faultlist_creates_correct_number_of_entries(temp_config_file, concrete_campaign_class):
    """Test that faultlist generation creates the correct number of entries."""
    campaign = concrete_campaign_class(temp_config_file)

    # Minimal setup without full infrastructure
    from fim.utils.prng import SeededPRNG
    campaign.prng = SeededPRNG(seed=campaign.config['seed'])

    # Generate faultlist
    faultlist = campaign._generate_faultlist()

    # Verify correct number of entries
    assert len(faultlist) == 10  # num_injections from config

    # Verify all entries are FaultSpec instances
    for fault in faultlist:
        assert isinstance(fault, FaultSpec)

    # Verify indices are sequential
    for i, fault in enumerate(faultlist):
        assert fault.index == i


def test_generate_faultlist_contains_required_fields(temp_config_file, concrete_campaign_class):
    """Test that each faultlist entry contains all required fields."""
    from fim.utils.prng import SeededPRNG

    campaign = concrete_campaign_class(temp_config_file)
    campaign.prng = SeededPRNG(seed=campaign.config['seed'])

    faultlist = campaign._generate_faultlist()

    for fault in faultlist:
        # Verify all required fields present
        assert hasattr(fault, 'index')
        assert hasattr(fault, 'instruction_count')
        assert hasattr(fault, 'target_type')
        assert hasattr(fault, 'target_name')
        assert hasattr(fault, 'bit_position')

        # Verify types
        assert isinstance(fault.index, int)
        assert isinstance(fault.instruction_count, int)
        assert isinstance(fault.target_type, str)
        assert isinstance(fault.target_name, str)
        assert isinstance(fault.bit_position, int)

        # Verify reasonable ranges
        assert fault.index >= 0
        assert fault.instruction_count >= 0
        assert fault.target_type in ['register', 'memory']
        assert 0 <= fault.bit_position < 64  # bit_width from config


def test_generate_faultlist_is_deterministic_with_same_seed(temp_config_file, concrete_campaign_class):
    """Test that same seed produces identical faultlist."""
    from fim.utils.prng import SeededPRNG

    campaign1 = concrete_campaign_class(temp_config_file)
    campaign1.prng = SeededPRNG(seed=campaign1.config['seed'])
    faultlist1 = campaign1._generate_faultlist()

    campaign2 = concrete_campaign_class(temp_config_file)
    campaign2.prng = SeededPRNG(seed=campaign2.config['seed'])
    faultlist2 = campaign2._generate_faultlist()

    # Both campaigns use seed=42 from config, should produce identical faults
    assert len(faultlist1) == len(faultlist2)

    for f1, f2 in zip(faultlist1, faultlist2):
        assert f1.index == f2.index
        assert f1.instruction_count == f2.instruction_count
        assert f1.target_type == f2.target_type
        assert f1.target_name == f2.target_name
        assert f1.bit_position == f2.bit_position


def test_save_faultlist_creates_json_file(temp_config_file, concrete_campaign_class):
    """Test that faultlist is saved to JSON file correctly."""
    import json
    from fim.utils.prng import SeededPRNG

    campaign = concrete_campaign_class(temp_config_file)
    campaign.prng = SeededPRNG(seed=campaign.config['seed'])
    # Create output directory
    campaign._create_output_directory()

    faultlist = campaign._generate_faultlist()
    campaign._save_faultlist(faultlist)

    # Verify file exists
    faultlist_path = os.path.join(campaign.output_dir, "faultlist.json")
    assert os.path.exists(faultlist_path)

    # Verify JSON is valid and has correct structure
    with open(faultlist_path, 'r') as f:
        data = json.load(f)

    assert 'campaign_id' in data
    assert 'benchmark' in data
    assert 'seed' in data
    assert 'num_injections' in data
    assert 'generated_at' in data
    assert 'faults' in data

    assert data['benchmark'] == 'test_benchmark'
    assert data['seed'] == 42
    assert data['num_injections'] == 10
    assert len(data['faults']) == 10


def test_faultlist_json_is_human_readable(temp_config_file, concrete_campaign_class):
    """Test that faultlist.json is properly formatted and readable."""
    import json
    from fim.utils.prng import SeededPRNG

    campaign = concrete_campaign_class(temp_config_file)
    campaign.prng = SeededPRNG(seed=campaign.config['seed'])
    campaign._create_output_directory()

    faultlist = campaign._generate_faultlist()
    campaign._save_faultlist(faultlist)

    faultlist_path = os.path.join(campaign.output_dir, "faultlist.json")

    # Read raw file content
    with open(faultlist_path, 'r') as f:
        content = f.read()

    # Verify indentation (human-readable)
    assert '\n' in content  # Not minified
    assert '  ' in content or '\t' in content  # Has indentation

    # Verify can be parsed
    data = json.loads(content)
    assert isinstance(data, dict)


def test_faultlist_entries_have_correct_structure(temp_config_file, concrete_campaign_class):
    """Test that each fault entry in JSON has correct structure."""
    import json
    from fim.utils.prng import SeededPRNG

    campaign = concrete_campaign_class(temp_config_file)
    campaign.prng = SeededPRNG(seed=campaign.config['seed'])
    campaign._create_output_directory()

    faultlist = campaign._generate_faultlist()
    campaign._save_faultlist(faultlist)

    faultlist_path = os.path.join(campaign.output_dir, "faultlist.json")
    with open(faultlist_path, 'r') as f:
        data = json.load(f)

    for fault_entry in data['faults']:
        assert 'index' in fault_entry
        assert 'instruction_count' in fault_entry
        assert 'target_type' in fault_entry
        assert 'target_name' in fault_entry
        assert 'bit_position' in fault_entry


def test_run_campaign_uses_faultlist(temp_config_file, concrete_campaign_class):
    """Test that campaign run() generates and uses faultlist."""
    from fim.utils.prng import SeededPRNG
    from fim.core.fault_models import SingleBitFlip

    campaign = concrete_campaign_class(temp_config_file)

    # Minimal setup without full infrastructure
    campaign.prng = SeededPRNG(seed=campaign.config['seed'])
    campaign.fault_model = SingleBitFlip(prng=campaign.prng)
    campaign._create_output_directory()
    campaign._setup_complete = True  # Mark as setup

    # Mock the injection execution to avoid actual QEMU/GDB
    campaign._run_single_injection_from_spec = Mock(return_value=InjectionResult(
        injection_id=1,
        instruction_count=1000,
        target_type="register",
        target_name="x10",
        original_value=0,
        faulty_value=1,
        bit_position=0
    ))

    # Run campaign
    results = campaign.run()

    # Verify faultlist was generated
    assert len(campaign.faultlist) == 10

    # Verify _run_single_injection_from_spec was called for each fault
    assert campaign._run_single_injection_from_spec.call_count == 10

    # Verify results match faultlist
    assert len(results) == 10


def test_faultlist_saved_before_first_injection(temp_config_file, concrete_campaign_class):
    """Test that faultlist.json exists before executing first injection."""
    import json
    from fim.utils.prng import SeededPRNG
    from fim.core.fault_models import SingleBitFlip

    campaign = concrete_campaign_class(temp_config_file)

    # Minimal setup
    campaign.prng = SeededPRNG(seed=campaign.config['seed'])
    campaign.fault_model = SingleBitFlip(prng=campaign.prng)
    campaign._create_output_directory()
    campaign._setup_complete = True

    # Track whether faultlist exists when first injection starts
    faultlist_existed_at_first_injection = False
    faultlist_path = os.path.join(campaign.output_dir, "faultlist.json")

    def mock_injection(fault_spec):
        nonlocal faultlist_existed_at_first_injection
        # Check if faultlist.json exists on first call
        if fault_spec.index == 0:
            faultlist_existed_at_first_injection = os.path.exists(faultlist_path)
        return InjectionResult(
            injection_id=fault_spec.index + 1,
            instruction_count=fault_spec.instruction_count,
            target_type=fault_spec.target_type,
            target_name=fault_spec.target_name,
            original_value=0,
            faulty_value=1,
            bit_position=fault_spec.bit_position
        )

    campaign._run_single_injection_from_spec = mock_injection

    # Run campaign
    campaign.run()

    # Verify faultlist existed before first injection
    assert faultlist_existed_at_first_injection


# ============================================================================
# Test Campaign Reproducibility Guarantees
# ============================================================================

class TestCampaignReproducibility:
    """
    Verify that fault injection campaigns are fully reproducible given the same
    seed, and that different seeds produce genuinely different faultlists.

    Also documents a known gap: breakpoint-mode retry addresses are drawn from
    the live PRNG but are NOT recorded in the pre-generated faultlist.
    """

    @pytest.fixture
    def repro_config_file(self, tmp_path):
        """Minimal config suitable for reproducibility tests (no ELF/QEMU needed)."""
        config_content = """
benchmark: "test_benchmark"
injection_mode: "timer"  # unit test: no icount plugin, clock is not under test
seed: 42
num_injections: 10
target_types:
  - "register"
target_registers:
  - "x10"
  - "x11"
  - "x12"
fault_model: "single_bit_flip"
timeout: 10
bit_width: 64
checkpoint_locations:
  - "main"
min_instructions: 100
max_instructions: 10000
qemu_path: "/usr/bin/qemu-system-riscv64"
gdb_path: "/usr/bin/riscv64-unknown-linux-gnu-gdb"
gdb_port: 1234
qmp_port: 4444
output_dir: "results"
continue_on_error: true
"""
        config_file = tmp_path / "repro_config.yaml"
        config_file.write_text(config_content)
        return str(config_file)

    @pytest.fixture
    def alt_seed_config_file(self, tmp_path):
        """Same config as repro_config_file but with seed=43."""
        config_content = """
benchmark: "test_benchmark"
injection_mode: "timer"  # unit test: no icount plugin, clock is not under test
seed: 43
num_injections: 10
target_types:
  - "register"
target_registers:
  - "x10"
  - "x11"
  - "x12"
fault_model: "single_bit_flip"
timeout: 10
bit_width: 64
checkpoint_locations:
  - "main"
min_instructions: 100
max_instructions: 10000
qemu_path: "/usr/bin/qemu-system-riscv64"
gdb_path: "/usr/bin/riscv64-unknown-linux-gnu-gdb"
gdb_port: 1234
qmp_port: 4444
output_dir: "results"
continue_on_error: true
"""
        config_file = tmp_path / "alt_seed_config.yaml"
        config_file.write_text(config_content)
        return str(config_file)

    @pytest.fixture
    def campaign_class(self):
        """Concrete campaign class that needs no QEMU/GDB for faultlist tests."""
        from fim.campaigns.base_campaign import BaseCampaign
        from fim.core.fault_models import FaultModel

        class MinimalCampaign(BaseCampaign):
            def inject_fault(self, target, fault_model, bit_position=None):
                actual_bit = bit_position if bit_position is not None else 0
                return (0x1234, 0x1235, actual_bit)

            def _select_injection_target(self):
                # Cycle through registered target_registers using PRNG
                registers = self.config.get('target_registers', ['x10'])
                chosen = self.prng.choice(registers)
                return ("register", chosen)

        return MinimalCampaign

    def _make_campaign_with_prng(self, campaign_class, config_file, seed):
        """
        Instantiate a campaign and wire up a fresh SeededPRNG directly,
        bypassing setup() so no ELF / QEMU / GDB is needed.
        """
        from fim.utils.prng import SeededPRNG

        campaign = campaign_class(config_file)
        campaign.prng = SeededPRNG(seed=seed)
        return campaign

    # ------------------------------------------------------------------
    # Test 1: Same seed → identical faultlist
    # ------------------------------------------------------------------

    def test_same_seed_produces_identical_faultlist(
        self, repro_config_file, campaign_class
    ):
        """Two campaigns with the same config and seed must produce identical faultlists."""
        campaign1 = self._make_campaign_with_prng(campaign_class, repro_config_file, seed=42)
        campaign2 = self._make_campaign_with_prng(campaign_class, repro_config_file, seed=42)

        faultlist1 = campaign1._generate_faultlist()
        faultlist2 = campaign2._generate_faultlist()

        assert len(faultlist1) == len(faultlist2), (
            "Faultlists have different lengths despite same seed"
        )

        for idx, (f1, f2) in enumerate(zip(faultlist1, faultlist2)):
            assert f1.instruction_count == f2.instruction_count, (
                f"Fault {idx}: instruction_count mismatch "
                f"({f1.instruction_count} != {f2.instruction_count})"
            )
            assert f1.target_name == f2.target_name, (
                f"Fault {idx}: target_name mismatch "
                f"({f1.target_name!r} != {f2.target_name!r})"
            )
            assert f1.bit_position == f2.bit_position, (
                f"Fault {idx}: bit_position mismatch "
                f"({f1.bit_position} != {f2.bit_position})"
            )
            assert f1.index == f2.index, (
                f"Fault {idx}: index mismatch ({f1.index} != {f2.index})"
            )

    # ------------------------------------------------------------------
    # Test 2: Different seeds → different faultlists
    # ------------------------------------------------------------------

    def test_different_seeds_produce_different_faultlists(
        self, repro_config_file, alt_seed_config_file, campaign_class
    ):
        """Seeds 42 and 43 must produce at least one differing FaultSpec."""
        campaign42 = self._make_campaign_with_prng(campaign_class, repro_config_file, seed=42)
        campaign43 = self._make_campaign_with_prng(campaign_class, alt_seed_config_file, seed=43)

        faultlist42 = campaign42._generate_faultlist()
        faultlist43 = campaign43._generate_faultlist()

        # Collect all per-field differences (not just length)
        differences = []
        for f1, f2 in zip(faultlist42, faultlist43):
            if (
                f1.instruction_count != f2.instruction_count
                or f1.target_name != f2.target_name
                or f1.bit_position != f2.bit_position
            ):
                differences.append((f1, f2))

        assert len(differences) > 0, (
            "Seeds 42 and 43 produced identical faultlists - "
            "PRNG seeding may be broken"
        )

    # ------------------------------------------------------------------
    # Test 3: Faultlist JSON contains seed in metadata
    # ------------------------------------------------------------------

    def test_saved_faultlist_contains_seed_in_metadata(
        self, repro_config_file, campaign_class, tmp_path
    ):
        """After _save_faultlist(), the JSON on disk must contain the seed value."""
        import json

        campaign = self._make_campaign_with_prng(campaign_class, repro_config_file, seed=42)

        # _save_faultlist needs output_dir to exist
        campaign._create_output_directory()

        faultlist = campaign._generate_faultlist()
        campaign._save_faultlist(faultlist)

        faultlist_path = os.path.join(campaign.output_dir, "faultlist.json")
        assert os.path.exists(faultlist_path), (
            f"faultlist.json was not created at {faultlist_path}"
        )

        with open(faultlist_path, "r") as fh:
            data = json.load(fh)

        assert "seed" in data, "faultlist.json metadata is missing the 'seed' key"
        assert data["seed"] == 42, (
            f"Expected seed=42 in faultlist.json metadata, got {data['seed']!r}"
        )

    # ------------------------------------------------------------------
    # Test 4: Breakpoint retry PRNG divergence (documents a known gap)
    # ------------------------------------------------------------------

    def test_breakpoint_retry_address_not_in_faultlist(
        self, repro_config_file, campaign_class
    ):
        """
        Mock a breakpoint-mode campaign, force first address to be 'dead code'
        (breakpoint never fires), verify PRNG advances on retry, and confirm
        the retried address is NOT in the pre-generated faultlist.

        KNOWN GAP (documented, not xfail because assertion passes):
        When a breakpoint-mode injection retries due to dead code, the runtime
        calls _select_injection_address() again, drawing a fresh address from the
        live PRNG. That retried address is NOT recorded in the pre-generated
        faultlist - the faultlist only contains the address chosen before the
        retry. This means faultlist.json is an incomplete audit trail for
        campaigns that hit dead-code retries.
        """
        from unittest.mock import MagicMock
        from fim.utils.prng import SeededPRNG

        campaign = self._make_campaign_with_prng(campaign_class, repro_config_file, seed=42)
        campaign.config = with_changes(campaign.config, injection_mode='breakpoint')

        # Mock ELF parser so _select_injection_address() can run.
        # side_effect (not return_value) is required so fim_init and
        # fim_exit resolve to DIFFERENT addresses - see the matching
        # comment in test_select_injection_point_breakpoint_mode for why
        # a single fixed return_value collapses the injection window to
        # zero length. fim_exit is set near .text's end (not at it) to
        # keep the window wide, since this test draws 10 faultlist
        # addresses plus a retry draw and needs real spread between them.
        mock_elf = MagicMock()

        def _symbol_address(name):
            return {'fim_init': 0x80000200, 'fim_exit': 0x80001ffe}[name]
        mock_elf.get_symbol_address.side_effect = _symbol_address
        mock_elf.get_section_info.return_value = (0x80000000, 0x2000)  # .text end = 0x80002000
        campaign.elf_parser = mock_elf

        # Pre-generate the faultlist (this consumes N draws from PRNG)
        faultlist = campaign._generate_faultlist()
        faultlist_addresses = {f.instruction_count for f in faultlist}

        # Snapshot PRNG state after faultlist generation
        prng_state_before_retry = campaign.prng.get_state()

        # Simulate what the runtime does on a dead-code retry:
        # _select_injection_address() is called AGAIN, advancing the PRNG
        retry_address = campaign._select_injection_address()

        # Confirm the PRNG state actually advanced
        prng_state_after_retry = campaign.prng.get_state()
        assert prng_state_before_retry != prng_state_after_retry, (
            "PRNG state did not advance after retry draw - "
            "retry did not consume a PRNG value"
        )

        # The retried address should NOT appear in the pre-generated faultlist
        # (the faultlist was frozen before the retry happened)
        # This assertion is the one that documents the gap: it will PASS only if
        # the retry address happens to not collide, but more importantly the
        # faultlist was generated before this draw, so it cannot contain this
        # particular runtime retry address.
        assert retry_address not in faultlist_addresses, (
            f"Retry address 0x{retry_address:x} appears in the pre-generated "
            f"faultlist - the faultlist should NOT include runtime retry draws"
        )


# ─────────────────────────────────────────────────────────────────────────────
# gem5 dispatch wiring (offline shape-checks)
#
# These tests prove the *shape* of the gem5 dispatch - that the campaign
# layer drives gem5 through the abstract `SimulatorController` interface
# instead of instantiating `Gem5Controller` directly. Live behaviour is
# verified by the live-simulator tests.
#
# Rationale: `base_campaign.py` keeps one dispatch path for QEMU and gem5;
# the gem5 path stays on the abstract interface so the live tests can
# drive it the same way.
# ─────────────────────────────────────────────────────────────────────────────


class _FakeInjectionRun:
    """Stand-in for fim.core.simulator_controller.InjectionRun."""

    def __init__(self, output='', exit_code=0, execution_time=0.05,
                 timed_out=False, error_message=None, crashed=False,
                 observed_state=None):
        self.output = output
        self.exit_code = exit_code
        self.execution_time = execution_time
        self.timed_out = timed_out
        self.error_message = error_message
        self.crashed = crashed
        self.observed_state = observed_state


def _gem5_run_gem5_campaign_source():
    """Source of _run_gem5_campaign - used by the dispatch static check."""
    import inspect
    from fim.campaigns.base_campaign import BaseCampaign
    return inspect.getsource(BaseCampaign._run_gem5_campaign)


def test_gem5_dispatches_through_controller_interface():
    """
    `_run_gem5_campaign` does NOT instantiate Gem5Controller
    directly. It calls through `self._sim_controller` (the abstract
    interface).
    """
    src = _gem5_run_gem5_campaign_source()

    forbidden = ('Gem5Controller(', 'Gem5SimulatorController(')
    for name in forbidden:
        assert name not in src, (
            f"_run_gem5_campaign must not instantiate {name}; it must "
            f"delegate to self._sim_controller (the abstract interface). "
            f"Found {name} in the function body - dispatch bifurcation."
        )

    # Conversely: it MUST go through the abstract interface.
    assert 'self._sim_controller' in src or 'sim = self._sim_controller' in src, (
        "_run_gem5_campaign must use self._sim_controller to dispatch. "
        "If you renamed the attribute, update this assertion."
    )


def test_observable_vars_via_abstract_api():
    """
    Observable-vars staging happens through abstract `inject_*_fault`
    + `continue_and_wait` calls, not via a Gem5-specific side channel attached
    to the controller instance directly.
    """
    src = _gem5_run_gem5_campaign_source()

    # The legitimate API surface uses these abstract methods.
    must_call = ('inject_register_fault', 'inject_memory_fault',
                 'inject_cache_fault', 'continue_and_wait')
    for method in must_call:
        assert method in src, (
            f"_run_gem5_campaign must call sim.{method}(...) "
            f"(part of the abstract SimulatorController API). "
            f"Missing - dispatch path is leaking Gem5-specific calls."
        )

    # And it must NOT reach into gem5-internal attributes by name.
    forbidden_attrs = ('sim._gem5_subprocess', 'sim._observable_extra_args',
                       'sim.gem5_binary')
    for attr in forbidden_attrs:
        assert attr not in src, (
            f"_run_gem5_campaign accesses {attr} directly - that's a "
            f"Gem5-only attribute. Promote to the abstract interface or "
            f"pass through inject_*_fault config."
        )


def test_mock_dispatch_shape_parity(tmp_path, monkeypatch):
    """
    With a mock sim controller, the dispatch shape is identical
    to a QEMU-mocked dispatch. We don't compare values; we compare the
    *sequence* of abstract calls (`inject_*_fault`, `continue_and_wait`).
    """
    # Build a tiny campaign config that requests register injection on
    # fibonacci with gem5 backend.
    import fim.campaigns.base_campaign as base_campaign_mod
    from fim.campaigns.base_campaign import BaseCampaign, FaultSpec

    cfg = {
        'benchmark': 'fibonacci',
        'arch': 'riscv64',
        'simulator_backend': 'gem5',
        'fault_target': 'register',
        'fault_model': 'bit_flip',
        'target_types': ['register'],
        'target_registers': ['x10'],
        'num_injections': 3,
        'seed': 42,
        'timeout': 60,
        'output_dir': str(tmp_path),
        'elf_path': str(tmp_path / 'fake.elf'),
        'injection_mode': 'timer',
        'gdb_port': 1234,
        'qmp_port': 1235,
    }

    # Mock the sim controller with a call-recording Mock that returns a
    # successful _FakeInjectionRun. We don't go through setup() - we
    # synthesize the state _run_gem5_campaign expects.
    sim = Mock()
    sim.inject_register_fault = Mock(return_value=None)
    sim.inject_memory_fault = Mock(return_value=None)
    sim.inject_cache_fault = Mock(return_value=None)
    sim.continue_and_wait = Mock(return_value=_FakeInjectionRun(output='hello\n'))

    # Fake faultlist with 3 register-target specs. FaultSpec's __init__
    # only takes the spec parameters; original/faulty values are runtime.
    faultlist = [
        FaultSpec(
            index=i,
            instruction_count=100 + i*50,
            target_type='register',
            target_name='x10',
            bit_position=0,
        ) for i in range(3)
    ]
    # Mimic runtime: the gem5 loop reads .original_value and .faulty_value
    # via getattr() with a 0 default. Patch them in for the test.
    for f in faultlist:
        f.original_value = 0
        f.faulty_value = 0xdead

    # Synthesize a campaign instance bypassing __init__'s heavyweight setup
    # so we can drive _run_gem5_campaign directly. We use a concrete
    # subclass (RegisterCampaign) since BaseCampaign is abstract.
    from fim.campaigns.register_campaign import RegisterCampaign
    campaign = RegisterCampaign.__new__(RegisterCampaign)
    campaign.config = cfg
    campaign._sim_controller = sim
    campaign.faultlist = faultlist
    campaign.logger = MagicMock()
    campaign.output_dir = str(tmp_path)
    campaign._golden_observable_state = None
    # Some downstream paths poke at these - give them benign defaults.
    campaign.golden_uart_output = None
    campaign._setup_complete = True
    campaign.results = []

    # Patch the m5out-reading producer + endurance override so they don't
    # try to read files that don't exist in this synthetic env.
    monkeypatch.setattr(
        'fim.core.gem5_producers.populate_result_from_m5out',
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        'fim.analysis.classifier.override_outcome_for_endurance',
        lambda *a, **kw: None,
    )

    results = campaign._run_gem5_campaign()

    # Shape parity asserts:
    #   - one InjectionResult per faultspec
    #   - dispatch called inject_register_fault 3× and continue_and_wait 3×
    #   - dispatch did NOT call inject_memory_fault or inject_cache_fault
    assert len(results) == 3, "one InjectionResult per faultspec"
    assert sim.inject_register_fault.call_count == 3
    assert sim.inject_memory_fault.call_count == 0
    assert sim.inject_cache_fault.call_count == 0
    assert sim.continue_and_wait.call_count == 3

    # Every result must carry the abstract-interface bookkeeping fields.
    for r in results:
        assert hasattr(r, 'injection_id')
        assert hasattr(r, 'target_type')
        assert hasattr(r, 'instruction_count')
        assert hasattr(r, 'execution_time')


def test_memory_dispatch_hands_over_the_campaign_word(tmp_path, monkeypatch):
    """The controller writes the word the faultlist drew bits in
    (memory_access_size), not a fixed 8 bytes: on a 32-bit board an 8-byte
    write also rewrote the next word, and past the end of a variable its
    neighbour."""
    from fim.campaigns.base_campaign import FaultSpec
    from fim.campaigns.memory_campaign import MemoryCampaign

    sim = Mock()
    sim.inject_memory_fault = Mock(return_value=None)
    sim.continue_and_wait = Mock(return_value=_FakeInjectionRun(output='hello\n'))
    spec = FaultSpec(index=0, instruction_count=100, target_type='memory',
                     target_name='0x3fc8ce30', bit_position=27)
    spec.original_value, spec.faulty_value = 0, 0

    campaign = MemoryCampaign.__new__(MemoryCampaign)
    campaign.config = {
        'benchmark': 'c3_bench', 'arch': 'riscv32', 'simulator_backend': 'hardware',
        'fault_target': 'memory', 'fault_model': 'single_bit_flip',
        'target_types': ['memory'], 'memory_access_size': 4, 'num_injections': 1,
        'seed': 42, 'timeout': 60, 'output_dir': str(tmp_path),
        'elf_path': str(tmp_path / 'fake.elf'), 'injection_mode': 'timer',
    }
    campaign._sim_controller = sim
    campaign.faultlist = [spec]
    campaign.logger = MagicMock()
    campaign.output_dir = str(tmp_path)
    campaign._golden_observable_state = None
    campaign.golden_uart_output = None
    campaign._setup_complete = True
    campaign.results = []
    monkeypatch.setattr('fim.core.gem5_producers.populate_result_from_m5out',
                        lambda *a, **kw: None)
    monkeypatch.setattr('fim.analysis.classifier.override_outcome_for_endurance',
                        lambda *a, **kw: None)

    campaign._run_gem5_campaign()

    args, kwargs = sim.inject_memory_fault.call_args
    assert args[:2] == (0x3fc8ce30, 1 << 27)
    assert kwargs['size'] == 4


class TestAutoTimeoutResolution:
    """timeout='auto' resolves to timeout_factor * golden_execution_time."""

    def _campaign(self, temp_config_file, concrete_campaign_class, tmp_path,
                  monkeypatch, timeout, factor=None):
        monkeypatch.chdir(tmp_path)
        c = concrete_campaign_class(temp_config_file)
        c.config = with_changes(c.config, timeout=timeout)
        if factor is not None:
            c.config = with_changes(c.config, timeout_factor=factor)
        return c

    def test_auto_derives_from_golden(self, temp_config_file, concrete_campaign_class,
                                      tmp_path, monkeypatch):
        c = self._campaign(temp_config_file, concrete_campaign_class, tmp_path,
                           monkeypatch, "auto")
        c.golden_execution_time = 40.0
        c._resolve_auto_timeout()
        # 1.5 * 40 = 60, well above the 30s floor
        assert c._timeout_s() == 60.0

    def test_auto_honors_custom_factor(self, temp_config_file, concrete_campaign_class,
                                       tmp_path, monkeypatch):
        c = self._campaign(temp_config_file, concrete_campaign_class, tmp_path,
                           monkeypatch, "auto", factor=2.0)
        c.golden_execution_time = 40.0
        c._resolve_auto_timeout()
        assert c._timeout_s() == 80.0

    def test_auto_applies_floor_for_fast_golden(self, temp_config_file,
                                                concrete_campaign_class, tmp_path,
                                                monkeypatch):
        c = self._campaign(temp_config_file, concrete_campaign_class, tmp_path,
                           monkeypatch, "auto")
        c.golden_execution_time = 2.0  # 1.5 * 2 = 3s, below 30s floor
        c._resolve_auto_timeout()
        assert c._timeout_s() == 30.0

    def test_auto_falls_back_to_floor_without_golden(self, temp_config_file,
                                                     concrete_campaign_class, tmp_path,
                                                     monkeypatch):
        c = self._campaign(temp_config_file, concrete_campaign_class, tmp_path,
                           monkeypatch, "auto")
        c.golden_execution_time = None  # older trace.json / gem5 producer gap
        c._resolve_auto_timeout()
        assert c._timeout_s() == 30.0

    def test_explicit_numeric_timeout_untouched(self, temp_config_file,
                                                concrete_campaign_class, tmp_path,
                                                monkeypatch):
        c = self._campaign(temp_config_file, concrete_campaign_class, tmp_path,
                           monkeypatch, 120)
        c.golden_execution_time = 5.0  # would derive 30 if auto - must NOT
        c._resolve_auto_timeout()
        assert c._timeout_s() == 120

    def test_auto_result_is_numeric_not_string(self, temp_config_file,
                                               concrete_campaign_class, tmp_path,
                                               monkeypatch):
        c = self._campaign(temp_config_file, concrete_campaign_class, tmp_path,
                           monkeypatch, "auto")
        c.golden_execution_time = 50.0
        c._resolve_auto_timeout()
        assert isinstance(c._timeout_s(), (int, float))


# ============================================================================
# QEMU-start retry: port-allocation TOCTOU race mitigation (Option A)
# ============================================================================

@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_qemu_start_retries_and_rerolls_ports_on_launch_failure(
    mock_checkpoint, mock_gdb, mock_qemu,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """A transient QEMU launch failure must be retried with FRESH ports, not
    the same collided port, and must not surface as an error once a retry
    succeeds. Guards the port-allocation TOCTOU mitigation."""
    monkeypatch.chdir(tmp_path)
    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()

    # start() fails twice (simulating lost port races) then succeeds.
    calls = {"n": 0}
    def flaky_start():
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError(
                "QEMU process exited immediately with code 1\n"
                "stdout: b''\nstderr: b''"
            )
    # Record the ports handed to QEMU on each attempt, then fail/succeed.
    seen_ports = []
    def start_side_effect():
        seen_ports.append((campaign.qemu.gdb_port, campaign.qemu.qmp_port))
        flaky_start()
    campaign.qemu.start.side_effect = start_side_effect
    campaign.qemu.get_exit_status.return_value = (False, None)
    campaign._prepare_serial_feeder = Mock()

    # Non-icount path so we skip plugin/trigger setup; just exercise the loop.
    campaign.config = with_changes(campaign.config, injection_mode="timer")
    campaign._start_qemu_for_injection(injection_id=1)

    assert calls["n"] == 3, "should retry until start() succeeds"
    # Ports must differ across attempts (reroll), not reuse a collided port.
    assert len(set(seen_ports)) == len(seen_ports), (
        f"ports were not rerolled across attempts: {seen_ports}"
    )


@patch('fim.campaigns.base_campaign.QEMUController')
@patch('fim.campaigns.base_campaign.GDBController')
@patch('fim.campaigns.base_campaign.CheckpointManager')
def test_qemu_start_exhaustion_raises_infrastructure_marked_error(
    mock_checkpoint, mock_gdb, mock_qemu,
    temp_config_file, temp_elf_file, concrete_campaign_class, tmp_path, monkeypatch
):
    """When every start attempt fails, the raised error must carry the
    'infrastructure failure' marker so the classifier routes it to
    INFRASTRUCTURE_FAILURE (excluded from crash/SDC denominators), NOT crash."""
    monkeypatch.chdir(tmp_path)
    campaign = concrete_campaign_class(temp_config_file)
    campaign.setup()

    campaign.qemu.start.side_effect = RuntimeError(
        "QEMU process exited immediately with code 1"
    )
    campaign._prepare_serial_feeder = Mock()
    campaign.config = with_changes(campaign.config, injection_mode="timer")

    with pytest.raises(CampaignExecutionError) as exc:
        campaign._start_qemu_for_injection(injection_id=1)
    assert "infrastructure failure" in str(exc.value).lower()


if __name__ == '__main__':
    pytest.main([__file__, '-v'])


@pytest.mark.parametrize("num_vcpus,refused", [(2, True), (1, False), (None, False)])
def test_icount_refused_when_the_golden_ran_on_several_vcpus(
        temp_config_file, concrete_campaign_class, tmp_path, monkeypatch, num_vcpus, refused):
    """The icount plugin's counts sum every vCPU while a target ordinal is
    one vCPU's own count. A golden whose plugin saw more than one vCPU
    (a machine that boots several harts whatever num_cores says) cannot
    time an icount injection. A golden without the field (an older
    plugin) is read as before."""
    import json
    from fim.campaigns.base_campaign import CampaignSetupError

    golden_dir = tmp_path / "golden" / "test_benchmark"
    golden_dir.mkdir(parents=True, exist_ok=True)
    trace = {"benchmark": "test_benchmark", "total_instructions": 1000,
             "fim_init_icount": 10}
    if num_vcpus is not None:
        trace["num_vcpus"] = num_vcpus
    (golden_dir / "trace.json").write_text(json.dumps(trace))
    monkeypatch.chdir(tmp_path)

    campaign = concrete_campaign_class(temp_config_file)
    campaign.config = with_changes(campaign.config, injection_mode='icount',
                                   benchmark='test_benchmark')
    if refused:
        with pytest.raises(CampaignSetupError, match="2 vCPUs"):
            campaign._load_instruction_counts()
    else:
        campaign._load_instruction_counts()
        assert campaign.total_instructions == 1000


def test_breakpoint_mode_reads_a_several_vcpu_golden(
        temp_config_file, concrete_campaign_class, tmp_path, monkeypatch):
    import json
    golden_dir = tmp_path / "golden" / "test_benchmark"
    golden_dir.mkdir(parents=True, exist_ok=True)
    (golden_dir / "trace.json").write_text(json.dumps(
        {"total_instructions": 1000, "fim_init_icount": 10, "num_vcpus": 5}))
    monkeypatch.chdir(tmp_path)
    campaign = concrete_campaign_class(temp_config_file)
    campaign.config = with_changes(campaign.config, injection_mode='breakpoint',
                                   benchmark='test_benchmark')
    campaign._load_instruction_counts()
    assert campaign.total_instructions == 1000


@pytest.mark.parametrize("mode,num_vcpus,threads,refused", [
    ("icount", None, ["1:stopped@0x80000000", "2:stopped@0x80000000"], True),
    ("icount", None, ["1:stopped@0x80000000"], False),
    ("icount", 1, ["1:stopped@0x80000000", "2:stopped@0x80000000"], False),
    ("breakpoint", None, ["1:stopped@0x80000000", "2:stopped@0x80000000"], False),
])
def test_a_legacy_golden_is_checked_against_the_running_harts(
        temp_config_file, concrete_campaign_class, mode, num_vcpus, threads, refused):
    """A golden from a plugin without num_vcpus cannot say how many harts
    its counts summed; the running QEMU can. Checked once, on attach."""
    from unittest.mock import MagicMock
    from fim.campaigns.base_campaign import CampaignExecutionError
    campaign = concrete_campaign_class(temp_config_file)
    campaign.config = with_changes(campaign.config, injection_mode=mode)
    campaign.golden_num_vcpus = num_vcpus
    campaign.elf_path = "app.elf"
    campaign.gdb = MagicMock()
    campaign.gdb.thread_states.return_value = threads
    campaign.qemu = MagicMock()
    if refused:
        with pytest.raises(CampaignExecutionError, match="2:stopped"):
            campaign._attach_gdb()
    else:
        campaign._attach_gdb()
        campaign._attach_gdb()
    calls = campaign.gdb.thread_states.call_count
    assert calls == (1 if mode == "icount" and num_vcpus is None else 0)
