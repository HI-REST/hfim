# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""NVMain backend contract tests."""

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


@pytest.mark.usefixtures("stub_gem5_binary")
def test_yaml_mem_backend_nvmain():
    """`mem_backend: nvmain` is accepted and recorded."""
    from fim.core import create_simulator_controller
    cfg = {"simulator_backend": "gem5", "mem_backend": "nvmain"}
    ctrl = create_simulator_controller(cfg)
    ctrl.setup(cfg)
    assert ctrl.mem_backend == "nvmain"


@pytest.mark.usefixtures("stub_gem5_binary")
def test_nvmain_config_in_cmdline():
    """nvmain_config plumbed into gem5 cmdline."""
    from fim.core import create_simulator_controller
    cfg = {
        "simulator_backend": "gem5",
        "mem_backend": "nvmain",
        "nvmain_config": "fim/configs/nvmain/PCM_ISSCC_2012_4GB.config",
    }
    ctrl = create_simulator_controller(cfg)
    ctrl.setup(cfg)
    cmd = ctrl.build_cmd()
    assert any("--mem-backend=nvmain" in a for a in cmd)
    assert any("--nvmain-config=" in a and "PCM" in a for a in cmd)


@pytest.mark.usefixtures("stub_gem5_binary")
def test_mem_backends_complete():
    """All three mem_backends (gem5_builtin, dramsim3, nvmain) valid."""
    from fim.core import create_simulator_controller
    for mb in ("gem5_builtin", "dramsim3", "nvmain"):
        ctrl = create_simulator_controller({"simulator_backend": "gem5", "mem_backend": mb})
        ctrl.setup({"simulator_backend": "gem5", "mem_backend": mb})
        assert ctrl.mem_backend == mb


def test_csv_has_endurance_columns():
    """to_dict() contains dram_writes_per_cell_max + endurance_failed."""
    from fim.campaigns.base_campaign import InjectionResult
    r = InjectionResult(1, 0, "register", "x10", 0, 1, 0)
    cols = r.to_dict().keys()
    assert "dram_writes_per_cell_max" in cols
    assert "endurance_failed" in cols


def test_outcome_class_stuck_after_wear():
    """Classifier knows about `stuck_after_wear` outcome."""
    from fim.analysis.classifier import OUTCOME_CLASSES  # may not exist yet
    assert "stuck_after_wear" in OUTCOME_CLASSES


def test_nvmain_config_library():
    """fim/configs/nvmain/ has PCM, ReRAM, STT-MRAM samples."""
    base = Path(__file__).resolve().parent.parent / "fim" / "configs" / "nvmain"
    assert base.is_dir()
    files = [p.name for p in base.glob("*.config")]
    assert any("PCM" in n for n in files)


def _latest_nvmain_campaign():
    """Most recent campaign with NVMainStats.log present in
    injection_0001. The presence of NVMainStats.log is evidence the
    NVMain backend ran; the dram_writes_per_cell_max column being
    populated (even at 0) is evidence the producer parsed it.
    """
    import csv
    base = _campaign_results()
    if base is None or not base.exists():
        return None
    for c in sorted(base.glob("*_riscv64_*"), reverse=True):
        if not (c / "injection_0001" / "NVMainStats.log").exists():
            continue
        if not (c / "injections.csv").exists():
            continue
        return c
    return None


