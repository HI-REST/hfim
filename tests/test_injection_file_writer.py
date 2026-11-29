# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Tests for InjectionFileWriter class.
"""

import json
import os
import pytest
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

from fim.utils.injection_file_writer import InjectionFileWriter, InjectionFileWriterError


@pytest.fixture
def temp_results_dir():
    """Create a temporary results directory."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield tmpdir


@pytest.fixture
def default_config():
    """Default results configuration."""
    return {
        'save_per_injection': True,
        'save_uart_output': True,
        'save_register_dump': False,
        'save_observable_state': True,
    }


@pytest.fixture
def writer(temp_results_dir, default_config):
    """Create InjectionFileWriter instance."""
    return InjectionFileWriter(temp_results_dir, default_config)


class TestInjectionFileWriterInitialization:
    """Test InjectionFileWriter initialization."""

    def test_init_creates_injections_directory(self, temp_results_dir, default_config):
        """Test that initialization creates injections directory."""
        writer = InjectionFileWriter(temp_results_dir, default_config)

        injections_dir = Path(temp_results_dir) / "injections"
        assert injections_dir.exists()
        assert injections_dir.is_dir()

    def test_init_with_save_per_injection_false(self, temp_results_dir):
        """Test initialization when save_per_injection is False."""
        config = {
            'save_per_injection': False,
            'save_uart_output': True,
            'save_register_dump': False,
            'save_observable_state': True,
        }
        writer = InjectionFileWriter(temp_results_dir, config)

        # Should not create injections directory
        injections_dir = Path(temp_results_dir) / "injections"
        assert not injections_dir.exists()

    def test_init_with_invalid_config_type(self, temp_results_dir):
        """Test initialization with non-dict config."""
        with pytest.raises(InjectionFileWriterError, match="Configuration must be a dictionary"):
            InjectionFileWriter(temp_results_dir, "not a dict")

    def test_init_with_invalid_boolean_field(self, temp_results_dir):
        """Test initialization with non-boolean field value."""
        config = {
            'save_per_injection': "yes",  # Should be boolean
            'save_uart_output': True,
        }
        with pytest.raises(InjectionFileWriterError, match="must be boolean"):
            InjectionFileWriter(temp_results_dir, config)

    def test_init_extracts_save_options(self, temp_results_dir, default_config):
        """Test that save options are correctly extracted."""
        writer = InjectionFileWriter(temp_results_dir, default_config)

        assert writer.save_per_injection is True
        assert writer.save_uart_output is True
        assert writer.save_register_dump is False
        assert writer.save_observable_state is True

    def test_init_with_partial_config_uses_defaults(self, temp_results_dir):
        """Test that missing config fields use defaults."""
        config = {'save_per_injection': True}
        writer = InjectionFileWriter(temp_results_dir, config)

        assert writer.save_per_injection is True
        assert writer.save_uart_output is True  # Default
        assert writer.save_register_dump is False  # Default
        assert writer.save_observable_state is True  # Default


class TestInjectionDirectoryManagement:
    """Test injection directory management."""

    def test_get_injection_dir_zero_padding(self, writer):
        """Test that injection IDs are zero-padded to 4 digits."""
        dir_1 = writer._get_injection_dir(1)
        dir_10 = writer._get_injection_dir(10)
        dir_100 = writer._get_injection_dir(100)
        dir_1000 = writer._get_injection_dir(1000)

        assert dir_1.name == "0001"
        assert dir_10.name == "0010"
        assert dir_100.name == "0100"
        assert dir_1000.name == "1000"

    def test_get_injection_dir_range_validation(self, writer):
        """Test injection ID range validation."""
        # Valid range: 1-9999
        writer._get_injection_dir(1)  # Should not raise
        writer._get_injection_dir(999)  # Should not raise
        writer._get_injection_dir(9999)  # Should not raise

        # Invalid: < 1
        with pytest.raises(InjectionFileWriterError, match="must be between 1 and 9999"):
            writer._get_injection_dir(0)

        # Invalid: > 9999
        with pytest.raises(InjectionFileWriterError, match="must be between 1 and 9999"):
            writer._get_injection_dir(10000)

    def test_ensure_injection_dir_creates_directory(self, writer):
        """Test that _ensure_injection_dir creates directory."""
        injection_dir = writer._ensure_injection_dir(1)

        assert injection_dir.exists()
        assert injection_dir.is_dir()
        assert injection_dir.name == "0001"

    def test_ensure_injection_dir_idempotent(self, writer):
        """Test that calling _ensure_injection_dir multiple times is safe."""
        dir_1 = writer._ensure_injection_dir(1)
        dir_2 = writer._ensure_injection_dir(1)  # Call again

        assert dir_1 == dir_2
        assert dir_1.exists()


