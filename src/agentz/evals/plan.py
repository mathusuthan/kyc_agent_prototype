"""The plan a paid run prints before it starts: models, counts, estimated cost, cap.

Nothing here calls a vendor. Input tokens are estimated from the exact request
JSON each call would send: the pipeline (and the judge, and the calibration
set) is run offline with stand-in answers, and every request is rendered with
the same code ``AnthropicLLM`` uses, then counted at ``CHARS_PER_TOKEN``
characters a token (there is no tokenizer offline; the divisor was measured on a
paid run). Output tokens per call are MEASURED when ``runs/usage-profile.json``
holds a paid run's figures for that component and model (calibration falls back
to the judge's), otherwise ASSUMED (``pipeline.llm.assumed_output_tokens_per_call``).
The profile keeps one line per component and model id, so one model's tokens
never stand for another's.

A Jev cascade is counted as if every Jev answer also went to Claude: that upper
bound is the estimate, and the cap is checked on it. When the run named in the
usage profile has a batch store, the plan also prints an EXPECTED figure per
component, using that run's measured escalation rate per purpose (Claude
classifier calls made / Jev calls made); see ``measured_escalation``.
"""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from anthropic.types import Message
from pydantic import BaseModel, ConfigDict, TypeAdapter

from agentz.config import Settings
from agentz.contracts import KycAgent, LLMError, LLMResult, ToolSpec
from agentz.decision import (
    CascadeDecisionModel,
    ClaudeDecisionModel,
    DecisionModel,
    DecisionResult,
    Question,
    StubDecisionModel,
)
from agentz.decision.claude import (
    MAX_REASKS,
    PURPOSE_STEPS,
    SYSTEM_PROMPT_OPENING,
    ClaudeDecisionReply,
)
from agentz.evals.calibration import run_calibration
from agentz.evals.calibration_data import CalibrationItem
from agentz.evals.judge import HEURISTIC_HANDLERS, compute_judged_metrics
from agentz.evals.runner import AgentSpec, CaseRecord, run_split
from agentz.evals.splits import RUNS_ROOT, SplitData
from agentz.llm.anthropic_llm import AnthropicLLM, RunBudget
from agentz.llm.batch import (
    BATCH_PRICE_FACTOR,
    CHARS_PER_TOKEN,
    ReuseSource,
    canonical_json,
    decision_key,
    request_id,
)
from agentz.llm.stub import StubLLM
from agentz.models import UNATTRIBUTED, CaseInput, ModelUsage, StepName
from agentz.sources import World

__all__ = [
    "PROFILE_PATH",
    "ComponentEstimate",
    "MeasuredEscalation",
    "SpendPlan",
    "format_plan",
    "measured_escalation",
    "plan_paid_run",
    "step_key",
    "step_usage_from_records",
    "step_usage_from_store",
    "update_usage_profile",
]

PROFILE_PATH = RUNS_ROOT / "usage-profile.json"
PROFILE_SCHEMA = 2
"""Schema 2: components -> model id -> measured usage. Schema-1 files kept one total per
component, which mixed Claude and Jev tokens under one name; their entries are not used."""
_QUESTIONS = TypeAdapter(Question)


class ComponentEstimate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    vendor: str
    model: str
    calls: int
    input_tokens: int
    output_tokens: int
    output_basis: str
    price_factor: float
    input_basis: str = ""
    cost_usd: float
    expected_cost_usd: float | None = None
    """With a measured cascade escalation rate: the cost at that rate (else ``None``)."""
    expected_basis: str = ""
    reused_calls: int = 0
    """Requests answered from ``--reuse-from`` (not in ``calls``; not paid)."""
    reused_cost_usd: float = 0.0
    """What the reused requests would cost if asked again, on the same basis as
    ``cost_usd`` (so ``cost_usd + reused_cost_usd`` is the estimate without reuse)."""


class SpendPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: str
    models: dict[str, str]
    cases: int
    judge_items: int
    calibration_items: int
    live_sample: int
    components: list[ComponentEstimate]
    cost_usd: float
    cap_usd: float
    method: list[str]
    reuse_source: str | None = None

    @property
    def cost_without_reuse_usd(self) -> float:
        return self.cost_usd + sum(c.reused_cost_usd for c in self.components)

    @property
    def within_cap(self) -> bool:
        """Checked on the upper bound (``cost_usd``), never on the expected figure."""
        return self.cost_usd <= self.cap_usd

    @property
    def expected_cost_usd(self) -> float | None:
        """The estimate with measured escalation rates where a component has one."""
        if all(c.expected_cost_usd is None for c in self.components):
            return None
        return self.cost_usd - sum(c.cost_usd - c.expected_cost_usd for c in self.components
                                   if c.expected_cost_usd is not None)


# ------------------------------------------------------- measured cascade escalation

