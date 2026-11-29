# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Checkpoint Manager for QEMU snapshot operations.

This module provides checkpoint management for fault injection campaigns,
wrapping QEMU's savevm/loadvm operations with directory structure management.
Fast state restoration from checkpoints dramatically reduces campaign execution time.
"""

import json
from pathlib import Path
from typing import List, Dict, Optional, Any
from datetime import datetime

from fim.core.qemu_controller import QEMUController, QMPError
from fim.utils.logger import get_logger


logger = get_logger("fim.core.checkpoint")


class CheckpointError(Exception):
    """Base exception for checkpoint operations."""
    pass


class CheckpointNotFoundError(CheckpointError):
    """Raised when a requested checkpoint does not exist."""
    pass


class CheckpointManager:
    """
    Manages QEMU VM checkpoints (snapshots) for fault injection campaigns.

    The CheckpointManager coordinates QEMU savevm/loadvm operations and manages
    checkpoint metadata storage. Checkpoints are stored in golden/<benchmark>/checkpoints/
    directory with accompanying metadata in JSON format.

    Attributes:
        qemu: QEMUController instance for snapshot operations.
        checkpoint_dir: Directory where checkpoint metadata is stored.

    Example:
        >>> qemu = QEMUController(...)
        >>> qemu.start()
        >>> manager = CheckpointManager(qemu, "quicksort_dmr")
        >>> manager.create_checkpoint("main_entry", pc=0x80000100)
        >>> # ... do work ...
        >>> manager.restore_checkpoint("main_entry")
    """

    METADATA_FILENAME = "checkpoints.json"

    def __init__(self, qemu: QEMUController, benchmark_name: str,
                 base_dir: str = "golden", checkpoint_dir: Optional[str] = None):
        """
        Initialize checkpoint manager.

        Args:
            qemu: QEMUController instance (must be started).
            benchmark_name: Benchmark name for checkpoint directory.
            base_dir: Base directory for golden runs (default: "golden").
            checkpoint_dir: The exact directory of the checkpoints, when the
                caller knows it (a published Checkpoint). Overrides
                base_dir/<benchmark>/checkpoints.

        Raises:
            ValueError: If qemu is None or benchmark_name is empty.
            CheckpointError: If checkpoint directory cannot be created.
        """
        if qemu is None:
            raise ValueError("QEMUController instance is required")
        if not benchmark_name or not isinstance(benchmark_name, str):
            raise ValueError("Benchmark name must be a non-empty string")

        self.qemu = qemu
        self.benchmark_name = benchmark_name
        self.base_dir = Path(base_dir)

        # Construct checkpoint directory path
        self.checkpoint_dir = (Path(checkpoint_dir) if checkpoint_dir
                               else self.base_dir / benchmark_name / "checkpoints")

        # Create directory structure if it doesn't exist
        try:
            self.checkpoint_dir.mkdir(parents=True, exist_ok=True)
            logger.info(f"Checkpoint directory: {self.checkpoint_dir}")
        except OSError as e:
            raise CheckpointError(f"Failed to create checkpoint directory: {e}") from e

        # Metadata file path
        self._metadata_file = self.checkpoint_dir / self.METADATA_FILENAME

        # Load existing metadata or initialize empty
        self._metadata: Dict[str, Dict[str, Any]] = self._load_metadata()

    def _load_metadata(self) -> Dict[str, Dict[str, Any]]:
        """
        Load checkpoint metadata from JSON file.

        Returns:
            Dictionary mapping checkpoint names to metadata.
        """
        if not self._metadata_file.exists():
            return {}

        try:
            with open(self._metadata_file, 'r', encoding='utf-8') as f:
                return json.load(f)
        except (json.JSONDecodeError, IOError) as e:
            logger.warning(f"Failed to load checkpoint metadata: {e}")
            return {}

    def _save_metadata(self) -> None:
        """
        Save checkpoint metadata to JSON file.

        Raises:
            CheckpointError: If metadata cannot be saved.
        """
        try:
            with open(self._metadata_file, 'w', encoding='utf-8') as f:
                json.dump(self._metadata, f, indent=2)
        except IOError as e:
            raise CheckpointError(f"Failed to save checkpoint metadata: {e}") from e

    def create_checkpoint(self, name: str, **kwargs) -> None:
        """
        Create a QEMU VM checkpoint with the given name.

        This saves the complete VM state (CPU registers, memory, device state)
        using QEMU's savevm command. Metadata about the checkpoint is stored
        alongside for later reference.

        Args:
            name: Unique checkpoint name (e.g., "main_entry", "loop_start").
            **kwargs: Additional metadata to store (e.g., pc=0x80000100,
                     instruction_count=1000, description="Entry to main function").

        Raises:
            ValueError: If name is empty or invalid.
            CheckpointError: If checkpoint creation fails or name already exists.

        Example:
            >>> manager.create_checkpoint("main", pc=0x80000100, desc="Main entry")
        """
        if not name or not isinstance(name, str):
            raise ValueError("Checkpoint name must be a non-empty string")

        # Check for name collision
        if name in self._metadata:
            raise CheckpointError(f"Checkpoint '{name}' already exists")

        # Validate QEMU is running
        if not self.qemu.is_running():
            raise CheckpointError("QEMU is not running, cannot create checkpoint")

        logger.info(f"Creating checkpoint: {name}")

        # Create QEMU snapshot
        try:
            self.qemu.savevm(name)
        except QMPError as e:
            raise CheckpointError(f"Failed to create checkpoint '{name}': {e}") from e

        # Store metadata
        metadata = {
            "name": name,
            "created_at": datetime.now().isoformat(),
            "benchmark": self.benchmark_name,
        }
        metadata.update(kwargs)

        self._metadata[name] = metadata
        self._save_metadata()

        logger.info(f"Checkpoint '{name}' created successfully")

    def restore_checkpoint(self, name: str) -> Dict[str, Any]:
        """
        Restore QEMU VM state from a named checkpoint.

        This restores the complete VM state from a previously created checkpoint,
        effectively rewinding execution to the checkpoint's state.

        Args:
            name: Checkpoint name to restore.

        Returns:
            Checkpoint metadata dictionary.

        Raises:
            CheckpointNotFoundError: If checkpoint does not exist.
            CheckpointError: If restoration fails.

        Example:
            >>> metadata = manager.restore_checkpoint("main")
            >>> print(f"Restored to PC: {metadata.get('pc', 'unknown')}")
        """
        if name not in self._metadata:
            raise CheckpointNotFoundError(
                f"Checkpoint '{name}' does not exist. "
                f"Available: {list(self._metadata.keys())}"
            )

        # Validate QEMU is running
        if not self.qemu.is_running():
            raise CheckpointError("QEMU is not running, cannot restore checkpoint")

        logger.info(f"Restoring checkpoint: {name}")

        # Restore QEMU snapshot
        try:
            self.qemu.loadvm(name)
        except QMPError as e:
            raise CheckpointError(f"Failed to restore checkpoint '{name}': {e}") from e

        logger.info(f"Checkpoint '{name}' restored successfully")
        return self._metadata[name].copy()

    def list_checkpoints(self) -> List[str]:
        """
        List all available checkpoint names.

        Returns:
            List of checkpoint names in creation order.

        Example:
            >>> checkpoints = manager.list_checkpoints()
            >>> print(f"Available checkpoints: {checkpoints}")
        """
        return list(self._metadata.keys())

    def get_checkpoint_info(self, name: str) -> Dict[str, Any]:
        """
        Get metadata for a specific checkpoint.

        Args:
            name: Checkpoint name.

        Returns:
            Dictionary containing checkpoint metadata.

        Raises:
            CheckpointNotFoundError: If checkpoint does not exist.

        Example:
            >>> info = manager.get_checkpoint_info("main")
            >>> print(f"Created: {info['created_at']}, PC: {info.get('pc')}")
        """
        if name not in self._metadata:
            raise CheckpointNotFoundError(f"Checkpoint '{name}' does not exist")

        return self._metadata[name].copy()

    def delete_checkpoint(self, name: str) -> None:
        """
        Delete a checkpoint and its metadata.

        Note: This only removes the metadata; QEMU snapshot files are managed
        internally by QEMU and not directly accessible.

        Args:
            name: Checkpoint name to delete.

        Raises:
            CheckpointNotFoundError: If checkpoint does not exist.
            CheckpointError: If deletion fails.

        Example:
            >>> manager.delete_checkpoint("old_checkpoint")
        """
        if name not in self._metadata:
            raise CheckpointNotFoundError(f"Checkpoint '{name}' does not exist")

        logger.info(f"Deleting checkpoint: {name}")

        # QEMU doesn't provide direct snapshot deletion via QMP
        # We can only remove the metadata entry
        # The actual snapshot remains in QEMU's internal storage

        del self._metadata[name]
        self._save_metadata()

        logger.warning(
            f"Checkpoint '{name}' metadata deleted. "
            "Note: QEMU snapshot file remains in internal storage."
        )

    def checkpoint_exists(self, name: str) -> bool:
        """
        Check if a checkpoint exists.

        Args:
            name: Checkpoint name to check.

        Returns:
            True if checkpoint exists, False otherwise.

        Example:
            >>> if manager.checkpoint_exists("main"):
            ...     manager.restore_checkpoint("main")
        """
        return name in self._metadata

    def clear_all_checkpoints(self) -> None:
        """
        Clear all checkpoint metadata.

        This removes all metadata entries but does not affect QEMU's internal
        snapshot storage.

        Raises:
            CheckpointError: If metadata cannot be cleared.
        """
        logger.warning("Clearing all checkpoint metadata")
        self._metadata.clear()
        self._save_metadata()

    def get_checkpoint_count(self) -> int:
        """
        Get the total number of checkpoints.

        Returns:
            Number of checkpoints.
        """
        return len(self._metadata)

    def __repr__(self) -> str:
        """String representation."""
        return (
            f"CheckpointManager(benchmark={self.benchmark_name}, "
            f"checkpoints={len(self._metadata)}, "
            f"dir={self.checkpoint_dir})"
        )
