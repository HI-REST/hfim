# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Issue #11: where injections land inside the fim_init..fim_exit window.

Two different properties, so two different kinds of test:

* Containment is a yes/no question. Every drawn point either belongs to the
  window or it does not, so those tests are exact and cannot flake.
* Representativeness is a statistical one. A fault injector models a particle
  arriving at a random INSTANT, so an instruction executed 4096 times is
  exposed 4096 times as long as one executed once. The draw therefore has to
  be uniform over executed instructions, which is the same thing as weighting
  each address by its trip count. Checking that means a goodness-of-fit test.

The statistical tests use a fixed seed, which makes them deterministic: they
do not fail once in a while, they fail always or never. alpha is set far below
the usual 0.05 because the gap between a healthy sampler and a broken one is
several orders of magnitude wide, so there is no reason to sit near the edge.

What these DO NOT cover: whether the simulator actually stops where it was
asked to. That is a separate failure (QEMU honours a pending stop at the end
of a translation block, so a hot loop can collapse onto one address) and it
lives in the actual_pc column, not in the faultlist. A sampler can be
perfect while every injection hits the same instruction, so these gates
would stay green through it. test_injection_landing_live.py runs a real
campaign and reads that column.
"""
import json
import math
import os

import pytest

from fim.utils.prng import SeededPRNG

from tests.test_injection_window import (  # noqa: F401  (campaign_factory)
    campaign_factory,
    _FakeELF,
    _SYMS,
    _TEXT_START,
    _TEXT_SIZE,
)

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# A draw this unlikely under a correct sampler is taken as evidence of a bug.
# Measured separation: a healthy draw sits around p=0.8, the translation-block
# collapse at p~0. Nothing lands in between, so the threshold is generous.
ALPHA = 1e-4


# -- goodness of fit, without scipy --------------------------------------
# scipy is not a dependency of this project and one test is no reason to make
# it one, so the chi-square survival function is computed here. Values agree
# with published tables to four decimals (chi2=19.675, df=11 -> p=0.0500).

def _lower_gamma_series(s, x):
    """Lower incomplete gamma P(s,x) by series, for x < s+1."""
    term = 1.0 / s
    total = term
    n = 0
    while n < 1000:
        n += 1
        term *= x / (s + n)
        total += term
        if abs(term) < abs(total) * 1e-15:
            break
    return total * math.exp(-x + s * math.log(x) - math.lgamma(s))


def _upper_gamma_cf(s, x):
    """Upper incomplete gamma Q(s,x) by continued fraction, for x >= s+1."""
    tiny = 1e-300
    b = x + 1.0 - s
    c = 1.0 / tiny
    d = 1.0 / b
    h = d
    for i in range(1, 1000):
        an = -i * (i - s)
        b += 2.0
        d = an * d + b
        if abs(d) < tiny:
            d = tiny
        c = b + an / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-15:
            break
    return h * math.exp(-x + s * math.log(x) - math.lgamma(s))


def _chi2_sf(x, df):
    """P(chi-square with df degrees of freedom > x)."""
    if x <= 0:
        return 1.0
    s, y = df / 2.0, x / 2.0
    if y < s + 1.0:
        return 1.0 - _lower_gamma_series(s, y)
    return _upper_gamma_cf(s, y)


def _pooled_gof(observed, expected):
    """Chi-square goodness of fit, pooling the thin cells first.

    The test is only valid while every expected count is around 5 or more,
    and a real instruction histogram is nothing like flat: most addresses in
    a 170-address window expect well under one hit. Those are collected into
    a single bucket so the statistic stays meaningful instead of being
    dominated by rounding in the tail.
    """
    fat = [(o, e) for o, e in zip(observed, expected) if e >= 5]
    thin_o = sum(o for o, e in zip(observed, expected) if e < 5)
    thin_e = sum(e for e in expected if e < 5)
    cells = list(fat)
    if thin_e > 0:
        cells.append((thin_o, thin_e))
    if len(cells) < 2:
        pytest.skip("too few cells survive pooling to test a distribution")
    chi2 = sum((o - e) ** 2 / e for o, e in cells)
    df = len(cells) - 1
    return chi2, df, _chi2_sf(chi2, df)


def test_chi2_sf_matches_published_tables():
    """The hand-rolled survival function is worth nothing if it is wrong."""
    assert _chi2_sf(19.675, 11) == pytest.approx(0.05, abs=5e-4)
    assert _chi2_sf(31.264, 11) == pytest.approx(0.001, abs=5e-5)
    assert _chi2_sf(3.841, 1) == pytest.approx(0.05, abs=5e-4)


# -- fixtures ------------------------------------------------------------

# Twelve addresses each run 4096 times: the shape of an inner loop, and the
# shape mmult had when every injection reported the same PC.
LOOP_PCS = {0x8000021E + (i * 2): 4096 for i in range(12)}


def _real_histogram():
    path = os.environ.get("HFIM_TEST_ICOUNT_JSON", os.path.join(REPO, "golden", "mmult_riscv64", "icount.json"))
    if not os.path.isfile(path):
        pytest.skip(f"set HFIM_TEST_ICOUNT_JSON to a golden histogram; missing {path}")
    with open(path) as fh:
        data = json.load(fh)
    hits = data.get("window_hits")
    if not hits:
        pytest.skip(
            f"{path} carries no window_hits; regenerate it with a build that "
            "records the per-PC histogram")
    return {int(pc, 16): n for pc, n in hits.items()}, data


def _draw_addresses(campaign_factory, window_hits, n, seed=1234):
    elf = _FakeELF(_SYMS, _TEXT_START, _TEXT_SIZE)
    c = campaign_factory(extra="injection_mode: breakpoint", elf=elf,
                         window_hits=window_hits, seed=seed)
    return [c._select_injection_address() for _ in range(n)]


# -- containment: exact, never flaky -------------------------------------

def test_every_drawn_address_is_in_the_window(campaign_factory):
    """Issue #11, first half: no injection outside fim_init..fim_exit."""
    drawn = _draw_addresses(campaign_factory, LOOP_PCS, 2000)
    assert set(drawn) <= set(LOOP_PCS), (
        f"drew addresses outside the window: "
        f"{sorted(set(drawn) - set(LOOP_PCS))[:5]}")


