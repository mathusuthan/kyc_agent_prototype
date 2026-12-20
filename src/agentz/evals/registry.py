"""Agents and judges the eval CLI can select by name.

Each entry says whether it can spend money. A paid maker receives a
``ModelAccess`` (live or batch, chosen by the CLI after the ``--paid`` gate) and
never builds a vendor client itself; the CLI never calls a paid maker without
``--paid``.

Agents: ``reference`` (test fixture, no labels), ``pipeline-stub`` (the real
pipeline on the offline stub model and stub classifiers, never release-valid),
``pipeline`` (the real pipeline on Claude and the configured decision backend).
Judges: ``heuristic-stub`` (offline), ``claude``, ``jev``, ``jev-cascade`` (Jev
first, Claude asked blind for the answers Jev is unsure of).
"""

from __future__ import annotations

import hashlib
import importlib.util
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import anthropic

from agentz.config import Settings
from agentz.contracts import KycAgent, LLMClient
from agentz.decision import (
    CascadeDecisionModel,
    ClaudeDecisionModel,
    DecisionModel,
    StubDecisionModel,
    build_decision_model,
)
from agentz.decision.claude import (
    MAX_REASKS,
    SYSTEM_PROMPT,
    render_user_message,
    reply_model,
)
from agentz.evals.access import ModelAccess
from agentz.evals.calibration import JudgeIdentity
from agentz.evals.judge import heuristic_judge
from agentz.evals.rubrics import EXPLAINABILITY_QUESTION, GROUNDING_QUESTION, QUESTION_ID
from agentz.evals.runner import AgentSpec
from agentz.evals.splits import REPO_ROOT
from agentz.llm.batch import canonical_json
from agentz.sources.world import World

__all__ = [
    "AgentMaker",
    "JudgeMaker",
    "agent_names",
    "get_agent",
    "get_judge",
    "is_paid_agent",
    "is_paid_judge",
    "judge_identity",
    "judge_names",
    "judge_request_format",
    "judge_request_formats",
    "register_agent",
    "register_judge",
]

AgentMaker = Callable[[Settings, ModelAccess | None], AgentSpec]
JudgeMaker = Callable[[Settings, ModelAccess | None], DecisionModel]


@dataclass(frozen=True)
class _Entry[M]:
    maker: M
    paid: bool


_AGENTS: dict[str, _Entry[AgentMaker]] = {}
_JUDGES: dict[str, _Entry[JudgeMaker]] = {}


def register_agent(name: str, maker: AgentMaker, *, paid: bool = False) -> None:
    _AGENTS[name] = _Entry(maker, paid)


def register_judge(name: str, maker: JudgeMaker, *, paid: bool = False) -> None:
    _JUDGES[name] = _Entry(maker, paid)


def agent_names() -> list[str]:
    return sorted(_AGENTS)


def judge_names() -> list[str]:
    return sorted(_JUDGES)


def is_paid_agent(name: str) -> bool:
    return _AGENTS[name].paid if name in _AGENTS else False


def is_paid_judge(name: str) -> bool:
    return _JUDGES[name].paid if name in _JUDGES else False


def get_agent(name: str, settings: Settings, access: ModelAccess | None = None) -> AgentSpec:
    if name not in _AGENTS:
        raise KeyError(f"unknown agent {name!r}; registered: {', '.join(agent_names())}")
    entry = _AGENTS[name]
    if entry.paid and access is None:
        raise PermissionError(f"agent {name!r} makes paid calls; it needs a ModelAccess")
    return entry.maker(settings, access)


def get_judge(name: str, settings: Settings, access: ModelAccess | None = None) -> DecisionModel:
    if name not in _JUDGES:
        raise KeyError(f"unknown judge {name!r}; registered: {', '.join(judge_names())}")
    entry = _JUDGES[name]
    if entry.paid and access is None:
        raise PermissionError(f"judge {name!r} makes paid calls; it needs a ModelAccess")
    return entry.maker(settings, access)


def judge_identity(name: str, settings: Settings) -> JudgeIdentity | None:
    """Backends and model ids a built-in judge answers with, from config alone (no client).
    ``None`` for a judge registered elsewhere."""
    judge, jev = settings.models.judge_model, settings.decision.jev_model
    known = {
        "heuristic-stub": (["stub"], [StubDecisionModel.MODEL_ID]),
        "claude": (["claude"], [judge]),
        "jev": (["jev"], [jev]),
        "jev-cascade": (["claude", "jev"], sorted({judge, jev})),
    }
    if name not in known:
        return None
    backends, models = known[name]
    return JudgeIdentity(name=name, backends=backends, models=models)


