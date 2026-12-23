# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The injection clock View.

How a campaign reaches the injection point and when it gives up: the
injection mode (icount, breakpoint, timer, stepi), the breakpoint kind, the
timer mode's instructions-to-seconds scale, the precise-stop margin, the
icount hang cutoff, and the per-injection wall-clock cap. The icount-to-timer
rule for backends without an instruction clock is a Resolver Derivation
(schema.ICOUNT_BACKENDS); this View only reads the result. The campaign, the
golden run and the campaign runner read these fields and no key.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Tuple

# Floor for an auto-derived timeout (seconds). Even a sub-second golden run
# needs headroom for QEMU/GDB bring-up, checkpoint continue, serial-feeder
# launch, and a fault that perturbs control flow into a longer-but-not-hung
# path. Below this floor an "auto" timeout would false-positive healthy runs
# as timeouts.
AUTO_TIMEOUT_FLOOR_S = 30.0
DEFAULT_TIMEOUT_FACTOR = 1.5
DEFAULT_TIMER_SCALE = 0.00001
# The wall cap of a gem5 Golden whose campaign states `timeout: auto`
# Three times the per-injection default of a gem5 run
# (GEM5Controller, 300 s): a Golden has no fault to cut it short, and a
# timing CPU over Ruby or NVMain simulates tens of thousands of
# instructions a second, so a benchmark of a few million instructions
# takes minutes, not the 60 s a QEMU Golden is given.
GEM5_GOLDEN_CAP_S = 900.0


@dataclass(frozen=True)
class InjectionClock:
    injection_mode: str
    breakpoint_kind: Optional[str]
    timer_scale_factor: float
    precise_stop_margin: int
    precise_stop_margin_forced: bool
    hang_icount_factor: Optional[float]
    timeout: Any                # as stated: seconds, or "auto"
    timeout_factor: float
    timeout_floor: float
    # How many golden wall times a run that hangs may take before its
    # budget stops it, or None: the backend's budget is no part of `auto`
    # (_auto_budget). RTL: the hang factor times a margin for a loaded host.
    auto_budget: Optional[float] = None

    @property
    def hardware_breakpoints(self) -> bool:
        return self.breakpoint_kind == "hardware"

    @property
    def timeout_auto(self) -> bool:
        return isinstance(self.timeout, str) and self.timeout.strip().lower() == "auto"

    def timeout_seconds(self, default: float = 300) -> float:
        """The stated cap, for a campaign whose timeout is not auto."""
        return float(self.timeout if self.timeout is not None else default)

    def golden_cap(self, default: float) -> float:
        """The wall cap of the Golden run: the campaign's
        timeout when it is a number, since an injection may take that long
        and so may its reference; `default` when it is auto, which scales
        from the Golden and so cannot bound it."""
        if self.timeout is None or self.timeout_auto:
            return float(default)
        return float(self.timeout)

    def auto_timeout(self, golden_s: Optional[float]) -> Tuple[float, bool]:
        """(cap, from_golden): factor x the golden's wall time, at least
        the floor; the floor alone when the golden did not record its time.
        On a backend whose budget stops a hang (auto_budget), factor x the
        time that budget takes, so a hang reaches it and is a timeout."""
        if golden_s and golden_s > 0:
            span = golden_s * (self.auto_budget or 1.0)
            return float(max(self.timeout_floor, math.ceil(self.timeout_factor * span))), True
        return float(self.timeout_floor), False

    def hang_cutoff(self, golden_icount: Optional[int]) -> Optional[int]:
        """hang_icount_factor x the golden's instruction count, or None when
        either is unknown."""
        if self.hang_icount_factor is None or not golden_icount or golden_icount <= 0:
            return None
        return round(float(self.hang_icount_factor) * golden_icount)


def _hang_factor(config: Mapping[str, Any]) -> Optional[float]:
    """The campaign's hang_icount_factor, else its backend's default (the
    controller class's default_hang_icount_factor; None for most)."""
    stated = config.get("hang_icount_factor")
    if stated is not None:
        return stated
    backend = str(config.get("simulator_backend") or "qemu")
    if backend == "qemu":
        return None
    from fim.core import controller_class
    try:
        cls = controller_class(backend)
    except ImportError:
        return None
    return getattr(cls, "default_hang_icount_factor", None) if cls is not None else None


def _auto_budget(config: Mapping[str, Any], hang: Optional[float]) -> Optional[float]:
    """The golden wall times a hang takes to reach the budget, for a backend
    whose controller class sets auto_timeout_load_margin (RTL): its hang
    factor (a budget in cycles from reset, so a run takes about that many
    golden times) times that margin. None elsewhere: QEMU, gem5, OVP and
    the boards keep factor x the golden."""
    backend = str(config.get("simulator_backend") or "qemu")
    if backend == "qemu" or hang is None:
        return None
    from fim.core import controller_class
    try:
        cls = controller_class(backend)
    except ImportError:
        return None
    margin = getattr(cls, "auto_timeout_load_margin", None) if cls is not None else None
    if margin is None:
        return None
    try:
        return float(hang) * float(margin)
    except (TypeError, ValueError):
        return None


def injection_clock(config: Mapping[str, Any]) -> InjectionClock:
    from fim.utils.config import INJECTION_MODE_DEFAULT
    g = config.get
    hang = _hang_factor(config)
    return InjectionClock(
        injection_mode=g("injection_mode", INJECTION_MODE_DEFAULT) or INJECTION_MODE_DEFAULT,
        breakpoint_kind=g("breakpoint_kind"),
        timer_scale_factor=float(g("timer_scale_factor", DEFAULT_TIMER_SCALE)),
        precise_stop_margin=int(g("precise_stop_margin", 0) or 0),
        precise_stop_margin_forced=bool(g("precise_stop_margin_i_know_it_is_broken")),
        hang_icount_factor=hang,
        timeout=g("timeout"),
        timeout_factor=float(g("timeout_factor", DEFAULT_TIMEOUT_FACTOR)),
        timeout_floor=float(g("timeout_floor", AUTO_TIMEOUT_FLOOR_S)),
        auto_budget=_auto_budget(config, hang),
    )
