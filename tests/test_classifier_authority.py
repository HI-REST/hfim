# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Classifier authority checks.

When observable_outputs is configured AND state_dump.json is harvested,
the byte-level state_dump is authoritative. UART is fallback only when
no observable_outputs exist (QEMU benchmarks without them).

- state_dump byte-equal golden => outcome MUST be masked.
- state_dump byte-differs from golden => outcome MUST be sdc.
- classifier.py carries a load-bearing authority comment.
"""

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
_CAMPAIGN_GOLDEN_BASE = (_campaign_repo() / "golden" if _campaign_repo() else None)


def _campaign_golden_for_campaign(camp: Path) -> Path:
    """Pick the simulator-namespaced golden when a campaign came
    from gem5, otherwise fall back to the un-namespaced path.

    Detection: any injection_*/gem5_stdout.log under the campaign
    means it ran on gem5.
    """
    is_gem5 = any(
        (sub / "gem5_stdout.log").is_file()
        for sub in camp.iterdir()
        if sub.is_dir() and sub.name.startswith("injection_")
    )
    parts = camp.name.split("_")
    if len(parts) >= 4 and len(parts[-3]) == 8 and parts[-3].isdigit():
        bench_arch = "_".join(parts[:-3])
    else:
        bench_arch = camp.name
    for cand in (
        _CAMPAIGN_GOLDEN_BASE / f"{bench_arch}_{'gem5' if is_gem5 else 'qemu'}" / "observable_state.json",
        _CAMPAIGN_GOLDEN_BASE / bench_arch / "observable_state.json",
    ):
        if cand.is_file():
            return cand
    return cand  # last candidate, even if missing - caller skips on absence


def _latest_memory_campaign_with_state_dump(require_outcome: str = None):
    """Most recent fibonacci memory campaign whose injection_NNNN/
    state_dump.json files are harvested. Pass require_outcome="sdc"
    to skip past
    all-masked recent campaigns and find an SDC-rich older one.
    """
    if _CAMPAIGN_RESULTS is None or not _CAMPAIGN_RESULTS.is_dir():
        return None
    for camp in sorted(
        _CAMPAIGN_RESULTS.glob("fibonacci_riscv64_*"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    ):
        if not (camp / "injections.csv").is_file():
            continue
        meta_path = camp / "metadata.json"
        if not meta_path.is_file():
            continue
        try:
            meta = _json.loads(meta_path.read_text())
            if "memory" not in (meta.get("target_types") or []):
                continue
            if require_outcome is not None:
                stats = meta.get("statistics", {})
                bucket = stats.get(require_outcome, {})
                count = (bucket.get("count", 0)
                         if isinstance(bucket, dict) else (bucket or 0))
                if count < 1:
                    continue
        except (OSError, ValueError):
            continue
        # require at least one harvested state_dump.json
        for sub in camp.iterdir():
            if sub.is_dir() and sub.name.startswith("injection_") \
                    and (sub / "state_dump.json").is_file():
                return camp
    return None


def _row_state_dump(camp: Path, inj_id: int) -> Path | None:
    for pat in (f"injection_{inj_id:04d}", f"injection_{inj_id}"):
        p = camp / pat / "state_dump.json"
        if p.is_file():
            return p
    return None


@pytest.mark.live_simulator
def test_byte_clean_means_masked():
    """For every row where state_dump byte-equals golden, the
    classifier MUST have set outcome=masked. Never SDC.
    """
    from tests.tools.compare_state_dump import all_clean, diff_state_dumps

    camp = _latest_memory_campaign_with_state_dump()
    if camp is None:
        pytest.skip(
            "Needs a memory campaign with per-injection state_dump.json: "
            + campaign_recipe("fibonacci", "riscv64", simulator_backend="gem5",
                              target_types=["memory"], num_injections=10, seed=7)
        )
    golden = _campaign_golden_for_campaign(camp)
    if not golden.is_file():
        pytest.skip(f"Needs golden for {camp.name} (none found)")

    rows = list(_csv.DictReader((camp / "injections.csv").open()))
    violations = []
    checked = 0
    for r in rows:
        inj_id = int(r["injection_id"])
        dump = _row_state_dump(camp, inj_id)
        if dump is None:
            continue
        if all_clean(diff_state_dumps(golden, dump)):
            checked += 1
            if r["outcome"] != "masked":
                violations.append(
                    f"injection_{inj_id}: state_dump clean but "
                    f"outcome={r['outcome']!r}"
                )

    if checked == 0:
        pytest.skip(
            f"{camp.name}: no rows with byte-clean state_dump "
            "found; campaign needs a mix of outcomes to exercise the gate."
        )
    assert not violations, (
        f"{len(violations)} of {checked} byte-clean rows were "
        f"misclassified:\n  " + "\n  ".join(violations[:5])
    )


@pytest.mark.live_simulator
def test_byte_diff_means_sdc():
    """For every row where state_dump byte-differs from golden,
    the classifier MUST have set outcome=sdc. Never MASKED.
    (Subject to the row also being a successful exit; crash/timeout
    rows are ignored - they belong to other classifier branches.)
    """
    from tests.tools.compare_state_dump import all_clean, diff_state_dumps

    camp = _latest_memory_campaign_with_state_dump(require_outcome="sdc")
    if camp is None:
        pytest.skip(
            "Needs a memory campaign with per-injection state_dump.json "
            "and at least one SDC row."
        )
    golden = _campaign_golden_for_campaign(camp)
    if not golden.is_file():
        pytest.skip(f"Needs golden for {camp.name} (none found)")

    rows = list(_csv.DictReader((camp / "injections.csv").open()))
    violations = []
    checked = 0
    for r in rows:
        # Only inspect rows that ran to completion. Crashes/timeouts are
        # classified by other branches and aren't on this authority gate.
        if r["outcome"] not in ("masked", "sdc"):
            continue
        inj_id = int(r["injection_id"])
        dump = _row_state_dump(camp, inj_id)
        if dump is None:
            continue
        if not all_clean(diff_state_dumps(golden, dump)):
            checked += 1
            if r["outcome"] != "sdc":
                violations.append(
                    f"injection_{inj_id}: state_dump differs but "
                    f"outcome={r['outcome']!r}"
                )

    if checked == 0:
        pytest.skip(
            f"{camp.name}: no rows with byte-different state_dump "
            "found; campaign needs at least one true SDC to exercise the gate."
        )
    assert not violations, (
        f"{len(violations)} of {checked} byte-diff rows were "
        f"misclassified:\n  " + "\n  ".join(violations[:5])
    )


def test_classifier_authority_comment_present():
    """fim/analysis/classifier.py carries a comment naming the
    authority: state_dump wins when observable_outputs is configured.
    Offline grep gate so a refactor that drops the comment fails CI.
    """
    src = (Path(__file__).resolve().parent.parent
           / "fim" / "analysis" / "classifier.py").read_text()
    # Either of these phrases is acceptable; just confirm the load-bearing
    # rule is documented near the variable-based branch.
    needles = [
        "state_dump wins",
        "byte-level state_dump is authoritative",
        "variable-based comparison takes precedence",
    ]
    assert any(n in src for n in needles), (
        "classifier.py is missing the load-bearing authority "
        f"comment. Expected one of {needles}."
    )
