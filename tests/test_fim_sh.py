# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""
Tests for fim.sh main entry script.

These tests verify the fim.sh bash script correctly handles commands,
passes arguments to Python scripts, and provides appropriate error messages.
"""

import os
import subprocess
from pathlib import Path
import pytest


# This wrapper predates the packaged hfim command and is not shipped by core.
pytestmark = pytest.mark.maintainer
FIM_SH = Path(os.environ.get("HFIM_LEGACY_FIM_SH",
                             Path(__file__).resolve().parents[1] / "fim/scripts/fim.sh"))


class TestFimShBasics:
    """Test basic fim.sh functionality."""

    def test_fim_sh_exists_and_executable(self):
        """Verify fim.sh exists and is executable."""
        assert FIM_SH.exists(), f"fim.sh not found at {FIM_SH}"
        assert FIM_SH.stat().st_mode & 0o111, "fim.sh is not executable"

    def test_no_arguments_shows_help(self):
        """Calling fim.sh without arguments should show help."""
        result = subprocess.run(
            [str(FIM_SH)],
            capture_output=True,
            text=True
        )
        assert result.returncode == 0
        assert "FIM - Fault Injection Manager" in result.stdout
        assert "USAGE:" in result.stdout
        assert "golden" in result.stdout
        assert "campaign" in result.stdout
        assert "report" in result.stdout

    def test_help_command(self):
        """The 'help' command should display usage information."""
        result = subprocess.run(
            [str(FIM_SH), "help"],
            capture_output=True,
            text=True
        )
        assert result.returncode == 0
        assert "FIM - Fault Injection Manager" in result.stdout
        assert "COMMANDS:" in result.stdout

    def test_help_flag(self):
        """The --help flag should display usage information."""
        result = subprocess.run(
            [str(FIM_SH), "--help"],
            capture_output=True,
            text=True
        )
        assert result.returncode == 0
        assert "FIM - Fault Injection Manager" in result.stdout

    def test_h_flag(self):
        """The -h flag should display usage information."""
        result = subprocess.run(
            [str(FIM_SH), "-h"],
            capture_output=True,
            text=True
        )
        assert result.returncode == 0
        assert "FIM - Fault Injection Manager" in result.stdout


class TestFimShErrorHandling:
    """Test fim.sh error handling."""

    def test_unknown_command(self):
        """Unknown command should produce error message."""
        result = subprocess.run(
            [str(FIM_SH), "invalid_command"],
            capture_output=True,
            text=True
        )
        assert result.returncode == 1
        assert "Unknown command" in result.stderr

    def test_golden_without_benchmark(self):
        """Golden command without benchmark should error."""
        result = subprocess.run(
            [str(FIM_SH), "golden"],
            capture_output=True,
            text=True
        )
        assert result.returncode == 1
        assert "Golden run requires benchmark name" in result.stderr

    def test_campaign_without_config(self):
        """Campaign command without config should error."""
        result = subprocess.run(
            [str(FIM_SH), "campaign"],
            capture_output=True,
            text=True
        )
        assert result.returncode == 1
        assert "Campaign requires config YAML path" in result.stderr

    def test_report_without_campaign_id(self):
        """Report command without campaign_id should error."""
        result = subprocess.run(
            [str(FIM_SH), "report"],
            capture_output=True,
            text=True
        )
        assert result.returncode == 1
        assert "Report generation requires campaign ID" in result.stderr


_VENV_PY = FIM_SH.resolve().parents[2] / ".venv" / "bin" / "python3"


@pytest.mark.skipif(
    not _VENV_PY.exists(),
    reason="fim.sh integration tests require a .venv (run `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`). The shell wrapper hard-requires the venv path; these tests exercise that contract. CI machines without a venv legitimately skip.",
)
class TestFimShCommandIntegration:
    """Test fim.sh command integration with Python scripts."""

    def test_golden_help_integration(self):
        """Verify golden command passes --help to run_golden.py."""
        result = subprocess.run(
            [str(FIM_SH), "golden", "--help"],
            capture_output=True,
            text=True
        )
        # Python script's --help exits with 0
        assert result.returncode == 0
        assert "run_golden.py" in result.stdout
        assert "benchmark" in result.stdout.lower()

    def test_campaign_help_integration(self):
        """Verify campaign command passes --help to run_campaign.py."""
        result = subprocess.run(
            [str(FIM_SH), "campaign", "--help"],
            capture_output=True,
            text=True
        )
        assert result.returncode == 0
        assert "run_campaign.py" in result.stdout
        assert "config" in result.stdout.lower()

    def test_report_help_integration(self):
        """Verify report command passes --help to generate_report.py."""
        result = subprocess.run(
            [str(FIM_SH), "report", "--help"],
            capture_output=True,
            text=True
        )
        assert result.returncode == 0
        assert "generate_report.py" in result.stdout
        assert "campaign_id" in result.stdout.lower()

    def test_golden_argument_passing(self):
        """Verify arguments are correctly passed to golden command."""
        result = subprocess.run(
            [str(FIM_SH), "golden", "test_benchmark", "--timeout", "30"],
            capture_output=True,
            text=True
        )
        # Should fail because benchmark doesn't exist, but args should be passed
        # The error message from run_golden.py indicates args were processed
        # Error can be in stdout or stderr depending on logger config
        output = result.stdout + result.stderr
        assert "ELF file not found" in output or "build/test_benchmark" in output

    def test_script_uses_venv_python(self):
        """Verify script attempts to use virtual environment Python."""
        # This test verifies the script checks for .venv/bin/python3
        # We can't easily test execution path, but we can verify error handling
        # if venv doesn't exist (would be in a broken environment)
        assert FIM_SH.exists()
        # Read the script and verify it references .venv/bin/python3
        content = FIM_SH.read_text()
        assert ".venv/bin/python3" in content


class TestFimShShellBestPractices:
    """Verify fim.sh follows shell scripting best practices."""

    def test_has_proper_shebang(self):
        """Verify script has proper shebang."""
        with open(FIM_SH, 'r') as f:
            first_line = f.readline().strip()
        assert first_line in ["#!/usr/bin/env bash", "#!/bin/bash"]

    def test_uses_set_flags(self):
        """Verify script uses set -euo pipefail for safety."""
        content = FIM_SH.read_text()
        assert "set -euo pipefail" in content

    def test_uses_readonly_constants(self):
        """Verify script uses readonly for constants."""
        content = FIM_SH.read_text()
        assert "readonly" in content

    def test_has_error_handling(self):
        """Verify script has error handling functions."""
        content = FIM_SH.read_text()
        assert "error()" in content or "error ()" in content

    def test_quotes_variables(self):
        """Verify script quotes variable expansions."""
        content = FIM_SH.read_text()
        # Check for quoted variable usage patterns
        assert '"${' in content or '"$(' in content
