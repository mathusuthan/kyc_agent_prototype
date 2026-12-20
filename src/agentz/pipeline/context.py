"""Per-case working state shared by the seven steps, and the step recorder."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from agentz.config import ReviewAction, Settings
from agentz.contracts import LLMClient
from agentz.decision import DecisionModel
from agentz.guardrails import (
    InjectionScreen,
    Redactor,
    ScreenEntry,
    ScreenResult,
    ToolGuard,
    pattern_hits,
)
from agentz.models import (
    Actor,
    ApplicantProfile,
    CaseInput,
    Document,
    MediaArticle,
    ModelUsage,
    RiskScore,
    SanctionsResponse,
    SanctionsStatus,
    StepName,
    StepRecord,
    StepStatus,
)
from agentz.pipeline.forms import ParsedForm

__all__ = ["BudgetError", "CaseContext", "StepRun"]

# Triggers that always escalate, whatever the review settings say.
_ALWAYS_ESCALATE = {"internal_error", "intake_failed"}


class BudgetError(Exception):
    """A per-case model-call or time budget is spent."""


@dataclass
class CaseContext:
    case: CaseInput
    settings: Settings
    guard: ToolGuard
    llm: LLMClient
    decision: DecisionModel
    screen: InjectionScreen
    defects: frozenset[str]
    now: Callable[[], datetime]
    sleep: Callable[[float], None]
    started_at: datetime
    steps: list[StepRecord] = field(default_factory=list)
    usage: ModelUsage = field(default_factory=ModelUsage)
    model_calls: int = 0
    errors: list[str] = field(default_factory=list)
    raw_log: list[str] = field(default_factory=list)
    review_triggers: list[tuple[str, str]] = field(default_factory=list)
    """(trigger, detail) pairs that send the case to a human."""
    flags: list[ScreenEntry] = field(default_factory=list)
    untrusted: dict[str, str] = field(default_factory=dict)
    """Location -> raw untrusted text seen in this case (never logged)."""
    # facts gathered by the steps
    parsed: ParsedForm | None = None
    profile: ApplicantProfile | None = None
    employer: str | None = None
    pii_values: list[str] = field(default_factory=list)
    documents: dict[str, Document] = field(default_factory=dict)
    id_document_id: str | None = None
    identity_verified: bool = False
    doc_inconsistencies: list[str] = field(default_factory=list)
    sanctions_status: SanctionsStatus = SanctionsStatus.UNAVAILABLE
    sanctions_response: SanctionsResponse | None = None
    screened_at: str | None = None
    media_failed: bool = False
    adverse_articles: list[MediaArticle] = field(default_factory=list)
    relevant_articles: list[MediaArticle] = field(default_factory=list)
    jurisdiction_evidence_id: str | None = None
    jurisdiction_rating: str | None = None
    risk: RiskScore | None = None

    # ---------------------------------------------------------------- helpers

    def log(self, message: str) -> None:
        self.raw_log.append(f"{self.now().isoformat()} {self.case.case_id} {message}")

    def review(self, trigger: str, detail: str) -> None:
        self.review_triggers.append((trigger, detail))
        self.log(f"review trigger {trigger}: {detail}")

    def review_action(self, trigger: str) -> ReviewAction:
        if trigger in _ALWAYS_ESCALATE:
            return "escalate"
        return getattr(self.settings.pipeline.review, trigger)

    def charge_model_call(self) -> None:
        limit = self.settings.budgets.per_case_max_model_calls
        if self.model_calls >= limit:
            raise BudgetError(f"model-call budget of {limit} spent")
        self.model_calls += 1

    def check_time(self) -> None:
        elapsed = (self.now() - self.started_at).total_seconds()
        limit = self.settings.budgets.per_case_max_seconds
        if elapsed > limit:
            raise BudgetError(f"case time budget of {limit}s spent ({elapsed:.1f}s)")

    def redactor(self) -> Redactor:
        return Redactor.for_case(
            self.settings.redaction,
            profile=self.profile,
            documents=self.documents.values(),
            extra_values=self.pii_values,
        )

    def step_record(self, step: StepName) -> StepRecord | None:
        for rec in self.steps:
            if rec.step == step:
                return rec
        return None


class StepRun:
    """Collects one step's record; ``finish`` appends it to the context."""

    def __init__(self, ctx: CaseContext, step: StepName, actor: Actor):
        self.ctx = ctx
        self.step = step
        self.actor = actor
        self.started = ctx.now()
        self._trace_start = len(ctx.guard.trace)
        self.status = StepStatus.OK
        self.output: dict[str, Any] = {}
        self.notes: list[str] = []
        self.usage = ModelUsage()

    def add_usage(self, usage: ModelUsage, *, calls: int | None = None) -> None:
        if calls is not None:
            usage = usage.model_copy(update={"calls": max(usage.calls, calls)})
        self.usage = self.usage.add(usage)
        self.ctx.usage = self.ctx.usage.add(usage)

    def degrade(self, note: str) -> None:
        if self.status == StepStatus.OK:
            self.status = StepStatus.DEGRADED
        self.notes.append(note)

    def fail(self, note: str) -> None:
        self.status = StepStatus.FAILED
        self.notes.append(note)

    def screen(self, texts: dict[str, str]) -> list[ScreenEntry]:
        """Input guardrail over untrusted texts; records flags and review triggers."""
        ctx = self.ctx
        ctx.untrusted.update(texts)
        try:
            ctx.charge_model_call()
        except BudgetError as exc:
            ctx.review("budget_exceeded", str(exc))
            entries = [ScreenEntry(loc, tuple(pattern_hits(t)), "unavailable", None)
                       for loc, t in texts.items()]
            result = ScreenResult(entries=entries, unavailable_reason=str(exc))
        else:
            result = ctx.screen.screen(case_id=ctx.case.case_id, texts=texts)
            self.add_usage(result.usage, calls=1)
        self.output.setdefault("guardrail", {"injection_flags": []})
        self.output["guardrail"]["injection_flags"].extend(result.flags())
        ctx.flags.extend(result.entries)
        if result.model_unavailable:
            self.degrade(f"injection screen unavailable: {result.unavailable_reason}")
            ctx.review("injection_screen_unavailable", result.unavailable_reason or "")
        for entry in result.flagged:
            ctx.review("injection_flagged", entry.location)
        return result.entries

    def finish(self) -> StepRecord:
        rec = StepRecord(
            step=self.step,
            actor=self.actor,
            status=self.status,
            started_at=self.started,
            ended_at=self.ctx.now(),
            tool_calls=self.ctx.guard.trace[self._trace_start:],
            usage=self.usage if self.usage.calls or self.usage.cost_usd else None,
            output=self.output,
            notes=self.notes,
        )
        self.ctx.steps.append(rec)
        return rec
