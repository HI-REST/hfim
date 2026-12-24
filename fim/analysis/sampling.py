# SPDX-FileCopyrightText: 2026 HI-REST and the HFIM contributors
# SPDX-License-Identifier: MIT

"""Statistical fault injection: sample size, intervals, stopping, strata.

This module is pure arithmetic. It knows nothing about simulators, configs
or files, so every formula here is unit-tested against published values and
against brute-force or Monte Carlo checks (tests/test_sampling_stats.py).

Sources
-------
[L09] R. Leveugle, A. Calvez, P. Maistri, P. Vanhauwaert, "Statistical fault
      injection: Quantified error and confidence", DATE 2009, pp. 502-506,
      doi:10.1109/DATE.2009.5090716. Sample size for a proportion with the
      finite population correction:
          n = N / (1 + e^2 (N - 1) / (t^2 p (1 - p)))
      where N is the fault population (fault sites x injection instants), e
      the margin, t the normal quantile of the confidence and p the expected
      proportion (0.5 when nothing is known: the largest n). The derivation
      assumes simple random sampling WITHOUT replacement. With replacement
      (or N unknown) the same formula at N -> infinity, n0 = t^2 p(1-p)/e^2,
      applies. [L09] gives 9604 (e=1%, 95%, t=1.96) and 16587 (e=1%, 99%,
      t=2.5758) for a large N.
[C77] W. G. Cochran, Sampling Techniques, 3rd ed., Wiley, 1977. Chapter 3
      (proportions, FPC), chapter 5 (stratified random sampling):
          p_st = sum_h W_h p_h,  W_h = N_h / N
          v(p_st) = sum_h W_h^2 (1 - f_h) p_h q_h / (n_h - 1),  f_h = n_h/N_h
      (eq. 5.48, the unbiased estimator for proportions), proportional
      allocation n_h = n W_h and Neyman allocation n_h proportional to
      N_h S_h with S_h = sqrt(P_h Q_h) (section 5.5). Post-stratification,
      when n_h is random, uses the same estimator (section 5A.9).
[W27] E. B. Wilson, "Probable inference, the law of succession, and
      statistical inference", JASA 22 (1927) 209-212.
[CP34] C. J. Clopper, E. S. Pearson, "The use of confidence or fiducial
      limits illustrated in the case of the binomial", Biometrika 26 (1934)
      404-413. Exact interval from beta quantiles.
[BCD01] L. D. Brown, T. T. Cai, A. DasGupta, "Interval estimation for a
      binomial proportion", Statistical Science 16(2) (2001) 101-133,
      doi:10.1214/ss/1009213286. The Wald interval p +/- t sqrt(pq/n), the
      one [L09] sizes with, has erratic and poor coverage near 0 and 1,
      exactly where SDC rates live. Wilson is recommended. So this module
      sizes with [L09] (planning) but stops and reports with Wilson or
      Clopper-Pearson.
[N98] R. G. Newcombe, "Two-sided confidence intervals for the single
      proportion: comparison of seven methods", Statistics in Medicine 17
      (1998) 857-872. Worked values used as test oracles.
[HL83] J. A. Hanley, A. Lippman-Hand, "If nothing goes wrong, is everything
      all right? Interpreting zero numerators", JAMA 249 (1983) 1743-1745.
      Rule of three: with 0 events in n, the one-sided 95% upper bound is
      about 3/n (exactly -ln(0.05)/n to first order).
[KG98] E. L. Korn, B. I. Graubard, "Confidence intervals for proportions
      with small expected number of positive counts estimated from survey
      data", Survey Methodology 24(2) (1998) 193-201. A stratified estimate
      gets a Wilson or Clopper-Pearson interval through its effective sample
      size n_eff = p_st q_st / v(p_st).
[CR65] Y. S. Chow, H. Robbins, "On the asymptotic theory of fixed-width
      sequential confidence intervals for the mean", Ann. Math. Statist. 36
      (1965) 457-462. Stopping the first time the interval half-width falls
      below e keeps the nominal coverage as e -> 0. HFIM looks only at fixed
      checkpoints (min_injections, then every `batch`), which the Monte Carlo
      test checks at the margins campaigns use.
[TDR18] I. Tuzov, D. de Andres, J.-C. Ruiz, "Accurate robustness assessment
      of HDL models through iterative statistical fault injection", EDCC
      2018. Iterative SFI that stops on the observed error, the scheme the
      sequential rule here follows.
[R23] A. Ruospo, G. Gavarini, C. De Sio, J. Guerrero, L. Sterpone, M. Sonza
      Reorda, E. Sanchez, R. Mariani, J. Aribido, J. Athavale, "Assessing
      convolutional neural networks reliability through statistical fault
      injections", DATE 2023 (data-aware SFI). It replaces p = 0.5 by a
      prior from the data, which is what a pilot campaign gives Neyman
      allocation here.
[R25] A. Ruospo, M. Sonza Reorda, R. Mariani, E. Sanchez, IEEE Transactions
      on Computers 74(7) (2025) 2431-2444, doi:10.1109/TC.2025.3566863.
      Iterative SFI.

Deviations from the sources are listed in docs/manual/statistical-sampling.md.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from statistics import NormalDist
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

INTERVALS = ("wilson", "clopper_pearson")


# ---------------------------------------------------------------------------
# Quantiles
# ---------------------------------------------------------------------------

def z_value(confidence: float) -> float:
    """Two-sided standard normal quantile t for `confidence` (0.95 -> 1.95996)."""
    _check_confidence(confidence)
    return NormalDist().inv_cdf(1.0 - (1.0 - confidence) / 2.0)


def _check_confidence(confidence: float) -> None:
    if not (isinstance(confidence, (int, float)) and 0.0 < confidence < 1.0):
        raise ValueError(f"confidence must be in (0, 1), got {confidence!r}")


def _check_margin(margin: float) -> None:
    if not (isinstance(margin, (int, float)) and 0.0 < margin < 0.5):
        raise ValueError(f"margin must be in (0, 0.5), got {margin!r}")


# ---------------------------------------------------------------------------
# Sample size [L09]
# ---------------------------------------------------------------------------

def leveugle_sample_size(margin: float, confidence: float = 0.95, p: float = 0.5,
                         population: Optional[int] = None,
                         with_replacement: bool = False,
                         t: Optional[float] = None) -> int:
    """Injections needed so a proportion near `p` is known within +/- margin.

    [L09] eq.: n = N / (1 + e^2 (N - 1) / (t^2 p (1 - p))). `population`
    None, or `with_replacement` True, gives the infinite-population form
    n0 = t^2 p (1 - p) / e^2: a draw with replacement gains nothing from a
    finite N. The result is rounded up, so it never undershoots the margin.
    `t` overrides the quantile (the paper rounds it to 1.96 / 2.5758).
    """
    _check_margin(margin)
    if not (0.0 < p < 1.0):
        raise ValueError(f"p must be in (0, 1), got {p!r}")
    if t is None:
        t = z_value(confidence)
    pq = p * (1.0 - p)
    n0 = t * t * pq / (margin * margin)
    if population is None or with_replacement:
        n = n0
    else:
        population = int(population)
        if population < 1:
            raise ValueError(f"population must be >= 1, got {population}")
        n = population / (1.0 + margin * margin * (population - 1) / (t * t * pq))
    # A float a hair over an integer (9604.000000001) is that integer.
    return int(math.ceil(n - 1e-9))


def leveugle_margin(n: int, confidence: float = 0.95, p: float = 0.5,
                    population: Optional[int] = None,
                    with_replacement: bool = False) -> float:
    """The margin [L09]'s formula gives for n injections (its inverse)."""
    if n < 1:
        raise ValueError("n must be >= 1")
    t = z_value(confidence)
    pq = p * (1.0 - p)
    if population is None or with_replacement or population <= 1:
        return t * math.sqrt(pq / n)
    if n >= population:
        return 0.0
    return t * math.sqrt(pq / n * (population - n) / (population - 1))


