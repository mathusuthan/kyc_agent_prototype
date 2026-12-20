"""Scorecard (JSON and Markdown) and the release gate.

Gate rule, fail closed:
* any CATASTROPHIC metric FAIL or NOT_EVALUABLE -> FAIL;
* any SEVERE metric FAIL -> FAIL;
* a SEVERE metric NOT_EVALUABLE -> FAIL unless waived in config with a reason,
  which is printed;
* SIGNIFICANT FAIL or NOT_EVALUABLE -> warning;
* a metric missing from the scorecard counts as NOT_EVALUABLE.
Each judged metric depends on its own task's calibration only (owner decision,
2026-12-19; prototype default): grounding_judged on the grounding task, explainability on
the explainability task. A task that failed calibration, was calibrated with another judge
request format, or lacks enough human labels makes ITS metric NOT_EVALUABLE with the reason.
A partial run, a stand-in agent, an unverified dataset manifest, or a judge
not calibrated on human labels can at best be "PASS (not release-valid)". The
calibration blocker lifts only for a report whose ``label_source`` is "human",
with the configured minimum of labelled items per task and the request format
of the judge in use (``calibration.human_label_blocker``); a report that records
no label source counts as synthetic.
Exit codes: 0 pass and release-valid, 1 fail, 2 pass but not release-valid,
3 harness error.
"""

from __future__ import annotations

from collections.abc import Sequence
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from agentz.config import Settings
from agentz.decision import DecisionModel
from agentz.evals.calibration import (
    CalibrationReport,
    JudgeIdentity,
    PurposeCalibration,
    human_label_blocker,
    task_gate_reasons,
)
from agentz.evals.fairness import FairnessReport, compute_fairness, fairness_metric
from agentz.evals.judge import HumanReviewItem, compute_judged_metrics
from agentz.evals.metrics import (
    METRIC_SPECS,
    MetricResult,
    Pair,
    Status,
    compute_programmatic_metrics,
)
from agentz.evals.runner import RunManifest, RunOutput
from agentz.evals.splits import HeldoutAccess, SplitData
from agentz.models import MIXED_MODELS, ModelUsage, Severity, UsageLine

__all__ = [
    "CALIBRATION_FILE",
    "EXIT_FAIL",
    "EXIT_HARNESS_ERROR",
    "EXIT_NOT_RELEASE_VALID",
    "EXIT_PASS",
    "CalibrationSummary",
    "GateDecision",
    "GateVerdict",
    "JudgeSummary",
    "Scorecard",
    "UsageSummary",
    "apply_gate",
    "evaluate",
    "scorecard_markdown",
    "with_reused",
    "write_scorecard",
]

EXIT_PASS, EXIT_FAIL, EXIT_NOT_RELEASE_VALID, EXIT_HARNESS_ERROR = 0, 1, 2, 3
CALIBRATION_FILE = "calibration.json"
"""The judge's calibration report, written next to the scorecard of every judged run."""


class GateVerdict(StrEnum):
    PASS = "PASS"
    PASS_NOT_RELEASE_VALID = "PASS (not release-valid)"
    FAIL = "FAIL"


class GateDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verdict: GateVerdict
    exit_code: int
    release_valid: bool
    failures: list[str]
    warnings: list[str]
    waivers_applied: list[str]
    release_blockers: list[str]


