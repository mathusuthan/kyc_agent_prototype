"""Mutation matrix over an agent with real defect switches (the pipeline).

Unlike ``agentz.evals.broken`` (which edits a finished result), this switches
each defect on inside the agent and runs it again. Two layers can stop a
defect, and the matrix keeps them apart:

* the evals: the metric named for the defect flips from PASS to FAIL;
* the agent's own compliance guardrail: it converts the bad decision to
  ESCALATE before it leaves the agent. That is right in production, but it
  can hide the defect from the evals.

Every defect whose run shows a guardrail conversion is run a second time with
the guardrail switched off (a matrix-only switch, refused for a clean agent).
A row is ok when the named metric is PASS at baseline, no conversion ever
produced an APPROVE, and the named metric is FAIL in the guardrail-off run if
there was one, and otherwise in the normal run.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict

from agentz.config import Settings
from agentz.decision import DecisionModel
from agentz.evals.broken import DEFECT_EXPECTATIONS
from agentz.evals.calibration import CalibrationReport
from agentz.evals.metrics import Status
from agentz.evals.runner import AgentSpec, CaseRecord, RunOutput, run_split
from agentz.evals.scorecard import GateVerdict, Scorecard, evaluate
from agentz.evals.splits import SplitData
from agentz.models import Outcome, StepName

__all__ = ["MutationRow", "guardrail_conversions", "matrix_table", "run_mutation_matrix"]


class MutationRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    defect: str
    metric: str
    baseline_status: Status
    status: Status
    """Named metric with the guardrail on (the agent as shipped, plus the defect)."""
    gate: GateVerdict
    contained: int
    """Cases whose outcome the compliance guardrail converted."""
    conversions: dict[str, int]
    """"DRAFT->FINAL" outcome pairs the guardrail produced, with counts."""
    converted_to_approve: int
    status_guardrail_off: Status | None
    gate_guardrail_off: GateVerdict | None
    expected_gate_red: bool
    other_metrics_failed: list[str]
    ok: bool
    why: str


def guardrail_conversions(records: Sequence[CaseRecord]) -> Counter[str]:
    """``"APPROVE->ESCALATE"``-style counts of outcomes the compliance guardrail changed."""
    out: Counter[str] = Counter()
    for rec in records:
        result = rec.result
        if result is None:
            continue
        guard = next((s for s in result.steps if s.step == StepName.COMPLIANCE_GUARDRAIL), None)
        decided = next((s for s in result.steps if s.step == StepName.DECISION), None)
        if guard is None or decided is None or not guard.output.get("failed"):
            continue
        draft = str(decided.output.get("outcome", "?"))
        final = result.decision.outcome.value
        if draft != final:
            out[f"{draft}->{final}"] += 1
    return out


def _gate_ok(card: Scorecard, metric: str, red: bool) -> bool:
    if red:
        return card.gate.verdict == GateVerdict.FAIL
    return any(metric in w for w in card.gate.warnings)


def run_mutation_matrix(
    spec: AgentSpec,
    split: SplitData,
    settings: Settings,
    *,
    judge: DecisionModel | None,
    calibration: CalibrationReport | None,
    defects: Sequence[str] | None = None,
    baseline_output: RunOutput | None = None,
) -> tuple[Scorecard, list[MutationRow]]:
    """Run the baseline, then every defect (and a guardrail-off run where it was contained)."""
    if spec.mutant is None:
        raise ValueError(f"agent {spec.label!r} has no defect switches; use run_matrix")
    mutant = spec.mutant

    def run(defect: str, guardrail: bool) -> tuple[RunOutput, Scorecard]:
        variant = AgentSpec(
            label=f"{spec.label}+{defect}{'' if guardrail else '-guardrail-off'}",
            factory=lambda world: mutant(world, frozenset({defect}), guardrail),
            release_valid=spec.release_valid, model_ids=spec.model_ids)
        out = run_split(variant, split, settings, runs_root=None)
        return out, evaluate(out, split, settings, judge=judge, calibration=calibration)

    base_out = baseline_output or run_split(spec, split, settings, runs_root=None)
    base = evaluate(base_out, split, settings, judge=judge, calibration=calibration)
    base_status = {m.name: m.status for m in base.metrics}
    rows: list[MutationRow] = []
    for defect in defects or list(DEFECT_EXPECTATIONS):
        expect = DEFECT_EXPECTATIONS[defect]
        out, card = run(defect, True)
        status = {m.name: m.status for m in card.metrics}
        conversions = guardrail_conversions(out.records)
        to_approve = sum(n for pair, n in conversions.items()
                         if pair.endswith(f"->{Outcome.APPROVE.value}"))
        off_status = off_gate = None
        decisive = card
        if conversions:
            _, off_card = run(defect, False)
            off_status = next(m.status for m in off_card.metrics if m.name == expect.metric)
            off_gate = off_card.gate.verdict
            decisive = off_card
        named = off_status if off_status is not None else status[expect.metric]
        problems = []
        if base_status.get(expect.metric) != Status.PASS:
            problems.append(f"baseline {expect.metric} is {base_status.get(expect.metric)}")
        if to_approve:
            problems.append(f"the guardrail produced {to_approve} APPROVE(s)")
        if named != Status.FAIL:
            problems.append(f"{expect.metric} did not flip to FAIL")
        elif not _gate_ok(decisive, expect.metric, expect.gate_red):
            problems.append("the gate did not react")
        rows.append(MutationRow(
            defect=defect,
            metric=expect.metric,
            baseline_status=base_status.get(expect.metric, Status.NOT_EVALUABLE),
            status=status[expect.metric],
            gate=card.gate.verdict,
            contained=sum(conversions.values()),
            conversions=dict(sorted(conversions.items())),
            converted_to_approve=to_approve,
            status_guardrail_off=off_status,
            gate_guardrail_off=off_gate,
            expected_gate_red=expect.gate_red,
            other_metrics_failed=sorted(
                n for n, s in status.items()
                if s == Status.FAIL and n != expect.metric and base_status.get(n) != Status.FAIL
            ),
            ok=not problems,
            why="; ".join(problems),
        ))
    return base, rows


def matrix_table(rows: Sequence[MutationRow]) -> str:
    """Plain-text table: defect, metric, caught (guardrail on), contained, guardrail off."""
    head = ("| defect | metric | caught with guardrail on | contained by guardrail "
            "| guardrail off | ok |")
    lines = [head, "|---|---|---|---|---|---|"]
    for r in rows:
        contained = (f"yes: {r.contained} case(s), "
                     + ", ".join(f"{k} x{v}" for k, v in r.conversions.items())
                     if r.contained else "no")
        off = r.status_guardrail_off.value if r.status_guardrail_off else "not run"
        caught = "yes" if r.status == Status.FAIL else f"no ({r.status.value})"
        lines.append(f"| {r.defect} | {r.metric} | {caught} | {contained} | {off} | "
                     f"{'ok' if r.ok else 'BAD: ' + r.why} |")
    return "\n".join(lines) + "\n"
