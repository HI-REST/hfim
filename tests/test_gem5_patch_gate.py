# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Patch-application gate on the deployed gem5.opt binary.

A source check only shows that the .patch FILE exists in the repo. This
gate checks that the DEPLOYED binary behaves like the patched one,
by scanning the most recent gem5 campaign for the symptom that the
patch fixes: per-injection state_dump.json landing.

A future `git pull` on nv-gem5 upstream silently undoes the
MemCtrl tracer null-guard at src/mem/mem_ctrl.cc:109. state_dump.json
stops landing per-injection. Without this gate, the source tree still
looks correct and every other test keeps passing - but variable-based
classification has silently regressed to UART fallback.
"""

from __future__ import annotations

import csv as _csv
import json as _json

import pytest
from conftest import (  # noqa: E402
    CAMPAIGN_MISSING_REASON,
    campaign_results as _campaign_results,
    campaign_recipe,
    campaign_repo as _campaign_repo,
)


_CAMPAIGN_RESULTS = _campaign_results()


def _latest_gem5_campaign_with_register_or_memory_target():
    """Most recent campaign that ran on the gem5 backend
    AND has register or memory in target_types. gem5 is detected by
    the presence of injection_0001/gem5_stdout.log (QEMU campaigns
    don't have that artefact).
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
        tt = meta.get("target_types") or []
        if not any(t in tt for t in ("register", "memory")):
            continue
        # state_dump.json only fires when the
        # benchmark has observable_outputs configured. fibonacci_noobs
        # is the explicit no-observable variant - exclude it so the
        # tracer null-guard check is on a benchmark that SHOULD emit
        # state_dump.
        bench = meta.get("benchmark", "")
        if "noobs" in bench:
            continue
        # gem5 signature: at least one injection produced gem5_stdout.log
        is_gem5 = any(
            (sub / "gem5_stdout.log").is_file()
            for sub in camp.iterdir()
            if sub.is_dir() and sub.name.startswith("injection_")
        )
        if not is_gem5:
            continue
        return camp
    return None


@pytest.mark.live_simulator
def test_deployed_binary_emits_state_dump():
    """The deployed gem5.opt has the MemCtrl tracer null-guard
    patch applied, evidenced by injection_NNNN/state_dump.json landing
    per-injection on the most recent register/memory gem5 campaign.

    Without the patch, no state_dump.json files
    materialize, even though injection_report.json does. That
    asymmetry is the signature of the regression.
    """
    camp = _latest_gem5_campaign_with_register_or_memory_target()
    if camp is None:
        pytest.skip(
            "Needs a recent gem5 register/memory campaign: "
            + campaign_recipe("fibonacci", "riscv64", simulator_backend="gem5",
                              target_types=["register"], num_injections=2, seed=7)
        )

    # Count state_dump.json files vs injection_report.json files.
    state_dumps = list(camp.glob("injection_*/state_dump.json"))
    inj_reports = list(camp.glob("injection_*/injection_report.json"))

    # injection_report should land regardless of patch status (it's
    # written from the inject path, not from the exit callback). If
    # it's missing too, something else is broken and we should not
    # silently blame the patch.
    if not inj_reports:
        pytest.skip(
            f"{camp.name} has no injection_report.json files; "
            "campaign may be incomplete. Not a missing-patch symptom."
        )

    # The load-bearing check.
    assert state_dumps, (
        f"{camp.name}: {len(inj_reports)} injection_report.json "
        f"files but 0 state_dump.json files. This is the exact pre-patch "
        f"signature of the nv-gem5 MemCtrl tracer null-guard regression. "
        f"Recovery: sync gem5/src/mem/mem_ctrl.cc from hfim-sim-gem5 "
        f"to the corresponding source path in the build server checkout, then run "
        f"`bash <hfim-sim-gem5>/scripts/server-side/build-gem5-nvmain.sh`. "
        f"The null-guards live in <hfim-sim-gem5>/gem5/src/mem/mem_ctrl.cc "
        f"(search for "
        f"'if (tracer)' and 'tracer(nullptr)' to confirm)."
    )

    # Stronger check: at least half the rows should have state_dump
    # (some can legitimately miss it if gem5 crashed mid-sim, but if
    # most are missing the patch is partially applied or unstable).
    ratio = len(state_dumps) / len(inj_reports)
    assert ratio >= 0.5, (
        f"{camp.name}: only {len(state_dumps)} of "
        f"{len(inj_reports)} rows have state_dump.json "
        f"({ratio:.0%}). Patch may be partially applied or the binary "
        f"is unstable."
    )