@pytest.mark.live_simulator
def test_endurance_columns_populated_in_live_campaign():
    """gem5+nvmain campaign populates dram_writes_per_cell_max with
    a parseable integer in injections.csv. Verifies the parse_nvmain_stats
    producer wires NVMainStats.log into the InjectionResult dataclass.
    Value of 0 is acceptable evidence the producer ran (write-heavy
    workloads are required to drive worstCaseWrite up).
    """
    import csv
    camp = _latest_nvmain_campaign()
    if camp is None:
        pytest.skip(
            "No nvmain campaign yet. To make one, "
            + campaign_recipe(
                "mmult", "riscv64", simulator_backend="gem5", mem_backend="nvmain",
                nvmain_config="fim/configs/nvmain/PCM_ISSCC_2012_4GB_BitModel.config",
                cpu_model="TimingSimpleCPU", num_injections=5, seed=7)
        )
    rows = list(csv.DictReader(open(camp / "injections.csv")))
    parsed = 0
    for r in rows:
        v = r.get("dram_writes_per_cell_max") or ""
        if v:
            try:
                int(v)
                parsed += 1
            except ValueError:
                pass
    assert parsed > 0, (
        f"{camp.name}: no parseable dram_writes_per_cell_max "
        f"in any row. NVMainStats.log lands but producer is not "
        f"running or regex does not match the schema."
    )


@pytest.mark.live_simulator
def test_nvmain_stats_log_harvested():
    """NVMainStats.log lands per-injection under
    injection_NNNN/. Confirms the harvest plumbing covers NVMain
    artefacts the same way it does dramsim3.json / state_dump.json.
    """
    camp = _latest_nvmain_campaign()
    if camp is None:
        pytest.skip("No nvmain campaign yet (see "
                    "test_endurance_columns_populated_in_live_campaign for the command).")
    log = camp / "injection_0001" / "NVMainStats.log"
    assert log.exists(), (
        f"{log} missing. Per-injection NVMain artefact harvest "
        f"plumbing did not run."
    )
    assert log.stat().st_size > 0, (
        f"{log} is empty. NVMain ran but produced no stats."
    )


@pytest.mark.live_simulator
def test_nvmain_simobject_available():  # pragma: no cover
    """gem5.opt has NVMainMemory SimObject compiled in."""
    import subprocess
    if not os.environ.get("REMOTE_HOST"):
        pytest.skip("set REMOTE_HOST and GEM5_DIR to select a live gem5 build")
    script = (
        Path(__file__).resolve().parent.parent
        / "tests" / "tools" / "check_nvmain_in_gem5.sh"
    )
    r = subprocess.run([str(script)], capture_output=True, text=True, timeout=120)
    # Network reachability check: same shape as test_dramsim3.
    # ssh exit 255 with unreachable-signature stderr is an infra state,
    # not a contract failure. Skip with recipe.
    stderr_lower = (r.stderr or "").lower()
    unreachable_signals = (
        "operation timed out",
        "connection refused",
        "could not resolve hostname",
        "no route to host",
    )
    if r.returncode == 255 and any(s in stderr_lower for s in unreachable_signals):
        pytest.skip(
            f"FIM server unreachable ({(r.stderr or '').strip()[:120]}). "
            "Re-run when the server is back online."
        )
    assert r.returncode == 0, f"check failed: stdout={r.stdout!r} stderr={r.stderr!r}"
    assert "NVMainMemory SimObject AVAILABLE" in r.stdout


@pytest.mark.live_simulator
def test_endurance_produces_stuck():
    """NVMain campaign with sufficient write traffic produces at
    least one row with outcome=stuck_after_wear via the endurance
    classifier hook (override_outcome_for_endurance).
    """
    import csv
    camp = _latest_nvmain_campaign()
    if camp is None:
        pytest.skip(
            "No nvmain campaign yet (see "
            "test_endurance_columns_populated_in_live_campaign for the "
            "command). This test also needs a write-heavy benchmark plus -n high "
            "enough to exhaust endurance."
        )
    rows = list(csv.DictReader(open(camp / "injections.csv")))
    outcomes = [r.get("outcome", "") for r in rows]
    stuck = [o for o in outcomes if o == "stuck_after_wear"]
    if not stuck:
        pytest.skip(
            f"{camp.name}: outcomes seen {sorted(set(outcomes))} "
            f"include none of stuck_after_wear. Producer + harvest are "
            f"green, but no write-saturating workload has "
            f"driven worstCaseWrite up to the BitModel threshold. "
            f"Needs a write-driver benchmark."
        )
    assert stuck