# NOTE: TestWriteFault and TestWriteResult test classes removed in task-066.
# write_fault() and write_result() methods were removed because fault.json and
# result.json are write-only files (never read). All data is in injections.csv.


class TestWriteOutput:
    """Test write_output method."""

    def test_write_output_creates_file(self, writer):
        """Test that write_output creates output.txt."""
        uart_output = "Hello World\nTest output\n"

        writer.write_output(1, uart_output)

        output_file = Path(writer.injections_dir) / "0001" / "output.txt"
        assert output_file.exists()

    def test_write_output_preserves_content(self, writer):
        """Test that write_output preserves text content."""
        uart_output = "Hello World\nTest output\nWith special chars: !@#$%\n"

        writer.write_output(1, uart_output)

        output_file = Path(writer.injections_dir) / "0001" / "output.txt"
        with open(output_file, 'r') as f:
            content = f.read()

        assert content == uart_output

    def test_write_output_respects_save_uart_output(self, temp_results_dir):
        """Test that write_output respects save_uart_output flag."""
        config = {
            'save_per_injection': True,
            'save_uart_output': False,
        }
        writer = InjectionFileWriter(temp_results_dir, config)

        writer.write_output(1, "test output")

        output_file = Path(temp_results_dir) / "injections" / "0001" / "output.txt"
        assert not output_file.exists()

    def test_write_output_respects_save_per_injection(self, temp_results_dir):
        """Test that write_output does nothing when save_per_injection is False."""
        config = {'save_per_injection': False, 'save_uart_output': True}
        writer = InjectionFileWriter(temp_results_dir, config)

        writer.write_output(1, "test output")

        injections_dir = Path(temp_results_dir) / "injections"
        assert not injections_dir.exists()


