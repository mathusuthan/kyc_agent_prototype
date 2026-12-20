"""Typed questions, answers and the ``DecisionModel`` protocol.

A decision model answers typed questions about some ``state`` with
probabilities. Three kinds exist: yes/no, choice and score. Every backend
returns raw probabilities; the helpers here validate them and derive the
answer value and its confidence, so ``Answer.confidence`` means the same thing
whichever backend produced it.

Confidence formulas (the TypeSafe Jev documentation, applied to every backend):

* yes/no: ``abs(p_yes - 0.5) * 2``
* choice: ``(p_max - 1/n) / (1 - 1/n)`` with ``n`` options
* score:  ``max(0, 1 - sum_i(p_i * |i - m|) / MAD_unif)`` where ``m`` is the most
  likely level and ``MAD_unif = (1/n) * sum_i |i - (n-1)/2|``
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from agentz.models import ModelUsage

__all__ = [
    "SUM_TOLERANCE",
    "Answer",
    "Choice",
    "DecisionError",
    "DecisionModel",
    "DecisionResult",
    "DecisionUnavailable",
    "Handler",
    "Question",
    "Score",
    "Verdict",
    "YesNo",
    "build_answer",
    "choice_confidence",
    "labels_for",
    "normalise",
    "score_confidence",
    "validate_questions",
    "yes_no_confidence",
    "yes_no_verdict",
]

SUM_TOLERANCE = 0.02
"""How far a probability distribution may sum from 1 before it is rejected.

Self-reported probabilities from a language model rarely sum to exactly 1
(0.33 + 0.33 + 0.33). Within the tolerance they are rescaled to sum to 1.
"""

MAX_CHOICE_OPTIONS = 255
"""Jev accepts 1..255 options; this module requires at least 2."""


# ----------------------------------------------------------------------- errors


class DecisionError(Exception):
    """The question or the backend's answer is invalid, or the backend rejected it."""

    usage: ModelUsage | None = None
    """Set when a paid call was made before the answer was rejected, so its cost is counted."""


class DecisionUnavailable(DecisionError):
    """The backend cannot answer now: down, no key, refused, or rate limited after retries."""


# -------------------------------------------------------------------- questions


