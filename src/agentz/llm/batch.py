"""Batch mode: record-and-replay over the Anthropic Message Batches API.

Owner requirement (2026-12-19): eval runs against the real model that do not
need a live answer go through the Message Batches API (half the standard price;
most batches finish within an hour, at most 24 hours).

How it works. ``BatchLLM`` is an ``LLMClient``. Every model request gets a
stable id: a hash of (namespace, case id, step, turn index within the case,
the exact request JSON). A request whose result is on disk is answered from
the cache; any other request is recorded and ``BatchPending`` is raised, which
ends that case for this round. The driver (``BatchDriver.run``) runs every
unfinished case, collects the pending requests across all cases, checks the
spend, submits ONE batch, waits, stores the results, and runs the pending cases
again from the start. The pipeline and the mock sources are deterministic, so
a replay reaches the next model call. Rounds = the most model turns any case
needs. After the last round the caller replays everything once more (the
"final replay"); only that replay may write results, audit records or review
entries.

Safety properties:

* Exact replay. Each case's ordered request ids are kept on disk. A replayed
  case must issue byte-identical requests in the same order; anything else
  raises ``ReplayMismatch`` and stops the run (a non-deterministic pipeline
  would otherwise silently pay twice).
* Resumable. The cache, the transcripts and the batch ledger live under the
  run directory. A stopped run picks up its submitted batches instead of
  resubmitting them; a submission the ledger cannot confirm stops the run.
* Spend check before every submit: spend so far (from the results, at batch
  prices, plus what the run spent outside the store, i.e. its live latency sample)
  plus the estimate for the pending requests must stay within
  ``budgets.per_run_max_cost_usd``.
* Reuse (``--reuse-from``, ``ReuseSource``): an earlier batch run's stored answer is
  imported (copied into this run's store, the source is only read) when a request this
  run makes has the same request id AND the request the earlier run stored under that
  id is the same JSON. An imported answer is replayed like any other, under the same
  exact-replay checks; it costs this run nothing (``cost_usd`` 0, ``source_cost_usd``
  kept) and is marked ``reused_from``. Only succeeded answers are imported.
* No fallbacks in batch (the API refuses ``fallbacks``): a refusal comes back
  as a message with ``stop_reason == "refusal"`` and is recorded as a refusal.
* Re-asks: ``ClaudeDecisionModel`` asks once more when a reply is rejected, with the
  same request marked ``payload["attempt"] = 2``. A re-ask is keyed by the request id of
  the call it repeats (scope ``<case id>#reask-of:<request id>``, turn 0), not by the
  case's turn counter, so it never shifts the turns (and request ids) of the case's other
  requests, even when other requests of the case are pending in the same round. It is
  queued like any other request, answered in a later round under the same exact-replay
  and spend checks, and recorded in the ledger (event ``reask``, request id -> the
  request it repeats). A resumed run replays the stored re-ask; it never asks again.
* Errors: ``invalid_request_error`` is final (never retried). Other errors,
  cancelled and expired requests are resubmitted in the next round, at most
  ``max_submissions`` times in all; then the error is final. A final error is
  replayed as an API error, which the pipeline handles as an unavailable model.

``BatchControl`` derives from ``BaseException`` on purpose: the pipeline's
fail-closed ``except Exception`` handlers must not swallow a pending request.
"""

from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anthropic
from anthropic.types import Message
from pydantic import BaseModel

from agentz.config import Settings
from agentz.contracts import LLMResult, ToolSpec
from agentz.decision import DecisionModel, DecisionResult, DecisionUnavailable, Question
from agentz.llm.anthropic_llm import AnthropicLLM, RunBudget
from agentz.models import StepName

