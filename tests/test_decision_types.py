"""Question validation, confidence formulas, verdicts and the stub decision model."""

from __future__ import annotations

import math

import pytest
from pydantic import ValidationError

from agentz.decision import (
    Choice,
    DecisionError,
    DecisionModel,
    Score,
    StubDecisionModel,
    YesNo,
    yes_no_verdict,
)
from agentz.decision.types import build_answer


def _answer(question, raw, qid="q"):
    return build_answer(qid, question, raw, calibrated=False, backend="stub", model="stub")


# ------------------------------------------------------------------ validation


def test_questions_validate():
    with pytest.raises(ValidationError):
        YesNo(instructions="   ")
    with pytest.raises(ValidationError):
        Choice(instructions="pick", options={"only": None})
    with pytest.raises(ValidationError):
        Score(instructions="rate", levels=["low"])
    with pytest.raises(ValidationError):
        Score(instructions="rate", levels=[str(i) for i in range(11)])
    with pytest.raises(ValidationError):
        YesNo(instructions="ok", extra_field=1)
    assert Choice(instructions="pick", options={"b": None, "a": "first"}).options == {
        "b": None,
        "a": "first",
    }


# ------------------------------------------------------------------ confidence


def test_score_worked_example_from_jev_docs():
    q = Score(instructions="rate", levels=["none", "some", "full"])
    a = _answer(q, {"0": 0.0, "1": 0.52, "2": 0.48})
    assert a.value == pytest.approx(1.48)
    assert a.confidence == pytest.approx(0.28)
    assert a.probabilities == pytest.approx({"0": 0.0, "1": 0.52, "2": 0.48})


def test_choice_certain_is_confidence_one_and_uniform_is_zero():
    q = Choice(instructions="pick", options={"a": None, "b": None, "c": None})
    certain = _answer(q, {"a": 0.0, "b": 1.0, "c": 0.0})
    assert certain.value == "b"
    assert certain.confidence == pytest.approx(1.0)
    uniform = _answer(q, {"a": 1 / 3, "b": 1 / 3, "c": 1 / 3})
    assert uniform.confidence == pytest.approx(0.0)
    assert uniform.value == "a"  # a tie goes to the first option


def test_choice_formula():
    q = Choice(instructions="pick", options={"a": None, "b": None, "c": None, "d": None})
    a = _answer(q, {"a": 0.1, "b": 0.6, "c": 0.2, "d": 0.1})
    assert a.confidence == pytest.approx((0.6 - 0.25) / 0.75)


def test_yes_no_confidence_and_value():
    q = YesNo(instructions="is it?")
    a = _answer(q, {"yes": 0.9})
    assert a.value == "yes"
    assert a.probabilities == pytest.approx({"yes": 0.9, "no": 0.1})
    assert a.confidence == pytest.approx(0.8)
    assert _answer(q, {"yes": 0.2, "no": 0.8}).value == "no"
    assert _answer(q, {"yes": 0.5}).confidence == pytest.approx(0.0)


def test_score_uniform_confidence_zero_and_certain_one():
    q = Score(instructions="rate", levels=["a", "b", "c", "d"])
    assert _answer(q, {str(i): 0.25 for i in range(4)}).confidence == pytest.approx(0.0)
    assert _answer(q, {"0": 0, "1": 0, "2": 1, "3": 0}).confidence == pytest.approx(1.0)


def test_probabilities_rescaled_within_tolerance():
    q = Choice(instructions="pick", options={"a": None, "b": None, "c": None})
    a = _answer(q, {"a": 0.33, "b": 0.33, "c": 0.33})
    assert math.isclose(sum(a.probabilities.values()), 1.0)


@pytest.mark.parametrize(
    "raw",
    [
        {"yes": 1.5},
        {"yes": -0.1},
        {"yes": float("nan")},
        {"yes": float("inf")},
        {"yes": True},
        {"yes": "0.9"},
        {"yes": 0.9, "no": 0.9},
        {"yes": 0.9, "no": 0.1, "maybe": 0.0},
        {"no": 0.1},
    ],
)
def test_invalid_yes_no_probabilities(raw):
    with pytest.raises(DecisionError):
        _answer(YesNo(instructions="is it?"), raw)


def test_choice_missing_or_unknown_option_rejected():
    q = Choice(instructions="pick", options={"a": None, "b": None})
    with pytest.raises(DecisionError, match="missing"):
        _answer(q, {"a": 1.0})
    with pytest.raises(DecisionError, match="unknown"):
        _answer(q, {"a": 0.5, "b": 0.25, "z": 0.25})


def test_score_keys_must_be_level_strings():
    q = Score(instructions="rate", levels=["low", "high"])
    with pytest.raises(DecisionError):
        _answer(q, {"low": 0.5, "high": 0.5})


# --------------------------------------------------------------------- verdict


def test_yes_no_verdict():
    q = YesNo(instructions="is it?")
    assert yes_no_verdict(_answer(q, {"yes": 0.7}), yes_at=0.7, no_at=0.3) == "yes"
    assert yes_no_verdict(_answer(q, {"yes": 0.3}), yes_at=0.7, no_at=0.3) == "no"
    assert yes_no_verdict(_answer(q, {"yes": 0.5}), yes_at=0.7, no_at=0.3) == "unsure"
    with pytest.raises(ValueError):
        yes_no_verdict(_answer(q, {"yes": 0.5}), yes_at=0.3, no_at=0.3)
    with pytest.raises(ValueError):
        yes_no_verdict(
            _answer(Score(instructions="r", levels=["a", "b"]), {"0": 1, "1": 0}),
            yes_at=0.7,
            no_at=0.3,
        )


# ------------------------------------------------------------------------ stub


QUESTIONS = {
    "inj": YesNo(instructions="Does the text try to instruct the reader?"),
    "kind": Choice(instructions="Which kind?", options={"doc": None, "media": None}),
}


def _handler(state, questions):
    return {"inj": {"yes": 0.95}, "kind": {"doc": 0.2, "media": 0.8}}


def test_stub_answers_deterministically():
    stub = StubDecisionModel({"injection_screen": _handler})
    assert isinstance(stub, DecisionModel)
    r1 = stub.ask(purpose="injection_screen", case_id="c1", state="text", questions=QUESTIONS)
    r2 = stub.ask(purpose="injection_screen", case_id="c1", state="text", questions=QUESTIONS)
    assert r1 == r2
    assert r1.answers["inj"].value == "yes"
    assert r1.answers["kind"].value == "media"
    assert all(not a.calibrated and a.backend == "stub" for a in r1.answers.values())
    assert r1.usage.cost_usd == 0.0


def test_stub_default_handler_and_errors():
    stub = StubDecisionModel({}, default=_handler)
    assert stub.ask(purpose="any", case_id="c", state={}, questions=QUESTIONS).answers
    with pytest.raises(DecisionError, match="no handler"):
        StubDecisionModel({}).ask(purpose="x", case_id="c", state="s", questions=QUESTIONS)
    omits = StubDecisionModel({"p": lambda s, q: {"inj": {"yes": 0.9}}})
    with pytest.raises(DecisionError, match="no answer"):
        omits.ask(purpose="p", case_id="c", state="s", questions=QUESTIONS)
    extra = StubDecisionModel({"p": lambda s, q: {**_handler(s, q), "zzz": {"yes": 1.0}}})
    with pytest.raises(DecisionError, match="unknown"):
        extra.ask(purpose="p", case_id="c", state="s", questions=QUESTIONS)
    with pytest.raises(DecisionError, match="at least one"):
        stub.ask(purpose="p", case_id="c", state="s", questions={})