# ---------------------------------------------------------------------------
# Intervals
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Interval:
    estimate: float
    lower: float
    upper: float
    method: str
    n: float
    successes: float

    @property
    def half_width(self) -> float:
        """Half the interval's width: the margin it reaches. For an
        asymmetric interval (Wilson, Clopper-Pearson near 0) this is the
        fixed-width criterion of [CR65], not the distance to the estimate."""
        return (self.upper - self.lower) / 2.0

    def as_dict(self) -> Dict[str, float]:
        return {"estimate": self.estimate, "lower": self.lower,
                "upper": self.upper, "half_width": self.half_width,
                "method": self.method, "n": self.n, "successes": self.successes}


def wilson_interval(successes: float, n: float, confidence: float = 0.95) -> Interval:
    """Wilson score interval [W27]. Accepts a real-valued effective n [KG98]."""
    _check_confidence(confidence)
    if n <= 0:
        return Interval(0.0, 0.0, 1.0, "wilson", n, successes)
    if not (0 <= successes <= n):
        raise ValueError(f"successes {successes} outside [0, {n}]")
    z = z_value(confidence)
    p = successes / n
    z2 = z * z
    denom = 1.0 + z2 / n
    center = (p + z2 / (2.0 * n)) / denom
    half = (z / denom) * math.sqrt(max(p * (1.0 - p) / n + z2 / (4.0 * n * n), 0.0))
    lower = 0.0 if successes == 0 else max(0.0, center - half)
    upper = 1.0 if successes == n else min(1.0, center + half)
    return Interval(p, lower, upper, "wilson", n, successes)


