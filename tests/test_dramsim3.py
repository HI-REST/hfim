# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""DRAMsim3 backend contract tests."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from conftest import (  # noqa: E402
    CAMPAIGN_MISSING_REASON,
    campaign_results as _campaign_results,
    campaign_recipe,
    campaign_repo as _campaign_repo,
)


# ── mem_backend YAML key parsed ──────────────────────────────────────────────


@pytest.mark.usefixtures("stub_gem5_binary")
def test_yaml_mem_backend_parsed():
    """A YAML with mem_backend: dramsim3 reaches the gem5 backend."""
    from fim.core import create_simulator_controller

    cfg = {"simulator_backend": "gem5", "mem_backend": "dramsim3"}
    ctrl = create_simulator_controller(cfg)
    ctrl.setup(cfg)
    assert ctrl.mem_backend == "dramsim3"


# ── INI file plumbed into gem5 cmdline ───────────────────────────────────────


@pytest.mark.usefixtures("stub_gem5_binary")
def test_dramsim3_ini_in_cmdline():
    """dramsim3_ini path is rendered into the gem5 cmdline."""
    from fim.core import create_simulator_controller

    cfg = {
        "simulator_backend": "gem5",
        "mem_backend": "dramsim3",
        "dramsim3_ini": "fim/configs/dramsim3/DDR4_4Gb_x8_2400.ini",
    }
    ctrl = create_simulator_controller(cfg)
    ctrl.setup(cfg)
    cmd = ctrl.build_cmd()
    # Two requirements: --mem-backend=dramsim3 + --dramsim3-ini=<path with DDR4>
    assert any("--mem-backend=dramsim3" in a for a in cmd)
    assert any("--dramsim3-ini=" in a and "DDR4" in a for a in cmd)


# ── Default mem_backend ──────────────────────────────────────────────────────


@pytest.mark.usefixtures("stub_gem5_binary")
def test_default_mem_backend():
    """Default mem_backend is 'gem5_builtin'."""
    from fim.core import create_simulator_controller

    cfg = {"simulator_backend": "gem5"}
    ctrl = create_simulator_controller(cfg)
    ctrl.setup(cfg)
    assert ctrl.mem_backend == "gem5_builtin"


# ── Unknown mem_backend rejected ─────────────────────────────────────────────


def test_unknown_mem_backend_rejected():
    """Unknown mem_backend raises CampaignSetupError."""
    from fim.core import CampaignSetupError, create_simulator_controller

    with pytest.raises(CampaignSetupError) as exc:
        create_simulator_controller(
            {"simulator_backend": "gem5", "mem_backend": "foo"}
        )
    msg = str(exc.value).lower()
    assert "foo" in msg
    assert "dramsim3" in msg
    assert "gem5_builtin" in msg


# ── dram_energy_J CSV column ─────────────────────────────────────────────────


def test_csv_has_dram_energy_column():
    """InjectionResult.to_dict() contains dram_energy_J."""
    from fim.campaigns.base_campaign import InjectionResult

    res = InjectionResult(
        injection_id=1, instruction_count=0, target_type="register",
        target_name="x10", original_value=0, faulty_value=1, bit_position=0,
    )
    assert "dram_energy_J" in res.to_dict()


def test_qemu_csv_has_dram_energy():
    """QEMU register run also has dram_energy_J in its dict (empty)."""
    from fim.campaigns.base_campaign import InjectionResult

    res = InjectionResult(
        injection_id=1, instruction_count=0, target_type="register",
        target_name="x10", original_value=0, faulty_value=1, bit_position=0,
    )
    d = res.to_dict()
    assert "dram_energy_J" in d
    assert d["dram_energy_J"] == ""


# ── INI library shipped ──────────────────────────────────────────────────────


def test_dramsim3_ini_library_present():
    """At least DDR3 and DDR4 INIs exist under fim/configs/dramsim3/."""
    base = Path(__file__).resolve().parent.parent / "fim" / "configs" / "dramsim3"
    assert base.is_dir(), f"missing {base}"
    inis = list(base.glob("*.ini"))
    has_ddr3 = any("DDR3" in p.name for p in inis)
    has_ddr4 = any("DDR4" in p.name for p in inis)
    assert has_ddr3 and has_ddr4, f"need DDR3 + DDR4 INIs, got {[p.name for p in inis]}"


# ── Live ─────────────────────────────────────────────────────────────────────


