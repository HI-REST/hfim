# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The classification View.

What an injection observes and how its outcome is decided: the benchmark's
detection string, the comparison mode, the crash patterns, the observable
outputs (compared variables, memory regions, per-variable tolerances,
witnesses recorded at injection time), the state capture function, the
completion patterns that end a run, and the per-injection register dump.
The campaign and the campaign runner read these fields and no key. The
golden run's half of the same rules is GoldenSpec (fim.core.golden_view);
both use one completion-pattern default and one witness-only filter.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

from fim.core.golden_view import (compared_variables, default_completion_patterns,
                                  memory_regions)


def uses_gem5_state_dump(config: Mapping[str, Any]) -> bool:
    """Only these goldens depend on gem5's observable-state decoder."""
    return (str(config.get("simulator_backend") or "").startswith("gem5")
            and bool(config.get("observable_outputs")))


def _as_list(value) -> Optional[List[str]]:
    """A Setting that takes one string or a list of them."""
    if value is None:
        return None
    return [value] if isinstance(value, str) else list(value)


@dataclass(frozen=True)
class ClassifierSpec:
    detection_string: Optional[str]
    comparison_mode: Optional[str]
    crash_patterns: Optional[Tuple[str, ...]]   # None when unstated
    observable_outputs: Optional[Mapping[str, Any]]
    state_capture_function: Optional[str]
    completion_patterns: Optional[List[str]]
    save_register_dump: bool

    @property
    def strict(self) -> bool:
        return self.comparison_mode == "strict"

    @property
    def observes(self) -> bool:
        """The benchmark publishes observables (a non-empty value)."""
        return bool(self.observable_outputs)

    def compared_variables(self) -> List[Any]:
        return compared_variables(self.observable_outputs)

    def memory_regions(self) -> List[Any]:
        return memory_regions(self.observable_outputs)

    def variables(self) -> List[Any]:
        """Every declared observable variable, witnesses included."""
        return list((self.observable_outputs or {}).get("variables") or [])

    @property
    def record_at_injection(self) -> bool:
        return bool((self.observable_outputs or {}).get("record_at_injection", False))

    def tolerances(self) -> Dict[str, float]:
        """Per-variable tolerances; they apply under comparison: tolerance
        only (the documented contract), exact mode ignores them."""
        obs = self.observable_outputs or {}
        if obs.get("comparison") != "tolerance":
            return {}
        from fim.analysis.observable_state import checked_tolerance
        return {v["name"]: checked_tolerance(v["tolerance"], v["name"])
                for v in self.compared_variables() if v.get("name") and v.get("tolerance") is not None}

    def campaign_completion_patterns(self) -> Optional[List[str]]:
        """The stated completion_patterns; else, for a benchmark publishing
        observables, the default patterns; else None."""
        if self.completion_patterns:
            return self.completion_patterns
        if not self.observes:
            return None
        return default_completion_patterns(self.detection_string)


def classifier_spec(config: Optional[Mapping[str, Any]]) -> ClassifierSpec:
    config = config or {}
    g = config.get
    crash = _as_list(g("crash_patterns"))
    return ClassifierSpec(
        detection_string=g("detection_string"),
        comparison_mode=g("comparison_mode"),
        crash_patterns=tuple(crash) if crash is not None else None,
        observable_outputs=g("observable_outputs"),
        state_capture_function=g("state_capture_function"),
        completion_patterns=g("completion_patterns"),
        save_register_dump=bool((g("results") or {}).get("save_register_dump", False)),
    )
