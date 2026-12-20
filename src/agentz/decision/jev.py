"""Decision model backed by TypeSafe Jev (``POST /v1/systemone``) over raw HTTP.

Jev returns real probabilities (``calibrated=True``). Only facts from the Jev
API notes are relied on: request and response shapes, status codes, the
``retry-after`` header on 429 and the ``x-typesafe-request-id`` header.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Callable, Mapping
from typing import Any

import httpx
from pydantic import SecretStr

from agentz.decision.types import (
    Choice,
    DecisionError,
    DecisionResult,
    DecisionUnavailable,
    Question,
    YesNo,
    build_answer,
    labels_for,
    validate_questions,
)
from agentz.models import ModelUsage

__all__ = ["DEFAULT_BASE_URL", "DEFAULT_MODEL", "MOVING_ALIASES", "JevDecisionModel"]

DEFAULT_BASE_URL = "https://api.typesafe.ai"
DEFAULT_MODEL = "jev-1.16.0"
DEFAULT_PRICE_PER_MTOK_USD = 0.042
MOVING_ALIASES = frozenset({"jev-latest", "jev-preview"})
REQUEST_ID_HEADER = "x-typesafe-request-id"

_RETRYABLE_STATUS = {408, 429}
_RETRYABLE_ERRORS = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)
_DETAIL_MAX_CHARS = 500

log = logging.getLogger(__name__)


class JevDecisionModel:
    """Typed questions answered by Jev. Every question of one ``ask`` goes in one request.

    ``max_retries`` counts retries after the first attempt. Retries happen only on
    408, 429, 5xx (including 529), connection errors and timeouts, with
    exponential backoff ``backoff_base_s * 2**(retry-1)`` capped at
    ``backoff_max_s``. A ``retry-after`` header (seconds) replaces the backoff
    delay; one above ``retry_after_max_s`` ends the retries at once.
    """

    name = "jev"

    def __init__(
        self,
        *,
        api_key: str | SecretStr,
        model: str = DEFAULT_MODEL,
        base_url: str = DEFAULT_BASE_URL,
        timeout_s: float = 30.0,
        max_retries: int = 3,
        price_per_mtok_usd: float = DEFAULT_PRICE_PER_MTOK_USD,
        backoff_base_s: float = 0.5,
        backoff_max_s: float = 8.0,
        retry_after_max_s: float = 60.0,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        key = api_key if isinstance(api_key, SecretStr) else SecretStr(api_key)
        if not key.get_secret_value().strip():
            raise DecisionUnavailable("Jev API key is empty; set TYPESAFE_API_KEY")
        if model in MOVING_ALIASES:
            raise ValueError(
                f"Jev model {model!r} is a moving alias; pin a version such as"
                f" {DEFAULT_MODEL!r}, because thresholds are calibrated per version"
            )
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        self._key = key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.max_retries = max_retries
        self.price_per_mtok_usd = price_per_mtok_usd
        self.backoff_base_s = backoff_base_s
        self.backoff_max_s = backoff_max_s
        self.retry_after_max_s = retry_after_max_s
        self._sleep = sleep
        self._client = httpx.Client(timeout=httpx.Timeout(timeout_s), transport=transport)

    def __repr__(self) -> str:
        return f"JevDecisionModel(model={self.model!r}, base_url={self.base_url!r})"

    def close(self) -> None:
        self._client.close()

    # ------------------------------------------------------------------ public

    def ask(
        self,
        *,
        purpose: str,
        case_id: str,
        state: str | dict[str, Any],
        questions: dict[str, Question],
    ) -> DecisionResult:
        validate_questions(questions)
        body = self.request_body(state, questions)
        response = self._post(body)
        return self._parse(response, questions)

    def request_body(self, state: str | dict[str, Any], questions: dict[str, Question]) -> bytes:
        """The exact request bytes: ``model``, the caller's ``state`` as given, ``questions``."""
        payload = {
            "model": self.model,
            "state": state,
            "questions": {qid: _question_json(q) for qid, q in questions.items()},
        }
        try:
            text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise DecisionError(f"state is not JSON-serialisable: {exc}") from None
        return text.encode("utf-8")

    # --------------------------------------------------------------- transport

    def _post(self, body: bytes) -> httpx.Response:
        url = f"{self.base_url}/v1/systemone"
        headers = {
            "Authorization": f"Bearer {self._key.get_secret_value()}",
            "Content-Type": "application/json",
        }
        attempts = self.max_retries + 1
        for attempt in range(1, attempts + 1):
            last = attempt == attempts
            response, error = self._send(url, body, headers)
            if response is None:
                # Raised outside the except block so no exception chain keeps the
                # request object (and its Authorization header) alive.
                if last:
                    raise DecisionUnavailable(
                        f"Jev unreachable after {attempts} attempts ({error})"
                    )
                self._wait(attempt, None, error)
                continue
            status = response.status_code
            if status == 200:
                return response
            if status in _RETRYABLE_STATUS or status >= 500:
                retry_after = _retry_after_seconds(response)
                if retry_after is not None and retry_after > self.retry_after_max_s:
                    raise DecisionUnavailable(
                        f"Jev returned HTTP {status} with retry-after {retry_after:g}s,"
                        f" above the {self.retry_after_max_s:g}s limit"
                        f"{self._request_id_note(response)}"
                    )
                if last:
                    raise DecisionUnavailable(
                        f"Jev returned HTTP {status} after {attempts} attempts"
                        f"{self._request_id_note(response)}"
                    )
                self._wait(attempt, retry_after, f"HTTP {status}")
                continue
            raise self._client_error(response)
        raise AssertionError("unreachable")  # pragma: no cover

    def _send(
        self, url: str, body: bytes, headers: dict[str, str]
    ) -> tuple[httpx.Response | None, str]:
        """One attempt: the response, or None and the name of the transport error."""
        try:
            return self._client.post(url, content=body, headers=headers), ""
        except _RETRYABLE_ERRORS as exc:
            return None, type(exc).__name__

    def _wait(self, attempt: int, retry_after: float | None, reason: str) -> None:
        delay = (
            retry_after
            if retry_after is not None
            else min(self.backoff_max_s, self.backoff_base_s * 2 ** (attempt - 1))
        )
        log.warning("jev attempt %d failed (%s); retrying in %.2fs", attempt, reason, delay)
        self._sleep(delay)

    def _client_error(self, response: httpx.Response) -> DecisionError:
        status = response.status_code
        note = self._request_id_note(response)
        if status == 401:
            return DecisionUnavailable(
                f"Jev rejected the API key (HTTP 401); check TYPESAFE_API_KEY{note}"
            )
        detail = self._scrub(_detail(response))
        if status == 400 and "max_tokens_exceeded" in response.text:
            return DecisionError(
                f"Jev rejected the request: the state is too long for the model's token"
                f" limit (HTTP 400 max_tokens_exceeded){note}"
            )
        return DecisionError(f"Jev rejected the request (HTTP {status}): {detail}{note}")

    def _scrub(self, text: str) -> str:
        secret = self._key.get_secret_value()
        return text.replace(secret, "[REDACTED]") if secret else text

    @staticmethod
    def _request_id_note(response: httpx.Response) -> str:
        request_id = response.headers.get(REQUEST_ID_HEADER)
        return f" [request id {request_id}]" if request_id else ""

    # ----------------------------------------------------------------- parsing

    def _parse(self, response: httpx.Response, questions: dict[str, Question]) -> DecisionResult:
        request_id = response.headers.get(REQUEST_ID_HEADER)
        note = self._request_id_note(response)
        try:
            data = response.json()
        except ValueError:
            raise DecisionError(f"Jev returned a body that is not JSON{note}") from None
        if not isinstance(data, dict):
            raise DecisionError(f"Jev response is not an object{note}")
        model = data.get("model")
        if not isinstance(model, str) or not model:
            raise DecisionError(f"Jev response has no model id{note}")
        answers_json = data.get("answers")
        if not isinstance(answers_json, dict):
            raise DecisionError(f"Jev response has no answers object{note}")
        if set(answers_json) != set(questions):
            missing = sorted(set(questions) - set(answers_json))
            unknown = sorted(set(answers_json) - set(questions))
            raise DecisionError(
                f"Jev answer keys do not match the questions"
                f" (missing {missing}, unknown {unknown}){note}"
            )
        usage = _usage(data.get("usage"), model, self.price_per_mtok_usd, note)
        answers = {
            qid: build_answer(
                qid,
                question,
                _raw_probabilities(qid, question, answers_json[qid], note),
                calibrated=True,
                backend="jev",
                model=model,
                request_id=request_id,
            )
            for qid, question in questions.items()
        }
        return DecisionResult(answers=answers, usage=usage)