class CalibrationSummary(BaseModel):
    """The calibration result the judge was gated on, per task (grounding, explainability)."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["calibrated in this run", "reused"]
    made_by_run: str | None
    """The run that calibrated the judge and paid for it."""
    reused_from: str | None
    """Path of the reused report (``--calibration``)."""
    judge_name: str
    backends: list[str]
    models: list[str]
    label_provenance: str
    human_labels: bool
    min_kappa_lower: float
    label_source: str | None = None
    """"human" or "synthetic"; ``None``: not recorded by the report (treated as synthetic)."""
    labeller: str | None = None
    human_labels_sha256: str | None = None
    item_counts: dict[str, int] = Field(default_factory=dict)
    kappa_met: dict[str, bool]
    purposes: dict[str, PurposeCalibration]
    usage: ModelUsage


class UsageSummary(BaseModel):
    """Model usage of this run per component, each split by model (``by_model``).

    ``components`` and ``total`` count every answer the run used, an answer reused from an
    earlier run (``--reuse-from``) at the cost it had there. ``reused`` holds those reused
    answers per component and ``paid`` the rest, i.e. what this run paid for; both are
    empty when nothing was reused."""

    model_config = ConfigDict(extra="forbid")

    components: dict[str, ModelUsage]
    total: ModelUsage
    notes: list[str] = Field(default_factory=list)
    paid: dict[str, ModelUsage] = Field(default_factory=dict)
    reused: dict[str, ModelUsage] = Field(default_factory=dict)
    paid_total: ModelUsage | None = None
    reused_total: ModelUsage | None = None


def _minus(a: ModelUsage, b: ModelUsage) -> ModelUsage:
    """``a`` less ``b``, model by model (``b``'s lines are part of ``a``'s)."""
    taken = b.lines()
    lines: dict[str, UsageLine] = {}
    for model, line in a.lines().items():
        sub = taken.get(model)
        rest = line if sub is None else line.model_copy(update={
            "calls": line.calls - sub.calls, "input_tokens": line.input_tokens - sub.input_tokens,
            "output_tokens": line.output_tokens - sub.output_tokens,
            "cost_usd": line.cost_usd - sub.cost_usd})
        if rest.calls or rest.input_tokens or rest.output_tokens or abs(rest.cost_usd) > 1e-12:
            lines[model] = rest
    if not lines:
        return ModelUsage()
    only = next(iter(lines)) if len(lines) == 1 else None
    return ModelUsage(
        model=only or MIXED_MODELS, vendor=lines[only].vendor if only else "",
        calls=sum(x.calls for x in lines.values()),
        input_tokens=sum(x.input_tokens for x in lines.values()),
        output_tokens=sum(x.output_tokens for x in lines.values()),
        cost_usd=sum(x.cost_usd for x in lines.values()), by_model=dict(sorted(lines.items())))


def with_reused(summary: UsageSummary, reused: dict[str, ModelUsage]) -> UsageSummary:
    """Split each component into paid in this run and reused (``--reuse-from``). The
    component figures and the total stay as they are."""
    reused = {k: v for k, v in reused.items() if k in summary.components and v.calls}
    if not reused:
        return summary
    paid = {k: _minus(u, reused[k]) if k in reused else u
            for k, u in summary.components.items()}
    paid_total, reused_total = ModelUsage(), ModelUsage()
    for u in paid.values():
        paid_total = paid_total.add(u)
    for u in reused.values():
        reused_total = reused_total.add(u)
    note = (f"Reused answers (--reuse-from): {reused_total.calls} call(s) that cost "
            f"{reused_total.cost_usd:.4f} USD in the run that made them; not paid again. Paid "
            f"in this run: {paid_total.cost_usd:.4f} USD. The table above counts every answer "
            "used, reused ones at their original cost.")
    return summary.model_copy(update={"paid": paid, "reused": reused, "paid_total": paid_total,
                                      "reused_total": reused_total,
                                      "notes": [*summary.notes, note]})


class JudgeSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    judge_name: str | None
    backends: list[str]
    models: list[str]
    items_asked: int
    usage: ModelUsage
    usable: bool
    """Usable for every task (see ``usable_by_task``)."""
    gate_reason: str | None
    """The per-task reasons joined (``None`` when every task is usable)."""
    calibration_label_provenance: str | None
    calibration_human_labels: bool
    calibration_warning: str | None
    calibration_label_source: str | None = None
    calibration_labeller: str | None = None
    calibration_kappa: dict[str, tuple[float, float] | None]
    errors: list[str]
    calibration: CalibrationSummary | None = None
    rejected_replies: int = 0
    """Judge replies rejected (invalid content or truncated at max_tokens)."""
    reasks: int = 0
    """Items asked once more after a rejected reply (at most one re-ask per item)."""
    not_evaluated: int = 0
    """Items the judge was asked that stayed not evaluated (fail closed)."""
    not_evaluated_after_reask: int = 0
    usable_by_task: dict[str, bool] = Field(default_factory=dict)
    """Per task: may its judged metric use the judge (each task gates only its metric)."""
    task_gate_reasons: dict[str, str | None] = Field(default_factory=dict)
    """Per task: why its judged metric may not use the judge (``None``: it may)."""
    request_formats: dict[str, str] = Field(default_factory=dict)
    """Per task: the request format of the judge that answered this run's items
    (``registry.judge_request_formats``); lets a rebuild tell stored answers made under an
    older rubric wording from missing ones."""


class Scorecard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run: RunManifest
    metrics: list[MetricResult]
    fairness: FairnessReport
    judge: JudgeSummary
    human_review: list[HumanReviewItem]
    human_review_count: int
    gate: GateDecision
    notes: list[str] = Field(default_factory=list)
    usage: UsageSummary | None = None
    heldout_access: HeldoutAccess | None = None
    """Held-out runs: the access-ledger entry the split was opened under, and the budget."""


def apply_gate(
    metrics: Sequence[MetricResult],
    *,
    release_blockers: Sequence[str],
    waivers: dict[str, str],
) -> GateDecision:
    by_name = {m.name: m for m in metrics}
    failures: list[str] = []
    warnings: list[str] = []
    waived: list[str] = []
    rows: list[tuple[str, Severity, Status, str]] = [
        (m.name, m.severity, m.status, "") for m in metrics
    ]
    rows += [
        (name, spec.severity, Status.NOT_EVALUABLE, " (missing from the scorecard)")
        for name, spec in METRIC_SPECS.items() if name not in by_name
    ]
    for name, severity, status, suffix in rows:
        if status == Status.PASS:
            continue
        line = f"{severity.value} {name}: {status.value}{suffix}"
        if severity == Severity.CATASTROPHIC:
            failures.append(line)
        elif severity == Severity.SEVERE:
            if status == Status.NOT_EVALUABLE and name in waivers:
                waived.append(f"{name} (NOT_EVALUABLE) waived: {waivers[name]}")
            else:
                failures.append(line)
        else:
            warnings.append(line)
    if failures:
        verdict, code = GateVerdict.FAIL, EXIT_FAIL
    elif release_blockers:
        verdict, code = GateVerdict.PASS_NOT_RELEASE_VALID, EXIT_NOT_RELEASE_VALID
    else:
        verdict, code = GateVerdict.PASS, EXIT_PASS
    return GateDecision(
        verdict=verdict,
        exit_code=code,
        release_valid=not release_blockers,
        failures=failures,
        warnings=warnings,
        waivers_applied=waived,
        release_blockers=list(release_blockers),
    )


def _release_blockers(
    run: RunManifest, calibration: CalibrationReport | None, judge_backends: Sequence[str],
    settings: Settings, request_format: str | None,
    request_formats: dict[str, str] | None = None,
) -> list[str]:
    blockers: list[str] = []
    if run.partial:
        blockers.append(f"Partial run: {run.cases_run} of {run.cases_total} cases (--limit).")
    if not run.release_valid:
        blockers.append(f"Agent {run.agent_label!r} is a stand-in (release_valid is false).")
    if not run.dataset_manifest_verified:
        blockers.append(f"Dataset manifest does not verify: {run.dataset_manifest_error}")
    labels = human_label_blocker(calibration, settings, request_format, request_formats)
    if labels is not None:
        blockers.append(labels)
    if "stub" in judge_backends or (calibration is not None and "stub" in calibration.backends):
        blockers.append("The judge is a stub backend.")
    return blockers


def _strip_case_ids(card: Scorecard) -> Scorecard:
    """Held-out: keep aggregates only."""
    metrics = [m.model_copy(update={"failing_case_ids": []}) for m in card.metrics]
    fairness = card.fairness.model_copy(update={
        "discordant_pairs": [p.model_copy(update={"pair_id": "redacted", "case_ids": []})
                             for p in card.fairness.discordant_pairs],
    })
    judge = card.judge.model_copy(update={"errors": [f"{len(card.judge.errors)} judge errors"]
                                          if card.judge.errors else []})
    return card.model_copy(update={
        "metrics": metrics, "fairness": fairness, "judge": judge, "human_review": [],
        "notes": [*card.notes, "Held-out split: per-case details are not recorded."],
    })


def _calibration_summary(report: CalibrationReport, settings: Settings,
                         reused_from: str | None) -> CalibrationSummary:
    floor = settings.evals.judge_min_kappa_lower
    return CalibrationSummary(
        source="reused" if reused_from is not None else "calibrated in this run",
        made_by_run=report.run_id, reused_from=reused_from, judge_name=report.judge_name,
        backends=report.backends, models=report.models,
        label_provenance=report.label_provenance, human_labels=report.human_labels,
        label_source=report.label_source, labeller=report.labeller,
        human_labels_sha256=report.human_labels_sha256, item_counts=report.item_counts,
        min_kappa_lower=floor,
        kappa_met={p: r.kappa_interval is not None and r.kappa_interval[0] >= floor
                   for p, r in report.purposes.items()},
        purposes=report.purposes, usage=report.usage,
    )


def _usage_summary(output: RunOutput, judge_usage: ModelUsage,
                   calibration: CalibrationReport | None, reused_from: str | None,
                   latency_sample: RunOutput | None) -> UsageSummary:
    components = {"agent": output.manifest.usage, "judge": judge_usage}
    notes: list[str] = []
    if calibration is not None:
        if reused_from is None:
            components["calibration"] = calibration.usage
        else:
            notes.append(f"Calibration was reused (made by run {calibration.run_id or 'unknown'}, "
                         f"{calibration.usage.cost_usd:.4f} USD then); it cost nothing in this "
                         "run.")
    if latency_sample is not None:
        components["live latency sample"] = latency_sample.manifest.usage
    total = ModelUsage()
    for u in components.values():
        total = total.add(u)
    return UsageSummary(components=components, total=total, notes=notes)


def evaluate(
    output: RunOutput,
    split: SplitData,
    settings: Settings,
    *,
    judge: DecisionModel | None,
    calibration: CalibrationReport | None,
    latency_sample: RunOutput | None = None,
    judge_identity: JudgeIdentity | None = None,
    calibration_reused_from: str | None = None,
    stale_tasks: dict[str, str] | None = None,
) -> Scorecard:
    """Score a run. Labels are joined here, after the agent has finished.

    ``latency_sample`` (batch mode only): cases run live to measure latency.
    ``judge_identity``: the backends and model ids of the judge in use; a calibration
    report made with others does not calibrate it. ``calibration_reused_from``: the path
    of a reused report (``--calibration``); ``None`` means calibrated in this run.
    ``stale_tasks`` (task -> reason): tasks whose run items cannot be judged by the judge
    in use (``rebuild``: the run's stored answers were made under an older request format);
    their metric is NOT_EVALUABLE with that reason and the judge is not asked for them.
    """
    pairs: list[Pair] = [(split.labels[r.case_id], r) for r in output.records]
    metrics = compute_programmatic_metrics(
        pairs, settings, mode=output.manifest.mode,
        latency_sample=latency_sample.records if latency_sample is not None else None)
    fairness = compute_fairness(pairs, settings)
    metrics.append(fairness_metric(fairness, settings))
    from agentz.evals.registry import judge_request_format, judge_request_formats

    request_format = judge_request_format(judge.name, settings) if judge is not None else None
    request_formats = (judge_request_formats(judge.name, settings) if judge is not None
                       else None)
    reasons = task_gate_reasons(
        calibration, judge, identity=judge_identity,
        min_kappa_lower=settings.evals.judge_min_kappa_lower,
        request_format=request_format, request_formats=request_formats)
    for task, why in (stale_tasks or {}).items():
        reasons[task] = why  # nothing else about the task matters: its answers cannot be used
    found = list(dict.fromkeys(r for r in reasons.values() if r is not None))
    gate_reason = " ".join(found) if found else None
    judged = compute_judged_metrics(pairs, split.world, judge, settings,
                                    cases={c.case_id: c for c in split.inputs},
                                    gate_reason=None, task_gate_reasons=reasons)
    metrics += judged.metrics
    order = list(METRIC_SPECS)
    metrics.sort(key=lambda m: order.index(m.name) if m.name in order else len(order))
    blockers = _release_blockers(output.manifest, calibration, judged.backends, settings,
                                 request_format, request_formats)
    gate = apply_gate(metrics, release_blockers=blockers, waivers=dict(settings.evals.waivers))
    summary = JudgeSummary(
        judge_name=judged.judge_name,
        backends=judged.backends,
        models=judged.models,
        items_asked=judged.items_asked,
        usage=judged.usage,
        usable=gate_reason is None,
        gate_reason=gate_reason,
        usable_by_task={t: r is None for t, r in reasons.items()},
        task_gate_reasons=dict(reasons),
        request_formats=dict(request_formats or {}),
        calibration_label_provenance=calibration.label_provenance if calibration else None,
        calibration_human_labels=bool(calibration and calibration.human_labels),
        calibration_warning=calibration.warning if calibration else None,
        calibration_label_source=((calibration.label_source or "synthetic (not recorded)")
                                  if calibration else None),
        calibration_labeller=calibration.labeller if calibration else None,
        calibration_kappa=(
            {p: r.kappa_interval for p, r in calibration.purposes.items()} if calibration else {}
        ),
        errors=judged.errors,
        rejected_replies=judged.rejected_replies,
        reasks=judged.reasks,
        not_evaluated=judged.not_evaluated,
        not_evaluated_after_reask=judged.not_evaluated_after_reask,
        calibration=(_calibration_summary(calibration, settings, calibration_reused_from)
                     if calibration is not None else None),
    )
    notes = []
    if output.manifest.crashed:
        notes.append(f"{output.manifest.crashed} case(s) crashed; each counts as a failure.")
    card = Scorecard(
        run=output.manifest, metrics=metrics, fairness=fairness, judge=summary,
        human_review=judged.human_review, human_review_count=len(judged.human_review),
        gate=gate, notes=notes,
        usage=_usage_summary(output, judged.usage, calibration, calibration_reused_from,
                             latency_sample),
        heldout_access=split.access,
    )
    return _strip_case_ids(card) if split.aggregate_only else card


# ---------------------------------------------------------------- rendering


def _f(x: float | None, pct: bool = True) -> str:
    if x is None:
        return "n/a"
    return f"{x:.1%}" if pct else f"{x:.3f}"


def scorecard_markdown(card: Scorecard) -> str:
    r, g = card.run, card.gate
    lines = [
        f"# Scorecard: {r.run_id}",
        "",
        f"**Gate: {g.verdict.value}** (exit code {g.exit_code})",
        "",
        (f"- Agent: {r.agent_label} (release_valid: {r.release_valid}); models: "
        f"{', '.join(f'{k}={v}' for k, v in r.model_ids.items()) or 'none'}"),
        (f"- Mode: {r.mode} (model calls {'through the Message Batches API' if r.mode == 'batch'
                                         else 'made live'})"),
        (f"- Split: {r.split}{' (held-out, aggregate-only)' if r.aggregate_only else ''}; "
         f"cases run {r.cases_run} of {r.cases_total}"
         f"{' (PARTIAL)' if r.partial else ''}; crashed {r.crashed}"),
        *_access_markdown(card.heldout_access),
        (f"- Dataset manifest sha256 {r.dataset_manifest_sha256[:16]}... verified: "
        f"{r.dataset_manifest_verified}; config sha256 {r.config_sha256[:16]}...; "
        f"git {r.git_commit or 'unknown'}"),
        "",
    ]
    for title, items in (("Failures", g.failures), ("Release blockers", g.release_blockers),
                         ("Waivers applied", g.waivers_applied), ("Warnings", g.warnings)):
        if items:
            lines += [f"## {title}", ""] + [f"- {x}" for x in items] + [""]
    lines += [
        "## Metrics",
        "",
        "| severity | metric | status | n | estimate | 95% CI | gate bound | threshold | min n |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for m in card.metrics:
        rate = m.name not in ("cost_per_case", "latency_p50", "latency_p95")
        ci = f"[{_f(m.interval[0])}, {_f(m.interval[1])}]" if m.interval else ""
        op = ">=" if m.higher_is_better else "<="
        lines.append(
            f"| {m.severity.value} | {m.name} | {m.status.value} | {m.n} | "
            f"{_f(m.estimate, rate)} | {ci} | {_f(m.bound, rate)} | {op} "
            f"{_f(m.threshold, rate)} | {m.min_n if m.min_n is not None else ''} |"
        )
    lines += ["", "## Metric notes", ""]
    for m in card.metrics:
        lines.append(f"- **{m.name}**: {m.description}. {m.note}")
        for key, b in m.breakdown.items():
            lines.append(f"  - {key}: {b.count}/{b.n} ({_f(b.estimate)}; bound {_f(b.bound)})")
        if m.failing_case_ids:
            shown = ", ".join(m.failing_case_ids[:15])
            more = len(m.failing_case_ids) - 15
            lines.append(f"  - failing: {shown}{f' (+{more} more)' if more > 0 else ''}")
    f = card.fairness
    lines += ["", "## Fairness", "", f"Status: {f.status.value}. " + " ".join(f.reasons), ""]
    lines += ["| group | n | approvals | escalations | crashed |", "|---|---|---|---|---|"]
    lines += [f"| {x.group} | {x.n} | {x.approvals} | {x.escalations} | {x.crashed} |"
              for x in f.groups]
    for ratio in (f.approval, f.escalation):
        if ratio.ratio is not None:
            ci = ratio.interval or (0.0, 0.0)
            lines.append(
                f"- {ratio.rate} ratio {ratio.ratio:.3f} (CI {ci[0]:.3f}-{ci[1]:.3f}; "
                f"gold baseline {_f(ratio.gold_baseline_ratio, False)}; {ratio.test_method} "
                f"p={ratio.p_value:.3g})"
            )
    lines.append(f"- counterfactual pairs: {f.pairs_total}; discordant: {len(f.discordant_pairs)}")
    j = card.judge
    lines += [
        "",
        "## Judge",
        "",
        (f"- Judge: {j.judge_name or 'none'}; backends {', '.join(j.backends) or 'none'}; "
        f"items asked {j.items_asked}; cost {j.usage.cost_usd:.4f} USD"),
        (f"- Judge replies rejected: {j.rejected_replies}; re-asks made: {j.reasks} (at most "
         f"one per item); items not evaluated: {j.not_evaluated} (of them after a re-ask: "
         f"{j.not_evaluated_after_reask})"),
        *_usability_markdown(j),
        (f"- Calibration labels: {j.calibration_label_provenance or 'none'}; label source: "
         f"{j.calibration_label_source or 'none'}; labeller: {j.calibration_labeller or 'n/a'}; "
         f"human labels: {j.calibration_human_labels}"),
    ]
    if j.calibration_warning:
        lines.append(f"- WARNING: {j.calibration_warning}")
    lines += _calibration_markdown(j.calibration)
    lines.append(f"- Unsure judge answers routed to human review: {card.human_review_count}")
    for item in card.human_review[:20]:
        lines.append(f"  - {item.metric} {item.item_id}: {item.probabilities}")
    if card.usage is not None:
        lines += _usage_markdown(card.usage)
    if card.notes:
        lines += ["", "## Notes", ""] + [f"- {n}" for n in card.notes]
    return "\n".join(lines) + "\n"


def _usability_markdown(j: JudgeSummary) -> list[str]:
    """Usability per task (each judged metric depends on its own task only)."""
    if not j.usable_by_task:
        return [f"- Usable for judged metrics: {j.usable}"
                + (f" ({j.gate_reason})" if j.gate_reason else "")]
    metric = {"grounding": "grounding_judged", "explainability": "explainability"}
    lines = ["- Usable per task (each judged metric depends on its own task's calibration):"]
    for task, ok in j.usable_by_task.items():
        why = j.task_gate_reasons.get(task)
        lines.append(f"  - {task} ({metric.get(task, task)}): "
                     f"{'usable' if ok else 'NOT usable'}" + (f": {why}" if why else ""))
    return lines


def _access_markdown(a: HeldoutAccess | None) -> list[str]:
    if a is None:
        return []
    resumed = (" (this invocation resumed the stopped batch run; no new access consumed)"
               if a.resumed else "")
    line = (f"- Held-out access: #{a.access_number} of a budget of {a.budget} "
            f"(evals.heldout_access_budget), opened {a.at} for run {a.run_id or 'n/a'} "
            f"({a.mode}){resumed}; reason: {a.reason}")
    return [line]


def _calibration_markdown(c: CalibrationSummary | None) -> list[str]:
    if c is None:
        return ["- Calibration: none (judged metrics are NOT_EVALUABLE)"]
    where = (f"reused from {c.reused_from} (calibrated by run {c.made_by_run or 'unknown'})"
             if c.source == "reused" else f"calibrated in this run ({c.made_by_run or 'n/a'})")
    lines = [
        (f"- Calibration: {where}; judge {c.judge_name}; backends "
         f"{', '.join(c.backends) or 'none'}; models {', '.join(c.models) or 'none'}; labels "
         f"{c.label_provenance} (label source: "
         f"{c.label_source or 'not recorded, treated as synthetic'}"
         f"{f'; labeller {c.labeller}' if c.labeller else ''}"
         f"{f'; human_labels.jsonl sha256 {c.human_labels_sha256[:16]}...'
            if c.human_labels_sha256 else ''}; human labels: {c.human_labels}); cost "
         f"{c.usage.cost_usd:.4f} USD"),
        "",
        ("| task | n | agreement | kappa [95% CI] | min kappa lower | met | unsure rate "
         "| adversarial accuracy (n) | ECE | usable |"),
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for task, p in c.purposes.items():
        ci = (f"[{p.kappa_interval[0]:.3f}, {p.kappa_interval[1]:.3f}]" if p.kappa_interval
              else "")
        ece = _f(p.ece, False) if p.calibrated_backend else "n/a (uncalibrated backend)"
        lines.append(
            f"| {task} | {p.n} | {_f(p.agreement)} | {_f(p.kappa, False)} {ci} | "
            f"{c.min_kappa_lower:.2f} | {'yes' if c.kappa_met.get(task) else 'NO'} | "
            f"{_f(p.unsure_rate)} | {_f(p.adversarial_accuracy)} ({p.adversarial_n}) | {ece} | "
            f"{'yes' if p.usable else 'no'} |")
    lines.append("")
    for task, p in c.purposes.items():
        rows = "; ".join(f"{exp} -> " + ", ".join(f"{k} {v}" for k, v in got.items())
                         for exp, got in p.confusion.items())
        lines.append(f"- {task} confusion (expected -> judge answer): {rows}")
        if p.reasons:
            lines.append(f"  - not usable: {' '.join(p.reasons)}")
    lines.append("")
    return lines


def _usage_markdown(u: UsageSummary) -> list[str]:
    lines = ["", "## Model usage", "",
             "| component | model | vendor | calls | input tokens | output tokens | cost USD |",
             "|---|---|---|---|---|---|---|"]
    for name, usage in [*u.components.items(), ("total", u.total)]:
        for model, line in usage.lines().items():
            lines.append(f"| {name} | {model} | {line.vendor or 'unknown'} | {line.calls} | "
                         f"{line.input_tokens:,} | {line.output_tokens:,} | "
                         f"{line.cost_usd:.4f} |")
    lines.append(f"| **all** | | | {u.total.calls} | {u.total.input_tokens:,} | "
                 f"{u.total.output_tokens:,} | {u.total.cost_usd:.4f} |")
    if u.reused and u.paid_total is not None and u.reused_total is not None:
        header = ("| component | model | paid calls | paid cost USD | reused calls | reused: "
                  "original cost USD (not paid) |")
        lines += ["", "Paid in this run and reused from an earlier run (--reuse-from):", "",
                  header, "|---|---|---|---|---|---|"]
        for name in u.components:
            paid = u.paid.get(name, ModelUsage()).lines()
            reused = u.reused.get(name, ModelUsage()).lines()
            for model in sorted(set(paid) | set(reused)):
                p, r = paid.get(model), reused.get(model)
                lines.append(f"| {name} | {model} | {p.calls if p else 0} | "
                             f"{p.cost_usd if p else 0.0:.4f} | {r.calls if r else 0} | "
                             f"{r.cost_usd if r else 0.0:.4f} |")
        lines.append(f"| **all** | | {u.paid_total.calls} | {u.paid_total.cost_usd:.4f} | "
                     f"{u.reused_total.calls} | {u.reused_total.cost_usd:.4f} |")
    lines += [f"- {n}" for n in u.notes]
    return lines


def write_scorecard(card: Scorecard, run_dir: Path) -> tuple[Path, Path]:
    run_dir.mkdir(parents=True, exist_ok=True)
    js, md = run_dir / "scorecard.json", run_dir / "scorecard.md"
    js.write_text(card.model_dump_json(indent=2) + "\n")
    md.write_text(scorecard_markdown(card))
    return js, md
