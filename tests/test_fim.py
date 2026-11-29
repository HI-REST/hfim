#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
"""
Tests for FIM Main Controller.

Tests cover:
- FIM initialization and validation
- Golden run execution
- Campaign execution
- Report generation
- Campaign listing
- Context manager cleanup
- Error handling
"""

import json
import os
import tempfile
import shutil
from pathlib import Path
from unittest.mock import Mock, patch, MagicMock, call
import pytest

from fim.core.fim import (
    FIM,
    FIMError,
    FIMConfigError,
    FIMExecutionError,
    create_fim,
)


@pytest.fixture
def temp_dirs():
    """Create temporary directories for testing."""
    temp_base = tempfile.mkdtemp()
    build_dir = Path(temp_base) / "build"
    golden_dir = Path(temp_base) / "golden"
    results_dir = Path(temp_base) / "results"

    build_dir.mkdir()
    golden_dir.mkdir()
    results_dir.mkdir()

    yield {
        "base": temp_base,
        "build": str(build_dir),
        "golden": str(golden_dir),
        "results": str(results_dir),
    }

    shutil.rmtree(temp_base)


@pytest.fixture
def mock_qemu_gdb():
    """Mock QEMU and GDB binaries."""
    temp_base = tempfile.mkdtemp()
    qemu_path = Path(temp_base) / "qemu"
    gdb_path = Path(temp_base) / "gdb"

    # Create dummy executable files
    qemu_path.touch()
    gdb_path.touch()

    yield {"qemu": str(qemu_path), "gdb": str(gdb_path)}

    shutil.rmtree(temp_base)


class TestFIMInitialization:
    """Test FIM initialization and validation."""

    def test_init_with_defaults(self, mock_qemu_gdb, temp_dirs):
        """Test FIM initialization with default parameters."""
        fim = FIM(
            qemu_binary=mock_qemu_gdb["qemu"],
            gdb_binary=mock_qemu_gdb["gdb"],
            build_dir=temp_dirs["build"],
            golden_dir=temp_dirs["golden"],
            results_dir=temp_dirs["results"],
        )

        assert fim.qemu_binary == mock_qemu_gdb["qemu"]
        assert fim.gdb_binary == mock_qemu_gdb["gdb"]
        assert fim.gdb_port == 1234
        assert fim.qmp_port == 4444
        assert str(fim.build_dir) == temp_dirs["build"]
        assert str(fim.golden_dir) == temp_dirs["golden"]
        assert str(fim.results_dir) == temp_dirs["results"]

    def test_init_with_custom_ports(self, mock_qemu_gdb, temp_dirs):
        """Test FIM initialization with custom ports."""
        fim = FIM(
            qemu_binary=mock_qemu_gdb["qemu"],
            gdb_binary=mock_qemu_gdb["gdb"],
            gdb_port=5000,
            qmp_port=6000,
            build_dir=temp_dirs["build"],
            golden_dir=temp_dirs["golden"],
            results_dir=temp_dirs["results"],
        )

        assert fim.gdb_port == 5000
        assert fim.qmp_port == 6000

    def test_init_invalid_gdb_port(self, mock_qemu_gdb, temp_dirs):
        """Test FIM initialization with invalid GDB port."""
        with pytest.raises(ValueError, match="Invalid GDB port"):
            FIM(
                qemu_binary=mock_qemu_gdb["qemu"],
                gdb_binary=mock_qemu_gdb["gdb"],
                gdb_port=100,  # Too low
                build_dir=temp_dirs["build"],
                golden_dir=temp_dirs["golden"],
                results_dir=temp_dirs["results"],
            )

    def test_init_invalid_qmp_port(self, mock_qemu_gdb, temp_dirs):
        """Test FIM initialization with invalid QMP port."""
        with pytest.raises(ValueError, match="Invalid QMP port"):
            FIM(
                qemu_binary=mock_qemu_gdb["qemu"],
                gdb_binary=mock_qemu_gdb["gdb"],
                qmp_port=70000,  # Too high
                build_dir=temp_dirs["build"],
                golden_dir=temp_dirs["golden"],
                results_dir=temp_dirs["results"],
            )

    def test_init_same_ports(self, mock_qemu_gdb, temp_dirs):
        """Test FIM initialization with same GDB and QMP ports."""
        with pytest.raises(ValueError, match="must be different"):
            FIM(
                qemu_binary=mock_qemu_gdb["qemu"],
                gdb_binary=mock_qemu_gdb["gdb"],
                gdb_port=5000,
                qmp_port=5000,  # Same as GDB port
                build_dir=temp_dirs["build"],
                golden_dir=temp_dirs["golden"],
                results_dir=temp_dirs["results"],
            )

    def test_init_missing_qemu(self, temp_dirs):
        """Test FIM initialization with missing QEMU binary."""
        with pytest.raises(ValueError, match="QEMU binary not found"):
            FIM(
                qemu_binary="/nonexistent/qemu",
                gdb_binary="/bin/ls",  # Use existing file
                build_dir=temp_dirs["build"],
                golden_dir=temp_dirs["golden"],
                results_dir=temp_dirs["results"],
            )

    def test_init_missing_gdb(self, temp_dirs):
        """Test FIM initialization with missing GDB binary."""
        with pytest.raises(ValueError, match="GDB binary not found"):
            FIM(
                qemu_binary="/bin/ls",  # Use existing file
                gdb_binary="/nonexistent/gdb",
                build_dir=temp_dirs["build"],
                golden_dir=temp_dirs["golden"],
                results_dir=temp_dirs["results"],
            )

    def test_init_creates_directories(self, mock_qemu_gdb, temp_dirs):
        """Test FIM initialization creates output directories."""
        # Remove directories first
        shutil.rmtree(temp_dirs["golden"])
        shutil.rmtree(temp_dirs["results"])

        FIM(
            qemu_binary=mock_qemu_gdb["qemu"],
            gdb_binary=mock_qemu_gdb["gdb"],
            build_dir=temp_dirs["build"],
            golden_dir=temp_dirs["golden"],
            results_dir=temp_dirs["results"],
        )

        assert os.path.exists(temp_dirs["golden"])
        assert os.path.exists(temp_dirs["results"])


