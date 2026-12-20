"""Statistics for release gating: intervals, sample sizes, tests, agreement, calibration.

Conventions: ``confidence`` is the confidence level (0.95). Two-sided intervals
put ``(1 - confidence) / 2`` in each tail. One-sided bounds put all of
``1 - confidence`` in one tail; the gate uses one-sided bounds, because a
release claim is one-sided ("recall is at least 99%").
"""

from __future__ import annotations

import math
from collections.abc import Hashable, Sequence
from dataclasses import dataclass

import numpy as np
from scipy import stats as sps

__all__ = [
    "SignificanceTest",
    "bootstrap_kappa_interval",
    "clopper_pearson",
    "clopper_pearson_lower",
    "clopper_pearson_upper",
    "cohen_kappa",
    "expected_calibration_error",
    "group_independence_test",
    "max_failures_allowed",
    "min_n_zero_failures",
    "percentile",
    "quantile_upper_bound",
    "rule_of_three",
    "two_proportion_test",
    "wilson",
    "zero_failure_upper_bound",
]


def _check(k: int, n: int) -> None:
    if n < 0 or k < 0 or k > n:
        raise ValueError(f"need 0 <= k <= n, got k={k}, n={n}")


# ------------------------------------------------------------------ intervals


def clopper_pearson(k: int, n: int, confidence: float = 0.95) -> tuple[float, float]:
    """Exact two-sided Clopper-Pearson interval for a binomial proportion."""
    _check(k, n)
    if n == 0:
        return 0.0, 1.0
    alpha = 1 - confidence
    lo = 0.0 if k == 0 else float(sps.beta.ppf(alpha / 2, k, n - k + 1))
    hi = 1.0 if k == n else float(sps.beta.ppf(1 - alpha / 2, k + 1, n - k))
    return lo, hi


def clopper_pearson_lower(k: int, n: int, confidence: float = 0.95) -> float:
    """Exact one-sided lower confidence bound. For k == n it is ``(1-confidence)**(1/n)``."""
    _check(k, n)
    if n == 0 or k == 0:
        return 0.0
    return float(sps.beta.ppf(1 - confidence, k, n - k + 1))


def clopper_pearson_upper(k: int, n: int, confidence: float = 0.95) -> float:
    """Exact one-sided upper confidence bound. For k == 0 it is ``1-(1-confidence)**(1/n)``."""
    _check(k, n)
    if n == 0 or k == n:
        return 1.0
    return float(sps.beta.ppf(confidence, k + 1, n - k))


def wilson(k: int, n: int, confidence: float = 0.95) -> tuple[float, float]:
    """Two-sided Wilson score interval."""
    _check(k, n)
    if n == 0:
        return 0.0, 1.0
    z = float(sps.norm.ppf(1 - (1 - confidence) / 2))
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


# ---------------------------------------------------------------- sample size


def zero_failure_upper_bound(n: int, confidence: float = 0.95) -> float:
    """Exact upper bound on the failure rate after ``n`` trials with zero failures."""
    if n <= 0:
        return 1.0
    return 1 - (1 - confidence) ** (1 / n)


def rule_of_three(n: int) -> float:
    """The rule-of-three approximation (3/n) of the 95% zero-failure upper bound."""
    return 1.0 if n <= 0 else min(1.0, 3 / n)


def min_n_zero_failures(target_rate: float, confidence: float = 0.95) -> int:
    """Smallest n for which n successes out of n prove ``rate >= target_rate``.

    It is the smallest n with ``target_rate ** n <= 1 - confidence``: 299 for
    99% at 95% confidence.
    """
    if not 0.0 < target_rate < 1.0:
        if target_rate <= 0.0:
            return 1
        raise ValueError("a target rate of 1.0 can never be proven from a finite sample")
    n = math.ceil(math.log(1 - confidence) / math.log(target_rate))
    # Guard against floating error at the boundary.
    while target_rate ** n > 1 - confidence:
        n += 1
    while n > 1 and target_rate ** (n - 1) <= 1 - confidence:
        n -= 1
    return n


def max_failures_allowed(n: int, target_rate: float, confidence: float = 0.95) -> int | None:
    """Most failures out of ``n`` that still keep the lower bound at or above the target.

    ``None`` when even zero failures cannot prove the target at this ``n``.
    """
    if n <= 0 or clopper_pearson_lower(n, n, confidence) < target_rate:
        return None
    f = 0
    while f + 1 <= n and clopper_pearson_lower(n - f - 1, n, confidence) >= target_rate:
        f += 1
    return f


# ---------------------------------------------------------------------- tests


@dataclass(frozen=True)
class SignificanceTest:
    method: str
    statistic: float | None
    p_value: float


def two_proportion_test(k1: int, n1: int, k2: int, n2: int) -> SignificanceTest:
    """Pooled two-sided z-test for ``k1/n1 == k2/n2``."""
    _check(k1, n1)
    _check(k2, n2)
    if n1 == 0 or n2 == 0:
        raise ValueError("both groups need at least one trial")
    pooled = (k1 + k2) / (n1 + n2)
    se = math.sqrt(pooled * (1 - pooled) * (1 / n1 + 1 / n2))
    if se == 0:
        return SignificanceTest("two_proportion_z", 0.0, 1.0)
    z = (k1 / n1 - k2 / n2) / se
    return SignificanceTest("two_proportion_z", z, float(2 * sps.norm.sf(abs(z))))


