"""``LLMClient`` over the official ``anthropic`` SDK (Messages API).

Model notes for ``claude-opus-5-5`` (from the SDK reference shipped with Claude
Code): thinking is always on, so no ``thinking`` parameter is sent (``disabled``
or a budget returns 400); depth is set with ``output_config.effort``; forcing a
tool call (``tool_choice`` any/tool) returns 400, so tools are offered with
``auto`` and ``strict: true`` and the prompt steers. Structured results send
``output_config.format`` with the JSON schema the SDK derives from the pydantic
model (``anthropic.transform_schema``, what ``messages.parse`` sends), check
``stop_reason`` first, then validate the text with the same pydantic model.

Refusal fallbacks are NOT enabled: the reference documents the server-side
``fallbacks`` parameter for Claude Fable 5.2 (beta header), not for this model.

Per-case and per-run cost caps are enforced before every request; the client
is unit-tested only with a fake client injected through the constructor.
"""

from __future__ import annotations

import json
import threading
from typing import Any

import anthropic
from pydantic import BaseModel, ValidationError

from agentz.config import Settings
from agentz.contracts import LLMError, LLMInvalidOutput, LLMRefusal, LLMResult, ToolSpec
from agentz.models import ModelUsage, StepName, ToolCall

__all__ = ["AnthropicLLM", "RunBudget"]


class RunBudget:
    """One per-run spending cap shared by every client of a run (agent and judge)."""

    def __init__(self, cap_usd: float):
        self.cap_usd = cap_usd
        self.spent_usd = 0.0
        self._lock = threading.Lock()

    def check(self) -> None:
        with self._lock:
            spent = self.spent_usd
        if spent >= self.cap_usd:
            raise LLMError(f"per-run cost cap ${self.cap_usd:.2f} reached")

    def charge(self, cost_usd: float) -> None:
        with self._lock:
            self.spent_usd += cost_usd