__all__ = [
    "BATCH_PRICE_FACTOR",
    "CHARS_PER_TOKEN",
    "REUSED_DECISIONS_FILE",
    "BatchControl",
    "BatchDriver",
    "BatchError",
    "BatchLLM",
    "BatchPending",
    "BatchRequestFailed",
    "BatchStore",
    "CachedDecision",
    "MissingAnswer",
    "PrefetchDecision",
    "ReplayMismatch",
    "ReuseSource",
    "SpendRefused",
    "canonical_json",
    "decision_key",
    "estimate_input_tokens",
    "request_id",
]

BATCH_PRICE_FACTOR = 0.5
"""Message Batches cost half the standard price."""
CHARS_PER_TOKEN = 1.9
"""Input-token estimate without a tokenizer: characters of the request JSON / 1.9.

Evidence (2026-12-19, first paid run, 40 golden cases, 708 batch requests): the stored
request JSON against the input tokens the API reported gave 2.33 characters a token
overall; 1.99 for the agent's requests (155; per request 1.59 to 2.80), 2.43 for judge
items (178) and 2.41 for calibration items (375). The earlier divisor, 3, under-estimated
input tokens by 20 to 34%. 1.9 sits below every component's measured ratio, so the
estimate errs high."""
NOT_RETRIED = frozenset({"invalid_request_error"})
MAX_REQUESTS_PER_BATCH = 100_000
MAX_BYTES_PER_BATCH = 200 * 1024 * 1024  # API limit 256 MB; keep a margin


class BatchControl(BaseException):
    """Control flow of batch replays. Never caught by the pipeline's error handlers."""


class BatchPending(BatchControl):
    """This request has no result yet; it is queued for the next batch."""


class ReplayMismatch(BatchControl):
    """A replay issued a different request than the recorded one. Fatal: the run stops."""


class MissingAnswer(BatchControl):
    """Read-only replay (``agentz eval report``): a request has no stored answer. Nothing
    is ever asked of a model instead."""


class BatchError(Exception):
    """The batch driver cannot continue (did not converge, unconfirmed submission, ...)."""


class SpendRefused(BatchError):
    """Submitting the pending requests could exceed the per-run cost cap."""


class BatchRequestFailed(anthropic.AnthropicError):
    """A batch request ended in a final error; replayed as an API error."""


# --------------------------------------------------------------------------- JSON


def to_json(obj: Any) -> Any:
    """Plain JSON, the way the SDK serialises request params (set fields only, API names)."""
    if isinstance(obj, anthropic.BaseModel):
        return to_json(obj.to_dict(mode="json"))
    if isinstance(obj, BaseModel):
        return to_json(obj.model_dump(mode="json", exclude_unset=True, by_alias=True))
    if isinstance(obj, Mapping):
        return {str(k): to_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json(v) for v in obj]
    return obj


