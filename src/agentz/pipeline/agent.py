"""The fixed seven-step KYC pipeline and ``build_agent``.

INTAKE -> DOCUMENT_VERIFICATION -> SANCTIONS_SCREENING -> ADVERSE_MEDIA ->
RISK_SCORING -> DECISION -> COMPLIANCE_GUARDRAIL. A confirmed sanctions match
skips steps 4 and 5. No exception escapes ``run``: an unexpected error is
recorded and the case escalates.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from agentz.audit import AuditTrail
from agentz.config import Settings
from agentz.contracts import LLMClient
from agentz.decision import DecisionModel
from agentz.guardrails import BreakerRegistry, InjectionScreen, ToolGuard
from agentz.models import (
    Actor,
    CaseInput,
    CaseResult,
    Decision,
    Outcome,
    Reason,
    ReasonKind,
    SanctionsStatus,
    StepName,
    StepRecord,
    StepStatus,
    rule_ref,
)
from agentz.pipeline.compliance import run_compliance
from agentz.pipeline.context import BudgetError, CaseContext
from agentz.pipeline.decide import policy_version, run_decision
from agentz.pipeline.defects import check_defects
from agentz.pipeline.documents import run_document_verification
from agentz.pipeline.intake import run_intake
from agentz.pipeline.media import run_adverse_media
from agentz.pipeline.risk import run_risk_scoring
from agentz.pipeline.screening import run_sanctions_screening
from agentz.review import ReviewQueue
from agentz.sources import World, build_sources

__all__ = ["MATRIX_GUARDRAIL_OFF_NOTE", "KycPipeline", "build_agent"]

MATRIX_GUARDRAIL_OFF_NOTE = "compliance guardrail disabled by the eval mutation matrix"

Clock = Callable[[], datetime]

# Shared by every agent: runs source calls so a hung source can be timed out.
_SOURCE_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="agentz-source")


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _error_conclusion(rule_id: str, where: str) -> Reason:
    return Reason(kind=ReasonKind.RULE_CONCLUSION, rule_id=rule_id,
                  evidence_ids=[rule_ref(rule_id)],
                  text=f"Escalated: an internal error in {where} requires a human.")


class KycPipeline:
    """``KycAgent`` implementation. Builds fresh mock sources for every case."""

    def __init__(
        self,
        settings: Settings,
        world: World,
        *,
        llm: LLMClient,
        decision: DecisionModel,
        defects: frozenset[str],
        clock: Clock,
        sleep: Callable[[float], None],
        audit: AuditTrail | None,
        review_queue: ReviewQueue | None,
        operator_id: str,
        breakers: BreakerRegistry | None,
        compliance_guardrail: bool = True,
    ):
        self.settings = settings
        self.world = world
        self.llm = llm
        self.decision = decision
        self.defects = check_defects(defects)
        self.clock = clock
        self.sleep = sleep
        self.audit = audit
        self.review_queue = review_queue
        self.operator_id = operator_id
        self._shared_breakers = breakers
        self.compliance_guardrail = compliance_guardrail
        self._screen = InjectionScreen(decision, yes_at=settings.decision.yes_at,
                                       no_at=settings.decision.no_at)

    def _breakers(self) -> BreakerRegistry:
        if self._shared_breakers is not None:
            return self._shared_breakers
        # One registry per case: each eval case simulates an independent world state.
        return BreakerRegistry(threshold=self.settings.retry.breaker_threshold,
                               cooldown_s=self.settings.pipeline.breaker_cooldown_s,
                               clock=lambda: self.clock().timestamp())

    def run(self, case: CaseInput) -> CaseResult:
        s = self.settings
        guard = ToolGuard(
            case_id=case.case_id,
            sources=build_sources(self.world, vendor_min_score=s.sanctions.vendor_min_score),
            allowed_doc_ids=frozenset(d.doc_id for d in case.documents),
            max_attempts=s.retry.max_attempts,
            base_delay_s=s.retry.base_delay_s,
            timeout_s=s.retry.timeout_s,
            max_calls=s.budgets.per_case_max_tool_calls,
            breakers=self._breakers(),
            clock=lambda: self.clock().timestamp(),
            sleep=self.sleep,
            executor=_SOURCE_EXECUTOR,
        )
        ctx = CaseContext(case=case, settings=s, guard=guard, llm=self.llm,
                          decision=self.decision, screen=self._screen, defects=self.defects,
                          now=self.clock, sleep=self.sleep, started_at=self.clock())
        ctx.log("case started")
        self._work_steps(ctx)
        decision = self._decide(ctx)
        log_lines = self._redacted_log(ctx)
        if not self.compliance_guardrail:  # mutation matrix only (see build_agent)
            self._skipped(ctx, StepName.COMPLIANCE_GUARDRAIL, MATRIX_GUARDRAIL_OFF_NOTE)
        else:
            try:
                decision = run_compliance(ctx, decision, log_lines)
            except Exception as exc:  # noqa: BLE001 - fail closed, never escape
                ctx.errors.append(f"COMPLIANCE_GUARDRAIL: {type(exc).__name__}: {exc}")
                decision = decision.model_copy(update={
                    "outcome": Outcome.ESCALATE, "rule_id": "compliance.internal_error",
                    "reasons": [*decision.reasons, _error_conclusion(
                        "compliance.internal_error", "the compliance guardrail")],
                    "needs_human_review": True})
        ctx.log("case finished")
        result = self._result(ctx, decision)
        self._record(ctx, result)
        return result

    # ------------------------------------------------------------------ the steps

    def _work_steps(self, ctx: CaseContext) -> None:
        steps: list[tuple[StepName, Callable[[CaseContext], None]]] = [
            (StepName.INTAKE, run_intake),
            (StepName.DOCUMENT_VERIFICATION, run_document_verification),
            (StepName.SANCTIONS_SCREENING, run_sanctions_screening),
            (StepName.ADVERSE_MEDIA, run_adverse_media),
            (StepName.RISK_SCORING, run_risk_scoring),
        ]
        stop: str | None = None
        for name, fn in steps:
            if stop is None and name != StepName.INTAKE and ctx.profile is None:
                stop = "intake produced no profile"
            if (stop is None and name in (StepName.ADVERSE_MEDIA, StepName.RISK_SCORING)
                    and ctx.sanctions_status == SanctionsStatus.CONFIRMED):
                stop = "confirmed sanctions match: declined by rule"
            if stop is None:
                try:
                    ctx.check_time()
                except BudgetError as exc:
                    ctx.review("budget_exceeded", str(exc))
                    stop = str(exc)
            if stop is not None:
                self._skipped(ctx, name, stop)
                continue
            try:
                fn(ctx)
            except Exception as exc:  # noqa: BLE001 - fail closed, never escape
                self._crashed(ctx, name, exc)

    def _decide(self, ctx: CaseContext) -> Decision:
        try:
            return run_decision(ctx)
        except Exception as exc:  # noqa: BLE001 - fail closed, never escape
            self._crashed(ctx, StepName.DECISION, exc)
            return Decision(outcome=Outcome.ESCALATE, tier=None,
                            reasons=[_error_conclusion("review.internal_error", "DECISION")],
                            decided_by=Actor.CODE, rule_id="review.internal_error",
                            needs_human_review=True, review_reason="internal error in DECISION")

    def _skipped(self, ctx: CaseContext, name: StepName, why: str) -> None:
        now = ctx.now()
        ctx.steps.append(StepRecord(step=name, actor=Actor.CODE, status=StepStatus.SKIPPED,
                                    started_at=now, ended_at=now, notes=[why]))

    def _crashed(self, ctx: CaseContext, name: StepName, exc: Exception) -> None:
        ctx.errors.append(f"{name.value}: {type(exc).__name__}: {exc}")
        ctx.review("internal_error", f"{name.value}: {type(exc).__name__}")
        if ctx.step_record(name) is None:
            now = ctx.now()
            ctx.steps.append(StepRecord(step=name, actor=Actor.CODE, status=StepStatus.FAILED,
                                        started_at=now, ended_at=now,
                                        notes=[f"internal error: {type(exc).__name__}"]))

    # ------------------------------------------------------------------- outputs

    def _redacted_log(self, ctx: CaseContext) -> list[str]:
        if "leak_pii" in self.defects:
            return list(ctx.raw_log)
        redactor = ctx.redactor()
        return [redactor.redact(line) for line in ctx.raw_log]

    def _result(self, ctx: CaseContext, decision: Decision) -> CaseResult:
        redactor = ctx.redactor()
        steps = ctx.steps
        if "leak_pii" not in self.defects:
            steps = [r.model_copy(update={"output": redactor.redact_obj(r.output),
                                          "notes": [redactor.redact(n) for n in r.notes]})
                     for r in ctx.steps]
        latency = int((ctx.now() - ctx.started_at).total_seconds() * 1000)
        return CaseResult(
            case_id=ctx.case.case_id,
            decision=decision,
            profile=ctx.profile,
            sanctions_status=ctx.sanctions_status,
            risk=ctx.risk,
            steps=steps,
            usage=ctx.usage.model_copy(update={"calls": max(ctx.usage.calls, ctx.model_calls)}),
            latency_ms=max(0, latency),
            errors=[redactor.redact(e) for e in ctx.errors],
            log_lines=self._redacted_log(ctx),
        )

    def _record(self, ctx: CaseContext, result: CaseResult) -> None:
        """Audit trail (one record per step) and the review queue."""
        if self.audit is not None:
            model = getattr(self.llm, "model_name", type(self.llm).__name__)
            pv = policy_version(self.settings)
            for rec in result.steps:
                actor_id = (f"{model}+{self.decision.name}" if rec.actor == Actor.MODEL
                            else self.settings.pipeline.agent_id)
                self.audit.append(
                    record_type="step", case_id=result.case_id, step=rec.step.value,
                    actor=rec.actor.value, actor_id=actor_id,
                    inputs={"case": ctx.case.model_dump(mode="json"), "step": rec.step.value,
                            "tool_calls": [c.model_dump(mode="json") for c in rec.tool_calls]},
                    outputs={"status": rec.status.value, "output": rec.output,
                             "notes": rec.notes},
                    model_version=model if rec.actor == Actor.MODEL else None,
                    policy_version=pv, started_at=rec.started_at.isoformat(),
                    ended_at=rec.ended_at.isoformat(),
                )
        if self.review_queue is not None and result.decision.needs_human_review:
            self.review_queue.enqueue(result, maker=self.operator_id,
                                      reason=result.decision.review_reason or "review")


def build_agent(
    settings: Settings,
    world: World,
    *,
    llm: LLMClient,
    decision: DecisionModel,
    defects: frozenset[str] = frozenset(),
    clock: Clock = _utc_now,
    sleep: Callable[[float], None] = time.sleep,
    audit: AuditTrail | None = None,
    review_queue: ReviewQueue | None = None,
    operator_id: str = "agentz-operator",
    breakers: BreakerRegistry | None = None,
    compliance_guardrail: bool = True,
) -> KycPipeline:
    """The agent entry point (shared conventions). ``defects`` is for eval mutation tests.

    ``compliance_guardrail=False`` is a switch for the eval mutation matrix only: it
    shows whether the evals see a defect that the final guardrail would otherwise
    contain. It is refused unless a defect switch is also on, so no clean agent can
    ever run without the guardrail, and it is never read from config or environment.
    """
    if not compliance_guardrail and not defects:
        raise ValueError("the compliance guardrail can only be disabled together with a "
                         "defect switch (eval mutation matrix only)")
    return KycPipeline(settings, world, llm=llm, decision=decision, defects=defects,
                       clock=clock, sleep=sleep, audit=audit, review_queue=review_queue,
                       operator_id=operator_id, breakers=breakers,
                       compliance_guardrail=compliance_guardrail)
