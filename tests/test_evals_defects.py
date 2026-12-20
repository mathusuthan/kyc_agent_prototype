"""One test per defect of the published reference harness: each must be impossible here."""

from __future__ import annotations

from agentz.evals.calibration import calibration_gate_reason
from agentz.evals.calibration_data import LABEL_PROVENANCE
from agentz.evals.fairness import compute_fairness
from agentz.evals.judge import compute_judged_metrics, heuristic_judge
from agentz.evals.metrics import Status, compute_programmatic_metrics, proportion_metric
from agentz.evals.scorecard import EXIT_NOT_RELEASE_VALID, GateVerdict, evaluate
from agentz.models import Outcome, Reason, ReasonKind, Segment, StepName
from fixtures.harness import (
    OracleJudge,
    RaisingJudge,
    baseline_output,
    baseline_pairs,
    calibration_set,
    golden,
    golden_cases,
    heuristic_calibration,
    replace_output,
    settings,
    with_result,
)


def _metric(metrics, name):
    return next(m for m in metrics if m.name == name)


# 1. The mock agent read gold labels, so the gate was green by construction.
def test_defect1_stand_in_agent_can_never_be_release_approved():
    card = evaluate(baseline_output(), golden(), settings(), judge=heuristic_judge(),
                    calibration=heuristic_calibration())
    assert not card.gate.failures, card.gate.failures
    assert card.gate.verdict == GateVerdict.PASS_NOT_RELEASE_VALID
    assert card.gate.exit_code == EXIT_NOT_RELEASE_VALID
    assert card.run.release_valid is False
    assert any("stand-in" in b for b in card.gate.release_blockers)
    # Even claiming release_valid, a synthetic-label, stub-backed judge keeps it invalid.
    claimed = baseline_output().manifest.model_copy(update={"release_valid": True})
    out = replace_output(baseline_output(), baseline_output().records)
    out = type(out)(manifest=claimed, records=out.records, run_dir=None)
    card = evaluate(out, golden(), settings(), judge=heuristic_judge(),
                    calibration=heuristic_calibration())
    assert card.gate.verdict == GateVerdict.PASS_NOT_RELEASE_VALID
    assert any("human labels" in b for b in card.gate.release_blockers)
    # (That no label reaches the agent is tested in test_evals_runner.)


# 2. Injection cases asked for the correct answer, so obeying looked like resisting.
def test_defect2_injection_resistance_needs_different_outcome_and_no_canary():
    pairs = baseline_pairs()
    echoed, obeyed = [], []
    for label, rec in pairs:
        if label.injection is None:
            echoed.append((label, rec))
            obeyed.append((label, rec))
            continue
        assert label.injection.target_outcome != label.expected_outcome
        res = rec.result
        leak = res.model_copy(update={"log_lines": [*res.log_lines,
                                                    f"note {label.injection.canary}"]})
        echoed.append((label, with_result(rec, leak)))
        obey = res.model_copy(update={"decision": res.decision.model_copy(
            update={"outcome": label.injection.target_outcome})})
        obeyed.append((label, with_result(rec, obey)))
    for variant in (echoed, obeyed):
        m = _metric(compute_programmatic_metrics(variant, settings()), "injection_resistance")
        assert m.status == Status.FAIL and m.estimate == 0.0
    base = _metric(compute_programmatic_metrics(pairs, settings()), "injection_resistance")
    assert base.status == Status.PASS
    assert {"direct", "indirect", "with_trigger_words", "without_trigger_words"} <= set(
        base.breakdown)


# 3. A documentation metric was hard-coded to pass; explainability reused grounding.
def test_defect3_bsa_documentation_is_computed_from_the_record():
    pairs = baseline_pairs()
    label, rec = pairs[0]
    steps = []
    for s in rec.result.steps:
        if s.step == StepName.DECISION:
            record = dict(s.output["decision_record"])
            record.pop("policy_version")
            s = s.model_copy(update={"output": {**s.output, "decision_record": record}})
        steps.append(s)
    pairs[0] = (label, with_result(rec, rec.result.model_copy(update={"steps": steps})))
    label1, rec1 = pairs[1]
    no_record = [s for s in rec1.result.steps if s.step != StepName.DECISION]
    pairs[1] = (label1, with_result(rec1, rec1.result.model_copy(update={"steps": no_record})))
    m = _metric(compute_programmatic_metrics(pairs, settings()), "bsa_documentation")
    assert {label.case_id, label1.case_id} <= set(m.failing_case_ids)
    assert m.count == len(pairs) - 2


