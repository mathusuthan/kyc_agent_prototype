"""JevDecisionModel over httpx.MockTransport: request shape, parsing, errors, retries, secrecy."""

from __future__ import annotations

import json
import logging

import httpx
import pytest

from agentz.decision import (
    Choice,
    DecisionError,
    DecisionUnavailable,
    JevDecisionModel,
    Score,
    YesNo,
)

KEY = "ts-test-key-DO-NOT-LEAK-12345"


class Recorder:
    """Mock transport handler that replays scripted responses and records requests."""

    def __init__(self, *responses: httpx.Response | Exception) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        item = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(item, Exception):
            raise item
        return item


def _model(recorder: Recorder, sleeps: list[float] | None = None, **kwargs) -> JevDecisionModel:
    record = sleeps if sleeps is not None else []
    return JevDecisionModel(
        api_key=KEY,
        transport=httpx.MockTransport(recorder),
        sleep=record.append,
        **kwargs,
    )


def _ok(answers: dict, *, model: str = "jev-1.16.0", request_id: str | None = "req-1",
        usage: dict | None = None) -> httpx.Response:
    headers = {"x-typesafe-request-id": request_id} if request_id else {}
    body = {
        "model": model,
        "answers": answers,
        "usage": usage if usage is not None else {"input_tokens": 1000, "output_tokens": 3},
    }
    return httpx.Response(200, json=body, headers=headers)


YES_NO = {"q": YesNo(instructions="Is it?", yes_means="Y", no_means="N")}
NOUL_ANSWER = {"q": {"type": "noul", "noul": 0.98}}


# ---------------------------------------------------------------- request body


def test_noul_request_bytes_and_headers():
    rec = Recorder(_ok(NOUL_ANSWER))
    _model(rec).ask(purpose="injection_screen", case_id="c1", state="hello", questions=YES_NO)
    (req,) = rec.requests
    assert req.method == "POST"
    assert str(req.url) == "https://api.typesafe.ai/v1/systemone"
    assert req.headers["authorization"] == f"Bearer {KEY}"
    assert req.headers["content-type"] == "application/json"
    assert req.content == (
        b'{"model":"jev-1.16.0","state":"hello","questions":{"q":{"type":"noul",'
        b'"instructions":"Is it?","criteria":{"true":"Y","false":"N"}}}}'
    )


def test_noul_without_criteria_omits_the_field():
    rec = Recorder(_ok(NOUL_ANSWER))
    _model(rec).ask(purpose="p", case_id="c", state="s",
                    questions={"q": YesNo(instructions="Is it?")})
    assert rec.requests[0].content == (
        b'{"model":"jev-1.16.0","state":"s","questions":{"q":{"type":"noul",'
        b'"instructions":"Is it?"}}}'
    )


def test_choice_request_bytes_keep_option_order_and_null():
    rec = Recorder(_ok({"c": {"type": "choice", "choice": "y", "confidence": 1.0,
                              "probabilities": {"y": 1.0, "x": 0.0}}}))
    questions = {"c": Choice(instructions="Pick", options={"y": "desc", "x": None})}
    _model(rec).ask(purpose="p", case_id="c", state={"name": "Ana", "n": 1}, questions=questions)
    assert rec.requests[0].content == (
        b'{"model":"jev-1.16.0","state":{"name":"Ana","n":1},"questions":{"c":{"type":"choice",'
        b'"instructions":"Pick","criteria":{"y":"desc","x":null}}}}'
    )


def test_score_request_bytes():
    rec = Recorder(_ok({"s": {"type": "score", "score": 1.48, "confidence": 0.28,
                              "legend": {"0": "low", "1": "mid", "2": "high"},
                              "probabilities": {"0": 0.0, "1": 0.52, "2": 0.48}}}))
    questions = {"s": Score(instructions="Rate", levels=["low", "mid", "high"])}
    _model(rec).ask(purpose="p", case_id="c", state="ünïcode", questions=questions)
    assert rec.requests[0].content == (
        '{"model":"jev-1.16.0","state":"ünïcode","questions":{"s":{"type":"score",'
        '"instructions":"Rate","criteria":["low","mid","high"]}}}'
    ).encode()