# --------------------------------------------------------------------- helpers


def _question_json(question: Question) -> dict[str, Any]:
    if isinstance(question, YesNo):
        out: dict[str, Any] = {"type": "noul", "instructions": question.instructions}
        criteria = {
            key: value
            for key, value in (("true", question.yes_means), ("false", question.no_means))
            if value is not None
        }
        if criteria:
            out["criteria"] = criteria
        return out
    criteria = dict(question.options) if isinstance(question, Choice) else list(question.levels)
    return {
        "type": _JEV_TYPE[question.kind],
        "instructions": question.instructions,
        "criteria": criteria,
    }


_JEV_TYPE = {"yes_no": "noul", "choice": "choice", "score": "score"}


def _raw_probabilities(
    qid: str, question: Question, answer: Any, note: str
) -> Mapping[str, Any]:
    if not isinstance(answer, dict):
        raise DecisionError(f"Jev answer {qid!r} is not an object{note}")
    expected_type = _JEV_TYPE[question.kind]
    if answer.get("type") != expected_type:
        raise DecisionError(
            f"Jev answer {qid!r} has type {answer.get('type')!r}, expected {expected_type!r}{note}"
        )
    if isinstance(question, YesNo):
        p_yes = answer.get("noul")
        if not _is_number(p_yes):
            raise DecisionError(f"Jev answer {qid!r} has no numeric 'noul'{note}")
        return {"yes": p_yes}
    for field in ("confidence", "score"):
        if field in answer and not _is_number(answer[field]):
            raise DecisionError(f"Jev answer {qid!r} field {field!r} is not a number{note}")
    probabilities = answer.get("probabilities")
    if not isinstance(probabilities, dict):
        raise DecisionError(f"Jev answer {qid!r} has no probabilities object{note}")
    if isinstance(question, Choice):
        choice = answer.get("choice")
        if choice not in question.options:
            raise DecisionError(f"Jev answer {qid!r} chose an unknown option{note}")
        values = [p for p in probabilities.values() if _is_number(p)]
        if values and _is_number(probabilities.get(choice)) and probabilities[choice] < max(values):
            raise DecisionError(
                f"Jev answer {qid!r} chose an option that is not the most probable{note}"
            )
    elif set(probabilities) != set(labels_for(question)):
        raise DecisionError(
            f"Jev answer {qid!r} probability keys must be level numbers as strings"
            f" {labels_for(question)}{note}"
        )
    return probabilities