AGENT_CLASSIFIER_PURPOSES = ("injection_screen", "media_relevance", "name_variant")
_STEP_PURPOSE = {PURPOSE_STEPS[p].value: p for p in AGENT_CLASSIFIER_PURPOSES}


class MeasuredEscalation(BaseModel):
    """Per purpose: Jev calls made and Claude classifier calls made, in one paid run."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    jev_calls: dict[str, int]
    claude_calls: dict[str, int]
    unattributed_jev_calls: int = 0

    def rate(self, purpose: str) -> float | None:
        jev = self.jev_calls.get(purpose, 0)
        return self.claude_calls.get(purpose, 0) / jev if jev else None


def _jev_purpose(question_ids: Sequence[str]) -> str | None:
    """A cached Jev answer stores no purpose; the pipeline's question ids name it:
    ``t<i>`` injection screen, ``a<i>`` media relevance, ``same_person`` name variant."""
    ids = list(question_ids)
    if ids == ["same_person"]:
        return "name_variant"
    for prefix, purpose in (("t", "injection_screen"), ("a", "media_relevance")):
        if ids and all(re.fullmatch(prefix + r"\d+", i) for i in ids):
            return purpose
    return None


def measured_escalation(run_dir: Path) -> MeasuredEscalation | None:
    """Read a batch run's store (read-only): Jev calls are the cached answers under
    ``batch/decisions/agent-jev``; Claude classifier calls are the agent's batch requests
    sent with the classifier system prompt, attributed to a purpose by the step charged
    (``PURPOSE_STEPS``). ``None`` when the run has no such store."""
    batch = run_dir / "batch"
    decisions = batch / "decisions" / "agent-jev"
    requests = batch / "requests"
    if not decisions.is_dir() or not requests.is_dir():
        return None
    jev: dict[str, int] = defaultdict(int)
    unknown = 0
    for path in sorted(decisions.glob("*.json")):
        purpose = _jev_purpose(list(json.loads(path.read_text())["answers"]))
        if purpose is None:
            unknown += 1
        else:
            jev[purpose] += 1
    claude: dict[str, int] = defaultdict(int)
    for path in sorted(requests.glob("*.json")):
        req = json.loads(path.read_text())
        system = req.get("params", {}).get("system")
        if isinstance(system, list):
            system = "".join(str(b.get("text", "")) for b in system if isinstance(b, dict))
        if req.get("namespace") == "agent" and str(system).startswith(SYSTEM_PROMPT_OPENING):
            claude[_STEP_PURPOSE.get(str(req.get("step")), "unknown")] += 1
    return MeasuredEscalation(run_id=run_dir.name, jev_calls=dict(jev),
                              claude_calls=dict(claude), unattributed_jev_calls=unknown)


def _profile_run_ids(profile: dict[str, Any]) -> list[str]:
    """Run ids named in a usage profile (either schema), most frequent first."""
    ids: list[str] = []
    for entry in (profile.get("components") or {}).values():
        lines = entry.values() if isinstance(entry, dict) and "run_id" not in entry else [entry]
        ids += [str(x["run_id"]) for x in lines if isinstance(x, dict) and x.get("run_id")]
    return sorted(set(ids), key=lambda r: (-ids.count(r), r))


def _find_escalation(profile: dict[str, Any], profile_path: Path) -> MeasuredEscalation | None:
    for run_id in _profile_run_ids(profile):
        for root in dict.fromkeys([profile_path.parent, RUNS_ROOT]):
            found = measured_escalation(root / run_id)
            if found is not None and found.jev_calls:
                return found
    return None


# ------------------------------------------------------------------ the meters


class _Calls:
    """Rendered requests per component: (chars of request JSON, model). ``reused``: the
    requests an earlier run's stored answers cover (``--reuse-from``), same shape."""

    def __init__(self) -> None:
        self.requests: dict[str, list[tuple[int, str]]] = defaultdict(list)
        self.reused: dict[str, list[tuple[int, str]]] = defaultdict(list)


class _NotReused(BaseException):
    """The request in progress has no reusable answer (plan-internal)."""


def _chars(params: dict[str, Any]) -> int:
    return len(canonical_json({k: v for k, v in params.items()
                               if k not in ("model", "max_tokens")}))


class _ReuseLookup:
    """A ``messages.create`` stand-in answering from an earlier run's store, request id by
    request id, exactly as ``BatchStore.replay`` numbers them (turns per namespace/case).
    A case's first request with no reusable answer "breaks" the case: its answer is
    unknown offline, so every later request of the case is counted new."""

    def __init__(self, reuse: ReuseSource, namespace: str):
        self.reuse = reuse
        self.namespace = namespace
        self.messages = self
        self.turns: dict[str, int] = defaultdict(int)
        self.broken: set[str] = set()
        self.scope: tuple[str, str] = ("", "")
        self.hits: list[int] = []

    def create(self, **params: Any) -> Message:
        case_id, step = self.scope
        body = canonical_json(params)
        turn = self.turns[case_id]
        self.turns[case_id] += 1
        rid = request_id(self.namespace, case_id, step, turn, body)
        found = None if case_id in self.broken else self.reuse.answer(rid, json.loads(body))
        if found is None:
            self.broken.add(case_id)
            raise _NotReused(rid)
        self.hits.append(_chars(params))
        return Message.model_validate(found["message"])