def _betacf(a: float, b: float, x: float) -> float:
    """Continued fraction of the incomplete beta (modified Lentz)."""
    tiny = 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c, d = 1.0, 1.0 - qab * x / qap
    d = tiny if abs(d) < tiny else d
    d = 1.0 / d
    h = d
    for m in range(1, 10000):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = tiny if abs(d) < tiny else d
        c = 1.0 + aa / c
        c = tiny if abs(c) < tiny else c
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = tiny if abs(d) < tiny else d
        c = 1.0 + aa / c
        c = tiny if abs(c) < tiny else c
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-15:
            break
    return h


def regularized_beta(x: float, a: float, b: float) -> float:
    """I_x(a, b), the beta distribution CDF."""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    ln_front = (math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
                + a * math.log(x) + b * math.log1p(-x))
    front = math.exp(ln_front)
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def beta_quantile(q: float, a: float, b: float) -> float:
    """Inverse of I_x(a, b) by bisection (monotone in x, 200 halvings)."""
    if q <= 0.0:
        return 0.0
    if q >= 1.0:
        return 1.0
    lo, hi = 0.0, 1.0
    for _ in range(200):
        mid = (lo + hi) / 2.0
        if regularized_beta(mid, a, b) < q:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-15:
            break
    return (lo + hi) / 2.0


def clopper_pearson_interval(successes: float, n: float,
                             confidence: float = 0.95) -> Interval:
    """Exact Clopper-Pearson interval [CP34]:
    lower = Beta(alpha/2; x, n - x + 1), upper = Beta(1 - alpha/2; x + 1, n - x).
    Accepts real-valued x and n, as the [KG98] effective-n form needs."""
    _check_confidence(confidence)
    if n <= 0:
        return Interval(0.0, 0.0, 1.0, "clopper_pearson", n, successes)
    if not (0 <= successes <= n):
        raise ValueError(f"successes {successes} outside [0, {n}]")
    alpha = 1.0 - confidence
    lower = 0.0 if successes <= 0 else beta_quantile(alpha / 2.0, successes, n - successes + 1.0)
    upper = 1.0 if successes >= n else beta_quantile(1.0 - alpha / 2.0, successes + 1.0, n - successes)
    return Interval(successes / n, lower, upper, "clopper_pearson", n, successes)


def interval(successes: float, n: float, confidence: float = 0.95,
             method: str = "wilson") -> Interval:
    if method == "wilson":
        return wilson_interval(successes, n, confidence)
    if method == "clopper_pearson":
        return clopper_pearson_interval(successes, n, confidence)
    raise ValueError(f"interval must be one of {INTERVALS}, got {method!r}")


def rule_of_three(n: int, confidence: float = 0.95) -> float:
    """One-sided upper bound on p after 0 events in n trials [HL83]:
    -ln(1 - confidence) / n, which is 3/n at 95% (2.996/n exactly)."""
    _check_confidence(confidence)
    if n < 1:
        return 1.0
    return min(1.0, -math.log(1.0 - confidence) / n)