JUDGE_TASKS: tuple[str, ...] = ("grounding", "explainability")


def _request_format_body(name: str, settings: Settings, tasks: dict[str, Any]
                         ) -> dict[str, object] | None:
    questions = {p: q.model_dump() for p, q in tasks.items()}

    def claude() -> dict[str, object]:
        return {"system": SYSTEM_PROMPT, "effort": settings.models.effort,
                "max_tokens": settings.pipeline.llm.max_tokens, "max_reasks": MAX_REASKS,
                "tasks": {p: {"user": render_user_message("", {QUESTION_ID: q}),
                              "schema": anthropic.transform_schema(
                                  reply_model({QUESTION_ID: q}))}
                          for p, q in tasks.items()}}

    formats: dict[str, dict[str, object]] = {
        "heuristic-stub": {"handlers": "heuristic"},
        "claude": {"claude": claude()},
        "jev": {"jev": "questions only"},
        "jev-cascade": {"jev": "questions only", "claude": claude()},
    }
    if name not in formats:
        return None
    return {"judge": name, "questions": questions, **formats[name]}


def judge_request_format(name: str, settings: Settings) -> str | None:
    """sha256 of what a built-in judge sends besides the item, for both tasks together: the
    rubric questions, and for Claude also the system prompt, the user message around the
    item, the reply schema as sent, effort, ``max_tokens`` and the re-ask bound. ``None`` for
    a judge registered elsewhere. Kept for reports made before per-task formats were
    recorded; the per-task formats (``judge_request_formats``) are what calibration and the
    scorecard check (``calibration.check_request_format``)."""
    body = _request_format_body(
        name, settings, {"grounding": GROUNDING_QUESTION,
                         "explainability": EXPLAINABILITY_QUESTION})
    return None if body is None else hashlib.sha256(canonical_json(body).encode()).hexdigest()


def judge_request_formats(name: str, settings: Settings) -> dict[str, str] | None:
    """Per task (grounding, explainability): sha256 of what a built-in judge sends besides
    the item for THAT task only (its rubric question, and for Claude the system prompt, the
    user message around the item, that task's reply schema, effort, ``max_tokens`` and the
    re-ask bound). A change to one task's question changes only that task's format, as it
    changes only that task's requests. ``None`` for a judge registered elsewhere."""
    questions = {"grounding": GROUNDING_QUESTION, "explainability": EXPLAINABILITY_QUESTION}
    out: dict[str, str] = {}
    for task in JUDGE_TASKS:
        body = _request_format_body(name, settings, {task: questions[task]})
        if body is None:
            return None
        out[task] = hashlib.sha256(canonical_json({"task": task, **body}).encode()).hexdigest()
    return out


# ------------------------------------------------------------- built-in stand-ins

_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "reference_agent.py"
_FIXTURE_MODULE = "agentz_eval_fixture_reference_agent"