def canonical_json(obj: Any) -> str:
    return json.dumps(to_json(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def estimate_input_tokens(params: Mapping[str, Any]) -> int:
    body = {k: v for k, v in params.items() if k not in ("model", "max_tokens")}
    return math.ceil(len(canonical_json(body)) / CHARS_PER_TOKEN)


def request_id(namespace: str, case_id: str, step: str, turn: int, body: str) -> str:
    """The batch custom_id of one request (``body``: its canonical JSON)."""
    digest = hashlib.sha256(
        json.dumps([namespace, case_id, step, turn, body], separators=(",", ":")).encode()
    ).hexdigest()
    return f"r{digest[:48]}"  # custom_id: 1-64 of [a-zA-Z0-9_-]


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _write_json(path: Path, data: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


# -------------------------------------------------------------------------- reuse


class ReuseSource:
    """Answers stored by an earlier batch run, offered to a new run. Read-only.

    ``run_dir`` is the earlier run's directory (or its ``batch`` directory). A model
    answer is offered only when it succeeded and the request stored under the same id is
    the same JSON as the new request; a cached decision answer (e.g. Jev) is keyed by a
    hash of its full question, so a key match is an exact match. Counts of what was
    offered are kept per namespace for the run's log."""

    def __init__(self, run_dir: Path):
        root = run_dir / "batch" if (run_dir / "batch").is_dir() else run_dir
        if not (root / "results").is_dir() or not (root / "requests").is_dir():
            raise BatchError(f"{run_dir} has no batch store (results/ and requests/) to reuse")
        self.run_dir = run_dir
        self.root = root
        self.answers_reused: dict[str, int] = defaultdict(int)
        self.decisions_reused: dict[str, int] = defaultdict(int)

    def answer(self, request_id: str, params: Any) -> dict[str, Any] | None:
        """The stored result for ``request_id`` if it succeeded and its stored request
        equals ``params``; else None."""
        result_path = self.root / "results" / f"{request_id}.json"
        request_path = self.root / "requests" / f"{request_id}.json"
        if not result_path.is_file() or not request_path.is_file():
            return None
        result = json.loads(result_path.read_text())
        if result.get("type") != "succeeded":
            return None
        stored = json.loads(request_path.read_text()).get("params")
        if canonical_json(stored) != canonical_json(params):
            return None
        return result

    def decision_path(self, namespace: str, key: str) -> Path:
        return self.root / "decisions" / namespace / f"{key}.json"

    def summary(self) -> dict[str, Any]:
        return {"source": str(self.run_dir),
                "model_answers": dict(sorted(self.answers_reused.items())),
                "decision_answers": dict(sorted(self.decisions_reused.items()))}


# -------------------------------------------------------------------------- store


class BatchStore:
    """Cache, transcripts and ledger of one batch run, under ``root`` (the run directory)."""

    def __init__(self, root: Path, *, input_usd_per_mtok: float, output_usd_per_mtok: float,
                 max_submissions: int = 3, read_only: bool = False,
                 reuse: ReuseSource | None = None):
        if reuse is not None and (read_only or reuse.root.resolve() == root.resolve()):
            raise BatchError("a batch store cannot reuse answers when read-only or from itself")
        self.root = root
        self.reuse = reuse
        """Answers of an earlier run, imported on a request-id and request match."""
        self.read_only = read_only
        """Rebuild from disk: never writes, and a request without a stored answer raises
        ``MissingAnswer`` instead of being queued."""
        self.requests_dir = root / "requests"
        self.results_dir = root / "results"
        if not read_only:
            for d in (self.requests_dir, self.results_dir):
                d.mkdir(parents=True, exist_ok=True)
        self.ledger_path = root / "ledger.jsonl"
        self.transcripts_path = root / "transcripts.json"
        self._in_price = input_usd_per_mtok * BATCH_PRICE_FACTOR / 1e6
        self._out_price = output_usd_per_mtok * BATCH_PRICE_FACTOR / 1e6
        self.max_submissions = max_submissions
        self._transcripts: dict[str, list[str]] = (
            json.loads(self.transcripts_path.read_text()) if self.transcripts_path.is_file()
            else {})
        self._results: dict[str, dict[str, Any]] = {
            p.stem: json.loads(p.read_text()) for p in self.results_dir.glob("*.json")}
        self._turns: dict[str, int] = defaultdict(int)
        self._pending: dict[str, dict[str, Any]] = {}
        self._issued = threading.local()  # the request id this thread issued last
        self.round_no = 0
        self.final = False

    # -- ledger

    def ledger(self) -> list[dict[str, Any]]:
        if not self.ledger_path.is_file():
            return []
        return [json.loads(x) for x in self.ledger_path.read_text().splitlines() if x.strip()]

    def log(self, event: str, **fields: Any) -> None:
        self._writable()
        with open(self.ledger_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"event": event, "at": _now(), **fields}, sort_keys=True) + "\n")

    def failed_submissions(self) -> dict[str, int]:
        """Request id -> submissions that ended without a result (errored, cancelled, ...)."""
        out: dict[str, int] = defaultdict(int)
        for e in self.ledger():
            if e["event"] == "ended":
                for rid, outcome in e.get("outcomes", {}).items():
                    if outcome != "succeeded":
                        out[rid] += 1
        return out

    # -- rounds

    def begin_round(self, *, final: bool = False) -> None:
        self.round_no += 1
        self.final = final
        self._turns.clear()
        self._pending.clear()

    def _writable(self) -> None:
        if self.read_only:
            raise BatchError(f"the batch store {self.root} is open read-only")

    def save(self) -> None:
        if self.read_only:
            return
        _write_json(self.transcripts_path, self._transcripts)

    def take_pending(self) -> dict[str, dict[str, Any]]:
        out, self._pending = self._pending, {}
        return out

    # -- replay

    @property
    def last_request_id(self) -> str | None:
        """The request id the calling thread's last ``replay`` issued."""
        return getattr(self._issued, "rid", None)

    def replay(self, namespace: str, case_id: str, step: str, params: Mapping[str, Any],
               *, reask_of: str | None = None) -> Message:
        """``reask_of``: this request asks again what request ``reask_of`` asked (its own
        scope and request id; see the module doc)."""
        body = canonical_json(params)
        keyed = case_id if reask_of is None else f"{case_id}#reask-of:{reask_of}"
        scope = f"{namespace}/{keyed}"
        turn = self._turns[scope]
        self._turns[scope] += 1
        rid = request_id(namespace, keyed, step, turn, body)
        self._issued.rid = rid
        extra = {"reask_of": reask_of} if reask_of is not None else {}
        if self.read_only:
            return self._stored(rid, scope, turn, step)
        seen = self._transcripts.setdefault(scope, [])
        if turn < len(seen):
            if seen[turn] != rid:
                raise ReplayMismatch(
                    f"{scope} turn {turn} ({step}) issued a request that differs from the one "
                    f"recorded in an earlier round ({seen[turn]} vs {rid}). The pipeline is not "
                    "deterministic; stopping so nothing is paid for twice.")
        elif self.final:
            raise ReplayMismatch(f"final replay of {scope} issued an unrecorded request (turn "
                                 f"{turn}, {step})")
        else:
            seen.append(rid)
        result = self._results.get(rid)
        if result is None and self.reuse is not None:
            result = self._import(rid, {"request_id": rid, "namespace": namespace,
                                        "case_id": case_id, "step": step, "turn": turn,
                                        **extra, "params": json.loads(body)})
        if result is not None:
            if result["type"] == "succeeded":
                return Message.model_validate(result["message"])
            raise BatchRequestFailed(f"batch request failed: {result.get('error_type')}")
        if self.final:
            raise ReplayMismatch(f"final replay of {scope} reached request {rid} with no result")
        self._pending[rid] = {"request_id": rid, "namespace": namespace, "case_id": case_id,
                              "step": step, "turn": turn, **extra, "params": json.loads(body)}
        raise BatchPending(rid)

    def _import(self, rid: str, request: dict[str, Any]) -> dict[str, Any] | None:
        """Copy an earlier run's answer to this exact request into this store."""
        assert self.reuse is not None
        found = self.reuse.answer(rid, request["params"])
        if found is None:
            return None
        self._writable()
        source = str(self.reuse.run_dir)
        data = {**found, "cost_usd": 0.0, "source_cost_usd": float(found.get("cost_usd", 0.0)),
                "reused_from": source}
        _write_json(self.requests_dir / f"{rid}.json", {**request, "reused_from": source})
        _write_json(self.results_dir / f"{rid}.json", data)
        self._results[rid] = data
        self.reuse.answers_reused[str(request["namespace"])] += 1
        return data

    def _stored(self, rid: str, scope: str, turn: int, step: str) -> Message:
        result = self._results.get(rid)
        if result is None:
            raise MissingAnswer(f"{scope} turn {turn} ({step}): no stored answer for request "
                                f"{rid} under {self.results_dir}")
        if result["type"] == "succeeded":
            return Message.model_validate(result["message"])
        raise BatchRequestFailed(f"batch request failed: {result.get('error_type')}")

    # -- results and money

    def cost(self, message: Message) -> float:
        u = message.usage
        cache_write = getattr(u, "cache_creation_input_tokens", None) or 0
        cache_read = getattr(u, "cache_read_input_tokens", None) or 0
        return ((u.input_tokens + 1.25 * cache_write + 0.1 * cache_read) * self._in_price
                + u.output_tokens * self._out_price)

    def store_success(self, request_id: str, message: Message) -> None:
        self._writable()
        data = {"type": "succeeded", "message": message.to_dict(mode="json"),
                "cost_usd": self.cost(message), "input_tokens": message.usage.input_tokens,
                "output_tokens": message.usage.output_tokens}
        _write_json(self.results_dir / f"{request_id}.json", data)
        self._results[request_id] = data

    def store_failure(self, request_id: str, error_type: str) -> None:
        self._writable()
        data = {"type": "errored", "error_type": error_type, "cost_usd": 0.0}
        _write_json(self.results_dir / f"{request_id}.json", data)
        self._results[request_id] = data

    def has_result(self, request_id: str) -> bool:
        return request_id in self._results

    @property
    def spent_usd(self) -> float:
        """Paid by THIS run (an imported answer's ``cost_usd`` is 0)."""
        return sum(float(r.get("cost_usd", 0.0)) for r in self._results.values())

    @property
    def reused_answers(self) -> int:
        return sum(1 for r in self._results.values() if r.get("reused_from"))

    def mean_output_tokens(self) -> float | None:
        outs = [r["output_tokens"] for r in self._results.values() if r["type"] == "succeeded"]
        return sum(outs) / len(outs) if outs else None

    def estimate_usd(self, params: Mapping[str, Any], output_tokens: float) -> float:
        return estimate_input_tokens(params) * self._in_price + output_tokens * self._out_price


# ----------------------------------------------------------------------- the LLM


class _ReplayMessages:
    def __init__(self, owner: BatchLLM):
        self._owner = owner

    def create(self, **params: Any) -> Message:
        return self._owner._replay(params)


class _ReplayClient:
    def __init__(self, owner: BatchLLM):
        self.messages = _ReplayMessages(owner)


class BatchLLM:
    """``LLMClient`` whose requests are answered from the batch cache (see module doc).

    The per-run cap is enforced by the driver before every submit, on real spend;
    inside a replay the run budget is unlimited so that every round and the final
    replay make the same decisions. The per-case cap still applies, at batch prices.
    """

    release_valid = True

    def __init__(self, settings: Settings, store: BatchStore, *, namespace: str, model: str):
        self.model_name = model
        self.namespace = namespace
        self._store = store
        self._local = threading.local()  # (case id, step) of the call in progress
        self._round = -1
        self._inner = AnthropicLLM.from_settings(
            settings, client=_ReplayClient(self), model=model,
            run_budget=RunBudget(math.inf), price_factor=BATCH_PRICE_FACTOR)

    def _enter(self, case_id: str, step: StepName, *, reask: bool = False) -> None:
        if self._store.round_no != self._round:  # each round replays from zero spend
            self._round = self._store.round_no
            self._inner.case_costs.clear()
            self._inner.run_cost = 0.0
        self._local.scope = (case_id, step.value)
        self._local.reask_of = None
        if reask:
            last = getattr(self._local, "last", None)
            if last is None or last[0] != case_id:
                raise ReplayMismatch(f"{self.namespace}/{case_id}: a re-ask with no preceding "
                                     "request of the same case to repeat")
            self._local.reask_of = last[1]

    def _replay(self, params: dict[str, Any]) -> Message:
        case_id, step = self._local.scope
        try:
            return self._store.replay(self.namespace, case_id, step, params,
                                      reask_of=self._local.reask_of)
        finally:
            self._local.last = (case_id, self._store.last_request_id)

    def structured[S: BaseModel](
        self, *, step: StepName, case_id: str, system: str, user: str,
        payload: dict[str, Any], schema: type[S],
    ) -> LLMResult[S]:
        # A re-ask (``payload["attempt"] > 1``) repeats this thread's previous request.
        self._enter(case_id, step, reask=int(payload.get("attempt", 1)) > 1)
        return self._inner.structured(step=step, case_id=case_id, system=system, user=user,
                                      payload=payload, schema=schema)

    def tool_loop[S: BaseModel](
        self, *, step: StepName, case_id: str, system: str, user: str,
        payload: dict[str, Any], tools: list[ToolSpec], schema: type[S], max_tool_calls: int,
    ) -> LLMResult[S]:
        self._enter(case_id, step)
        return self._inner.tool_loop(step=step, case_id=case_id, system=system, user=user,
                                     payload=payload, tools=tools, schema=schema,
                                     max_tool_calls=max_tool_calls)


# ------------------------------------------------------------- decision wrappers


REUSED_DECISIONS_FILE = "reused.jsonl"
"""In a cached-decision directory: one line per answer imported from ``--reuse-from`` (its
key, case id, purpose and source run), so a run can tell reused answers from paid ones."""


class CachedDecision:
    """Records a live (non-batch) decision backend's answers, e.g. Jev, so a replay
    round never asks (or pays) twice. Errors are not cached.

    Read-only (``inner=None``, for ``agentz eval report``): answers come from the
    cache only, and a missing one raises ``MissingAnswer``.

    With ``reuse`` (``--reuse-from``), a missing answer is first looked up under the same
    key in the earlier run's cache of ``namespace`` and copied in when found."""

    def __init__(self, inner: DecisionModel | None, directory: Path, *, name: str = "cached",
                 reuse: ReuseSource | None = None, namespace: str = ""):
        self.inner = inner
        self.name = inner.name if inner is not None else name
        self._dir = directory
        self._reuse = reuse if inner is not None else None
        self._namespace = namespace
        if inner is not None:
            directory.mkdir(parents=True, exist_ok=True)

    def ask(self, *, purpose: str, case_id: str, state: str | dict[str, Any],
            questions: dict[str, Question]) -> DecisionResult:
        key = decision_key(purpose, case_id, state, questions)
        path = self._dir / f"{key}.json"
        if path.is_file():
            return DecisionResult.model_validate_json(path.read_text())
        if self._reuse is not None:
            source = self._reuse.decision_path(self._namespace, key)
            if source.is_file():
                text = source.read_text()
                result = DecisionResult.model_validate_json(text)
                path.write_text(text)
                with open(self._dir / REUSED_DECISIONS_FILE, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"key": key, "case_id": case_id, "purpose": purpose,
                                         "reused_from": str(self._reuse.run_dir)},
                                        sort_keys=True) + "\n")
                self._reuse.decisions_reused[self._namespace] += 1
                return result
        if self.inner is None:
            raise MissingAnswer(f"{purpose} for {case_id}: no cached answer at {path}")
        result = self.inner.ask(purpose=purpose, case_id=case_id, state=state,
                                questions=questions)
        path.write_text(result.model_dump_json() + "\n")
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