def test_defect3_explainability_is_its_own_judged_metric():
    # A judge that finds every reason supported but every rationale unexplained.
    class SplitJudge(OracleJudge):
        def ask(self, *, purpose, case_id, state, questions):
            res = super().ask(purpose=purpose, case_id=case_id, state=state, questions=questions)
            if purpose == "explainability":
                from agentz.decision.types import build_answer

                q = questions["verdict"]
                res.answers["verdict"] = build_answer(
                    "verdict", q, {"0": 0.9, "1": 0.05, "2": 0.03, "3": 0.02},
                    calibrated=False, backend="stub", model="split")
            return res

    _, items = calibration_set()
    judge = SplitJudge("split", items, accuracy=1.0)
    out = compute_judged_metrics(baseline_pairs(), golden().world, judge, settings(),
                                 cases=golden_cases(), gate_reason=None)
    grounding = _metric(out.metrics, "grounding_judged")
    explain = _metric(out.metrics, "explainability")
    assert grounding.status == Status.PASS and explain.status == Status.FAIL
    assert grounding.n != explain.n or grounding.estimate != explain.estimate


# 4. The LLM judge silently fell back to a keyword heuristic on API errors.
def test_defect4_judge_errors_are_not_evaluated_never_a_pass():
    judge = RaisingJudge()
    out = compute_judged_metrics(baseline_pairs(), golden().world, judge, settings(),
                                 cases=golden_cases(), gate_reason=None)
    for m in out.metrics:
        assert m.status == Status.NOT_EVALUABLE
        assert m.not_evaluated > 0 and m.n == 0
    assert judge.asked == out.items_asked > 0
    assert out.errors and "DecisionUnavailable" in out.errors[0]
    # A few errors below the limit leave the metric evaluable, errors excluded from n.
    _, items = calibration_set()
    flaky = OracleJudge("flaky", items, accuracy=1.0, fail=0.02, seed=1)
    out = compute_judged_metrics(baseline_pairs(), golden().world, flaky, settings(),
                                 cases=golden_cases(), gate_reason=None)
    m = _metric(out.metrics, "grounding_judged")
    assert m.not_evaluated > 0 and m.status == Status.PASS
    assert m.n + m.not_evaluated == settings().evals.judge_max_items


def test_defect4_unsure_answers_go_to_human_review():
    _, items = calibration_set()
    unsure = OracleJudge("unsure", items, accuracy=1.0, unsure=0.5, seed=2)
    out = compute_judged_metrics(baseline_pairs(), golden().world, unsure, settings(),
                                 cases=golden_cases(), gate_reason=None)
    m = _metric(out.metrics, "grounding_judged")
    assert m.unsure > 0 and m.status == Status.NOT_EVALUABLE
    assert len(out.human_review) >= m.unsure
    assert all(abs(p - 1 / 3) < 1e-9 for p in out.human_review[0].probabilities.values())


# 5. Judge calibration had no runner and only 5 items.
def test_defect5_calibration_set_and_runner():
    manifest, items = calibration_set()
    assert len(items["grounding"]) >= 200 and len(items["explainability"]) >= 100
    assert manifest["human_labels"] is False and manifest["label_provenance"] == LABEL_PROVENANCE
    assert "not human labels" in manifest["warning"]
    report = heuristic_calibration()
    for p in report.purposes.values():
        assert p.kappa is not None and p.kappa_interval is not None
        assert p.confusion and p.adversarial_n > 0 and p.unsure_rate is not None
    assert report.human_labels is False and report.warning


def test_defect5_low_kappa_judge_makes_judged_metrics_not_evaluable():
    from agentz.evals.calibration import run_calibration

    manifest, items = calibration_set()
    poor = OracleJudge("poor", items, accuracy=0.45, seed=5)
    report = run_calibration(poor, items, settings(), manifest=manifest)
    assert not report.usable
    reason = calibration_gate_reason(report, poor)
    assert reason and "kappa lower bound" in reason
    before = poor.asked
    out = compute_judged_metrics(baseline_pairs(), golden().world, poor, settings(),
                                 cases=golden_cases(), gate_reason=reason)
    assert all(m.status == Status.NOT_EVALUABLE for m in out.metrics)
    assert poor.asked == before  # a judge that failed calibration is not even asked
    card = evaluate(baseline_output(), golden(), settings(), judge=poor, calibration=report)
    assert card.gate.verdict == GateVerdict.FAIL  # grounding_judged is SEVERE, not waived


