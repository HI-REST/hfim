# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The injection integrity verdict: did the fault that ran match the fault
the faultlist documents?

A backend whose injector writes a report of the fault it applied (gem5's
injection_report.json) hands that report and the fault it was asked for to
report_rejection(). A disagreement means the run measured a different fault
from the one injections.csv records: the row is an infrastructure failure,
never a fault outcome.

The verdict travels on InjectionRun.rejected, a field of its own, so no other
diagnostic of the run (an error message, gem5 teardown noise) can mask it.
BaseCampaign copies it onto InjectionResult.injection_rejected, and the
classifier treats a rejected row as terminal: classify_batch sets
infrastructure_failure before anything else, and no outcome override
(cache ECC, tag parity, endurance) applies to it.
"""

from __future__ import annotations

from typing import Any, Mapping, Optional

REJECTION_PREFIX = "infrastructure failure: injection rejected"


def _as_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value), 0)
    except (TypeError, ValueError):
        return None


def report_rejection(requested: Any,
                     report: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Why the reported fault is not the requested one, or None.

    `requested` carries the fault the backend was asked for:
    target_type, fault_mask and instruction_count. `report` is the
    backend's own record of the fault it applied.

    The check runs only when a nonzero mask was requested: an explicit zero
    keeps the documented contract that the injector picks the bit itself
    (it says so with mask_source=rng_fallback). With no report there is no
    fault to compare; the run that wrote none is already an infrastructure
    failure (or a timeout) on its own evidence.
    """
    if requested is None or not report:
        return None
    want_mask = int(getattr(requested, "fault_mask", 0) or 0)
    if not want_mask:
        return None
    target = getattr(requested, "target_type", "") or "fault"

    # The instant: the report's instruction_count is the absolute retired
    # count at which the fault landed, the faultlist's instruction_count.
    want_ic = int(getattr(requested, "instruction_count", 0) or 0)
    got_ic = report.get("instruction_count")
    if want_ic and got_ic is not None:
        got = _as_int(got_ic)
        if got is not None and got != want_ic:
            return (
                f"{REJECTION_PREFIX}: injection_report instruction_count "
                f"{got} disagrees with the faultlist instruction_count "
                f"{want_ic} for {target}; the fault landed at a different "
                "instant than injections.csv documents"
            )

    # The bits: the report must echo the requested mask, and must not say
    # the injector drew its own.
    reported = _as_int(report.get("fault_mask", "0x0"))
    source = report.get("mask_source")
    if reported is None:
        return None
    if reported != want_mask or source == "rng_fallback":
        return (
            f"{REJECTION_PREFIX}: injection_report fault_mask 0x{reported:x} "
            f"(mask_source={source}) disagrees with the faultlist mask "
            f"0x{want_mask:x} for {target}; the injected bit is not the one "
            "injections.csv documents"
        )
    return None


def with_rejection(error_message: Optional[str],
                   rejected: Optional[str]) -> Optional[str]:
    """The error message with the verdict leading it, ahead of any other
    diagnostic of the run (gem5 teardown noise, for one)."""
    if not rejected or (error_message or "").startswith(rejected):
        return error_message
    return f"{rejected} | {error_message}" if error_message else rejected


def settle(result: Any, rejected: Optional[str]) -> None:
    """Carry a run's integrity verdict onto its InjectionResult.

    The verdict goes on result.injection_rejected (what the classifier
    reads) and leads the row's error_message (what injections.csv shows).
    """
    result.injection_rejected = rejected or None
    result.error_message = with_rejection(result.error_message, rejected)