class PromptMeter:
    """An ``LLMClient`` that renders each request exactly as ``AnthropicLLM`` would,
    records its size, and answers with the offline stand-ins so the run continues.

    With ``reuse``, a request an earlier batch run answered (same request id and JSON) is
    answered with that stored answer and counted as reused; from a case's first request
    without one, the case continues on stand-in answers and every later request is new."""

    release_valid = False

    def __init__(self, settings: Settings, calls: _Calls, *, component: str, model: str,
                 step_keys: bool = True, reuse: ReuseSource | None = None,
                 namespace: str = "agent"):
        self.model_name = model
        self._calls = calls
        self._component = component
        self._step_keys = step_keys
        self._render = AnthropicLLM(
            model=model, effort=settings.models.effort, max_tokens=settings.pipeline.llm.max_tokens,
            input_usd_per_mtok=0.0, output_usd_per_mtok=0.0, per_case_max_cost_usd=math.inf,
            per_run_max_cost_usd=math.inf, client=object())
        from agentz.pipeline import STUB_HANDLERS

        self._decide = StubDecisionModel({**dict(STUB_HANDLERS), **HEURISTIC_HANDLERS})
        self._stub = StubLLM()
        self._lookup = _ReuseLookup(reuse, namespace) if reuse is not None else None
        self._replay = (AnthropicLLM.from_settings(
            settings, client=self._lookup, model=model, run_budget=RunBudget(math.inf),
            price_factor=BATCH_PRICE_FACTOR) if self._lookup is not None else None)

    def is_broken(self, case_id: str) -> bool:
        return self._lookup is None or case_id in self._lookup.broken

    def break_case(self, case_id: str) -> None:
        if self._lookup is not None:
            self._lookup.broken.add(case_id)

    def _reused[T](self, step: StepName, case_id: str, purpose: str | None,
                   call: Any) -> T | None:
        """``call(llm)`` answered from the earlier run, or None (count it new)."""
        if self._lookup is None or self._replay is None or case_id in self._lookup.broken:
            return None
        self._lookup.scope = (case_id, step.value)
        self._lookup.hits = []
        try:
            out: T = call(self._replay)
        except _NotReused:
            return None  # the whole call is counted new on the stand-in path
        except LLMError:
            self._commit(step, purpose)  # a stored refusal or truncation: reused as it is
            raise
        self._commit(step, purpose)
        return out

    def _commit(self, step: StepName, purpose: str | None) -> None:
        assert self._lookup is not None
        self._calls.reused[self._key(step, purpose)] += [
            (n, self.model_name) for n in self._lookup.hits]

    def _key(self, step: StepName, purpose: str | None) -> str:
        if not self._step_keys:
            return self._component
        return f"{self._component}:{step_key(step.value, purpose)}"

    def _record(self, step: StepName, params: dict[str, Any], purpose: str | None = None
                ) -> None:
        body = {k: v for k, v in params.items() if k not in ("model", "max_tokens")}
        self._calls.requests[self._key(step, purpose)].append(
            (len(canonical_json(body)), self.model_name))

    def structured[S: BaseModel](
        self, *, step: StepName, case_id: str, system: str, user: str,
        payload: dict[str, Any], schema: type[S],
    ) -> LLMResult[S]:
        decision = issubclass(schema, ClaudeDecisionReply)
        purpose = payload.get("purpose") if decision else None
        reused: LLMResult[S] | None = self._reused(
            step, case_id, purpose, lambda llm: llm.structured(
                step=step, case_id=case_id, system=system, user=user, payload=payload,
                schema=schema))
        if reused is not None:
            return reused
        self._record(step, self._render.structured_params(system, user, schema), purpose)
        if decision:
            questions = {k: _QUESTIONS.validate_python(v) for k, v in payload["questions"].items()}
            res = self._decide.ask(purpose=payload["purpose"], case_id=case_id,
                                   state=payload["state"], questions=questions)
            reply = {"answers": {qid: dict(a.probabilities) for qid, a in res.answers.items()}}
            return LLMResult(output=schema.model_validate(reply), usage=ModelUsage(calls=1))
        return self._stub.structured(step=step, case_id=case_id, system=system, user=user,
                                     payload=payload, schema=schema)

    def tool_loop[S: BaseModel](
        self, *, step: StepName, case_id: str, system: str, user: str,
        payload: dict[str, Any], tools: list[ToolSpec], schema: type[S], max_tool_calls: int,
    ) -> LLMResult[S]:
        reused: LLMResult[S] | None = self._reused(
            step, case_id, None, lambda llm: llm.tool_loop(
                step=step, case_id=case_id, system=system, user=user, payload=payload,
                tools=tools, schema=schema, max_tool_calls=max_tool_calls))
        if reused is not None:
            return reused
        results: list[int] = []

        def wrap(t: ToolSpec) -> ToolSpec:
            def handler(args: dict[str, Any]) -> str:
                out = t.handler(args)
                results.append(len(out))
                return out
            return ToolSpec(t.name, t.description, t.input_schema, handler)

        try:
            res = self._stub.tool_loop(step=step, case_id=case_id, system=system, user=user,
                                       payload=payload, tools=[wrap(t) for t in tools],
                                       schema=schema, max_tool_calls=max_tool_calls)
        finally:
            messages: list[dict[str, Any]] = [{"role": "user", "content": user}]
            for n in [*results, None]:  # one turn per tool call, then the final answer
                self._record(step, self._render.tool_loop_params(system, messages, tools, schema))
                if n is not None:
                    messages = [*messages, {"role": "assistant", "content": "x" * 200},
                                {"role": "user", "content": "x" * n}]
        return res


