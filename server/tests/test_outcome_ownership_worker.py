# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The worker half of the outcome-ownership rule.

Core owns the classifier; server/ owns the worker that reports into it.
A worker whose per-index CSV row is missing has compared nothing against
golden, so a clean return code is NOT evidence of masking.
"""

from __future__ import annotations

import pathlib

SERVER = pathlib.Path(__file__).resolve().parents[1] / "hfim_server"


def test_worker_agent_never_defaults_to_masked():
    src = (SERVER / "worker" / "agent.py").read_text()
    assert '"masked" if rc == 0' not in src
    assert '"infrastructure_failure" if rc == 0 else "error"' in src


def test_worker_consolidates_through_core():
    """Report shaping is core's schema; the worker must import it, not
    carry its own copy."""
    src = (SERVER / "worker" / "agent.py").read_text()
    assert "from fim.analysis.consolidate import consolidate" in src
    assert not (SERVER / "api" / "consolidate.py").exists()