class _Question(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    instructions: str

    @field_validator("instructions")
    @classmethod
    def _non_empty_instructions(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("instructions must not be empty")
        return value


class YesNo(_Question):
    kind: Literal["yes_no"] = "yes_no"
    yes_means: str | None = None
    no_means: str | None = None


class Choice(_Question):
    kind: Literal["choice"] = "choice"
    options: dict[str, str | None]
    """Option name -> description. Insertion order is kept and sent as given."""

    @field_validator("options")
    @classmethod
    def _valid_options(cls, value: dict[str, str | None]) -> dict[str, str | None]:
        if not 2 <= len(value) <= MAX_CHOICE_OPTIONS:
            raise ValueError(f"a choice needs 2..{MAX_CHOICE_OPTIONS} options, got {len(value)}")
        if any(not name.strip() for name in value):
            raise ValueError("option names must not be empty")
        return value


class Score(_Question):
    kind: Literal["score"] = "score"
    levels: list[str]
    """Level descriptions; index 0 is the lowest level."""

    @field_validator("levels")
    @classmethod
    def _valid_levels(cls, value: list[str]) -> list[str]:
        if not 2 <= len(value) <= 10:
            raise ValueError(f"a score needs 2..10 levels, got {len(value)}")
        if any(not level.strip() for level in value):
            raise ValueError("level descriptions must not be empty")
        return value


Question = YesNo | Choice | Score


def labels_for(question: Question) -> list[str]:
    """The probability keys for a question, in order."""
    if isinstance(question, YesNo):
        return ["yes", "no"]
    if isinstance(question, Choice):
        return list(question.options)
    return [str(i) for i in range(len(question.levels))]


def validate_questions(questions: Mapping[str, Question]) -> None:
    """Raise ``DecisionError`` unless ``questions`` is a non-empty map of valid questions."""
    if not questions:
        raise DecisionError("at least one question is required")
    for qid, question in questions.items():
        if not isinstance(qid, str) or not qid.strip():
            raise DecisionError(f"question ids must be non-empty strings, got {qid!r}")
        if not isinstance(question, YesNo | Choice | Score):
            raise DecisionError(
                f"question {qid!r} must be YesNo, Choice or Score, got {type(question).__name__}"
            )


# ---------------------------------------------------------------------- answers


class Answer(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    question_id: str
    kind: Literal["yes_no", "choice", "score"]
    value: str | float
    """yes_no: "yes"/"no" (argmax, a tie goes to "yes"); choice: option name (argmax,
    a tie goes to the first option); score: expected level (probability-weighted mean)."""
    probabilities: dict[str, float]
    """yes_no: {"yes": p, "no": 1-p}; choice: option -> p; score: "0".."n-1" -> p."""
    confidence: float
    calibrated: bool
    """True only when the backend returns real probabilities (Jev)."""
    backend: str
    """The backend that produced this answer: "jev", "claude" or "stub"."""
    model: str
    request_id: str | None = None

    @model_validator(mode="after")
    def _confidence_in_range(self) -> Answer:
        if not 0.0 <= self.confidence <= 1.0:
            raise ValueError(f"confidence must be in [0, 1], got {self.confidence}")
        return self


class DecisionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answers: dict[str, Answer]
    usage: ModelUsage


# ------------------------------------------------------------------- protocol


@runtime_checkable
class DecisionModel(Protocol):
    name: str

    def ask(
        self,
        *,
        purpose: str,
        case_id: str,
        state: str | dict[str, Any],
        questions: dict[str, Question],
    ) -> DecisionResult: ...


Handler = Callable[[str | dict[str, Any], dict[str, Question]], dict[str, dict[str, float]]]
"""Stub handler: (state, questions) -> raw probabilities per question id."""

Verdict = Literal["yes", "no", "unsure"]


def yes_no_verdict(answer: Answer, *, yes_at: float, no_at: float) -> Verdict:
    """"yes" when p_yes >= yes_at, "no" when p_yes <= no_at, otherwise "unsure"."""
    if no_at >= yes_at:
        raise ValueError(f"no_at ({no_at}) must be below yes_at ({yes_at})")
    if answer.kind != "yes_no":
        raise ValueError(f"yes_no_verdict needs a yes_no answer, got {answer.kind!r}")
    p_yes = answer.probabilities["yes"]
    if p_yes >= yes_at:
        return "yes"
    if p_yes <= no_at:
        return "no"
    return "unsure"


# ----------------------------------------------------------------- confidence


def yes_no_confidence(p_yes: float) -> float:
    return _clamp(abs(p_yes - 0.5) * 2)


def choice_confidence(probabilities: list[float]) -> float:
    n = len(probabilities)
    return _clamp((max(probabilities) - 1 / n) / (1 - 1 / n))


def score_confidence(probabilities: list[float]) -> float:
    n = len(probabilities)
    m = probabilities.index(max(probabilities))
    spread = sum(p * abs(i - m) for i, p in enumerate(probabilities))
    mad_uniform = sum(abs(i - (n - 1) / 2) for i in range(n)) / n
    return _clamp(1 - spread / mad_uniform)


def _clamp(value: float) -> float:
    return min(1.0, max(0.0, value))


# ---------------------------------------------------------------- normalising


def normalise(question_id: str, question: Question, raw: Mapping[str, Any]) -> dict[str, float]:
    """Validate raw probabilities for one question and rescale them to sum to 1.

    Keys must be exactly the question's labels (for yes/no, "no" may be left out
    and is then ``1 - yes``). Every value must be a finite number in [0, 1] and
    the sum must be within ``SUM_TOLERANCE`` of 1. Anything else raises
    ``DecisionError``.
    """
    expected = labels_for(question)
    if not isinstance(raw, Mapping):
        raise DecisionError(f"{question_id}: probabilities must be an object")
    values = dict(raw)
    if isinstance(question, YesNo) and set(values) == {"yes"}:
        values["no"] = 1.0 - _probability(question_id, "yes", values["yes"])
    if set(values) != set(expected):
        missing = sorted(set(expected) - set(values))
        unknown = sorted(set(values) - set(expected))
        raise DecisionError(
            f"{question_id}: probability keys do not match the question"
            f" (missing {missing}, unknown {unknown})"
        )
    probs = {label: _probability(question_id, label, values[label]) for label in expected}
    total = sum(probs.values())
    if abs(total - 1.0) > SUM_TOLERANCE:
        raise DecisionError(f"{question_id}: probabilities sum to {total:.4f}, not 1")
    return {label: p / total for label, p in probs.items()}


def _probability(question_id: str, label: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise DecisionError(f"{question_id}: probability for {label!r} is not a number")
    p = float(value)
    if not math.isfinite(p) or not 0.0 <= p <= 1.0:
        raise DecisionError(f"{question_id}: probability for {label!r} is outside [0, 1]")
    return p


def build_answer(
    question_id: str,
    question: Question,
    raw: Mapping[str, Any],
    *,
    calibrated: bool,
    backend: str,
    model: str,
    request_id: str | None = None,
) -> Answer:
    """Turn raw probabilities into an ``Answer`` with value and confidence."""
    probs = normalise(question_id, question, raw)
    ordered = list(probs.values())
    value: str | float
    if isinstance(question, YesNo):
        p_yes = probs["yes"]
        value = "yes" if p_yes >= 0.5 else "no"
        confidence = yes_no_confidence(p_yes)
    elif isinstance(question, Choice):
        value = list(probs)[ordered.index(max(ordered))]
        confidence = choice_confidence(ordered)
    else:
        value = sum(i * p for i, p in enumerate(ordered))
        confidence = score_confidence(ordered)
    return Answer(
        question_id=question_id,
        kind=question.kind,
        value=value,
        probabilities=probs,
        confidence=confidence,
        calibrated=calibrated,
        backend=backend,
        model=model,
        request_id=request_id,
    )