class AnthropicLLM:
    release_valid = True

    def __init__(
        self,
        *,
        model: str,
        effort: str,
        max_tokens: int,
        input_usd_per_mtok: float,
        output_usd_per_mtok: float,
        per_case_max_cost_usd: float,
        per_run_max_cost_usd: float,
        client: Any | None = None,
        timeout_s: float = 60.0,
        max_retries: int = 2,
        run_budget: RunBudget | None = None,
    ):
        self.model_name = model
        self.effort = effort
        self.max_tokens = max_tokens
        self._in_price = input_usd_per_mtok / 1e6
        self._out_price = output_usd_per_mtok / 1e6
        self.per_case_max_cost_usd = per_case_max_cost_usd
        self.per_run_max_cost_usd = per_run_max_cost_usd
        self.run_budget = run_budget or RunBudget(per_run_max_cost_usd)
        self.case_costs: dict[str, float] = {}
        self.run_cost = 0.0
        self._lock = threading.Lock()
        if client is None:
            try:
                # Credentials come from the environment (ANTHROPIC_API_KEY); never logged.
                client = anthropic.Anthropic(timeout=timeout_s, max_retries=max_retries)
            except anthropic.AnthropicError as exc:
                raise LLMError(f"cannot create the Anthropic client: {type(exc).__name__}") \
                    from exc
        self._client = client

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        client: Any | None = None,
        model: str | None = None,
        run_budget: RunBudget | None = None,
        price_factor: float = 1.0,
    ) -> AnthropicLLM:
        """``model`` defaults to the agent model; ``price_factor`` 0.5 prices batch calls."""
        llm = settings.pipeline.llm
        return cls(
            model=model or settings.models.agent_model,
            effort=settings.models.effort,
            max_tokens=llm.max_tokens,
            input_usd_per_mtok=llm.input_usd_per_mtok * price_factor,
            output_usd_per_mtok=llm.output_usd_per_mtok * price_factor,
            per_case_max_cost_usd=settings.budgets.per_case_max_cost_usd,
            per_run_max_cost_usd=settings.budgets.per_run_max_cost_usd,
            client=client,
            timeout_s=llm.request_timeout_s,
            max_retries=llm.sdk_max_retries,
            run_budget=run_budget,
        )

    # ------------------------------------------------------------------ budget

    def _check_budget(self, case_id: str) -> None:
        with self._lock:
            case_cost = self.case_costs.get(case_id, 0.0)
        self.run_budget.check()
        if case_cost >= self.per_case_max_cost_usd:
            raise LLMError(f"per-case cost cap ${self.per_case_max_cost_usd:.2f} reached")

    def _charge(self, case_id: str, response: Any) -> ModelUsage:
        u = response.usage
        cache_write = getattr(u, "cache_creation_input_tokens", None) or 0
        cache_read = getattr(u, "cache_read_input_tokens", None) or 0
        cost = ((u.input_tokens + 1.25 * cache_write + 0.1 * cache_read) * self._in_price
                + u.output_tokens * self._out_price)
        with self._lock:
            self.case_costs[case_id] = self.case_costs.get(case_id, 0.0) + cost
            self.run_cost += cost
        self.run_budget.charge(cost)
        return ModelUsage(model=self.model_name, vendor="Anthropic",
                          input_tokens=u.input_tokens + cache_write
                          + cache_read, output_tokens=u.output_tokens, cost_usd=cost, calls=1)

    @staticmethod
    def _check_stop(response: Any) -> None:
        reason = response.stop_reason
        if reason == "refusal":
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None) if details else None
            raise LLMRefusal(f"model refused (category={category})")
        if reason == "max_tokens":
            raise LLMInvalidOutput("model output hit max_tokens; result truncated")

    # -------------------------------------------------------------- structured

    def structured[S: BaseModel](
        self, *, step: StepName, case_id: str, system: str, user: str,
        payload: dict[str, Any], schema: type[S],
    ) -> LLMResult[S]:
        self._check_budget(case_id)
        try:
            response = self._client.messages.create(**self.structured_params(system, user, schema))
        except anthropic.AnthropicError as exc:
            raise LLMError(f"Anthropic API error: {type(exc).__name__}") from exc
        usage = self._charge(case_id, response)
        try:
            self._check_stop(response)
            output = self._final_output(response, schema)
        except LLMError as exc:
            exc.usage = usage  # answered and billed, then rejected: the cost still counts
            raise
        return LLMResult(output=output, usage=usage)

    def structured_params(self, system: str, user: str, schema: type[BaseModel]) -> dict[str, Any]:
        """The exact ``messages.create`` arguments of a structured call."""
        return {
            "model": self.model_name,
            "max_tokens": self.max_tokens,
            "system": system,
            "messages": [{"role": "user", "content": user}],
            "output_config": self._output_config(schema),
        }

    def tool_loop_params(
        self, system: str, messages: list[dict[str, Any]], tools: list[ToolSpec],
        schema: type[BaseModel],
    ) -> dict[str, Any]:
        """The exact ``messages.create`` arguments of one tool-loop turn."""
        return {
            "model": self.model_name,
            "max_tokens": self.max_tokens,
            "system": system,
            "messages": messages,
            "tools": [{"name": t.name, "description": t.description,
                       "input_schema": t.input_schema, "strict": True} for t in tools],
            "tool_choice": {"type": "auto"},
            "output_config": self._output_config(schema),
        }

    def _output_config(self, schema: type[BaseModel]) -> dict[str, Any]:
        # The same JSON schema messages.parse(output_format=schema) would send. parse()
        # validates while reading the reply, before stop_reason can be checked, so a
        # refusal would surface as a validation error; create() lets us check first.
        return {"effort": self.effort,
                "format": {"type": "json_schema", "schema": anthropic.transform_schema(schema)}}

    @staticmethod
    def _final_output[S: BaseModel](response: Any, schema: type[S]) -> S:
        text = next((b.text for b in response.content if b.type == "text"), None)
        if text is None:
            raise LLMInvalidOutput(f"no output text (stop_reason={response.stop_reason})")
        try:
            return schema.model_validate(json.loads(text))
        except (ValidationError, ValueError) as exc:
            raise LLMInvalidOutput(
                f"structured output did not validate: {type(exc).__name__}") from exc

    # --------------------------------------------------------------- tool loop

    def tool_loop[S: BaseModel](
        self, *, step: StepName, case_id: str, system: str, user: str,
        payload: dict[str, Any], tools: list[ToolSpec], schema: type[S], max_tool_calls: int,
    ) -> LLMResult[S]:
        handlers = {t.name: t.handler for t in tools}
        messages: list[dict[str, Any]] = [{"role": "user", "content": user}]
        usage = ModelUsage(model=self.model_name, vendor="Anthropic")
        traced: list[ToolCall] = []
        calls = 0
        # Each turn either calls tools or answers; budget-refused calls still cost a turn.
        for _turn in range(max_tool_calls + 2):
            self._check_budget(case_id)
            try:
                response = self._client.messages.create(
                    **self.tool_loop_params(system, messages, tools, schema))
            except anthropic.AnthropicError as exc:
                raise LLMError(f"Anthropic API error: {type(exc).__name__}") from exc
            usage = usage.add(self._charge(case_id, response))
            self._check_stop(response)
            if response.stop_reason == "pause_turn":
                messages.append({"role": "assistant", "content": response.content})
                continue
            if response.stop_reason == "tool_use":
                messages.append({"role": "assistant", "content": response.content})
                results = []
                for block in response.content:
                    if block.type != "tool_use":
                        continue
                    if calls >= max_tool_calls:
                        content, is_error = ("Tool-call budget exhausted. Give your final " \
                            "answer now."), True
                    elif block.name not in handlers:
                        content, is_error = f"Unknown tool {block.name!r}.", True
                    else:
                        calls += 1
                        try:
                            content, is_error = handlers[block.name](dict(block.input)), False
                        except Exception as exc:  # noqa: BLE001 - returned to the model
                            content, is_error = f"Error: {exc}", True
                    traced.append(ToolCall(tool=block.name, arguments=dict(block.input),
                                           status="error" if is_error else "ok"))
                    result: dict[str, Any] = {"type": "tool_result", "tool_use_id": block.id,
                                              "content": content}
                    if is_error:
                        result["is_error"] = True
                    results.append(result)
                messages.append({"role": "user", "content": results})
                continue
            return LLMResult(output=self._final_output(response, schema), usage=usage,
                             tool_calls=traced)
        raise LLMError(f"tool loop did not finish within {max_tool_calls} tool calls")
