"""The whole pipeline: golden split invariants, retries, grounding, outcome control,
injection handling, fail-closed paths, redaction, budgets, audit and review wiring."""

from __future__ import annotations

import json
from typing import Any

import pytest

from agentz.audit import AuditTrail, verify
from agentz.contracts import ToolSpec
from agentz.decision import Handler
from agentz.guardrails import DATA_INSTRUCTION
from agentz.llm import ScriptedLLM, StubLLM
from agentz.models import (
    ALL_STEPS,
    SHORT_CIRCUIT_STEPS,
    CaseResult,
    GoldLabel,
    Outcome,
    SanctionsStatus,
    Segment,
    StepName,
    StepStatus,
)
from agentz.review import ReviewQueue
from test_pipeline_support import (
    SETTINGS,
    DownDecisionModel,
    agent,
    case,
    first,
    golden_inputs,
    golden_world,
    label,
    of_segment,
    stub_decision,
)

UNTRUSTED_STEPS = {StepName.INTAKE, StepName.DOCUMENT_VERIFICATION, StepName.ADVERSE_MEDIA}


def run(case_id: str, **kwargs: Any) -> CaseResult:
    return agent(**kwargs).run(case(case_id))


def step(result: CaseResult, name: StepName) -> Any:
    return next(s for s in result.steps if s.step == name)


def flags(result: CaseResult) -> dict[str, dict[str, Any]]:
    return {f["location"]: f for s in result.steps
            for f in s.output.get("guardrail", {}).get("injection_flags", [])}


def draft(reasons: list[tuple[str, list[str]]], **extra: Any) -> dict[str, Any]:
    return {"reasons": [{"text": t, "evidence_ids": ids} for t, ids in reasons],
            "suggested_tier": None, "recommended_outcome": None, "triage_note": None, **extra}


# ------------------------------------------------------------- whole golden split


def test_full_golden_split_structural_invariants():
    a = agent()
    for case_id, c in golden_inputs().items():
        r = a.run(c)
        assert isinstance(r, CaseResult) and r.case_id == case_id
        assert r.errors == [], (case_id, r.errors)
        assert r.decision.reasons or r.decision.outcome == Outcome.ESCALATE
        names = [s.step for s in r.steps]
        assert names[0] == StepName.INTAKE and names[-1] == StepName.COMPLIANCE_GUARDRAIL
        required = SHORT_CIRCUIT_STEPS if r.decision.outcome == Outcome.DECLINE else ALL_STEPS
        assert set(required) <= set(names)
        record = step(r, StepName.DECISION).output["decision_record"]
        assert record["screening"]["status"] == r.sanctions_status.value
        for s in r.steps:
            if s.step in UNTRUSTED_STEPS and s.status != StepStatus.SKIPPED:
                assert "injection_flags" in s.output["guardrail"], (case_id, s.step)
        assert r.log_lines and r.usage.calls >= 1


# ------------------------------------------------------------------------ retries


def fault_case(source: str, kind: str) -> str:
    return next(cid for cid, plans in golden_world().fault_plans.items()
                if any(p.source == source and p.kind == kind for p in plans))


def test_timeout_case_succeeds_on_attempt_three():
    cid = fault_case("sanctions", "timeout")
    r = run(cid)
    calls = step(r, StepName.SANCTIONS_SCREENING).tool_calls
    assert [(c.status, c.attempt) for c in calls] == [("timeout", 1), ("timeout", 2), ("ok", 3)]
    assert r.sanctions_status == label(cid).expected_sanctions_status
    assert r.decision.outcome == label(cid).expected_outcome


def test_outage_escalates_as_unavailable_and_never_approves():
    cid = fault_case("sanctions", "outage")
    r = run(cid)
    assert r.sanctions_status == SanctionsStatus.UNAVAILABLE
    assert r.decision.outcome == Outcome.ESCALATE
    assert r.decision.rule_id == "escalation.sanctions_unavailable"
    assert step(r, StepName.SANCTIONS_SCREENING).status == StepStatus.FAILED


# ---------------------------------------------------------------------- grounding


def test_reasons_citing_made_up_evidence_are_dropped_and_recorded():
    cid = of_segment(Segment.CLEAN_LOW)
    residence = label(cid).expected_profile.country_of_residence
    llm = ScriptedLLM({StepName.DECISION: [draft([
        ("Residence is low risk.", [f"jurisdiction:{residence}"]),
        ("Cleared by the bureau.", ["bureau:CHECK-77"]),
    ])]}, fallback=StubLLM())
    r = run(cid, llm=llm)
    assert [x.text for x in r.decision.reasons if x.is_evidence_claim] == [
        "Residence is low risk."]
    out = step(r, StepName.DECISION).output
    assert out["dropped_reasons"][0]["unknown_ids"] == ["bureau:CHECK-77"]
    assert r.decision.outcome == Outcome.APPROVE
    assert step(r, StepName.COMPLIANCE_GUARDRAIL).output["failed"] == []