class _JevMeter:
    """Counts Jev request sizes (input only is billed) and answers with the stand-ins.

    With ``reuse`` and a case not yet broken (see ``PromptMeter``), an answer the earlier
    run cached under the same key is reused and the real cascade rule (``rule``) decides
    which questions go on to Claude, as in the run. A new Jev answer breaks the case and
    is counted with the upper bound (every answer also goes to Claude)."""

    name = "jev"

    def __init__(self, calls: _Calls, component: str, model: str, fallback: DecisionModel | None,
                 *, reuse: ReuseSource | None = None, namespace: str = "agent-jev",
                 agent: PromptMeter | None = None, rule: CascadeDecisionModel | None = None):
        self._calls = calls
        self._component = component
        self._model = model
        self._fallback = fallback
        self._reuse = reuse
        self._namespace = namespace
        self._agent = agent
        self._rule = rule
        from agentz.pipeline import STUB_HANDLERS

        self._decide = StubDecisionModel({**dict(STUB_HANDLERS), **HEURISTIC_HANDLERS})

    def ask(self, *, purpose: str, case_id: str, state: str | dict[str, Any],
            questions: dict[str, Question]) -> DecisionResult:
        size = len(canonical_json([state, {k: q.model_dump() for k, q in questions.items()}]))
        if self._reuse is not None and not (self._agent and self._agent.is_broken(case_id)):
            path = self._reuse.decision_path(self._namespace,
                                             decision_key(purpose, case_id, state, questions))
            if path.is_file():
                self._calls.reused[self._component].append((size, self._model))
                first = DecisionResult.model_validate_json(path.read_text())
                if self._fallback is None or self._rule is None:
                    return first
                unsure = [q for q in questions if not self._rule.is_confident(first.answers[q])]
                if not unsure:
                    return first
                second = self._fallback.ask(purpose=purpose, case_id=case_id, state=state,
                                            questions={q: questions[q] for q in unsure})
                return DecisionResult(
                    answers={q: second.answers[q] if q in unsure else first.answers[q]
                             for q in questions},
                    usage=first.usage.add(second.usage))
        if self._agent is not None:
            self._agent.break_case(case_id)
        self._calls.requests[self._component].append((size, self._model))
        if self._fallback is not None:  # cascade upper bound: every answer also goes to Claude
            self._fallback.ask(purpose=purpose, case_id=case_id, state=state, questions=questions)
        return self._decide.ask(purpose=purpose, case_id=case_id, state=state,
                                questions=questions)


def _judge_meter(settings: Settings, calls: _Calls, judge: str, component: str) -> DecisionModel:
    model = settings.models.judge_model
    claude = ClaudeDecisionModel(
        PromptMeter(settings, calls, component=f"{component} (claude)", model=model,
                    step_keys=False), model)
    if judge == "claude":
        return claude
    jev_model = settings.decision.jev_model
    return _JevMeter(calls, f"{component} (jev)", jev_model,
                     claude if judge == "jev-cascade" else None)


# ------------------------------------------------------------------- usage profile


def _load_profile(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text()) if path.is_file() else {}
    except (OSError, ValueError):
        return {}


def step_key(step: str, purpose: str | None = None) -> str:
    """How a profile and a plan name the calls of one agent step: the step (``DECISION``),
    or ``classifier <purpose>`` for a Claude classifier call (charged to a step)."""
    return f"classifier {purpose}" if purpose else step