def test_all_questions_in_one_request_and_base_url_override():
    rec = Recorder(_ok({
        "a": {"type": "noul", "noul": 0.1},
        "b": {"type": "choice", "choice": "x", "probabilities": {"x": 0.7, "y": 0.3}},
    }))
    model = _model(rec, base_url="https://jev.example.test/")
    result = model.ask(purpose="p", case_id="c", state="s", questions={
        "a": YesNo(instructions="A?"),
        "b": Choice(instructions="B?", options={"x": None, "y": None}),
    })
    assert len(rec.requests) == 1
    assert str(rec.requests[0].url) == "https://jev.example.test/v1/systemone"
    assert set(result.answers) == {"a", "b"}


# --------------------------------------------------------------------- parsing


def test_parse_score_answer():
    rec = Recorder(_ok({"s": {"type": "score", "score": 1.48, "confidence": 0.28,
                              "probabilities": {"0": 0.0, "1": 0.52, "2": 0.48}}},
                       model="jev-1.16.0-server", usage={"input_tokens": 2_000_000,
                                                         "output_tokens": 5}))
    result = _model(rec).ask(purpose="p", case_id="c", state="s",
                             questions={"s": Score(instructions="R", levels=["a", "b", "c"])})
    a = result.answers["s"]
    assert a.value == pytest.approx(1.48)
    assert a.confidence == pytest.approx(0.28)
    assert a.calibrated is True
    assert a.backend == "jev"
    assert a.model == "jev-1.16.0-server"
    assert a.request_id == "req-1"
    assert result.usage.model == "jev-1.16.0-server"
    assert result.usage.input_tokens == 2_000_000
    assert result.usage.output_tokens == 5
    assert result.usage.cost_usd == pytest.approx(0.084)
    assert result.usage.calls == 1


def test_parse_noul_and_choice_answers():
    rec = Recorder(_ok({
        "y": {"type": "noul", "noul": 0.98},
        "c": {"type": "choice", "choice": "b", "confidence": 1.0,
              "probabilities": {"a": 0.0, "b": 1.0}},
    }, request_id=None))
    result = _model(rec, price_per_mtok_usd=0.021).ask(
        purpose="p", case_id="c", state="s",
        questions={"y": YesNo(instructions="Y?"),
                   "c": Choice(instructions="C?", options={"a": None, "b": None})},
    )
    assert result.answers["y"].probabilities == pytest.approx({"yes": 0.98, "no": 0.02})
    assert result.answers["y"].confidence == pytest.approx(0.96)
    assert result.answers["c"].value == "b"
    assert result.answers["c"].confidence == pytest.approx(1.0)
    assert result.answers["c"].request_id is None
    assert result.usage.cost_usd == pytest.approx(1000 * 0.021 / 1e6)


SCORE_Q = {"s": Score(instructions="R", levels=["a", "b"])}
CHOICE_Q = {"c": Choice(instructions="C?", options={"a": None, "b": None})}


