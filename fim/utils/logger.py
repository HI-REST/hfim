# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
FIM logging utility.

Provides context-aware logging with console and file output, colored formatting,
and log rotation for fault injection campaigns.
"""

import logging
import os
import sys
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional, Dict, Any


# ANSI color codes for console output
class Colors:
    """ANSI color codes for terminal output."""
    RESET = "\033[0m"
    BOLD = "\033[1m"

    # Level colors
    DEBUG = "\033[36m"      # Cyan
    INFO = "\033[32m"       # Green
    WARNING = "\033[33m"    # Yellow
    ERROR = "\033[31m"      # Red
    CRITICAL = "\033[35m"   # Magenta

    # Component colors
    TIMESTAMP = "\033[90m"  # Gray
    CONTEXT = "\033[94m"    # Light blue


class ColoredFormatter(logging.Formatter):
    """
    Custom formatter that adds colors to console output.

    Format: [TIMESTAMP] LEVEL: message [context]
    """

    LEVEL_COLORS = {
        logging.DEBUG: Colors.DEBUG,
        logging.INFO: Colors.INFO,
        logging.WARNING: Colors.WARNING,
        logging.ERROR: Colors.ERROR,
        logging.CRITICAL: Colors.CRITICAL,
    }

    def format(self, record: logging.LogRecord) -> str:
        """Format log record with colors."""
        # Color the level name
        level_color = self.LEVEL_COLORS.get(record.levelno, Colors.RESET)
        levelname = f"{level_color}{record.levelname}{Colors.RESET}"

        # Format timestamp with color
        timestamp = f"{Colors.TIMESTAMP}{self.formatTime(record, self.datefmt)}{Colors.RESET}"

        # Build context string if present
        context_parts = []
        if hasattr(record, 'campaign_id') and record.campaign_id:
            context_parts.append(f"campaign={record.campaign_id}")
        if hasattr(record, 'injection_id') and record.injection_id is not None:
            context_parts.append(f"injection={record.injection_id}")

        context_str = ""
        if context_parts:
            context_str = f" {Colors.CONTEXT}[{', '.join(context_parts)}]{Colors.RESET}"

        # Assemble final message
        message = f"[{timestamp}] {levelname}: {record.getMessage()}{context_str}"

        # Add exception info if present
        if record.exc_info:
            message += f"\n{self.formatException(record.exc_info)}"

        return message


class PlainFormatter(logging.Formatter):
    """
    Plain text formatter for file output (no colors).

    Format: [TIMESTAMP] LEVEL: message [context]
    """

    def format(self, record: logging.LogRecord) -> str:
        """Format log record without colors."""
        # Format timestamp
        timestamp = self.formatTime(record, self.datefmt)

        # Build context string if present
        context_parts = []
        if hasattr(record, 'campaign_id') and record.campaign_id:
            context_parts.append(f"campaign={record.campaign_id}")
        if hasattr(record, 'injection_id') and record.injection_id is not None:
            context_parts.append(f"injection={record.injection_id}")

        context_str = ""
        if context_parts:
            context_str = f" [{', '.join(context_parts)}]"

        # Assemble final message
        message = f"[{timestamp}] {record.levelname}: {record.getMessage()}{context_str}"

        # Add exception info if present
        if record.exc_info:
            message += f"\n{self.formatException(record.exc_info)}"

        return message


class ContextAdapter(logging.LoggerAdapter):
    """
    Logger adapter that adds context fields (campaign_id, injection_id) to log records.
    """

    def process(self, msg: str, kwargs: Dict[str, Any]) -> tuple:
        """Add context to log record."""
        extra = kwargs.get('extra', {})

        # Add context from adapter
        if 'campaign_id' not in extra and 'campaign_id' in self.extra:
            extra['campaign_id'] = self.extra['campaign_id']
        if 'injection_id' not in extra and 'injection_id' in self.extra:
            extra['injection_id'] = self.extra['injection_id']

        # Set defaults for missing context
        extra.setdefault('campaign_id', None)
        extra.setdefault('injection_id', None)

        kwargs['extra'] = extra
        return msg, kwargs


class FIMLogger:
    """
    FIM logging manager.

    Provides centralized logging configuration with:
    - Console output with colored formatting
    - File output with log rotation
    - Context-aware logging (campaign_id, injection_id)
    - Configurable log levels
    - ISO 8601 timestamps

    Example:
        logger = FIMLogger.get_logger("fim.core")
        logger.info("Starting QEMU")

        # With context
        logger = FIMLogger.get_logger("fim.campaign", campaign_id="camp_001", injection_id=42)
        logger.debug("Injecting fault")
    """

    _initialized = False
    _log_dir = Path("logs")
    _log_file = "fim.log"
    _log_level = logging.INFO
    _max_bytes = 10 * 1024 * 1024  # 10 MB
    _backup_count = 5

    @classmethod
    def initialize(
        cls,
        log_dir: Optional[str] = None,
        log_file: Optional[str] = None,
        level: Optional[int] = None,
        max_bytes: Optional[int] = None,
        backup_count: Optional[int] = None,
    ) -> None:
        """
        Initialize the logging system.

        Args:
            log_dir: Directory for log files (default: "logs")
            log_file: Log file name (default: "fim.log")
            level: Logging level (default: logging.INFO)
            max_bytes: Max size per log file before rotation (default: 10MB)
            backup_count: Number of backup log files to keep (default: 5)
        """
        # Reset defaults if this is a fresh initialization
        if not cls._initialized:
            cls._log_dir = default_log_dir()
            cls._log_file = "fim.log"
            cls._log_level = logging.INFO
            cls._max_bytes = 10 * 1024 * 1024
            cls._backup_count = 5

        if log_dir is not None:
            cls._log_dir = Path(log_dir)
        if log_file is not None:
            cls._log_file = log_file
        if level is not None:
            cls._log_level = level
        if max_bytes is not None:
            cls._max_bytes = max_bytes
        if backup_count is not None:
            cls._backup_count = backup_count

        # Create log directory if it doesn't exist
        cls._log_dir.mkdir(parents=True, exist_ok=True)

        # Configure root logger
        root_logger = logging.getLogger("fim")
        root_logger.setLevel(cls._log_level)
        root_logger.handlers.clear()

        # Console handler with colored output
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(cls._log_level)
        console_formatter = ColoredFormatter(
            datefmt="%Y-%m-%dT%H:%M:%S"
        )
        console_handler.setFormatter(console_formatter)
        root_logger.addHandler(console_handler)

        # File handler with rotation
        log_path = cls._log_dir / cls._log_file
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=cls._max_bytes,
            backupCount=cls._backup_count,
            encoding='utf-8'
        )
        file_handler.setLevel(cls._log_level)
        file_formatter = PlainFormatter(
            datefmt="%Y-%m-%dT%H:%M:%S"
        )
        file_handler.setFormatter(file_formatter)
        root_logger.addHandler(file_handler)

        cls._initialized = True
        # A level given by name ("INFO") maps the other way in getLevelName
        # (to 20), so name it only when it is a number.
        level_name = (logging.getLevelName(cls._log_level)
                      if isinstance(cls._log_level, int) else str(cls._log_level))
        root_logger.info(f"FIM logging initialized: log_dir={cls._log_dir}, level={level_name}")

    @classmethod
    def get_logger(
        cls,
        name: str,
        campaign_id: Optional[str] = None,
        injection_id: Optional[int] = None,
    ) -> logging.LoggerAdapter:
        """
        Get a logger with optional context.

        Args:
            name: Logger name (typically module name like "fim.core.qemu")
            campaign_id: Optional campaign ID for context
            injection_id: Optional injection ID for context

        Returns:
            ContextAdapter wrapping the logger with context fields
        """
        if not cls._initialized:
            cls.initialize()

        logger = logging.getLogger(name)

        # Create context dict
        context = {}
        if campaign_id is not None:
            context['campaign_id'] = campaign_id
        if injection_id is not None:
            context['injection_id'] = injection_id

        return ContextAdapter(logger, context)

    @classmethod
    def set_level(cls, level: int) -> None:
        """
        Change the logging level at runtime.

        Args:
            level: New logging level (logging.DEBUG, INFO, WARNING, ERROR, CRITICAL)
        """
        if not cls._initialized:
            cls.initialize()

        cls._log_level = level
        root_logger = logging.getLogger("fim")
        root_logger.setLevel(level)

        # Update all handlers
        for handler in root_logger.handlers:
            handler.setLevel(level)

        root_logger.info(f"Log level changed to {logging.getLevelName(level)}")

    @classmethod
    def shutdown(cls) -> None:
        """Shutdown logging and close all handlers."""
        root_logger = logging.getLogger("fim")
        handlers = root_logger.handlers[:]
        for handler in handlers:
            handler.close()
            root_logger.removeHandler(handler)
        cls._initialized = False


# Convenience functions for quick access
def default_log_dir() -> Path:
    """FIM_LOG_DIR, else ./logs: where the campaign log goes. Read here
    only: logging starts before any configuration is resolved. The hfim
    commands that only report or install name a directory of their own
    before anything under fim/ is imported (fim.cli.main)."""
    return Path(os.environ.get("FIM_LOG_DIR", "logs"))


def get_logger(
    name: str,
    campaign_id: Optional[str] = None,
    injection_id: Optional[int] = None,
) -> logging.LoggerAdapter:
    """
    Convenience function to get a logger.

    Args:
        name: Logger name
        campaign_id: Optional campaign ID for context
        injection_id: Optional injection ID for context

    Returns:
        Logger adapter with context
    """
    return FIMLogger.get_logger(name, campaign_id, injection_id)


def set_log_level(level: int) -> None:
    """
    Convenience function to set log level.

    Args:
        level: New logging level
    """
    FIMLogger.set_level(level)


def initialize_logging(
    log_dir: Optional[str] = None,
    log_file: Optional[str] = None,
    level: Optional[int] = None,
    max_bytes: Optional[int] = None,
    backup_count: Optional[int] = None,
) -> None:
    """
    Convenience function to initialize logging.

    Args:
        log_dir: Directory for log files
        log_file: Log file name
        level: Logging level
        max_bytes: Max size per log file before rotation
        backup_count: Number of backup log files to keep
    """
    FIMLogger.initialize(log_dir, log_file, level, max_bytes, backup_count)