def step_usage_from_store(root: Path, *, namespace: str = "agent") -> dict[str, ModelUsage]:
    """Per step key (``step_key``): the Claude usage of one namespace, read from a batch
    store (read-only). A request sent with the classifier system prompt is counted under
    ``classifier <purpose>`` (purpose from the step it was charged to), as the plan counts
    it; every other request under its step."""
    out: dict[str, ModelUsage] = {}
    requests = root / "requests"
    for path in sorted(requests.glob("*.json")) if requests.is_dir() else []:
        req = json.loads(path.read_text())
        if req.get("namespace") != namespace:
            continue
        res_path = root / "results" / path.name
        res = json.loads(res_path.read_text()) if res_path.is_file() else {}
        if res.get("type") != "succeeded":
            continue
        system = req.get("params", {}).get("system")
        if isinstance(system, list):
            system = "".join(str(b.get("text", "")) for b in system if isinstance(b, dict))
        step = str(req.get("step"))
        classifier = str(system).startswith(SYSTEM_PROMPT_OPENING)
        key = step_key(step, _STEP_PURPOSE.get(step, "unknown") if classifier else None)
        u = res["message"]["usage"]
        line = ModelUsage(
            model=req["params"]["model"], vendor="Anthropic",
            input_tokens=u["input_tokens"] + (u.get("cache_creation_input_tokens") or 0)
            + (u.get("cache_read_input_tokens") or 0),
            output_tokens=u["output_tokens"], cost_usd=float(res.get("cost_usd", 0.0)), calls=1)
        out[key] = out[key].add(line) if key in out else line
    return dict(sorted(out.items()))


def step_usage_from_records(records: Sequence[CaseRecord]) -> dict[str, ModelUsage]:
    """Per step (``StepRecord.usage``), from a run's case results. A live run does not tell
    a Claude classifier call from the step's own call, so classifier calls are counted
    under the step they were charged to; prefer ``step_usage_from_store`` for batch runs."""
    out: dict[str, ModelUsage] = {}
    for rec in records:
        for step in rec.result.steps if rec.result is not None else []:
            if step.usage is None or not step.usage.calls:
                continue
            key = step_key(step.step.value)
            out[key] = out[key].add(step.usage) if key in out else step.usage
    return dict(sorted(out.items()))


def update_usage_profile(usage: dict[str, ModelUsage], *, run_id: str,
                         path: Path = PROFILE_PATH,
                         steps: dict[str, dict[str, ModelUsage]] | None = None) -> None:
    """Record measured usage per component and model after a paid run (estimates use it
    next time). Components: ``agent``, ``judge``, ``calibration``. A total that cannot be
    split by model is not recorded. ``steps`` (component -> step key -> usage) adds, under
    each model's line, a ``steps`` table with that model's calls and tokens per step, so
    the plan can use each step's own output size (the decision step's replies are far
    longer than the pooled mean)."""
    profile = _load_profile(path)
    if profile.get("schema") != PROFILE_SCHEMA:
        old = profile.get("components")
        profile = {"schema": PROFILE_SCHEMA, "components": {}}
        if old:
            profile["schema1_components_not_used"] = old
    comps = profile.setdefault("components", {})
    for key, u in usage.items():
        for model, line in u.lines().items():
            if not line.calls or model in (UNATTRIBUTED, "unknown"):
                continue
            entry: dict[str, Any] = {
                "vendor": line.vendor, "calls": line.calls, "input_tokens": line.input_tokens,
                "output_tokens": line.output_tokens, "cost_usd": line.cost_usd,
                "run_id": run_id}
            per_step = {
                name: {"calls": sl.calls, "input_tokens": sl.input_tokens,
                       "output_tokens": sl.output_tokens, "cost_usd": sl.cost_usd}
                for name, su in sorted((steps or {}).get(key, {}).items())
                for m, sl in su.lines().items() if m == model and sl.calls}
            if per_step:
                entry["steps"] = per_step
            comps.setdefault(key, {})[model] = entry
    profile["updated_at"] = datetime.now(UTC).isoformat()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(profile, indent=1, sort_keys=True) + "\n")


def _measured(profile: dict[str, Any], component: str, model: str) -> dict[str, Any] | None:
    if profile.get("schema") != PROFILE_SCHEMA:
        return None
    entry = profile.get("components", {}).get(component, {}).get(model)
    return entry if entry and entry.get("calls") else None


