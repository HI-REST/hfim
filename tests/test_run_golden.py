# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Tests for Golden Run script.

These tests verify that the golden run script correctly:
- Creates the golden directory structure
- Executes benchmarks and captures output
- Generates trace.json with expected fields
- Creates checkpoints at specified locations
"""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, MagicMock, patch, call

# Add FIM package to path
import sys
sys.path.insert(0, str(Path(__file__).parent.parent))

from fim.scripts.run_golden import GoldenRunner, GoldenRunError


class TestGoldenRunner(unittest.TestCase):
    """Test GoldenRunner class."""

    def setUp(self):
        """Set up test fixtures."""
        # Create temporary directory for test output
        self.test_dir = tempfile.mkdtemp()
        self.output_dir = os.path.join(self.test_dir, "golden")

        # Mock ELF and binary paths (they don't need to exist for mocked tests)
        self.elf_path = "/tmp/test_benchmark.elf"
        self.qemu_binary = "/tmp/qemu-system-riscv64"
        self.gdb_binary = "/tmp/riscv64-gdb"

    def tearDown(self):
        """Clean up test fixtures."""
        if os.path.exists(self.test_dir):
            shutil.rmtree(self.test_dir)

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('os.path.isfile')
    def test_initialization(self, mock_isfile, mock_elf, mock_checkpoint, mock_gdb, mock_qemu):
        """Test golden runner initialization."""
        mock_isfile.return_value = True

        runner = GoldenRunner(
            benchmark="test_bench",
            elf_path=self.elf_path,
            output_dir=self.output_dir,
            qemu_binary=self.qemu_binary,
            gdb_binary=self.gdb_binary,
        )

        self.assertEqual(runner.benchmark, "test_bench")
        self.assertEqual(runner.elf_path, self.elf_path)
        self.assertEqual(runner.output_dir, Path(self.output_dir))
        self.assertIsNotNone(runner.logger)

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('os.path.isfile')
    def test_directory_creation(self, mock_isfile, mock_elf, mock_checkpoint, mock_gdb, mock_qemu):
        """Test that golden run creates correct directory structure."""
        mock_isfile.return_value = True

        runner = GoldenRunner(
            benchmark="test_bench",
            elf_path=self.elf_path,
            output_dir=self.output_dir,
            qemu_binary=self.qemu_binary,
            gdb_binary=self.gdb_binary,
        )

        runner._setup_directories()

        # Check directories exist
        self.assertTrue(runner.golden_dir.exists())
        self.assertTrue(runner.checkpoints_dir.exists())

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('os.path.isfile')
    def test_initialize_controllers(self, mock_isfile, mock_elf_class, mock_checkpoint_class, mock_gdb_class, mock_qemu_class):
        """Test controller initialization."""
        mock_isfile.return_value = True

        # Setup mocks
        mock_qemu = MagicMock()
        mock_qemu_class.return_value = mock_qemu

        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_elf = MagicMock()
        mock_elf_class.return_value = mock_elf

        mock_checkpoint = MagicMock()
        mock_checkpoint_class.return_value = mock_checkpoint

        runner = GoldenRunner(
            benchmark="test_bench",
            elf_path=self.elf_path,
            output_dir=self.output_dir,
            qemu_binary=self.qemu_binary,
            gdb_binary=self.gdb_binary,
        )

        # _initialize_controllers accesses self.config (set in run())
        runner.config = {}
        runner._initialize_controllers()

        # Verify QEMU was initialized and started
        mock_qemu_class.assert_called_once()
        mock_qemu.start.assert_called_once()

        # Verify GDB was initialized and connected
        mock_gdb_class.assert_called_once()
        mock_gdb.connect.assert_called_once()

        # Verify ELF parser was initialized
        mock_elf_class.assert_called_once_with(self.elf_path)

        # Verify checkpoint manager was initialized
        mock_checkpoint_class.assert_called_once()

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('os.path.isfile')
    def test_set_checkpoints(self, mock_isfile, mock_elf_class, mock_checkpoint, mock_gdb_class, mock_qemu):
        """Test checkpoint breakpoint setting."""
        mock_isfile.return_value = True

        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        mock_elf = MagicMock()
        mock_elf.get_function_addresses.return_value = {"main": 0x10000, "process": 0x10100}
        mock_elf.get_symbol_address.side_effect = lambda name: {"main": 0x10000, "process": 0x10100}[name]
        mock_elf_class.return_value = mock_elf

        runner = GoldenRunner(
            benchmark="test_bench",
            elf_path=self.elf_path,
            output_dir=self.output_dir,
            qemu_binary=self.qemu_binary,
            gdb_binary=self.gdb_binary,
            checkpoint_locations=["main", "process"],
        )

        runner.elf_parser = mock_elf
        runner.gdb = mock_gdb

        runner._set_checkpoints()

        # Verify breakpoints were set
        self.assertEqual(mock_gdb.set_breakpoint.call_count, 2)
        mock_gdb.set_breakpoint.assert_any_call("main")
        mock_gdb.set_breakpoint.assert_any_call("process")

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('os.path.isfile')
    def test_capture_trace_entry(self, mock_isfile, mock_elf, mock_checkpoint, mock_gdb_class, mock_qemu):
        """Test trace entry capture."""
        mock_isfile.return_value = True

        mock_gdb = MagicMock()
        mock_gdb.get_pc.return_value = 0x10000
        mock_gdb.read_register.side_effect = lambda reg: {
            'ra': 0x10004,
            'sp': 0x80000000,
            'a0': 0x42,
            'a1': 0x43,
            'a2': 0x44,
            'a3': 0x45,
            't0': 0x1,
            't1': 0x2,
        }.get(reg, 0)
        mock_gdb_class.return_value = mock_gdb

        runner = GoldenRunner(
            benchmark="test_bench",
            elf_path=self.elf_path,
            output_dir=self.output_dir,
            qemu_binary=self.qemu_binary,
            gdb_binary=self.gdb_binary,
        )

        runner.gdb = mock_gdb
        runner.instruction_count = 100

        runner._capture_trace_entry()

        # Verify trace entry was added
        self.assertEqual(len(runner.trace), 1)
        entry = runner.trace[0]
        self.assertEqual(entry["instruction_count"], 100)
        self.assertEqual(entry["pc"], 0x10000)
        self.assertIn("registers", entry)
        self.assertEqual(entry["registers"]["a0"], 0x42)

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('os.path.isfile')
    def test_create_checkpoint(self, mock_isfile, mock_elf, mock_checkpoint_class, mock_gdb_class, mock_qemu):
        """Test checkpoint creation."""
        mock_isfile.return_value = True

        mock_gdb = MagicMock()
        mock_gdb.get_pc.return_value = 0x10000
        mock_gdb_class.return_value = mock_gdb

        mock_checkpoint_mgr = MagicMock()
        mock_checkpoint_mgr.checkpoint_exists.return_value = False
        mock_checkpoint_class.return_value = mock_checkpoint_mgr

        runner = GoldenRunner(
            benchmark="test_bench",
            elf_path=self.elf_path,
            output_dir=self.output_dir,
            qemu_binary=self.qemu_binary,
            gdb_binary=self.gdb_binary,
        )

        runner.gdb = mock_gdb
        runner.checkpoint_mgr = mock_checkpoint_mgr
        runner.instruction_count = 500

        result = runner._create_checkpoint("test_checkpoint")

        # Verify checkpoint was created
        self.assertTrue(result)
        mock_checkpoint_mgr.create_checkpoint.assert_called_once_with(
            name="test_checkpoint",
            pc=0x10000,
            instruction_count=500,
        )

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('os.path.isfile')
    def test_create_checkpoint_skip_existing(self, mock_isfile, mock_elf, mock_checkpoint_class, mock_gdb_class, mock_qemu):
        """Test that existing checkpoints are skipped when force=False."""
        mock_isfile.return_value = True

        mock_gdb = MagicMock()
        mock_gdb.get_pc.return_value = 0x10000
        mock_gdb_class.return_value = mock_gdb

        mock_checkpoint_mgr = MagicMock()
        mock_checkpoint_mgr.checkpoint_exists.return_value = True
        mock_checkpoint_class.return_value = mock_checkpoint_mgr

        runner = GoldenRunner(
            benchmark="test_bench",
            elf_path=self.elf_path,
            output_dir=self.output_dir,
            qemu_binary=self.qemu_binary,
            gdb_binary=self.gdb_binary,
        )

        runner.gdb = mock_gdb
        runner.checkpoint_mgr = mock_checkpoint_mgr
        runner.instruction_count = 500

        result = runner._create_checkpoint("test_checkpoint", force=False)

        # Verify checkpoint was NOT created
        self.assertFalse(result)
        mock_checkpoint_mgr.create_checkpoint.assert_not_called()

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('os.path.isfile')
    def test_create_checkpoint_force_overwrite(self, mock_isfile, mock_elf, mock_checkpoint_class, mock_gdb_class, mock_qemu):
        """Test that existing checkpoints are overwritten when force=True."""
        mock_isfile.return_value = True

        mock_gdb = MagicMock()
        mock_gdb.get_pc.return_value = 0x10000
        mock_gdb_class.return_value = mock_gdb

        mock_checkpoint_mgr = MagicMock()
        mock_checkpoint_mgr.checkpoint_exists.return_value = True
        mock_checkpoint_class.return_value = mock_checkpoint_mgr

        runner = GoldenRunner(
            benchmark="test_bench",
            elf_path=self.elf_path,
            output_dir=self.output_dir,
            qemu_binary=self.qemu_binary,
            gdb_binary=self.gdb_binary,
        )

        runner.gdb = mock_gdb
        runner.checkpoint_mgr = mock_checkpoint_mgr
        runner.instruction_count = 500

        result = runner._create_checkpoint("test_checkpoint", force=True)

        # Verify checkpoint was deleted and recreated
        self.assertTrue(result)
        mock_checkpoint_mgr.delete_checkpoint.assert_called_once_with("test_checkpoint")
        mock_checkpoint_mgr.create_checkpoint.assert_called_once()

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('os.path.isfile')
    def test_get_checkpoint_name_for_pc_exact_match(self, mock_isfile, mock_elf_class, mock_checkpoint, mock_gdb_class, mock_qemu):
        """Test getting checkpoint name for PC with exact address match."""
        mock_isfile.return_value = True

        mock_elf = MagicMock()
        mock_elf.get_function_addresses.return_value = {"main": 0x10000, "process": 0x10100}
        mock_elf.get_symbol_address.side_effect = lambda name: {"main": 0x10000, "process": 0x10100}[name]
        mock_elf_class.return_value = mock_elf

        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        runner = GoldenRunner(
            benchmark="test_bench",
            elf_path=self.elf_path,
            output_dir=self.output_dir,
            qemu_binary=self.qemu_binary,
            gdb_binary=self.gdb_binary,
            checkpoint_locations=["main", "process"],
        )

        runner.elf_parser = mock_elf
        runner.gdb = mock_gdb

        # Populate the address map
        runner._set_checkpoints()

        # Test exact match
        name = runner._get_checkpoint_name_for_pc(0x10000)
        self.assertEqual(name, "main")

        name = runner._get_checkpoint_name_for_pc(0x10100)
        self.assertEqual(name, "process")

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('os.path.isfile')
    def test_get_checkpoint_name_for_pc_no_match(self, mock_isfile, mock_elf_class, mock_checkpoint, mock_gdb_class, mock_qemu):
        """Test getting checkpoint name for PC with no matching address."""
        mock_isfile.return_value = True

        mock_elf = MagicMock()
        mock_elf.get_function_addresses.return_value = {"main": 0x10000}
        mock_elf.get_symbol_address.side_effect = lambda name: {"main": 0x10000}[name]
        mock_elf_class.return_value = mock_elf

        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        runner = GoldenRunner(
            benchmark="test_bench",
            elf_path=self.elf_path,
            output_dir=self.output_dir,
            qemu_binary=self.qemu_binary,
            gdb_binary=self.gdb_binary,
            checkpoint_locations=["main"],
        )

        runner.elf_parser = mock_elf
        runner.gdb = mock_gdb

        # Populate the address map
        runner._set_checkpoints()

        # Test non-matching address (far from any checkpoint)
        name = runner._get_checkpoint_name_for_pc(0x20000)
        self.assertIsNone(name)

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('os.path.isfile')
    def test_checkpoint_named_by_function(self, mock_isfile, mock_elf_class, mock_checkpoint, mock_gdb_class, mock_qemu):
        """Test that checkpoints are named by function name, not by index."""
        mock_isfile.return_value = True

        mock_elf = MagicMock()
        mock_elf.get_function_addresses.return_value = {"main": 0x10000}
        mock_elf.get_symbol_address.side_effect = lambda name: {"main": 0x10000}[name]
        mock_elf_class.return_value = mock_elf

        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        runner = GoldenRunner(
            benchmark="test_bench",
            elf_path=self.elf_path,
            output_dir=self.output_dir,
            qemu_binary=self.qemu_binary,
            gdb_binary=self.gdb_binary,
            checkpoint_locations=["main"],
        )

        runner.elf_parser = mock_elf
        runner.gdb = mock_gdb

        # Populate the address map
        runner._set_checkpoints()

        # Verify address map contains "main" -> 0x10000
        self.assertEqual(runner._checkpoint_address_map[0x10000], "main")

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('os.path.isfile')
    def test_save_trace(self, mock_isfile, mock_elf, mock_checkpoint, mock_gdb, mock_qemu):
        """Test trace saving to JSON."""
        mock_isfile.return_value = True

        runner = GoldenRunner(
            benchmark="test_bench",
            elf_path=self.elf_path,
            output_dir=self.output_dir,
            qemu_binary=self.qemu_binary,
            gdb_binary=self.gdb_binary,
        )

        runner._setup_directories()

        # Add some trace entries
        runner.trace = [
            {"instruction_count": 0, "pc": 0x10000, "registers": {"a0": 0}},
            {"instruction_count": 100, "pc": 0x10100, "registers": {"a0": 42}},
        ]
        runner.instruction_count = 200

        runner._save_trace()

        # Verify trace file was created
        self.assertTrue(runner.trace_path.exists())

        # Verify trace content
        with open(runner.trace_path, 'r') as f:
            trace_data = json.load(f)

        self.assertEqual(trace_data["benchmark"], "test_bench")
        self.assertEqual(trace_data["total_instructions"], 200)
        self.assertEqual(len(trace_data["trace"]), 2)
        self.assertEqual(trace_data["trace"][0]["pc"], 0x10000)

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('os.path.isfile')
    def test_save_trace_records_the_plugins_vcpu_count(self, mock_isfile, mock_elf,
                                                       mock_checkpoint, mock_gdb, mock_qemu):
        """The vCPUs the icount plugin saw reach trace.json, so an icount
        campaign can refuse a golden that ran on several harts; an older
        plugin's output gives None."""
        mock_isfile.return_value = True
        for plugin, expected in (({"num_vcpus": 2}, 2), ({}, None)):
            runner = GoldenRunner(benchmark="test_bench", elf_path=self.elf_path,
                                  output_dir=self.output_dir,
                                  qemu_binary=self.qemu_binary, gdb_binary=self.gdb_binary)
            runner._setup_directories()
            runner.icount_json_path.write_text(json.dumps(dict(
                plugin, total_instructions=223, fim_init_icount=5, window_hits={})))
            runner._save_trace()
            with open(runner.trace_path) as f:
                trace_data = json.load(f)
            self.assertEqual(trace_data["num_vcpus"], expected)
            self.assertEqual(trace_data["total_instructions"], 223)

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('os.path.isfile')
    def test_save_output(self, mock_isfile, mock_elf, mock_checkpoint, mock_gdb, mock_qemu_class):
        """Test UART output saving."""
        mock_isfile.return_value = True

        mock_qemu = MagicMock()
        mock_qemu.get_uart_output.return_value = "Hello, World!\nTest output\n"
        mock_qemu_class.return_value = mock_qemu

        runner = GoldenRunner(
            benchmark="test_bench",
            elf_path=self.elf_path,
            output_dir=self.output_dir,
            qemu_binary=self.qemu_binary,
            gdb_binary=self.gdb_binary,
        )

        runner._setup_directories()
        runner.qemu = mock_qemu

        runner._save_output()

        # Verify output file was created
        self.assertTrue(runner.output_path.exists())

        # Verify output content
        with open(runner.output_path, 'r') as f:
            output = f.read()

        self.assertEqual(output, "Hello, World!\nTest output\n")

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('os.path.isfile')
    def test_cleanup(self, mock_isfile, mock_elf, mock_checkpoint, mock_gdb_class, mock_qemu_class):
        """Test resource cleanup."""
        mock_isfile.return_value = True

        mock_qemu = MagicMock()
        mock_qemu_class.return_value = mock_qemu

        mock_gdb = MagicMock()
        mock_gdb_class.return_value = mock_gdb

        runner = GoldenRunner(
            benchmark="test_bench",
            elf_path=self.elf_path,
            output_dir=self.output_dir,
            qemu_binary=self.qemu_binary,
            gdb_binary=self.gdb_binary,
        )

        runner.qemu = mock_qemu
        runner.gdb = mock_gdb

        runner._cleanup()

        # Verify cleanup was performed
        mock_gdb.disconnect.assert_called_once()
        mock_qemu.stop.assert_called_once()

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('os.path.isfile')
    def test_execution_timeout(self, mock_isfile, mock_elf, mock_checkpoint, mock_gdb_class, mock_qemu):
        """Test execution timeout detection."""
        mock_isfile.return_value = True

        # Mock GDB to raise TimeoutError when continue_execution is called
        mock_gdb = MagicMock()
        mock_gdb.continue_execution.side_effect = TimeoutError("Execution timed out")
        mock_gdb_class.return_value = mock_gdb

        runner = GoldenRunner(
            benchmark="test_bench",
            elf_path=self.elf_path,
            output_dir=self.output_dir,
            qemu_binary=self.qemu_binary,
            gdb_binary=self.gdb_binary,
            timeout=60,
        )

        runner.gdb = mock_gdb
        runner._feeder_cmd = None
        runner._serial_feeder = None

        result = runner._execute_until_checkpoint_or_completion()

        self.assertEqual(result, "timeout")

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('os.path.isfile')
    def test_execution_until_exit(self, mock_isfile, mock_elf, mock_checkpoint, mock_gdb_class, mock_qemu):
        """Test execution until program exit."""
        mock_isfile.return_value = True

        mock_gdb = MagicMock()
        # Simulate program exiting normally
        mock_gdb.continue_execution.return_value = "exited-normally"
        mock_gdb.get_pc.return_value = 0x10000
        mock_gdb.read_register.return_value = 0
        mock_gdb_class.return_value = mock_gdb

        runner = GoldenRunner(
            benchmark="test_bench",
            elf_path=self.elf_path,
            output_dir=self.output_dir,
            qemu_binary=self.qemu_binary,
            gdb_binary=self.gdb_binary,
        )

        runner.gdb = mock_gdb
        runner._feeder_cmd = None
        runner._serial_feeder = None

        result = runner._execute_until_checkpoint_or_completion()

        self.assertEqual(result, "exited")

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('os.path.isfile')
    def test_load_config_checkpoint_locations(self, mock_isfile, mock_elf, mock_checkpoint, mock_gdb, mock_qemu):
        """Test loading checkpoint locations from config."""
        mock_isfile.return_value = True

        # Create a test config file with minimum required fields
        config_path = os.path.join(self.test_dir, "test_config.yaml")
        with open(config_path, 'w') as f:
            f.write("""benchmark: test_bench
seed: 42
num_injections: 100
target_types:
  - register
target_registers:
  - x10
fault_model: single_bit_flip
timeout: 30
checkpoint_locations:
  - main
  - process
""")

        runner = GoldenRunner(
            benchmark="test_bench",
            elf_path=self.elf_path,
            output_dir=self.output_dir,
            qemu_binary=self.qemu_binary,
            gdb_binary=self.gdb_binary,
            config_path=config_path,
        )

        config = runner._load_config_if_available()

        self.assertIsNotNone(config)
        self.assertIn("checkpoint_locations", config)
        self.assertEqual(config["checkpoint_locations"], ["main", "process"])


