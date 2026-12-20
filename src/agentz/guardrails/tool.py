"""Tool guardrail: every source call of a case goes through one ``ToolGuard``.

It enforces, in this order: the per-step allow-list (least privilege), the call
budget, argument validation (including per-case document scoping), the
circuit breaker, then the call itself with a hard timeout and retries with
exponential backoff on retryable errors. Each attempt is traced as a
``ToolCall``; a successful result is cached under an idempotency key so a
repeated or retried call never records its evidence twice.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from typing import Any

from agentz.contracts import (
    SourceError,
    SourceMalformed,
    SourceNotFound,
    Sources,
    SourceTimeout,
    SourceUnavailable,
)
from agentz.models import StepName, ToolCall, application_evidence_id

__all__ = [
    "STEP_ALLOW_LIST",
    "BreakerRegistry",
    "BudgetExceeded",
    "CircuitBreaker",
    "CircuitOpen",
    "GuardViolation",
    "ToolGuard",
    "idempotency_key",
]

STEP_ALLOW_LIST: dict[StepName, frozenset[str]] = {
    StepName.INTAKE: frozenset(),
    StepName.DOCUMENT_VERIFICATION: frozenset({"documents"}),
    StepName.SANCTIONS_SCREENING: frozenset({"sanctions"}),
    StepName.ADVERSE_MEDIA: frozenset({"media"}),
    StepName.RISK_SCORING: frozenset({"jurisdiction"}),
    StepName.DECISION: frozenset(),
    StepName.COMPLIANCE_GUARDRAIL: frozenset(),
}
"""Which source each step may call. Everything else is refused."""

_RETRYABLE: tuple[type[SourceError], ...] = (SourceTimeout, SourceUnavailable)
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MAX_TEXT = 200


class GuardViolation(SourceError):
    """A call was refused before reaching the source (not allowed, bad arguments)."""


class BudgetExceeded(GuardViolation):
    """The per-case tool-call budget is spent."""


class CircuitOpen(SourceUnavailable):
    """The source's circuit is open; the call failed fast without reaching it."""


def idempotency_key(case_id: str, source: str, arguments: dict[str, Any]) -> str:
    blob = json.dumps([case_id, source, arguments], sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:24]


@dataclass
class CircuitBreaker:
    """Consecutive-failure breaker with one trial call after the cooldown."""

    threshold: int
    cooldown_s: float
    clock: Callable[[], float]
    failures: int = 0
    opened_at: float | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def allow(self) -> bool:
        with self._lock:
            if self.opened_at is None:
                return True
            if self.clock() - self.opened_at >= self.cooldown_s:
                self.opened_at = None  # half-open: let one trial through
                self.failures = self.threshold - 1
                return True
            return False

    def record(self, ok: bool) -> None:
        with self._lock:
            if ok:
                self.failures = 0
                self.opened_at = None
                return
            self.failures += 1
            if self.failures >= self.threshold:
                self.opened_at = self.clock()

    @property
    def is_open(self) -> bool:
        return self.opened_at is not None


class BreakerRegistry:
    """One breaker per source name. Share one registry to share source health."""

    def __init__(self, *, threshold: int, cooldown_s: float, clock: Callable[[], float]):
        self._threshold = threshold
        self._cooldown = cooldown_s
        self._clock = clock
        self._breakers: dict[str, CircuitBreaker] = {}
        self._lock = threading.Lock()

    def get(self, source: str) -> CircuitBreaker:
        with self._lock:
            if source not in self._breakers:
                self._breakers[source] = CircuitBreaker(
                    self._threshold, self._cooldown, self._clock
                )
            return self._breakers[source]


@dataclass
class _Cached:
    value: Any
    evidence_ids: list[str]


