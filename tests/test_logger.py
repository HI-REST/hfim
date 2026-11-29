# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Tests for the FIM logging utility.

Tests verify:
- Log level filtering
- Console and file output
- Colored formatting
- Context-aware logging (campaign_id, injection_id)
- Log rotation
- ISO timestamp format
"""

import logging
import os
import re
import tempfile
from logging.handlers import RotatingFileHandler
from pathlib import Path

import pytest

from fim.utils.logger import (
    FIMLogger,
    get_logger,
    set_log_level,
    initialize_logging,
    ColoredFormatter,
    PlainFormatter,
    ContextAdapter,
    Colors,
)


class TestFIMLogger:
    """Test the FIMLogger class."""

    @pytest.fixture(autouse=True)
    def clean_cli_logging(self, monkeypatch):
        # In-process CLI calls silence INFO and redirect the default log directory.
        previous = logging.root.manager.disable
        monkeypatch.delenv("FIM_LOG_DIR", raising=False)
        logging.disable(logging.NOTSET)
        yield
        logging.disable(previous)

    def setup_method(self):
        """Reset logger state before each test."""
        FIMLogger.shutdown()
        # Ensure clean state
        root_logger = logging.getLogger("fim")
        root_logger.handlers.clear()
        root_logger.setLevel(logging.NOTSET)

    def teardown_method(self):
        """Clean up after each test."""
        FIMLogger.shutdown()

    def test_initialization(self, tmp_path):
        """Test logger initialization with custom parameters."""
        log_dir = tmp_path / "test_logs"
        log_file = "test.log"

        FIMLogger.initialize(
            log_dir=str(log_dir),
            log_file=log_file,
            level=logging.DEBUG,
            max_bytes=1024,
            backup_count=3,
        )

        assert FIMLogger._initialized is True
        assert log_dir.exists()
        assert FIMLogger._log_dir == log_dir
        assert FIMLogger._log_file == log_file
        assert FIMLogger._log_level == logging.DEBUG

    def test_default_initialization(self):
        """Test logger initialization with defaults."""
        FIMLogger.initialize()

        assert FIMLogger._initialized is True
        assert FIMLogger._log_dir == Path("logs")
        assert FIMLogger._log_file == "fim.log"
        assert FIMLogger._log_level == logging.INFO

    def test_auto_initialization(self):
        """Test that get_logger auto-initializes if not done."""
        logger = FIMLogger.get_logger("fim.test")

        assert FIMLogger._initialized is True
        assert isinstance(logger, ContextAdapter)

    def test_get_logger_without_context(self):
        """Test getting a logger without context."""
        logger = get_logger("fim.test")

        assert isinstance(logger, ContextAdapter)
        assert logger.extra.get('campaign_id') is None
        assert logger.extra.get('injection_id') is None

    def test_get_logger_with_context(self):
        """Test getting a logger with campaign and injection context."""
        logger = get_logger("fim.test", campaign_id="camp_001", injection_id=42)

        assert isinstance(logger, ContextAdapter)
        assert logger.extra['campaign_id'] == "camp_001"
        assert logger.extra['injection_id'] == 42

    def test_log_level_filtering(self, tmp_path):
        """Test that log levels are filtered correctly."""
        log_dir = tmp_path / "logs"
        initialize_logging(log_dir=str(log_dir), level=logging.WARNING)

        logger = get_logger("fim.test")

        logger.debug("Debug message")
        logger.info("Info message")
        logger.warning("Warning message")
        logger.error("Error message")

        # Flush handlers
        for handler in logging.getLogger("fim").handlers:
            handler.flush()

        log_path = log_dir / "fim.log"
        content = log_path.read_text()

        # Check that only WARNING and ERROR were logged
        assert "Debug message" not in content
        assert "Info message" not in content
        assert "Warning message" in content
        assert "Error message" in content

    def test_console_output_colored(self, tmp_path):
        """Test that console handler uses colored formatter."""
        log_dir = tmp_path / "logs"
        initialize_logging(log_dir=str(log_dir), level=logging.DEBUG)

        # Check that console handler has ColoredFormatter
        root_logger = logging.getLogger("fim")
        console_handler = None
        for handler in root_logger.handlers:
            if isinstance(handler, logging.StreamHandler) and not isinstance(handler, RotatingFileHandler):
                console_handler = handler
                break

        assert console_handler is not None
        assert isinstance(console_handler.formatter, ColoredFormatter)

    def test_file_output_created(self, tmp_path):
        """Test that log file is created and written to."""
        log_dir = tmp_path / "logs"
        log_file = "test.log"

        initialize_logging(log_dir=str(log_dir), log_file=log_file, level=logging.DEBUG)

        logger = get_logger("fim.test")
        logger.info("Test message")
        logger.warning("Warning message")

        # Flush handlers to ensure writes complete
        logging.getLogger("fim").handlers[1].flush()

        log_path = log_dir / log_file
        assert log_path.exists()

        content = log_path.read_text()
        assert "Test message" in content
        assert "Warning message" in content

        # File output should NOT contain color codes
        assert "\033[" not in content

    def test_file_output_plain_text(self, tmp_path):
        """Test that file output has no color codes."""
        log_dir = tmp_path / "logs"
        initialize_logging(log_dir=str(log_dir), level=logging.INFO)

        logger = get_logger("fim.test")
        logger.info("Plain text message")

        # Flush handlers
        for handler in logging.getLogger("fim").handlers:
            handler.flush()

        log_path = log_dir / "fim.log"
        content = log_path.read_text()

        # Should contain message but no ANSI codes
        assert "Plain text message" in content
        assert "\033[" not in content

    def test_context_in_log_output(self, tmp_path):
        """Test that context (campaign_id, injection_id) appears in logs."""
        log_dir = tmp_path / "logs"
        initialize_logging(log_dir=str(log_dir), level=logging.INFO)

        logger = get_logger("fim.test", campaign_id="camp_123", injection_id=99)
        logger.info("Context test")

        # Flush handlers
        for handler in logging.getLogger("fim").handlers:
            handler.flush()

        log_path = log_dir / "fim.log"
        content = log_path.read_text()

        assert "campaign=camp_123" in content
        assert "injection=99" in content
        assert "Context test" in content

    def test_context_partial(self, tmp_path):
        """Test logging with only campaign_id."""
        log_dir = tmp_path / "logs"
        initialize_logging(log_dir=str(log_dir), level=logging.INFO)

        logger = get_logger("fim.test", campaign_id="camp_456")
        logger.info("Partial context")

        # Flush handlers
        for handler in logging.getLogger("fim").handlers:
            handler.flush()

        log_path = log_dir / "fim.log"
        content = log_path.read_text()

        assert "campaign=camp_456" in content
        assert "Partial context" in content

    def test_iso_timestamp_format(self, tmp_path):
        """Test that timestamps are in ISO 8601 format."""
        log_dir = tmp_path / "logs"
        initialize_logging(log_dir=str(log_dir), level=logging.INFO)

        logger = get_logger("fim.test")
        logger.info("Timestamp test")

        # Flush handlers
        for handler in logging.getLogger("fim").handlers:
            handler.flush()

        log_path = log_dir / "fim.log"
        content = log_path.read_text()

        # ISO 8601 format: YYYY-MM-DDTHH:MM:SS
        iso_pattern = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}"
        assert re.search(iso_pattern, content)

    def test_log_rotation(self, tmp_path):
        """Test that log files rotate when max size is reached."""
        log_dir = tmp_path / "logs"
        log_file = "rotate.log"

        # Small max_bytes to trigger rotation quickly
        initialize_logging(
            log_dir=str(log_dir),
            log_file=log_file,
            level=logging.INFO,
            max_bytes=500,  # 500 bytes
            backup_count=2,
        )

        logger = get_logger("fim.test")

        # Write enough logs to trigger rotation
        for i in range(100):
            logger.info(f"Log message number {i} with some extra text to increase size")

        # Flush handlers
        for handler in logging.getLogger("fim").handlers:
            handler.flush()

        log_path = log_dir / log_file
        backup1 = log_dir / f"{log_file}.1"

        # Main log should exist
        assert log_path.exists()

        # At least one backup should exist
        assert backup1.exists()

    def test_set_level_runtime(self, tmp_path):
        """Test changing log level at runtime."""
        log_dir = tmp_path / "logs"
        initialize_logging(log_dir=str(log_dir), level=logging.INFO)

        logger = get_logger("fim.test")

        # DEBUG should be filtered at INFO level
        logger.debug("Debug before")

        # Flush
        for handler in logging.getLogger("fim").handlers:
            handler.flush()

        log_path = log_dir / "fim.log"
        content = log_path.read_text()
        assert "Debug before" not in content

        # Change to DEBUG level
        set_log_level(logging.DEBUG)

        # DEBUG should now appear
        logger.debug("Debug after")

        # Flush
        for handler in logging.getLogger("fim").handlers:
            handler.flush()

        content = log_path.read_text()
        assert "Debug after" in content

    def test_multiple_loggers(self, tmp_path):
        """Test multiple loggers with different contexts."""
        log_dir = tmp_path / "logs"
        initialize_logging(log_dir=str(log_dir), level=logging.INFO)

        logger1 = get_logger("fim.module1", campaign_id="camp_A", injection_id=1)
        logger2 = get_logger("fim.module2", campaign_id="camp_B", injection_id=2)

        logger1.info("Message from logger1")
        logger2.info("Message from logger2")

        # Flush handlers
        for handler in logging.getLogger("fim").handlers:
            handler.flush()

        log_path = log_dir / "fim.log"
        content = log_path.read_text()

        # Both messages should be in log
        assert "Message from logger1" in content
        assert "campaign=camp_A" in content
        assert "injection=1" in content

        assert "Message from logger2" in content
        assert "campaign=camp_B" in content
        assert "injection=2" in content

    def test_exception_logging(self, tmp_path):
        """Test that exceptions are logged correctly."""
        log_dir = tmp_path / "logs"
        initialize_logging(log_dir=str(log_dir), level=logging.ERROR)

        logger = get_logger("fim.test")

        try:
            raise ValueError("Test exception")
        except ValueError:
            logger.exception("Exception occurred")

        # Flush handlers
        for handler in logging.getLogger("fim").handlers:
            handler.flush()

        log_path = log_dir / "fim.log"
        content = log_path.read_text()

        assert "Exception occurred" in content
        assert "ValueError: Test exception" in content
        assert "Traceback" in content


class TestColoredFormatter:
    """Test the ColoredFormatter class."""

    def test_format_with_colors(self):
        """Test that formatter adds color codes."""
        formatter = ColoredFormatter(datefmt="%Y-%m-%dT%H:%M:%S")
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname="test.py",
            lineno=1,
            msg="Test message",
            args=(),
            exc_info=None,
        )

        formatted = formatter.format(record)

        # Should contain ANSI codes
        assert "\033[" in formatted
        assert "Test message" in formatted
        assert "INFO" in formatted

    def test_format_with_context(self):
        """Test formatting with campaign and injection context."""
        formatter = ColoredFormatter(datefmt="%Y-%m-%dT%H:%M:%S")
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname="test.py",
            lineno=1,
            msg="Test message",
            args=(),
            exc_info=None,
        )
        record.campaign_id = "camp_001"
        record.injection_id = 42

        formatted = formatter.format(record)

        assert "campaign=camp_001" in formatted
        assert "injection=42" in formatted


class TestPlainFormatter:
    """Test the PlainFormatter class."""

    def test_format_without_colors(self):
        """Test that formatter produces plain text."""
        formatter = PlainFormatter(datefmt="%Y-%m-%dT%H:%M:%S")
        record = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname="test.py",
            lineno=1,
            msg="Test message",
            args=(),
            exc_info=None,
        )

        formatted = formatter.format(record)

        # Should NOT contain ANSI codes
        assert "\033[" not in formatted
        assert "Test message" in formatted
        assert "INFO" in formatted

    def test_format_with_context(self):
        """Test plain formatting with context."""
        formatter = PlainFormatter(datefmt="%Y-%m-%dT%H:%M:%S")
        record = logging.LogRecord(
            name="test",
            level=logging.WARNING,
            pathname="test.py",
            lineno=1,
            msg="Warning message",
            args=(),
            exc_info=None,
        )
        record.campaign_id = "camp_999"
        record.injection_id = None

        formatted = formatter.format(record)

        assert "campaign=camp_999" in formatted
        assert "Warning message" in formatted
        # Should not show injection_id if None
        assert "injection=" not in formatted or formatted.count("injection=") == 0


class TestContextAdapter:
    """Test the ContextAdapter class."""

    def test_process_adds_context(self):
        """Test that adapter adds context to log records."""
        logger = logging.getLogger("test")
        adapter = ContextAdapter(logger, {'campaign_id': 'camp_001', 'injection_id': 5})

        msg, kwargs = adapter.process("Test", {})

        assert 'extra' in kwargs
        assert kwargs['extra']['campaign_id'] == 'camp_001'
        assert kwargs['extra']['injection_id'] == 5

    def test_process_with_existing_extra(self):
        """Test that adapter merges with existing extra fields."""
        logger = logging.getLogger("test")
        adapter = ContextAdapter(logger, {'campaign_id': 'camp_001'})

        msg, kwargs = adapter.process("Test", {'extra': {'custom_field': 'value'}})

        assert kwargs['extra']['campaign_id'] == 'camp_001'
        assert kwargs['extra']['custom_field'] == 'value'

    def test_process_defaults(self):
        """Test that adapter sets defaults for missing context."""
        logger = logging.getLogger("test")
        adapter = ContextAdapter(logger, {})

        msg, kwargs = adapter.process("Test", {})

        assert kwargs['extra']['campaign_id'] is None
        assert kwargs['extra']['injection_id'] is None