class TestGoldenRunIntegration(unittest.TestCase):
    """Integration tests for golden run (require mocked QEMU/GDB)."""

    def setUp(self):
        """Set up test fixtures."""
        self.test_dir = tempfile.mkdtemp()
        self.output_dir = os.path.join(self.test_dir, "golden")
        self.elf_path = "/tmp/test.elf"
        self.qemu_binary = "/tmp/qemu"
        self.gdb_binary = "/tmp/gdb"

    def tearDown(self):
        """Clean up test fixtures."""
        if os.path.exists(self.test_dir):
            shutil.rmtree(self.test_dir)

    @patch('fim.scripts.run_golden.time.sleep')
    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('os.path.isfile')
    def test_complete_golden_run(self, mock_isfile, mock_elf_class, mock_checkpoint_class, mock_gdb_class, mock_qemu_class, mock_sleep):
        """Test complete golden run workflow."""
        mock_isfile.return_value = True

        # Mock QEMU
        mock_qemu = MagicMock()
        mock_qemu.get_uart_output.return_value = "Test output\n"
        mock_qemu.get_exit_status.return_value = (True, 0)  # QEMU exited with code 0
        mock_qemu_class.return_value = mock_qemu

        # Mock GDB
        mock_gdb = MagicMock()
        mock_gdb.get_pc.return_value = 0x10000
        mock_gdb.read_register.return_value = 0
        mock_gdb.is_connected.return_value = True
        # Simulate program exiting normally using continue_execution
        mock_gdb.continue_execution.return_value = "exited-normally"
        mock_gdb_class.return_value = mock_gdb

        # Mock ELF parser
        mock_elf = MagicMock()
        mock_elf.get_function_addresses.return_value = {}
        mock_elf_class.return_value = mock_elf

        # Mock checkpoint manager
        mock_checkpoint = MagicMock()
        mock_checkpoint_class.return_value = mock_checkpoint

        runner = GoldenRunner(
            benchmark="test_bench",
            elf_path=self.elf_path,
            output_dir=self.output_dir,
            qemu_binary=self.qemu_binary,
            gdb_binary=self.gdb_binary,
            timeout=60,
        )

        summary = runner.run()

        # Verify success
        self.assertTrue(summary["success"])

        # Verify output files created
        golden_dir = Path(self.output_dir) / "test_bench"
        self.assertTrue(golden_dir.exists())
        self.assertTrue((golden_dir / "trace.json").exists())
        self.assertTrue((golden_dir / "expected_output.txt").exists())


    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('fim.scripts.run_golden.ObservableState')
    @patch('fim.scripts.run_golden.load_config')
    @patch('os.path.isfile')
    def test_captures_observable_state(
        self, mock_isfile, mock_load_config, mock_obs_state_class,
        mock_elf_class, mock_checkpoint_class, mock_gdb_class, mock_qemu_class
    ):
        """Test that golden run captures observable state via UART polling."""
        mock_isfile.return_value = True

        # Mock config with observable_outputs and completion_patterns
        mock_config = {
            'observable_outputs': {
                'variables': [
                    {'name': 'sorted_array', 'type': 'int[100]'}
                ],
                'memory_regions': []
            },
            'completion_patterns': ['VERIFICATION PASSED', 'MISMATCH']
        }
        mock_load_config.return_value = mock_config

        # Mock QEMU
        mock_qemu = MagicMock()
        mock_qemu.get_uart_output.return_value = "VERIFICATION PASSED\n"
        mock_qemu.get_exit_status.return_value = (True, 0)
        mock_qemu_class.return_value = mock_qemu

        # Mock GDB
        mock_gdb = MagicMock()
        mock_gdb.get_pc.return_value = 0x10000
        mock_gdb.read_register.return_value = 0
        mock_gdb.is_connected.return_value = True
        # First continue: UART pattern detected (CPU paused); second: program exits
        mock_gdb.continue_execution.side_effect = ["uart-pattern-detected", "exited-normally"]
        mock_gdb_class.return_value = mock_gdb

        # Mock ELF parser
        mock_elf = MagicMock()
        mock_elf.get_function_addresses.return_value = {}
        mock_elf_class.return_value = mock_elf

        # Mock checkpoint manager
        mock_checkpoint = MagicMock()
        mock_checkpoint_class.return_value = mock_checkpoint

        # Mock ObservableState
        mock_state = MagicMock()
        mock_state.variables = {'sorted_array': MagicMock()}
        mock_state.memory_regions = {}
        mock_state.to_dict.return_value = {
            'variables': {'sorted_array': {'name': 'sorted_array', 'value': [1, 2, 3]}},
            'memory_regions': {},
            'capture_timestamp': 12345.67
        }
        mock_obs_state_class.capture.return_value = mock_state

        runner = GoldenRunner(
            benchmark="test_bench",
            elf_path=self.elf_path,
            output_dir=self.output_dir,
            qemu_binary=self.qemu_binary,
            gdb_binary=self.gdb_binary,
            config_path="/tmp/test_config.yaml",
        )

        summary = runner.run()

        # Verify success and observable state captured
        self.assertTrue(summary["success"])
        self.assertTrue(summary["observable_state_captured"])

        # Verify ObservableState.capture was called with correct arguments
        mock_obs_state_class.capture.assert_called_once()
        call_args = mock_obs_state_class.capture.call_args
        self.assertEqual(call_args[1]['variable_specs'], mock_config['observable_outputs']['variables'])
        self.assertEqual(call_args[1]['memory_region_specs'], mock_config['observable_outputs']['memory_regions'])

        # Verify state capture breakpoint was attempted (fim_exit auto-resolution)
        # The code sets a completion breakpoint at the resolved address (*0xN)
        # and then a state capture breakpoint at 'fim_exit'
        breakpoint_calls = [str(c) for c in mock_gdb.set_breakpoint.call_args_list]
        assert any('fim_exit' in c for c in breakpoint_calls), (
            f"Expected set_breakpoint('fim_exit') among calls: {breakpoint_calls}"
        )

        # Verify observable state file created
        golden_dir = Path(self.output_dir) / "test_bench"
        observable_state_path = golden_dir / "observable_state.json"
        self.assertTrue(observable_state_path.exists())

        # Verify JSON content
        with open(observable_state_path, 'r') as f:
            state_data = json.load(f)
        self.assertIn('variables', state_data)
        self.assertIn('sorted_array', state_data['variables'])

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('os.path.isfile')
    def test_no_observable_outputs_config(
        self, mock_isfile, mock_elf_class, mock_checkpoint_class, mock_gdb_class, mock_qemu_class
    ):
        """Test that golden run works without observable_outputs config (backward compatibility)."""
        mock_isfile.return_value = True

        # Mock QEMU
        mock_qemu = MagicMock()
        mock_qemu.get_uart_output.return_value = "Test output\n"
        mock_qemu.get_exit_status.return_value = (True, 0)
        mock_qemu_class.return_value = mock_qemu

        # Mock GDB
        mock_gdb = MagicMock()
        mock_gdb.get_pc.return_value = 0x10000
        mock_gdb.read_register.return_value = 0
        mock_gdb.is_connected.return_value = True
        mock_gdb.continue_execution.return_value = "exited-normally"
        mock_gdb_class.return_value = mock_gdb

        # Mock ELF parser
        mock_elf = MagicMock()
        mock_elf.get_function_addresses.return_value = {}
        mock_elf_class.return_value = mock_elf

        # Mock checkpoint manager
        mock_checkpoint = MagicMock()
        mock_checkpoint_class.return_value = mock_checkpoint

        runner = GoldenRunner(
            benchmark="test_bench",
            elf_path=self.elf_path,
            output_dir=self.output_dir,
            qemu_binary=self.qemu_binary,
            gdb_binary=self.gdb_binary,
        )

        summary = runner.run()

        # Verify success without observable state
        self.assertTrue(summary["success"])
        self.assertFalse(summary["observable_state_captured"])

        # Verify observable state file NOT created
        golden_dir = Path(self.output_dir) / "test_bench"
        observable_state_path = golden_dir / "observable_state.json"
        self.assertFalse(observable_state_path.exists())

        # Verify traditional files still created
        self.assertTrue((golden_dir / "trace.json").exists())
        self.assertTrue((golden_dir / "expected_output.txt").exists())

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('fim.scripts.run_golden.ObservableState')
    @patch('fim.scripts.run_golden.load_config')
    @patch('os.path.isfile')
    def test_observable_state_content(
        self, mock_isfile, mock_load_config, mock_obs_state_class,
        mock_elf_class, mock_checkpoint_class, mock_gdb_class, mock_qemu_class
    ):
        """Test that observable state contains correct variable values via UART polling."""
        mock_isfile.return_value = True

        # Mock config with multiple variables and completion_patterns
        mock_config = {
            'observable_outputs': {
                'variables': [
                    {'name': 'result_a', 'type': 'int'},
                    {'name': 'result_b', 'type': 'long'}
                ],
                'memory_regions': [
                    {'address': '0x80001000', 'size': 100, 'name': 'buffer'}
                ]
            },
            'completion_patterns': ['VERIFICATION PASSED', 'MISMATCH']
        }
        mock_load_config.return_value = mock_config

        # Mock QEMU
        mock_qemu = MagicMock()
        mock_qemu.get_uart_output.return_value = "VERIFICATION PASSED\n"
        mock_qemu.get_exit_status.return_value = (True, 0)
        mock_qemu_class.return_value = mock_qemu

        # Mock GDB
        mock_gdb = MagicMock()
        mock_gdb.get_pc.return_value = 0x10000
        mock_gdb.read_register.return_value = 0
        mock_gdb.is_connected.return_value = True
        # First continue: UART pattern detected; second: program exits
        mock_gdb.continue_execution.side_effect = ["uart-pattern-detected", "exited-normally"]
        mock_gdb_class.return_value = mock_gdb

        # Mock ELF parser
        mock_elf = MagicMock()
        mock_elf.get_function_addresses.return_value = {}
        mock_elf_class.return_value = mock_elf

        # Mock checkpoint manager
        mock_checkpoint = MagicMock()
        mock_checkpoint_class.return_value = mock_checkpoint

        # Mock ObservableState with specific values
        mock_state = MagicMock()
        mock_state.variables = {
            'result_a': MagicMock(),
            'result_b': MagicMock()
        }
        mock_state.memory_regions = {'buffer': MagicMock()}
        mock_state.to_dict.return_value = {
            'variables': {
                'result_a': {'name': 'result_a', 'address': '0x80000100', 'size': 4, 'value': 42, 'type': 'int'},
                'result_b': {'name': 'result_b', 'address': '0x80000104', 'size': 8, 'value': 123456, 'type': 'long'}
            },
            'memory_regions': {
                'buffer': {'name': 'buffer', 'address': '0x80001000', 'size': 100, 'data': [0] * 100}
            },
            'capture_timestamp': 12345.67
        }
        mock_obs_state_class.capture.return_value = mock_state

        runner = GoldenRunner(
            benchmark="test_bench",
            elf_path=self.elf_path,
            output_dir=self.output_dir,
            qemu_binary=self.qemu_binary,
            gdb_binary=self.gdb_binary,
            config_path="/tmp/test_config.yaml",
        )

        summary = runner.run()

        # Verify observable state file created
        golden_dir = Path(self.output_dir) / "test_bench"
        observable_state_path = golden_dir / "observable_state.json"
        self.assertTrue(observable_state_path.exists())

        # Verify JSON content has correct structure and values
        with open(observable_state_path, 'r') as f:
            state_data = json.load(f)

        self.assertIn('variables', state_data)
        self.assertIn('memory_regions', state_data)
        self.assertIn('capture_timestamp', state_data)

        # Check variable data
        self.assertEqual(len(state_data['variables']), 2)
        self.assertIn('result_a', state_data['variables'])
        self.assertIn('result_b', state_data['variables'])
        self.assertEqual(state_data['variables']['result_a']['value'], 42)
        self.assertEqual(state_data['variables']['result_b']['value'], 123456)

        # Check memory region data
        self.assertEqual(len(state_data['memory_regions']), 1)
        self.assertIn('buffer', state_data['memory_regions'])