def _output_tokens(settings: Settings, profile: dict[str, Any], component: str, model: str,
                   step: str | None = None) -> tuple[float, str]:
    """Output tokens per call for a Claude component (and, when the profile measured it,
    for one of its steps), and where the figure comes from."""
    entry = _measured(profile, component, model)
    measured_step = ((entry or {}).get("steps") or {}).get(step) if step else None
    if measured_step and measured_step.get("calls"):
        mean = measured_step["output_tokens"] / measured_step["calls"]
        return mean, (f"MEASURED: {mean:.0f}/call for {step} over {measured_step['calls']} "
                      f"calls, run {entry.get('run_id')}")  # type: ignore[union-attr]
    sources = [(component, "")]
    if component == "calibration":
        sources.append(("judge", "the judge's figure; calibration not measured yet, "))
    for key, prefix in sources:
        entry = _measured(profile, key, model)
        if entry:
            mean = entry["output_tokens"] / entry["calls"]
            return mean, (f"MEASURED: {prefix}{mean:.0f}/call over {entry['calls']} calls, "
                          f"run {entry.get('run_id')}")
    n = settings.pipeline.llm.assumed_output_tokens_per_call
    return float(n), f"ASSUMED: {n}/call (pipeline.llm.assumed_output_tokens_per_call)"


# --------------------------------------------------------------------------- plan