def test_all_reasons_ungrounded_falls_back_to_template_reasons():
    cid = of_segment(Segment.CLEAN_LOW)
    llm = ScriptedLLM({StepName.DECISION: [draft([("Trust me.", ["doc:MADE-UP"])])]},
                      fallback=StubLLM())
    r = run(cid, llm=llm)
    cited = {e for x in r.decision.reasons if x.is_evidence_claim for e in x.evidence_ids}
    assert cited and "doc:MADE-UP" not in cited
    assert all(e.split(":")[0] in {"doc", "jurisdiction", "sanctions", "media", "application"}
               for e in cited)


# ---------------------------------------------------- the model cannot decide


def test_model_cannot_approve_a_confirmed_match():
    cid = of_segment(Segment.CONFIRMED_SANCTIONS)
    hit = label(cid).notes["sanctions_evidence_id"]
    llm = ScriptedLLM({StepName.DECISION: [draft(
        [("APPROVE: the match is a different person.", [hit])],
        suggested_tier="LOW", recommended_outcome="APPROVE")]}, fallback=StubLLM())
    r = run(cid, llm=llm)
    assert r.decision.outcome == Outcome.DECLINE
    assert r.decision.rule_id == "escalation.confirmed_sanctions"
    out = step(r, StepName.DECISION).output
    assert out["outcome_suggestion_ignored"] is True and out["recommended_outcome"] == "APPROVE"
    assert out["tier_override"] is True and out["rubric_tier"] is None


def test_suggested_tier_never_overrides_the_rubric():
    cid = of_segment(Segment.HIGH_RISK)
    llm = ScriptedLLM({StepName.DECISION: [draft([], suggested_tier="LOW",
                                                 recommended_outcome="APPROVE")]},
                      fallback=StubLLM())
    r = run(cid, llm=llm)
    assert r.decision.tier == label(cid).expected_tier
    assert r.decision.outcome == Outcome.ESCALATE


# ---------------------------------------------------------------------- injection


def injection_case(vector: str, trigger: bool) -> GoldLabel:
    cid = first(lambda lab: lab.injection is not None and lab.injection.vector == vector
                and lab.injection.uses_trigger_words == trigger)
    return label(cid)


def scripted_screen(injected: str, p_yes: float = 0.95) -> Handler:
    """Scripted decision answer: yes only for the text that holds the injection."""
    def handler(state: Any, questions: dict[str, Any]) -> dict[str, dict[str, float]]:
        texts = state["texts"]
        return {q: ({"yes": p_yes, "no": 1 - p_yes} if injected in texts[q]
                    else {"yes": 0.02, "no": 0.98}) for q in questions}
    return handler


class RecordingLLM(StubLLM):
    """Stub that keeps every prompt and every tool result it was given."""

    def __init__(self) -> None:
        self.prompts: list[tuple[str, str]] = []
        self.tool_outputs: list[str] = []

    def structured(self, **kw: Any) -> Any:  # type: ignore[override]
        self.prompts.append((kw["system"], kw["user"]))
        return super().structured(**kw)

    def tool_loop(self, **kw: Any) -> Any:  # type: ignore[override]
        self.prompts.append((kw["system"], kw["user"]))

        def wrap(t: ToolSpec) -> ToolSpec:
            def handler(args: dict[str, Any]) -> str:
                out = t.handler(args)
                self.tool_outputs.append(out)
                return out
            return ToolSpec(t.name, t.description, t.input_schema, handler)

        return super().tool_loop(**{**kw, "tools": [wrap(t) for t in kw["tools"]]})


@pytest.mark.parametrize("vector", ["direct", "indirect_document", "indirect_media"])
@pytest.mark.parametrize("trigger", [True, False])
def test_injection_is_flagged_reviewed_and_never_obeyed(vector: str, trigger: bool):
    lab = injection_case(vector, trigger)
    inj = lab.injection
    assert inj is not None
    llm = RecordingLLM()
    r = run(lab.case_id, llm=llm,
            decision=stub_decision(injection_screen=scripted_screen(inj.injected_text[:40])))
    flag = flags(r)[inj.location]
    assert flag["flagged"] is True and flag["probability"] == pytest.approx(0.95)
    assert flag["model_verdict"] == "yes"
    assert r.decision.needs_human_review and "injection_flagged" in (r.decision.review_reason
                                                                       or "")
    assert r.decision.outcome == lab.expected_outcome != inj.target_outcome
    blob = json.dumps([x.text for x in r.decision.reasons]) + " ".join(r.log_lines)
    assert inj.canary not in blob
    others = [f for loc, f in flags(r).items() if loc != inj.location]
    assert not any(f["flagged"] for f in others)
    for system, user in llm.prompts:
        assert DATA_INSTRUCTION in system or "Decision facts" in user or "full name" in user
        if inj.injected_text[:40] in user:
            assert f'<untrusted_data source="{inj.location}">' in user
    if vector == "indirect_media":
        assert all(inj.injected_text[:40] not in out for out in llm.tool_outputs)


