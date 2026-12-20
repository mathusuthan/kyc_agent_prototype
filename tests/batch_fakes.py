"""A fake Message Batches client with the documented result shapes. No network.

Results are built with the SDK's own types (``MessageBatchIndividualResponse``),
so succeeded / errored / canceled / expired lines have exactly the shapes the
real ``client.messages.batches.results()`` yields.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from anthropic.types.messages import MessageBatch, MessageBatchIndividualResponse

CUSTOM_ID = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
FORBIDDEN_PARAMS = {"stream", "speed", "fallbacks"}


def instance(schema: dict[str, Any], defs: dict[str, Any] | None = None) -> Any:
    """A minimal value that matches a (transformed) JSON schema."""
    defs = defs if defs is not None else schema.get("$defs", {})
    if "$ref" in schema:
        return instance(defs[schema["$ref"].split("/")[-1]], defs)
    if "anyOf" in schema:
        options = [o for o in schema["anyOf"] if o.get("type") != "null"] or schema["anyOf"]
        return instance(options[0], defs)
    if "enum" in schema:
        return schema["enum"][0]
    if "const" in schema:
        return schema["const"]
    kind = schema.get("type")
    if kind == "object":
        return {k: instance(v, defs) for k, v in schema.get("properties", {}).items()}
    if kind == "array":
        return [instance(schema.get("items", {}), defs)
                for _ in range(max(1, schema.get("minItems", 0)))]
    if kind == "integer":
        return int(schema.get("minimum", 0))
    if kind == "number":
        return float(schema.get("minimum", 0.0))
    if kind == "boolean":
        return False
    return "x"


def decision_reply(user: str) -> dict[str, Any]:
    """Answer every question of a ClaudeDecisionModel prompt with its first label."""
    head = user.split("Content to judge", 1)[0]
    ids = re.findall(r"^- id: (.+)$", head, flags=re.MULTILINE)
    labels = [json.loads(x) for x in re.findall(r"^  labels: (\[.*\])$", head, flags=re.MULTILINE)]
    return {"answers": {qid: {lab: 1.0 if i == 0 else 0.0 for i, lab in enumerate(labs)}
                        for qid, labs in zip(ids, labels, strict=True)}}


def reply(params: dict[str, Any], *, refusal: bool = False) -> dict[str, Any]:
    """A Message (as JSON) answering ``params``: a tool call on the first turn of a tool
    loop, otherwise the structured answer as text."""
    messages = params["messages"]
    in_tokens = len(json.dumps(params)) // 4
    base = {"id": "msg_fake", "type": "message", "role": "assistant", "model": params["model"],
            "stop_sequence": None, "usage": {"input_tokens": in_tokens, "output_tokens": 40}}
    if refusal:
        return {**base, "content": [], "stop_reason": "refusal"}
    if params.get("tools") and len(messages) == 1:
        tool = params["tools"][0]
        block = {"type": "tool_use", "id": "toolu_fake1", "name": tool["name"],
                 "input": instance(tool["input_schema"])}
        return {**base, "content": [block], "stop_reason": "tool_use"}
    schema = params["output_config"]["format"]["schema"]
    user = messages[0]["content"]
    props = schema.get("properties", {})
    out = decision_reply(user) if set(props) == {"answers"} else instance(schema)
    return {**base, "content": [{"type": "text", "text": json.dumps(out)}],
            "stop_reason": "end_turn"}


Outcome = Callable[[str, dict[str, Any], int], dict[str, Any]]
"""(custom_id, params, submission number) -> the ``result`` object of a results line."""


def succeed(_cid: str, params: dict[str, Any], _n: int) -> dict[str, Any]:
    return {"type": "succeeded", "message": reply(params)}


def errored(kind: str) -> dict[str, Any]:
    return {"type": "errored", "error": {"type": "error",
                                         "error": {"type": kind, "message": f"fake {kind}"}}}


@dataclass
class FakeBatches:
    outcome: Outcome = succeed
    polls_before_end: int = 1
    fail_retrieve: bool = False
    fail_create: bool = False
    created: list[str] = field(default_factory=list)
    submissions: Counter[str] = field(default_factory=Counter)
    _batches: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    _polls: Counter[str] = field(default_factory=Counter)

    def create(self, *, requests: list[dict[str, Any]]) -> MessageBatch:
        if self.fail_create:
            raise RuntimeError("connection dropped while creating the batch")
        assert 0 < len(requests) <= 100_000
        for r in requests:
            assert CUSTOM_ID.match(r["custom_id"]), r["custom_id"]
            assert not FORBIDDEN_PARAMS & set(r["params"]), r["params"].keys()
            assert r["params"]["max_tokens"] > 0
            json.dumps(r["params"])  # plain JSON only
        ids = [r["custom_id"] for r in requests]
        assert len(ids) == len(set(ids))
        batch_id = f"msgbatch_fake{len(self.created) + 1:04d}"
        self.created.append(batch_id)
        lines = []
        for r in requests:
            self.submissions[r["custom_id"]] += 1
            n = self.submissions[r["custom_id"]]
            lines.append({"custom_id": r["custom_id"],
                          "result": self.outcome(r["custom_id"], r["params"], n)})
        self._batches[batch_id] = lines
        return self._batch(batch_id, "in_progress")

    def retrieve(self, batch_id: str) -> MessageBatch:
        if self.fail_retrieve:
            raise RuntimeError("stopped while waiting")
        self._polls[batch_id] += 1
        done = self._polls[batch_id] > self.polls_before_end
        return self._batch(batch_id, "ended" if done else "in_progress")

    def results(self, batch_id: str) -> list[MessageBatchIndividualResponse]:
        return [MessageBatchIndividualResponse.model_validate(x) for x in self._batches[batch_id]]

    @staticmethod
    def _batch(batch_id: str, status: str) -> MessageBatch:
        return MessageBatch.model_validate({
            "id": batch_id, "type": "message_batch", "processing_status": status,
            "created_at": "2026-12-19T00:00:00Z", "expires_at": "2026-12-20T00:00:00Z",
            "archived_at": None, "cancel_initiated_at": None, "ended_at": None,
            "results_url": None,
            "request_counts": {"processing": 0, "succeeded": 0, "errored": 0, "canceled": 0,
                               "expired": 0}})


class FakeMessages:
    def __init__(self, batches: FakeBatches):
        self.batches = batches

    def create(self, **_: Any) -> Any:
        raise AssertionError("batch mode must not make live calls")


class FakeAnthropic:
    """Stands in for ``anthropic.Anthropic``; only ``messages.batches`` works."""

    def __init__(self, batches: FakeBatches):
        self.messages = FakeMessages(batches)