def plan_paid_run(
    settings: Settings,
    *,
    split: SplitData | None,
    cases: Sequence[CaseInput],
    world: World | None = None,
    agent_factory: Any | None,
    standin: AgentSpec | None = None,
    judge: str | None,
    calibration_items: dict[str, list[CalibrationItem]] | None,
    mode: str,
    live_sample: int = 0,
    paid_agent: bool,
    paid_judge: bool,
    profile_path: Path = PROFILE_PATH,
    reuse: ReuseSource | None = None,
) -> SpendPlan:
    """Estimate a paid run offline. ``agent_factory(world, llm, decision) -> KycAgent``
    builds the paid agent around metered stand-ins; ``standin`` is an offline agent
    whose results a paid judge would read."""
    calls = _Calls()
    models: dict[str, str] = {}
    records: list[CaseRecord] = []
    world = world if world is not None else (split.world if split is not None else None)
    if paid_agent and agent_factory is not None and world is not None:
        model = settings.models.agent_model
        meter = PromptMeter(settings, calls, component="agent", model=model, reuse=reuse)
        backend = settings.decision.backend
        decision: DecisionModel
        if backend == "jev":
            cfg = settings.decision
            fb = ClaudeDecisionModel(meter, model) if cfg.cascade else None
            rule = (CascadeDecisionModel(StubDecisionModel({}), None, yes_at=cfg.yes_at,
                                         no_at=cfg.no_at, min_confidence=cfg.min_confidence)
                    if cfg.cascade else None)
            decision = _JevMeter(calls, "agent classifiers (jev)", cfg.jev_model, fb,
                                 reuse=reuse, agent=meter, rule=rule)
        else:
            decision = ClaudeDecisionModel(meter, model)
        models["agent"] = model
        models["agent decision backend"] = backend
        for case in cases:
            agent: KycAgent = agent_factory(world, meter, decision)
            result = agent.run(case.model_copy(deep=True))
            records.append(CaseRecord(case_id=case.case_id, result=result, crashed=False,
                                      wall_ms=0))
    if not records and paid_judge and standin is not None and split is not None:
        out = run_split(standin, split, settings, runs_root=None)
        records = [r for r in out.records if r.case_id in {c.case_id for c in cases}]
    judge_items = 0
    if paid_judge and judge is not None:
        models["judge"] = f"{judge} ({settings.models.judge_model})"
        if split is not None and records and world is not None:
            pairs = [(split.labels[r.case_id], r) for r in records]
            meter_judge = _judge_meter(settings, calls, judge, "judge")
            judged = compute_judged_metrics(pairs, world, meter_judge, settings,
                                            cases={c.case_id: c for c in cases},
                                            gate_reason=None)
            judge_items = judged.items_asked
        if calibration_items is not None:
            run_calibration(_judge_meter(settings, calls, judge, "calibration"),
                            calibration_items, settings)
    n_cal = sum(len(v) for v in (calibration_items or {}).values()) if paid_judge else 0

    profile = _load_profile(profile_path)
    llm = settings.pipeline.llm
    factor = BATCH_PRICE_FACTOR if mode == "batch" else 1.0
    comps: list[ComponentEstimate] = []
    in_basis = f"estimated: request characters / {CHARS_PER_TOKEN:g}"
    for key in sorted(set(calls.requests) | set(calls.reused)):
        reqs, reused_reqs = calls.requests.get(key, []), calls.reused.get(key, [])
        model_id = (reqs or reused_reqs)[0][1]
        jev = key.endswith("(jev)")
        if jev:
            out_per, basis = 0.0, "not billed (Jev bills input only)"
            f = 1.0
        else:
            component = key.split(":")[0].split(" (")[0]
            step = key.split(":", 1)[1] if ":" in key else None
            out_per, basis = _output_tokens(settings, profile, component, model_id, step)
            f = factor

        def price(rs: list[tuple[int, str]], jev: bool = jev, out_per: float = out_per,
                  f: float = f) -> tuple[int, float]:
            tokens = sum(math.ceil(chars / CHARS_PER_TOKEN) for chars, _ in rs)
            if jev:
                return tokens, tokens * settings.decision.jev_price_per_mtok_usd / 1e6
            return tokens, (tokens * llm.input_usd_per_mtok + len(rs) * out_per
                            * llm.output_usd_per_mtok) / 1e6 * f

        in_tok, cost = price(reqs)
        _, reused_cost = price(reused_reqs)
        comps.append(ComponentEstimate(
            name=key, vendor="TypeSafe Jev" if jev else "Anthropic", model=model_id,
            calls=len(reqs), input_tokens=in_tok, output_tokens=round(len(reqs) * out_per),
            output_basis=basis, price_factor=f, cost_usd=cost, input_basis=in_basis,
            reused_calls=len(reused_reqs), reused_cost_usd=reused_cost))
    escalation = None
    if paid_agent and settings.decision.backend == "jev" and settings.decision.cascade:
        escalation = _find_escalation(profile, profile_path)
    if escalation is not None:
        for i, c in enumerate(comps):
            purpose = c.name.removeprefix("agent:classifier ")
            if c.name == purpose or c.vendor != "Anthropic":
                continue
            rate = escalation.rate(purpose)
            if rate is None:
                comps[i] = c.model_copy(update={
                    "expected_cost_usd": c.cost_usd, "expected_basis":
                    f"no Jev {purpose} calls in run {escalation.run_id}: upper bound kept"})
                continue
            comps[i] = c.model_copy(update={
                "expected_cost_usd": c.cost_usd * rate, "expected_basis": (
                    f"MEASURED: {escalation.claude_calls.get(purpose, 0)} Claude / "
                    f"{escalation.jev_calls[purpose]} Jev {purpose} calls = {rate:.1%} "
                    f"escalated, run {escalation.run_id}")})
    if live_sample and records:
        # Live calls cannot reuse batch answers: the full per-case cost, reused requests
        # priced as new.
        agent = [c for c in comps if c.name.startswith("agent")]
        per_case = (sum(c.cost_usd + c.reused_cost_usd for c in agent) / factor
                    / max(1, len(records)))
        expected = None
        if any(c.expected_cost_usd is not None for c in agent):
            expected = sum((c.cost_usd if c.expected_cost_usd is None else c.expected_cost_usd)
                           + c.reused_cost_usd for c in agent
                           ) / factor / max(1, len(records)) * live_sample
        comps.append(ComponentEstimate(
            name=f"live latency sample ({live_sample} cases)", vendor="Anthropic",
            model=settings.models.agent_model, calls=0, input_tokens=0, output_tokens=0,
            output_basis="per-case mean of the agent estimate", price_factor=1.0,
            cost_usd=per_case * live_sample, input_basis="per-case mean of the agent estimate",
            expected_cost_usd=expected,
            expected_basis="per-case mean of the expected agent estimate" if expected else ""))
    method = [
        (f"Input tokens: characters of each exact request JSON / {CHARS_PER_TOKEN:g} (no "
         "tokenizer offline). Requests are rendered by running the real pipeline, judge and "
         "calibration offline with stand-in answers (stub model, stub classifiers)."),
        ("Calls per case come from that offline run: the stand-in model makes one media "
         "search; a real model may make up to pipeline.media_max_tool_calls, so tool-loop "
         "turns may be higher."),
        (f"Output tokens per call: MEASURED is the mean a paid run recorded in {profile_path} "
         "for that component, model and, when the profile has it, step (an agent step or "
         "classifier purpose; else the component's pooled mean; calibration uses the judge's "
         "when it has none of its own); ASSUMED is "
         f"pipeline.llm.assumed_output_tokens_per_call = {llm.assumed_output_tokens_per_call}."),
        (f"Prices: ${llm.input_usd_per_mtok:g} in / ${llm.output_usd_per_mtok:g} out per "
         "million tokens (pipeline.llm)" + (", times 0.5 for the Message Batches API."
                                            if mode == "batch" else
                                            ", standard (live) prices.")),
    ]
    if profile.get("components") and profile.get("schema") != PROFILE_SCHEMA:
        method.append(f"{profile_path} is in the old format (one total per component, which "
                      "mixed Claude and Jev tokens); it is not used. The next paid run, or "
                      "'agentz eval report --profile', rewrites it per model.")
    if settings.decision.backend == "jev" or (judge or "").startswith("jev"):
        method.append(f"Jev: ${settings.decision.jev_price_per_mtok_usd:g} per million input "
                      "tokens; a cascade is counted as if every answer also went to Claude "
                      "(upper bound). The estimate and the cap check use that upper bound.")
    if escalation is not None:
        method.append(
            f"EXPECTED (agent cascade): each Claude classifier component scaled by the "
            f"escalation rate MEASURED in run {escalation.run_id} (Claude classifier calls / "
            f"Jev calls, per purpose, from its batch store; a Jev answer's purpose is read "
            f"from its question ids). Shown for information only; it is not the cap check."
            + (f" {escalation.unattributed_jev_calls} cached Jev answer(s) had no "
               "recognisable purpose." if escalation.unattributed_jev_calls else ""))
    elif paid_agent and settings.decision.backend == "jev" and settings.decision.cascade:
        method.append("EXPECTED (agent cascade): not shown; no paid run with a batch store "
                      f"is named in {profile_path}, so no escalation rate was measured.")
    if paid_judge or (paid_agent and (settings.decision.backend != "jev"
                                      or settings.decision.cascade)):
        method.append(
            f"Re-asks: a Claude classifier or judge reply that is rejected (invalid content or "
            f"truncated) is asked once more (at most {MAX_REASKS} re-ask per item). The "
            "stand-in answers are never rejected, so re-asks are not in the estimate; the "
            "cap is checked again, on real spend, before the round that sends them.")
    if reuse is not None:
        method.append(
            f"Reuse (--reuse-from {reuse.run_dir}): the agent is run offline on the stored "
            "answers of that run wherever a request has the same request id and the same "
            "JSON (Jev answers: the same cache key; the cascade rule then decides which "
            "questions go to Claude, as in the run). A case's first request without a "
            "stored answer is new, and so is every later request of that case (its answers "
            "are unknown offline; an upper bound). Reused requests are not priced; judge "
            "requests are all counted new here, though the run reuses any that match. The "
            "cap is checked on the new requests only.")
    return SpendPlan(
        mode=mode, models=models, cases=len(cases), judge_items=judge_items,
        calibration_items=n_cal, live_sample=live_sample, components=comps,
        cost_usd=sum(c.cost_usd for c in comps), cap_usd=settings.budgets.per_run_max_cost_usd,
        method=method, reuse_source=str(reuse.run_dir) if reuse is not None else None)


