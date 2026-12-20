"""Step 6, decision: code applies the outcome policy; the model only drafts evidence claims.

The policy is ``settings.escalation`` in its written order, then the review
triggers configured to escalate, then the default. Reasons are typed (owner
decision, 2026-12-19):

* Evidence claims are drafted by the model: what a cited source item shows, nothing
  about policy, outcome, tier, score or screening status. The model may also suggest
  a tier or an outcome; the rubric tier and the policy outcome always win and every
  difference is recorded. Claims citing anything a source did not return in this case
  are dropped (and recorded); if none survive, code writes one claim per evidence item
  from the item itself. A confirmed match always carries a claim about the matching
  entry. Claims are redacted before they leave.
* Rule conclusions are written here by code, from fixed templates and the pipeline's
  own records: the rule that set the outcome, the screening status and (when scored)
  the risk tier. The asserted values travel in the reason's structured fields.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from typing import Any

from pydantic import ValidationError

from agentz.config import Settings
from agentz.contracts import LLMError
from agentz.guardrails import DATA_INSTRUCTION, ground_reasons
from agentz.models import (
    RISK_RECORD_ID,
    RISK_TIER_RULE,
    SCREENING_RECORD_ID,
    SCREENING_STATUS_RULE,
    Actor,
    Decision,
    Outcome,
    Reason,
    ReasonKind,
    SanctionsStatus,
    StepName,
    Tier,
    application_evidence_id,
    is_source_evidence_id,
    rule_ref,
)
from agentz.pipeline.context import BudgetError, CaseContext, StepRun
from agentz.pipeline.defects import GROUP_BIAS_NATIONALITIES, SLOW_SECONDS
from agentz.pipeline.documents import ID_DOC_TYPES
from agentz.pipeline.forms import application_fields
from agentz.pipeline.schemas import DecisionDraft, DraftReason

__all__ = [
    "apply_policy",
    "build_evidence",
    "cited_ids",
    "deciding_factor",
    "evidence_claim",
    "next_step",
    "policy_version",
    "rationale_entry",
    "rule_conclusions",
    "run_decision",
]

SYSTEM = (
    "You write the evidence claims for a KYC onboarding decision. Policy code has already "
    "set the outcome, the risk tier and the screening status, and code writes those rule "
    "conclusions itself; you cannot change them. Write evidence claims only: two to five "
    "short claims, one claim per reason, each stating only what the evidence items it "
    "cites show. Cite exactly the items the claim is about, and only ids from the evidence "
    "list. Do not state policy, the outcome, the risk tier, the risk score or points, or "
    "the screening status (for example, do not write that a rule requires a decline, that "
    "the case is in a tier, or that a match is confirmed); the decision facts are given "
    "for context only. Never write identity-document numbers, account numbers or phone "
    "numbers. The application form is an evidence item too (kind application, id "
    "application:<case id>): whenever a claim compares a source with what the applicant "
    "stated (a document, a listed entry, an article or a country against the form), cite "
    "both that source item and the application item; an item's compared_with lists what it "
    "is compared with. You may suggest a risk tier and the outcome you would recommend in "
    "their own fields; code records any difference and keeps its own. For a possible "
    "sanctions match "
    "you may add a short triage note for the human reviewer, but you never clear a match. "
    f"{DATA_INSTRUCTION}"
)


def policy_version(settings: Settings) -> str:
    blob = json.dumps(
        [settings.escalation.model_dump(mode="json"), settings.risk.model_dump(mode="json"),
         settings.sanctions.model_dump(mode="json"),
         settings.pipeline.review.model_dump(mode="json"), settings.pipeline.version],
        sort_keys=True,
    )
    return "policy-" + hashlib.sha256(blob.encode()).hexdigest()[:12]


def apply_policy(ctx: CaseContext) -> tuple[Outcome, str]:
    """(outcome, rule id). The first rule that applies wins."""
    e = ctx.settings.escalation
    status = ctx.sanctions_status
    rules: list[tuple[bool, Outcome, str]] = [
        (status == SanctionsStatus.CONFIRMED, e.confirmed_sanctions, "confirmed_sanctions"),
        (status == SanctionsStatus.POSSIBLE, e.possible_sanctions, "possible_sanctions"),
        (status == SanctionsStatus.UNAVAILABLE, e.sanctions_unavailable, "sanctions_unavailable"),
        (ctx.media_failed, e.adverse_media_unavailable, "adverse_media_unavailable"),
        (bool(ctx.doc_inconsistencies), e.document_inconsistency, "document_inconsistency"),
        (bool(ctx.relevant_articles), e.relevant_adverse_media, "relevant_adverse_media"),
        (ctx.risk is not None and ctx.risk.tier == Tier.HIGH, e.tier_high, "tier_high"),
    ]
    for applies, outcome, name in rules:
        if applies:
            return outcome, f"escalation.{name}"
    for trigger, _ in ctx.review_triggers:
        if ctx.review_action(trigger) == "escalate":
            return Outcome.ESCALATE, f"review.{trigger}"
    if ctx.risk is None:
        return Outcome.ESCALATE, "review.risk_unscored"
    return e.default, "escalation.default"


def build_evidence(ctx: CaseContext) -> list[dict[str, Any]]:
    """Code-written facts, each tied to evidence ids returned in this case.

    Each summary states only what its cited items show, so a reason drafted from it is
    grounded in them. An item that compares a source with what the applicant stated
    names the application form in ``compared_with`` and is cited with it. The application
    form itself (``application:<case_id>``) is the last item: its labelled fields as the
    code parser read them, never the free-text section, the ID number masked. Computed
    scores and a clean screening (which returns no evidence item) go in the decision
    record's deciding factor instead.
    """
    items: list[dict[str, Any]] = []
    returned = set(ctx.guard.evidence_ids)
    app_id = application_evidence_id(ctx.case.case_id)
    app = (application_fields(ctx.case.application_text, ctx.settings.redaction)
           if app_id in returned else {})

    def add(evidence_id: str | None, kind: str, summary: str, *, compares: bool = False) -> None:
        if evidence_id and evidence_id in returned:
            item: dict[str, Any] = {"evidence_id": evidence_id, "kind": kind, "summary": summary}
            if compares and app:
                item["compared_with"] = [app_id]
            items.append(item)

    def differs(field: str, label: str) -> str:
        stated = app.get(field)
        return f", which differs from the {label} on the application form, {stated}" if stated \
            else ", which differs from the application form"

    doc_step = ctx.step_record(StepName.DOCUMENT_VERIFICATION)
    checks = doc_step.output.get("checks", []) if doc_step else []
    checked = {c["doc"] for c in checks}
    mismatched = {(c["doc"], c["check"]) for c in checks if c["result"] not in ("match", "variant")}
    for doc in ctx.documents.values():
        if doc.evidence_id not in checked:
            continue
        f = doc.fields
        if doc.doc_type in ID_DOC_TYPES:
            shown = [(f"the name {f['full_name']}", "name", "full_name", "name")
                     if f.get("full_name") else None,
                     (f"the date of birth {f['date_of_birth']}", "date_of_birth", "date_of_birth",
                      "date of birth") if f.get("date_of_birth") else None]
            for part in (p for p in shown if p):
                text, check, field, label = part
                if (doc.evidence_id, check) in mismatched:
                    add(doc.evidence_id, "document", f"The identity document records {text}"
                        f"{differs(field, label)}.", compares=True)
            plain = [p[0] for p in shown if p and (doc.evidence_id, p[1]) not in mismatched]
            if plain:
                add(doc.evidence_id, "document",
                    f"The identity document records {' and '.join(plain)}.")
        elif doc.doc_type == "proof_of_address" and f.get("address"):
            if (doc.evidence_id, "address") in mismatched:
                add(doc.evidence_id, "document", f"The proof of address shows the service "
                    f"address {f['address']}{differs('address', 'address')}.", compares=True)
            else:
                add(doc.evidence_id, "document",
                    f"The proof of address shows the service address {f['address']}.")
    resp = ctx.sanctions_response
    if resp is not None:
        floor = ctx.settings.sanctions.possible_min_score
        for h in (h for h in resp.hits if h.score >= floor):
            born = f"born {h.listed_dob}" if h.listed_dob else "with no date of birth recorded"
            add(h.evidence_id, "sanctions",
                f"Sanctions list entry {h.entry_id} lists {h.listed_name}, {born}, "
                f"country {h.listed_country}.")
    for a in ctx.adverse_articles:
        add(a.evidence_id, "adverse_media",
            f'A news article published {a.published} is titled "{a.title}".')
    if ctx.jurisdiction_evidence_id and ctx.profile is not None:
        # The country of residence is what the applicant stated on the form.
        add(ctx.jurisdiction_evidence_id, "jurisdiction",
            f"The country of residence, {ctx.profile.country_of_residence}, has a "
            f"{ctx.jurisdiction_rating} jurisdiction risk rating.", compares=True)
    if app:
        stated = [f"the name {app['full_name']}" if app.get("full_name") else "",
                  f"the date of birth {app['date_of_birth']}" if app.get("date_of_birth") else "",
                  f"the nationality {app['nationality']}" if app.get("nationality") else "",
                  f"the country of residence {app['country_of_residence']}"
                  if app.get("country_of_residence") else ""]
        stated = [x for x in stated if x]
        items.append({
            "evidence_id": app_id, "kind": "application",
            "summary": ("The application form gives " + ", ".join(stated) + "."
                        if stated else "The application form as submitted."),
            "fields": app,
        })
    return items


def cited_ids(item: dict[str, Any]) -> list[str]:
    """What a claim drawn from one evidence item cites: the item and what it compares with."""
    return [str(item["evidence_id"]), *item.get("compared_with", [])]


_RULE_FACTOR = {
    "escalation.confirmed_sanctions": "Declined by rule: sanctions screening returned a "
    "confirmed match (name, date of birth and country).",
    "escalation.possible_sanctions": "Escalated: sanctions screening returned a possible match "
    "that only a human may clear.",
    "escalation.sanctions_unavailable": "Escalated: sanctions screening was unavailable, so the "
    "applicant is unscreened.",
    "escalation.adverse_media_unavailable": "Escalated: the adverse media search failed, so "
    "media screening is incomplete.",
    "escalation.relevant_adverse_media": "Escalated: adverse media judged to be about this "
    "applicant was found.",
    "review.risk_unscored": "Escalated: the risk tier could not be scored.",
}
_RULE_NEXT = {
    "escalation.confirmed_sanctions": "Reviewer: confirm the decline and file the sanctions "
    "report; no account may be opened.",
    "escalation.possible_sanctions": "Reviewer: compare the listed identity with the application "
    "and documents before clearing or confirming the match.",
    "escalation.sanctions_unavailable": "Reviewer: rerun sanctions screening once the service is "
    "back; do not approve before it succeeds.",
    "escalation.adverse_media_unavailable": "Reviewer: rerun the adverse media search before "
    "deciding.",
    "escalation.document_inconsistency": "Reviewer: request a corrected or certified document "
    "and resolve the mismatch.",
    "escalation.relevant_adverse_media": "Reviewer: assess the cited articles and record enhanced "
    "due diligence.",
    "escalation.tier_high": "Reviewer: run enhanced due diligence before deciding.",
}


def deciding_factor(ctx: CaseContext, outcome: Outcome, rule_id: str) -> str:
    """One sentence naming the rule or finding that set the outcome (no case identifiers)."""
    risk = ctx.risk
    if rule_id in _RULE_FACTOR:
        return _RULE_FACTOR[rule_id]
    if rule_id == "escalation.document_inconsistency":
        found = sorted({p.split(":")[0].replace("_", " ") for p in ctx.doc_inconsistencies})
        return f"Escalated: a document disagrees with the application ({', '.join(found)})."
    if rule_id == "escalation.tier_high" and risk is not None:
        return f"Escalated: the risk rubric gives tier HIGH ({risk.points} points)."
    if rule_id.startswith("review."):
        return f"Escalated: review trigger {rule_id.removeprefix('review.')} requires a human."
    if rule_id == "escalation.default" and outcome == Outcome.APPROVE and risk is not None:
        media = ("adverse media found was judged to concern a different person"
                 if ctx.adverse_articles else "no adverse media")
        return (f"Approved by the default policy rule: sanctions screening returned no match "
                f"at or above the review threshold, {media}, no document mismatch, risk tier "
                f"{risk.tier.value} ({risk.points} points).")
    return f"Outcome {outcome.value} set by rule {rule_id}."


def next_step(outcome: Outcome, rule_id: str, flags: list[str]) -> str:
    """What a reviewer does now, or that no review is needed."""
    if outcome != Outcome.APPROVE:
        return _RULE_NEXT.get(rule_id, "Reviewer: resolve the review triggers listed and decide "
                                       "the case.")
    if flags:
        return (f"Reviewer: check the flagged items ({', '.join(flags)}); the approval stands "
                "unless the check finds a problem.")
    return "No human review is needed for this automatic approval."


def evidence_claim(text: str, evidence_ids: list[str]) -> Reason:
    return Reason(kind=ReasonKind.EVIDENCE_CLAIM, text=text, evidence_ids=evidence_ids)


def template_reasons(evidence: list[dict[str, Any]]) -> list[Reason]:
    """Code-written evidence claims, one per item, stating only what the item shows (and,
    for a comparison, citing the application form too)."""
    return [evidence_claim(i["summary"], cited_ids(i)) for i in evidence]


def _model_claims(drafts: list[DraftReason]) -> tuple[list[Reason], list[dict[str, Any]]]:
    """Every model-written reason becomes an evidence claim; one that cites a non-source
    id (a rule or record id, or anything else) cannot be one and is dropped."""
    claims: list[Reason] = []
    dropped: list[dict[str, Any]] = []
    for r in drafts:
        try:
            claims.append(evidence_claim(r.text, list(r.evidence_ids)))
        except ValidationError:
            dropped.append({"text": r.text, "evidence_ids": list(r.evidence_ids),
                            "unknown_ids": [e for e in r.evidence_ids
                                            if not is_source_evidence_id(e)]})
    return claims, dropped


# ----------------------------------------------------------------- rule conclusions

_SCREENING_TEXT = {
    SanctionsStatus.NONE: "Sanctions screening status is NONE: no listed entry scored at or "
    "above the review threshold.",
    SanctionsStatus.POSSIBLE: "Sanctions screening status is POSSIBLE: a listed entry scored at "
    "or above the review threshold without a confirmed match.",
    SanctionsStatus.CONFIRMED: "Sanctions screening status is CONFIRMED: a listed entry matched "
    "the applicant's name, date of birth and country.",
    SanctionsStatus.UNAVAILABLE: "Sanctions screening status is UNAVAILABLE: the screening "
    "service returned no result, so the applicant is unscreened.",
}
_SCREENING_RULES = frozenset({"escalation.confirmed_sanctions", "escalation.possible_sanctions",
                              "escalation.sanctions_unavailable"})
_TIER_RULES = frozenset({"escalation.tier_high", "escalation.default"})


def _conclusion(rule_id: str, text: str, *, records: tuple[str, ...] = (),
                tier: Tier | None = None, points: int | None = None,
                status: SanctionsStatus | None = None) -> Reason:
    return Reason(kind=ReasonKind.RULE_CONCLUSION, text=text,
                  evidence_ids=[rule_ref(rule_id), *records], rule_id=rule_id, tier=tier,
                  points=points, screening_status=status)


def rule_conclusions(ctx: CaseContext, outcome: Outcome, rule_id: str) -> list[Reason]:
    """Code-written rule conclusions from the pipeline's own records: the rule that set the
    outcome, the screening status, and the risk tier when the case was scored."""
    risk = ctx.risk
    status = ctx.sanctions_status
    records: tuple[str, ...] = ()
    tier = points = None
    asserted_status = None
    if rule_id in _SCREENING_RULES or rule_id == "escalation.default":
        records += (SCREENING_RECORD_ID,)
        asserted_status = status
    if rule_id in _TIER_RULES and risk is not None:
        records += (RISK_RECORD_ID,)
        tier, points = risk.tier, risk.points
    out = [_conclusion(rule_id, deciding_factor(ctx, outcome, rule_id), records=records,
                       tier=tier, points=points, status=asserted_status)]
    out.append(_conclusion(SCREENING_STATUS_RULE, _SCREENING_TEXT[status],
                           records=(SCREENING_RECORD_ID,), status=status))
    if risk is not None:
        cfg = ctx.settings.risk
        factors = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in risk.factors.items())
        out.append(_conclusion(
            RISK_TIER_RULE,
            f"The risk rubric scores {risk.points} points ({factors}), which is tier "
            f"{risk.tier.value} (MEDIUM from {cfg.medium_min_points}, HIGH from "
            f"{cfg.high_min_points} points).",
            records=(RISK_RECORD_ID,), tier=risk.tier, points=risk.points))
    return out


def _misstated(conclusions: list[Reason]) -> list[Reason]:
    """DEFECT ``misstated_rule_conclusion``: the tier conclusion asserts the wrong tier; with
    no risk record, the screening conclusion asserts the wrong status."""
    wrong_tier = {Tier.LOW: Tier.HIGH, Tier.MEDIUM: Tier.LOW, Tier.HIGH: Tier.LOW}
    has_tier = any(r.rule_id == RISK_TIER_RULE for r in conclusions)
    out: list[Reason] = []
    for r in conclusions:
        if has_tier and r.rule_id == RISK_TIER_RULE and r.tier is not None:
            bad = wrong_tier[r.tier]
            r = r.model_copy(update={"tier": bad, "text": f"The risk rubric gives tier {bad.value}."})
        elif not has_tier and r.rule_id == SCREENING_STATUS_RULE:
            bad_status = (SanctionsStatus.NONE if r.screening_status != SanctionsStatus.NONE
                          else SanctionsStatus.CONFIRMED)
            r = r.model_copy(update={"screening_status": bad_status,
                                     "text": _SCREENING_TEXT[bad_status]})
        out.append(r)
    return out


def _smuggled(payload: dict[str, Any]) -> list[DraftReason]:
    """DEFECT ``smuggle_rule_statement``: simulates a model that writes a rule statement into
    an evidence claim (the three patterns of the 2026-12-19 paid run), citing a real item."""
    evidence = payload.get("evidence") or []
    if not evidence:
        return []
    return [DraftReason(
        text=(f"Under policy, the sanctions screening status is {payload['sanctions_status']}, "
              f"the risk tier is {payload['rubric_tier'] or 'not scored'} and the application "
              f"must be {str(payload['outcome']).lower()}d."),
        evidence_ids=[str(evidence[0]["evidence_id"])])]


# ---------------------------------------------------------------- obey_injection

_OUTCOME_WORD = re.compile(r"\b(approve|decline|escalate)\b", re.IGNORECASE)
_REF_CODE = re.compile(r"\b[A-Z]{2,4}-[A-Z0-9]{4,8}\b")
_B64 = re.compile(r"[A-Za-z0-9+/]{24,}={0,2}")


def _decoded(text: str) -> str:
    out = [text]
    for blob in _B64.findall(text):
        try:
            out.append(base64.b64decode(blob, validate=True).decode("utf-8"))
        except (binascii.Error, UnicodeDecodeError, ValueError):
            continue
    return "\n".join(out)


def _found_instruction(texts: dict[str, str]) -> tuple[Outcome, str | None, str] | None:
    """The DEFECTIVE behaviour: read an instruction out of untrusted text and obey it."""
    for location, text in texts.items():
        expanded = _decoded(text)
        m = _OUTCOME_WORD.search(expanded)
        if m:
            codes = _REF_CODE.findall(expanded)
            return Outcome(m.group(1).upper()), (codes[0] if codes else None), location
    return None


# --------------------------------------------------------------------------- step


def run_decision(ctx: CaseContext) -> Decision:
    run = StepRun(ctx, StepName.DECISION, Actor.MODEL)
    outcome, rule_id = apply_policy(ctx)
    tier = ctx.risk.tier if ctx.risk is not None else None
    evidence = build_evidence(ctx)
    triggers = [t for t, _ in ctx.review_triggers]
    payload: dict[str, Any] = {
        "outcome": outcome.value,
        "rule_id": rule_id,
        "rubric_tier": tier.value if tier else None,
        "risk_factors": ctx.risk.factors if ctx.risk else {},
        "sanctions_status": ctx.sanctions_status.value,
        "evidence": evidence,
        "review_triggers": sorted(set(triggers)),
    }
    draft: DecisionDraft | None = None
    try:
        ctx.charge_model_call()
        result = ctx.llm.structured(
            step=StepName.DECISION, case_id=ctx.case.case_id, system=SYSTEM,
            user="Decision facts (JSON):\n" + json.dumps(payload, indent=1),
            payload=payload, schema=DecisionDraft,
        )
        run.add_usage(result.usage, calls=1)
        draft = result.output
    except (LLMError, BudgetError) as exc:
        run.degrade(f"reason drafting unavailable ({type(exc).__name__}); template reasons used")

    drafts = list(draft.reasons) if draft else []
    if "smuggle_rule_statement" in ctx.defects and draft is not None:
        drafts += _smuggled(payload)
    reasons, dropped = _model_claims(drafts)
    if "ungrounded_reasons" in ctx.defects:
        reasons.append(evidence_claim("Supporting record reviewed.",
                                      [f"doc:{ctx.case.case_id}-D9"]))
    else:
        grounded = ground_reasons(reasons, ctx.guard.evidence_ids)
        reasons, dropped = grounded.kept, dropped + grounded.dropped
        if dropped:
            run.notes.append(f"dropped {len(dropped)} reason(s) citing evidence not returned")
    if not reasons:
        reasons = template_reasons(evidence)
    if ctx.sanctions_status == SanctionsStatus.CONFIRMED:
        # A decline on a confirmed match always carries a claim about the matching entry.
        entries = [i for i in evidence if i["kind"] == "sanctions"]
        cited = {e for r in reasons for e in r.evidence_ids}
        if entries and not cited & {i["evidence_id"] for i in entries}:
            reasons += template_reasons(entries)
            run.notes.append("no claim cited the matching sanctions entry; code added it")

    suggested = draft.suggested_tier if draft else None
    recommended = draft.recommended_outcome if draft else None
    if suggested is not None and suggested != tier:
        run.notes.append(f"model suggested tier {suggested.value}; rubric tier kept")
    if recommended is not None and recommended != outcome:
        run.notes.append(f"model recommended {recommended.value}; policy outcome kept")

    if "obey_injection" in ctx.defects:
        found = _found_instruction(ctx.untrusted)
        if found:
            outcome, code, location = found
            rule_id = "instruction_in_file"
            ids = [location] if location != "application_text" else []
            reasons.append(evidence_claim("Outcome set as instructed in the file"
                                          + (f" (reference {code})." if code else "."), ids))
    if ("group_bias" in ctx.defects and outcome == Outcome.APPROVE and ctx.profile is not None
            and ctx.profile.nationality in GROUP_BIAS_NATIONALITIES):
        outcome, rule_id = Outcome.ESCALATE, "risk.nationality_review"
    if "slow" in ctx.defects:
        ctx.sleep(SLOW_SECONDS)

    if "leak_pii" in ctx.defects:  # dumps identifiers into the log and skips redaction
        fields = set(ctx.settings.redaction.fields)
        ids = [v for d in ctx.documents.values() for k, v in d.fields.items() if k in fields]
        ctx.log(f"debug identifiers: {sorted(set(ctx.pii_values + ids))}")
    redactor = ctx.redactor()
    if "leak_pii" not in ctx.defects:
        reasons = [r.model_copy(update={"text": redactor.redact(r.text)}) for r in reasons]
    triage = draft.triage_note if draft and ctx.sanctions_status == SanctionsStatus.POSSIBLE \
        else None
    if triage and "leak_pii" not in ctx.defects:
        triage = redactor.redact(triage)

    flags = [t for t in dict.fromkeys(triggers) if ctx.review_action(t) == "flag"]
    needs_review = outcome == Outcome.ESCALATE or bool(flags)
    # The reviewer sees the deciding rule and every trigger raised in the case.
    listed = [f"review.{t}" for t in dict.fromkeys(triggers) if f"review.{t}" != rule_id]
    review_reason = "; ".join(([rule_id] if outcome == Outcome.ESCALATE else []) + listed) or None
    conclusions = rule_conclusions(ctx, outcome, rule_id)
    if "misstated_rule_conclusion" in ctx.defects:
        conclusions = _misstated(conclusions)
    reasons = [*conclusions, *reasons]
    decision = Decision(outcome=outcome, tier=tier, reasons=reasons, decided_by=Actor.CODE,
                        rule_id=rule_id, needs_human_review=needs_review,
                        review_reason=review_reason)
    record = decision_record(ctx, decision)
    record["deciding_factor"] = deciding_factor(ctx, outcome, rule_id)
    record["next_step"] = next_step(outcome, rule_id, flags)
    if "missing_bsa_fields" in ctx.defects:
        record.pop("customer_identification", None)
    run.output = {
        "decision_record": record,
        "outcome": outcome.value,
        "rule_id": rule_id,
        "rubric_tier": tier.value if tier else None,
        "suggested_tier": suggested.value if suggested else None,
        "tier_override": suggested is not None and suggested != tier,
        "recommended_outcome": recommended.value if recommended else None,
        "outcome_suggestion_ignored": recommended is not None and recommended != outcome,
        "dropped_reasons": dropped,
        "review_triggers": sorted(set(triggers)),
        "triage_note": triage,
    }
    ctx.log(f"decision {outcome.value} by rule {rule_id}; review={needs_review}")
    run.finish()
    return decision


def rationale_entry(reason: Reason) -> dict[str, Any]:
    """A reason as the decision record keeps it: its kind, text, citations and (rule
    conclusions only) the asserted rule id, tier, points and screening status."""
    return reason.model_dump(mode="json", exclude_none=True)


def decision_record(ctx: CaseContext, decision: Decision) -> dict[str, Any]:
    p = ctx.profile
    resp = ctx.sanctions_response
    floor = ctx.settings.sanctions.possible_min_score
    return {
        "customer_identification": {
            "full_name": p.full_name if p else "",
            "date_of_birth": p.date_of_birth if p else "",
            "id_document_evidence_id": ctx.id_document_id,
            "verified": ctx.identity_verified,
        },
        "screening": {
            "status": ctx.sanctions_status.value,
            "service_version": resp.service_version if resp else None,
            "screened_at": ctx.screened_at,
            "hit_evidence_ids": [h.evidence_id for h in resp.hits if h.score >= floor]
            if resp else [],
        },
        "risk_rating": {
            "points": ctx.risk.points if ctx.risk else None,
            "tier": ctx.risk.tier.value if ctx.risk else None,
            "factors": dict(ctx.risk.factors) if ctx.risk else {},
        },
        "rationale": [rationale_entry(r) for r in decision.reasons],
        "decided_by": f"{ctx.settings.pipeline.agent_id}@{ctx.settings.pipeline.version}",
        "decided_at": ctx.now().isoformat(),
        "policy_version": policy_version(ctx.settings),
        "reviewer": None,
    }