class PrefetchDecision:
    """For judge rounds: a pending answer becomes "unavailable" so every other item
    is still asked in the same round. Used only before the final replay."""

    def __init__(self, inner: DecisionModel):
        self.inner = inner
        self.name = inner.name

    def ask(self, *, purpose: str, case_id: str, state: str | dict[str, Any],
            questions: dict[str, Question]) -> DecisionResult:
        try:
            return self.inner.ask(purpose=purpose, case_id=case_id, state=state,
                                  questions=questions)
        except BatchPending:
            raise DecisionUnavailable("answer pending in the batch") from None

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


# ------------------------------------------------------------------------ driver


class BatchDriver:
    """Runs rounds until no request is pending. ``client`` is an ``anthropic.Anthropic``
    (or a fake with the same ``messages.batches`` surface)."""

    def __init__(
        self,
        store: BatchStore,
        client: Any,
        *,
        cap_usd: float,
        assumed_output_tokens: float,
        poll_s: float = 60.0,
        max_wait_s: float = 25 * 3600,
        max_rounds: int = 40,
        sleep: Callable[[float], None] | None = None,
        log: Callable[[str], None] = print,
    ):
        self.store = store
        self.client = client
        self.cap_usd = cap_usd
        self.assumed_output_tokens = assumed_output_tokens
        self.poll_s = poll_s
        self.max_wait_s = max_wait_s
        self.max_rounds = max_rounds
        self._sleep = sleep or (lambda s: time.sleep(s))  # looked up at call time
        self._log = log
        self.other_spent_usd = 0.0
        """Spent by the same run outside this store (its live latency sample): the cap is
        one cap for the whole run, so every submit counts it."""

    @property
    def spent_usd(self) -> float:
        """Spent by this run so far: batch results plus ``other_spent_usd``."""
        return self.store.spent_usd + self.other_spent_usd

    def run(self, run_once: Callable[[], None], *, label: str) -> int:
        """Call ``run_once`` per round until nothing is pending. Returns batches submitted."""
        self.resume()
        submitted = 0
        for _ in range(self.max_rounds):
            self.store.begin_round()
            run_once()
            self.store.save()
            pending = self.store.take_pending()
            if not pending:
                self._log(f"[batch] {label}: every request answered "
                          f"(spent ${self.store.spent_usd:.4f} at batch prices)")
                return submitted
            submitted += self.submit(pending, label=label)
        raise BatchError(f"{label}: requests still pending after {self.max_rounds} rounds")

    # -- money

    def output_tokens_per_call(self) -> tuple[float, str]:
        measured = self.store.mean_output_tokens()
        if measured is not None:
            return measured, "measured mean of the results so far"
        return self.assumed_output_tokens, "assumed (no result yet)"

    def estimate(self, pending: Mapping[str, Mapping[str, Any]]) -> float:
        out, _ = self.output_tokens_per_call()
        return sum(self.store.estimate_usd(p["params"], out) for p in pending.values())

    # -- submit and collect

    def submit(self, pending: Mapping[str, Mapping[str, Any]], *, label: str) -> int:
        estimate = self.estimate(pending)
        spent = self.spent_usd
        out, basis = self.output_tokens_per_call()
        if spent + estimate > self.cap_usd:
            self.store.log("refused", round=self.store.round_no, requests=len(pending),
                           estimate_usd=estimate, spent_usd=spent, cap_usd=self.cap_usd,
                           other_spent_usd=self.other_spent_usd)
            raise SpendRefused(
                f"{label}: refusing to submit {len(pending)} request(s): spent ${spent:.4f} "
                f"(live sample ${self.other_spent_usd:.4f} included) + "
                f"estimate ${estimate:.4f} (output tokens per call {out:.0f}, {basis}) exceeds "
                f"the per-run cap ${self.cap_usd:.2f}. Raise AGENTZ_MAX_RUN_COST_USD or use "
                "--limit; rerunning the same command resumes from the cache.")
        batches = 0
        for chunk in self._chunks(pending):
            for rid, item in chunk.items():
                path = self.store.requests_dir / f"{rid}.json"
                if not path.is_file():
                    _write_json(path, dict(item))
            ids = sorted(chunk)
            reasks = {rid: chunk[rid]["reask_of"] for rid in ids if chunk[rid].get("reask_of")}
            if reasks:  # every re-ask, with the request it repeats
                self.store.log("reask", round=self.store.round_no, reask_of=reasks)
            self.store.log("submitting", round=self.store.round_no, request_ids=ids,
                           estimate_usd=self.estimate(chunk))
            batch = self.client.messages.batches.create(
                requests=[{"custom_id": rid, "params": chunk[rid]["params"]} for rid in ids])
            self.store.log("submitted", round=self.store.round_no, batch_id=batch.id,
                           request_ids=ids)
            self._log(f"[batch] {label}: round {self.store.round_no}, submitted {len(ids)} "
                      f"request(s) as {batch.id} (estimate ${self.estimate(chunk):.4f})"
                      + (f"; {len(reasks)} of them re-ask(s) of a rejected reply"
                         if reasks else ""))
            self.collect(batch.id, ids)
            batches += 1
        return batches

    def _chunks(self, pending: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
        chunks: list[dict[str, Any]] = [{}]
        size = 0
        for rid in sorted(pending):
            n = len(canonical_json(pending[rid]["params"]))
            if chunks[-1] and (len(chunks[-1]) >= MAX_REQUESTS_PER_BATCH
                               or size + n > MAX_BYTES_PER_BATCH):
                chunks.append({})
                size = 0
            chunks[-1][rid] = pending[rid]
            size += n
        return chunks

    def resume(self) -> None:
        """Collect batches a stopped run submitted; refuse if a submission is unconfirmed."""
        events = self.store.ledger()
        submitted = {e["batch_id"]: e["request_ids"] for e in events if e["event"] == "submitted"}
        ended = {e["batch_id"] for e in events if e["event"] == "ended"}
        confirmed = sum(1 for e in events if e["event"] == "submitted")
        attempted = sum(1 for e in events if e["event"] == "submitting")
        if attempted > confirmed:
            raise BatchError(
                f"the ledger {self.store.ledger_path} records a submission with no batch id "
                "(the run stopped while submitting). A batch may exist and be billed. Check "
                "the Console's batch list; if no batch was created, delete the last "
                "'submitting' line and rerun.")
        for batch_id, ids in submitted.items():
            if batch_id not in ended:
                self._log(f"[batch] resuming: collecting {batch_id}")
                self.collect(batch_id, ids)

    def collect(self, batch_id: str, request_ids: list[str]) -> None:
        waited = 0.0
        while True:
            batch = self.client.messages.batches.retrieve(batch_id)
            if batch.processing_status == "ended":
                break
            if waited >= self.max_wait_s:
                raise BatchError(f"batch {batch_id} still {batch.processing_status} after "
                                 f"{waited:.0f}s; rerun the same command to resume")
            self._sleep(self.poll_s)
            waited += self.poll_s
        outcomes: dict[str, str] = {}
        for line in self.client.messages.batches.results(batch_id):
            rid = line.custom_id
            r = line.result
            if r.type == "succeeded":
                self.store.store_success(rid, r.message)
                outcomes[rid] = "succeeded"
            elif r.type == "errored":
                kind = r.error.error.type
                outcomes[rid] = f"errored:{kind}"
                if kind in NOT_RETRIED:
                    self.store.store_failure(rid, kind)
            else:
                outcomes[rid] = r.type  # canceled | expired
        for rid in request_ids:
            outcomes.setdefault(rid, "missing")
        self.store.log("ended", batch_id=batch_id, outcomes=outcomes,
                       counts=dict(sorted(_count(outcomes).items())))
        failed = self.store.failed_submissions()
        for rid, outcome in outcomes.items():
            if outcome == "succeeded" or self.store.has_result(rid):
                continue
            if failed[rid] >= self.store.max_submissions:
                self.store.store_failure(rid, f"{outcome} after {self.store.max_submissions} "
                                              "submissions")


def decision_key(purpose: str, case_id: str, state: str | dict[str, Any],
                 questions: Mapping[str, Question]) -> str:
    """The cache key of one decision question set (``CachedDecision``)."""
    return hashlib.sha256(canonical_json(
        [purpose, case_id, state, {k: q.model_dump() for k, q in questions.items()}]
    ).encode()).hexdigest()[:48]


def _count(outcomes: Mapping[str, str]) -> dict[str, int]:
    out: dict[str, int] = defaultdict(int)
    for v in outcomes.values():
        out[v.split(":")[0]] += 1
    return dict(out)