def test_every_drawn_address_is_in_the_window_real_golden(campaign_factory):
    """The same, against a histogram a real golden run produced."""
    hist, _ = _real_histogram()
    drawn = _draw_addresses(campaign_factory, hist, 2000)
    assert set(drawn) <= set(hist)


def test_addresses_with_no_hits_are_never_drawn(campaign_factory):
    """An address the golden run never reached cannot be a target: nothing
    executes there, so a fault placed on it could not be exercised."""
    hist = dict(LOOP_PCS)
    cold = 0x80000400
    hist[cold] = 0
    drawn = _draw_addresses(campaign_factory, hist, 2000)
    assert cold not in drawn


# -- representativeness: fixed seed, wide threshold ----------------------

def test_draw_follows_execution_frequency(campaign_factory):
    """Issue #11, second half. Twelve equally hot addresses should each take
    about a twelfth of the injections."""
    n = 600
    drawn = _draw_addresses(campaign_factory, LOOP_PCS, n)
    pcs = sorted(LOOP_PCS)
    total = sum(LOOP_PCS.values())
    observed = [drawn.count(pc) for pc in pcs]
    expected = [n * LOOP_PCS[pc] / total for pc in pcs]
    chi2, df, p = _pooled_gof(observed, expected)
    assert p > ALPHA, (
        f"draw does not match execution frequency: chi2={chi2:.1f} df={df} "
        f"p={p:.3g}\ncounts={dict(zip((hex(x) for x in pcs), observed))}")


def test_draw_follows_execution_frequency_real_golden(campaign_factory):
    """The same against the execution frequencies from a real golden run."""
    hist, _ = _real_histogram()
    n = 2000
    drawn = _draw_addresses(campaign_factory, hist, n)
    pcs = sorted(hist)
    total = sum(hist.values())
    observed = [drawn.count(pc) for pc in pcs]
    expected = [n * hist[pc] / total for pc in pcs]
    chi2, df, p = _pooled_gof(observed, expected)
    assert p > ALPHA, f"chi2={chi2:.1f} df={df} p={p:.3g}"


def test_a_collapsed_draw_is_rejected():
    """The guard itself: a draw that piles 90% of injections onto one address,
    which is what mmult reported, must fail the same check that the healthy
    draws above pass. Without this the tests could be vacuously green."""
    n = 600
    pcs = sorted(LOOP_PCS)
    observed = [int(n * 0.9)] + [
        (n - int(n * 0.9)) // (len(pcs) - 1)] * (len(pcs) - 1)
    expected = [n / len(pcs)] * len(pcs)
    _chi2, _df, p = _pooled_gof(observed, expected)
    assert p < ALPHA, f"a 90%-on-one-address draw was not rejected (p={p:.3g})"


def test_draw_is_reproducible_from_the_seed(campaign_factory):
    """A statistical test is only safe in CI while the same seed gives the
    same draw, so that is asserted rather than assumed."""
    a = _draw_addresses(campaign_factory, LOOP_PCS, 300, seed=1234)
    b = _draw_addresses(campaign_factory, LOOP_PCS, 300, seed=1234)
    c = _draw_addresses(campaign_factory, LOOP_PCS, 300, seed=99)
    assert a == b
    assert a != c


def test_healthy_draw_passes_for_many_seeds(campaign_factory):
    """The threshold has to leave a correct sampler alone whatever seed it
    gets, or the gate becomes a coin flip in CI."""
    pcs = sorted(LOOP_PCS)
    total = sum(LOOP_PCS.values())
    n = 600
    for seed in range(40):
        drawn = _draw_addresses(campaign_factory, LOOP_PCS, n, seed=seed)
        observed = [drawn.count(pc) for pc in pcs]
        expected = [n * LOOP_PCS[pc] / total for pc in pcs]
        _chi2, _df, p = _pooled_gof(observed, expected)
        assert p > ALPHA, f"seed {seed} failed a healthy draw (p={p:.3g})"
