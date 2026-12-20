"""Shared helpers for the pipeline and LLM tests (imported by the other test files).

Tests MAY read labels to choose cases and assert expected behaviour; the product
code under test never does (see test_pipeline_isolation.py).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any

from agentz.config import Settings, load_settings
from agentz.contracts import LLMClient
from agentz.datasets.load import load_inputs, load_labels, load_world
from agentz.decision import DecisionError, DecisionUnavailable, Handler, StubDecisionModel
from agentz.llm import StubLLM
from agentz.models import CaseInput, GoldLabel, Segment
from agentz.pipeline import STUB_HANDLERS, build_agent
from agentz.pipeline.agent import KycPipeline
from agentz.sources import World

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = ROOT / "data" / "golden" / "v1"
SETTINGS: Settings = load_settings(env={})


class FakeClock:
    """Deterministic clock; ``sleep`` advances it instead of waiting."""

    def __init__(self, start: datetime | None = None):
        self.t = start or datetime(2026, 12, 19, 9, 0, tzinfo=UTC)
        self.slept: list[float] = []

    def __call__(self) -> datetime:
        self.t += timedelta(milliseconds=1)
        return self.t

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += timedelta(seconds=seconds)


@cache
def golden_world() -> World:
    return load_world(GOLDEN)


@cache
def golden_inputs() -> dict[str, CaseInput]:
    return {c.case_id: c for c in load_inputs(GOLDEN)}


@cache
def golden_labels() -> dict[str, GoldLabel]:
    return load_labels(GOLDEN)


def case(case_id: str) -> CaseInput:
    return golden_inputs()[case_id]


def label(case_id: str) -> GoldLabel:
    return golden_labels()[case_id]


def first(pred: Callable[[GoldLabel], bool]) -> str:
    """First golden case id whose label satisfies ``pred``."""
    return next(cid for cid, lab in golden_labels().items() if pred(lab))


def of_segment(segment: Segment, **notes: str) -> str:
    return first(lambda lab: lab.segment == segment
                 and all(lab.notes.get(k) == v for k, v in notes.items()))


def stub_decision(**overrides: Handler) -> StubDecisionModel:
    return StubDecisionModel({**STUB_HANDLERS, **overrides})


class DownDecisionModel:
    """A decision backend that is unavailable for some (or all) purposes."""

    name = "down"

    def __init__(self, purposes: set[str] | None = None, error: type[DecisionError] =
                 DecisionUnavailable):
        self.purposes = purposes
        self.error = error
        self._stub = stub_decision()

    def ask(self, *, purpose: str, case_id: str, state: str | dict[str, Any],
            questions: dict[str, Any]) -> Any:
        if self.purposes is None or purpose in self.purposes:
            raise self.error(f"{purpose} backend down")
        return self._stub.ask(purpose=purpose, case_id=case_id, state=state, questions=questions)


def agent(
    *,
    llm: LLMClient | None = None,
    decision: Any = None,
    defects: frozenset[str] = frozenset(),
    settings: Settings = SETTINGS,
    clock: FakeClock | None = None,
    **kwargs: Any,
) -> KycPipeline:
    clock = clock or FakeClock()
    return build_agent(settings, golden_world(), llm=llm or StubLLM(),
                       decision=decision or stub_decision(), defects=defects, clock=clock,
                       sleep=clock.sleep, **kwargs)


def answer_yes(p: float) -> Handler:
    """A stub handler answering every question with P(yes) = p."""
    return lambda state, questions: {q: {"yes": p, "no": 1 - p} for q in questions}


def test_support_loads_the_golden_split():
    assert len(golden_inputs()) == len(golden_labels()) == 832