def group_independence_test(
    events: Sequence[int], totals: Sequence[int], *, min_expected: float = 5
) -> SignificanceTest:
    """Is the event rate independent of the group?

    Chi-square test of independence on the groups x (event, no event) table.
    When an expected cell count is below ``min_expected``, Fisher's exact test
    is used instead: on the 2x2 table for two groups, or, for more groups, on
    the 2x2 table of the lowest-rate and highest-rate groups with a Bonferroni
    correction for the number of possible pairs.
    """
    if len(events) != len(totals) or len(events) < 2:
        raise ValueError("need at least two groups")
    for k, n in zip(events, totals, strict=True):
        _check(k, n)
    table = np.array([[k, n - k] for k, n in zip(events, totals, strict=True)], dtype=float)
    col = table.sum(axis=0)
    if (col == 0).any():
        return SignificanceTest("degenerate_all_same", None, 1.0)
    expected = np.outer(table.sum(axis=1), col) / table.sum()
    if (expected >= min_expected).all():
        chi2, p, _, _ = sps.chi2_contingency(table, correction=len(events) == 2)
        return SignificanceTest("chi_square", float(chi2), float(p))
    rates = [k / n if n else 0.0 for k, n in zip(events, totals, strict=True)]
    lo, hi = int(np.argmin(rates)), int(np.argmax(rates))
    sub = [[events[lo], totals[lo] - events[lo]], [events[hi], totals[hi] - events[hi]]]
    _, p = sps.fisher_exact(sub)
    pairs = len(events) * (len(events) - 1) // 2
    method = "fisher_exact" if len(events) == 2 else "fisher_exact_extremes_bonferroni"
    return SignificanceTest(method, None, float(min(1.0, p * pairs)))


# ------------------------------------------------------------------ agreement


def cohen_kappa(a: Sequence[Hashable], b: Sequence[Hashable]) -> float:
    """Cohen's kappa between two raters (labels may differ between them)."""
    if len(a) != len(b) or not a:
        raise ValueError("need two equally long, non-empty rating lists")
    cats = sorted({*a, *b}, key=str)
    index = {c: i for i, c in enumerate(cats)}
    m = np.zeros((len(cats), len(cats)))
    for x, y in zip(a, b, strict=True):
        m[index[x], index[y]] += 1
    n = m.sum()
    po = np.trace(m) / n
    pe = float((m.sum(axis=1) * m.sum(axis=0)).sum() / (n * n))
    if pe >= 1.0:
        return 1.0 if po >= 1.0 else 0.0
    return float((po - pe) / (1 - pe))


def bootstrap_kappa_interval(
    a: Sequence[Hashable],
    b: Sequence[Hashable],
    *,
    resamples: int = 2000,
    confidence: float = 0.95,
    seed: int = 0,
) -> tuple[float, float]:
    """Percentile bootstrap interval for Cohen's kappa (seeded, reproducible)."""
    if len(a) != len(b) or not a:
        raise ValueError("need two equally long, non-empty rating lists")
    cats = sorted({*a, *b}, key=str)
    index = {c: i for i, c in enumerate(cats)}
    ai = np.array([index[x] for x in a])
    bi = np.array([index[y] for y in b])
    k = len(cats)
    rng = np.random.default_rng(seed)
    n = len(ai)
    draws = rng.integers(0, n, size=(resamples, n))
    out = np.empty(resamples)
    for r in range(resamples):
        sa, sb = ai[draws[r]], bi[draws[r]]
        m = np.bincount(sa * k + sb, minlength=k * k).reshape(k, k)
        po = np.trace(m) / n
        pe = (m.sum(axis=1) * m.sum(axis=0)).sum() / (n * n)
        out[r] = (1.0 if po >= 1.0 else 0.0) if pe >= 1.0 else (po - pe) / (1 - pe)
    alpha = 1 - confidence
    return float(np.quantile(out, alpha / 2)), float(np.quantile(out, 1 - alpha / 2))


# ---------------------------------------------------------------- calibration


def expected_calibration_error(
    confidences: Sequence[float], correct: Sequence[bool], *, bins: int = 10
) -> float:
    """Expected Calibration Error with equal-width bins over [0, 1]."""
    if len(confidences) != len(correct) or not confidences:
        raise ValueError("need equally long, non-empty lists")
    conf = np.clip(np.asarray(confidences, dtype=float), 0.0, 1.0)
    ok = np.asarray(correct, dtype=float)
    idx = np.minimum((conf * bins).astype(int), bins - 1)
    ece = 0.0
    for b in range(bins):
        mask = idx == b
        if mask.any():
            ece += mask.mean() * abs(ok[mask].mean() - conf[mask].mean())
    return float(ece)


# ------------------------------------------------------------------ quantiles


def percentile(values: Sequence[float], q: float) -> float:
    """Empirical quantile (linear interpolation), ``q`` in [0, 1]."""
    if not values:
        raise ValueError("no values")
    return float(np.quantile(np.asarray(values, dtype=float), q))


def quantile_upper_bound(values: Sequence[float], q: float, confidence: float = 0.95) -> float | None:
    """Distribution-free upper confidence bound for the ``q`` quantile.

    Returns the smallest order statistic X(r) with P(Binomial(n, q) < r) >=
    confidence, or ``None`` when n is too small (fewer than
    ``min_n_zero_failures(q, confidence)`` values).
    """
    n = len(values)
    if n == 0:
        return None
    ordered = sorted(values)
    for r in range(1, n + 1):
        if sps.binom.cdf(r - 1, n, q) >= confidence:
            return float(ordered[r - 1])
    return None
