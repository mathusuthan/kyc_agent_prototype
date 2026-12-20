"""Deterministic offline decision model driven by per-purpose handlers."""

from __future__ import annotations

from typing import Any

from agentz.decision.types import (
    DecisionError,
    DecisionResult,
    Handler,
    Question,
    build_answer,
    validate_questions,
)
from agentz.models import ModelUsage

__all__ = ["StubDecisionModel"]


class StubDecisionModel:
    """Answers from handlers registered per ``purpose``; no network, zero cost.

    A handler returns raw probabilities per question id (see ``Handler``). The
    stub validates them exactly as it would a real backend's reply.
    """

    name = "stub"
    MODEL_ID = "stub"

    def __init__(self, handlers: dict[str, Handler], default: Handler | None = None) -> None:
        self._handlers = dict(handlers)
        self._default = default

    def ask(
        self,
        *,
        purpose: str,
        case_id: str,
        state: str | dict[str, Any],
        questions: dict[str, Question],
    ) -> DecisionResult:
        validate_questions(questions)
        handler = self._handlers.get(purpose, self._default)
        if handler is None:
            raise DecisionError(f"stub decision model has no handler for purpose {purpose!r}")
        raw = handler(state, questions)
        missing = sorted(set(questions) - set(raw))
        if missing:
            raise DecisionError(f"stub handler for {purpose!r} gave no answer for {missing}")
        unknown = sorted(set(raw) - set(questions))
        if unknown:
            raise DecisionError(f"stub handler for {purpose!r} answered unknown {unknown}")
        answers = {
            qid: build_answer(
                qid, q, raw[qid], calibrated=False, backend="stub", model=self.MODEL_ID
            )
            for qid, q in questions.items()
        }
        return DecisionResult(answers=answers, usage=ModelUsage(model=self.MODEL_ID, vendor="offline"))
