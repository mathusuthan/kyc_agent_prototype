"""``ScriptedLLM``: queued outputs per step, with every call recorded. For tests.

A script item is one of:
* a pydantic model or a dict (validated against the requested schema),
* a callable ``(payload) -> model | dict`` (to answer from what the step sent),
* an exception instance (raised, e.g. ``LLMError("down")``),
* ``ScriptedToolUse`` (``tool_loop`` only): run these tool inputs, then answer.
When a step's queue is empty, the ``fallback`` client answers (or ``LLMError``).
Bad behaviour is scripted the same way: wrong fields, ungrounded reasons, an
"approve" on a confirmed match, an obeyed injection.
"""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel

from agentz.contracts import LLMClient, LLMError, LLMResult, ToolSpec
from agentz.models import ModelUsage, StepName, ToolCall

__all__ = ["ScriptedLLM", "ScriptedToolUse"]


@dataclass
class ScriptedToolUse:
    inputs: list[dict[str, Any]]
    output: BaseModel | dict[str, Any]
    tool: str | None = None
    """Tool name to call (default: the first tool offered)."""


Item = BaseModel | dict[str, Any] | Exception | Callable[[dict[str, Any]], Any] | ScriptedToolUse


@dataclass
class ScriptedLLM:
    script: dict[StepName, Iterable[Item]] = field(default_factory=dict)
    fallback: LLMClient | None = None
    model_name: str = "scripted"
    release_valid: bool = False
    calls: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._queues: dict[StepName, deque[Item]] = defaultdict(deque)
        for step, items in self.script.items():
            self._queues[step].extend(items)

    def push(self, step: StepName, *items: Item) -> None:
        self._queues[step].extend(items)

    def _next(self, step: StepName) -> Item | None:
        queue = self._queues.get(step)
        return queue.popleft() if queue else None

    @staticmethod
    def _materialise[S: BaseModel](item: Any, payload: dict[str, Any], schema: type[S]) -> S:
        if isinstance(item, Exception):
            raise item
        if callable(item) and not isinstance(item, BaseModel):
            item = item(payload)
        data = item.model_dump() if isinstance(item, BaseModel) else item
        return schema.model_validate(data)

    def structured[S: BaseModel](
        self, *, step: StepName, case_id: str, system: str, user: str,
        payload: dict[str, Any], schema: type[S],
    ) -> LLMResult[S]:
        self.calls.append({"method": "structured", "step": step, "case_id": case_id,
                           "system": system, "user": user, "payload": payload,
                           "schema": schema.__name__})
        item = self._next(step)
        if item is None:
            if self.fallback is None:
                raise LLMError(f"ScriptedLLM: nothing scripted for {step}")
            return self.fallback.structured(step=step, case_id=case_id, system=system,
                                            user=user, payload=payload, schema=schema)
        if isinstance(item, ScriptedToolUse):
            raise LLMError("ScriptedToolUse is only valid for tool_loop")
        return LLMResult(output=self._materialise(item, payload, schema),
                         usage=ModelUsage(model=self.model_name, vendor="offline", calls=1))

    def tool_loop[S: BaseModel](
        self, *, step: StepName, case_id: str, system: str, user: str,
        payload: dict[str, Any], tools: list[ToolSpec], schema: type[S], max_tool_calls: int,
    ) -> LLMResult[S]:
        self.calls.append({"method": "tool_loop", "step": step, "case_id": case_id,
                           "system": system, "user": user, "payload": payload,
                           "schema": schema.__name__, "max_tool_calls": max_tool_calls})
        item = self._next(step)
        if item is None:
            if self.fallback is None:
                raise LLMError(f"ScriptedLLM: nothing scripted for {step}")
            return self.fallback.tool_loop(step=step, case_id=case_id, system=system,
                                           user=user, payload=payload, tools=tools,
                                           schema=schema, max_tool_calls=max_tool_calls)
        traced: list[ToolCall] = []
        if isinstance(item, ScriptedToolUse):
            by_name = {t.name: t for t in tools}
            tool = by_name[item.tool] if item.tool else tools[0]
            for args in item.inputs[:max_tool_calls]:
                try:
                    tool.handler(args)
                    traced.append(ToolCall(tool=tool.name, arguments=args, status="ok"))
                except Exception:  # noqa: BLE001 - reported to the "model" as a tool error
                    traced.append(ToolCall(tool=tool.name, arguments=args, status="error"))
            item = item.output
        return LLMResult(output=self._materialise(item, payload, schema),
                         usage=ModelUsage(model=self.model_name, vendor="offline", calls=1), tool_calls=traced)
