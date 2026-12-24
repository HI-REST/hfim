# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""The statistics of fim/analysis/sampling.py against the literature.

Published values: Leveugle et al. (DATE 2009) sample sizes, Newcombe (1998)
Wilson and Clopper-Pearson intervals. Brute force: Clopper-Pearson against
the binomial tails it inverts, the stratified variance against simulation.
Monte Carlo: coverage of Wilson against Wald (Brown, Cai, DasGupta 2001) and
of the whole sequential stop rule (Chow, Robbins 1965). Seeds are fixed, so
every run checks the same numbers.
"""

import math
import random

import pytest

from fim.analysis import sampling as S


# ---------------------------------------------------------------------------
# Leveugle et al., DATE 2009
# ---------------------------------------------------------------------------

def test_leveugle_published_sizes_with_the_papers_t():
    # e = 1 %, p = 0.5, large N: 9604 at 95 % (t = 1.96), 16587 at 99 %
    # (t = 2.5758), the values the paper gives.
    assert S.leveugle_sample_size(0.01, t=1.96) == 9604
    assert S.leveugle_sample_size(0.01, t=2.5758) == 16587


def test_leveugle_with_the_exact_quantile_rounds_up():
    # The exact 99 % quantile 2.575829... gives 16587.24 -> 16588: one
    # injection more than the paper's rounded t, never fewer (SPEC deviation 1).
    assert S.leveugle_sample_size(0.01, 0.95) == 9604
    assert S.leveugle_sample_size(0.01, 0.99) == 16588
    assert S.leveugle_sample_size(0.05, 0.95) == 385
    assert S.leveugle_sample_size(0.03, 0.95) == 1068


def test_leveugle_finite_population_is_the_papers_formula():
    t = S.z_value(0.95)
    for N in (100, 5_000, 1_000_000, 10**9):
        for e in (0.01, 0.02, 0.05):
            for p in (0.5, 0.1, 0.01):
                expected = N / (1 + e * e * (N - 1) / (t * t * p * (1 - p)))
                assert S.leveugle_sample_size(e, 0.95, p, population=N) == \
                    math.ceil(expected - 1e-9)


def test_leveugle_limits():
    # N -> infinity gives n0; a tiny population needs (almost) all of it.
    big = S.leveugle_sample_size(0.01, population=10**12)
    assert big == S.leveugle_sample_size(0.01)
    assert S.leveugle_sample_size(0.01, population=50) == 50
    # Drawn with replacement, N does not shrink n.
    assert S.leveugle_sample_size(0.01, population=1000, with_replacement=True) == 9604
    # The margin is the formula's inverse.
    n = S.leveugle_sample_size(0.02)
    assert S.leveugle_margin(n) <= 0.02 < S.leveugle_margin(n - 1)


@pytest.mark.parametrize("bad", [0, 0.5, -0.1, 1.2])
def test_leveugle_refuses_a_margin_outside_the_domain(bad):
    with pytest.raises(ValueError):
        S.leveugle_sample_size(bad)


# ---------------------------------------------------------------------------
# Wilson and Clopper-Pearson: Newcombe (1998) worked examples
# ---------------------------------------------------------------------------

NEWCOMBE = [
    # x, n, Wilson (lower, upper), Clopper-Pearson (lower, upper), 95 %
    (81, 263, (0.2553, 0.3662), (0.2527, 0.3676)),
    (15, 148, (0.0624, 0.1605), (0.0578, 0.1617)),
    (0, 20, (0.0000, 0.1611), (0.0000, 0.1684)),
    (1, 29, (0.0061, 0.1718), (0.0009, 0.1776)),
]


@pytest.mark.parametrize("x,n,wilson,cp", NEWCOMBE)
def test_intervals_match_newcombe_1998(x, n, wilson, cp):
    w = S.wilson_interval(x, n, 0.95)
    c = S.clopper_pearson_interval(x, n, 0.95)
    assert (round(w.lower, 4), round(w.upper, 4)) == wilson
    assert (round(c.lower, 4), round(c.upper, 4)) == cp


def test_clopper_pearson_closed_forms_at_the_edges():
    # x = 0: upper = 1 - (alpha/2)^(1/n); x = n: lower = (alpha/2)^(1/n).
    for n in (1, 5, 37, 300, 2000):
        c0 = S.clopper_pearson_interval(0, n)
        cn = S.clopper_pearson_interval(n, n)
        assert c0.lower == 0 and abs(c0.upper - (1 - 0.025 ** (1 / n))) < 1e-9
        assert cn.upper == 1 and abs(cn.lower - 0.025 ** (1 / n)) < 1e-9


def _binom_tail_ge(x, n, p):
    return sum(math.comb(n, k) * p ** k * (1 - p) ** (n - k) for k in range(x, n + 1))


def test_clopper_pearson_inverts_the_binomial_tails():
    # Brute force: at the lower bound P(X >= x) = alpha/2; at the upper
    # bound P(X <= x) = alpha/2.
    for x, n in [(1, 10), (3, 50), (12, 40), (49, 50), (7, 300)]:
        c = S.clopper_pearson_interval(x, n, 0.95)
        assert abs(_binom_tail_ge(x, n, c.lower) - 0.025) < 1e-7
        assert abs((1 - _binom_tail_ge(x + 1, n, c.upper)) - 0.025) < 1e-7


def test_wilson_zero_events_matches_its_closed_form():
    z = S.z_value(0.95)
    for n in (10, 100, 1000):
        w = S.wilson_interval(0, n)
        assert w.lower == 0 and abs(w.upper - z * z / (n + z * z)) < 1e-12


def test_rule_of_three():
    assert abs(S.rule_of_three(300) - 2.995732 / 300) < 1e-6
    assert abs(S.rule_of_three(300) * 300 - 3) < 0.01
    # It is the one-sided exact bound to first order.
    n = 1000
    assert abs(S.rule_of_three(n) - (1 - 0.05 ** (1 / n))) < 1e-5


# ---------------------------------------------------------------------------
# Coverage: Wilson holds, Wald fails near 0 (Brown, Cai, DasGupta 2001)
# ---------------------------------------------------------------------------

def _exact_coverage(n, p, method):
    """Exact coverage: sum of P(X = x) over x whose interval holds p."""
    cov = 0.0
    for x in range(n + 1):
        if method == "wald":
            ph = x / n
            h = S.z_value(0.95) * math.sqrt(ph * (1 - ph) / n)
            lo, hi = ph - h, ph + h
        else:
            ci = S.interval(x, n, 0.95, method)
            lo, hi = ci.lower, ci.upper
        if lo <= p <= hi:
            cov += math.comb(n, x) * p ** x * (1 - p) ** (n - x)
    return cov


def test_wald_fails_where_sdc_rates_live_and_wilson_does_not():
    # n = 100, p = 0.01: Wald covers about 63 %, Wilson stays near 95 %.
    wald = _exact_coverage(100, 0.01, "wald")
    wilson = _exact_coverage(100, 0.01, "wilson")
    assert wald < 0.70
    assert wilson > 0.92


@pytest.mark.parametrize("n,p", [(300, 0.005), (300, 0.05), (500, 0.2), (1000, 0.5)])
def test_wilson_and_clopper_pearson_coverage(n, p):
    assert _exact_coverage(n, p, "wilson") > 0.92
    assert _exact_coverage(n, p, "clopper_pearson") >= 0.95 - 1e-9


def test_wilson_coverage_by_monte_carlo():
    rng = random.Random(2009)
    for p in (0.01, 0.1, 0.4):
        hits = 0
        trials = 4000
        for _ in range(trials):
            x = sum(rng.random() < p for _ in range(400))
            ci = S.wilson_interval(x, 400)
            hits += ci.lower <= p <= ci.upper
        assert hits / trials > 0.925, (p, hits / trials)


# ---------------------------------------------------------------------------
# Strata: Cochran (1977) chapter 5
# ---------------------------------------------------------------------------

def test_stratified_estimate_is_the_weighted_mean():
    st = [S.Stratum("regs", 2048, 10, 400), S.Stratum("data", 6144, 30, 300)]
    est = S.stratified_estimate(st, finite_population=False)
    w = [2048 / 8192, 6144 / 8192]
    assert abs(est.estimate - (w[0] * 10 / 400 + w[1] * 30 / 300)) < 1e-12
    expected_var = (w[0] ** 2 * (0.025 * 0.975) / 399 + w[1] ** 2 * (0.1 * 0.9) / 299)
    assert abs(est.variance - expected_var) < 1e-15
    assert est.interval.lower < est.estimate < est.interval.upper


def test_stratified_fpc_shrinks_the_variance():
    st = [S.Stratum("a", 1000, 20, 500), S.Stratum("b", 1000, 50, 500)]
    with_fpc = S.stratified_estimate(st, finite_population=True)
    without = S.stratified_estimate(st, finite_population=False)
    assert abs(with_fpc.variance - 0.5 * without.variance) < 1e-15


def test_stratified_variance_matches_simulation():
    """Draw strata with replacement many times: the mean of p_st is the
    population rate (unbiased) and the mean of v(p_st) its variance."""
    rng = random.Random(1977)
    pops = {"a": (4000, 0.02), "b": (1000, 0.30), "c": (5000, 0.10)}
    total = sum(N for N, _ in pops.values())
    truth = sum(N / total * p for N, p in pops.values())
    ests, vars_ = [], []
    for _ in range(3000):
        st = []
        for name, (N, p) in pops.items():
            n = 120
            st.append(S.Stratum(name, N, sum(rng.random() < p for _ in range(n)), n))
        e = S.stratified_estimate(st, finite_population=False)
        ests.append(e.estimate)
        vars_.append(e.variance)
    mean = sum(ests) / len(ests)
    emp_var = sum((x - mean) ** 2 for x in ests) / (len(ests) - 1)
    assert abs(mean - truth) < 0.002
    assert abs(sum(vars_) / len(vars_) / emp_var - 1) < 0.1


def _wilson_stratified_coverage(p, n, weights):
    """Exact coverage of the stratified interval for two strata."""
    truth = sum(w * q for w, q in zip(weights, p))
    pmf = [[math.comb(m, k) * q ** k * (1 - q) ** (m - k) for k in range(m + 1)]
           for m, q in zip(n, p)]
    covered = 0.0
    for i, a in enumerate(pmf[0]):
        for j, b in enumerate(pmf[1]):
            if a * b < 1e-9:
                continue
            ci = S.stratified_estimate(
                [S.Stratum("a", weights[0], i, n[0]), S.Stratum("b", weights[1], j, n[1])],
                finite_population=False).interval
            covered += a * b if ci.lower <= truth <= ci.upper else 0.0
    return covered


def test_zero_events_keep_the_weight_of_each_stratum():
    # 32 KB L1D and 256 KB L2, 150 injections each, no event: worth
    # 150 / (8/9) injections of a simple sample, not 300.
    l1, l2 = 262144, 2097152
    est = S.stratified_estimate([S.Stratum("l1d", l1, 0, 150), S.Stratum("l2", l2, 0, 150)],
                                finite_population=False)
    assert est.effective_n == pytest.approx(168.75)
    assert est.interval.upper == pytest.approx(S.wilson_interval(0, 168.75).upper)
    # Every injection an event is the mirror image.
    ones = S.stratified_estimate([S.Stratum("l1d", l1, 150, 150), S.Stratum("l2", l2, 150, 150)],
                                 finite_population=False)
    assert ones.interval.lower == pytest.approx(1 - est.interval.upper)


def test_one_event_in_a_small_stratum_does_not_hide_the_large_one():
    regs, l2 = 1792, 2097152
    none = S.stratified_estimate([S.Stratum("r", regs, 0, 1000), S.Stratum("l2", l2, 0, 50)],
                                 finite_population=False)
    one = S.stratified_estimate([S.Stratum("r", regs, 1, 1000), S.Stratum("l2", l2, 0, 50)],
                                finite_population=False)
    assert none.interval.upper > 0.05 and one.interval.upper > 0.05


def test_zero_variance_in_a_single_or_proportional_design_uses_every_injection():
    single = S.stratified_estimate([S.Stratum("a", 100, 0, 300)], finite_population=False)
    prop = S.stratified_estimate([S.Stratum("a", 100, 0, 100), S.Stratum("b", 200, 0, 200)],
                                 finite_population=False)
    assert single.effective_n == prop.effective_n == 300.0
    assert single.interval == prop.interval == S.wilson_interval(0.0, 300.0)


def test_a_large_quiet_stratum_keeps_the_coverage():
    # Before the bound: 0.87 for 150 + 150 injections and 0.72 for 400 + 100.
    for n in ((150, 150), (400, 100)):
        assert _wilson_stratified_coverage((0.0, 0.015), n, (1 / 9, 8 / 9)) >= 0.93, n


def test_a_fully_enumerated_stratum_has_no_uncertainty():
    est = S.stratified_estimate([S.Stratum("a", 50, 0, 50), S.Stratum("b", 50, 10, 25)])
    assert est.effective_n == 75.0


def test_a_stratum_without_injections_leaves_its_weight_open():
    est = S.stratified_estimate([S.Stratum("l1d", 1, 0, 300), S.Stratum("l2", 8, 0, 0)],
                                finite_population=False)
    assert est.interval.lower == 0.0
    assert est.interval.upper == pytest.approx(
        S.wilson_interval(0, 300).upper / 9 + 8 / 9)
    assert any("l2" in n and "unknown" in n for n in est.notes)
    empty = S.stratified_estimate([S.Stratum("a", 1, 0, 0), S.Stratum("b", 1, 0, 0)])
    assert (empty.interval.lower, empty.interval.upper) == (0.0, 1.0)


def test_allocations():
    assert S.proportional_allocation(1000, [1, 1, 2]) == [250, 250, 500]
    assert sum(S.proportional_allocation(1001, [3, 3, 3])) == 1001
    # Neyman: n_h proportional to N_h sqrt(p_h q_h).
    alloc = S.neyman_allocation(1000, [1000, 1000], [0.5, 0.1])
    assert alloc == [625, 375]  # 0.5 : 0.3
    # A pilot with no event anywhere falls back to proportional.
    assert S.neyman_allocation(100, [1, 3], [0.0, 0.0]) == [25, 75]


def test_stratified_sample_size_reduces_to_leveugle_for_one_stratum():
    for e in (0.01, 0.02):
        assert S.stratified_sample_size(e, [10**12], [0.5], finite_population=False) == \
            S.leveugle_sample_size(e)
    # Neyman never needs more than proportional.
    pops, ps = [5000, 3000, 2000], [0.01, 0.2, 0.5]
    assert S.stratified_sample_size(0.01, pops, ps, allocation="neyman") <= \
        S.stratified_sample_size(0.01, pops, ps, allocation="proportional")


# ---------------------------------------------------------------------------
# The sequential rule
# ---------------------------------------------------------------------------

def test_checkpoints():
    rule = S.SamplingRule(min_injections=300, batch=200, cap=1000)
    assert rule.checkpoints() == [300, 500, 700, 900, 1000]
    assert S.SamplingRule(min_injections=50, batch=100, cap=40).checkpoints() == [40]


def test_evaluate_stops_on_margin_and_on_cap():
    rule = S.SamplingRule(margin=0.04, min_injections=100, batch=100, cap=400)
    assert S.evaluate(rule, ["masked"] * 100).reason == "margin_reached"
    many = ["sdc", "masked"] * 50
    d = S.evaluate(rule, many)
    assert not d.stop and d.reason == "continue"
    d = S.evaluate(rule, ["sdc", "masked"] * 200)
    assert d.stop and d.reason == "cap_reached"


def test_unequal_zones_without_events_do_not_stop_early():
    sizes = {"l1d": 262144, "l2": 2097152}
    rule = S.SamplingRule(margin=0.01, min_injections=300, batch=300, cap=2000)
    zones = ["l1d", "l2"] * 300
    assert S.evaluate(rule, ["masked"] * 300, zones[:300], sizes).reason == "continue"
    assert S.evaluate(rule, ["masked"] * 600, zones, sizes).reason == "margin_reached"


@pytest.mark.parametrize("weight", [8.0, 0.001])
def test_a_zone_without_valid_rows_never_reaches_the_margin(weight):
    rule = S.SamplingRule(margin=0.01, min_injections=300, batch=300, cap=900)
    sizes = {"l1d": 1.0, "l2": weight}
    zones = ["l1d", "l2"] * 450
    outcomes = ["masked", "infrastructure_failure"] * 450
    assert S.evaluate(rule, outcomes[:600], zones[:600], sizes).reason == "continue"
    assert S.evaluate(rule, outcomes, zones, sizes).reason == "cap_reached"


def test_framework_rows_leave_the_denominator():
    rule = S.SamplingRule(margin=0.2, min_injections=4, batch=1, cap=10)
    d = S.evaluate(rule, ["sdc", "masked", "infrastructure_failure", "unknown"])
    assert d.valid == 2 and d.excluded == 2
    assert d.intervals["sdc"].estimate == 0.5


def _simulate_sequential(p, rule, rng):
    out = []
    for cp in rule.checkpoints():
        while len(out) < cp:
            out.append("sdc" if rng.random() < p else "masked")
        d = S.evaluate(rule, out)
        if d.stop:
            return d
    return d


@pytest.mark.parametrize("p", [0.01, 0.05, 0.2, 0.5])
def test_sequential_rule_keeps_its_coverage(p):
    """Chow-Robbins in practice: stopping the first time the Wilson
    half-width at a checkpoint is below 2 % keeps 95 % coverage."""
    rng = random.Random(1965 + int(p * 1000))
    rule = S.SamplingRule(margin=0.02, min_injections=300, batch=200, cap=10_000)
    trials, hits = 600, 0
    for _ in range(trials):
        d = _simulate_sequential(p, rule, rng)
        ci = d.intervals["sdc"]
        hits += ci.lower <= p <= ci.upper
        assert d.reason == "margin_reached"
        assert ci.half_width <= 0.02
    assert hits / trials >= 0.93, hits / trials
