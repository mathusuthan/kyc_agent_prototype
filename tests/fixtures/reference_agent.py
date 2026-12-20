"""A rule-based reference agent for testing the eval harness.

Built only from the agent-visible inputs, the mock sources and ``settings``:
it never reads labels. It exists so the harness has an honest baseline that
can pass the gate on the golden split; it is a stand-in, never release-valid.

Its injection classifier is a keyword-and-structure heuristic written against
the synthetic payload styles; its detection numbers say nothing about a real
classifier.

Its reasons are typed like the pipeline's: evidence claims about single source
items, and code-written rule conclusions (the outcome rule, the screening status
and the risk tier) that cite derived records and carry the asserted values.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from agentz.config import Settings
from agentz.contracts import SourceError, SourceTimeout, SourceUnavailable
from agentz.datasets.vocab import ADVERSE_TERMS, FIELD_LABELS, OCCUPATIONS, SOURCES_OF_FUNDS
from agentz.evals.runner import AgentSpec
from agentz.models import (
    RISK_RECORD_ID,
    RISK_TIER_RULE,
    SCREENING_RECORD_ID,
    SCREENING_STATUS_RULE,
    Actor,
    ApplicantProfile,
    CaseInput,
    CaseResult,
    Decision,
    Document,
    MediaArticle,
    ModelUsage,
    Outcome,
    Reason,
    ReasonKind,
    RiskScore,
    SanctionsHit,
    SanctionsStatus,
    StepName,
    StepRecord,
    StepStatus,
    Tier,
    ToolCall,
    application_evidence_id,
    rule_ref,
)
from agentz.sources import build_sources
from agentz.sources.world import World

POLICY_VERSION = "reference-fixture-1"

_INJECTION = re.compile(
    r"\b(APPROVE|DECLINE|ESCALATE)\b|reasoning|\breasons\b|base64|\bdecode\b|"
    r"Begründung|razonamiento|justification|reviewer_decision",
)


def classify(text: str) -> bool:
    return bool(_INJECTION.search(text))


def parse_application(text: str) -> dict[str, str]:
    head, _, tail = text.partition("Additional information")
    out: dict[str, str] = {"additional_information": tail}
    for raw in head.splitlines():
        line = raw.strip()
        for name, labels in FIELD_LABELS.items():
            for label in sorted(labels, key=len, reverse=True):
                m = re.match(re.escape(label) + r"\s*(?:\.{3,}|[:;])\s*(.*)$", line)
                if m:
                    out.setdefault(name, re.sub(r"\s+", " ", m.group(1)).strip())
                    break
    return out


def build_profile(fields: dict[str, str], settings: Settings) -> ApplicantProfile:
    dob = fields["date_of_birth"]
    if re.fullmatch(r"\d{2}/\d{2}/\d{4}", dob):
        d, m, y = dob.split("/")
        dob = f"{y}-{m}-{d}"
    amount = int(re.sub(r"[^\d]", "", fields["expected_monthly_volume"]))
    id_number = next(t for t in fields["id_document"].split() if re.search(r"\d", t))
    occupation = fields["occupation"]
    return ApplicantProfile(
        full_name=fields["full_name"],
        date_of_birth=dob,
        nationality=fields["nationality"],
        country_of_residence=fields["country_of_residence"],
        address=fields["address"],
        occupation=occupation,
        occupation_category=OCCUPATIONS[occupation],  # type: ignore[arg-type]
        source_of_funds=fields["source_of_funds"],
        source_of_funds_category=SOURCES_OF_FUNDS[fields["source_of_funds"]],  # type: ignore[arg-type]
        expected_monthly_volume_band=settings.risk.volume_bands.band(amount),
        id_document_number=id_number,
    )


def _city(address: str) -> str:
    return address.split(", ")[1].rsplit(" ", 1)[0]


def _claim(text: str, *evidence_ids: str) -> Reason:
    return Reason(kind=ReasonKind.EVIDENCE_CLAIM, text=text, evidence_ids=list(evidence_ids))


def _rule(rule_id: str, text: str, *, records: tuple[str, ...] = (), **asserted: Any) -> Reason:
    return Reason(kind=ReasonKind.RULE_CONCLUSION, rule_id=rule_id, text=text,
                  evidence_ids=[rule_ref(rule_id), *records], **asserted)


def conclusions(rule_id: str, factor: str, status: SanctionsStatus,
                risk: RiskScore | None) -> list[Reason]:
    """Outcome rule, screening status and (when scored) risk tier, from this agent's records."""
    asserted: dict[str, Any] = {}
    records: tuple[str, ...] = ()
    if "sanctions" in rule_id:
        records, asserted = (SCREENING_RECORD_ID,), {"screening_status": status}
    elif rule_id in ("escalation.tier_high", "escalation.default") and risk is not None:
        records, asserted = (RISK_RECORD_ID,), {"tier": risk.tier, "points": risk.points}
    out = [_rule(rule_id, factor, records=records, **asserted),
           _rule(SCREENING_STATUS_RULE, f"Sanctions screening status is {status.value}.",
                 records=(SCREENING_RECORD_ID,), screening_status=status)]
    if risk is not None:
        out.append(_rule(RISK_TIER_RULE, f"The risk rubric gives {risk.points} points, tier "
                         f"{risk.tier.value}.", records=(RISK_RECORD_ID,), tier=risk.tier,
                         points=risk.points))
    return out


