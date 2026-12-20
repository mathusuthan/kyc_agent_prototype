"""Build the configured decision model. No silent fallback between backends."""

from __future__ import annotations

import os
from collections.abc import Mapping

import httpx

from agentz.config import Settings
from agentz.contracts import LLMClient
from agentz.decision.cascade import CascadeDecisionModel
from agentz.decision.claude import ClaudeDecisionModel
from agentz.decision.jev import JevDecisionModel
from agentz.decision.stub import StubDecisionModel
from agentz.decision.types import DecisionModel, DecisionUnavailable, Handler

__all__ = ["API_KEY_ENV", "build_decision_model"]

API_KEY_ENV = "TYPESAFE_API_KEY"


def build_decision_model(
    settings: Settings,
    *,
    llm: LLMClient | None,
    handlers: dict[str, Handler] | None = None,
    env: Mapping[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
) -> DecisionModel:
    """Select by ``settings.decision.backend``: "stub", "claude" or "jev".

    "jev" reads ``TYPESAFE_API_KEY`` from ``env`` (default ``os.environ``) only
    here, and raises ``DecisionUnavailable`` when it is missing. With
    ``settings.decision.cascade`` the Jev model is wrapped in a cascade whose
    fallback is Claude when ``llm`` is given (no fallback otherwise, so unsure
    answers stay unsure but are still counted). ``transport`` is for tests.
    """
    cfg = settings.decision
    if cfg.backend == "stub":
        return StubDecisionModel(dict(handlers or {}))
    if cfg.backend == "claude":
        if llm is None:
            raise DecisionUnavailable("decision backend 'claude' needs an LLM client")
        return ClaudeDecisionModel(llm, settings.models.judge_model)

    environ = os.environ if env is None else env
    key = (environ.get(API_KEY_ENV) or "").strip()
    if not key:
        raise DecisionUnavailable(
            f"decision backend 'jev' needs the {API_KEY_ENV} environment variable;"
            " set it, or choose another backend with AGENTZ_DECISION_BACKEND"
        )
    jev = JevDecisionModel(
        api_key=key,
        model=cfg.jev_model,
        base_url=cfg.jev_base_url,
        timeout_s=cfg.jev_timeout_s,
        max_retries=cfg.jev_max_retries,
        price_per_mtok_usd=cfg.jev_price_per_mtok_usd,
        transport=transport,
    )
    if not cfg.cascade:
        return jev
    fallback = None if llm is None else ClaudeDecisionModel(llm, settings.models.judge_model)
    return CascadeDecisionModel(
        jev,
        fallback,
        yes_at=cfg.yes_at,
        no_at=cfg.no_at,
        min_confidence=cfg.min_confidence,
    )
