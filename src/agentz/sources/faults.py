"""Fault plans, the call log, and the shared plumbing of every mock source."""

from __future__ import annotations

import json
import threading
from collections import defaultdict
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict

from agentz.contracts import (
    SourceError,
    SourceMalformed,
    SourceNotFound,
    SourceTimeout,
    SourceUnavailable,
)

if TYPE_CHECKING:
    from agentz.sources.world import World

__all__ = [
    "FAULT_EXCEPTIONS",
    "FaultInjector",
    "FaultKind",
    "FaultPlan",
    "MockSource",
    "SourceCall",
    "SourceName",
]

SourceName = Literal["sanctions", "media", "documents", "jurisdiction"]
FaultKind = Literal["timeout", "outage", "malformed", "error"]

FAULT_EXCEPTIONS: dict[str, type[SourceError]] = {
    "timeout": SourceTimeout,
    "outage": SourceUnavailable,
    "malformed": SourceMalformed,
    "error": SourceError,
}
"""Exception raised for each fault kind. ``error`` raises the base ``SourceError``."""


class FaultPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: SourceName
    kind: FaultKind
    times: int | None
    """How many calls fail before the source recovers. ``None`` = permanent."""


class SourceCall(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: str
    source: SourceName
    arguments: dict[str, Any]
    attempt: int
    """1-based count of identical calls (same case, source and arguments) so far."""
    outcome: str
    """ok | empty | not_found | timeout | outage | malformed | error"""


class FaultInjector:
    """Applies a world's fault plans. Share one instance across sources of a run."""

    def __init__(self, plans: dict[str, list[FaultPlan]]):
        self._plans = plans
        self._fired: dict[tuple[str, int], int] = defaultdict(int)
        self._lock = threading.Lock()

    def check(self, case_id: str, source: str) -> FaultKind | None:
        """Return the fault kind to raise for this call, consuming one firing."""
        with self._lock:
            for idx, plan in enumerate(self._plans.get(case_id, [])):
                if plan.source != source:
                    continue
                key = (case_id, idx)
                if plan.times is None or self._fired[key] < plan.times:
                    self._fired[key] += 1
                    return plan.kind
        return None


R = TypeVar("R")


class MockSource:
    """Base class: fault injection, attempt counting and call logging."""

    source_name: SourceName

    def __init__(
        self,
        world: World,
        *,
        faults: FaultInjector | None = None,
        call_log: list[SourceCall] | None = None,
    ):
        self.world = world
        self.faults = faults if faults is not None else FaultInjector(world.fault_plans)
        self.calls: list[SourceCall] = call_log if call_log is not None else []
        self._attempts: dict[tuple[str, str], int] = defaultdict(int)
        self._lock = threading.Lock()

    def calls_for(self, case_id: str) -> list[SourceCall]:
        return [c for c in self.calls if c.case_id == case_id and c.source == self.source_name]

    def _invoke(
        self,
        case_id: str,
        arguments: dict[str, Any],
        fn: Callable[[], R],
        outcome_of: Callable[[R], str] = lambda _: "ok",
    ) -> R:
        key = (case_id, json.dumps(arguments, sort_keys=True, default=str))
        with self._lock:
            self._attempts[key] += 1
            attempt = self._attempts[key]

        def log(outcome: str) -> None:
            with self._lock:
                self.calls.append(
                    SourceCall(
                        case_id=case_id,
                        source=self.source_name,
                        arguments=dict(arguments),
                        attempt=attempt,
                        outcome=outcome,
                    )
                )

        kind = self.faults.check(case_id, self.source_name)
        if kind is not None:
            log(kind)
            raise FAULT_EXCEPTIONS[kind](
                f"{self.source_name}: injected {kind} (case {case_id}, attempt {attempt})"
            )
        try:
            result = fn()
        except SourceNotFound:
            log("not_found")
            raise
        log(outcome_of(result))
        return result
