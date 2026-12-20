"""Statistics against values that can be checked by hand or against textbooks."""

from __future__ import annotations

import pytest

from agentz.evals.stats import (
    bootstrap_kappa_interval,
    clopper_pearson,
    clopper_pearson_lower,
    clopper_pearson_upper,
    cohen_kappa,
    expected_calibration_error,
    group_independence_test,
    max_failures_allowed,
    min_n_zero_failures,
    percentile,
    quantile_upper_bound,
    rule_of_three,
    two_proportion_test,
    wilson,
    zero_failure_upper_bound,
)


def test_min_n_for_99_percent_at_95_confidence_is_299():
    assert min_n_zero_failures(0.99, 0.95) == 299
    assert 0.99**299 <= 0.05 < 0.99**298
    assert min_n_zero_failures(0.95, 0.95) == 59
    assert min_n_zero_failures(0.90, 0.95) == 29


def test_zero_failure_bounds():
    # Exact: 1 - 0.05**(1/n); rule of three: 3/n. Close for large n.
    assert zero_failure_upper_bound(300) == pytest.approx(1 - 0.05 ** (1 / 300))
    assert zero_failure_upper_bound(300) == pytest.approx(rule_of_three(300), rel=0.01)
    assert clopper_pearson_upper(0, 300) == pytest.approx(zero_failure_upper_bound(300))
    assert clopper_pearson_lower(300, 300) == pytest.approx(0.05 ** (1 / 300))


def test_clopper_pearson_by_hand():
    # k=0: upper = 1 - (alpha/2)**(1/n); k=n: lower = (alpha/2)**(1/n).
    lo, hi = clopper_pearson(0, 10)
    assert lo == 0.0 and hi == pytest.approx(1 - 0.025 ** 0.1)
    lo, hi = clopper_pearson(10, 10)
    assert lo == pytest.approx(0.025 ** 0.1) and hi == 1.0
    # Textbook value: 5/10 -> (0.1871, 0.8129).
    lo, hi = clopper_pearson(5, 10)
    assert lo == pytest.approx(0.18709, abs=1e-4) and hi == pytest.approx(0.81291, abs=1e-4)


def test_wilson_interval():
    lo, hi = wilson(5, 10)
    assert lo == pytest.approx(0.2366, abs=1e-4) and hi == pytest.approx(0.7634, abs=1e-4)
    assert wilson(0, 0) == (0.0, 1.0)


def test_max_failures_allowed_says_only_zero_for_sanctions():
    assert max_failures_allowed(300, 0.99) == 0
    assert max_failures_allowed(298, 0.99) is None
    assert max_failures_allowed(780, 0.95) >= 20


def test_two_proportion_and_independence_tests():
    same = two_proportion_test(50, 100, 50, 100)
    assert same.p_value == pytest.approx(1.0)
    diff = two_proportion_test(90, 100, 50, 100)
    assert diff.p_value < 1e-6
    chi = group_independence_test([50, 52, 48], [100, 100, 100])
    assert chi.method == "chi_square" and chi.p_value > 0.5
    small = group_independence_test([0, 4], [5, 5])
    assert small.method == "fisher_exact"
    assert small.p_value == pytest.approx(0.0476, abs=1e-3)  # textbook Fisher two-sided


def test_cohen_kappa_known_values():
    a = ["y", "y", "n", "n"]
    assert cohen_kappa(a, a) == 1.0
    assert cohen_kappa(a, ["n", "n", "y", "y"]) == -1.0
    # Table [[20, 5], [10, 15]]: po = 0.7, pe = (25*30 + 25*20) / 50**2 = 0.5 -> kappa 0.4.
    r1 = ["y"] * 25 + ["n"] * 25
    r2 = ["y"] * 20 + ["n"] * 5 + ["y"] * 10 + ["n"] * 15
    assert cohen_kappa(r1, r2) == pytest.approx(0.4)


def test_bootstrap_kappa_interval_is_seeded_and_brackets_the_estimate():
    a = ["s", "c", "n"] * 40
    b = list(a)
    for i in range(0, 120, 7):
        b[i] = "c" if b[i] != "c" else "s"
    k = cohen_kappa(a, b)
    one = bootstrap_kappa_interval(a, b, resamples=500, seed=3)
    two = bootstrap_kappa_interval(a, b, resamples=500, seed=3)
    assert one == two
    assert one[0] <= k <= one[1]


def test_expected_calibration_error():
    assert expected_calibration_error([0.9] * 10, [True] * 9 + [False]) == pytest.approx(0.0)
    assert expected_calibration_error([0.9] * 10, [False] * 10) == pytest.approx(0.9)


def test_quantile_upper_bound_needs_enough_samples():
    values = list(range(1, 101))
    assert quantile_upper_bound(values[:58], 0.95) is None  # 0.95**58 > 0.05
    assert quantile_upper_bound(values[:59], 0.95) == 59  # the max bounds p95 at n=59
    assert quantile_upper_bound(values, 0.95) >= percentile(values, 0.95)