@pytest.mark.parametrize(
    ("questions", "answers"),
    [
        (YES_NO, {}),  # missing key
        (YES_NO, {**NOUL_ANSWER, "extra": {"type": "noul", "noul": 0.5}}),  # unknown key
        (YES_NO, {"q": {"type": "choice", "noul": 0.5}}),  # wrong type
        (YES_NO, {"q": {"type": "noul", "noul": 1.2}}),  # out of range
        (YES_NO, {"q": {"type": "noul", "noul": "0.9"}}),  # not a number
        (YES_NO, {"q": {"type": "noul"}}),
        (YES_NO, {"q": 0.9}),
        (SCORE_Q, {"s": {"type": "score", "probabilities": {"1": 0.5, "2": 0.5}}}),
        (SCORE_Q, {"s": {"type": "score", "probabilities": {"0": 0.9, "1": 0.9}}}),
        (SCORE_Q, {"s": {"type": "score", "probabilities": {"0": 0.5, "1": 0.5, "2": 0}}}),
        (SCORE_Q, {"s": {"type": "score", "score": "high",
                         "probabilities": {"0": 0.5, "1": 0.5}}}),
        (CHOICE_Q, {"c": {"type": "choice", "choice": "z", "probabilities": {"a": 1, "b": 0}}}),
        (CHOICE_Q, {"c": {"type": "choice", "choice": "a", "probabilities": {"a": 1}}}),
        (CHOICE_Q, {"c": {"type": "choice", "choice": "a",
                          "probabilities": {"a": 0.2, "b": 0.8}}}),  # choice not argmax
        (CHOICE_Q, {"c": {"type": "choice", "choice": "a",
                          "probabilities": {"a": 1, "b": 0, "c": 0}}}),
    ],
)
def test_invalid_answers_rejected(questions, answers):
    rec = Recorder(_ok(answers))
    with pytest.raises(DecisionError) as info:
        _model(rec).ask(purpose="p", case_id="c", state="s", questions=questions)
    assert not isinstance(info.value, DecisionUnavailable)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, content=b"not json"),
        httpx.Response(200, json=[1, 2]),
        httpx.Response(200, json={"answers": NOUL_ANSWER, "usage": {"input_tokens": 1,
                                                                   "output_tokens": 0}}),
        httpx.Response(200, json={"model": "jev-1.16.0", "answers": NOUL_ANSWER}),
        httpx.Response(200, json={"model": "jev-1.16.0", "answers": NOUL_ANSWER,
                                  "usage": {"input_tokens": -1, "output_tokens": 0}}),
    ],
)
def test_malformed_envelopes_rejected(response):
    with pytest.raises(DecisionError):
        _model(Recorder(response)).ask(purpose="p", case_id="c", state="s", questions=YES_NO)


def test_unserialisable_state_is_a_decision_error():
    rec = Recorder(_ok(NOUL_ANSWER))
    with pytest.raises(DecisionError, match="JSON"):
        _model(rec).ask(purpose="p", case_id="c", state={"x": object()}, questions=YES_NO)
    assert rec.requests == []


# ---------------------------------------------------------------------- errors


@pytest.mark.parametrize("status", [400, 401, 413, 415, 422])
def test_client_errors_are_never_retried(status):
    rec = Recorder(httpx.Response(status, json={"detail": "nope"}))
    sleeps: list[float] = []
    with pytest.raises(DecisionError):
        _model(rec, sleeps).ask(purpose="p", case_id="c", state="s", questions=YES_NO)
    assert len(rec.requests) == 1
    assert sleeps == []


def test_401_is_unavailable_and_names_the_env_var():
    rec = Recorder(httpx.Response(401, json={"detail": "bad key"}))
    with pytest.raises(DecisionUnavailable, match="TYPESAFE_API_KEY"):
        _model(rec).ask(purpose="p", case_id="c", state="s", questions=YES_NO)


def test_400_max_tokens_exceeded_says_state_too_long():
    rec = Recorder(httpx.Response(400, json={"detail": "max_tokens_exceeded"}))
    with pytest.raises(DecisionError, match="state is too long") as info:
        _model(rec).ask(purpose="p", case_id="c", state="s", questions=YES_NO)
    assert not isinstance(info.value, DecisionUnavailable)


def test_422_message_has_status_and_detail():
    detail = [{"loc": ["body", "questions"], "msg": "field required", "type": "missing"}]
    rec = Recorder(httpx.Response(422, json={"detail": detail},
                                  headers={"x-typesafe-request-id": "req-422"}))
    with pytest.raises(DecisionError) as info:
        _model(rec).ask(purpose="p", case_id="c", state="s", questions=YES_NO)
    message = str(info.value)
    assert "422" in message and "field required" in message and "req-422" in message


# --------------------------------------------------------------------- retries


@pytest.mark.parametrize("status", [408, 429, 500, 503, 529])
def test_retryable_status_then_success(status):
    rec = Recorder(httpx.Response(status), httpx.Response(status), _ok(NOUL_ANSWER))
    sleeps: list[float] = []
    result = _model(rec, sleeps, backoff_base_s=0.5).ask(
        purpose="p", case_id="c", state="s", questions=YES_NO
    )
    assert result.answers["q"].value == "yes"
    assert len(rec.requests) == 3
    assert sleeps == [0.5, 1.0]