def _reference_agent(settings: Settings, access: ModelAccess | None) -> AgentSpec:
    module = sys.modules.get(_FIXTURE_MODULE)
    if module is None:
        spec = importlib.util.spec_from_file_location(_FIXTURE_MODULE, _FIXTURE)
        if spec is None or spec.loader is None or not _FIXTURE.is_file():
            raise FileNotFoundError(f"reference agent fixture not found at {_FIXTURE}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[_FIXTURE_MODULE] = module
        spec.loader.exec_module(module)
    return module.reference_spec(settings)


def _pipeline_stub(settings: Settings, access: ModelAccess | None) -> AgentSpec:
    """The real pipeline with the offline stub model; sleeps are virtual (no wall time)."""
    from agentz.llm import StubLLM
    from agentz.pipeline import STUB_HANDLERS, build_agent
    from agentz.pipeline.clock import VirtualClock

    def mutant(world: World, defects: frozenset[str], guardrail: bool) -> KycAgent:
        clock = VirtualClock()
        return build_agent(settings, world, llm=StubLLM(),
                           decision=StubDecisionModel(dict(STUB_HANDLERS)), defects=defects,
                           clock=clock.now, sleep=clock.sleep, compliance_guardrail=guardrail)

    return AgentSpec(
        label="pipeline-stub",
        factory=lambda world: mutant(world, frozenset(), True),
        release_valid=False,
        model_ids={"agent": StubLLM.model_name, "decision": StubDecisionModel.MODEL_ID},
        mutant=mutant,
    )


def _jev(settings: Settings) -> DecisionModel:
    decision = settings.decision.model_copy(update={"backend": "jev", "cascade": False})
    return build_decision_model(settings.model_copy(update={"decision": decision}), llm=None)


def _decision_for_agent(settings: Settings, access: ModelAccess, llm: LLMClient) -> DecisionModel:
    """The configured in-agent decision backend; Jev answers are recorded in batch mode."""
    from agentz.pipeline import STUB_HANDLERS

    cfg = settings.decision
    if cfg.backend != "jev":
        return build_decision_model(settings, llm=llm, handlers=dict(STUB_HANDLERS))
    jev = access.wrap_decision(lambda: _jev(settings), namespace="agent-jev")
    if not cfg.cascade:
        return jev
    return CascadeDecisionModel(jev, ClaudeDecisionModel(llm, settings.models.agent_model),
                                yes_at=cfg.yes_at, no_at=cfg.no_at,
                                min_confidence=cfg.min_confidence)


def _pipeline(settings: Settings, access: ModelAccess | None) -> AgentSpec:
    """The real pipeline on Claude. Live: real clock and sleeps. Batch: virtual sleeps."""
    from agentz.pipeline import build_agent
    from agentz.pipeline.clock import VirtualClock

    assert access is not None
    model = settings.models.agent_model
    llm = access.llm(model=model, namespace="agent")
    decision = _decision_for_agent(settings, access, llm)

    def mutant(world: World, defects: frozenset[str], guardrail: bool) -> KycAgent:
        if access.mode == "batch" or defects:
            clock = VirtualClock()
            now, sleep = clock.now, clock.sleep
        else:
            now, sleep = (lambda: datetime.now(UTC)), time.sleep
        return build_agent(settings, world, llm=llm, decision=decision, defects=defects,
                           clock=now, sleep=sleep, compliance_guardrail=guardrail)

    backend = settings.decision.backend
    decision_model = {"claude": model, "jev": settings.decision.jev_model}.get(backend, backend)
    ids = {"agent": model, "decision_backend": backend, "decision": decision_model}
    if backend == "jev" and settings.decision.cascade:
        ids["decision_fallback"] = model
    return AgentSpec(label="pipeline", factory=lambda world: mutant(world, frozenset(), True),
                     release_valid=True, model_ids=ids, mutant=mutant)


def _named[D: DecisionModel](model: D, name: str) -> D:
    model.name = name  # type: ignore[misc]
    return model


def _claude_judge(settings: Settings, access: ModelAccess | None) -> DecisionModel:
    assert access is not None
    model = settings.models.judge_model
    llm = access.llm(model=model, namespace="judge-claude")
    return ClaudeDecisionModel(llm, model)


def _jev_judge(settings: Settings, access: ModelAccess | None) -> DecisionModel:
    assert access is not None
    return _named(access.wrap_decision(lambda: _jev(settings), namespace="judge-jev"), "jev")


def _jev_cascade_judge(settings: Settings, access: ModelAccess | None) -> DecisionModel:
    assert access is not None
    cfg = settings.decision
    jev = access.wrap_decision(lambda: _jev(settings), namespace="judge-jev-cascade")
    model = settings.models.judge_model
    fallback = ClaudeDecisionModel(access.llm(model=model, namespace="judge-jev-cascade"), model)
    cascade = CascadeDecisionModel(jev, fallback, yes_at=cfg.yes_at, no_at=cfg.no_at,
                                   min_confidence=cfg.min_confidence)
    return _named(cascade, "jev-cascade")


register_agent("reference", _reference_agent)
register_agent("pipeline-stub", _pipeline_stub)
register_agent("pipeline", _pipeline, paid=True)
register_judge("heuristic-stub", lambda settings, access: heuristic_judge())
register_judge("claude", _claude_judge, paid=True)
register_judge("jev", _jev_judge, paid=True)
register_judge("jev-cascade", _jev_cascade_judge, paid=True)
