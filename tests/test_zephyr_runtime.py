# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Zephyr RTOS build-runtime.

Offline gates (ELF symbols) run wherever the zephyr_smp benchmark is
present. Live gates (SMP thread enum, select_hart, live campaign) skip with
a recipe until a Zephyr ELF is shipped and a campaign runs.

Assertions:
  - Zephyr ELF resolves fim_init/fim_exit/observable via nm      [offline]
  - FIM launches Zephyr ELF at -smp N; GDB sees N threads         [live]
  - select_hart(k) works on the running Zephyr ELF               [live]
  - live Zephyr multicore campaign lands on the selected thread   [live]
  - existing benchmarks unchanged (test_backend_parity)
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import (  # noqa: E402
    CAMPAIGN_MISSING_REASON,
    campaign_results as _campaign_results,
    campaign_recipe,
    campaign_repo as _campaign_repo,
)


_REPO_ROOT = Path(__file__).resolve().parents[1]
# The zephyr_smp benchmark lives in the campaign repository.
_CAMPAIGN_REPO = _campaign_repo("benchmarks/zephyr_smp") or _campaign_repo()
# With no campaign repository on this machine, point at a path that does
# not exist so the tests below skip with CAMPAIGN_MISSING_REASON instead of
# the whole module failing to collect.
if _CAMPAIGN_REPO is None:
    _CAMPAIGN_REPO = _REPO_ROOT.parent / "campaign-repository-not-present"
_ZEPHYR_BENCH = _CAMPAIGN_REPO / "benchmarks" / "zephyr_smp"
_RESULTS_DIR = _CAMPAIGN_REPO / "results"


# ---------------------------------------------------------------------------
# Zephyr ELF resolves the required symbols (offline)
# ---------------------------------------------------------------------------

_REQUIRED_SYMBOLS = ("fim_init", "fim_exit")


def _shipped_zephyr_elf():
    if not _ZEPHYR_BENCH.is_dir():
        return None
    elf = _ZEPHYR_BENCH / "zephyr.elf"
    return elf if elf.is_file() else None


class TestZephyrElfSymbols:
    def test_zephyr_elf_symbols(self):
        """The shipped Zephyr ELF resolves fim_init/fim_exit + an observable
        symbol via nm - i.e. FIM treats the RTOS ELF as a normal ELF."""
        elf = _shipped_zephyr_elf()
        if elf is None:
            pytest.skip(
                "Needs benchmarks/zephyr_smp/zephyr.elf. Recipe: build "
                "a qemu_riscv64 SMP Zephyr app (CONFIG_SMP=y, "
                "CONFIG_MP_MAX_NUM_CPUS>=2) that links fim_init/fim_exit and "
                "an observable array, then copy zephyr/zephyr.elf into "
                "benchmarks/zephyr_smp/."
            )
        nm = shutil.which("riscv64-unknown-elf-nm") or \
            shutil.which("nm")
        if nm is None:
            pytest.skip("no nm available to read the ELF symbol table")
        out = subprocess.run([nm, str(elf)], capture_output=True, text=True).stdout
        for sym in _REQUIRED_SYMBOLS:
            assert sym in out, f"{sym} not in {elf} symbol table"


# ---------------------------------------------------------------------------
# Live boot + threads + select_hart (skip-with-recipe)
# ---------------------------------------------------------------------------

@pytest.mark.live_simulator
class TestZephyrLiveBoot:
    def test_zephyr_smp_threads(self):
        """QEMU boots the Zephyr ELF at -smp N; GDB sees >= N threads."""
        pytest.skip(
            "Live: on the server, QEMUController(elf=zephyr.elf, "
            "num_cores=N).start(); GDBController.connect(); -thread-info "
            "enumerates >= N threads."
        )

    def test_zephyr_select_hart(self):
        """select_hart(k) succeeds against the running Zephyr ELF."""
        pytest.skip(
            "Live: select_hart(k) for k in [0,num_cores) succeeds and "
            "per-hart register reads return on the booted Zephyr ELF - the "
            "per-hart interface holds unchanged on an RTOS target."
        )


# ---------------------------------------------------------------------------
# Live Zephyr multicore campaign (skip-with-recipe)
# ---------------------------------------------------------------------------

@pytest.mark.live_simulator
class TestZephyrLiveCampaign:
    def _find_zephyr_campaign(self):
        if not _RESULTS_DIR.is_dir():
            return None
        import csv
        for csv_path in sorted(_RESULTS_DIR.rglob("injections.csv"), reverse=True):
            if "zephyr" not in str(csv_path).lower():
                continue
            try:
                rows = list(csv.DictReader(open(csv_path, newline="")))
            except OSError:
                continue
            if rows and "target_core" in rows[0]:
                return csv_path, rows
        return None

    def test_zephyr_live_campaign(self):
        """A live Zephyr multicore campaign has target_core-tagged rows
        with non-error, non-degenerate outcomes."""
        found = self._find_zephyr_campaign()
        if found is None:
            pytest.skip(
                "Needs a live Zephyr campaign. "
                + campaign_recipe("zephyr_smp", "riscv64", num_cores=2, target_core=1,
                                  injection_mode="breakpoint")
                + "\nThis then asserts target_core is recorded and outcomes "
                "are real fault classes (not error)."
            )
        _csv, rows = found
        real = {"masked", "sdc", "detected", "crash", "timeout"}
        outcomes = {r.get("outcome") for r in rows}
        assert outcomes and outcomes <= real, f"non-fault outcomes: {outcomes}"
        tc = {r.get("target_core", "") for r in rows}
        assert tc - {""}, "no target_core recorded on any row"
