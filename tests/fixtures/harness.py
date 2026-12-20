"""Shared, cached test inputs for the eval-harness tests (one golden run per session)."""

from __future__ import annotations

import json
import random
from functools import cache
from typing import Any

from agentz.config import Settings, load_settings
from agentz.decision import DecisionError, DecisionResult, DecisionUnavailable, Question
from agentz.decision.types import build_answer, labels_for
from agentz.evals.calibration import CalibrationReport, run_calibration
from agentz.evals.calibration_data import CalibrationItem, load_calibration_set
from agentz.evals.judge import explainability_judge_state, heuristic_judge
from agentz.evals.metrics import Pair
from agentz.evals.runner import CaseRecord, RunOutput, run_split
from agentz.evals.splits import SplitData, load_split
from agentz.models import CaseInput, CaseResult, ModelUsage
from fixtures.reference_agent import reference_spec


@cache
def settings() -> Settings:
    return load_settings(env={}, use_dotenv=False)


@cache
def golden() -> SplitData:
    return load_split()


@cache
def golden_cases() -> dict[str, CaseInput]:
    return {c.case_id: c for c in golden().inputs}


@cache
def baseline_output() -> RunOutput:
    return run_split(reference_spec(settings()), golden(), settings(), runs_root=None)


@cache
def calibration_set() -> tuple[dict[str, Any], dict[str, list[CalibrationItem]]]:
    return load_calibration_set()


@cache
def heuristic_calibration() -> CalibrationReport:
    """As ``agentz eval calibrate`` makes it: stamped with the judge's request format."""
    from agentz.evals.registry import judge_request_format, judge_request_formats

    manifest, items = calibration_set()
    report = run_calibration(heuristic_judge(), items, settings(), manifest=manifest)
    return report.model_copy(update={
        "request_format_sha256": judge_request_format("heuristic-stub", settings()),
        "request_formats": judge_request_formats("heuristic-stub", settings()) or {}})


def baseline_pairs() -> list[Pair]:
    split = golden()
    return [(split.labels[r.case_id], r.model_copy(deep=True)) for r in baseline_output().records]


def with_result(record: CaseRecord, result: CaseResult | None) -> CaseRecord:
    return record.model_copy(update={"result": result, "crashed": result is None})


def replace_output(output: RunOutput, records: list[CaseRecord]) -> RunOutput:
    return RunOutput(manifest=output.manifest, records=records, run_dir=None)


# ------------------------------------------------------------------ fake judges


class OracleJudge:
    """A judge of chosen quality on the calibration set (test-only: it knows the answers).

    ``accuracy`` is the share of items answered with the constructed label;
    ``unsure`` the share answered with a flat (unconfident) distribution;
    ``fail`` the share raising ``DecisionUnavailable``. Items it does not know
    (e.g. reasons from a run) are answered "supported" / top level.
    """

    def __init__(self, name: str, items: dict[str, list[CalibrationItem]], *, accuracy: float,
                 unsure: float = 0.0, fail: float = 0.0, calibrated: bool = False,
                 cost: float = 0.0, seed: int = 0, backend: str = "stub"):
        self.name = name
        # Keyed by the state the judge receives (explainability states are rendered with
        # each reason's kind by ``ask_judge``).
        self._truth = {_key(explainability_judge_state(i.state) if i.purpose == "explainability"
                            else i.state): i.expected for g in items.values() for i in g}
        self.accuracy, self.unsure, self.fail = accuracy, unsure, fail
        self.calibrated, self.cost, self.seed, self.backend = calibrated, cost, seed, backend
        self.asked = 0

    def ask(self, *, purpose: str, case_id: str, state: str | dict[str, Any],
            questions: dict[str, Question]) -> DecisionResult:
        self.asked += 1
        rng = random.Random(f"{self.seed}:{_key(state)}")
        roll = rng.random()
        if roll < self.fail:
            raise DecisionUnavailable("fake outage")
        answers = {}
        for qid, q in questions.items():
            options = labels_for(q)
            truth = self._truth.get(_key(state), options[0] if purpose == "grounding"
                                    else options[-1])
            if roll < self.fail + self.unsure:
                probs = {o: 1 / len(options) for o in options}
            else:
                pick = truth if rng.random() < self.accuracy else rng.choice(
                    [o for o in options if o != truth])
                probs = {o: (0.9 if o == pick else 0.1 / (len(options) - 1)) for o in options}
            answers[qid] = build_answer(qid, q, probs, calibrated=self.calibrated,
                                        backend=self.backend, model=f"{self.name}-model")
        if not answers:
            raise DecisionError("no questions")
        return DecisionResult(answers=answers,
                              usage=ModelUsage(model=self.name, cost_usd=self.cost, calls=1))


def _key(state: str | dict[str, Any]) -> str:
    return json.dumps(state, sort_keys=True)


class RaisingJudge:
    """Every call fails: the harness must not fall back to anything."""

    name = "raising"

    def __init__(self) -> None:
        self.asked = 0

    def ask(self, **_: Any) -> DecisionResult:
        self.asked += 1
        raise DecisionUnavailable("judge API down")
