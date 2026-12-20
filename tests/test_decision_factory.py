"""build_decision_model and the [decision] settings."""

from __future__ import annotations

import httpx
import pytest
from pydantic import ValidationError

from agentz.config import load_settings
from agentz.decision import (
    CascadeDecisionModel,
    ClaudeDecisionModel,
    DecisionUnavailable,
    JevDecisionModel,
    StubDecisionModel,
    build_decision_model,
)

KEY = "ts-factory-test-key-777"


class NoLLM:
    """Never called: factory tests only check which model is built."""

    def structured(self, **kwargs):  # pragma: no cover
        raise AssertionError("not called")

    def tool_loop(self, **kwargs):  # pragma: no cover
        raise AssertionError("not called")


def _settings(**env: str):
    return load_settings(env=env)


def test_defaults_and_env_overrides():
    d = _settings().decision
    assert (d.backend, d.jev_model, d.jev_base_url) == ("claude", "jev-1.16.0",
                                                        "https://api.typesafe.ai")
    assert (d.yes_at, d.no_at, d.min_confidence, d.cascade) == (0.7, 0.3, 0.5, True)
    assert d.jev_price_per_mtok_usd == pytest.approx(0.042)
    d = _settings(AGENTZ_DECISION_BACKEND="jev", AGENTZ_JEV_MODEL="jev-1.14.0",
                  TYPESAFE_BASE_URL="https://jev.example.test").decision
    assert (d.backend, d.jev_model, d.jev_base_url) == ("jev", "jev-1.14.0",
                                                        "https://jev.example.test")
    with pytest.raises(ValidationError):
        _settings(AGENTZ_DECISION_BACKEND="gpt")
    assert "TYPESAFE_API_KEY" not in repr(_settings(TYPESAFE_API_KEY=KEY))
    assert KEY not in repr(_settings(TYPESAFE_API_KEY=KEY))


def test_stub_and_claude_selection():
    stub = build_decision_model(_settings(AGENTZ_DECISION_BACKEND="stub"), llm=None,
                                handlers={"grounding": lambda s, q: {}})
    assert isinstance(stub, StubDecisionModel)
    assert isinstance(build_decision_model(_settings(), llm=NoLLM(), handlers={}),
                      ClaudeDecisionModel)
    with pytest.raises(DecisionUnavailable, match="LLM client"):
        build_decision_model(_settings(), llm=None, handlers={})


def test_jev_without_key_is_unavailable():
    settings = _settings(AGENTZ_DECISION_BACKEND="jev")
    for env in ({}, {"TYPESAFE_API_KEY": "  "}):
        with pytest.raises(DecisionUnavailable, match="TYPESAFE_API_KEY"):
            build_decision_model(settings, llm=NoLLM(), handlers={}, env=env)


def test_jev_wrapped_in_cascade_with_claude_fallback():
    settings = _settings(AGENTZ_DECISION_BACKEND="jev")
    transport = httpx.MockTransport(lambda r: httpx.Response(500))
    model = build_decision_model(settings, llm=NoLLM(), handlers={},
                                 env={"TYPESAFE_API_KEY": KEY}, transport=transport)
    assert isinstance(model, CascadeDecisionModel)
    assert isinstance(model.primary, JevDecisionModel)
    assert isinstance(model.fallback, ClaudeDecisionModel)
    assert model.fallback_on_unavailable is False
    assert (model.yes_at, model.no_at, model.min_confidence) == (0.7, 0.3, 0.5)
    assert KEY not in repr(model.primary)

    no_llm = build_decision_model(settings, llm=None, handlers={},
                                  env={"TYPESAFE_API_KEY": KEY}, transport=transport)
    assert isinstance(no_llm, CascadeDecisionModel) and no_llm.fallback is None


def test_jev_plain_when_cascade_off(tmp_path):
    from agentz.config import DEFAULT_CONFIG_PATH

    text = DEFAULT_CONFIG_PATH.read_text().replace("cascade = true", "cascade = false")
    path = tmp_path / "c.toml"
    path.write_text(text)
    settings = load_settings(path, env={"AGENTZ_DECISION_BACKEND": "jev"})
    model = build_decision_model(settings, llm=NoLLM(), handlers={},
                                 env={"TYPESAFE_API_KEY": KEY})
    assert isinstance(model, JevDecisionModel)
    assert model.model == "jev-1.16.0"


def test_jev_alias_in_config_refused():
    settings = _settings(AGENTZ_DECISION_BACKEND="jev", AGENTZ_JEV_MODEL="jev-latest")
    with pytest.raises(ValueError, match="moving alias"):
        build_decision_model(settings, llm=None, handlers={}, env={"TYPESAFE_API_KEY": KEY})
