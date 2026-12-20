"""CascadeDecisionModel: acceptance rules, blind fallback, batching and counts."""

from __future__ import annotations

from typing import Any

import pytest

from agentz.decision import (
    CascadeDecisionModel,
    Choice,
    DecisionError,
    DecisionResult,
    DecisionUnavailable,
    Question,
    Score,
    StubDecisionModel,
    YesNo,
)
from agentz.models import ModelUsage

QUESTIONS: dict[str, Question] = {
    "sure_yes": YesNo(instructions="A?"),
    "unsure_yes": YesNo(instructions="B?"),
    "sure_choice": Choice(instructions="C?", options={"a": None, "b": None}),
    "unsure_score": Score(instructions="D?", levels=["l", "m", "h"]),
}

PRIMARY_RAW = {
    "sure_yes": {"yes": 0.95},
    "unsure_yes": {"yes": 0.55},
    "sure_choice": {"a": 0.9, "b": 0.1},
    "unsure_score": {"0": 0.34, "1": 0.33, "2": 0.33},
}


class Spy:
    """Wraps a decision model and records exactly what it was asked."""

    def __init__(self, inner: Any, name: str) -> None:
        self.inner = inner
        self.name = name
        self.calls: list[dict[str, Any]] = []

    def ask(self, *, purpose, case_id, state, questions) -> DecisionResult:
        self.calls.append(
            {"purpose": purpose, "case_id": case_id, "state": state, "questions": questions}
        )
        result = self.inner.ask(purpose=purpose, case_id=case_id, state=state, questions=questions)
        usage = ModelUsage(model=self.name, input_tokens=10, calls=1, cost_usd=0.01)
        return DecisionResult(answers=result.answers, usage=usage)


class Down:
    name = "down"

    def ask(self, **kwargs: Any) -> DecisionResult:
        raise DecisionUnavailable("primary down")


def _primary() -> Spy:
    return Spy(StubDecisionModel({}, default=lambda s, q: {k: PRIMARY_RAW[k] for k in q}),
               "primary")


def _fallback() -> Spy:
    def answer(state, questions):
        out = {}
        for qid, q in questions.items():
            if isinstance(q, YesNo):
                out[qid] = {"yes": 0.05}
            elif isinstance(q, Score):
                out[qid] = {"0": 0.0, "1": 0.0, "2": 1.0}
            else:
                out[qid] = {name: 1 / len(q.options) for name in q.options}
        return out

    return Spy(StubDecisionModel({}, default=answer), "fallback")


def _cascade(primary, fallback, **kw) -> CascadeDecisionModel:
    return CascadeDecisionModel(primary, fallback, yes_at=0.7, no_at=0.3, min_confidence=0.5, **kw)


STATE = {"text": "applicant text", "facts": {"age": 41}}


def test_confident_kept_unsure_escalated_blind_in_one_batch():
    primary, fallback = _primary(), _fallback()
    cascade = _cascade(primary, fallback)
    result = cascade.ask(purpose="grounding", case_id="c1", state=STATE, questions=QUESTIONS)

    assert len(fallback.calls) == 1
    (call,) = fallback.calls
    # Blind: same purpose, case, state object and question objects; nothing from the primary.
    assert call["purpose"] == "grounding" and call["case_id"] == "c1"
    assert call["state"] is STATE and call["state"] == {"text": "applicant text",
                                                        "facts": {"age": 41}}
    assert call["questions"] == {"unsure_yes": QUESTIONS["unsure_yes"],
                                 "unsure_score": QUESTIONS["unsure_score"]}
    assert all(call["questions"][k] is QUESTIONS[k] for k in call["questions"])
    assert "0.55" not in repr(call) and "primary" not in repr(call)

    a = result.answers
    assert list(a) == list(QUESTIONS)
    assert a["sure_yes"].probabilities["yes"] == pytest.approx(0.95)
    assert a["unsure_yes"].value == "no"
    assert a["unsure_score"].value == pytest.approx(2.0)
    assert result.usage.calls == 2 and result.usage.cost_usd == pytest.approx(0.02)

    stats = cascade.stats
    assert (stats.asked, stats.accepted, stats.escalated) == (4, 2, 2)
    assert stats.escalation_rate == pytest.approx(0.5)


