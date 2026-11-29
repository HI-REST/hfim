# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Issue #11, live tier: where the simulator actually STOPS.

The offline gates in test_injection_distribution.py check the sampler: that
the points it draws are inside the window and follow execution frequency.
They cannot see the failure this tier exists for.

A simulator translates guest code in blocks and honours a pending stop at
the end of one, so a loop compiled into a single block reports that block's
first instruction however far into the loop the target was. Python draws
correctly and QEMU lands somewhere else: two different program counters,
and only the second one is wrong. A campaign in that state reports a
perfect distribution of requested points while every injection hits the
same instruction, which is what was measured on mmult (18 of 20 injections
on 0x8000021E, in a loop whose twelve instructions each run 4096 times).

What makes it visible is the actual_pc column, so this gate runs a real
campaign and reads that column rather than the faultlist.

    pytest tests/test_injection_landing_live.py -m live_simulator
"""
import csv
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

# A campaign of this shape is the point: a hot loop whose instructions all
# run the same number of times, so a correct run spreads across them and a
# collapsed one does not.
INJECTIONS = 6

CAMPAIGN = """\
campaign_name: landing-gate
benchmark: fibonacci
simulator_backend: qemu
seed: 7
num_injections: {n}
fault: memory
target_symbol: result
fault_model: single_bit_flip
injection_mode: icount
timeout: 60
output_dir: results
"""


def _template() -> Path:
    """A campaign repository to run in, or None.

    Looked for beside this checkout the way the SDK and simulators are,
    rather than hardcoded, so the gate skips with a recipe on a machine
    that has no template instead of failing there.
    """
    env = os.environ.get("HFIM_TEMPLATE")
    if env and (Path(env) / "benchmarks").is_dir():
        return Path(env)
    sibling = REPO.parent / "hfim-template-nezha-c906-qemu"
    return sibling if (sibling / "benchmarks").is_dir() else None


def _requirements():
    """Everything missing that this gate needs, as a list of reasons."""
    missing = []
    if shutil.which("docker") is None:
        missing.append("docker is not on PATH")
    elif subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
        missing.append("the docker daemon is not running")
    if _template() is None:
        missing.append(
            "no campaign template: clone hfim-template-nezha-c906-qemu beside "
            "this checkout, or set HFIM_TEMPLATE")
    try:
        sys.path.insert(0, str(REPO))
        from fim import __version__
        from fim.core.simulator_manifest import resolve_simulator
        # The campaign follows the template's pin: the nezha board asks for
        # the C906 model, which only the XuanTie fork has.
        import yaml
        pin = None
        if _template() is not None:
            pin = (yaml.safe_load((_template() / "hfim.yaml").read_text()) or {}).get("simulator")
        if pin and resolve_simulator({"simulator": pin}, __version__) is None:
            missing.append(f"{pin}, the template's simulator, is not registered: hfim setup")
    except Exception as exc:  # pragma: no cover - environment probe
        missing.append(f"could not resolve a simulator: {exc}")
    return missing


@pytest.fixture(scope="module")
def landed_pcs(tmp_path_factory):
    """Run one real campaign and return the PC each injection stopped at."""
    missing = _requirements()
    if missing:
        pytest.skip("; ".join(missing))

    work = tmp_path_factory.mktemp("landing")
    project = work / "project"
    shutil.copytree(_template(), project,
                    ignore=shutil.ignore_patterns(".git"))
    (project / "campaigns").mkdir(exist_ok=True)
    (project / "campaigns" / "landing.yaml").write_text(
        CAMPAIGN.format(n=INJECTIONS))

    env = {**os.environ, "PYTHONPATH": str(REPO)}
    proc = subprocess.run(
        [sys.executable, "-m", "fim.cli", "run", "campaigns/landing.yaml"],
        cwd=project, env=env, capture_output=True, text=True, timeout=1800)

    results = sorted((project / "results").glob("*/injections.csv"),
                     key=lambda p: p.stat().st_mtime)
    if not results:
        pytest.fail(
            "the campaign produced no injections.csv\n"
            f"stdout tail:\n{proc.stdout[-2000:]}\n"
            f"stderr tail:\n{proc.stderr[-2000:]}")

    with open(results[-1]) as fh:
        rows = list(csv.DictReader(fh))
    return [r["actual_pc"] for r in rows if r.get("actual_pc")]


@pytest.mark.live_simulator
def test_the_run_records_where_it_stopped(landed_pcs):
    """Without this column the rest of the tier cannot be written, and the
    evidence of a collapse exists only in a debug log."""
    assert landed_pcs, (
        "no injection recorded an actual_pc; the column is empty, so a stop "
        "landing somewhere other than the requested address would be invisible")
    assert len(landed_pcs) >= INJECTIONS - 1, (
        f"only {len(landed_pcs)} of {INJECTIONS} injections recorded a PC")


@pytest.mark.live_simulator
def test_stops_do_not_collapse_onto_one_instruction(landed_pcs):
    """The gate itself.

    Injections spread across a window must stop at more than one address.
    Measured on this benchmark a healthy run lands on a different PC almost
    every time; a run whose translation blocks group the loop lands on the
    same one every time. The threshold sits far from both: two distinct
    addresses out of six passes a healthy run and fails a collapsed one,
    without asking a simulator to be more repeatable than it is.
    """
    distinct = sorted(set(landed_pcs))
    assert len(distinct) > 1, (
        f"all {len(landed_pcs)} injections stopped at {distinct[0]}.\n"
        "The requested points were spread across the window, so this is the "
        "translation-block collapse: a pending stop is honoured at the end "
        "of a block, and a hot loop compiled into one block reports its "
        "first instruction whatever was asked for. Check that an icount "
        "campaign still starts QEMU with -accel tcg,one-insn-per-tb=on.")
