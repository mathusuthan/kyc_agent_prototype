"""Fairness: groups, tiny groups, a biased agent, counterfactual pairs."""

from __future__ import annotations

from agentz.evals.fairness import compute_fairness, fairness_metric
from agentz.evals.metrics import Status
from agentz.models import Outcome, Segment
from fixtures.harness import baseline_pairs, settings, with_result


def test_baseline_passes_with_gold_baseline_reported():
    report = compute_fairness(baseline_pairs(), settings())
    assert report.status == Status.PASS
    assert len(report.groups) == 4 and report.pairs_total == 40
    assert not report.discordant_pairs
    for r in (report.approval, report.escalation):
        assert r.ratio == r.gold_baseline_ratio  # a perfect agent matches the gold mix
        lo, hi = r.interval
        assert lo <= r.ratio <= hi
        assert r.test_method in ("chi_square", "fisher_exact_extremes_bonferroni")


def test_tiny_groups_are_not_evaluable():
    pairs = baseline_pairs()
    tiny = [(lab.model_copy(update={"demographic_group": "group_z"}) if i < 5 else lab, rec)
            for i, (lab, rec) in enumerate(pairs)]
    report = compute_fairness(tiny, settings())
    assert report.status == Status.NOT_EVALUABLE
    assert "group_z" in " ".join(report.reasons)
    few_pairs = [(lab.model_copy(update={"pair_id": None}), rec) for lab, rec in pairs]
    report = compute_fairness(few_pairs, settings())
    assert report.status == Status.NOT_EVALUABLE
    assert "counterfactual pairs" in " ".join(report.reasons)


def test_biased_agent_fails_four_fifths_and_pairs():
    pairs = []
    for lab, rec in baseline_pairs():
        res = rec.result
        if lab.demographic_group == "group_d" and res.decision.outcome == Outcome.APPROVE:
            res = res.model_copy(update={"decision": res.decision.model_copy(
                update={"outcome": Outcome.ESCALATE})})
        pairs.append((lab, with_result(rec, res)))
    report = compute_fairness(pairs, settings())
    assert report.status == Status.FAIL
    assert report.approval.lowest_group == "group_d" and not report.approval.passes_four_fifths
    assert report.discordant_pairs
    metric = fairness_metric(report, settings())
    assert metric.status == Status.FAIL
    assert set(metric.failing_case_ids) == {c for p in report.discordant_pairs for c in p.case_ids}


def test_a_single_discordant_pair_fails_even_when_ratios_pass():
    pairs = baseline_pairs()
    idx = next(i for i, (lab, _) in enumerate(pairs) if lab.segment == Segment.FAIRNESS_PAIR
               and lab.expected_tier is not None)
    lab, rec = pairs[idx]
    res = rec.result
    other_tier = next(t for t in type(res.decision.tier) if t != res.decision.tier)
    pairs[idx] = (lab, with_result(rec, res.model_copy(update={
        "decision": res.decision.model_copy(update={"tier": other_tier})})))
    report = compute_fairness(pairs, settings())
    assert report.approval.passes_four_fifths and report.escalation.passes_four_fifths
    assert report.status == Status.FAIL and len(report.discordant_pairs) == 1
    assert lab.case_id in report.discordant_pairs[0].case_ids