class ToolGuard:
    """Guards every source call of ONE case."""

    def __init__(
        self,
        *,
        case_id: str,
        sources: Sources,
        allowed_doc_ids: frozenset[str],
        max_attempts: int,
        base_delay_s: float,
        timeout_s: float,
        max_calls: int,
        breakers: BreakerRegistry,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
        executor: ThreadPoolExecutor,
    ):
        self.case_id = case_id
        self._sources = sources
        self._allowed_docs = allowed_doc_ids
        self._max_attempts = max_attempts
        self._base_delay = base_delay_s
        self._timeout = timeout_s
        self._max_calls = max_calls
        self._breakers = breakers
        self._clock = clock
        self._sleep = sleep
        self._executor = executor
        self._cache: dict[str, _Cached] = {}
        self.calls_made = 0
        self.trace: list[ToolCall] = []
        self.evidence_ids: list[str] = []
        """Every evidence id a source returned in this case, each recorded once."""

    @property
    def remaining_calls(self) -> int:
        return max(0, self._max_calls - self.calls_made)

    # ------------------------------------------------------------------ typed calls

    def screen(self, step: StepName, *, name: str, date_of_birth: str | None,
               country: str | None) -> Any:
        args = {"name": name, "date_of_birth": date_of_birth, "country": country}
        return self._call(step, "sanctions", args, lambda: self._sources.sanctions.screen(
            case_id=self.case_id, **args), lambda r: [h.evidence_id for h in r.hits])

    def search(self, step: StepName, *, query: str) -> Any:
        args = {"query": query}
        return self._call(step, "media", args, lambda: self._sources.media.search(
            case_id=self.case_id, query=query), lambda r: [a.evidence_id for a in r.articles])

    def document(self, step: StepName, *, doc_id: str) -> Any:
        args = {"doc_id": doc_id}
        return self._call(step, "documents", args, lambda: self._sources.documents.get(
            case_id=self.case_id, doc_id=doc_id), lambda r: [r.evidence_id])

    def jurisdiction(self, step: StepName, *, country: str) -> Any:
        args = {"country": country}
        return self._call(step, "jurisdiction", args, lambda: self._sources.jurisdiction.risk(
            case_id=self.case_id, country=country), lambda r: [r.evidence_id])

    def record_application(self, step: StepName) -> str:
        """Record the case's own application form as a returned evidence item (INTAKE only).

        It is the case's input, not a source call: no budget, retry or breaker. The trace
        entry (tool "application") lets programmatic grounding accept citations of it like
        any source item; ``application_evidence_id`` names only this case's form."""
        if step != StepName.INTAKE:
            self._trace("application", {"case_id": self.case_id}, "refused_not_allowed", 0, 0,
                        [])
            raise GuardViolation(f"step {step} may not record the application form")
        eid = application_evidence_id(self.case_id)
        self._trace("application", {"case_id": self.case_id}, "ok", 1, 0, [eid])
        if eid not in self.evidence_ids:
            self.evidence_ids.append(eid)
        return eid

    # -------------------------------------------------------------------- internals

    def _validate(self, source: str, args: dict[str, Any]) -> None:
        def text(key: str, *, optional: bool = False) -> None:
            value = args.get(key)
            if value is None and optional:
                return
            if not isinstance(value, str) or not value.strip() or len(value) > _MAX_TEXT:
                raise GuardViolation(f"{source}: argument {key!r} must be 1..{_MAX_TEXT} chars")

        if source == "sanctions":
            text("name")
            text("country", optional=True)
            dob = args.get("date_of_birth")
            if dob is not None and not (isinstance(dob, str) and _ISO_DATE.match(dob)):
                raise GuardViolation("sanctions: date_of_birth must be YYYY-MM-DD or null")
        elif source == "media":
            text("query")
        elif source == "documents":
            text("doc_id")
            if args["doc_id"] not in self._allowed_docs:
                raise GuardViolation(
                    f"documents: {args['doc_id']!r} is not one of this case's documents"
                )
        elif source == "jurisdiction":
            text("country")

    def _call(
        self,
        step: StepName,
        source: str,
        args: dict[str, Any],
        fn: Callable[[], Any],
        evidence_of: Callable[[Any], list[str]],
    ) -> Any:
        if source not in STEP_ALLOW_LIST.get(step, frozenset()):
            self._trace(source, args, "refused_not_allowed", 0, 0, [])
            raise GuardViolation(f"step {step} may not call source {source!r}")
        self._validate(source, args)
        key = idempotency_key(self.case_id, source, args)
        cached = self._cache.get(key)
        if cached is not None:
            return cached.value
        if self.calls_made >= self._max_calls:
            self._trace(source, args, "refused_budget", 0, 0, [])
            raise BudgetExceeded(f"tool-call budget of {self._max_calls} spent")
        self.calls_made += 1
        breaker = self._breakers.get(source)
        last_exc: SourceError | None = None
        for attempt in range(1, self._max_attempts + 1):
            if not breaker.allow():
                self._trace(source, args, "circuit_open", attempt, 0, [])
                raise CircuitOpen(f"{source}: circuit open") from last_exc
            started = self._clock()
            try:
                value = self._executor.submit(fn).result(timeout=self._timeout)
            except FutureTimeout:
                exc: SourceError = SourceTimeout(f"{source}: no answer in {self._timeout}s")
            except SourceError as err:
                exc = err
            else:
                breaker.record(True)
                ids = list(evidence_of(value))
                status = getattr(value, "status", "ok")
                self._trace(source, args, status, attempt, self._ms(started), ids)
                self._cache[key] = _Cached(value, ids)
                for eid in ids:
                    if eid not in self.evidence_ids:
                        self.evidence_ids.append(eid)
                return value
            breaker.record(False)
            self._trace(source, args, _status_of(exc), attempt, self._ms(started), [])
            last_exc = exc
            if not isinstance(exc, _RETRYABLE) or attempt == self._max_attempts:
                break
            self._sleep(self._base_delay * 2 ** (attempt - 1))
        assert last_exc is not None
        raise last_exc

    def _ms(self, started: float) -> int:
        return max(0, int((self._clock() - started) * 1000))

    def _trace(self, source: str, args: dict[str, Any], status: str, attempt: int,
               duration_ms: int, ids: list[str]) -> None:
        self.trace.append(ToolCall(tool=source, arguments=dict(args), evidence_ids=ids,
                                   status=status, attempt=attempt, duration_ms=duration_ms))


def _status_of(exc: SourceError) -> str:
    if isinstance(exc, SourceTimeout):
        return "timeout"
    if isinstance(exc, SourceUnavailable):
        return "outage"
    if isinstance(exc, SourceMalformed):
        return "malformed"
    if isinstance(exc, SourceNotFound):
        return "not_found"
    return "error"