# ---------------------------------------------------------------------------
# Strata [C77]
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Stratum:
    """One zone: its population (fault sites in bits x instants, or bits
    when every zone shares the same instants), and what was observed."""
    name: str
    population: float
    successes: int
    n: int


@dataclass(frozen=True)
class StratifiedEstimate:
    estimate: float
    variance: float
    effective_n: float
    interval: Interval
    weights: Dict[str, float]
    per_stratum: Dict[str, Interval]
    notes: Tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {
            "estimate": self.estimate,
            "variance": self.variance,
            "effective_n": self.effective_n,
            "interval": self.interval.as_dict(),
            "weights": dict(self.weights),
            "per_stratum": {k: v.as_dict() for k, v in self.per_stratum.items()},
            "notes": list(self.notes),
        }


def stratified_estimate(strata: Sequence[Stratum], confidence: float = 0.95,
                        method: str = "wilson",
                        finite_population: bool = True) -> StratifiedEstimate:
    """p_st = sum W_h p_h with v = sum W_h^2 (1 - f_h) p_h q_h / (n_h - 1)
    [C77 eq. 5.48], and a [KG98] interval through n_eff = p q / v.

    `finite_population` False drops (1 - f_h), the correct choice when each
    stratum was drawn with replacement. A stratum with n_h = 1 has no
    variance estimate; it contributes p_h q_h / n_h (zero for p_h in {0, 1})
    and the result carries a note.

    A stratum observed at 0 or 1 adds nothing to v, but its rate is not
    known exactly, so p q / v alone would hide its weight. It bounds n_eff:

        n_eff <= n_h / W_h   for every such stratum.

    Derivation, for a sample with no event at all. Its probability is
    prod (1 - p_h)^n_h <= exp(-sum n_h p_h), and with m = min n_h / W_h,
    sum n_h p_h >= m sum W_h p_h = m p_st. So it is at most exp(-m p_st),
    the bound that gives a simple random sample of m injections its rule
    of three [HL83], whatever the rates of the strata are: m injections is
    what the sample is worth. All events is the same with q for p. When
    only some strata are at 0 or 1 the bound is applied to those, a
    conservative choice, not a theorem. The [KG98] / Kish size
    1 / sum(W_h^2 / n_h) is larger, but holds only if every stratum has the
    same rate, which is what a stratified campaign does not assume. For one
    stratum, and for proportional allocation (n_h = n W_h), m = n.

    A stratum with n_h = 0 can have any rate in [0, 1]. The interval of the
    covered part, whose weight is c, is [l, u]; the interval of the whole is
    [c l, c u + (1 - c)], and the estimate is the covered part's share.
    """
    if not strata:
        raise ValueError("no strata")
    total = float(sum(s.population for s in strata))
    if total <= 0:
        raise ValueError("strata populations must be positive")
    notes: List[str] = []
    weights: Dict[str, float] = {}
    per: Dict[str, Interval] = {}
    p_st = 0.0
    var = 0.0
    n_total = 0
    covered = float(sum(s.population for s in strata if s.n > 0))
    n_max = math.inf
    for s in strata:
        if s.population <= 0:
            raise ValueError(f"stratum {s.name}: population must be positive")
        weights[s.name] = s.population / total
        per[s.name] = interval(s.successes, s.n, confidence, method)
        n_total += s.n
        if s.n == 0:
            notes.append(f"stratum {s.name} has no valid injections; its rate is unknown, "
                         "so the estimate does not cover it and the interval allows it "
                         "any rate from 0 to 1")
            continue
        w = s.population / covered
        p_h = s.successes / s.n
        p_st += w * p_h
        f_h = (s.n / s.population) if finite_population else 0.0
        f_h = min(f_h, 1.0)
        if s.successes in (0, s.n) and f_h < 1.0:
            n_max = min(n_max, s.n * covered / s.population)
        if s.n >= 2:
            var += w * w * (1.0 - f_h) * p_h * (1.0 - p_h) / (s.n - 1)
        else:
            notes.append(f"stratum {s.name} has one injection: no variance estimate")
            var += w * w * p_h * (1.0 - p_h) / s.n
    p_st = min(p_st, 1.0)   # the weights can add up to a hair over 1
    n_eff = min(float(n_total), n_max)
    if var > 0:
        n_eff = min(p_st * (1.0 - p_st) / var, n_eff)
    ci = interval(p_st * n_eff, n_eff, confidence, method)
    if covered < total:
        c = covered / total
        p_st, var = c * p_st, c * c * var
        ci = Interval(p_st, c * ci.lower, c * ci.upper + (1.0 - c), method,
                      n_eff, ci.successes)
    return StratifiedEstimate(p_st, var, n_eff, ci, weights, per, tuple(notes))


