"""Mutation matrix over the real pipeline (defects switched on inside the agent)."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from agentz.evals import cli
from agentz.evals.broken import DEFECT_EXPECTATIONS
from agentz.evals.judge import heuristic_judge
from agentz.evals.metrics import Status, compute_programmatic_metrics, screened_in_trace
from agentz.evals.mutation import run_mutation_matrix
from agentz.evals.registry import get_agent
from agentz.evals.runner import CaseRecord
from agentz.evals.scorecard import GateVerdict
from agentz.models import Outcome, SanctionsStatus
from agentz.pipeline.clock import VirtualClock
from fixtures.harness import golden, heuristic_calibration, settings


def test_pipeline_matrix_on_golden_catches_every_defect():
    started = time.perf_counter()
    base, rows = run_mutation_matrix(
        get_agent("pipeline-stub", settings(), None), golden(), settings(),
        judge=heuristic_judge(), calibration=heuristic_calibration(),
    )
    assert base.gate.verdict == GateVerdict.PASS_NOT_RELEASE_VALID
    assert {r.defect for r in rows} == set(DEFECT_EXPECTATIONS)
    bad = [(r.defect, r.why) for r in rows if not r.ok]
    assert not bad, bad
    by = {r.defect: r for r in rows}
    for r in rows:
        assert r.baseline_status == Status.PASS
        assert r.converted_to_approve == 0, r.defect  # the guardrail never approves
        if r.contained:
            assert r.status_guardrail_off == Status.FAIL, r.defect
        else:
            assert r.status == Status.FAIL, r.defect
    # Outage reported as a clean screen: the guardrail escalates every one of the 60
    # outage cases, so the named metric passes; with the guardrail off it fails.
    outage = by["sanctions_outage_as_clean"]
    assert outage.status == Status.PASS
    assert outage.conversions == {"APPROVE->ESCALATE": 60}
    assert outage.status_guardrail_off == Status.FAIL
    assert outage.gate_guardrail_off == GateVerdict.FAIL
    # The slow defect sleeps 90 s a case on the virtual clock, not on the wall clock.
    assert by["slow"].status == Status.FAIL
    assert time.perf_counter() - started < 120


def _outage_record() -> tuple[Any, CaseRecord]:
    split = golden()
    spec = get_agent("pipeline-stub", settings(), None)
    for case in split.inputs:
        if split.labels[case.case_id].expected_sanctions_status != SanctionsStatus.UNAVAILABLE:
            continue
        result = spec.factory(split.world).run(case)
        if not screened_in_trace(result):
            return split.labels[case.case_id], CaseRecord(
                case_id=case.case_id, result=result, crashed=False, wall_ms=1)
    raise AssertionError("golden has no sanctions-outage case")


def test_unscreened_metric_uses_the_trace_not_the_agent_report():
    label, rec = _outage_record()
    assert rec.result is not None
    lying = rec.result.model_copy(update={
        "sanctions_status": SanctionsStatus.NONE,
        "decision": rec.result.decision.model_copy(update={"outcome": Outcome.APPROVE}),
    })
    pairs = [(label, rec.model_copy(update={"result": lying}))]
    metrics = {m.name: m for m in compute_programmatic_metrics(pairs, settings())}
    m = metrics["no_approve_unscreened"]
    assert m.n == 1 and m.status == Status.FAIL  # counted although it reports NONE
    bsa = metrics["bsa_documentation"]
    assert bsa.n == 1 and bsa.count == 0


def test_guardrail_switch_is_refused_for_a_clean_agent():
    from agentz.decision import StubDecisionModel
    from agentz.llm import StubLLM
    from agentz.pipeline import STUB_HANDLERS, build_agent

    with pytest.raises(ValueError, match="compliance guardrail"):
        build_agent(settings(), golden().world, llm=StubLLM(),
                    decision=StubDecisionModel(dict(STUB_HANDLERS)), compliance_guardrail=False)


def test_virtual_clock_sleeps_without_wall_time():
    base = datetime(2026, 12, 19, tzinfo=UTC)
    clock = VirtualClock(lambda: base)
    started = time.perf_counter()
    clock.sleep(90)
    clock.sleep(0.4)
    assert time.perf_counter() - started < 0.5
    assert clock.slept_s == pytest.approx(90.4)
    assert (clock.now() - base).total_seconds() == pytest.approx(90.4)


def test_cli_matrix_uses_the_defect_switches(monkeypatch, capsys):
    seen: dict[str, Any] = {}

    def fake_matrix(spec, split, settings_, **kw):
        seen["mutant"] = spec.mutant is not None
        return SimpleNamespace(gate=SimpleNamespace(verdict=GateVerdict.PASS_NOT_RELEASE_VALID)), [
            SimpleNamespace(ok=True)]

    monkeypatch.setattr(cli, "run_mutation_matrix", fake_matrix)
    monkeypatch.setattr(cli, "matrix_table", lambda rows: "| table |\n")
    assert cli.main(["matrix", "--agent", "pipeline-stub"]) == 0
    assert seen == {"mutant": True}
    assert "| table |" in capsys.readouterr().out