@pytest.mark.live_simulator
def test_dram_energy_populated_in_live_campaign():
    """gem5+dramsim3 campaign populates dram_energy_J with a non-empty
    positive float. Reads the fibonacci_dramsim3_mem campaign, which
    carries mem_backend: dramsim3.
    """
    import csv as _csv
    from pathlib import Path
    results = _campaign_results()
    if results is None:
        pytest.skip("no campaign results")
    # Newest dramsim3-mem campaign first
    candidates = sorted(
        results.glob("fibonacci_dramsim3_mem_riscv64_*"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        pytest.skip(
            "needs a fibonacci_dramsim3_mem campaign: "
            + campaign_recipe("fibonacci_dramsim3_mem", "riscv64",
                              simulator_backend="gem5", mem_backend="dramsim3",
                              cpu_model="TimingSimpleCPU",
                              target_types=["memory"], num_injections=5, seed=7)
        )
    rows = list(_csv.DictReader((candidates[0] / "injections.csv").open()))
    energies = [
        float(r.get("dram_energy_J", "") or 0)
        for r in rows
        if (r.get("dram_energy_J") or "").strip()
    ]
    assert energies, (
        f"{candidates[0].name}: dram_energy_J column empty "
        "on all rows, producer not firing"
    )
    assert max(energies) > 0, (
        f"{candidates[0].name}: dram_energy_J populated but "
        "all values <= 0"
    )


@pytest.mark.live_simulator
def test_dramsim3_simobject_available():  # pragma: no cover
    """gem5.opt has DRAMsim3 SimObject compiled in.

    Delegates to tests/tools/check_dramsim3_in_gem5.sh which runs gem5
    inside the official container with LD_LIBRARY_PATH set to the
    DRAMsim3 build dir.
    """
    import subprocess
    if not os.environ.get("REMOTE_HOST"):
        pytest.skip("set REMOTE_HOST and GEM5_DIR to select a live gem5 build")
    script = (
        Path(__file__).resolve().parent.parent
        / "tests" / "tools" / "check_dramsim3_in_gem5.sh"
    )
    r = subprocess.run([str(script)], capture_output=True, text=True, timeout=120)
    # Network reachability check: ssh exit 255 with "Operation timed out"
    # / "Connection refused" / "Could not resolve hostname" is an infra
    # state, not a contract failure. Skip with recipe instead of red.
    stderr_lower = (r.stderr or "").lower()
    unreachable_signals = (
        "operation timed out",
        "connection refused",
        "could not resolve hostname",
        "no route to host",
    )
    if r.returncode == 255 and any(s in stderr_lower for s in unreachable_signals):
        import pytest as _pytest
        _pytest.skip(
            f"FIM server unreachable ({(r.stderr or '').strip()[:120]}). "
            "Re-run when the server is back online."
        )
    assert r.returncode == 0, f"failed: stdout={r.stdout!r} stderr={r.stderr!r}"
    assert "DRAMsim3 SimObject AVAILABLE" in r.stdout


def _latest_dramsim3_campaign():
    """Return the most recent campaign dir that has a dramsim3.json
    in injection_0001, or None if none has been run.

    These live checks depend on having driven a real gem5+dramsim3
    campaign first. The campaign artefact is canonical;
    re-running pytest does not re-execute gem5.
    """
    import csv
    base = _campaign_results()
    if base is None or not base.exists():
        return None
    candidates = sorted(base.glob("*_riscv64_*"), reverse=True)
    for c in candidates:
        d3 = c / "injection_0001" / "dramsim3.json"
        if not d3.exists():
            continue
        # filter to runs with real DRAMsim3 traffic (skip the zero-cycle
        # AtomicSimpleCPU runs that emit an all-zero dramsim3.json)
        try:
            data = csv.DictReader(open(c / "injections.csv"))
            for row in data:
                if row.get("dram_energy_J"):
                    return c
        except (OSError, csv.Error):
            continue
    return None


@pytest.mark.live_simulator
def test_live_energy_nonzero():
    """dramsim3 campaign produces dram_energy_J > 0 in injections.csv."""
    import csv
    camp = _latest_dramsim3_campaign()
    if camp is None:
        pytest.skip(
            "No dramsim3 campaign yet: "
            + campaign_recipe("fibonacci", "dramsim3_riscv64",
                              simulator_backend="gem5", mem_backend="dramsim3",
                              dramsim3_ini="fim/configs/dramsim3/DDR4_4Gb_x8_2400.ini",
                              num_injections=3, seed=7)
        )
    rows = list(csv.DictReader(open(camp / "injections.csv")))
    energies = [
        float(r["dram_energy_J"]) for r in rows if r.get("dram_energy_J")
    ]
    assert energies, (
        f"dram_energy_J populated on no row of {camp.name}. "
        f"Producer wired but not firing."
    )
    assert max(energies) > 0, (
        f"all dram_energy_J values are zero in {camp.name}. "
        f"Likely AtomicSimpleCPU bypassing membus. "
        f"Set cpu_model: TimingSimpleCPU in the benchmark fim.yaml."
    )


@pytest.mark.live_simulator
def test_dramsim3_json_schema_live():
    """dramsim3.json per-channel schema sanity (total_energy field
    present alongside the read/write/act counters that drive its derivation).
    """
    import json
    camp = _latest_dramsim3_campaign()
    if camp is None:
        pytest.skip("No dramsim3 campaign yet (see test_live_energy_nonzero for the command).")
    d3 = camp / "injection_0001" / "dramsim3.json"
    data = json.loads(d3.read_text())
    assert "0" in data, (
        f"dramsim3.json from {camp.name} missing channel 0 key. "
        f"keys={list(data)[:5]}"
    )
    ch0 = data["0"]
    required = {"total_energy", "read_energy", "write_energy",
                "act_energy", "num_read_cmds", "num_cycles"}
    missing = required - set(ch0)
    assert not missing, (
        f"dramsim3.json schema missing fields {missing}. "
        f"Got keys={sorted(ch0)[:15]}..."
    )
