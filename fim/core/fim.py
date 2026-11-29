#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT
"""
FIM - Fault Injection Manager Main Controller.

The FIM class provides a high-level Python API that coordinates all components:
QEMU, GDB, checkpoints, fault models, and campaigns. It serves as the central
orchestrator for the fault injection framework.

Example usage:
    # Context manager approach (recommended)
    with FIM() as fim:
        fim.run_golden('hello_world')
        campaign_id = fim.run_campaign('fim/configs/quicksort_dmr.yaml')
        fim.generate_report(campaign_id)

    # Manual approach
    fim = FIM()
    try:
        fim.run_golden('hello_world')
        campaign_id = fim.run_campaign('fim/configs/quicksort_dmr.yaml')
    finally:
        fim.cleanup()
"""

import json
import logging
import os
import shutil
import sys
from pathlib import Path
from typing import Optional, Dict, Any, List
from datetime import datetime

from fim.core import QEMUController, GDBController, CheckpointManager
from fim.campaigns import RegisterCampaign, MemoryCampaign
from fim.campaigns.campaign_view import campaign_spec
from fim.analysis import GoldenComparator, OutcomeClassifier
from fim.utils import get_logger, initialize_logging, ELFParser
from fim.utils.config import load_config, ConfigError


# Constants
# Resolved per machine, in this order: the environment, then the simulator
# package (hfim-sim-qemu ships the binaries and names them in its
# manifest), then whatever is on PATH. These were absolute paths into one
# developer's home directory, which broke every other machine.
def _default_binary(env_var: str, manifest_key: str, fallback: str) -> str:
    from fim.core.machine_binding import default_binary
    return default_binary(env_var, manifest_key, fallback)


DEFAULT_QEMU = _default_binary("FIM_QEMU_BINARY", "qemu", "qemu-system-riscv64")
DEFAULT_GDB = _default_binary("FIM_GDB_BINARY", "gdb", "gdb-multiarch")
DEFAULT_GDB_PORT = 1234
DEFAULT_QMP_PORT = 4444
DEFAULT_TIMEOUT = 60
DEFAULT_BUILD_DIR = "build"
DEFAULT_GOLDEN_DIR = "golden"
DEFAULT_RESULTS_DIR = "results"


class FIMError(Exception):
    """Base exception for FIM operations."""
    pass


class FIMConfigError(FIMError):
    """Configuration error in FIM operations."""
    pass


class FIMExecutionError(FIMError):
    """Execution error in FIM operations."""
    pass


