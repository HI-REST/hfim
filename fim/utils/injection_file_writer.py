# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
InjectionFileWriter - Per-injection file output for hierarchical results structure.

This module provides a dedicated class for writing per-injection files in the
hierarchical directory structure. It separates file I/O concerns from campaign
logic and provides consistent JSON formatting for all output files.
"""

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional
from datetime import datetime

from fim.utils.logger import get_logger


class InjectionFileWriterError(Exception):
    """Base exception for InjectionFileWriter errors."""
    pass


class InjectionFileWriter:
    """
    Handles writing per-injection files in hierarchical directory structure.

    Creates injection-specific directories (injections/001/, injections/002/, etc.)
    and writes debug/trace output files based on configuration:
    - output.txt: raw UART output (when enabled)
    - state.json: observable state at program end (when enabled)
    - registers.json: CPU register dump (when enabled)

    Note: fault.json and result.json were removed (task-066) because all fault
    and result data is already captured in injections.csv and metadata.json.

    Example:
        >>> config = {
        ...     'save_per_injection': True,
        ...     'save_uart_output': True,
        ...     'save_register_dump': False,
        ...     'save_observable_state': True
        ... }
        >>> writer = InjectionFileWriter('/path/to/results', config)
        >>> writer.write_output(1, uart_output_string)
        >>> writer.write_state(1, observable_state_object)
    """

    # Maximum injection ID supported (4 digits: 0001-9999)
    MAX_INJECTION_ID = 9999

    # Padding width for injection IDs
    ID_PADDING = 4

    def __init__(self, results_dir: str, config: Dict[str, Any]):
        """
        Initialize InjectionFileWriter.

        Args:
            results_dir: Base directory for campaign results.
            config: Results configuration dict with save options.
                   Expected keys: save_per_injection, save_uart_output,
                                 save_register_dump, save_observable_state

        Raises:
            InjectionFileWriterError: If configuration is invalid.
        """
        from fim.core.results_view import ResultsSpec, results_section
        self.results_dir = Path(results_dir)
        self.config = config
        self.logger = get_logger("fim.utils.injection_file_writer")

        # A ResultsSpec, or a results: section that is
        # validated here and read through one.
        if isinstance(config, ResultsSpec):
            spec = config
        else:
            try:
                spec = results_section(config)
            except TypeError as e:
                raise InjectionFileWriterError(str(e)) from e
        self.save_per_injection = spec.save_per_injection
        self.save_uart_output = spec.save_uart_output
        self.save_register_dump = spec.save_register_dump
        self.save_observable_state = spec.save_observable_state

        # Create base injections directory if needed
        if self.save_per_injection:
            self.injections_dir = self.results_dir / "injections"
            self.injections_dir.mkdir(parents=True, exist_ok=True)
            self.logger.debug(f"Initialized InjectionFileWriter: {self.injections_dir}")

    def _get_injection_dir(self, injection_id: int) -> Path:
        """
        Get directory path for specific injection with zero-padded ID.

        Args:
            injection_id: Injection ID (1-based).

        Returns:
            Path object for injection directory.

        Raises:
            InjectionFileWriterError: If injection_id is out of range.
        """
        if injection_id < 1 or injection_id > self.MAX_INJECTION_ID:
            raise InjectionFileWriterError(
                f"Injection ID must be between 1 and {self.MAX_INJECTION_ID}, got {injection_id}"
            )

        # Zero-pad injection ID (0001, 0002, ..., 9999)
        padded_id = str(injection_id).zfill(self.ID_PADDING)
        return self.injections_dir / padded_id

    def _ensure_injection_dir(self, injection_id: int) -> Path:
        """
        Ensure injection directory exists.

        Args:
            injection_id: Injection ID (1-based).

        Returns:
            Path object for injection directory.

        Raises:
            InjectionFileWriterError: If directory creation fails.
        """
        injection_dir = self._get_injection_dir(injection_id)

        try:
            injection_dir.mkdir(parents=True, exist_ok=True)
            return injection_dir
        except OSError as e:
            raise InjectionFileWriterError(
                f"Failed to create injection directory {injection_dir}: {e}"
            )

    def _write_json_file(self, filepath: Path, data: Dict[str, Any]) -> None:
        """
        Write data to JSON file with consistent formatting.

        Args:
            filepath: Path to output file.
            data: Dictionary to serialize.

        Raises:
            InjectionFileWriterError: If write fails.
        """
        try:
            with open(filepath, 'w') as f:
                json.dump(data, f, indent=2)
        except (OSError, TypeError, ValueError) as e:
            raise InjectionFileWriterError(f"Failed to write {filepath}: {e}")

    def _write_text_file(self, filepath: Path, content: str) -> None:
        """
        Write text content to file.

        Args:
            filepath: Path to output file.
            content: String content to write.

        Raises:
            InjectionFileWriterError: If write fails.
        """
        try:
            with open(filepath, 'w') as f:
                f.write(content)
        except OSError as e:
            raise InjectionFileWriterError(f"Failed to write {filepath}: {e}")

    # NOTE: write_fault() and write_result() methods removed in task-066.
    # All fault and result data is captured in injections.csv and metadata.json.
    # Per-injection directories now contain only debug/trace files:
    # - output.txt (UART output)
    # - state.json (observable state)
    # - registers.json (register dump)

    def write_output(self, injection_id: int, uart_output: str) -> None:
        """
        Write output.txt with raw UART output (when enabled).

        Args:
            injection_id: Injection ID (1-based).
            uart_output: Raw UART output string.

        Raises:
            InjectionFileWriterError: If write fails.
        """
        if not self.save_per_injection or not self.save_uart_output:
            return

        injection_dir = self._ensure_injection_dir(injection_id)
        filepath = injection_dir / "output.txt"

        self._write_text_file(filepath, uart_output)
        self.logger.debug(f"Wrote output.txt for injection {injection_id}")

    def write_state(self, injection_id: int, observable_state: Any, state_match: Optional[bool] = None) -> None:
        """
        Write state.json with observable state at program end (when enabled and state differs from golden).

        Following SOFIA's approach, state.json is only saved when the observable state
        differs from golden (SDC). Golden run saves the full reference state in
        golden/benchmark/observable_state.json. For masked outcomes the state is
        identical to golden (no point saving), for timeout/crash the state wasn't captured.

        Args:
            injection_id: Injection ID (1-based).
            observable_state: ObservableState object with to_dict() method.
            state_match: Optional boolean indicating if state matches golden.
                        True=match (MASKED), False=mismatch (SDC), None=not compared yet.
                        Only writes state.json when state_match=False.

        Raises:
            InjectionFileWriterError: If write fails or state has no to_dict().
        """
        if not self.save_per_injection or not self.save_observable_state:
            return

        # ObservableState may be None if capture failed
        if observable_state is None:
            self.logger.debug(f"Skipping state.json for injection {injection_id} (state is None)")
            return

        # Smart state.json (task-067): Only save full variable dump for SDC outcomes
        # This provides ~95% disk savings (only SDC injections get state dumps)
        if state_match is True:
            # State matches golden (MASKED) - no need to save duplicate data
            self.logger.debug(f"Skipping state.json for injection {injection_id} (state matches golden)")
            return
        elif state_match is None:
            # State comparison not performed yet (e.g., called before classification)
            # or state was not captured (timeout/crash). Don't write.
            self.logger.debug(f"Skipping state.json for injection {injection_id} (state_match is None)")
            return
        # state_match == False: SDC detected, save full state for debugging

        injection_dir = self._ensure_injection_dir(injection_id)
        filepath = injection_dir / "state.json"

        # Convert ObservableState to dict
        if not hasattr(observable_state, 'to_dict'):
            raise InjectionFileWriterError(
                f"observable_state must have to_dict() method, got {type(observable_state)}"
            )

        try:
            state_dict = observable_state.to_dict()
            self._write_json_file(filepath, state_dict)
            self.logger.debug(f"Wrote state.json for injection {injection_id} (SDC: state differs from golden)")
        except Exception as e:
            raise InjectionFileWriterError(
                f"Failed to serialize observable state for injection {injection_id}: {e}"
            )

    def write_registers(self, injection_id: int, register_dump: Dict[str, Any]) -> None:
        """
        Write registers.json with CPU register dump (when enabled).

        Expected register_dump fields:
        - pc: int (program counter)
        - one int per general-purpose register, by its name on the architecture
          (x0-x31 on RISC-V; x0-x30, sp on AArch64; r0-r15 on Arm)
        - capture_point: str (e.g., "injection", "final")
        - timestamp: str (ISO format)

        Args:
            injection_id: Injection ID (1-based).
            register_dump: Dictionary containing register values.

        Raises:
            InjectionFileWriterError: If write fails.
        """
        if not self.save_per_injection or not self.save_register_dump:
            return

        injection_dir = self._ensure_injection_dir(injection_id)
        filepath = injection_dir / "registers.json"

        # Format register values as hex strings if they're integers
        formatted_dump = {}
        for key, value in register_dump.items():
            if isinstance(value, int):
                formatted_dump[key] = f"0x{value:016x}"  # 64-bit hex (16 digits)
            else:
                formatted_dump[key] = value

        self._write_json_file(filepath, formatted_dump)
        self.logger.debug(f"Wrote registers.json for injection {injection_id}")

    def get_injection_dir_path(self, injection_id: int) -> Optional[str]:
        """
        Get the string path for an injection directory.

        Args:
            injection_id: Injection ID (1-based).

        Returns:
            String path to injection directory, or None if save_per_injection is False.
        """
        if not self.save_per_injection:
            return None

        try:
            return str(self._get_injection_dir(injection_id))
        except InjectionFileWriterError:
            return None