class TestWriteState:
    """Test write_state method (task-067: smart state.json conditional saving)."""

    def test_write_state_creates_file_for_sdc(self, writer):
        """Test that write_state creates state.json when state_match=False (SDC)."""
        # Mock ObservableState with to_dict method
        mock_state = MagicMock()
        mock_state.to_dict.return_value = {
            'variables': {'data': [1, 2, 3]},
            'memory_regions': {},
        }

        # state_match=False means SDC (state differs from golden)
        writer.write_state(1, mock_state, state_match=False)

        state_file = Path(writer.injections_dir) / "0001" / "state.json"
        assert state_file.exists()

    def test_write_state_skips_file_for_masked(self, writer):
        """Test that write_state does NOT create state.json when state_match=True (MASKED)."""
        mock_state = MagicMock()
        mock_state.to_dict.return_value = {'variables': {}, 'memory_regions': {}}

        # state_match=True means MASKED (state matches golden)
        writer.write_state(1, mock_state, state_match=True)

        state_file = Path(writer.injections_dir) / "0001" / "state.json"
        assert not state_file.exists()  # Should NOT create file

    def test_write_state_skips_file_for_none_state_match(self, writer):
        """Test that write_state does NOT create state.json when state_match=None (not compared)."""
        mock_state = MagicMock()
        mock_state.to_dict.return_value = {'variables': {}, 'memory_regions': {}}

        # state_match=None means comparison not performed (timeout/crash/not captured)
        writer.write_state(1, mock_state, state_match=None)

        state_file = Path(writer.injections_dir) / "0001" / "state.json"
        assert not state_file.exists()  # Should NOT create file

    def test_write_state_calls_to_dict_for_sdc(self, writer):
        """Test that write_state calls to_dict on observable_state when writing (SDC)."""
        mock_state = MagicMock()
        mock_state.to_dict.return_value = {'variables': {}, 'memory_regions': {}}

        writer.write_state(1, mock_state, state_match=False)

        mock_state.to_dict.assert_called_once()

    def test_write_state_does_not_call_to_dict_for_masked(self, writer):
        """Test that write_state does NOT call to_dict when skipping (MASKED)."""
        mock_state = MagicMock()
        mock_state.to_dict.return_value = {'variables': {}, 'memory_regions': {}}

        writer.write_state(1, mock_state, state_match=True)

        mock_state.to_dict.assert_not_called()

    def test_write_state_preserves_data(self, writer):
        """Test that write_state preserves state data when writing (SDC)."""
        mock_state = MagicMock()
        state_data = {
            'variables': {
                'data': {
                    'address': '0x80001000',
                    'size': 400,
                    'value': [1, 2, 3, 4, 5],
                }
            },
            'memory_regions': {},
        }
        mock_state.to_dict.return_value = state_data

        writer.write_state(1, mock_state, state_match=False)

        state_file = Path(writer.injections_dir) / "0001" / "state.json"
        with open(state_file, 'r') as f:
            data = json.load(f)

        assert data == state_data

    def test_write_state_handles_none(self, writer):
        """Test that write_state handles None state gracefully."""
        writer.write_state(1, None, state_match=False)

        # Should not raise, should not create file
        state_file = Path(writer.injections_dir) / "0001" / "state.json"
        assert not state_file.exists()

    def test_write_state_requires_to_dict_method(self, writer):
        """Test that write_state raises error if state lacks to_dict when trying to write (SDC)."""
        invalid_state = "not an observable state"

        with pytest.raises(InjectionFileWriterError, match="must have to_dict"):
            writer.write_state(1, invalid_state, state_match=False)

    def test_write_state_respects_save_observable_state(self, temp_results_dir):
        """Test that write_state respects save_observable_state flag."""
        config = {
            'save_per_injection': True,
            'save_observable_state': False,
        }
        writer = InjectionFileWriter(temp_results_dir, config)

        mock_state = MagicMock()
        mock_state.to_dict.return_value = {'variables': {}}

        # Even with state_match=False (SDC), save_observable_state=False should prevent writing
        writer.write_state(1, mock_state, state_match=False)

        state_file = Path(temp_results_dir) / "injections" / "0001" / "state.json"
        assert not state_file.exists()


class TestWriteRegisters:
    """Test write_registers method."""

    def test_write_registers_creates_file(self, temp_results_dir):
        """Test that write_registers creates registers.json."""
        config = {
            'save_per_injection': True,
            'save_register_dump': True,
        }
        writer = InjectionFileWriter(temp_results_dir, config)

        register_dump = {
            'pc': 0x1000,
            'x0': 0,
            'x1': 0xDEADBEEF,
            'capture_point': 'injection',
            'timestamp': '2026-02-05T12:00:00',
        }

        writer.write_registers(1, register_dump)

        registers_file = Path(writer.injections_dir) / "0001" / "registers.json"
        assert registers_file.exists()

    def test_write_registers_formats_hex_values(self, temp_results_dir):
        """Test that write_registers formats register values as 64-bit hex."""
        config = {
            'save_per_injection': True,
            'save_register_dump': True,
        }
        writer = InjectionFileWriter(temp_results_dir, config)

        register_dump = {
            'pc': 0x1000,
            'x1': 0xDEADBEEF,
            'x10': 42,
            'capture_point': 'injection',
        }

        writer.write_registers(1, register_dump)

        registers_file = Path(writer.injections_dir) / "0001" / "registers.json"
        with open(registers_file, 'r') as f:
            data = json.load(f)

        # 64-bit hex: 16 digits with 0x prefix
        assert data['pc'] == "0x0000000000001000"
        assert data['x1'] == "0x00000000deadbeef"
        assert data['x10'] == "0x000000000000002a"
        assert data['capture_point'] == 'injection'  # String preserved

    def test_write_registers_respects_save_register_dump(self, writer):
        """Test that write_registers respects save_register_dump flag (default False)."""
        register_dump = {'pc': 0x1000}

        writer.write_registers(1, register_dump)

        # Default config has save_register_dump=False
        registers_file = Path(writer.injections_dir) / "0001" / "registers.json"
        assert not registers_file.exists()

    def test_write_registers_respects_save_per_injection(self, temp_results_dir):
        """Test that write_registers does nothing when save_per_injection is False."""
        config = {
            'save_per_injection': False,
            'save_register_dump': True,
        }
        writer = InjectionFileWriter(temp_results_dir, config)

        writer.write_registers(1, {'pc': 0x1000})

        injections_dir = Path(temp_results_dir) / "injections"
        assert not injections_dir.exists()