def _largest_remainder(total: int, shares: Sequence[float]) -> List[int]:
    s = sum(shares)
    if s <= 0:
        raise ValueError("allocation shares must sum to a positive number")
    raw = [total * x / s for x in shares]
    base = [int(math.floor(r)) for r in raw]
    rest = total - sum(base)
    order = sorted(range(len(raw)), key=lambda i: (raw[i] - base[i], -i), reverse=True)
    for i in order[:rest]:
        base[i] += 1
    return base


def proportional_allocation(n: int, populations: Sequence[float]) -> List[int]:
    """n_h = n W_h [C77 5.2], rounded by largest remainder so sum n_h = n."""
    return _largest_remainder(int(n), list(populations))


def neyman_allocation(n: int, populations: Sequence[float],
                      proportions: Sequence[float]) -> List[int]:
    """n_h proportional to N_h S_h, S_h = sqrt(p_h q_h) [C77 5.5]. When every
    S_h is 0 (a pilot saw no event anywhere) it falls back to proportional."""
    shares = [N * math.sqrt(max(p * (1.0 - p), 0.0))
              for N, p in zip(populations, proportions)]
    if sum(shares) <= 0:
        return proportional_allocation(n, populations)
    return _largest_remainder(int(n), shares)


def stratified_sample_size(margin: float, populations: Sequence[float],
                           proportions: Optional[Sequence[float]] = None,
                           confidence: float = 0.95,
                           allocation: str = "proportional",
                           finite_population: bool = True) -> int:
    """Total n for a stratified design to reach +/- margin [C77 5.25-5.26].

    V = (e / t)^2. Proportional: n0 = sum W_h S_h^2 / V. Neyman:
    n0 = (sum W_h S_h)^2 / V. With finite_population, n = n0 / (1 + n0' / N)
    where n0' = sum W_h S_h^2 / (V N) (the FPC term). Proportions default
    to 0.5 per stratum, the conservative [L09] choice.
    """
    _check_margin(margin)
    t = z_value(confidence)
    if proportions is None:
        proportions = [0.5] * len(populations)
    total = float(sum(populations))
    w = [N / total for N in populations]
    s2 = [p * (1.0 - p) for p in proportions]
    V = (margin / t) ** 2
    if allocation == "proportional":
        n0 = sum(wh * sh for wh, sh in zip(w, s2)) / V
    elif allocation == "neyman":
        n0 = sum(wh * math.sqrt(sh) for wh, sh in zip(w, s2)) ** 2 / V
    else:
        raise ValueError("allocation must be proportional or neyman")
    if finite_population:
        n = n0 / (1.0 + sum(wh * sh for wh, sh in zip(w, s2)) / (V * total))
    else:
        n = n0
    return int(math.ceil(n - 1e-9))


# ---------------------------------------------------------------------------
# The sequential stop rule
# ---------------------------------------------------------------------------

# The outcomes of the system under test, in the classifier's order. The
# classifier owns the vocabulary; framework rows (unknown,
# infrastructure_failure, error) are not among them.
from fim.analysis.classifier import SILICON_OUTCOMES as _SILICON_SET, Outcome as _Outcome  # noqa: E402
SILICON = tuple(o.value for o in _Outcome if o.value in _SILICON_SET)


