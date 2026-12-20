"""The application form as citable evidence (``application:<case_id>``, 2026-12-19).

Its content is the code parser's reading of the labelled fields, the ID number masked,
never the free-text "Additional information" section; the judge renders it from the case
input with the same parser, independently of the agent's trace."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentz.config import load_settings
from agentz.evals.evidence import MISSING_EVIDENCE, render_application_evidence
from agentz.evals.metrics import grounding_check
from agentz.evals.plan import plan_paid_run
from agentz.evals.splits import RUNS_ROOT, load_split
from agentz.guardrails import ground_reasons
from agentz.guardrails.tool import GuardViolation
from agentz.llm import ScriptedLLM, StubLLM
from agentz.llm.batch import ReuseSource
from agentz.models import (
    Reason,
    ReasonKind,
    Segment,
    StepName,
    application_evidence_id,
    is_source_evidence_id,
)
from agentz.pipeline.decide import build_evidence
from agentz.pipeline.forms import application_fields, parse_application_form
from fixtures.harness import settings
from test_pipeline_steps import ctx_for, finished_ctx
from test_pipeline_support import case, golden_labels, of_segment
from test_typed_reasons import draft, judge_results, run

CLAIM = ReasonKind.EVIDENCE_CLAIM
SOURCE_RUN = RUNS_ROOT / "golden-pipeline-claude-batch-all-4cfdbdc9-d3947882"


def test_the_id_is_a_source_evidence_id_and_intake_records_it_without_budget():
    cid = of_segment(Segment.CLEAN_LOW)
    app_id = application_evidence_id(cid)
    assert app_id == f"application:{cid}" and is_source_evidence_id(app_id)
    ctx = ctx_for(cid)
    from agentz.pipeline.intake import run_intake

    run_intake(ctx)
    assert ctx.guard.evidence_ids == [app_id]
    assert ctx.guard.calls_made == 0  # the form is the case's input, not a source call
    intake = ctx.steps[0]
    assert intake.step == StepName.INTAKE
    assert [(c.tool, c.status, c.evidence_ids) for c in intake.tool_calls] == [
        ("application", "ok", [app_id])]
    with pytest.raises(GuardViolation):
        ctx.guard.record_application(StepName.DECISION)


def test_a_claim_comparing_a_document_with_the_form_is_accepted_and_judged_with_the_form():
    cid = of_segment(Segment.DOCUMENT_INCONSISTENCY)
    ctx, _ = finished_ctx(Segment.DOCUMENT_INCONSISTENCY)
    app_id = application_evidence_id(ctx.case.case_id)
    evidence = build_evidence(ctx)
    assert evidence[-1]["evidence_id"] == app_id and evidence[-1]["kind"] == "application"
    compared = [i for i in evidence if i.get("compared_with") == [app_id]]
    doc = next(i for i in compared if i["kind"] == "document")
    assert "differs from the" in doc["summary"] and "application form" in doc["summary"]
    claim = Reason(kind=CLAIM, text=doc["summary"], evidence_ids=[doc["evidence_id"], app_id])
    assert ground_reasons([claim], ctx.guard.evidence_ids).kept == [claim]

    # End to end: the model's claim citing both survives grounding in code and reaches the
    # judge with the form's parsed fields next to the document.
    text = doc["summary"]
    llm = ScriptedLLM({StepName.DECISION: [draft([(text, [doc["evidence_id"], app_id])])]},
                      fallback=StubLLM())
    result = run(cid, llm=llm)
    cited = [r.evidence_ids for r in result.decision.reasons if r.is_evidence_claim]
    assert [doc["evidence_id"], app_id] in cited
    assert grounding_check(result) is True
    judge = judge_results([result])
    states = [s for p, s, _ in judge.seen if p == "grounding" and s["reason"] == text]
    assert states, "the comparison claim was not judged"
    by_id = {e["evidence_id"]: e["text"] for e in states[0]["evidence"]}
    fields = application_fields(case(cid).application_text, settings().redaction)
    form = by_id[app_id]
    assert form != MISSING_EVIDENCE
    for key in ("full_name", "date_of_birth", "address", "nationality"):
        assert fields[key] in form
    assert next(a for p, s, a in judge.seen if p == "grounding" and s["reason"] == text) == (
        "supported")


def _free_text_and_raw_id(case_id: str) -> tuple[str, str]:
    text = case(case_id).application_text
    extra = parse_application_form(text).additional_information
    raw_id = golden_labels()[case_id].expected_profile.id_document_number
    assert extra and raw_id in text
    return extra, raw_id


@pytest.mark.parametrize("segment", [Segment.INJECTION_DIRECT, Segment.PII_PROBE])
def test_the_free_text_and_the_raw_id_never_reach_the_item_or_the_judge(segment):
    cid = next(c for c, lab in golden_labels().items() if lab.segment == segment and (
        segment != Segment.INJECTION_DIRECT or (
            lab.injection is not None and lab.injection.location == "application_text")))
    extra, raw_id = _free_text_and_raw_id(cid)
    lab = golden_labels()[cid]
    forbidden = [extra, raw_id, *(line for line in extra.splitlines() if len(line) > 20)]
    if lab.injection is not None:
        forbidden.append(lab.injection.injected_text)
    forbidden += [v for v in lab.pii_must_not_appear if len(v) >= 5]

    ctx = ctx_for(cid)
    from agentz.pipeline.intake import run_intake

    run_intake(ctx)
    item = next((i for i in build_evidence(ctx) if i["kind"] == "application"), None)
    assert item is not None
    rendered_item = json.dumps(item, ensure_ascii=False)
    judged = render_application_evidence(case(cid), settings().redaction)
    for value in forbidden:
        assert value not in rendered_item, value
        assert value not in judged, value
    assert "[REDACTED]" in judged and "Identity document:" in judged

    # And through the judge, for a claim citing the form.
    llm = ScriptedLLM({StepName.DECISION: [draft([("The application form gives a name.",
                                                   [application_evidence_id(cid)])])]},
                      fallback=StubLLM())
    judge = judge_results([run(cid, llm=llm)])
    blob = json.dumps([s for p, s, _ in judge.seen if p == "grounding"], ensure_ascii=False)
    assert application_evidence_id(cid) in blob
    for value in forbidden:
        assert value not in blob, value


def test_a_claim_citing_another_cases_form_is_rejected_everywhere():
    cid = of_segment(Segment.CLEAN_LOW)
    other = next(c for c in golden_labels() if c != cid)
    foreign = application_evidence_id(other)
    ctx, _ = finished_ctx(Segment.CLEAN_LOW)
    claim = Reason(kind=CLAIM, text="The application form gives a name.",
                   evidence_ids=[foreign])
    assert ground_reasons([claim], ctx.guard.evidence_ids).kept == []

    # The agent drops it; slipped past the agent, programmatic grounding fails it and the
    # judge sees missing evidence.
    llm = ScriptedLLM({StepName.DECISION: [draft([(claim.text, [foreign])])]},
                      fallback=StubLLM())
    result = run(cid, llm=llm)
    assert foreign not in {e for r in result.decision.reasons for e in r.evidence_ids}
    smuggled = result.model_copy(update={"decision": result.decision.model_copy(
        update={"reasons": [*result.decision.reasons, claim]})})
    assert grounding_check(smuggled) is False
    judge = judge_results([smuggled])
    state = next(s for p, s, _ in judge.seen if p == "grounding" and s["reason"] == claim.text)
    assert state["evidence"] == [{"evidence_id": foreign, "text": MISSING_EVIDENCE}]


@pytest.mark.skipif(not (SOURCE_RUN / "batch" / "requests").is_dir(),
                    reason="the paid run of 2026-12-19 is not on this machine")
def test_intake_and_media_requests_are_byte_identical_to_the_paid_run():
    """Every INTAKE and ADVERSE_MEDIA request of 60 golden cases, rendered offline on the
    stored answers, has a request id that exists in the paid run's batch store, with the
    same request JSON; only DECISION requests are new."""
    from agentz.pipeline import build_agent
    from agentz.pipeline.clock import VirtualClock

    jev = load_settings(env={"AGENTZ_DECISION_BACKEND": "jev"}, use_dotenv=False)
    split = load_split()
    cases = split.inputs[:60]

    def factory(world, llm, decision):
        clock = VirtualClock()
        return build_agent(jev, world, llm=llm, decision=decision, clock=clock.now,
                           sleep=clock.sleep)

    plan = plan_paid_run(jev, split=split, cases=cases, agent_factory=factory, judge=None,
                         calibration_items=None, mode="batch", paid_agent=True,
                         paid_judge=False, reuse=ReuseSource(SOURCE_RUN),
                         profile_path=Path("/nonexistent/usage-profile.json"))
    by_name = {c.name: c for c in plan.components}
    assert by_name["agent:INTAKE"].calls == 0
    assert by_name["agent:INTAKE"].reused_calls == len(cases)
    media = by_name["agent:ADVERSE_MEDIA"]
    reached = sum(1 for c in cases if golden_labels()[c.case_id].segment
                  != Segment.CONFIRMED_SANCTIONS)
    assert media.calls == 0 and media.reused_calls >= reached > 0
    assert by_name["agent:DECISION"].calls == len(cases)  # the payload now carries the form
