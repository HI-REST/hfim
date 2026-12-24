# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Regression pins: outcome ownership.

The classifier owns the outcome vocabulary and the verdict. Every other
producer must (a) derive its outcome lists from the Outcome enum and (b)
never invent a silicon verdict (masked / crash) for a run that produced no
evidence. Offline-only by design: pure Python contracts, no simulator.
"""

from __future__ import annotations

import pathlib
import re

import pytest

from fim.analysis.classifier import (
    CORE_OUTCOME_ORDER, REPORT_OUTCOME_ORDER, SILICON_OUTCOMES,
    Outcome, OutcomeClassifier,
)

FIM = pathlib.Path(__file__).resolve().parents[1] / "fim"

# A hand-typed outcome list looks like three or more of the core outcome
# strings quoted in one bracket/brace literal.
_CORE = ["masked", "sdc", "detected", "crash", "timeout"]
_LIST_RE = re.compile(
    r"[\[\{(]\s*(?:['\"](?:" + "|".join(_CORE) + r")['\"]\s*,\s*){3,}"
)


def test_vocabulary_derives_from_enum():
    assert set(CORE_OUTCOME_ORDER) == {
        Outcome.MASKED.value, Outcome.SDC.value, Outcome.DETECTED.value,
        Outcome.CRASH.value, Outcome.TIMEOUT.value, Outcome.UNKNOWN.value,
        Outcome.INFRASTRUCTURE_FAILURE.value,
    }
    assert set(REPORT_OUTCOME_ORDER) == set(CORE_OUTCOME_ORDER) - {Outcome.INFRASTRUCTURE_FAILURE.value}
    assert REPORT_OUTCOME_ORDER[0] == Outcome.SDC.value
    # every enum member is either silicon or explicitly framework-side
    assert Outcome.INFRASTRUCTURE_FAILURE.value not in SILICON_OUTCOMES
    assert Outcome.UNKNOWN.value not in SILICON_OUTCOMES
    for o in Outcome:
        if o.value not in (Outcome.UNKNOWN.value,
                           Outcome.INFRASTRUCTURE_FAILURE.value):
            assert o.value in SILICON_OUTCOMES, o


def test_the_summary_order_has_every_outcome_once():
    from fim.analysis.classifier import SUMMARY_OUTCOME_ORDER
    assert sorted(SUMMARY_OUTCOME_ORDER) == sorted(o.value for o in Outcome)


def test_no_hand_typed_outcome_lists_outside_classifier():
    offenders = []
    for path in FIM.rglob("*.py"):
        if path.name == "classifier.py":
            continue
        text = path.read_text(errors="replace")
        if _LIST_RE.search(text):
            offenders.append(str(path.relative_to(FIM.parent)))
    assert not offenders, f"hand-typed outcome lists: {offenders}"


def test_worker_exception_is_infrastructure_failure_not_crash():
    """gem5_parallel_runner: a worker that raised never wrote a fault, so
    the classifier must not count it as a simulated crash."""
    import inspect
    from fim.campaigns import gem5_parallel_runner as runner
    src = inspect.getsource(runner)
    assert 'error_message=(\n                                    "infrastructure failure: worker "' in src
    # and the classifier honours that marker ahead of CRASH
    clf = OutcomeClassifier(detection_string="X", golden_output="ok")
    verdict = clf.classify(
        False, False, "",
        error_message="infrastructure failure: worker exception: boom",
        exit_code=None)
    assert verdict == Outcome.INFRASTRUCTURE_FAILURE


# The worker-side twin of this rule (a missing CSV row plus rc==0 is NOT
# masked) lives in server/hfim_server/worker/agent.py; it is pinned
# by server/tests/test_outcome_ownership_worker.py. What core owns is the
# classifier contract both sides rely on, asserted above and below.


def test_missing_observed_state_never_yields_silicon_verdict():
    """Classifier contract the producers rely on: with a state comparator
    configured and no observed state, the verdict is never masked/sdc."""
    class _Cmp:
        def compare(self, *a, **k):  # pragma: no cover - must not be reached
            raise AssertionError("compare() reached with observed_state=None")
    clf = OutcomeClassifier(detection_string="X", state_comparator=_Cmp())
    verdict = clf.classify(False, False, "", None, 0, observed_state=None)
    assert verdict not in (Outcome.MASKED, Outcome.SDC)


def test_prune_keeps_zero_valued_columns():
    """A column whose only values are 0 (cache way 0, set 0) is data, not
    an empty column. Pruning it from injections.csv would make explicit
    set/way campaigns with way=0 unverifiable."""
    from fim.analysis.consolidate import prune_empty_columns
    rows = [{"injection_id": 1, "set": 45, "way": 0, "block_offset": ""},
            {"injection_id": 2, "set": 45, "way": 0, "block_offset": None}]
    kept = prune_empty_columns(["injection_id", "set", "way", "block_offset"], rows)
    assert "way" in kept and "set" in kept and "block_offset" not in kept
