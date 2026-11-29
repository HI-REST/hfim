# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""DRAMsim3 fault-injection campaign coverage."""

from __future__ import annotations

import csv as _csv
import json as _json
from pathlib import Path

import pytest
from conftest import (  # noqa: E402
    CAMPAIGN_MISSING_REASON,
    campaign_results as _campaign_results,
    campaign_recipe,
    campaign_repo as _campaign_repo,
)


_CAMPAIGN_RESULTS = _campaign_results()


def _latest_dramsim3_memory_campaign():
    """Most recent campaign whose metadata declares
    mem_backend=dramsim3 + memory in target_types AND has at least
    one injection_NNNN/dramsim3.json (the DRAMsim3 per-injection
    energy artefact).
    """
    if _CAMPAIGN_RESULTS is None or not _CAMPAIGN_RESULTS.is_dir():
        return None
    for camp in sorted(
        _CAMPAIGN_RESULTS.glob("*_riscv64_*"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    ):
        meta_path = camp / "metadata.json"
        csv_path = camp / "injections.csv"
        if not (meta_path.is_file() and csv_path.is_file()):
            continue
        try:
            meta = _json.loads(meta_path.read_text())
        except (OSError, ValueError):
            continue
        if meta.get("mem_backend") != "dramsim3":
            # Backend isn't recorded in metadata for older campaigns;
            # fall back to detecting a dramsim3.json per-injection
            # artefact.
            if not any(
                (sub / "dramsim3.json").is_file()
                for sub in camp.iterdir()
                if sub.is_dir() and sub.name.startswith("injection_")
            ):
                continue
        tt = meta.get("target_types") or []
        if "memory" not in tt:
            continue
        return camp
    return None


@pytest.mark.live_simulator
def test_injection_works_through_dramsim3():
    """DRAMsim3 + memory campaign produces real outcomes
    (not all infrastructure_failure).
    """
    camp = _latest_dramsim3_memory_campaign()
    if camp is None:
        pytest.skip(
            "Needs a memory campaign with mem_backend: dramsim3: "
            + campaign_recipe("fibonacci", "dramsim3_memory_riscv64",
                              simulator_backend="gem5", mem_backend="dramsim3",
                              dramsim3_ini="fim/configs/dramsim3/DDR4_4Gb_x8_2400.ini",
                              cpu_model="TimingSimpleCPU",
                              target_types=["memory"], num_injections=5, seed=7)
        )
    rows = list(_csv.DictReader((camp / "injections.csv").open()))
    real_outcomes = {"masked", "sdc", "crash", "detected", "timeout"}
    actual = {r.get("outcome", "") for r in rows}
    assert actual & real_outcomes, (
        f"{camp.name}: outcomes={sorted(actual)}; no real "
        f"outcome. Every row is infrastructure_failure - injection "
        f"didn't reach the workload through DRAMsim3."
    )


@pytest.mark.live_simulator
def test_dram_energy_per_injection():
    """DRAMsim3 + memory campaign produces non-zero
    dram_energy_J per injection.
    """
    camp = _latest_dramsim3_memory_campaign()
    if camp is None:
        pytest.skip(
            "Needs a memory campaign with --mem-backend dramsim3. "
            "See the recipe in test_injection_works_through_dramsim3."
        )
    rows = list(_csv.DictReader((camp / "injections.csv").open()))
    energies = []
    for r in rows:
        v = (r.get("dram_energy_J") or "").strip()
        if v:
            try:
                e = float(v)
                if e > 0:
                    energies.append(e)
            except ValueError:
                pass
    assert energies, (
        f"{camp.name}: no rows with positive dram_energy_J. "
        f"Either the energy producer didn't fire per-injection or "
        f"DRAMsim3 emitted no per-access energy."
    )