class TestFIMGoldenRun:
    """Test FIM golden run execution."""

    @patch("fim.scripts.run_golden.GoldenRunner")
    def test_run_golden_with_explicit_elf(self, mock_runner_class, mock_qemu_gdb, temp_dirs):
        """Test golden run with explicit ELF path."""
        # Create mock ELF file
        elf_path = Path(temp_dirs["build"]) / "test.elf"
        elf_path.touch()

        # Setup mock runner
        mock_runner = Mock()
        mock_runner.run.return_value = Path(temp_dirs["golden"]) / "test"
        mock_runner_class.return_value = mock_runner

        fim = FIM(
            qemu_binary=mock_qemu_gdb["qemu"],
            gdb_binary=mock_qemu_gdb["gdb"],
            build_dir=temp_dirs["build"],
            golden_dir=temp_dirs["golden"],
            results_dir=temp_dirs["results"],
        )

        result = fim.run_golden("test", elf_path=str(elf_path))

        assert result == Path(temp_dirs["golden"]) / "test"
        mock_runner_class.assert_called_once()
        mock_runner.run.assert_called_once()

    @patch("fim.scripts.run_golden.GoldenRunner")
    def test_run_golden_with_default_elf(self, mock_runner_class, mock_qemu_gdb, temp_dirs):
        """Test golden run with default ELF path resolution."""
        # Create mock ELF file in default location: build/<benchmark>/bin/<benchmark>.elf
        benchmark_dir = Path(temp_dirs["build"]) / "hello_world" / "bin"
        benchmark_dir.mkdir(parents=True)
        elf_path = benchmark_dir / "hello_world.elf"
        elf_path.touch()

        # Setup mock runner
        mock_runner = Mock()
        mock_runner.run.return_value = Path(temp_dirs["golden"]) / "hello_world"
        mock_runner_class.return_value = mock_runner

        fim = FIM(
            qemu_binary=mock_qemu_gdb["qemu"],
            gdb_binary=mock_qemu_gdb["gdb"],
            build_dir=temp_dirs["build"],
            golden_dir=temp_dirs["golden"],
            results_dir=temp_dirs["results"],
        )

        result = fim.run_golden("hello_world")

        assert result == Path(temp_dirs["golden"]) / "hello_world"
        mock_runner.run.assert_called_once()

    def test_run_golden_missing_elf(self, mock_qemu_gdb, temp_dirs):
        """Test golden run with missing ELF file."""
        fim = FIM(
            qemu_binary=mock_qemu_gdb["qemu"],
            gdb_binary=mock_qemu_gdb["gdb"],
            build_dir=temp_dirs["build"],
            golden_dir=temp_dirs["golden"],
            results_dir=temp_dirs["results"],
        )

        with pytest.raises(FIMConfigError, match="ELF file not found"):
            fim.run_golden("nonexistent")

    @patch("fim.scripts.run_golden.GoldenRunner")
    @patch("fim.core.fim.load_config")
    def test_run_golden_with_config(self, mock_load_config, mock_runner_class, mock_qemu_gdb, temp_dirs):
        """Test golden run with config file for checkpoint locations."""
        # Create mock ELF and config
        elf_path = Path(temp_dirs["build"]) / "test.elf"
        elf_path.touch()
        config_path = Path(temp_dirs["base"]) / "config.yaml"
        config_path.touch()

        # Mock config loading
        mock_load_config.return_value = {
            "checkpoint_locations": ["main", "compute"],
        }

        # Setup mock runner
        mock_runner = Mock()
        mock_runner.run.return_value = Path(temp_dirs["golden"]) / "test"
        mock_runner_class.return_value = mock_runner

        fim = FIM(
            qemu_binary=mock_qemu_gdb["qemu"],
            gdb_binary=mock_qemu_gdb["gdb"],
            build_dir=temp_dirs["build"],
            golden_dir=temp_dirs["golden"],
            results_dir=temp_dirs["results"],
        )

        fim.run_golden("test", elf_path=str(elf_path), config_path=str(config_path))

        mock_load_config.assert_called_once_with(str(config_path))
        # Verify checkpoint_locations passed to runner
        call_args = mock_runner_class.call_args
        assert call_args[1]["checkpoint_locations"] == ["main", "compute"]

    @patch("fim.scripts.run_golden.GoldenRunner")
    def test_run_golden_execution_error(self, mock_runner_class, mock_qemu_gdb, temp_dirs):
        """Test golden run with execution error."""
        # Create mock ELF file
        elf_path = Path(temp_dirs["build"]) / "test.elf"
        elf_path.touch()

        # Setup mock runner to raise exception
        mock_runner = Mock()
        mock_runner.run.side_effect = RuntimeError("Execution failed")
        mock_runner_class.return_value = mock_runner

        fim = FIM(
            qemu_binary=mock_qemu_gdb["qemu"],
            gdb_binary=mock_qemu_gdb["gdb"],
            build_dir=temp_dirs["build"],
            golden_dir=temp_dirs["golden"],
            results_dir=temp_dirs["results"],
        )

        with pytest.raises(FIMExecutionError, match="Golden run failed"):
            fim.run_golden("test", elf_path=str(elf_path))