def test_retries_capped_then_unavailable():
    rec = Recorder(httpx.Response(529))
    sleeps: list[float] = []
    with pytest.raises(DecisionUnavailable, match="529"):
        _model(rec, sleeps, max_retries=3, backoff_base_s=1.0, backoff_max_s=3.0).ask(
            purpose="p", case_id="c", state="s", questions=YES_NO
        )
    assert len(rec.requests) == 4
    assert sleeps == [1.0, 2.0, 3.0]


def test_retry_after_is_honoured():
    rec = Recorder(httpx.Response(429, headers={"retry-after": "7"}), _ok(NOUL_ANSWER))
    sleeps: list[float] = []
    _model(rec, sleeps).ask(purpose="p", case_id="c", state="s", questions=YES_NO)
    assert sleeps == [7.0]


def test_retry_after_above_limit_gives_up_without_sleeping():
    rec = Recorder(httpx.Response(429, headers={"retry-after": "3600"}), _ok(NOUL_ANSWER))
    sleeps: list[float] = []
    with pytest.raises(DecisionUnavailable, match="retry-after"):
        _model(rec, sleeps, retry_after_max_s=60).ask(
            purpose="p", case_id="c", state="s", questions=YES_NO
        )
    assert sleeps == [] and len(rec.requests) == 1


@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError("refused"), httpx.ReadTimeout("slow"), httpx.ConnectTimeout("slow")],
)
def test_connection_errors_and_timeouts_are_retried(error):
    rec = Recorder(error, _ok(NOUL_ANSWER))
    sleeps: list[float] = []
    _model(rec, sleeps).ask(purpose="p", case_id="c", state="s", questions=YES_NO)
    assert len(rec.requests) == 2 and len(sleeps) == 1


def test_persistent_connection_error_is_unavailable():
    rec = Recorder(httpx.ConnectError("refused"))
    with pytest.raises(DecisionUnavailable, match="unreachable"):
        _model(rec, max_retries=2).ask(purpose="p", case_id="c", state="s", questions=YES_NO)
    assert len(rec.requests) == 3


# -------------------------------------------------------------------- secrecy


def test_key_never_leaks(caplog):
    caplog.set_level(logging.DEBUG)
    leaky = json.dumps({"detail": f"invalid header Bearer {KEY}"})
    cases = [
        Recorder(httpx.Response(401, json={"detail": f"bad key {KEY}"})),
        Recorder(httpx.Response(400, content=leaky.encode())),
        Recorder(httpx.Response(422, content=leaky.encode())),
        Recorder(httpx.Response(503, content=leaky.encode())),
        Recorder(httpx.ConnectError(f"boom {KEY}")),
        Recorder(httpx.Response(200, content=leaky.encode())),
    ]
    texts: list[str] = []
    for rec in cases:
        model = _model(rec, max_retries=1)
        texts += [repr(model), str(model)]
        with pytest.raises(DecisionError) as info:
            model.ask(purpose="p", case_id="c", state="s", questions=YES_NO)
        exc: BaseException | None = info.value
        while exc is not None:
            texts += [str(exc), repr(exc)]
            exc = exc.__cause__ or exc.__context__
    ok = _model(Recorder(_ok(NOUL_ANSWER))).ask(
        purpose="p", case_id="c", state="s", questions=YES_NO
    )
    texts += [ok.model_dump_json(), repr(ok)]
    texts += [r.getMessage() for r in caplog.records]
    assert all(KEY not in text for text in texts)


# ------------------------------------------------------------------ construction


@pytest.mark.parametrize("alias", ["jev-latest", "jev-preview"])
def test_moving_aliases_refused(alias):
    with pytest.raises(ValueError, match="pin"):
        JevDecisionModel(api_key=KEY, model=alias)


def test_empty_key_refused():
    with pytest.raises(DecisionUnavailable, match="TYPESAFE_API_KEY"):
        JevDecisionModel(api_key="  ")
