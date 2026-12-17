# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The stop check every runner shares when a campaign has `sampling:`.

The faultlist is drawn whole (num_injections entries, the cap) before any
injection runs, so entry i is the same whatever happens later. Runners hand
each finished injection to a SamplingController with its faultlist index.
The controller decides ONLY on the contiguous completed prefix 0..k-1 and
only at the fixed checkpoints of the rule (min_injections, then every
`batch`, then the cap). Two consequences:

* No completion-order bias. Crashes and timeouts take longest, so with
  several workers the first k results to arrive are mostly masked runs; a
  decision on them would stop early on an estimate biased toward masked.
  The prefix rule waits for the slow ones.
* The stop index depends only on the outcomes of entries before it, never
  on the number of workers or on timing: a campaign that stops at k ran
  exactly the first k entries a fixed campaign with the same seed runs.

Results of entries at or past the stop index that were already running are
discarded (counted in the record), so injections.csv holds exactly 0..k-1.
"""

from __future__ import annotations

import copy
import logging
import threading
from typing import Any, Callable, Dict, List, Mapping, Optional

from fim.analysis.sampling import SamplingRule, StopDecision, contiguous_prefix, evaluate

logger = logging.getLogger("fim.sampling")

INTERRUPTED = "interrupted"
WORKERS_FAILED = "workers_failed"


class SamplingController:
    """Thread-safe bookkeeping of one sampled campaign.

    outcome_of(result) -> str classifies one finished injection (the
    runner's classifier on a copy of the result). zone_of(index) -> str and
    zone_populations give the strata (their sizes weight them); None means
    one zone. fault_populations names, per zone drawn without replacement,
    the faults its draws are uniform over (see fim.analysis.sampling.Stratum).
    """

    def __init__(self, rule: SamplingRule, outcome_of: Callable[[Any], str],
                 zone_of: Optional[Callable[[int], str]] = None,
                 zone_populations: Optional[Mapping[str, float]] = None,
                 fault_populations: Optional[Mapping[str, Optional[float]]] = None):
        self.rule = rule
        self._outcome_of = outcome_of
        self._zone_of = zone_of
        self._zones = dict(zone_populations or {})
        self._fault_populations = dict(fault_populations or {})
        self._lock = threading.Lock()
        self._results: Dict[int, Any] = {}
        self._outcomes: Dict[int, str] = {}
        self._checkpoints = rule.checkpoints()
        self._next_cp = 0
        self.decision: Optional[StopDecision] = None
        self.history: List[dict] = []
        self.discarded = 0

    # -- what runners call ---------------------------------------------------

    @property
    def stopped(self) -> bool:
        return self.decision is not None and self.decision.stop

    @property
    def stop_index(self) -> Optional[int]:
        return self.decision.prefix if self.stopped else None

    def next_checkpoint(self) -> int:
        with self._lock:
            return self._checkpoints[min(self._next_cp, len(self._checkpoints) - 1)]

    def allowed_upto(self) -> int:
        """Indices below this may start. One batch past the next
        checkpoint: enough to keep workers busy while a slow injection
        holds the prefix, bounded so a stop wastes at most a batch."""
        if self.stopped:
            return self.decision.prefix
        return min(self.rule.cap, self.next_checkpoint() + self.rule.batch)

    def record(self, index: int, result: Any, outcome: Optional[str] = None) -> Optional[StopDecision]:
        """Store entry `index` and evaluate every checkpoint the contiguous
        prefix now covers. Returns the decision once it says stop."""
        if outcome is None:
            outcome = self._outcome_of(result)
        with self._lock:
            if self.stopped:
                if index >= self.decision.prefix:
                    self.discarded += 1
                return self.decision
            self._results[index] = result
            self._outcomes[index] = outcome
            prefix = contiguous_prefix(self._results)
            while self._next_cp < len(self._checkpoints) and \
                    self._checkpoints[self._next_cp] <= prefix:
                k = self._checkpoints[self._next_cp]
                self._next_cp += 1
                d = self._evaluate(k)
                self.history.append({"checkpoint": k, "binding": d.binding,
                                     "half_width": (d.intervals[d.binding].half_width
                                                    if d.binding else None),
                                     "valid": d.valid})
                if d.stop:
                    self.decision = d
                    # Results past k that arrived already are not part of the sample.
                    self.discarded += sum(1 for i in self._results if i >= k)
                    logger.info("sampling: stop at %d (%s, %s half-width %.5f)", k, d.reason,
                                d.binding, d.intervals[d.binding].half_width if d.binding else 0)
                    return d
                logger.info("sampling: checkpoint %d, %s half-width %.5f > %s, continue",
                            k, d.binding, d.intervals[d.binding].half_width if d.binding else 1.0,
                            self.rule.margin)
            return None

    def _evaluate(self, k: int) -> StopDecision:
        outcomes = [self._outcomes[i] for i in range(k)]
        zones = [self._zone_of(i) for i in range(k)] if self._zone_of else None
        return evaluate(self.rule, outcomes, zones, self._zones or None,
                        self._fault_populations or None)

    def finish(self, reason: Optional[str] = None) -> StopDecision:
        """Close the campaign: an interrupted or failed run is evaluated on
        its contiguous prefix and carries `reason`, not a rule decision."""
        with self._lock:
            if self.stopped:
                return self.decision
            k = contiguous_prefix(self._results)
            d = self._evaluate(k)
            d.stop = True
            d.reason = reason or d.reason
            self.discarded += sum(1 for i in self._results if i >= k)
            self.decision = d
            return d

    def sample(self) -> List[Any]:
        """The results of the stopped prefix, in index order."""
        with self._lock:
            k = self.decision.prefix if self.decision else contiguous_prefix(self._results)
            return [self._results[i] for i in range(k)]

    def record_dict(self) -> dict:
        d = self.decision
        return {
            "rule": {"margin": self.rule.margin, "confidence": self.rule.confidence,
                     "outcome": self.rule.outcome, "min_injections": self.rule.min_injections,
                     "batch": self.rule.batch, "strata": self.rule.strata,
                     "interval": self.rule.interval},
            "cap": self.rule.cap,
            "checkpoints": self._checkpoints,
            "stop_index": d.prefix if d else None,
            "stop_reason": d.reason if d else None,
            "binding_outcome": d.binding if d else None,
            "discarded_past_stop": self.discarded,
            "history": list(self.history),
        }


def classify_copy(classify: Callable[[List[Any]], None]) -> Callable[[Any], str]:
    """outcome_of for a runner whose classifier mutates results: classify a
    copy, so the final classification pass sees the result untouched."""
    def outcome_of(result: Any) -> str:
        if result is None:
            return "infrastructure_failure"
        # A pre-classified infrastructure_failure is kept by the classify
        # step itself (CampaignRunner._apply_classification).
        c = copy.copy(result)
        classify([c])
        return str(getattr(c, "outcome", None) or "unknown")
    return outcome_of


def run_in_order(controller: SamplingController, faultlist: List[Any],
                 run_one: Callable[[Any], Any]) -> List[Any]:
    """The single-worker loop: run entries in index order, stop when the
    controller says so. run_one(spec) returns the result."""
    for spec in faultlist:
        if controller.stopped:
            break
        result = run_one(spec)
        controller.record(spec.index, result)
    if not controller.stopped:
        controller.finish()
    return controller.sample()