class TestGetInjectionDirPath:
    """Test get_injection_dir_path method."""

    def test_get_injection_dir_path_returns_string(self, writer):
        """Test that get_injection_dir_path returns string path."""
        path = writer.get_injection_dir_path(1)

        assert isinstance(path, str)
        assert path.endswith("0001")

    def test_get_injection_dir_path_returns_none_when_disabled(self, temp_results_dir):
        """Test that get_injection_dir_path returns None when save_per_injection is False."""
        config = {'save_per_injection': False}
        writer = InjectionFileWriter(temp_results_dir, config)

        path = writer.get_injection_dir_path(1)

        assert path is None

    def test_get_injection_dir_path_handles_invalid_id(self, writer):
        """Test that get_injection_dir_path returns None for invalid ID."""
        path = writer.get_injection_dir_path(10000)  # Out of range (> 9999)

        assert path is None


class TestIntegration:
    """Integration tests for complete workflow."""

    def test_complete_injection_file_set(self, temp_results_dir):
        """Test creating all files for a single injection."""
        config = {
            'save_per_injection': True,
            'save_uart_output': True,
            'save_register_dump': True,
            'save_observable_state': True,
        }
        writer = InjectionFileWriter(temp_results_dir, config)

        # Write all file types (NOTE: fault.json and result.json removed in task-066)
        writer.write_output(1, "Test output")

        mock_state = MagicMock()
        mock_state.to_dict.return_value = {'variables': {}}
        # state_match=False triggers write (SDC outcome)
        writer.write_state(1, mock_state, state_match=False)

        writer.write_registers(1, {
            'pc': 0x1000,
            'x1': 0xDEADBEEF,
        })

        # Verify per-injection debug files exist (only output.txt, state.json, registers.json)
        # NOTE: state.json only exists when state_match=False (SDC) per task-067
        injection_dir = Path(temp_results_dir) / "injections" / "0001"
        assert (injection_dir / "output.txt").exists()
        assert (injection_dir / "state.json").exists()  # Written because state_match=False (SDC)
        assert (injection_dir / "registers.json").exists()
        # fault.json and result.json should NOT exist (removed in task-066)
        assert not (injection_dir / "fault.json").exists()
        assert not (injection_dir / "result.json").exists()

    def test_multiple_injections(self, writer):
        """Test creating directories for multiple injections."""
        # Write output files to create the injection directories
        for i in range(1, 6):
            writer.write_output(i, f"Output for injection {i}")

        # Verify directory structure
        injections_dir = Path(writer.injections_dir)
        assert (injections_dir / "0001").exists()
        assert (injections_dir / "0002").exists()
        assert (injections_dir / "0003").exists()
        assert (injections_dir / "0004").exists()
        assert (injections_dir / "0005").exists()

        # Verify files sorted correctly (lexicographic)
        subdirs = sorted([d.name for d in injections_dir.iterdir() if d.is_dir()])
        assert subdirs == ["0001", "0002", "0003", "0004", "0005"]