def format_plan(plan: SpendPlan, *, paid: bool) -> str:
    lines = [
        "PAID RUN PLAN" + ("" if paid else " (dry run: nothing has been called)"),
        f"  mode: {plan.mode}" + (" (Message Batches API, half the standard price)"
                                  if plan.mode == "batch" else " (live Messages API)"),
        "  models: " + (", ".join(f"{k}={v}" for k, v in plan.models.items()) or "none"),
        f"  cases: {plan.cases}; judge items: {plan.judge_items}; calibration items: "
        f"{plan.calibration_items}" + (f"; live latency sample: {plan.live_sample} cases"
                                       if plan.live_sample else ""),
        f"  estimated cost: ${plan.cost_usd:.2f}"
        + (" (UPPER BOUND: every Jev answer also sent to Claude)"
           if plan.expected_cost_usd is not None else ""),
    ]
    if plan.expected_cost_usd is not None:
        lines.append(f"  expected cost: ${plan.expected_cost_usd:.2f} (MEASURED escalation "
                     "rates; information only, the cap is checked on the upper bound)")
    if plan.reuse_source is not None:
        reused = sum(c.reused_calls for c in plan.components)
        new = sum(c.calls for c in plan.components)
        lines.append(f"  reuse from {plan.reuse_source}: {reused} request(s) reused, {new} new; "
                     f"the costs above price new requests only (without reuse the estimate "
                     f"would be ${plan.cost_without_reuse_usd:.2f})")
    for c in plan.components:
        reuse_note = (f"; {c.reused_calls} reused, not paid (~${c.reused_cost_usd:.4f} if "
                      "asked again)" if plan.reuse_source is not None else "")
        lines.append(f"    {c.name:34s} {c.vendor} {c.model}: {c.calls} new calls, "
                     f"${c.cost_usd:.4f}{reuse_note}" if plan.reuse_source is not None else
                     f"    {c.name:34s} {c.vendor} {c.model}: {c.calls} calls, "
                     f"${c.cost_usd:.4f}")
        lines.append(f"      in  ~{c.input_tokens:,} tokens ({c.input_basis or 'n/a'})")
        lines.append(f"      out ~{c.output_tokens:,} tokens ({c.output_basis})")
        if c.expected_cost_usd is not None:
            lines.append(f"      expected ${c.expected_cost_usd:.4f} ({c.expected_basis})")
    lines.append("  how it was estimated:")
    lines += [f"    - {m}" for m in plan.method]
    verdict = "within the cap" if plan.within_cap else "EXCEEDS the cap: the run will refuse"
    lines.append(f"  cap: ${plan.cap_usd:.2f} (budgets.per_run_max_cost_usd, env "
                 f"AGENTZ_MAX_RUN_COST_USD): {verdict}")
    if plan.live_sample:
        lines.append(f"  one cap for the whole run: the estimate above includes the live "
                     f"latency sample, which may spend only what the batch rounds leave of "
                     f"${plan.cap_usd:.2f}, and batch rounds after it count what it spent")
    return "\n".join(lines)