if __name__ == "__main__":
    unittest.main()


# -- a Checkpoint is published only when the run took it ---------------------

def test_keyed_golden_without_a_taken_checkpoint_publishes_no_checkpoint(tmp_path, monkeypatch):
    """On PolarFire the golden run creates snapshot.qcow2 empty
    before it starts, and when the anchor never stops it as a checkpoint
    the empty file must not be published under a Checkpoint Record."""
    import sys
    import fim.scripts.run_golden as rg
    from tests.artifacts.realrepo import RealRepo

    real = RealRepo(tmp_path, monkeypatch)
    real.campaign(checkpoint={"anchor": "fim_init"})
    real.build()

    def run_without_checkpoint(args, elf_path, logger):
        out = __import__("pathlib").Path(args.output_dir) / args.benchmark
        out.mkdir(parents=True)
        (out / "trace.json").write_text("{}")
        (out / "snapshot.qcow2").write_bytes(b"empty qcow2")   # created up front
        (out / "checkpoints").mkdir()                          # no checkpoints.json
        return 0

    monkeypatch.setattr(rg, "_measure", run_without_checkpoint)
    monkeypatch.setattr(sys, "argv", ["run_golden", "app", "--config", str(real.path())])
    assert rg.main() == 1
    keys = real.keys()
    golden = real.golden_root() / keys["golden"]
    assert (golden / "input-record.json").is_file()            # the Golden is sound
    assert not (golden / "checkpoints" / keys["checkpoint"]).exists()
    assert not (golden / "snapshot.qcow2").exists()
    assert real.kinds()["checkpoint"] == "take_checkpoint"


