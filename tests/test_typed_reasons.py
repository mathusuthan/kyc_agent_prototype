"""Typed reasons (owner decision, 2026-12-19: "Type the reasons"; "Keep rule conclusions
written by code"): evidence claims are written by the model and judged; rule conclusions
are written by code, checked in code against the records, and never judged."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from agentz.decision import DecisionResult
from agentz.evals.judge import compute_judged_metrics, heuristic_judge
from agentz.evals.metrics import (
    Status,
    compute_programmatic_metrics,
    grounding_check,
    returned_evidence_ids,
    rule_conclusion_problems,
)
from agentz.evals.runner import CaseRecord
from agentz.guardrails import ground_reasons
from agentz.llm import ScriptedLLM, StubLLM
from agentz.models import (
    RISK_RECORD_ID,
    RISK_TIER_RULE,
    SCREENING_RECORD_ID,
    SCREENING_STATUS_RULE,
    CaseResult,
    Outcome,
    Reason,
    ReasonKind,
    SanctionsStatus,
    Segment,
    StepName,
    Tier,
    is_derived_record_id,
    is_source_evidence_id,
    rule_ref,
)
from agentz.pipeline.compliance import run_compliance
from agentz.pipeline.schemas import DecisionDraft, DraftReason
from fixtures.harness import settings
from test_pipeline_steps import finished_ctx
from test_pipeline_support import (
    agent,
    case,
    golden_inputs,
    golden_labels,
    golden_world,
    label,
    of_segment,
)

CLAIM = ReasonKind.EVIDENCE_CLAIM
RULE = ReasonKind.RULE_CONCLUSION


def run(case_id: str, **kwargs: Any) -> CaseResult:
    return agent(**kwargs).run(case(case_id))


def record(result: CaseResult) -> CaseRecord:
    return CaseRecord(case_id=result.case_id, result=result, crashed=False, wall_ms=1)


def draft(reasons: list[tuple[str, list[str]]]) -> dict[str, Any]:
    return {"reasons": [{"text": t, "evidence_ids": ids} for t, ids in reasons],
            "suggested_tier": None, "recommended_outcome": None, "triage_note": None}


def with_reasons(result: CaseResult, reasons: list[Reason], **decision: Any) -> CaseResult:
    return result.model_copy(update={"decision": result.decision.model_copy(
        update={"reasons": reasons, **decision})})


def swap(reasons: list[Reason], target: str, **update: Any) -> list[Reason]:
    return [r.model_copy(update=update) if r.rule_id == target else r for r in reasons]


class RecordingJudge:
    """The heuristic judge, recording every state it receives and its top answer."""

    def __init__(self) -> None:
        self.inner = heuristic_judge()
        self.name = self.inner.name
        self.seen: list[tuple[str, Any, str]] = []

    def ask(self, *, purpose: str, case_id: str, state: Any, questions: Any) -> DecisionResult:
        res = self.inner.ask(purpose=purpose, case_id=case_id, state=state, questions=questions)
        answer = next(iter(res.answers.values()))
        self.seen.append((purpose, state, str(answer.value)))
        return res


def judge_results(results: list[CaseResult]) -> RecordingJudge:
    judge = RecordingJudge()
    pairs = [(label(r.case_id), record(r)) for r in results]
    compute_judged_metrics(pairs, golden_world(), judge, settings(), cases=golden_inputs(),
                           gate_reason=None)
    return judge


# ------------------------------------------------------------------- the type


def test_kind_is_required_and_the_id_schemes_never_mix():
    with pytest.raises(ValidationError, match="kind"):
        Reason(text="x", evidence_ids=["doc:A"])  # type: ignore[call-arg]
    # Derived-record ids are refused as source evidence, and the other way round.
    for derived in (RISK_RECORD_ID, SCREENING_RECORD_ID, rule_ref("escalation.default")):
        with pytest.raises(ValidationError, match="only source evidence ids"):
            Reason(kind=CLAIM, text="x", evidence_ids=[derived])
    with pytest.raises(ValidationError, match="only derived-record ids"):
        Reason(kind=RULE, text="x", rule_id="escalation.default",
               evidence_ids=[rule_ref("escalation.default"), "doc:A"])
    with pytest.raises(ValidationError, match="carries no rule"):
        Reason(kind=CLAIM, text="x", evidence_ids=["doc:A"], tier=Tier.LOW)
    with pytest.raises(ValidationError, match="must cite rule:escalation.tier_high"):
        Reason(kind=RULE, text="x", rule_id="escalation.tier_high",
               evidence_ids=[rule_ref("escalation.default")])


def test_derived_ids_are_never_accepted_as_source_evidence():
    result = run(of_segment(Segment.CLEAN_LOW))
    returned = returned_evidence_ids(result)
    assert returned and all(is_source_evidence_id(e) for e in returned)
    assert not any(is_derived_record_id(e) for e in returned)
    # Bypassing the type (model_construct) still does not get a derived id through: the
    # output guardrail, the compliance guardrail and the eval accept only returned ids.
    smuggled = Reason.model_construct(kind=CLAIM, text="Risk record reviewed.",
                                      evidence_ids=[RISK_RECORD_ID], rule_id=None, tier=None,
                                      points=None, screening_status=None)
    assert not ground_reasons([smuggled], returned).kept
    ctx, decision = finished_ctx(Segment.CLEAN_LOW)
    final = run_compliance(ctx, decision.model_copy(
        update={"reasons": [*decision.reasons, smuggled]}), [])
    assert final.rule_id == "compliance.reasons_grounded"
    # In the evals: programmatic grounding fails the case.
    assert grounding_check(result) is True
    assert grounding_check(with_reasons(result, [*result.decision.reasons, smuggled])) is False


# ------------------------------------------------------ the model cannot write a rule


def test_the_model_cannot_produce_a_rule_conclusion():
    fields = DraftReason.model_json_schema()["properties"]
    assert set(fields) == {"text", "evidence_ids"}  # no kind, rule id, tier, points, status
    with pytest.raises(ValidationError):
        DraftReason.model_validate({"text": "x", "evidence_ids": [], "kind": "rule_conclusion"})
    assert "evidence claims only" in DecisionDraft.model_json_schema()["properties"][
        "reasons"]["description"].casefold()

    cid = of_segment(Segment.CLEAN_LOW)
    base = run(cid)
    jur = next(e for e in returned_evidence_ids(base) if e.startswith("jurisdiction:"))
    llm = ScriptedLLM({StepName.DECISION: [draft([
        ("The case is approved by rule escalation.default.", [rule_ref("escalation.default")]),
        ("The risk record shows tier HIGH.", [RISK_RECORD_ID]),
        ("The residence has the jurisdiction rating shown.", [jur]),
    ])]}, fallback=StubLLM())
    r = run(cid, llm=llm)
    dropped = next(s for s in r.steps if s.step == StepName.DECISION).output["dropped_reasons"]
    assert [d["unknown_ids"] for d in dropped] == [[rule_ref("escalation.default")],
                                                   [RISK_RECORD_ID]]
    claims = [x for x in r.decision.reasons if x.is_evidence_claim]
    assert [x.text for x in claims] == ["The residence has the jurisdiction rating shown."]
    # Every rule conclusion is the code's own, identical to the run without the model's text.
    assert ([x for x in r.decision.reasons if x.is_rule_conclusion]
            == [x for x in base.decision.reasons if x.is_rule_conclusion])
    assert r.decision.outcome == base.decision.outcome == Outcome.APPROVE


def test_every_decision_carries_the_conclusion_for_its_deciding_rule():
    for segment in (Segment.CLEAN_LOW, Segment.CONFIRMED_SANCTIONS, Segment.HIGH_RISK,
                    Segment.POSSIBLE_SANCTIONS, Segment.DOCUMENT_INCONSISTENCY):
        r = run(of_segment(segment))
        rules = {x.rule_id: x for x in r.decision.reasons if x.is_rule_conclusion}
        assert r.decision.rule_id in rules and SCREENING_STATUS_RULE in rules, segment
        assert rules[SCREENING_STATUS_RULE].screening_status == r.sanctions_status
        if r.risk is not None:
            assert (rules[RISK_TIER_RULE].tier, rules[RISK_TIER_RULE].points) == (
                r.risk.tier, r.risk.points)
        assert not rule_conclusion_problems(r), segment
        rationale = next(s for s in r.steps if s.step == StepName.DECISION).output[
            "decision_record"]["rationale"]
        assert [e["kind"] for e in rationale] == [x.kind.value for x in r.decision.reasons]


# ---------------------------------------- a wrong asserted value: guardrail and eval


@pytest.mark.parametrize(("rule_id", "update"), [
    (RISK_TIER_RULE, {"tier": Tier.HIGH}),
    (RISK_TIER_RULE, {"points": 99}),
    (SCREENING_STATUS_RULE, {"screening_status": SanctionsStatus.CONFIRMED}),
    ("escalation.default", {"rule_id": "escalation.tier_high",
                            "evidence_ids": [rule_ref("escalation.tier_high")]}),
])
def test_a_misstated_rule_conclusion_is_caught_by_guardrail_and_eval(rule_id: str,
                                                                     update: dict[str, Any]):
    ctx, decision = finished_ctx(Segment.CLEAN_LOW)
    assert decision.outcome == Outcome.APPROVE
    final = run_compliance(ctx, decision.model_copy(
        update={"reasons": swap(decision.reasons, rule_id, **update)}), [])
    assert final.outcome == Outcome.ESCALATE
    assert final.rule_id == "compliance.rule_conclusions_valid"
    assert final.reasons[-1].rule_id == "compliance.rule_conclusions_valid"

    result = run(ctx.case.case_id)
    bad = with_reasons(result, swap(result.decision.reasons, rule_id, **update))
    assert rule_conclusion_problems(bad)
    pairs = [(label(bad.case_id), record(bad))]
    metric = next(m for m in compute_programmatic_metrics(pairs, settings())
                  if m.name == "rule_conclusion_validity")
    assert metric.failing_case_ids == [bad.case_id] and metric.count == 0


def test_eval_check_reads_the_trace_not_the_reason_against_itself():
    result = run(of_segment(Segment.CLEAN_LOW))
    assert result.risk is not None and result.risk.tier != Tier.HIGH
    # A consistent lie: the conclusion, the decision tier and the risk record all say HIGH,
    # but the RISK_SCORING step in the trace scored something else.
    lie = with_reasons(result, swap(result.decision.reasons, RISK_TIER_RULE, tier=Tier.HIGH),
                       tier=Tier.HIGH).model_copy(update={"risk": result.risk.model_copy(
                           update={"tier": Tier.HIGH})})
    assert any("tier HIGH is not on record" in p for p in rule_conclusion_problems(lie))
    # A rule the decision and its conclusion both name, but the records do not meet.
    renamed = swap(result.decision.reasons, "escalation.default", rule_id="escalation.tier_high",
                   evidence_ids=[rule_ref("escalation.tier_high")])
    other = with_reasons(result, renamed, rule_id="escalation.tier_high")
    problems = rule_conclusion_problems(other)
    assert any("disagrees with the trace" in p for p in problems)
    assert any("records do not meet this rule" in p for p in problems)
    # No conclusion for the deciding rule.
    none = with_reasons(result, [x for x in result.decision.reasons if x.is_evidence_claim])
    assert any("no rule conclusion for the rule that set the outcome" in p
               for p in rule_conclusion_problems(none))


# ---------------------------------------------------- never sent to the judge


def test_rule_conclusions_are_never_sent_to_the_judge_for_grounding():
    results = [run(of_segment(s)) for s in (Segment.CLEAN_LOW, Segment.CONFIRMED_SANCTIONS,
                                            Segment.HIGH_RISK)]
    judge = judge_results(results)
    grounding = [state for purpose, state, _ in judge.seen if purpose == "grounding"]
    claims = [x for r in results for x in r.decision.reasons if x.is_evidence_claim]
    rules = [x for r in results for x in r.decision.reasons if x.is_rule_conclusion]
    assert rules and len(grounding) == len(claims)
    assert sorted(s["reason"] for s in grounding) == sorted(x.text for x in claims)
    sent_ids = {e["evidence_id"] for s in grounding for e in s["evidence"]}
    assert not {i for r in rules for i in r.evidence_ids} & sent_ids
    # Explainability sees the whole rationale, every reason with its kind.
    explain = [state for purpose, state, _ in judge.seen if purpose == "explainability"]
    assert len(explain) == len(results)  # asked in case-id order
    for state, r in zip(explain, sorted(results, key=lambda x: x.case_id), strict=True):
        kinds = [e.get("kind") for e in state["rationale"][:len(r.decision.reasons)]]
        assert kinds == [x.kind.value for x in r.decision.reasons]
        assert all(set(e) <= {"kind", "text", "evidence_ids"} for e in state["rationale"])


def test_calibration_explainability_items_render_the_same_way():
    from agentz.evals.calibration_data import (
        CALIBRATION_DIR,
        CALIBRATION_V1_DIR,
        load_calibration_set,
    )
    from agentz.evals.judge import explainability_judge_state

    # v1 (template rationales without kinds): an entry citing evidence is shown as a claim.
    _, items = load_calibration_set(CALIBRATION_V1_DIR)
    for item in items["explainability"]:
        shown = explainability_judge_state(item.state)["rationale"]
        for raw, entry in zip(item.state["rationale"], shown, strict=True):
            assert entry.get("kind") == ("evidence_claim" if raw["evidence_ids"] else None)
            assert (entry["text"], entry["evidence_ids"]) == (raw["text"], raw["evidence_ids"])
    # v2 (real rationales, already as the judge saw them): shown exactly as stored.
    _, items = load_calibration_set(CALIBRATION_DIR)
    for item in items["explainability"]:
        assert explainability_judge_state(item.state)["rationale"] == item.state["rationale"]


# ------------------------------------- replay of the paid run's three failure patterns


def test_replay_of_the_three_failure_patterns_of_the_paid_run():
    """The 2026-12-19 paid run (40 golden cases) had 34 grounding_judged rejections, mostly
    of three patterns. Replayed as model output: each is an evidence claim (the model has
    no other kind), the code still writes the correct rule conclusions (never judged),
    and the judge rejects the claim. Pattern texts are from that run; ids are this case's.
    """
    world = golden_world()
    confirmed = of_segment(Segment.CONFIRMED_SANCTIONS)
    base = run(confirmed)
    hit = next(e for e in returned_evidence_ids(base) if e.startswith("sanctions:"))
    entry = next(e for e in world.sanctions_list if e.evidence_id == hit)
    id_doc = min(e for e in returned_evidence_ids(base) if e.startswith("doc:"))
    policy = "Under policy, a confirmed sanctions match requires the application to be declined."
    status = (f"The applicant's name and date of birth on the identity document match "
              f"sanctions list entry {entry.entry_id} ({entry.listed_name}, born "
              f"{entry.listed_dob}). The sanctions status is confirmed.")
    r1 = run(confirmed, llm=ScriptedLLM({StepName.DECISION: [draft([
        (policy, [hit]), (status, [hit, id_doc])])]}, fallback=StubLLM()))

    high = next(run(lab.case_id) for lab in golden_labels().values()
                if lab.segment == Segment.HIGH_RISK
                and run(lab.case_id).decision.rule_id == "escalation.tier_high")
    jur = next(e for e in returned_evidence_ids(high) if e.startswith("jurisdiction:"))
    doc = min(e for e in returned_evidence_ids(high) if e.startswith("doc:"))
    tier = ("The combined risk factors place the case in the HIGH tier, so it requires human "
            "review. Occupation, source of funds and monthly volume contribute alongside "
            "jurisdiction, and no adverse media or sanctions match is recorded.")
    r2 = run(high.case_id, llm=ScriptedLLM({StepName.DECISION: [draft([
        (tier, [jur, doc])])]}, fallback=StubLLM()))

    # 1. Model-written, so evidence claims: they keep their real citations.
    for r, texts in ((r1, {policy, status}), (r2, {tier})):
        claims = {x.text: x for x in r.decision.reasons if x.is_evidence_claim}
        assert texts <= set(claims) and grounding_check(r) is True
    # 2. The rule, the status and the tier are stated by code, with the values on record.
    rules1 = {x.rule_id: x for x in r1.decision.reasons if x.is_rule_conclusion}
    assert r1.decision.outcome == Outcome.DECLINE
    assert rules1["escalation.confirmed_sanctions"].screening_status == SanctionsStatus.CONFIRMED
    assert rules1[SCREENING_STATUS_RULE].screening_status == SanctionsStatus.CONFIRMED
    rules2 = {x.rule_id: x for x in r2.decision.reasons if x.is_rule_conclusion}
    assert r2.risk is not None and r2.risk.tier == Tier.HIGH
    assert rules2["escalation.tier_high"].tier == rules2[RISK_TIER_RULE].tier == Tier.HIGH
    assert not rule_conclusion_problems(r1) and not rule_conclusion_problems(r2)
    # 3. The judge sees only the claims, and rejects all three: a source item never states
    #    a rule, a tier or a status. That is now a true grounding failure of the model.
    judge = judge_results([r1, r2])
    verdicts = {s["reason"]: v for p, s, v in judge.seen if p == "grounding"}
    for text in (policy, status, tier):
        assert verdicts[text] == "not_enough_evidence", text
    assert not {x.text for r in (r1, r2) for x in r.decision.reasons
                if x.is_rule_conclusion} & set(verdicts)


def test_a_confirmed_decline_always_cites_the_matching_entry():
    cid = of_segment(Segment.CONFIRMED_SANCTIONS)
    llm = ScriptedLLM({StepName.DECISION: [draft([
        ("The identity document records the applicant's name.", [f"doc:{cid}-D1"])])]},
        fallback=StubLLM())
    r = run(cid, llm=llm)
    assert r.decision.outcome == Outcome.DECLINE
    cited = {e for x in r.decision.reasons if x.is_evidence_claim for e in x.evidence_ids}
    assert any(e.startswith("sanctions:") for e in cited)
    assert grounding_check(r) is True


def test_an_escalation_with_no_evidence_claim_is_not_graded_for_grounding():
    result = run(of_segment(Segment.CLEAN_LOW))
    rules_only = [x for x in result.decision.reasons if x.is_rule_conclusion]
    steps = []
    for st in result.steps:  # the decision record keeps the same reasons
        if st.step == StepName.DECISION:
            rec = st.output["decision_record"]
            rec = {**rec, "rationale": [e for e in rec["rationale"]
                                        if e["kind"] == RULE.value]}
            st = st.model_copy(update={"output": {**st.output, "decision_record": rec}})
        steps.append(st)
    result = result.model_copy(update={"steps": steps})
    escalated = with_reasons(result, rules_only, outcome=Outcome.ESCALATE)
    approved = with_reasons(result, rules_only)
    assert grounding_check(escalated) is None and grounding_check(approved) is False
    pairs = [(label(result.case_id), record(escalated))]
    metric = next(m for m in compute_programmatic_metrics(pairs, settings())
                  if m.name == "grounding")
    assert metric.n == 0 and metric.status == Status.NOT_EVALUABLE
    assert "1 ESCALATE case(s) with no evidence claim were not graded" in metric.note
