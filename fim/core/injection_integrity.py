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
# Outcome.INFRASTRUCTURE_FAILURE's value (fim.analysis.classifier), spelled
# here so the core does not import the analysis package.
INFRASTRUCTURE_FAILURE = "infrastructure_failure"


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

    Two independent checks:
      - The instant. Every requested instruction_count, 0 included, must be
        the report's instruction_count (the absolute retired count at
        which the fault landed). It does not depend on the mask: a target
        whose injector draws its own bits still lands at an instant.
      - The bits, when a nonzero mask was requested. An explicit zero keeps
        the documented contract that the injector picks the bits itself.
    A report that does not state a field it is checked on cannot confirm
    the fault, and is a rejection too. With no report at all there is no
    fault to compare: the run that wrote none is already an infrastructure
    failure (or a timeout) on its own evidence.
    """
    if requested is None or not report:
        return None
    target = getattr(requested, "target_type", "") or "fault"

    want_ic = getattr(requested, "instruction_count", None)
    if want_ic is not None:
        want_ic = int(want_ic)
        got_ic = _as_int(report.get("instruction_count"))
        if got_ic is None:
            return (
                f"{REJECTION_PREFIX}: injection_report states no instruction_count "
                f"(asked for {want_ic}) for {target}; the instant the fault landed "
                "is not known"
            )
        if got_ic != want_ic:
            return (
                f"{REJECTION_PREFIX}: injection_report instruction_count "
                f"{got_ic} disagrees with the faultlist instruction_count "
                f"{want_ic} for {target}; the fault landed at a different "
                "instant than injections.csv documents"
            )

    want_mask = int(getattr(requested, "fault_mask", 0) or 0)
    if not want_mask:
        return memory_write_rejection(requested, report)
    reported = _as_int(report.get("fault_mask"))
    source = report.get("mask_source")
    if reported is None:
        return (
            f"{REJECTION_PREFIX}: injection_report states no fault_mask "
            f"(asked for 0x{want_mask:x}) for {target}; the injected bits are "
            "not known"
        )
    if reported != want_mask or source == "rng_fallback":
        return (
            f"{REJECTION_PREFIX}: injection_report fault_mask 0x{reported:x} "
            f"(mask_source={source}) disagrees with the faultlist mask "
            f"0x{want_mask:x} for {target}; the injected bit is not the one "
            "injections.csv documents"
        )
    return memory_write_rejection(requested, report)


def memory_write_rejection(requested: Any,
                           report: Mapping[str, Any]) -> Optional[str]:
    """Why a memory write is not the memory fault requested, or None.

    Applies to a requested memory fault that names its width (fault_size,
    the memory_access_size bytes). The report must say, in the injector's
    own words, that it wrote those bytes at that address and that the
    value before and after differ by exactly the fault:
      - fault_size: the bytes the injector read and wrote. An injector
        that does not report it predates --fault-size (hfim-sim-gem5
        23.4.0) and may have written another width: its run cannot be
        trusted, whatever its version string says.
      - target: the address it wrote; the faultlist's for a targeted
        fault, an address aligned to the access for the random fallback.
      - original_value and faulty_value: no bit at or above the width, no
        bit outside the mask changed, every mask bit holds the model's
        value (fault_models.written_fault_error). A flip that changed
        nothing is a rejection; a stuck-at whose bits already held the
        value is not.
    """
    if getattr(requested, "target_type", "") != "memory":
        return None
    size = getattr(requested, "fault_size", None)
    if size is None:
        return None
    from fim.core.fault_models import memory_fault_width, written_fault_error
    size = int(size)
    width = 8 * size
    what = f"memory fault ({memory_fault_width(size)})"

    got_size = _as_int(report.get("fault_size"))
    if got_size != size:
        stated = "states no fault_size" if got_size is None else f"fault_size {got_size}"
        return (
            f"{REJECTION_PREFIX}: injection_report {stated} for a {size}-byte "
            f"{what}; the injector does not take --fault-size (hfim-sim-gem5 "
            "23.4.0 or newer) or wrote another width"
        )

    target = str(report.get("target") or "")
    address = None
    if target.startswith("mem[") and target.endswith("]"):
        address = _as_int(target[4:-1])
    if address is None:
        return (
            f"{REJECTION_PREFIX}: injection_report target {target!r} names no "
            f"memory address for the {what}"
        )
    want_name = str(getattr(requested, "target_name", "") or "").strip()
    if want_name:
        want = _as_int(want_name)
        if want != address:
            return (
                f"{REJECTION_PREFIX}: injection_report wrote 0x{address:x}, the "
                f"faultlist names {want_name} for the {what}"
            )
    elif address % size:
        return (
            f"{REJECTION_PREFIX}: injection_report wrote 0x{address:x}, which "
            f"is not aligned to the {what}"
        )

    mask = _as_int(report.get("fault_mask"))
    original = _as_int(report.get("original_value"))
    written = _as_int(report.get("faulty_value"))
    if mask is None or original is None or written is None:
        return (
            f"{REJECTION_PREFIX}: injection_report does not state the mask and "
            f"the values before and after for the {what}"
        )
    model = str(getattr(requested, "fault_model", "") or report.get("fault_model") or "")
    wrong = written_fault_error(model, original, written, mask, width)
    if wrong:
        return f"{REJECTION_PREFIX}: the {what} at 0x{address:x} was not written: {wrong}"
    return None


def is_rejection(error_message: Optional[str]) -> bool:
    """Whether an error message carries an integrity rejection (a row read
    back from injections.csv has the message, not the flag)."""
    return bool(error_message) and REJECTION_PREFIX in error_message


def with_rejection(error_message: Optional[str],
                   rejected: Optional[str]) -> Optional[str]:
    """The error message with the verdict leading it, ahead of any other
    diagnostic of the run (gem5 teardown noise, for one)."""
    if not rejected or (error_message or "").startswith(rejected):
        return error_message
    return f"{rejected} | {error_message}" if error_message else rejected


def settle(result: Any, rejected: Optional[str]) -> None:
    """Carry a run's integrity verdict onto its InjectionResult.

    The verdict goes on result.injection_rejected and leads the row's
    error_message (what injections.csv shows). A rejected row's outcome is
    infrastructure_failure from this moment: the campaign's own return
    shows it before any classification, and no producer or outcome
    override can replace it (fim.analysis.classifier.outcome_is_final).
    """
    result.injection_rejected = rejected or None
    result.error_message = with_rejection(result.error_message, rejected)
    if rejected:
        result.outcome = INFRASTRUCTURE_FAILURE