def _usage(usage: Any, model: str, price_per_mtok_usd: float, note: str) -> ModelUsage:
    if not isinstance(usage, dict):
        raise DecisionError(f"Jev response has no usage object{note}")
    tokens = {}
    for field in ("input_tokens", "output_tokens"):
        value = usage.get(field)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise DecisionError(f"Jev usage.{field} is not a non-negative integer{note}")
        tokens[field] = value
    return ModelUsage(
        model=model,
        vendor="TypeSafe Jev",
        input_tokens=tokens["input_tokens"],
        output_tokens=tokens["output_tokens"],
        cost_usd=tokens["input_tokens"] * price_per_mtok_usd / 1_000_000,
        calls=1,
    )


def _is_number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _retry_after_seconds(response: httpx.Response) -> float | None:
    """``retry-after`` as seconds; an absent or non-numeric value (e.g. a date) gives None."""
    raw = response.headers.get("retry-after")
    if raw is None:
        return None
    try:
        seconds = float(raw.strip())
    except ValueError:
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _detail(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return response.text[:_DETAIL_MAX_CHARS] or "(empty body)"
    if isinstance(data, dict) and "detail" in data:
        detail = data["detail"]
        text = detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
    else:
        text = json.dumps(data, ensure_ascii=False)
    return text[:_DETAIL_MAX_CHARS]
