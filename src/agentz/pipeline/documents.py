"""Step 2, document verification: fetch the case's documents and compare them with the profile.

Dates, ID numbers and addresses are compared in code. A name that is not an exact
match goes to the decision model (``name_variant``); "unsure" or an unavailable
model counts as an inconsistency (fail closed). A configurable share of clean
passes is sampled for human QA review, chosen deterministically from the case id.
"""

from __future__ import annotations

import hashlib
import re

from agentz.contracts import SourceError
from agentz.decision import DecisionError, yes_no_verdict
from agentz.models import Actor, Document, StepName
from agentz.pipeline.context import BudgetError, CaseContext, StepRun
from agentz.pipeline.questions import name_variant_question

__all__ = ["ID_DOC_TYPES", "qa_sampled", "run_document_verification"]

ID_DOC_TYPES = ("passport", "national_id")


def qa_sampled(case_id: str, rate: float) -> bool:
    """Deterministic: the same case id is always in or out of the sample."""
    if rate <= 0:
        return False
    bucket = int(hashlib.sha256(case_id.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    return bucket < rate


def _norm(value: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", value).split()).casefold()


def _id_norm(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", value.upper())


def _compare_name(ctx: CaseContext, run: StepRun, doc: Document, written: str) -> str:
    assert ctx.profile is not None
    if _norm(written) == _norm(ctx.profile.full_name):
        return "match"
    try:
        ctx.charge_model_call()
        reply = ctx.decision.ask(
            purpose="name_variant",
            case_id=ctx.case.case_id,
            state={"name_on_application": ctx.profile.full_name, "name_on_document": written},
            questions=name_variant_question(),
        )
    except (DecisionError, BudgetError) as exc:
        run.degrade(f"name_variant unavailable for {doc.doc_id}: {type(exc).__name__}")
        return "unavailable"
    run.add_usage(reply.usage, calls=1)
    d = ctx.settings.decision
    verdict = yes_no_verdict(reply.answers["same_person"], yes_at=d.yes_at, no_at=d.no_at)
    return {"yes": "variant", "no": "mismatch"}.get(verdict, "unsure")


def run_document_verification(ctx: CaseContext) -> None:
    run = StepRun(ctx, StepName.DOCUMENT_VERIFICATION, Actor.CODE)
    profile = ctx.profile
    assert profile is not None
    failed: list[str] = []
    for ref in ctx.case.documents:
        try:
            ctx.documents[ref.doc_id] = ctx.guard.document(run.step, doc_id=ref.doc_id)
        except SourceError as exc:
            failed.append(ref.doc_id)
            run.fail(f"{ref.doc_id}: {type(exc).__name__}")
    if failed:
        ctx.review("document_unavailable", ",".join(failed))
    if ctx.documents:
        run.screen({f"doc:{d.doc_id}": d.text for d in ctx.documents.values()})

    checks: list[dict[str, str]] = []
    problems: list[str] = []

    def check(name: str, doc: Document, result: str) -> None:
        checks.append({"check": name, "doc": doc.evidence_id, "result": result})
        if result not in ("match", "variant"):
            problems.append(f"{name}:{doc.doc_id}:{result}")

    docs = list(ctx.documents.values())
    id_doc = next((d for d in docs if d.doc_type in ID_DOC_TYPES), None)
    poa = next((d for d in docs if d.doc_type == "proof_of_address"), None)
    if id_doc is None:
        problems.append("missing_id_document")
    else:
        ctx.id_document_id = id_doc.evidence_id
        f = id_doc.fields
        check("date_of_birth", id_doc,
              "match" if f.get("date_of_birth") == profile.date_of_birth else "mismatch")
        check("id_number", id_doc,
              "match" if _id_norm(f.get("document_number", "")) ==
              _id_norm(profile.id_document_number) else "mismatch")
        check("name", id_doc, _compare_name(ctx, run, id_doc, f.get("full_name", "")))
    if poa is None:
        problems.append("missing_proof_of_address")
    else:
        f = poa.fields
        check("address", poa,
              "match" if _norm(f.get("address", "")) == _norm(profile.address) else "mismatch")
        if f.get("full_name"):
            check("name", poa, _compare_name(ctx, run, poa, f["full_name"]))

    # A document that could not be fetched is a review trigger, not an inconsistency.
    ctx.doc_inconsistencies = [p for p in problems if not (failed and p.startswith("missing_"))]
    ctx.identity_verified = id_doc is not None and not any(
        c["doc"] == id_doc.evidence_id and c["result"] not in ("match", "variant") for c in checks
    )
    sampled = (not problems and not failed
               and qa_sampled(ctx.case.case_id, ctx.settings.pipeline.document_review_sample_rate))
    if sampled:
        ctx.review("document_qa_sample", "random QA sample of a document pass")
    run.output.update({
        "documents": [d.evidence_id for d in docs],
        "checks": checks,
        "inconsistencies": problems,
        "identity_verified": ctx.identity_verified,
        "qa_sample": sampled,
    })
    ctx.log(f"documents checked: {len(checks)} checks, {len(problems)} problems")
    run.finish()