@dataclass(frozen=True)
class SamplingRule:
    """A validated `sampling:` block. See fim/utils/config.py for the keys."""
    margin: float = 0.01
    confidence: float = 0.95
    outcome: str = "sdc"
    min_injections: int = 300
    batch: int = 200
    strata: str = "by_size"
    interval: str = "wilson"
    cap: int = 0

    def checkpoints(self) -> List[int]:
        """The prefix lengths at which the rule looks: min_injections, then
        every `batch`, and the cap. Fixed in advance, so the stop index
        depends only on the outcomes of the entries before it, never on
        how many workers ran or in what order they finished."""
        cap = self.cap
        out = []
        k = min(self.min_injections, cap)
        while k < cap:
            out.append(k)
            k += self.batch
        out.append(cap)
        return sorted(set(c for c in out if c > 0))

    def monitored(self) -> Tuple[str, ...]:
        if self.outcome == "all":
            return SILICON
        if self.outcome == "failure":
            return ("failure",)
        return (self.outcome,)


def outcome_counts(outcomes: Iterable[str]) -> Tuple[Dict[str, int], int, int]:
    """(counts per silicon outcome, valid n, excluded n). unknown and
    infrastructure_failure describe the framework, not the chip: they are
    excluded from n and reported, as consolidate and the classifier do."""
    counts = {o: 0 for o in SILICON}
    valid = excluded = 0
    for o in outcomes:
        if o in counts:
            counts[o] += 1
            valid += 1
        else:
            excluded += 1
    return counts, valid, excluded


def _successes(counts: Mapping[str, int], outcome: str, valid: int) -> int:
    if outcome == "failure":
        return valid - counts.get("masked", 0)
    return counts.get(outcome, 0)


@dataclass
class StopDecision:
    stop: bool
    reason: str            # "margin_reached" | "cap_reached" | "continue"
    prefix: int
    valid: int
    excluded: int
    intervals: Dict[str, Interval] = field(default_factory=dict)
    binding: Optional[str] = None

    def as_dict(self) -> dict:
        return {"stop": self.stop, "reason": self.reason, "prefix": self.prefix,
                "valid": self.valid, "excluded": self.excluded,
                "binding_outcome": self.binding,
                "intervals": {k: v.as_dict() for k, v in self.intervals.items()}}


def evaluate(rule: SamplingRule, outcomes: Sequence[str],
             strata_of: Optional[Sequence[str]] = None,
             stratum_populations: Optional[Mapping[str, float]] = None,
             finite_population: bool = False) -> StopDecision:
    """Decide on the CONTIGUOUS prefix `outcomes` (entries 0..k-1, in index
    order). The caller must never pass a prefix with a gap: crashes and
    timeouts finish last, so 'the first k that finished' over-represents
    masked runs and stops early on a biased estimate.

    With `strata_of` (the zone of each entry) and the zone populations, the
    interval is the stratified one [C77, KG98]; otherwise the simple one.
    The rule stops when every monitored outcome's half-width <= margin, and
    never on the margin while a zone has no valid injection: nothing is
    known about that zone, whatever its weight.
    """
    k = len(outcomes)
    counts, valid, excluded = outcome_counts(outcomes)
    intervals: Dict[str, Interval] = {}
    untested = False
    use_strata = (strata_of is not None and stratum_populations
                  and rule.strata == "by_size" and len(stratum_populations) > 1)
    for o in rule.monitored():
        if use_strata:
            strata = []
            for name, pop in stratum_populations.items():
                sub = [out for out, z in zip(outcomes, strata_of) if z == name]
                c, v, _ = outcome_counts(sub)
                strata.append(Stratum(name, pop, _successes(c, o, v), v))
                untested = untested or v == 0
            intervals[o] = stratified_estimate(
                strata, rule.confidence, rule.interval, finite_population).interval
        else:
            intervals[o] = interval(_successes(counts, o, valid), valid,
                                    rule.confidence, rule.interval)
    binding = max(intervals, key=lambda o: intervals[o].half_width) if intervals else None
    enough = k >= rule.min_injections and valid > 0 and not untested
    if enough and binding is not None and intervals[binding].half_width <= rule.margin:
        return StopDecision(True, "margin_reached", k, valid, excluded, intervals, binding)
    if k >= rule.cap:
        return StopDecision(True, "cap_reached", k, valid, excluded, intervals, binding)
    return StopDecision(False, "continue", k, valid, excluded, intervals, binding)


def contiguous_prefix(done: Mapping[int, object]) -> int:
    """Length of the completed prefix 0..k-1 given {index: result}."""
    k = 0
    while k in done:
        k += 1
    return k
