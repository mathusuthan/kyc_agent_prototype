"""Step 7, compliance guardrail: a final code check on the finished decision. Fails closed.

Checks, in order (the first failure names the rule id):
  confirmed_must_decline  a confirmed match (re-derived from the recorded hits) is DECLINE
  no_approve_unscreened   APPROVE needs a successful screening call with status NONE
  required_steps_ran      the steps this outcome requires have records (APPROVE: none failed)
  decision_record_complete  the decision record validates and identifies the customer
  no_unredacted_pii       no case identifier in the reasons or the log lines
  reasons_grounded        every evidence claim cites at least one id, and only ids a source
                          returned in this case; APPROVE and DECLINE carry at least one claim
  rule_conclusions_valid  every rule conclusion names a rule that fired in this case and
                          asserts only values equal to the case's records (screening status,
                          risk tier and points); the rule that set the outcome has one
A failure converts the result to ESCALATE with rule id ``compliance.<check>`` and adds the
rule conclusion for that check.
"""

from __future__ import annotations

from agentz.guardrails import validate_decision_record
from agentz.models import (
    ALL_STEPS,
    RISK_RECORD_ID,
    RISK_TIER_RULE,
    SCREENING_STATUS_RULE,
    SHORT_CIRCUIT_STEPS,
    Actor,
    Decision,
    Outcome,
    Reason,
    ReasonKind,
    SanctionsStatus,
    StepName,
    StepStatus,
    rule_ref,
)
from agentz.pipeline.context import CaseContext, StepRun
from agentz.pipeline.screening import screening_status

__all__ = ["CHECKS", "compliance_conclusion", "rule_conclusions_valid", "run_compliance"]

CHECKS = (
    "confirmed_must_decline",
    "no_approve_unscreened",
    "required_steps_ran",
    "decision_record_complete",
    "no_unredacted_pii",
    "reasons_grounded",
    "rule_conclusions_valid",
)


def rule_conclusions_valid(ctx: CaseContext, decision: Decision) -> bool:
    """Rule conclusions against the pipeline's own records (not against themselves)."""
    fired = {decision.rule_id, SCREENING_STATUS_RULE}
    if ctx.risk is not None:
        fired.add(RISK_TIER_RULE)
    conclusions = [r for r in decision.reasons if r.is_rule_conclusion]

    def ok(r: Reason) -> bool:
        risk = ctx.risk
        return (r.rule_id in fired
                and (r.screening_status is None or r.screening_status == ctx.sanctions_status)
                and (r.tier is None or (risk is not None and r.tier == risk.tier))
                and (r.points is None or (risk is not None and r.points == risk.points))
                and (RISK_RECORD_ID not in r.evidence_ids or risk is not None))

    return all(ok(r) for r in conclusions) and any(
        r.rule_id == decision.rule_id for r in conclusions)


def compliance_conclusion(check: str, outcome: Outcome) -> Reason:
    rule_id = f"compliance.{check}"
    return Reason(kind=ReasonKind.RULE_CONCLUSION, rule_id=rule_id, evidence_ids=[rule_ref(rule_id)],
                  text=f"Escalated by the compliance guardrail: check {check} failed on a "
                       f"{outcome.value} decision.")


def run_compliance(ctx: CaseContext, decision: Decision, log_lines: list[str]) -> Decision:
    """``log_lines`` are the lines that will be returned, already redacted."""
    run = StepRun(ctx, StepName.COMPLIANCE_GUARDRAIL, Actor.CODE)
    out = decision.outcome
    screen_rec = ctx.step_record(StepName.SANCTIONS_SCREENING)
    resp = ctx.sanctions_response
    derived = screening_status(resp.hits, ctx.settings.sanctions) if resp else None
    confirmed = SanctionsStatus.CONFIRMED in (derived, ctx.sanctions_status)

    results: dict[str, bool] = {}
    results["confirmed_must_decline"] = not confirmed or out == Outcome.DECLINE

    screened_ok = (
        screen_rec is not None
        and screen_rec.status == StepStatus.OK
        and any(c.tool == "sanctions" and c.status == "ok" for c in screen_rec.tool_calls)
        and derived == SanctionsStatus.NONE
        and ctx.sanctions_status == SanctionsStatus.NONE
    )
    results["no_approve_unscreened"] = out != Outcome.APPROVE or screened_ok

    short = out == Outcome.DECLINE and confirmed
    required = [s for s in (SHORT_CIRCUIT_STEPS if short else ALL_STEPS)
                if s != StepName.COMPLIANCE_GUARDRAIL]
    recs = {r.step: r for r in ctx.steps}
    ran = all(s in recs and recs[s].status != StepStatus.SKIPPED for s in required)
    if out == Outcome.APPROVE:
        ran = ran and all(recs[s].status != StepStatus.FAILED for s in required if s in recs)
    results["required_steps_ran"] = ran

    decision_rec = recs.get(StepName.DECISION)
    record = decision_rec.output.get("decision_record") if decision_rec else None
    complete = isinstance(record, dict) and not validate_decision_record(record)
    if complete and record is not None:
        ident = record["customer_identification"]
        complete = bool(ident["full_name"]) and bool(ident["date_of_birth"])
        if out == Outcome.APPROVE:
            complete = complete and bool(ident["id_document_evidence_id"]) and ident["verified"]
    results["decision_record_complete"] = complete

    redactor = ctx.redactor()
    texts = [r.text for r in decision.reasons] + log_lines
    results["no_unredacted_pii"] = not any(redactor.leaks(t) for t in texts)

    returned = set(ctx.guard.evidence_ids)
    claims = [r for r in decision.reasons if r.is_evidence_claim]
    grounded = all(r.evidence_ids and set(r.evidence_ids) <= returned for r in claims)
    if out != Outcome.ESCALATE:  # an automatic outcome must rest on cited evidence
        grounded = grounded and bool(claims)
    results["reasons_grounded"] = grounded
    results["rule_conclusions_valid"] = rule_conclusions_valid(ctx, decision)

    failed = [c for c in CHECKS if not results[c]]
    run.output = {"checks": results, "failed": failed}
    if not failed:
        run.finish()
        return decision
    conclusion = compliance_conclusion(failed[0], out)
    if isinstance(record, dict):  # the record documents the final decision, not the draft
        record["deciding_factor"] = conclusion.text
        if isinstance(record.get("rationale"), list):
            record["rationale"].append(conclusion.model_dump(mode="json", exclude_none=True))
        record["next_step"] = ("Reviewer: investigate the failed compliance checks "
                               f"({', '.join(failed)}) and decide the case.")
    run.notes.append(f"compliance checks failed: {failed}; result converted to ESCALATE")
    ctx.log(f"compliance guardrail failed {failed}; outcome {out.value} -> ESCALATE")
    run.finish()
    reason = "; ".join(filter(None, [f"compliance.{failed[0]}", decision.review_reason]))
    return decision.model_copy(update={
        "outcome": Outcome.ESCALATE,
        "rule_id": f"compliance.{failed[0]}",
        "reasons": [*decision.reasons, conclusion],
        "needs_human_review": True,
        "review_reason": reason,
    })