def test_breakpoint_stop_at_fim_init_belongs_to_the_checkpoint_not_fim_exit():
    """On PolarFire fim_init is at 0x8000046c and fim_exit at 0x8000046e,
    two compressed returns. A few-byte tolerance alone would give the
    checkpoint stop at fim_init to the state capture at fim_exit, so the
    golden would take no snapshot and capture its observables at the wrong
    point. An exact match wins first."""
    from fim.scripts.run_golden import match_breakpoint
    fim_init, fim_exit = 0x8000046c, 0x8000046e
    candidates = [("state_capture", fim_exit), ("fim_exit", fim_exit),
                  ("checkpoint", fim_init)]
    assert match_breakpoint(fim_init, candidates) == "checkpoint"
    assert match_breakpoint(fim_exit, candidates) == "state_capture"
    assert match_breakpoint(fim_exit, candidates[1:]) == "fim_exit"
    # The tolerance still applies when nothing matches exactly, nearest first.
    assert match_breakpoint(fim_init - 2, candidates[1:]) == "checkpoint"
    assert match_breakpoint(0x1000, candidates) is None
    assert match_breakpoint(fim_exit, [("state_capture", None), ("fim_exit", fim_exit)]) == "fim_exit"


def test_anchor_snapshot_rearms_the_fim_exit_stop(tmp_path):
    """The anchor snapshot is taken with every breakpoint deleted, which
    also removes the fim_exit stop. A board with no exit device would then
    run past fim_exit until the 60 s stop timeout. The stops are set again after the snapshot, and only after."""
    with patch('os.path.isfile', return_value=True):
        runner = GoldenRunner(benchmark="b", elf_path="/tmp/b.elf",
                              output_dir=str(tmp_path), qemu_binary="/tmp/q",
                              gdb_binary="/tmp/g")
    events = []
    gdb = MagicMock()
    gdb.get_pc.return_value = 0x8000046c
    gdb.delete_all_breakpoints.side_effect = lambda: events.append("delete")
    gdb.set_breakpoint.side_effect = lambda loc, **kw: events.append(("set", loc))
    mgr = MagicMock()
    mgr.checkpoint_exists.return_value = False
    mgr.create_checkpoint.side_effect = lambda **kw: events.append("savevm")
    runner.gdb, runner.checkpoint_mgr, runner.instruction_count = gdb, mgr, 0
    runner._ckpt = {"anchor_label": "fim_init", "anchor_addr": 0x8000046c}
    runner._stop_breakpoints = ["*0x8000046e", "fim_exit", "*0x8000046e"]
    assert runner._create_checkpoint("fim_init") is True
    assert events == ["delete", "savevm", ("set", "*0x8000046e"), ("set", "fim_exit")]