class FIM:
    """
    Main FIM Controller class.

    Provides a high-level API for fault injection management, coordinating
    all components including QEMU, GDB, checkpoints, campaigns, and analysis.

    Attributes:
        qemu_binary: Path to QEMU executable.
        gdb_binary: Path to GDB executable.
        gdb_port: TCP port for GDB server.
        qmp_port: TCP port for QMP socket.
        build_dir: Directory containing compiled ELF binaries.
        golden_dir: Directory for golden run reference data.
        results_dir: Directory for campaign results.
        logger: Logger instance for FIM operations.
    """

    def __init__(
        self,
        qemu_binary: str = DEFAULT_QEMU,
        gdb_binary: str = DEFAULT_GDB,
        gdb_port: int = DEFAULT_GDB_PORT,
        qmp_port: int = DEFAULT_QMP_PORT,
        build_dir: str = DEFAULT_BUILD_DIR,
        golden_dir: str = DEFAULT_GOLDEN_DIR,
        results_dir: str = DEFAULT_RESULTS_DIR,
        log_level: str = "INFO",
    ):
        """
        Initialize FIM controller.

        Args:
            qemu_binary: Path to QEMU executable.
            gdb_binary: Path to GDB executable.
            gdb_port: TCP port for GDB server (default: 1234).
            qmp_port: TCP port for QMP socket (default: 4444).
            build_dir: Directory containing ELF binaries (default: "build").
            golden_dir: Directory for golden run data (default: "golden").
            results_dir: Directory for campaign results (default: "results").
            log_level: Logging level (default: "INFO").

        Raises:
            ValueError: If ports are invalid or binary paths don't exist.
        """
        # Validate ports
        if not (1024 <= gdb_port <= 65535):
            raise ValueError(f"Invalid GDB port: {gdb_port} (must be 1024-65535)")
        if not (1024 <= qmp_port <= 65535):
            raise ValueError(f"Invalid QMP port: {qmp_port} (must be 1024-65535)")
        if gdb_port == qmp_port:
            raise ValueError("GDB port and QMP port must be different")

        # Validate binary paths exist
        if not os.path.exists(qemu_binary):
            raise ValueError(f"QEMU binary not found: {qemu_binary}")
        if not os.path.exists(gdb_binary):
            raise ValueError(f"GDB binary not found: {gdb_binary}")

        self.qemu_binary = qemu_binary
        self.gdb_binary = gdb_binary
        self.gdb_port = gdb_port
        self.qmp_port = qmp_port
        self.build_dir = Path(build_dir)
        self.golden_dir = Path(golden_dir)
        self.results_dir = Path(results_dir)

        # Initialize logging
        # Convert string log level to logging constant
        numeric_level = getattr(logging, log_level.upper(), logging.INFO)
        initialize_logging(level=numeric_level)
        self.logger = get_logger("fim")

        # Create output directories if they don't exist
        self.golden_dir.mkdir(parents=True, exist_ok=True)
        self.results_dir.mkdir(parents=True, exist_ok=True)

        # Track active resources for cleanup
        self._active_qemu: Optional[QEMUController] = None
        self._active_gdb: Optional[GDBController] = None

        self.logger.info("FIM controller initialized")
        self.logger.debug(f"QEMU: {self.qemu_binary}")
        self.logger.debug(f"GDB: {self.gdb_binary}")
        self.logger.debug(f"Ports: GDB={self.gdb_port}, QMP={self.qmp_port}")

    def run_golden(
        self,
        benchmark: str,
        elf_path: Optional[str] = None,
        config_path: Optional[str] = None,
        timeout: int = DEFAULT_TIMEOUT,
        checkpoint_locations: Optional[List[str]] = None,
    ) -> Path:
        """
        Execute golden run for a benchmark.

        Runs the benchmark without faults to capture reference data:
        - Expected UART output (expected_output.txt)
        - Execution trace with PC values (trace.json)
        - Checkpoints at specified locations

        Args:
            benchmark: Name of the benchmark (e.g., "hello_world").
            elf_path: Path to ELF binary (default: build/<benchmark>/<benchmark>.elf).
            config_path: Optional campaign config for checkpoint locations.
            timeout: Execution timeout in seconds (default: 60).
            checkpoint_locations: List of function names for checkpoints.

        Returns:
            Path to golden run output directory.

        Raises:
            FIMConfigError: If benchmark or ELF not found.
            FIMExecutionError: If golden run fails.
        """
        self.logger.info("=" * 80)
        self.logger.info(f"GOLDEN RUN: {benchmark}")
        self.logger.info("=" * 80)

        # Resolve ELF path
        if elf_path is None:
            elf_path = self.build_dir / benchmark / "bin" / f"{benchmark}.elf"
        else:
            elf_path = Path(elf_path)

        if not elf_path.exists():
            raise FIMConfigError(f"ELF file not found: {elf_path}")

        # Load checkpoint locations from config if provided
        if config_path and checkpoint_locations is None:
            try:
                config = load_config(config_path)
                checkpoint_locations = list(campaign_spec(config).checkpoint_locations)
                self.logger.info(f"Loaded checkpoint locations from config: {checkpoint_locations}")
            except ConfigError as e:
                raise FIMConfigError(f"Failed to load config: {e}") from e

        checkpoint_locations = checkpoint_locations or []

        # Import GoldenRunner here to avoid circular dependency
        from fim.scripts.run_golden import GoldenRunner

        try:
            runner = GoldenRunner(
                benchmark=benchmark,
                elf_path=str(elf_path),
                output_dir=str(self.golden_dir),
                qemu_binary=self.qemu_binary,
                gdb_binary=self.gdb_binary,
                gdb_port=self.gdb_port,
                qmp_port=self.qmp_port,
                timeout=timeout,
                checkpoint_locations=checkpoint_locations,
                config_path=config_path,
            )

            golden_dir = runner.run()
            self.logger.info(f"Golden run completed: {golden_dir}")
            return Path(golden_dir)

        except Exception as e:
            raise FIMExecutionError(f"Golden run failed: {e}") from e

    def run_campaign(
        self,
        config_path: str,
        comparison_mode: str = "normalized",
    ) -> str:
        """
        Execute fault injection campaign.

        Runs N fault injections based on campaign configuration, classifies
        outcomes, and saves results to CSV.

        Args:
            config_path: Path to campaign configuration YAML file.
            comparison_mode: Output comparison mode - "strict" or "normalized" (default).

        Returns:
            Campaign ID string (e.g., "quicksort_dmr_20260203_120530_123456").

        Raises:
            FIMConfigError: If config is invalid or golden run missing.
            FIMExecutionError: If campaign execution fails.
        """
        self.logger.info("=" * 80)
        self.logger.info("FAULT INJECTION CAMPAIGN")
        self.logger.info("=" * 80)

        if not os.path.exists(config_path):
            raise FIMConfigError(f"Config file not found: {config_path}")

        # Load and validate configuration
        try:
            config = load_config(config_path)
        except ConfigError as e:
            raise FIMConfigError(f"Invalid config: {e}") from e

        spec = campaign_spec(config)
        benchmark = spec.benchmark
        self.logger.info(f"Configuration: {config_path}")
        self.logger.info(f"Benchmark: {benchmark}")
        self.logger.info(f"Injections: {spec.num_injections}")
        self.logger.info(f"Seed: {spec.seed}")

        # Verify golden run exists
        golden_path = self.golden_dir / benchmark
        if not golden_path.exists():
            raise FIMConfigError(
                f"Golden run not found for benchmark '{benchmark}'. "
                f"Run golden run first: fim.run_golden('{benchmark}')"
            )

        # Import CampaignRunner here to avoid circular dependency
        from fim.scripts.run_campaign import CampaignRunner

        try:
            runner = CampaignRunner(config_path)
            campaign_id = runner.run()

            self.logger.info("=" * 80)
            self.logger.info(f"Campaign completed: {campaign_id}")
            self.logger.info(f"Results: {self.results_dir / campaign_id}")
            self.logger.info("=" * 80)

            return campaign_id

        except Exception as e:
            raise FIMExecutionError(f"Campaign failed: {e}") from e

    def generate_report(
        self,
        campaign_id: str,
        output_path: Optional[str] = None,
    ) -> Path:
        """
        Generate HTML report from campaign results.

        Creates an HTML report with outcome statistics, pie chart, and
        top SDC-causing injection points.

        Args:
            campaign_id: Campaign ID string.
            output_path: Optional output path (default: results/<campaign_id>/report.html).

        Returns:
            Path to generated HTML report.

        Raises:
            FIMConfigError: If campaign results not found.
            FIMExecutionError: If report generation fails.
        """
        self.logger.info(f"Generating report for campaign: {campaign_id}")

        # Verify campaign results exist
        campaign_dir = self.results_dir / campaign_id
        if not campaign_dir.exists():
            raise FIMConfigError(f"Campaign results not found: {campaign_dir}")

        # Import generate_report here to avoid circular dependency
        from fim.analysis.reporter import generate_report

        try:
            if output_path is None:
                output_path = campaign_dir / "report.html"

            report_path = generate_report(str(campaign_dir), str(output_path))
            self.logger.info(f"Report generated: {report_path}")

            return Path(report_path)

        except Exception as e:
            raise FIMExecutionError(f"Report generation failed: {e}") from e

    def list_campaigns(self) -> List[Dict[str, Any]]:
        """
        List all completed campaigns.

        Returns:
            List of campaign metadata dictionaries with keys:
            - campaign_id: Campaign identifier
            - benchmark: Benchmark name
            - timestamp: Campaign execution time
            - num_injections: Total number of injections
            - config_path: Original config file path

        Raises:
            FIMError: If results directory is inaccessible.
        """
        campaigns = []

        try:
            if not self.results_dir.exists():
                return campaigns

            for campaign_dir in self.results_dir.iterdir():
                if not campaign_dir.is_dir():
                    continue

                metadata_path = campaign_dir / "metadata.json"
                if not metadata_path.exists():
                    continue

                try:
                    with open(metadata_path, "r") as f:
                        metadata = json.load(f)

                    campaigns.append({
                        "campaign_id": campaign_dir.name,
                        "benchmark": metadata.get("benchmark", "unknown"),
                        "timestamp": metadata.get("completed_at", "unknown"),
                        "num_injections": metadata.get("num_injections", 0),
                        "config_path": metadata.get("config_path", "unknown"),
                    })
                except (json.JSONDecodeError, OSError) as e:
                    self.logger.warning(f"Failed to load metadata for {campaign_dir.name}: {e}")
                    continue

            # Sort by timestamp descending (newest first)
            campaigns.sort(key=lambda x: x["timestamp"], reverse=True)

            return campaigns

        except OSError as e:
            raise FIMError(f"Failed to list campaigns: {e}") from e

    def cleanup(self) -> None:
        """
        Clean up active resources.

        Stops any running QEMU/GDB processes and releases resources.
        Called automatically when using context manager.
        """
        if self._active_gdb:
            try:
                self._active_gdb.disconnect()
                self.logger.debug("GDB disconnected")
            except Exception as e:
                self.logger.warning(f"Error disconnecting GDB: {e}")
            finally:
                self._active_gdb = None

        if self._active_qemu:
            try:
                self._active_qemu.stop()
                self.logger.debug("QEMU stopped")
            except Exception as e:
                self.logger.warning(f"Error stopping QEMU: {e}")
            finally:
                self._active_qemu = None

    def __enter__(self):
        """Context manager entry."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager exit with automatic cleanup."""
        self.cleanup()
        return False  # Don't suppress exceptions


# Convenience function for quick access
def create_fim(**kwargs) -> FIM:
    """
    Create and initialize a FIM controller instance.

    Args:
        **kwargs: Arguments passed to FIM constructor.

    Returns:
        Initialized FIM instance.
    """
    return FIM(**kwargs)