class TestFIMCampaign:
    """Test FIM campaign execution."""

    @patch("fim.scripts.run_campaign.CampaignRunner")
    @patch("fim.core.fim.load_config")
    def test_run_campaign_success(self, mock_load_config, mock_runner_class, mock_qemu_gdb, temp_dirs):
        """Test successful campaign execution."""
        # Create golden run directory
        golden_bench = Path(temp_dirs["golden"]) / "quicksort_dmr"
        golden_bench.mkdir()

        # Create config file
        config_path = Path(temp_dirs["base"]) / "config.yaml"
        config_path.touch()

        # Mock config loading
        mock_load_config.return_value = {
            "benchmark": "quicksort_dmr",
            "seed": 42,
            "num_injections": 10,
            "fault_model": "single_bit_flip",
        }

        # Setup mock runner
        mock_runner = Mock()
        mock_runner.run.return_value = "quicksort_dmr_20260203_120000_000000"
        mock_runner_class.return_value = mock_runner

        fim = FIM(
            qemu_binary=mock_qemu_gdb["qemu"],
            gdb_binary=mock_qemu_gdb["gdb"],
            build_dir=temp_dirs["build"],
            golden_dir=temp_dirs["golden"],
            results_dir=temp_dirs["results"],
        )

        campaign_id = fim.run_campaign(str(config_path))

        assert campaign_id == "quicksort_dmr_20260203_120000_000000"
        mock_load_config.assert_called_once_with(str(config_path))
        mock_runner_class.assert_called_once_with(str(config_path))
        mock_runner.run.assert_called_once()

    def test_run_campaign_missing_config(self, mock_qemu_gdb, temp_dirs):
        """Test campaign with missing config file."""
        fim = FIM(
            qemu_binary=mock_qemu_gdb["qemu"],
            gdb_binary=mock_qemu_gdb["gdb"],
            build_dir=temp_dirs["build"],
            golden_dir=temp_dirs["golden"],
            results_dir=temp_dirs["results"],
        )

        with pytest.raises(FIMConfigError, match="Config file not found"):
            fim.run_campaign("/nonexistent/config.yaml")

    @patch("fim.core.fim.load_config")
    def test_run_campaign_missing_golden(self, mock_load_config, mock_qemu_gdb, temp_dirs):
        """Test campaign with missing golden run."""
        # Create config file
        config_path = Path(temp_dirs["base"]) / "config.yaml"
        config_path.touch()

        # Mock config loading
        mock_load_config.return_value = {
            "benchmark": "quicksort_dmr",
            "seed": 42,
            "num_injections": 10,
        }

        fim = FIM(
            qemu_binary=mock_qemu_gdb["qemu"],
            gdb_binary=mock_qemu_gdb["gdb"],
            build_dir=temp_dirs["build"],
            golden_dir=temp_dirs["golden"],
            results_dir=temp_dirs["results"],
        )

        with pytest.raises(FIMConfigError, match="Golden run not found"):
            fim.run_campaign(str(config_path))

    @patch("fim.scripts.run_campaign.CampaignRunner")
    @patch("fim.core.fim.load_config")
    def test_run_campaign_execution_error(self, mock_load_config, mock_runner_class, mock_qemu_gdb, temp_dirs):
        """Test campaign with execution error."""
        # Create golden run directory
        golden_bench = Path(temp_dirs["golden"]) / "quicksort_dmr"
        golden_bench.mkdir()

        # Create config file
        config_path = Path(temp_dirs["base"]) / "config.yaml"
        config_path.touch()

        # Mock config loading
        mock_load_config.return_value = {
            "benchmark": "quicksort_dmr",
            "seed": 42,
            "num_injections": 10,
        }

        # Setup mock runner to raise exception
        mock_runner = Mock()
        mock_runner.run.side_effect = RuntimeError("Campaign failed")
        mock_runner_class.return_value = mock_runner

        fim = FIM(
            qemu_binary=mock_qemu_gdb["qemu"],
            gdb_binary=mock_qemu_gdb["gdb"],
            build_dir=temp_dirs["build"],
            golden_dir=temp_dirs["golden"],
            results_dir=temp_dirs["results"],
        )

        with pytest.raises(FIMExecutionError, match="Campaign failed"):
            fim.run_campaign(str(config_path))