def test_answer_records_which_backend_answered():
    jevish = StubDecisionModel({}, default=lambda s, q: {k: PRIMARY_RAW[k] for k in q})
    result = _cascade(jevish, _fallback()).ask(
        purpose="p", case_id="c", state="s", questions=QUESTIONS
    )
    # Both are stubs here; the record is the answer's own backend/model fields.
    assert {a.backend for a in result.answers.values()} == {"stub"}

    class Renamed(Spy):
        def ask(self, **kw):
            r = super().ask(**kw)
            return DecisionResult(
                answers={k: v.model_copy(update={"backend": "jev"}) for k, v in r.answers.items()},
                usage=r.usage,
            )

    result = _cascade(Renamed(jevish, "jev"), _fallback()).ask(
        purpose="p", case_id="c", state="s", questions=QUESTIONS
    )
    assert result.answers["sure_yes"].backend == "jev"
    assert result.answers["unsure_yes"].backend == "stub"


def test_all_confident_never_calls_fallback():
    primary, fallback = _primary(), _fallback()
    cascade = _cascade(primary, fallback)
    qs = {k: QUESTIONS[k] for k in ("sure_yes", "sure_choice")}
    cascade.ask(purpose="p", case_id="c", state="s", questions=qs)
    assert fallback.calls == []
    assert cascade.stats.accepted == 2 and cascade.stats.escalated == 0


def test_no_fallback_returns_unsure_as_is():
    cascade = _cascade(_primary(), None)
    result = cascade.ask(purpose="p", case_id="c", state="s", questions=QUESTIONS)
    assert result.answers["unsure_yes"].probabilities["yes"] == pytest.approx(0.55)
    assert (cascade.stats.accepted, cascade.stats.kept_unsure) == (2, 2)


def test_unavailable_reraised_by_default():
    fallback = _fallback()
    with pytest.raises(DecisionUnavailable):
        _cascade(Down(), fallback).ask(purpose="p", case_id="c", state="s", questions=QUESTIONS)
    assert fallback.calls == []


def test_unavailable_rerouted_only_when_explicit_and_counted():
    fallback = _fallback()
    cascade = _cascade(Down(), fallback, fallback_on_unavailable=True)
    result = cascade.ask(purpose="p", case_id="c", state="s", questions=QUESTIONS)
    assert set(result.answers) == set(QUESTIONS)
    assert fallback.calls[0]["questions"] == QUESTIONS
    s = cascade.stats
    assert (s.asked, s.unavailable_events, s.unavailable_rerouted, s.escalated) == (4, 1, 4, 0)


def test_construction_checks():
    with pytest.raises(ValueError):
        CascadeDecisionModel(_primary(), None, yes_at=0.3, no_at=0.3, min_confidence=0.5)
    with pytest.raises(ValueError):
        CascadeDecisionModel(_primary(), None, yes_at=0.7, no_at=0.3, min_confidence=1.5)
    with pytest.raises(ValueError):
        CascadeDecisionModel(_primary(), None, yes_at=0.7, no_at=0.3, min_confidence=0.5,
                             fallback_on_unavailable=True)


def test_fallback_missing_answers_is_an_error():
    lazy = StubDecisionModel({}, default=lambda s, q: {k: {"yes": 0.9} for k in q})

    class Partial:
        name = "partial"

        def ask(self, **kw):
            r = lazy.ask(**kw)
            return DecisionResult(answers={}, usage=r.usage)

    qs = {"unsure_yes": QUESTIONS["unsure_yes"]}
    with pytest.raises(DecisionError, match="partial"):
        _cascade(_primary(), Partial()).ask(purpose="p", case_id="c", state="s", questions=qs)