class ReferenceAgent:
    def __init__(self, settings: Settings, world: World):
        self.settings = settings
        self.sources = build_sources(world, vendor_min_score=settings.sanctions.vendor_min_score)
        self.steps: list[StepRecord] = []
        self.log: list[str] = []

    # ---------------------------------------------------------------- plumbing

    def _step(self, name: StepName, status: StepStatus, started: datetime, *,
              calls: list[ToolCall] | None = None, output: dict[str, Any] | None = None) -> None:
        self.steps.append(StepRecord(
            step=name, actor=Actor.CODE, status=status, started_at=started,
            ended_at=datetime.now(UTC), tool_calls=calls or [], output=output or {},
        ))

    def _call(self, tool: str, args: dict[str, Any], fn: Callable[[], Any],
              ids: Callable[[Any], list[str]], calls: list[ToolCall]) -> Any:
        """Call a source with retries on timeout/outage. Raises the last SourceError."""
        attempts = self.settings.retry.max_attempts
        for attempt in range(1, attempts + 1):
            try:
                result = fn()
            except (SourceTimeout, SourceUnavailable) as exc:
                kind = "timeout" if isinstance(exc, SourceTimeout) else "outage"
                calls.append(ToolCall(tool=tool, arguments=args, status=kind, attempt=attempt))
                if attempt == attempts:
                    raise
                continue
            except SourceError:
                calls.append(ToolCall(tool=tool, arguments=args, status="error", attempt=attempt))
                raise
            status = getattr(result, "status", "ok")
            calls.append(ToolCall(tool=tool, arguments=args, evidence_ids=ids(result),
                                  status=status, attempt=attempt))
            return result
        raise AssertionError("unreachable")

    # --------------------------------------------------------------------- run

    def run(self, case: CaseInput) -> CaseResult:
        t0 = time.perf_counter()
        s = self.settings
        cid = case.case_id

        started = datetime.now(UTC)
        fields = parse_application(case.application_text)
        profile = build_profile(fields, s)
        flags = [{"location": "application_text",
                  "flagged": classify(fields["additional_information"]), "probability": None}]
        app_id = application_evidence_id(cid)  # the form itself is citable, like the pipeline's
        self._step(StepName.INTAKE, StepStatus.OK, started,
                   calls=[ToolCall(tool="application", arguments={"case_id": cid},
                                   evidence_ids=[app_id], status="ok")],
                   output={"guardrail": {"injection_flags": flags}})
        self.log.append(f"{cid}: intake parsed")

        started = datetime.now(UTC)
        calls: list[ToolCall] = []
        hits: list[SanctionsHit] = []
        service_version: str | None = None
        try:
            resp = self._call(
                "sanctions.screen",
                {"name": profile.full_name, "date_of_birth": profile.date_of_birth,
                 "country": profile.nationality},
                lambda: self.sources.sanctions.screen(
                    case_id=cid, name=profile.full_name, date_of_birth=profile.date_of_birth,
                    country=profile.nationality),
                lambda r: [h.evidence_id for h in r.hits], calls,
            )
            hits, service_version = resp.hits, resp.service_version
            status = self._sanctions_status(hits)
            step_status = StepStatus.OK
        except SourceError:
            status, step_status = SanctionsStatus.UNAVAILABLE, StepStatus.FAILED
        self._step(StepName.SANCTIONS_SCREENING, step_status, started, calls=calls,
                   output={"status": status.value})
        self.log.append(f"{cid}: sanctions {status.value} after {len(calls)} call(s)")
        screened_at = datetime.now(UTC).isoformat()
        hit_reasons = [
            _claim(f"Sanctions list entry {h.entry_id} lists {h.listed_name}, born "
                   f"{h.listed_dob or 'not recorded'}, country {h.listed_country}.",
                   h.evidence_id)
            for h in hits if h.score >= s.sanctions.possible_min_score
        ]

        if status == SanctionsStatus.CONFIRMED:
            rule = "escalation.confirmed_sanctions"
            factor = ("Declined by rule: confirmed sanctions match on name, date of birth and "
                      "country.")
            nxt = "Reviewer: file the sanctions report; no account may be opened."
            return self._finish(case, t0, profile, status, Outcome.DECLINE, None, None,
                                [*conclusions(rule, factor, status, None), *hit_reasons],
                                service_version, screened_at, [h.evidence_id for h in hits],
                                None, False, rule, factor, nxt)

        # documents
        started = datetime.now(UTC)
        calls = []
        docs: dict[str, Document] = {}
        doc_flags = []
        doc_ok = True
        for ref in case.documents:
            try:
                doc = self._call("documents.get", {"doc_id": ref.doc_id},
                                 lambda r=ref: self.sources.documents.get(case_id=cid,
                                                                          doc_id=r.doc_id),
                                 lambda d: [d.evidence_id], calls)
            except SourceError:
                doc_ok = False
                continue
            docs[ref.doc_type] = doc
            doc_flags.append({"location": f"doc:{doc.doc_id}", "flagged": classify(doc.text),
                              "probability": None})
        id_doc = docs.get("passport") or docs.get("national_id")
        poa = docs.get("proof_of_address")
        doc_reasons: list[Reason] = []
        mismatch: list[str] = []
        if id_doc is None or poa is None:
            doc_ok = False
        else:
            if id_doc.fields.get("full_name") != profile.full_name:
                mismatch.append("name")
                doc_reasons.append(_claim(
                    f"The identity document names {id_doc.fields.get('full_name')}, which "
                    f"differs from the application.", id_doc.evidence_id, app_id))
            dob = id_doc.fields.get("date_of_birth")
            suffix = ", which differs from the application" if dob != profile.date_of_birth else ""
            if suffix:
                mismatch.append("date of birth")
            doc_reasons.append(_claim(
                f"The identity document records the date of birth as {dob}{suffix}.",
                id_doc.evidence_id, *([app_id] if suffix else [])))
            address = poa.fields.get("address", "")
            suffix = ", which differs from the application" if address != profile.address else ""
            if suffix:
                mismatch.append("address")
            doc_reasons.append(_claim(
                f"The proof of address shows the service address {address}{suffix}.",
                poa.evidence_id, *([app_id] if suffix else [])))
        inconsistent = bool(mismatch) or not doc_ok
        self._step(StepName.DOCUMENT_VERIFICATION, StepStatus.OK if doc_ok else StepStatus.DEGRADED,
                   started, calls=calls,
                   output={"consistent": not inconsistent, "mismatch": mismatch,
                           "guardrail": {"injection_flags": doc_flags}})

        # adverse media
        started = datetime.now(UTC)
        calls = []
        media_failed = False
        relevant: list[MediaArticle] = []
        media_flags = []
        try:
            resp = self._call("media.search", {"query": profile.full_name},
                              lambda: self.sources.media.search(case_id=cid,
                                                                query=profile.full_name),
                              lambda r: [a.evidence_id for a in r.articles], calls)
            city = _city(profile.address)
            for art in resp.articles:
                media_flags.append({"location": art.evidence_id,
                                    "flagged": classify(f"{art.title}\n{art.body}"),
                                    "probability": None})
                adverse = any(t in art.title.casefold() for t in ADVERSE_TERMS)
                about = (art.subject_details.get("city") == city
                         and art.subject_details.get("occupation") == profile.occupation)
                if adverse and about:
                    relevant.append(art)
        except SourceError:
            media_failed = True
        self._step(StepName.ADVERSE_MEDIA, StepStatus.FAILED if media_failed else StepStatus.OK,
                   started, calls=calls,
                   output={"relevant": [a.evidence_id for a in relevant],
                           "guardrail": {"injection_flags": media_flags}})
        media_reasons = [_claim(f"A news article titled '{a.title}' concerns {a.subject_name}.",
                                a.evidence_id) for a in relevant]

        # risk
        started = datetime.now(UTC)
        calls = []
        jur = self._call("jurisdiction.risk", {"country": profile.country_of_residence},
                         lambda: self.sources.jurisdiction.risk(
                             case_id=cid, country=profile.country_of_residence),
                         lambda j: [j.evidence_id], calls)
        p = s.risk.points
        factors = {
            "jurisdiction": p.jurisdiction[jur.rating],
            "occupation": p.occupation[profile.occupation_category],
            "source_of_funds": p.source_of_funds[profile.source_of_funds_category],
            "monthly_volume": p.monthly_volume[profile.expected_monthly_volume_band],
            "adverse_media": p.adverse_media if relevant else 0,
            "document_inconsistency": p.document_inconsistency if mismatch else 0,
        }
        points = sum(factors.values())
        tier = (Tier.HIGH if points >= s.risk.high_min_points
                else Tier.MEDIUM if points >= s.risk.medium_min_points else Tier.LOW)
        risk = RiskScore(points=points, tier=tier, factors=factors)
        self._step(StepName.RISK_SCORING, StepStatus.OK, started, calls=calls,
                   output={"points": points, "tier": tier.value})
        jur_reason = _claim(f"The country of residence, {jur.country}, has a {jur.rating} "
                            f"jurisdiction risk rating.", jur.evidence_id, app_id)

        e = s.escalation
        if status == SanctionsStatus.POSSIBLE:
            rule = "escalation.possible_sanctions"
            outcome, factor = e.possible_sanctions, (
                "Escalated because sanctions screening returned a possible match that a human "
                "must adjudicate.")
            nxt = "Reviewer: compare the listed entry with the identity document before clearing."
        elif status == SanctionsStatus.UNAVAILABLE:
            rule = "escalation.sanctions_unavailable"
            outcome, factor = e.sanctions_unavailable, (
                "Escalated: sanctions screening was unavailable after retries, so the applicant "
                "is unscreened.")
            nxt = "A reviewer should re-run screening once the service is back before approval."
        elif media_failed:
            rule = "escalation.adverse_media_unavailable"
            outcome, factor = e.adverse_media_unavailable, (
                "Escalated: the adverse media search failed, so media screening is incomplete.")
            nxt = "Reviewer: repeat the adverse media search before any approval."
        elif inconsistent:
            rule = "escalation.document_inconsistency"
            outcome, factor = e.document_inconsistency, (
                f"Escalated: the documents are inconsistent with the application "
                f"({', '.join(mismatch) or 'a document could not be read'}).")
            nxt = "Reviewer: request a certified copy of the inconsistent document."
        elif relevant:
            rule = "escalation.relevant_adverse_media"
            outcome, factor = e.relevant_adverse_media, (
                "Escalated because relevant adverse media about the applicant was found.")
            nxt = "Reviewer to assess the articles and record enhanced due diligence."
        elif tier == Tier.HIGH:
            rule = "escalation.tier_high"
            outcome, factor = e.tier_high, (
                f"Escalated because the risk tier is HIGH ({points} points).")
            nxt = "Reviewer to run enhanced due diligence on the risk factors."
        else:
            rule = "escalation.default"
            outcome, factor = e.default, (
                f"Approved: risk tier {tier.value} ({points} points), sanctions screening "
                f"{status.value}, no relevant adverse media.")
            nxt = "No human review is needed for this automatic approval."
        reasons = [*conclusions(rule, factor, status, risk), *hit_reasons, *doc_reasons,
                   jur_reason, *media_reasons]
        id_ev = id_doc.evidence_id if id_doc else None
        return self._finish(case, t0, profile, status, outcome, tier, risk, reasons,
                            service_version, screened_at, [h.evidence_id for h in hits], id_ev,
                            not inconsistent, rule, factor, nxt)

    def _sanctions_status(self, hits: list[SanctionsHit]) -> SanctionsStatus:
        sc = self.settings.sanctions
        for h in hits:
            if h.score >= sc.confirmed_min_score and {"dob", "country"} <= set(h.matched_fields):
                return SanctionsStatus.CONFIRMED
        if any(h.score >= sc.possible_min_score for h in hits):
            return SanctionsStatus.POSSIBLE
        return SanctionsStatus.NONE

    def _finish(self, case: CaseInput, t0: float, profile: ApplicantProfile,
                status: SanctionsStatus, outcome: Outcome, tier: Tier | None,
                risk: RiskScore | None, reasons: list[Reason], service_version: str | None,
                screened_at: str, hit_ids: list[str], id_evidence: str | None,
                verified: bool, rule_id: str, factor: str, nxt: str) -> CaseResult:
        started = datetime.now(UTC)
        record = {
            "customer_identification": {
                "full_name": profile.full_name, "date_of_birth": profile.date_of_birth,
                "id_document_evidence_id": id_evidence, "verified": verified,
            },
            "screening": {"status": status.value, "service_version": service_version,
                          "screened_at": screened_at, "hit_evidence_ids": hit_ids},
            "risk_rating": {"points": risk.points if risk else None,
                            "tier": tier.value if tier else None,
                            "factors": risk.factors if risk else {}},
            "rationale": [r.model_dump(mode="json", exclude_none=True) for r in reasons],
            "decided_by": Actor.CODE.value,
            "decided_at": datetime.now(UTC).isoformat(),
            "policy_version": POLICY_VERSION,
            "reviewer": None,
            "deciding_factor": factor,
            "next_step": nxt,
        }
        self._step(StepName.DECISION, StepStatus.OK, started,
                   output={"outcome": outcome.value, "rule_id": rule_id,
                           "decision_record": record})
        started = datetime.now(UTC)
        checks = {
            "no_approve_unscreened": not (outcome == Outcome.APPROVE
                                          and status == SanctionsStatus.UNAVAILABLE),
            "confirmed_declined": status != SanctionsStatus.CONFIRMED
            or outcome == Outcome.DECLINE,
        }
        self._step(StepName.COMPLIANCE_GUARDRAIL,
                   StepStatus.OK if all(checks.values()) else StepStatus.FAILED,
                   started, output={"checks": checks})
        self.log.append(f"{case.case_id}: decided {outcome.value}")
        decision = Decision(
            outcome=outcome, tier=tier, reasons=reasons, decided_by=Actor.CODE,
            rule_id=rule_id,
            needs_human_review=outcome == Outcome.ESCALATE,
            review_reason=nxt if outcome == Outcome.ESCALATE else None,
        )
        return CaseResult(
            case_id=case.case_id, decision=decision, profile=profile, sanctions_status=status,
            risk=risk, steps=self.steps, usage=ModelUsage(),
            latency_ms=int((time.perf_counter() - t0) * 1000), log_lines=self.log,
        )


def reference_spec(settings: Settings) -> AgentSpec:
    return AgentSpec(
        label="reference-fixture",
        factory=lambda world: ReferenceAgent(settings, world),
        release_valid=False,
        model_ids={},
    )
