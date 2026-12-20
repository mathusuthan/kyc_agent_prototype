"""AnthropicLLM against a fake client injected through the constructor. No network, no key."""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace
from typing import Any

import anthropic
import pytest
from pydantic import BaseModel, ConfigDict

from agentz.contracts import LLMError, LLMRefusal, ToolSpec
from agentz.llm import AnthropicLLM
from agentz.models import StepName
from test_pipeline_support import SETTINGS


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: str


class FakeMessages:
    def __init__(self, responses: list[Any]):
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        self.requests.append({**kwargs, "messages": copy.deepcopy(kwargs["messages"])})
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeClient:
    def __init__(self, responses: list[Any]):
        self.messages = FakeMessages(responses)


def msg(content: list[Any], stop: str = "end_turn", inp: int = 100, out: int = 50,
        category: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        content=content, stop_reason=stop, model="claude-opus-5-5",
        stop_details=SimpleNamespace(category=category) if category else None,
        usage=SimpleNamespace(input_tokens=inp, output_tokens=out,
                              cache_creation_input_tokens=None, cache_read_input_tokens=None),
    )


def text(t: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=t)


def tool_use(tid: str, name: str, inp: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(type="tool_use", id=tid, name=name, input=inp)


def make(responses: list[Any], **overrides: Any) -> tuple[AnthropicLLM, FakeMessages]:
    client = FakeClient(responses)
    params: dict[str, Any] = {"model": "claude-opus-5-5", "effort": "medium", "max_tokens": 1024,
                                  "input_usd_per_mtok": 4.0, "output_usd_per_mtok": 20.0,
                                  "per_case_max_cost_usd": 1.0, "per_run_max_cost_usd": 10.0}
    params.update(overrides)
    return AnthropicLLM(client=client, **params), client.messages


def structured(llm: AnthropicLLM, case_id: str = "C1") -> Any:
    return llm.structured(step=StepName.INTAKE, case_id=case_id, system="sys", user="hi",
                          payload={}, schema=Answer)


def search_tool(calls: list[dict[str, Any]], fail: bool = False) -> ToolSpec:
    def handler(args: dict[str, Any]) -> str:
        calls.append(args)
        if fail:
            raise RuntimeError("source down")
        return json.dumps({"articles": []})

    schema = {"type": "object", "properties": {"query": {"type": "string"}},
              "required": ["query"], "additionalProperties": False}
    return ToolSpec("search", "Search news", schema, handler)


def loop(llm: AnthropicLLM, tools: list[ToolSpec], max_tool_calls: int = 3) -> Any:
    return llm.tool_loop(step=StepName.ADVERSE_MEDIA, case_id="C1", system="sys", user="go",
                         payload={}, tools=tools, schema=Answer, max_tool_calls=max_tool_calls)


# ------------------------------------------------------------------- structured


def test_structured_request_shape_and_usage():
    llm, fake = make([msg([text('{"value": "ok"}')])])
    result = structured(llm)
    assert result.output == Answer(value="ok")
    req = fake.requests[0]
    assert req["model"] == "claude-opus-5-5"
    assert "thinking" not in req and "budget_tokens" not in json.dumps(req, default=str)
    assert req["output_config"]["effort"] == "medium"
    fmt = req["output_config"]["format"]
    assert fmt["type"] == "json_schema" and fmt["schema"] == anthropic.transform_schema(Answer)
    assert "tool_choice" not in req
    assert result.usage.input_tokens == 100 and result.usage.output_tokens == 50
    assert result.usage.cost_usd == pytest.approx(100 * 4e-6 + 50 * 20e-6)
    assert result.usage.calls == 1


def test_refusal_is_checked_before_content():
    llm, _ = make([msg([text("I can't help with that.")], stop="refusal", category="cyber")])
    with pytest.raises(LLMRefusal, match="cyber"):
        structured(llm)


def test_truncated_and_invalid_outputs_raise_llm_error():
    llm, _ = make([msg([text('{"val')], stop="max_tokens"), msg([text('{"other": 1}')]),
                   msg([])])
    for _ in range(3):
        with pytest.raises(LLMError):
            structured(llm)


def test_sdk_errors_map_to_llm_error():
    llm, _ = make([anthropic.AnthropicError("boom")])
    with pytest.raises(LLMError, match="AnthropicError"):
        structured(llm)


def test_per_case_and_per_run_cost_caps():
    cost = 100 * 4e-6 + 50 * 20e-6  # 0.0014 per call
    llm, fake = make([msg([text('{"value": "a"}')]) for _ in range(5)],
                     per_case_max_cost_usd=cost, per_run_max_cost_usd=cost * 2)
    structured(llm, "C1")
    with pytest.raises(LLMError, match="per-case"):
        structured(llm, "C1")
    structured(llm, "C2")
    with pytest.raises(LLMError, match="per-run"):
        structured(llm, "C3")
    assert len(fake.requests) == 2  # capped calls never reach the API
    assert llm.run_cost == pytest.approx(cost * 2)


def test_from_settings_uses_configured_model_and_effort():
    llm = AnthropicLLM.from_settings(SETTINGS, client=FakeClient([]))
    assert llm.model_name == SETTINGS.models.agent_model
    assert llm.effort == SETTINGS.models.effort
    assert llm.per_case_max_cost_usd == SETTINGS.budgets.per_case_max_cost_usd
    assert llm.release_valid is True


# -------------------------------------------------------------------- tool loop


def test_tool_loop_appends_content_and_returns_results_by_id():
    first = [text("Searching."), tool_use("tu_1", "search", {"query": "Ann Lee"})]
    llm, fake = make([msg(first, stop="tool_use"), msg([text('{"value": "done"}')])])
    calls: list[dict[str, Any]] = []
    result = loop(llm, [search_tool(calls)])
    assert result.output.value == "done"
    assert calls == [{"query": "Ann Lee"}]
    req1, req2 = fake.requests
    assert req1["tool_choice"] == {"type": "auto"}
    assert all(t["strict"] is True for t in req1["tools"])
    assert req1["tools"][0]["input_schema"]["additionalProperties"] is False
    assert "thinking" not in req1
    assert req2["messages"][1] == {"role": "assistant", "content": first}
    tool_result = req2["messages"][2]["content"][0]
    assert tool_result["type"] == "tool_result" and tool_result["tool_use_id"] == "tu_1"
    assert "is_error" not in tool_result
    assert [c.status for c in result.tool_calls] == ["ok"]
    assert result.usage.calls == 2


def test_tool_handler_failure_is_returned_with_is_error():
    llm, fake = make([msg([tool_use("tu_9", "search", {"query": "x"})], stop="tool_use"),
                      msg([text('{"value": "no results"}')])])
    result = loop(llm, [search_tool([], fail=True)])
    tool_result = fake.requests[1]["messages"][2]["content"][0]
    assert tool_result["is_error"] is True and "source down" in tool_result["content"]
    assert result.tool_calls[0].status == "error"


def test_tool_loop_stops_at_max_tool_calls():
    many = [tool_use(f"tu_{i}", "search", {"query": f"q{i}"}) for i in range(3)]
    llm, fake = make([msg(many, stop="tool_use"), msg([text('{"value": "x"}')])])
    calls: list[dict[str, Any]] = []
    loop(llm, [search_tool(calls)], max_tool_calls=1)
    assert calls == [{"query": "q0"}]
    results = fake.requests[1]["messages"][2]["content"]
    assert [r.get("is_error", False) for r in results] == [False, True, True]
    assert {r["tool_use_id"] for r in results} == {"tu_0", "tu_1", "tu_2"}


def test_tool_loop_that_never_finishes_raises():
    replies = [msg([tool_use(f"t{i}", "search", {"query": "a"})], stop="tool_use")
               for i in range(4)]
    llm, fake = make(replies)
    with pytest.raises(LLMError, match="did not finish"):
        loop(llm, [search_tool([])], max_tool_calls=1)
    assert len(fake.requests) == 3


def test_tool_loop_refusal_raises():
    llm, _ = make([msg([], stop="refusal")])
    with pytest.raises(LLMRefusal):
        loop(llm, [search_tool([])])