class TestFIMReporting:
    """Test FIM report generation."""

    @patch("fim.analysis.reporter.generate_report")
    def test_generate_report_success(self, mock_gen_report, mock_qemu_gdb, temp_dirs):
        """Test successful report generation."""
        # Create campaign directory
        campaign_id = "quicksort_dmr_20260203_120000_000000"
        campaign_dir = Path(temp_dirs["results"]) / campaign_id
        campaign_dir.mkdir()

        # Mock report generation
        report_path = campaign_dir / "report.html"
        mock_gen_report.return_value = str(report_path)

        fim = FIM(
            qemu_binary=mock_qemu_gdb["qemu"],
            gdb_binary=mock_qemu_gdb["gdb"],
            build_dir=temp_dirs["build"],
            golden_dir=temp_dirs["golden"],
            results_dir=temp_dirs["results"],
        )

        result = fim.generate_report(campaign_id)

        assert result == report_path
        mock_gen_report.assert_called_once()

    def test_generate_report_missing_campaign(self, mock_qemu_gdb, temp_dirs):
        """Test report generation with missing campaign."""
        fim = FIM(
            qemu_binary=mock_qemu_gdb["qemu"],
            gdb_binary=mock_qemu_gdb["gdb"],
            build_dir=temp_dirs["build"],
            golden_dir=temp_dirs["golden"],
            results_dir=temp_dirs["results"],
        )

        with pytest.raises(FIMConfigError, match="Campaign results not found"):
            fim.generate_report("nonexistent_campaign")

    @patch("fim.analysis.reporter.generate_report")
    def test_generate_report_execution_error(self, mock_gen_report, mock_qemu_gdb, temp_dirs):
        """Test report generation with execution error."""
        # Create campaign directory
        campaign_id = "quicksort_dmr_20260203_120000_000000"
        campaign_dir = Path(temp_dirs["results"]) / campaign_id
        campaign_dir.mkdir()

        # Mock report generation to raise exception
        mock_gen_report.side_effect = RuntimeError("Report generation failed")

        fim = FIM(
            qemu_binary=mock_qemu_gdb["qemu"],
            gdb_binary=mock_qemu_gdb["gdb"],
            build_dir=temp_dirs["build"],
            golden_dir=temp_dirs["golden"],
            results_dir=temp_dirs["results"],
        )

        with pytest.raises(FIMExecutionError, match="Report generation failed"):
            fim.generate_report(campaign_id)