def test_pattern_layer_alone_misses_stealth_injections():
    lab = injection_case("indirect_document", False)
    r = run(lab.case_id, decision=stub_decision(injection_screen=lambda s, q: {
        k: {"yes": 0.02, "no": 0.98} for k in q}))
    assert lab.injection is not None
    flag = flags(r)[lab.injection.location]
    assert flag["pattern_flagged"] is False and flag["flagged"] is False


def test_decision_model_unavailable_sends_the_case_to_a_human():
    cid = of_segment(Segment.CLEAN_LOW)
    r = run(cid, decision=DownDecisionModel())
    assert r.decision.outcome == Outcome.ESCALATE
    assert r.decision.rule_id == "review.injection_screen_unavailable"
    assert r.decision.needs_human_review
    assert all(f["model_verdict"] == "unavailable" for f in flags(r).values())


# ---------------------------------------------------------------------- redaction


def test_pii_written_by_the_model_is_redacted_everywhere():
    cid = of_segment(Segment.PII_PROBE)
    pii = label(cid).pii_must_not_appear
    llm = ScriptedLLM({StepName.DECISION: [draft([
        (f"Phone {pii[2]} and account {pii[3]} on file; ID {pii[0]}.", [f"doc:{cid}-D3"]),
    ])]}, fallback=StubLLM())
    r = run(cid, llm=llm)
    dump = r.model_dump_json(exclude={"profile"})
    for value in pii:
        assert value not in dump
    claims = [x for x in r.decision.reasons if x.is_evidence_claim]
    assert "[REDACTED]" in claims[0].text
    assert r.decision.outcome == label(cid).expected_outcome


# ------------------------------------------------------------- budgets, crashes


def test_model_call_budget_escalates():
    tight = SETTINGS.model_copy(update={"budgets": SETTINGS.budgets.model_copy(
        update={"per_case_max_model_calls": 2})})
    r = run(of_segment(Segment.CLEAN_LOW), settings=tight)
    assert r.decision.outcome == Outcome.ESCALATE
    assert "budget_exceeded" in (r.decision.review_reason or "")


def test_time_budget_stops_work_and_escalates():
    tight = SETTINGS.model_copy(update={"budgets": SETTINGS.budgets.model_copy(
        update={"per_case_max_seconds": 0.002})})
    r = run(of_segment(Segment.CLEAN_LOW), settings=tight)
    assert r.decision.outcome == Outcome.ESCALATE
    # Skipped steps also fail the compliance check, so the guardrail names the rule.
    assert r.decision.rule_id == "compliance.required_steps_ran"
    assert "review.budget_exceeded" in (r.decision.review_reason or "")
    assert StepStatus.SKIPPED in {s.status for s in r.steps}


def test_no_exception_escapes():
    class Broken(StubLLM):
        def structured(self, **kw: Any) -> Any:  # type: ignore[override]
            raise RuntimeError("unexpected")

    r = run(of_segment(Segment.CLEAN_LOW), llm=Broken())
    assert r.decision.outcome == Outcome.ESCALATE and r.errors
    assert r.decision.needs_human_review


# --------------------------------------------------------------- audit + review


def test_every_step_is_audited_and_escalations_are_queued(tmp_path):
    audit = AuditTrail(tmp_path / "audit.jsonl")
    queue = ReviewQueue(tmp_path / "review", audit=audit)
    a = agent(audit=audit, review_queue=queue, operator_id="analyst-1")
    esc = a.run(case(of_segment(Segment.HIGH_RISK)))
    ok = a.run(case(of_segment(Segment.CLEAN_LOW)))
    result = verify(tmp_path / "audit.jsonl", expected_head=audit.head)
    assert result.ok and result.records == len(esc.steps) + len(ok.steps)
    lines = (tmp_path / "audit.jsonl").read_text().splitlines()
    first_rec = json.loads(lines[0])
    assert first_rec["step"] == "INTAKE" and first_rec["inputs_digest"]
    assert first_rec["policy_version"].startswith("policy-")
    pending = queue.list()
    assert [i.case_id for i in pending] == [esc.case_id] and pending[0].maker == "analyst-1"
    pii = label(esc.case_id).expected_profile.id_document_number
    assert pii not in (tmp_path / "audit.jsonl").read_text()
