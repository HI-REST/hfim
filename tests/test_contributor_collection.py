# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Discovery stays standalone while explicitly selected maintainer gates stay strict."""

from pathlib import Path
import shutil
import subprocess
import sys

import pytest


@pytest.mark.parametrize(("args", "expect_gate"), [
    ([], False),
    (["."], False),
    (["tests"], False),
    (["--with-maintainer"], True),
    (["tests/retirement"], True),
])
def test_collection_tiers(tmp_path, args, expect_gate):
    root = Path(__file__).resolve().parents[1]
    for name in ("conftest.py", "pyproject.toml"):
        shutil.copy(root / name, tmp_path / name)
    suite = tmp_path / "tests" / "retirement"
    suite.mkdir(parents=True)
    (suite / "test_example.py").write_text(
        "import pytest\n"
        "def test_offline(): pass\n"
        "@pytest.mark.maintainer\n"
        "def test_cross_repo(): pass\n"
    )
    # A recursive scan outside tests/ would import private evidence scripts.
    phases = tmp_path / "phases"
    phases.mkdir()
    (phases / "test_evidence.py").write_text("raise RuntimeError('collected phases')\n")

    result = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", *args],
                            cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "::test_offline" in result.stdout
    assert ("::test_cross_repo" in result.stdout) == expect_gate