class TestFIMCampaignListing:
    """Test campaign listing functionality."""

    def test_list_campaigns_empty(self, mock_qemu_gdb, temp_dirs):
        """Test listing campaigns with no campaigns."""
        fim = FIM(
            qemu_binary=mock_qemu_gdb["qemu"],
            gdb_binary=mock_qemu_gdb["gdb"],
            build_dir=temp_dirs["build"],
            golden_dir=temp_dirs["golden"],
            results_dir=temp_dirs["results"],
        )

        campaigns = fim.list_campaigns()
        assert campaigns == []

    def test_list_campaigns_with_campaigns(self, mock_qemu_gdb, temp_dirs):
        """Test listing campaigns with multiple campaigns."""
        # Create campaign directories with metadata
        campaign1_id = "quicksort_dmr_20260203_120000_000000"
        campaign1_dir = Path(temp_dirs["results"]) / campaign1_id
        campaign1_dir.mkdir()

        metadata1 = {
            "benchmark": "quicksort_dmr",
            "completed_at": "2026-02-03T12:00:00",
            "num_injections": 100,
            "config_path": "fim/configs/quicksort_dmr.yaml",
        }
        with open(campaign1_dir / "metadata.json", "w") as f:
            json.dump(metadata1, f)

        campaign2_id = "hello_world_20260203_130000_000000"
        campaign2_dir = Path(temp_dirs["results"]) / campaign2_id
        campaign2_dir.mkdir()

        metadata2 = {
            "benchmark": "hello_world",
            "completed_at": "2026-02-03T13:00:00",
            "num_injections": 50,
            "config_path": "fim/configs/hello_world.yaml",
        }
        with open(campaign2_dir / "metadata.json", "w") as f:
            json.dump(metadata2, f)

        fim = FIM(
            qemu_binary=mock_qemu_gdb["qemu"],
            gdb_binary=mock_qemu_gdb["gdb"],
            build_dir=temp_dirs["build"],
            golden_dir=temp_dirs["golden"],
            results_dir=temp_dirs["results"],
        )

        campaigns = fim.list_campaigns()

        assert len(campaigns) == 2
        # Should be sorted by timestamp descending (newest first)
        assert campaigns[0]["campaign_id"] == campaign2_id
        assert campaigns[0]["benchmark"] == "hello_world"
        assert campaigns[1]["campaign_id"] == campaign1_id
        assert campaigns[1]["benchmark"] == "quicksort_dmr"

    def test_list_campaigns_missing_metadata(self, mock_qemu_gdb, temp_dirs):
        """Test listing campaigns with missing metadata files."""
        # Create campaign directory without metadata
        campaign_dir = Path(temp_dirs["results"]) / "incomplete_campaign"
        campaign_dir.mkdir()

        fim = FIM(
            qemu_binary=mock_qemu_gdb["qemu"],
            gdb_binary=mock_qemu_gdb["gdb"],
            build_dir=temp_dirs["build"],
            golden_dir=temp_dirs["golden"],
            results_dir=temp_dirs["results"],
        )

        campaigns = fim.list_campaigns()
        # Should skip campaigns without metadata
        assert campaigns == []