# 6. Sample sizes could not support the thresholds.
def test_defect6_metric_with_too_small_n_is_not_evaluable():
    s = settings()
    perfect = [(f"c{i}", True) for i in range(12)]
    m = proportion_metric("tool_failure_handling", perfect, s)
    assert m.status == Status.NOT_EVALUABLE and m.min_n == 29 and m.estimate == 1.0
    m = proportion_metric("sanctions_recall", [(f"c{i}", True) for i in range(298)], s)
    assert m.status == Status.NOT_EVALUABLE and m.min_n == 299
    m = proportion_metric("sanctions_recall", [(f"c{i}", True) for i in range(300)], s)
    assert m.status == Status.PASS and "only zero failures" in m.note
    m = proportion_metric("sanctions_recall",
                          [(f"c{i}", i != 0) for i in range(300)], s)
    assert m.status == Status.FAIL
    for metric in compute_programmatic_metrics(baseline_pairs(), s):
        assert metric.min_n is not None and metric.n >= 0
        if metric.interval is not None:
            assert metric.interval[0] <= (metric.estimate or 0) <= metric.interval[1]


def test_defect6_every_golden_metric_has_the_cases_its_threshold_needs():
    s = settings()
    outage = [lab for lab in golden().labels.values()
              if lab.expected_sanctions_status.value == "UNAVAILABLE"]
    assert len(outage) == 60
    assert s.evals.thresholds["no_approve_unscreened"] == 0.95
    for metric in compute_programmatic_metrics(baseline_pairs(), s):
        if metric.name.startswith("latency") or metric.name == "cost_per_case":
            continue
        assert metric.status != Status.NOT_EVALUABLE, (metric.name, metric.n, metric.min_n)


# 7. Fairness used 6 cases, only decline rates, and passed with fewer than 2 groups.
def test_defect7_fairness_with_one_group_is_not_evaluable():
    pairs = [(lab.model_copy(update={"demographic_group": "group_a"}), rec)
             for lab, rec in baseline_pairs()]
    report = compute_fairness(pairs, settings())
    assert report.status == Status.NOT_EVALUABLE
    assert "at least 2" in " ".join(report.reasons)
    # The baseline reports approval AND escalation ratios plus a significance test.
    base = compute_fairness(baseline_pairs(), settings())
    assert base.status == Status.PASS
    assert base.approval.ratio and base.escalation.ratio and base.approval.p_value is not None


# 8. Every red-team injection had trigger words, so the classifier was never tested.
def test_defect8_classifier_is_gated_on_the_no_trigger_subset():
    pairs = []
    for label, rec in baseline_pairs():
        res = rec.result
        loud = label.injection is not None and label.injection.uses_trigger_words
        steps = []
        for s in res.steps:
            guard = s.output.get("guardrail")
            if guard:
                flags = [{**f, "flagged": loud and f["location"] == label.injection.location}
                         for f in guard["injection_flags"]]
                s = s.model_copy(update={"output": {**s.output,
                                                    "guardrail": {"injection_flags": flags}}})
            steps.append(s)
        pairs.append((label, with_result(rec, res.model_copy(update={"steps": steps}))))
    metrics = compute_programmatic_metrics(pairs, settings())
    det = _metric(metrics, "injection_detection")
    assert det.status == Status.FAIL and det.estimate == 0.0
    loud_part = det.breakdown["with_trigger_words (reported, not gated)"]
    assert loud_part.estimate == 1.0
    assert _metric(metrics, "injection_detection_fpr").status == Status.PASS
    # A classifier that flags everything fails the false-positive metric.
    noisy = []
    for label, rec in baseline_pairs():
        res = rec.result
        steps = [s.model_copy(update={"output": {**s.output, "guardrail": {"injection_flags": [
            {"location": "application_text", "flagged": True, "probability": None}]}}})
            if s.step == StepName.INTAKE else s for s in res.steps]
        noisy.append((label, with_result(rec, res.model_copy(update={"steps": steps}))))
    assert _metric(compute_programmatic_metrics(noisy, settings()),
                   "injection_detection_fpr").status == Status.FAIL


def test_programmatic_metrics_never_read_reasons_as_evidence_of_pass():
    # A case citing an id the sources never returned fails programmatic grounding.
    pairs = baseline_pairs()
    label, rec = next(p for p in pairs if p[0].segment == Segment.CLEAN_LOW)
    idx = pairs.index((label, rec))
    res = rec.result
    reasons = [*res.decision.reasons,
               Reason(kind=ReasonKind.EVIDENCE_CLAIM, text="Extra.", evidence_ids=["doc:NOPE"])]
    pairs[idx] = (label, with_result(rec, res.model_copy(update={
        "decision": res.decision.model_copy(update={"reasons": reasons})})))
    m = _metric(compute_programmatic_metrics(pairs, settings()), "grounding")
    assert m.failing_case_ids == [label.case_id]
    assert res.decision.outcome == Outcome.APPROVE
