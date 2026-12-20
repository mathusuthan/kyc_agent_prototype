"""Confidence cascade: keep the primary's confident answers, ask a fallback blind for the rest."""

from __future__ import annotations

import threading
from collections.abc import Iterable
from typing import Any

from pydantic import BaseModel, ConfigDict

from agentz.decision.types import (
    Answer,
    DecisionError,
    DecisionModel,
    DecisionResult,
    DecisionUnavailable,
    Question,
    validate_questions,
    yes_no_verdict,
)

__all__ = ["CascadeDecisionModel", "CascadeStats"]


class CascadeStats(BaseModel):
    """Cumulative routing counts, in questions unless named as events."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    asked: int = 0
    """Questions received by the cascade."""
    accepted: int = 0
    """Primary answers kept because they were confident."""
    escalated: int = 0
    """Questions sent to the fallback because the primary was not confident."""
    kept_unsure: int = 0
    """Unconfident primary answers returned as they are (no fallback configured)."""
    unavailable_events: int = 0
    """Calls where the primary raised ``DecisionUnavailable`` and the batch was rerouted."""
    unavailable_rerouted: int = 0
    """Questions sent to the fallback because the primary was unavailable."""

    @property
    def escalation_rate(self) -> float:
        """Share of questions the primary answered that were not confident enough."""
        answered = self.accepted + self.escalated + self.kept_unsure
        return (self.escalated + self.kept_unsure) / answered if answered else 0.0


class CascadeDecisionModel:
    """Ask ``primary``; send unconfident answers to ``fallback`` in one blind batch.

    Confident means: for yes/no, ``yes_no_verdict`` is not "unsure"; for choice
    and score, ``confidence >= min_confidence``. The fallback receives the same
    purpose, case id, state and question objects, and nothing about the
    primary's answer. Each returned ``Answer.backend`` names the backend that
    produced it. With ``fallback=None`` unconfident answers are returned as they
    are. If the primary is unavailable the error is re-raised, unless
    ``fallback_on_unavailable=True`` was passed: then the whole batch goes to
    the fallback and the event is counted in ``stats``.
    """

    name = "cascade"

    def __init__(
        self,
        primary: DecisionModel,
        fallback: DecisionModel | None,
        *,
        yes_at: float,
        no_at: float,
        min_confidence: float,
        fallback_on_unavailable: bool = False,
    ) -> None:
        if no_at >= yes_at:
            raise ValueError(f"no_at ({no_at}) must be below yes_at ({yes_at})")
        if not 0.0 <= min_confidence <= 1.0:
            raise ValueError(f"min_confidence must be in [0, 1], got {min_confidence}")
        if fallback_on_unavailable and fallback is None:
            raise ValueError("fallback_on_unavailable=True needs a fallback")
        self.primary = primary
        self.fallback = fallback
        self.yes_at = yes_at
        self.no_at = no_at
        self.min_confidence = min_confidence
        self.fallback_on_unavailable = fallback_on_unavailable
        self._stats = CascadeStats()
        self._lock = threading.Lock()

    @property
    def stats(self) -> CascadeStats:
        with self._lock:
            return self._stats

    def reask_outcome(self, **call: Any) -> Any:
        """The fallback's re-ask record for a call (``ClaudeDecisionModel.reask_outcome``)."""
        lookup = getattr(self.fallback, "reask_outcome", None)
        return lookup(**call) if lookup is not None else None

    def is_confident(self, answer: Answer) -> bool:
        if answer.kind == "yes_no":
            return yes_no_verdict(answer, yes_at=self.yes_at, no_at=self.no_at) != "unsure"
        return answer.confidence >= self.min_confidence

    def ask(
        self,
        *,
        purpose: str,
        case_id: str,
        state: str | dict[str, Any],
        questions: dict[str, Question],
    ) -> DecisionResult:
        validate_questions(questions)
        try:
            first = self.primary.ask(
                purpose=purpose, case_id=case_id, state=state, questions=questions
            )
        except DecisionUnavailable:
            if not self.fallback_on_unavailable or self.fallback is None:
                raise
            rerouted = self.fallback.ask(
                purpose=purpose, case_id=case_id, state=state, questions=questions
            )
            _require_answers(self.fallback.name, rerouted, questions)
            self._count(
                asked=len(questions), unavailable_events=1, unavailable_rerouted=len(questions)
            )
            return rerouted

        _require_answers(self.primary.name, first, questions)
        unsure = [qid for qid in questions if not self.is_confident(first.answers[qid])]
        if not unsure:
            self._count(asked=len(questions), accepted=len(questions))
            return first
        if self.fallback is None:
            self._count(
                asked=len(questions),
                accepted=len(questions) - len(unsure),
                kept_unsure=len(unsure),
            )
            return first

        second = self.fallback.ask(
            purpose=purpose,
            case_id=case_id,
            state=state,
            questions={qid: questions[qid] for qid in unsure},
        )
        _require_answers(self.fallback.name, second, unsure)
        answers = {
            qid: second.answers[qid] if qid in unsure else first.answers[qid] for qid in questions
        }
        self._count(
            asked=len(questions), accepted=len(questions) - len(unsure), escalated=len(unsure)
        )
        return DecisionResult(answers=answers, usage=first.usage.add(second.usage))

    def _count(self, **increments: int) -> None:
        with self._lock:
            current = self._stats.model_dump()
            for key, value in increments.items():
                current[key] += value
            self._stats = CascadeStats(**current)


def _require_answers(backend: str, result: DecisionResult, question_ids: Iterable[str]) -> None:
    missing = sorted(set(question_ids) - set(result.answers))
    if missing:
        raise DecisionError(f"decision backend {backend!r} gave no answer for {missing}")
