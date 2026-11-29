# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The golden window of a hardware run, from counter readings and host times.

The time trigger draws an injection time from the window a program runs
between fim_init and fim_exit. On a board the host cannot read that window
off its own clock:

- the host learns of the fim_exit stop late (the debug link polls the
  target), so resume to reported stop is too long by that latency;
- on some boards the cluster's counter keeps counting while halted (the
  ESP32-C3's debug park loop retires instructions, and dcsr.stopcount
  cannot be set).

So each golden run after the first measures two rates: halted (h, the
counter while the cluster sits still) and running (r, around one halt at a
known running time). The stretch from that halt to the reported fim_exit
then gives its running time D from counts = r*D + h*(host time - D).
On a board whose counter stops while halted, h is 0 and D = counts / r.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from typing import Any, Dict, List, Optional


@dataclass(frozen=True)
class Probe:
    """The halt at a known point of a golden run."""
    counts: int          # counted from the segment start to the read after the halt
    running_s: float     # resume to halt
    halted_s: float      # segment start to resume, plus halt to read


@dataclass(frozen=True)
class RunMeasure:
    """What one golden run read."""
    reported_s: float            # resume to the reported fim_exit (all segments)
    counted: int                 # counter from fim_init to the last read, uncorrected
    halted_rate: float = 0.0     # counts per second while halted
    probe: Optional[Probe] = None
    tail_counts: int = 0         # counted from the probe read to the last read
    tail_host_s: float = 0.0     # host time over that stretch


@dataclass(frozen=True)
class RunWindow:
    reported_s: float
    counted: int
    window_s: Optional[float]
    rate: Optional[float]
    halted_rate: float


# A running rate this close to the halted one leaves the solve unstable.
MIN_RATE_RATIO = 1.05


def run_window(m: RunMeasure) -> RunWindow:
    """The running time and counted instructions of one golden run; no
    window when it had no usable probe."""
    h = m.halted_rate
    if m.probe is None or m.probe.running_s <= 0:
        return RunWindow(m.reported_s, m.counted, None, None, h)
    rate = (m.probe.counts - h * m.probe.halted_s) / m.probe.running_s
    if rate <= MIN_RATE_RATIO * h or rate <= 0:
        return RunWindow(m.reported_s, m.counted, None, None, h)
    tail_running = (m.tail_counts - h * m.tail_host_s) / (rate - h)
    window = m.probe.running_s + max(0.0, tail_running)
    return RunWindow(m.reported_s, int(rate * window), window, rate, h)


def summarize(runs: List[RunWindow]) -> Dict[str, Any]:
    """The trace.json fields of a hardware golden. Without a single
    calibrated run the window falls back to the reported time, which
    includes the stop-report latency."""
    reported = statistics.median(r.reported_s for r in runs)
    windows = [r.window_s for r in runs if r.window_s]
    if windows:
        window = statistics.median(windows)
        spread = max(windows) - min(windows)
        calibrated = True
    else:
        window = reported
        spread = max(r.reported_s for r in runs) - min(r.reported_s for r in runs)
        calibrated = False
    counted = [r.counted for r in runs if r.window_s] or [r.counted for r in runs]
    return {
        "hardware_window_seconds": window,
        "hardware_window_spread_seconds": spread,
        "hardware_reported_seconds": reported,
        "hardware_stop_latency_seconds": max(0.0, reported - window),
        "hardware_window_calibrated": calibrated,
        "counted": int(statistics.median(counted)),
        "hardware_runs": [{"reported_s": round(r.reported_s, 6), "counted": r.counted,
                           "window_s": round(r.window_s, 6) if r.window_s else None,
                           "rate_per_s": round(r.rate) if r.rate else None,
                           "halted_rate_per_s": round(r.halted_rate)} for r in runs],
    }
