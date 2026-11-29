# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The golden window arithmetic, with plain numbers (fim/core/hardware_window.py)."""

import pytest

from fim.core.hardware_window import Probe, RunMeasure, run_window, summarize


def _measure(r, h, probe_run, probe_halted, tail_run, tail_halted):
    """A run whose program runs `probe_run` s, is probed, runs `tail_run`
    s more, with the given halted stretches, at running rate r and halted
    rate h."""
    probe = Probe(counts=int(r * probe_run + h * probe_halted),
                  running_s=probe_run, halted_s=probe_halted)
    return RunMeasure(reported_s=probe_run + tail_run + tail_halted,
                      counted=int(r * (probe_run + tail_run) + h * (probe_halted + tail_halted)),
                      halted_rate=h, probe=probe,
                      tail_counts=int(r * tail_run + h * tail_halted),
                      tail_host_s=tail_run + tail_halted)


def test_counter_that_stops_while_halted():
    """Spike rig: h = 0, so the tail is counts / r and only the latency of
    the stop report has to come out."""
    w = run_window(_measure(r=1e9, h=0.0, probe_run=0.3, probe_halted=0.2,
                            tail_run=0.85, tail_halted=0.35))
    assert w.window_s == pytest.approx(1.15, rel=1e-6)
    assert w.rate == pytest.approx(1e9, rel=1e-6)
    assert w.counted == pytest.approx(1.15e9, rel=1e-6)


def test_counter_that_runs_while_halted():
    """ESP32-C3 figures: 143 M/s running, 87 M/s halted, 0.65 s report
    latency and 0.3 s of reads in the tail: the window is the 2.81 s the
    program runs, not the 3.47 s the host saw."""
    w = run_window(_measure(r=143e6, h=87e6, probe_run=0.7, probe_halted=0.4,
                            tail_run=2.11, tail_halted=0.95))
    assert w.window_s == pytest.approx(2.81, abs=1e-3)
    assert w.rate == pytest.approx(143e6, rel=1e-4)
    assert w.counted == pytest.approx(143e6 * 2.81, rel=1e-3)


def test_no_probe_gives_no_window():
    w = run_window(RunMeasure(reported_s=3.5, counted=850_000_000))
    assert w.window_s is None and w.rate is None and w.counted == 850_000_000


def test_running_rate_too_close_to_the_halted_one_is_rejected():
    w = run_window(_measure(r=88e6, h=87e6, probe_run=0.7, probe_halted=0.4,
                            tail_run=2.0, tail_halted=0.9))
    assert w.window_s is None


def test_summary_takes_the_median_of_calibrated_runs():
    runs = [run_window(RunMeasure(reported_s=3.72, counted=854_000_000)),
            run_window(_measure(143e6, 87e6, 0.7, 0.4, 2.11, 0.95)),
            run_window(_measure(143e6, 87e6, 0.7, 0.4, 2.112, 0.95))]
    s = summarize(runs)
    assert s["hardware_window_calibrated"] is True
    assert s["hardware_window_seconds"] == pytest.approx(2.811, abs=2e-3)
    assert s["hardware_window_spread_seconds"] == pytest.approx(0.002, abs=1e-4)
    assert s["hardware_stop_latency_seconds"] == pytest.approx(
        s["hardware_reported_seconds"] - s["hardware_window_seconds"])
    assert [r["window_s"] is None for r in s["hardware_runs"]] == [True, False, False]


def test_summary_without_a_probe_falls_back_to_the_reported_time():
    s = summarize([run_window(RunMeasure(reported_s=2.0, counted=10)),
                   run_window(RunMeasure(reported_s=2.2, counted=12))])
    assert s["hardware_window_calibrated"] is False
    assert s["hardware_window_seconds"] == pytest.approx(2.1)