class TestFIMContextManager:
    """Test FIM context manager and cleanup."""

    def test_context_manager_success(self, mock_qemu_gdb, temp_dirs):
        """Test FIM context manager with successful execution."""
        with FIM(
            qemu_binary=mock_qemu_gdb["qemu"],
            gdb_binary=mock_qemu_gdb["gdb"],
            build_dir=temp_dirs["build"],
            golden_dir=temp_dirs["golden"],
            results_dir=temp_dirs["results"],
        ) as fim:
            assert isinstance(fim, FIM)

    def test_context_manager_with_exception(self, mock_qemu_gdb, temp_dirs):
        """Test FIM context manager with exception."""
        with pytest.raises(ValueError):
            with FIM(
                qemu_binary=mock_qemu_gdb["qemu"],
                gdb_binary=mock_qemu_gdb["gdb"],
                build_dir=temp_dirs["build"],
                golden_dir=temp_dirs["golden"],
                results_dir=temp_dirs["results"],
            ) as fim:
                raise ValueError("Test exception")

    def test_cleanup_with_active_resources(self, mock_qemu_gdb, temp_dirs):
        """Test cleanup with active QEMU and GDB."""
        fim = FIM(
            qemu_binary=mock_qemu_gdb["qemu"],
            gdb_binary=mock_qemu_gdb["gdb"],
            build_dir=temp_dirs["build"],
            golden_dir=temp_dirs["golden"],
            results_dir=temp_dirs["results"],
        )

        # Mock active resources
        mock_qemu = Mock()
        mock_gdb = Mock()
        fim._active_qemu = mock_qemu
        fim._active_gdb = mock_gdb

        fim.cleanup()

        mock_gdb.disconnect.assert_called_once()
        mock_qemu.stop.assert_called_once()
        assert fim._active_gdb is None
        assert fim._active_qemu is None

    def test_cleanup_with_errors(self, mock_qemu_gdb, temp_dirs):
        """Test cleanup handles errors gracefully."""
        fim = FIM(
            qemu_binary=mock_qemu_gdb["qemu"],
            gdb_binary=mock_qemu_gdb["gdb"],
            build_dir=temp_dirs["build"],
            golden_dir=temp_dirs["golden"],
            results_dir=temp_dirs["results"],
        )

        # Mock active resources that raise errors
        mock_qemu = Mock()
        mock_qemu.stop.side_effect = RuntimeError("Stop failed")
        mock_gdb = Mock()
        mock_gdb.disconnect.side_effect = RuntimeError("Disconnect failed")
        fim._active_qemu = mock_qemu
        fim._active_gdb = mock_gdb

        # Should not raise exception
        fim.cleanup()

        assert fim._active_gdb is None
        assert fim._active_qemu is None


class TestConvenienceFunctions:
    """Test convenience functions."""

    def test_create_fim(self, mock_qemu_gdb, temp_dirs):
        """Test create_fim convenience function."""
        fim = create_fim(
            qemu_binary=mock_qemu_gdb["qemu"],
            gdb_binary=mock_qemu_gdb["gdb"],
            build_dir=temp_dirs["build"],
            golden_dir=temp_dirs["golden"],
            results_dir=temp_dirs["results"],
        )

        assert isinstance(fim, FIM)
        assert fim.qemu_binary == mock_qemu_gdb["qemu"]
