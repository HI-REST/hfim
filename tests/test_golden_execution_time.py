# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Tests for golden_execution_time on non-checkpoint benchmarks.

base_campaign.py's breakpoint-arrival timeout is
bp_arrival_timeout = max(30.0, golden_execution_time * 10.0). Without a
golden_execution_time it collapses to the flat 30s floor, which a realistic
multicore breakpoint arrival (about 99s) exceeds. GoldenRunner therefore
falls back to wall-clock time when there is no checkpoint-continue-to-
first-stop delta, so golden_execution_time is populated for every benchmark,
not just checkpoint-using ones.
"""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import sys
sys.path.insert(0, str(Path(__file__).parent.parent))

from fim.scripts.run_golden import GoldenRunner


class TestGoldenExecutionTimeFallback(unittest.TestCase):
    """_save_trace's golden_execution_time calculation, both branches."""

    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.output_dir = os.path.join(self.test_dir, "golden")
        self.elf_path = "/tmp/test_benchmark.elf"
        self.qemu_binary = "/tmp/qemu-system-riscv64"
        self.gdb_binary = "/tmp/riscv64-gdb"

    def tearDown(self):
        if os.path.exists(self.test_dir):
            shutil.rmtree(self.test_dir)

    @patch('fim.scripts.run_golden.QEMUController')
    @patch('fim.scripts.run_golden.GDBController')
    @patch('fim.scripts.run_golden.CheckpointManager')
    @patch('fim.scripts.run_golden.ELFParser')
    @patch('os.path.isfile')
    def _make_runner(self, mock_isfile, mock_elf, mock_checkpoint, mock_gdb, mock_qemu):
        mock_isfile.return_value = True
        runner = GoldenRunner(
            benchmark="test_bench",
            elf_path=self.elf_path,
            output_dir=self.output_dir,
            qemu_binary=self.qemu_binary,
            gdb_binary=self.gdb_binary,
        )
        runner._setup_directories()
        runner.trace = [{"instruction_count": 0, "pc": 0x10000, "registers": {}}]
        runner.instruction_count = 100
        return runner

    def test_no_checkpoint_uses_wall_time_fallback(self):
        """Non-checkpoint benchmark: golden_execution_time comes from the
        unconditional exec-loop wall-clock timer, not None."""
        runner = self._make_runner()
        # Checkpoint attributes never set (benchmark doesn't use checkpointing).
        self.assertIsNone(runner._checkpoint_continue_time)
        self.assertIsNone(runner._first_stop_after_checkpoint_time)
        # The fallback IS set (as run()'s execution loop would set it).
        runner._exec_loop_wall_time = 42.5

        runner._save_trace()

        with open(runner.trace_path) as f:
            trace_data = json.load(f)

        self.assertEqual(trace_data["golden_execution_time"], 42.5)

    def test_checkpoint_delta_takes_precedence(self):
        """Checkpoint benchmark: the more precise checkpoint-delta timing
        is used even when the fallback is also available."""
        runner = self._make_runner()
        runner._checkpoint_continue_time = 100.0
        runner._first_stop_after_checkpoint_time = 105.0
        # Fallback also set (run() always sets it), but must not win.
        runner._exec_loop_wall_time = 999.0

        runner._save_trace()

        with open(runner.trace_path) as f:
            trace_data = json.load(f)

        self.assertEqual(trace_data["golden_execution_time"], 5.0)

    def test_neither_available_stays_none(self):
        """If somehow neither timing source fired, stay honestly None
        rather than fabricate a value (e.g. run() raised before reaching
        the fallback-timer assignment)."""
        runner = self._make_runner()
        self.assertIsNone(runner._checkpoint_continue_time)
        self.assertIsNone(runner._first_stop_after_checkpoint_time)
        self.assertIsNone(runner._exec_loop_wall_time)

        runner._save_trace()

        with open(runner.trace_path) as f:
            trace_data = json.load(f)

        self.assertIsNone(trace_data["golden_execution_time"])

    def test_zero_wall_time_is_not_falsy_none(self):
        """A genuinely instant golden run (0.0s) must not be conflated
        with 'not measured' (None) - 0.0 is falsy in Python but is a
        real, valid measurement here."""
        runner = self._make_runner()
        runner._exec_loop_wall_time = 0.0

        runner._save_trace()

        with open(runner.trace_path) as f:
            trace_data = json.load(f)

        self.assertEqual(trace_data["golden_execution_time"], 0.0)
        self.assertIsNotNone(trace_data["golden_execution_time"])


if __name__ == "__main__":
    unittest.main()
