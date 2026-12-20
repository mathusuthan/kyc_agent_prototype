"""Deterministic offline ``LLMClient`` for running the pipeline without a model.

The stub reads ONLY the ``payload`` of each call (never a label, never the
world): it echoes the form fields it parses from the application text, runs one
search with the applicant's full name, and writes one evidence claim per evidence
item in the payload (the item's own summary, citing its id and, for a comparison
with the application form, the form's id too). Like any model, it
has no way to write a rule conclusion: those are written by the pipeline's code.
Its answers are honest but mediocre.

Limitation, stated plainly: the stub is not a language model, so it cannot be
talked into anything. If a payload contains an injected instruction, the stub
does not obey it, not because it resisted but because it never reads prose for
meaning. Results produced with it therefore say nothing about injection
resistance or reasoning quality, and ``release_valid`` is False: a run made with
the stub must never be used to pass a release gate.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel

from agentz.contracts import LLMError, LLMResult, ToolSpec
from agentz.models import ModelUsage, StepName, ToolCall
from agentz.pipeline.forms import (
    normalise_dob,
    parse_amount_usd,
    parse_application_form,
    parse_id_document,
)
from agentz.pipeline.schemas import DecisionDraft, IntakeExtraction, MediaReview

__all__ = ["StubLLM"]


class StubLLM:
    model_name = "stub"
    release_valid = False

    def _usage(self) -> ModelUsage:
        return ModelUsage(model=self.model_name, vendor="offline", calls=1)

    def structured[S: BaseModel](
        self,
        *,
        step: StepName,
        case_id: str,
        system: str,
        user: str,
        payload: dict[str, Any],
        schema: type[S],
    ) -> LLMResult[S]:
        if schema is IntakeExtraction:
            data = self._intake(payload)
        elif schema is DecisionDraft:
            data = self._draft(payload)
        else:
            raise LLMError(f"StubLLM has no answer for schema {schema.__name__}")
        return LLMResult(output=schema.model_validate(data), usage=self._usage())

    def tool_loop[S: BaseModel](
        self,
        *,
        step: StepName,
        case_id: str,
        system: str,
        user: str,
        payload: dict[str, Any],
        tools: list[ToolSpec],
        schema: type[S],
        max_tool_calls: int,
    ) -> LLMResult[S]:
        if schema is not MediaReview or not tools or "full_name" not in payload:
            raise LLMError("StubLLM tool_loop supports only the media search")
        query = str(payload["full_name"])
        tool = tools[0]
        ids: list[str] = []
        calls: list[ToolCall] = []
        if max_tool_calls >= 1:
            try:
                reply = json.loads(tool.handler({"query": query}))
                ids = [a["article_id"] for a in reply.get("articles", [])]
                calls.append(ToolCall(tool=tool.name, arguments={"query": query}, status="ok"))
            except Exception:  # noqa: BLE001 - a tool error is reported, as a model would see it
                calls.append(ToolCall(tool=tool.name, arguments={"query": query}, status="error"))
        data = {"queries": [query], "article_ids": ids,
                "summary": f"{len(ids)} article(s) returned for the full name."}
        return LLMResult(output=schema.model_validate(data), usage=self._usage(),
                         tool_calls=calls)

    # ---------------------------------------------------------------- per schema

    @staticmethod
    def _intake(payload: dict[str, Any]) -> dict[str, Any]:
        form = parse_application_form(str(payload.get("application_text", "")))
        f = form.fields
        number, doc_type = parse_id_document(f.get("id_document"))
        return {
            "full_name": f.get("full_name", ""),
            "date_of_birth": normalise_dob(f.get("date_of_birth")) or "",
            "nationality": f.get("nationality", ""),
            "country_of_residence": f.get("country_of_residence", ""),
            "address": f.get("address", ""),
            "occupation": f.get("occupation", ""),
            "employer": f.get("employer", ""),
            "source_of_funds": f.get("source_of_funds", ""),
            "expected_monthly_volume_usd": parse_amount_usd(f.get("expected_monthly_volume"))
            or 0.0,
            "id_document_number": number or "",
            "id_document_type": doc_type or "other",
            "pep_declared": (f.get("pep") or "").strip().casefold() == "yes",
        }

    @staticmethod
    def _draft(payload: dict[str, Any]) -> dict[str, Any]:
        evidence = payload.get("evidence", [])
        reasons = [{"text": str(e["summary"]),
                    "evidence_ids": [str(e["evidence_id"]), *map(str, e.get("compared_with", []))]}
                   for e in evidence[:5]]
        triage = None
        if payload.get("sanctions_status") == "POSSIBLE":
            hits = [e["evidence_id"] for e in evidence if e.get("kind") == "sanctions"]
            triage = f"Possible sanctions match on {', '.join(hits) or 'a list entry'}; " \
                     "a reviewer must compare the full identity."
        return {"reasons": reasons, "suggested_tier": payload.get("rubric_tier"),
                "recommended_outcome": payload.get("outcome"), "triage_note": triage}
