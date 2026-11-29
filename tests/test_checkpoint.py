# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Tests for CheckpointManager (QEMU snapshot management).
"""

import json
import pytest
import tempfile
import shutil
from pathlib import Path
from unittest.mock import Mock, patch, MagicMock

from fim.core.checkpoint import CheckpointManager, CheckpointError, CheckpointNotFoundError
from fim.core.qemu_controller import QMPError


class TestCheckpointManagerInit:
    """Test CheckpointManager initialization."""

    def test_init_valid(self):
        """Test valid initialization."""
        qemu = Mock()
        with tempfile.TemporaryDirectory() as tmpdir:
            manager = CheckpointManager(qemu, "test_bench", base_dir=tmpdir)

            assert manager.qemu == qemu
            assert manager.benchmark_name == "test_bench"
            assert manager.base_dir == Path(tmpdir)
            assert manager.checkpoint_dir == Path(tmpdir) / "test_bench" / "checkpoints"
            assert manager.checkpoint_dir.exists()

    def test_init_none_qemu(self):
        """Test initialization with None QEMU controller."""
        with pytest.raises(ValueError, match="QEMUController instance is required"):
            CheckpointManager(None, "test_bench")

    def test_init_empty_benchmark_name(self):
        """Test initialization with empty benchmark name."""
        qemu = Mock()
        with pytest.raises(ValueError, match="Benchmark name must be a non-empty string"):
            CheckpointManager(qemu, "")

    def test_init_invalid_benchmark_name(self):
        """Test initialization with non-string benchmark name."""
        qemu = Mock()
        with pytest.raises(ValueError, match="Benchmark name must be a non-empty string"):
            CheckpointManager(qemu, 123)

    def test_init_creates_directory_structure(self):
        """Test that initialization creates proper directory structure."""
        qemu = Mock()
        with tempfile.TemporaryDirectory() as tmpdir:
            manager = CheckpointManager(qemu, "test_bench", base_dir=tmpdir)

            expected_dir = Path(tmpdir) / "test_bench" / "checkpoints"
            assert expected_dir.exists()
            assert expected_dir.is_dir()

    def test_init_existing_directory(self):
        """Test initialization with existing checkpoint directory."""
        qemu = Mock()
        with tempfile.TemporaryDirectory() as tmpdir:
            # Pre-create directory
            checkpoint_dir = Path(tmpdir) / "test_bench" / "checkpoints"
            checkpoint_dir.mkdir(parents=True, exist_ok=True)

            # Should not raise
            manager = CheckpointManager(qemu, "test_bench", base_dir=tmpdir)
            assert manager.checkpoint_dir.exists()


class TestCheckpointCreation:
    """Test checkpoint creation operations."""

    def setup_method(self):
        """Setup for each test."""
        self.tmpdir = tempfile.mkdtemp()
        self.qemu = Mock()
        self.qemu.is_running.return_value = True
        self.manager = CheckpointManager(self.qemu, "test_bench", base_dir=self.tmpdir)

    def teardown_method(self):
        """Cleanup after each test."""
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_create_checkpoint_success(self):
        """Test successful checkpoint creation."""
        self.qemu.savevm = Mock()

        self.manager.create_checkpoint("test_cp", pc=0x80000100)

        self.qemu.savevm.assert_called_once_with("test_cp")
        assert "test_cp" in self.manager.list_checkpoints()

    def test_create_checkpoint_with_metadata(self):
        """Test checkpoint creation with custom metadata."""
        self.qemu.savevm = Mock()

        self.manager.create_checkpoint(
            "main_entry",
            pc=0x80000100,
            instruction_count=1000,
            description="Entry to main function"
        )

        info = self.manager.get_checkpoint_info("main_entry")
        assert info["name"] == "main_entry"
        assert info["pc"] == 0x80000100
        assert info["instruction_count"] == 1000
        assert info["description"] == "Entry to main function"
        assert "created_at" in info
        assert info["benchmark"] == "test_bench"

    def test_create_checkpoint_empty_name(self):
        """Test checkpoint creation with empty name."""
        with pytest.raises(ValueError, match="Checkpoint name must be a non-empty string"):
            self.manager.create_checkpoint("")

    def test_create_checkpoint_invalid_name(self):
        """Test checkpoint creation with non-string name."""
        with pytest.raises(ValueError, match="Checkpoint name must be a non-empty string"):
            self.manager.create_checkpoint(None)

    def test_create_checkpoint_duplicate_name(self):
        """Test checkpoint creation with duplicate name."""
        self.qemu.savevm = Mock()

        self.manager.create_checkpoint("test_cp")

        with pytest.raises(CheckpointError, match="already exists"):
            self.manager.create_checkpoint("test_cp")

    def test_create_checkpoint_qemu_not_running(self):
        """Test checkpoint creation when QEMU is not running."""
        self.qemu.is_running.return_value = False

        with pytest.raises(CheckpointError, match="QEMU is not running"):
            self.manager.create_checkpoint("test_cp")

    def test_create_checkpoint_qmp_error(self):
        """Test checkpoint creation when QEMU savevm fails."""
        self.qemu.savevm = Mock(side_effect=QMPError("Snapshot failed"))

        with pytest.raises(CheckpointError, match="Failed to create checkpoint"):
            self.manager.create_checkpoint("test_cp")

    def test_create_checkpoint_metadata_persistence(self):
        """Test that checkpoint metadata persists across instances."""
        self.qemu.savevm = Mock()

        self.manager.create_checkpoint("persistent_cp", pc=0x12345678)

        # Create new manager instance
        new_manager = CheckpointManager(self.qemu, "test_bench", base_dir=self.tmpdir)

        assert "persistent_cp" in new_manager.list_checkpoints()
        info = new_manager.get_checkpoint_info("persistent_cp")
        assert info["pc"] == 0x12345678


class TestCheckpointRestoration:
    """Test checkpoint restoration operations."""

    def setup_method(self):
        """Setup for each test."""
        self.tmpdir = tempfile.mkdtemp()
        self.qemu = Mock()
        self.qemu.is_running.return_value = True
        self.qemu.savevm = Mock()
        self.qemu.loadvm = Mock()
        self.manager = CheckpointManager(self.qemu, "test_bench", base_dir=self.tmpdir)

    def teardown_method(self):
        """Cleanup after each test."""
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_restore_checkpoint_success(self):
        """Test successful checkpoint restoration."""
        self.manager.create_checkpoint("restore_test", pc=0x80000100)

        metadata = self.manager.restore_checkpoint("restore_test")

        self.qemu.loadvm.assert_called_once_with("restore_test")
        assert metadata["name"] == "restore_test"
        assert metadata["pc"] == 0x80000100

    def test_restore_checkpoint_not_found(self):
        """Test restoration of non-existent checkpoint."""
        with pytest.raises(CheckpointNotFoundError, match="does not exist"):
            self.manager.restore_checkpoint("nonexistent")

    def test_restore_checkpoint_qemu_not_running(self):
        """Test restoration when QEMU is not running."""
        self.manager.create_checkpoint("test_cp")
        self.qemu.is_running.return_value = False

        with pytest.raises(CheckpointError, match="QEMU is not running"):
            self.manager.restore_checkpoint("test_cp")

    def test_restore_checkpoint_qmp_error(self):
        """Test restoration when QEMU loadvm fails."""
        self.manager.create_checkpoint("fail_restore")
        self.qemu.loadvm = Mock(side_effect=QMPError("Load failed"))

        with pytest.raises(CheckpointError, match="Failed to restore checkpoint"):
            self.manager.restore_checkpoint("fail_restore")

    def test_restore_checkpoint_returns_copy(self):
        """Test that restore returns a copy of metadata."""
        self.manager.create_checkpoint("copy_test", data="original")

        metadata = self.manager.restore_checkpoint("copy_test")
        metadata["data"] = "modified"

        # Original metadata should be unchanged
        original = self.manager.get_checkpoint_info("copy_test")
        assert original["data"] == "original"


class TestCheckpointManagement:
    """Test checkpoint management operations."""

    def setup_method(self):
        """Setup for each test."""
        self.tmpdir = tempfile.mkdtemp()
        self.qemu = Mock()
        self.qemu.is_running.return_value = True
        self.qemu.savevm = Mock()
        self.manager = CheckpointManager(self.qemu, "test_bench", base_dir=self.tmpdir)

    def teardown_method(self):
        """Cleanup after each test."""
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_list_checkpoints_empty(self):
        """Test listing checkpoints when none exist."""
        checkpoints = self.manager.list_checkpoints()
        assert checkpoints == []

    def test_list_checkpoints_multiple(self):
        """Test listing multiple checkpoints."""
        self.manager.create_checkpoint("cp1")
        self.manager.create_checkpoint("cp2")
        self.manager.create_checkpoint("cp3")

        checkpoints = self.manager.list_checkpoints()
        assert len(checkpoints) == 3
        assert "cp1" in checkpoints
        assert "cp2" in checkpoints
        assert "cp3" in checkpoints

    def test_get_checkpoint_info(self):
        """Test getting checkpoint metadata."""
        self.manager.create_checkpoint("info_test", key="value", number=42)

        info = self.manager.get_checkpoint_info("info_test")
        assert info["name"] == "info_test"
        assert info["key"] == "value"
        assert info["number"] == 42
        assert "created_at" in info

    def test_get_checkpoint_info_not_found(self):
        """Test getting info for non-existent checkpoint."""
        with pytest.raises(CheckpointNotFoundError, match="does not exist"):
            self.manager.get_checkpoint_info("nonexistent")

    def test_delete_checkpoint_success(self):
        """Test successful checkpoint deletion."""
        self.manager.create_checkpoint("delete_test")
        assert "delete_test" in self.manager.list_checkpoints()

        self.manager.delete_checkpoint("delete_test")

        assert "delete_test" not in self.manager.list_checkpoints()

    def test_delete_checkpoint_not_found(self):
        """Test deletion of non-existent checkpoint."""
        with pytest.raises(CheckpointNotFoundError, match="does not exist"):
            self.manager.delete_checkpoint("nonexistent")

    def test_checkpoint_exists(self):
        """Test checking checkpoint existence."""
        assert not self.manager.checkpoint_exists("test_cp")

        self.manager.create_checkpoint("test_cp")

        assert self.manager.checkpoint_exists("test_cp")

    def test_clear_all_checkpoints(self):
        """Test clearing all checkpoints."""
        self.manager.create_checkpoint("cp1")
        self.manager.create_checkpoint("cp2")
        assert len(self.manager.list_checkpoints()) == 2

        self.manager.clear_all_checkpoints()

        assert len(self.manager.list_checkpoints()) == 0

    def test_get_checkpoint_count(self):
        """Test getting checkpoint count."""
        assert self.manager.get_checkpoint_count() == 0

        self.manager.create_checkpoint("cp1")
        assert self.manager.get_checkpoint_count() == 1

        self.manager.create_checkpoint("cp2")
        assert self.manager.get_checkpoint_count() == 2

        self.manager.delete_checkpoint("cp1")
        assert self.manager.get_checkpoint_count() == 1


class TestCheckpointIntegration:
    """Integration tests for checkpoint operations."""

    def setup_method(self):
        """Setup for each test."""
        self.tmpdir = tempfile.mkdtemp()
        self.qemu = Mock()
        self.qemu.is_running.return_value = True
        self.qemu.savevm = Mock()
        self.qemu.loadvm = Mock()
        self.manager = CheckpointManager(self.qemu, "test_bench", base_dir=self.tmpdir)

    def teardown_method(self):
        """Cleanup after each test."""
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_create_restore_cycle(self):
        """Test create-restore cycle."""
        # Create checkpoint
        self.manager.create_checkpoint("cycle_test", pc=0x80000100, step=5)

        # Restore checkpoint
        metadata = self.manager.restore_checkpoint("cycle_test")

        assert metadata["pc"] == 0x80000100
        assert metadata["step"] == 5
        self.qemu.savevm.assert_called_once_with("cycle_test")
        self.qemu.loadvm.assert_called_once_with("cycle_test")

    def test_multiple_checkpoints_workflow(self):
        """Test workflow with multiple checkpoints."""
        # Create multiple checkpoints at different points
        self.manager.create_checkpoint("start", pc=0x80000000)
        self.manager.create_checkpoint("middle", pc=0x80000100)
        self.manager.create_checkpoint("end", pc=0x80000200)

        # Verify all exist
        checkpoints = self.manager.list_checkpoints()
        assert len(checkpoints) == 3

        # Restore middle checkpoint
        self.manager.restore_checkpoint("middle")

        # Verify we can still access all checkpoints
        assert self.manager.checkpoint_exists("start")
        assert self.manager.checkpoint_exists("middle")
        assert self.manager.checkpoint_exists("end")

    def test_metadata_json_format(self):
        """Test that metadata is stored in valid JSON format."""
        self.manager.create_checkpoint("json_test", key="value")

        metadata_file = self.manager.checkpoint_dir / CheckpointManager.METADATA_FILENAME
        assert metadata_file.exists()

        with open(metadata_file, 'r') as f:
            data = json.load(f)

        assert "json_test" in data
        assert data["json_test"]["key"] == "value"

    def test_repr(self):
        """Test string representation."""
        self.manager.create_checkpoint("cp1")
        self.manager.create_checkpoint("cp2")

        repr_str = repr(self.manager)

        assert "CheckpointManager" in repr_str
        assert "test_bench" in repr_str
        assert "checkpoints=2" in repr_str


class TestCheckpointErrorHandling:
    """Test error handling and edge cases."""

    def setup_method(self):
        """Setup for each test."""
        self.tmpdir = tempfile.mkdtemp()
        self.qemu = Mock()
        self.qemu.is_running.return_value = True
        self.qemu.savevm = Mock()
        self.manager = CheckpointManager(self.qemu, "test_bench", base_dir=self.tmpdir)

    def teardown_method(self):
        """Cleanup after each test."""
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_corrupted_metadata_file(self):
        """Test handling of corrupted metadata file."""
        # Create valid checkpoint
        self.manager.create_checkpoint("valid_cp")

        # Corrupt metadata file
        metadata_file = self.manager.checkpoint_dir / CheckpointManager.METADATA_FILENAME
        with open(metadata_file, 'w') as f:
            f.write("invalid json content {")

        # Create new manager - should handle corrupted file gracefully
        new_manager = CheckpointManager(self.qemu, "test_bench", base_dir=self.tmpdir)

        # Should start with empty metadata
        assert len(new_manager.list_checkpoints()) == 0

    def test_missing_metadata_file(self):
        """Test handling when metadata file doesn't exist."""
        # No checkpoints created, metadata file shouldn't exist
        assert not (self.manager.checkpoint_dir / CheckpointManager.METADATA_FILENAME).exists()

        # Should work fine
        checkpoints = self.manager.list_checkpoints()
        assert checkpoints == []

    def test_special_characters_in_checkpoint_name(self):
        """Test checkpoint names with special characters."""
        # QEMU snapshot names should support alphanumeric and some special chars
        special_names = ["cp_with_underscore", "cp-with-dash", "cp.with.dot"]

        for name in special_names:
            self.manager.create_checkpoint(name)

        checkpoints = self.manager.list_checkpoints()
        assert len(checkpoints) == len(special_names)
        for name in special_names:
            assert name in checkpoints
