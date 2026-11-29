# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The gem5 template through `hfim run`, live tier.

This tier runs two campaigns of
hfim-template-nezha-c906-gem5 for real: the classic register campaign,
whose start line must show the board's machine, and a Ruby campaign on two
harts. Neither may have an infrastructure failure.

    pytest tests/gt/test_template_live.py -m live_simulator

It needs docker, hfim-sim-gem5 23.0.3 registered under HFIM_HOME, an SDK
of the template's range, and the template checkout (HFIM_GEM5_TEMPLATE_SRC,
or hfim-template-nezha-c906-gem5 beside this repository). Without them it
skips and says what is missing.
"""
import collections
import csv
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
NAME = "hfim-template-nezha-c906-gem5"


def _template():
    env = os.environ.get("HFIM_GEM5_TEMPLATE_SRC")
    candidates = [Path(env)] if env else []
    for base in (REPO.parent, REPO.parent.parent):
        candidates.append(base / NAME)
    return next((c for c in candidates if (c / "hfim.yaml").is_file()), None)


def _missing():
    missing = []
    if shutil.which("docker") is None:
        missing.append("docker is not on PATH")
    elif subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        missing.append("the docker daemon is not running")
    if _template() is None:
        missing.append(f"no {NAME} checkout: set HFIM_GEM5_TEMPLATE_SRC")
    sys.path.insert(0, str(REPO))
    from fim.core.simulator_manifest import SimulatorManifestError, find_manifest
    try:
        find_manifest("hfim-sim-gem5", "23.0.3")
    except SimulatorManifestError:
        missing.append("hfim-sim-gem5@23.0.3 is not registered: hfim sim install")
    return missing


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    missing = _missing()
    if missing:
        pytest.skip("; ".join(missing))
    project = tmp_path_factory.mktemp("gem5-template") / "project"
    shutil.copytree(_template(), project, ignore=shutil.ignore_patterns(
        ".git", "build", "results", "golden", ".hfim"))
    # The template may pin a release that is not cut yet, while this tree
    # is still the previous version: the copy pins
    # the running core so the run is the template's in every other respect.
    from fim import __version__
    pins = project / "hfim.yaml"
    data = yaml.safe_load(pins.read_text())
    data["core"] = f">={__version__}"
    pins.write_text(yaml.safe_dump(data, sort_keys=False))
    return project


def _run(project, campaign):
    env = {**os.environ, "PYTHONPATH": str(REPO)}
    proc = subprocess.run(
        [sys.executable, "-m", "fim.cli", "run", campaign],
        cwd=project, env=env, capture_output=True, text=True, timeout=3600)
    found = sorted((project / "results").glob("*/injections.csv"),
                   key=lambda p: p.stat().st_mtime)
    assert proc.returncode == 0 and found, (
        f"`hfim run {campaign}` exited {proc.returncode}\n"
        f"stdout tail:\n{proc.stdout[-3000:]}\nstderr tail:\n{proc.stderr[-2000:]}")
    with open(found[-1], newline="") as fh:
        rows = list(csv.DictReader(fh))
    return re.sub(r"\x1b\[[0-9;]*m", "", proc.stdout), rows


@pytest.mark.live_simulator
def test_the_classic_register_campaign_runs_on_the_boards_machine(project):
    out, rows = _run(project, "campaigns/fibonacci/register.yaml")
    assert ("machine: cpu MinorCPU at 1GHz, L1I 32kB 2-way, L1D 32kB 4-way, no L2, "
            "64 B lines, 256MB memory (board.yaml)") in out
    outcomes = collections.Counter(r["outcome"] for r in rows)
    assert len(rows) == 10 and "infrastructure_failure" not in outcomes, outcomes
    assert outcomes["sdc"] + outcomes["crash"] > 0, outcomes


@pytest.mark.live_simulator
def test_a_ruby_campaign_runs_on_two_harts(project):
    out, rows = _run(project, "campaigns/pingpong/ruby_tbe.yaml")
    assert "2 harts" in out and "Ruby's L2" in out
    outcomes = collections.Counter(r["outcome"] for r in rows)
    assert len(rows) == 10 and "infrastructure_failure" not in outcomes, outcomes


@pytest.mark.live_simulator
def test_where_the_repository_lies_changes_nothing_the_guest_sees(project, tmp_path):
    """gem5 gave the guest the host path twice: as argv[0], and as the
    answer to readlink("/proc/self/exe"), which glibc's startup reads. So
    fibonacci reached fim_init at 6246 on a Mac and 5818 on the server, and
    a cache campaign of one seed gave other outcomes on each. The same
    repository from a directory with a much longer path measures the same
    Golden."""
    import json
    deeper = tmp_path / ("a-directory-whose-name-makes-the-path-much-longer" * 2) / "project"
    shutil.copytree(project, deeper, ignore=shutil.ignore_patterns(
        "results", "golden", ".hfim"))
    counts = []
    for repo in (project, deeper):
        _run(repo, "campaigns/fibonacci/memory.yaml")
        traces = sorted(repo.glob("golden/fibonacci/*/trace.json"),
                        key=lambda p: p.stat().st_mtime)
        counts.append(json.loads(traces[-1].read_text())["fim_init_icount"])
    assert counts[0] == counts[1], counts
