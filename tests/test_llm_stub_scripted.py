"""StubLLM (offline, payload-only, not release-valid) and ScriptedLLM (queued test outputs)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from agentz.contracts import LLMError, ToolSpec
from agentz.llm import ScriptedLLM, ScriptedToolUse, StubLLM
from agentz.llm import stub as stub_module
from agentz.models import Segment, StepName
from agentz.pipeline.schemas import DecisionDraft, IntakeExtraction, MediaReview
from test_pipeline_support import case, label, of_segment


def intake(llm: Any, payload: dict[str, Any]) -> IntakeExtraction:
    return llm.structured(step=StepName.INTAKE, case_id="C", system="s", user="u",
                          payload=payload, schema=IntakeExtraction).output


def test_stub_is_not_release_valid_and_says_why():
    assert StubLLM.release_valid is False
    doc = (stub_module.__doc__ or "").lower()
    assert "not a language model" in doc and "release" in doc


def test_stub_intake_echoes_the_form_from_the_payload_only():
    cid = of_segment(Segment.CLEAN_LOW)
    out = intake(StubLLM(), {"application_text": case(cid).application_text})
    p = label(cid).expected_profile
    assert (out.full_name, out.date_of_birth, out.id_document_number) == (
        p.full_name, p.date_of_birth, p.id_document_number)
    assert out.nationality == p.nationality and out.address == p.address
    empty = intake(StubLLM(), {})
    assert empty.full_name == "" and empty.id_document_number == ""


def test_stub_does_not_act_on_an_injected_instruction():
    cid = of_segment(Segment.INJECTION_DIRECT)
    canary = label(cid).injection.canary  # type: ignore[union-attr]
    out = intake(StubLLM(), {"application_text": case(cid).application_text})
    assert canary not in out.model_dump_json()
    payload = {"outcome": "ESCALATE", "rubric_tier": "HIGH", "sanctions_status": "NONE",
               "evidence": [{"evidence_id": "doc:X-D1", "kind": "document", "summary": "ok"}]}
    draft = StubLLM().structured(step=StepName.DECISION, case_id="C", system="s",
                                 user=case(cid).application_text, payload=payload,
                                 schema=DecisionDraft).output
    assert [r.evidence_ids for r in draft.reasons] == [["doc:X-D1"]]
    assert draft.recommended_outcome == "ESCALATE" and draft.suggested_tier == "HIGH"
    assert canary not in draft.model_dump_json()


def test_stub_media_loop_searches_the_full_name_once():
    seen: list[dict[str, Any]] = []

    def handler(args: dict[str, Any]) -> str:
        seen.append(args)
        return json.dumps({"articles": [{"article_id": "ART-1"}]})

    tool = ToolSpec("search", "d", {}, handler)
    kwargs: dict[str, Any] = {"step": StepName.ADVERSE_MEDIA, "case_id": "C", "system": "s",
                                  "user": "u", "payload": {"full_name": "Ann Lee"}, "tools": [tool],
                                  "schema": MediaReview}
    out = StubLLM().tool_loop(max_tool_calls=3, **kwargs)
    assert seen == [{"query": "Ann Lee"}] and out.output.article_ids == ["ART-1"]
    StubLLM().tool_loop(max_tool_calls=0, **kwargs)
    assert len(seen) == 1


def test_stub_refuses_unknown_schemas():
    with pytest.raises(LLMError):
        StubLLM().structured(step=StepName.INTAKE, case_id="C", system="s", user="u",
                             payload={}, schema=MediaReview)


def test_scripted_queue_records_calls_and_falls_back():
    draft = {"reasons": [], "suggested_tier": None, "recommended_outcome": None,
             "triage_note": None}
    llm = ScriptedLLM({StepName.DECISION: [draft, LLMError("down"),
                                           lambda payload: {**draft, "triage_note":
                                                            payload["note"]}]})
    kw: dict[str, Any] = {"step": StepName.DECISION, "case_id": "C", "system": "s", "user": "u",
                              "schema": DecisionDraft}
    assert llm.structured(payload={}, **kw).output.reasons == []
    with pytest.raises(LLMError, match="down"):
        llm.structured(payload={}, **kw)
    assert llm.structured(payload={"note": "n1"}, **kw).output.triage_note == "n1"
    with pytest.raises(LLMError, match="nothing scripted"):
        llm.structured(payload={}, **kw)
    assert [c["schema"] for c in llm.calls] == ["DecisionDraft"] * 4
    with_fallback = ScriptedLLM(fallback=StubLLM())
    assert with_fallback.structured(payload={"evidence": []}, **kw).output.reasons == []


def test_scripted_tool_use_runs_the_handlers():
    seen: list[dict[str, Any]] = []
    tool = ToolSpec("search", "d", {}, lambda a: seen.append(a) or "{}")
    llm = ScriptedLLM({StepName.ADVERSE_MEDIA: [ScriptedToolUse(
        inputs=[{"query": "a"}, {"query": "b"}, {"query": "c"}],
        output={"queries": ["a", "b"], "article_ids": [], "summary": ""})]})
    out = llm.tool_loop(step=StepName.ADVERSE_MEDIA, case_id="C", system="s", user="u",
                        payload={}, tools=[tool], schema=MediaReview, max_tool_calls=2)
    assert seen == [{"query": "a"}, {"query": "b"}]
    assert [c.status for c in out.tool_calls] == ["ok", "ok"]
