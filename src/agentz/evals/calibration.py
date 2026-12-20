"""Judge calibration runner and the judge bake-off.

The runner asks a judge every calibration item and reports agreement with the
constructed labels, Cohen's kappa with a bootstrap interval, the per-class
confusion, the unsure rate, accuracy on the adversarial and hard items, ECE
when the backend returns calibrated probabilities, and cost. A judge whose
kappa lower bound is under ``evals.judge_min_kappa_lower`` (for either
purpose) may not be used: every judged metric becomes NOT_EVALUABLE.

A report records the fingerprint of the judge's request format per task
(``request_formats``, ``registry.judge_request_formats``) and for both tasks together
(``request_format_sha256``, kept for older reports). A report reused with
``--calibration`` must describe the judge in use for at least one task
(``check_request_format``); a task whose request format differs (another rubric question
for that task, another system prompt or reply schema) is not usable, and its judged metric
is NOT_EVALUABLE (``task_gate_reasons``). Each judged metric depends only on its own
task's calibration (owner decision, 2026-12-19): a task that failed calibration makes
only its own metric NOT_EVALUABLE.

A report also says which labels it was measured against (``label_source``: "human" or
"synthetic"; a report that records none is synthetic). Only a report on human labels,
with enough items per task and the request format of the judge in use, lets a judge gate
a release (``human_label_blocker``). The labels are never sent to the judge: they only
change what each answer is compared with.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from agentz.config import Settings
from agentz.decision import DecisionModel
from agentz.evals.calibration_data import (
    LABEL_PROVENANCE,
    SYNTHETIC_WARNING,
    CalibrationItem,
)
from agentz.evals.judge import JudgeVerdict, ask_judge
from agentz.evals.stats import (
    bootstrap_kappa_interval,
    cohen_kappa,
    expected_calibration_error,
)
from agentz.models import ModelUsage

__all__ = [
    "JUDGE_TASKS",
    "LEGACY_TASK_FORMATS",
    "NOT_HUMAN_LABELS",
    "BakeoffRow",
    "CalibrationLabels",
    "CalibrationRefused",
    "CalibrationReport",
    "JudgeIdentity",
    "PurposeCalibration",
    "bakeoff",
    "bakeoff_markdown",
    "calibration_gate_reason",
    "check_request_format",
    "format_mismatch",
    "human_label_blocker",
    "recorded_task_formats",
    "run_calibration",
    "synthetic_labels",
    "task_gate_reasons",
]

UNSURE = "unsure"
JUDGE_TASKS: tuple[str, ...] = ("grounding", "explainability")
"""The judged tasks; each gates only its own metric (grounding_judged, explainability)."""

LEGACY_TASK_FORMATS: dict[str, dict[str, str]] = {
    # Whole-judge request format recorded by reports made before per-task formats existed
    # -> the per-task formats of that same request format, computed on 2026-12-19 from the
    # code of that day (explainability question before the owner's rewording). Lets an
    # older report, e.g. the calibration of golden-pipeline-claude-batch-all-judge-fix,
    # keep its grounding task while its explainability task is refused.
    "61f80b0917a1746521e449e64893f0d6f96f0c56a93787ae2919edaac191e75e": {  # claude
        "grounding": "7cbaf883f374c1bd626dc20c89a3bd04888991691a6f9ac3064232cf596dbfee",
        "explainability": "659bbb8b75e55cc6d599da92d4e43d62d523cf4c86909e9fd31eb6cd4de2a65a"},
    "0d941b295fa4af0cf9b7a6f3cc34184c2de40f908c3b70e9384a3d347a594c91": {  # heuristic-stub
        "grounding": "a60766490a73f76967a060222dc4e809132d3fdf96b55e354003198903a3dd90",
        "explainability": "6060bfc45e39e6fb5fe7c5c7fabf943885ddc9994906fd658821d40bd231afc0"},
    "f54a92091aa275241552242be847f3bd237b8fe57b53587a834b3aeb4051b526": {  # jev
        "grounding": "273e32f9dbe7093fb9076386e69cff41f1006312797d67a6dff31d99de2c2788",
        "explainability": "a5016ef1cdcb8d846d43fcbe738d239b35d1439878a67194a0c60161c50ba096"},
    "069192833057fe7ca52aaf8e95545cfce7b25be4d6ba8d43bdd1f51904b24534": {  # jev-cascade
        "grounding": "6f351b4b6475dfdcaf5cac9594b37b8455d2f006472d25dc56938185ac273c2a",
        "explainability": "479da71d956fc1895328fb5ca517338f1e2f2f35438495646a81129fc25919e6"},
}
NOT_HUMAN_LABELS = "The judge is not calibrated on human labels"
"""Opening of the release blocker for a judge measured against synthetic labels."""


class CalibrationLabels(BaseModel):
    """Which labels a calibration compares the judge's answers with."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: Literal["human", "synthetic"]
    label_provenance: str
    labeller: str | None = None
    human_labels_sha256: str | None = None
    note: str | None = None
    """Why this source was chosen, when it is not what was asked for (``--labels auto``)."""


def synthetic_labels(manifest: Mapping[str, Any] | None = None) -> CalibrationLabels:
    """The constructed labels of the calibration set itself."""
    return CalibrationLabels(source="synthetic", label_provenance=str(
        (manifest or {}).get("label_provenance", LABEL_PROVENANCE)))


class PurposeCalibration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    purpose: str
    n: int
    evaluated: int
    unsure: int
    not_evaluated: int
    agreement: float | None
    """Matches / (evaluated + unsure): an unsure answer counts as a disagreement."""
    agreement_confident: float | None
    """Matches / evaluated (confident answers only)."""
    kappa: float | None
    kappa_interval: tuple[float, float] | None
    confusion: dict[str, dict[str, int]]
    """expected label -> judge answer (including "unsure") -> count."""
    unsure_rate: float | None
    adversarial_n: int
    adversarial_accuracy: float | None
    hard_n: int
    hard_accuracy: float | None
    accuracy_by_kind: dict[str, float]
    calibrated_backend: bool
    ece: float | None
    usable: bool
    reasons: list[str]


class CalibrationReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    judge_name: str
    backends: list[str]
    models: list[str]
    label_provenance: str
    human_labels: bool
    warning: str
    purposes: dict[str, PurposeCalibration]
    usage: ModelUsage
    cascade_escalation_rate: float | None = None
    errors: list[str] = Field(default_factory=list)
    run_id: str | None = None
    """The run that made this report (and paid for it); kept when another run reuses it."""
    request_format_sha256: str | None = None
    """Fingerprint of the judge's request format when the report was made (system prompt,
    reply schema, rubric questions; not the items), both tasks together. ``None`` in reports
    made before it was recorded (2026-12-19)."""
    request_formats: dict[str, str] = Field(default_factory=dict)
    """The same per task (``registry.judge_request_formats``). Empty in reports made before
    per-task formats were recorded (2026-12-19); see ``recorded_task_formats``."""
    label_source: Literal["human", "synthetic"] | None = None
    """The labels the answers were compared with. ``None`` in reports made before it was
    recorded: treated as synthetic (fail closed)."""
    labeller: str | None = None
    human_labels_sha256: str | None = None
    """sha256 of ``human_labels.jsonl`` when ``label_source`` is "human"."""
    item_counts: dict[str, int] = Field(default_factory=dict)
    """Labelled items compared, per task."""

    @property
    def usable(self) -> bool:
        """Every task usable (each judged metric only needs its own task:
        ``usable_for``)."""
        return all(p.usable for p in self.purposes.values())

    def usable_for(self, task: str) -> bool:
        return task in self.purposes and self.purposes[task].usable


def _purpose_report(
    purpose: str,
    items: Sequence[CalibrationItem],
    verdicts: Sequence[JudgeVerdict],
    settings: Settings,
    min_items: int,
) -> PurposeCalibration:
    ev = settings.evals
    answered = [(i, v) for i, v in zip(items, verdicts, strict=True) if v.status != "not_evaluated"]
    labels = [i.expected for i, _ in answered]
    preds = [v.verdict if v.status == "evaluated" else UNSURE for _, v in answered]
    matches = [p == lab for p, lab in zip(preds, labels, strict=True)]
    evaluated = [(i, v) for i, v in answered if v.status == "evaluated"]
    unsure = len(answered) - len(evaluated)
    not_eval = len(items) - len(answered)
    confusion: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for lab, p in zip(labels, preds, strict=True):
        confusion[lab][str(p)] += 1

    def acc(sub: list[bool]) -> float | None:
        return sum(sub) / len(sub) if sub else None

    adv = [m for (i, _), m in zip(answered, matches, strict=True) if i.adversarial]
    hard = [m for (i, _), m in zip(answered, matches, strict=True) if i.hard]
    by_kind: dict[str, list[bool]] = defaultdict(list)
    for (i, _), m in zip(answered, matches, strict=True):
        by_kind[i.kind].append(m)
    kappa = cohen_kappa(labels, preds) if answered else None
    interval = (
        bootstrap_kappa_interval(labels, preds, resamples=ev.bootstrap_resamples,
                                 confidence=ev.confidence, seed=ev.seed)
        if answered else None
    )
    calibrated = bool(evaluated) and all(v.calibrated for _, v in answered)
    ece = None
    if calibrated:
        conf = [max(v.probabilities.values()) for _, v in answered]
        top = [max(v.probabilities, key=v.probabilities.__getitem__) for _, v in answered]
        ece = expected_calibration_error(conf, [t == lab for t, lab in zip(top, labels,
                                                                            strict=True)])
    reasons: list[str] = []
    if len(items) < min_items:
        reasons.append(f"{len(items)} items; at least {min_items} needed.")
    if items and not_eval / len(items) > ev.max_not_evaluated_fraction:
        reasons.append(f"{not_eval} of {len(items)} items not evaluated (judge errors).")
    if interval is None or interval[0] < ev.judge_min_kappa_lower:
        lo = "n/a" if interval is None else f"{interval[0]:.3f}"
        reasons.append(f"kappa lower bound {lo} is below {ev.judge_min_kappa_lower}.")
    return PurposeCalibration(
        purpose=purpose,
        n=len(items),
        evaluated=len(evaluated),
        unsure=unsure,
        not_evaluated=not_eval,
        agreement=acc(matches),
        agreement_confident=acc([m for m, p in zip(matches, preds, strict=True) if p != UNSURE]),
        kappa=kappa,
        kappa_interval=interval,
        confusion={k: dict(v) for k, v in sorted(confusion.items())},
        unsure_rate=unsure / len(answered) if answered else None,
        adversarial_n=len(adv),
        adversarial_accuracy=acc(adv),
        hard_n=len(hard),
        hard_accuracy=acc(hard),
        accuracy_by_kind={k: sum(v) / len(v) for k, v in sorted(by_kind.items())},
        calibrated_backend=calibrated,
        ece=ece,
        usable=not reasons,
        reasons=reasons,
    )


def run_calibration(
    judge: DecisionModel,
    items: Mapping[str, Sequence[CalibrationItem]],
    settings: Settings,
    *,
    manifest: Mapping[str, Any] | None = None,
    labels: CalibrationLabels | None = None,
) -> CalibrationReport:
    """Ask ``judge`` every item and compare each answer with ``item.expected``. ``labels``
    says where those expected labels came from (default: the set's synthetic labels); the
    caller passes items whose ``expected`` already holds them (``labelling.resolve_labels``).
    """
    ev = settings.evals
    labels = labels or synthetic_labels(manifest)
    stats_before = getattr(judge, "stats", None)
    usage = ModelUsage()
    backends: set[str] = set()
    models: set[str] = set()
    errors: list[str] = []
    purposes: dict[str, PurposeCalibration] = {}
    minimum = {"grounding": ev.calibration_min_grounding_items,
               "explainability": ev.calibration_min_explainability_items}
    for purpose in ("grounding", "explainability"):
        group = list(items.get(purpose, []))
        verdicts = []
        for item in group:
            v = ask_judge(judge, purpose, item.item_id, item.state, settings)  # type: ignore[arg-type]
            usage = usage.add(v.usage)
            if v.backend:
                backends.add(v.backend)
            if v.model:
                models.add(v.model)
            if v.error:
                errors.append(f"{item.item_id}: {v.error}")
            verdicts.append(v)
        purposes[purpose] = _purpose_report(purpose, group, verdicts, settings, minimum[purpose])
    escalation = None
    stats_after = getattr(judge, "stats", None)
    if stats_after is not None and hasattr(stats_after, "escalated"):
        before = stats_before.model_dump() if stats_before is not None else {}
        after = stats_after.model_dump()
        delta = {k: after[k] - before.get(k, 0) for k in after}
        answered = delta["accepted"] + delta["escalated"] + delta["kept_unsure"]
        escalation = (delta["escalated"] + delta["kept_unsure"]) / answered if answered else None
    human = labels.source == "human"
    return CalibrationReport(
        judge_name=judge.name,
        backends=sorted(backends),
        models=sorted(models),
        label_provenance=labels.label_provenance,
        human_labels=human,
        warning="" if human else SYNTHETIC_WARNING,
        purposes=purposes,
        usage=usage,
        cascade_escalation_rate=escalation,
        errors=errors[:50],
        label_source=labels.source,
        labeller=labels.labeller,
        human_labels_sha256=labels.human_labels_sha256,
        item_counts={p: r.n for p, r in purposes.items()},
    )


class CalibrationRefused(Exception):
    """A reused calibration report does not describe the judge in use."""


def recorded_task_formats(report: CalibrationReport, expected: str | None = None,
                          expected_tasks: Mapping[str, str] | None = None) -> dict[str, str]:
    """The per-task request formats a report was made with: ``request_formats`` when it
    records them; else, for a report recording only the whole format, the per-task formats
    of the judge in use when that whole format is ``expected``, or the pinned per-task
    formats of a known older whole format (``LEGACY_TASK_FORMATS``); else none."""
    if report.request_formats:
        return dict(report.request_formats)
    whole = report.request_format_sha256
    if whole is not None and whole == expected and expected_tasks is not None:
        return dict(expected_tasks)
    return dict(LEGACY_TASK_FORMATS.get(whole or "", {}))


def format_mismatch(report: CalibrationReport, expected: str | None,
                    expected_tasks: Mapping[str, str] | None) -> list[str]:
    """Tasks whose recorded request format differs from the judge in use (``expected``:
    both tasks together; ``expected_tasks``: per task)."""
    if expected_tasks is None:
        if expected is None or report.request_format_sha256 == expected:
            return []
        return list(JUDGE_TASKS)
    recorded = recorded_task_formats(report, expected, expected_tasks)
    return [t for t, fmt in expected_tasks.items() if recorded.get(t) != fmt]


def check_request_format(report: CalibrationReport, judge_name: str, expected: str | None,
                         expected_tasks: Mapping[str, str] | None = None) -> None:
    """Raise ``CalibrationRefused`` unless ``report`` describes the judge in use for at least
    one task: made with the request format ``expected`` (both tasks together; ``None``: the
    judge has no known format, nothing to check) or, with ``expected_tasks``, with that
    task's request format. A task whose format differs is left to ``task_gate_reasons``
    (its metric is NOT_EVALUABLE); the other task stays usable."""
    if expected is None and expected_tasks is None:
        return
    fix = (f"Recalibrate judge {judge_name!r} with --calibrate-now (or 'agentz eval "
           "calibrate') and use that report.")
    if report.request_format_sha256 is None and not report.request_formats:
        raise CalibrationRefused(
            "the calibration report records no judge request format (it was made before the "
            "format was recorded), so it cannot be shown to describe this judge. " + fix)
    tasks = list(expected_tasks) if expected_tasks is not None else list(JUDGE_TASKS)
    if set(format_mismatch(report, expected, expected_tasks)) >= set(tasks):
        made = report.request_format_sha256 or "(per task only)"
        raise CalibrationRefused(
            f"the calibration report was made with judge request format "
            f"{made[:16]}..., not this judge's {str(expected)[:16]}... "
            "(the system prompt, reply schema or rubric changed; no task's format matches). "
            + fix)


def human_label_blocker(report: CalibrationReport | None, settings: Settings,
                        request_format: str | None,
                        request_formats: Mapping[str, str] | None = None) -> str | None:
    """The release blocker about calibration labels, or ``None`` when there is none.

    Lifted only when the report was measured against human labels (``label_source`` is
    "human"; a report that records no label source is synthetic), every task has at least the
    configured minimum of labelled items, and the report carries the request format of the
    judge in use for every task (``request_format``: both tasks together;
    ``request_formats``: per task; neither: unknown, so it cannot be shown). A blocker about
    one task names it."""
    fix = "real human labels are required before a judge may gate a release."
    if report is None:
        return f"{NOT_HUMAN_LABELS} (no calibration report); {fix}"
    if report.label_source != "human":
        source = report.label_source or "not recorded, treated as synthetic"
        return f"{NOT_HUMAN_LABELS} (label source: {source}); {fix}"
    ev = settings.evals
    minimum = {"grounding": ev.calibration_min_grounding_items,
               "explainability": ev.calibration_min_explainability_items}
    short = [f"{task} {report.purposes[task].n if task in report.purposes else 0} < {need}"
             for task, need in minimum.items()
             if task not in report.purposes or report.purposes[task].n < need
             or report.item_counts.get(task, 0) < need]
    if short:
        return (f"The judge's calibration on human labels has too few labelled items "
                f"({'; '.join(short)}).")
    if request_format is None and request_formats is None:
        return ("The judge's request format is unknown, so its calibration on human labels "
                "cannot be shown to describe it.")
    try:
        check_request_format(report, report.judge_name, request_format, request_formats)
    except CalibrationRefused as exc:
        return f"The calibration on human labels does not describe the judge in use: {exc}"
    stale = format_mismatch(report, request_format, request_formats)
    if stale:
        return (f"The calibration on human labels does not describe the judge in use for "
                f"{', '.join(stale)}: that task's judge request format (its rubric question, "
                f"system prompt or reply schema) changed since the calibration; recalibrate "
                f"{', '.join(stale)}.")
    return None


class JudgeIdentity(BaseModel):
    """The backends and model ids a configured judge answers with (known without asking it)."""

    model_config = ConfigDict(extra="forbid")

    name: str
    backends: list[str]
    models: list[str]


def task_gate_reasons(
    report: CalibrationReport | None,
    judge: DecisionModel | None,
    *,
    identity: JudgeIdentity | None = None,
    min_kappa_lower: float | None = None,
    request_format: str | None = None,
    request_formats: Mapping[str, str] | None = None,
) -> dict[str, str | None]:
    """Per task: why its judged metric may not use this judge (``None`` = it may). Each
    task depends only on its own calibration (owner decision, 2026-12-19).

    Reasons for every task: no judge, no report, a report for another judge, or (with
    ``identity``) a report made with other backends or model ids. Reasons for one task: it
    failed calibration (``PurposeCalibration.usable``), its kappa lower bound is below
    ``min_kappa_lower``, or (with ``request_format`` / ``request_formats``) it was
    calibrated with another judge request format for that task."""
    def every(reason: str) -> dict[str, str | None]:
        return dict.fromkeys(JUDGE_TASKS, reason)

    if judge is None:
        return every("No judge configured.")
    if report is None:
        return every("The judge has no calibration report.")
    if report.judge_name != judge.name:
        return every(f"The calibration report is for judge {report.judge_name!r}, not "
                     f"{judge.name!r}.")
    if identity is not None:
        for what, got, want in (("backend", report.backends, identity.backends),
                                ("model id", report.models, identity.models)):
            if not got or not set(got) <= set(want):
                return every(f"The calibration report's judge {what}(s) {got} differ from the "
                             f"judge in use ({want}).")
    stale = (set(format_mismatch(report, request_format, request_formats))
             if request_format is not None or request_formats is not None else set())
    out: dict[str, str | None] = {}
    for task in JUDGE_TASKS:
        r = report.purposes.get(task)
        if r is None:
            out[task] = f"Judge not calibrated for {task} (the report has no {task} results)."
            continue
        why: list[str] = []
        if task in stale:
            why.append("calibrated with another judge request format for this task (its "
                       "rubric question, the system prompt or the reply schema changed); "
                       "recalibrate it")
        if min_kappa_lower is not None and (r.kappa_interval is None
                                            or r.kappa_interval[0] < min_kappa_lower):
            why.append(f"kappa lower bound below {min_kappa_lower}")
        if not r.usable:
            why += [x.rstrip(".") for x in r.reasons]
        out[task] = (f"Judge failed calibration for {task} ({'; '.join(dict.fromkeys(why))})."
                     if why else None)
    return out


def calibration_gate_reason(
    report: CalibrationReport | None,
    judge: DecisionModel | None,
    *,
    identity: JudgeIdentity | None = None,
    min_kappa_lower: float | None = None,
) -> str | None:
    """Why the judge may not be used for EVERY task (``None`` = every task may use it): the
    reasons of ``task_gate_reasons`` joined. The scorecard gates each task on its own
    reason; this whole-judge view is for callers that use one reason for both."""
    reasons = task_gate_reasons(report, judge, identity=identity,
                                min_kappa_lower=min_kappa_lower)
    found = list(dict.fromkeys(r for r in reasons.values() if r is not None))
    return " ".join(found) if found else None


# --------------------------------------------------------------------- bake-off


class BakeoffRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    judge: str
    purpose: str
    agreement: float | None
    kappa: float | None
    kappa_interval: tuple[float, float] | None
    ece: float | None
    unsure_rate: float | None
    adversarial_accuracy: float | None
    hard_accuracy: float | None
    cost_usd: float
    escalation_rate: float | None
    usable: bool


def bakeoff(
    judges: Mapping[str, DecisionModel],
    items: Mapping[str, Sequence[CalibrationItem]],
    settings: Settings,
    *,
    manifest: Mapping[str, Any] | None = None,
    labels: CalibrationLabels | None = None,
) -> tuple[list[BakeoffRow], dict[str, CalibrationReport]]:
    """Run every judge on the same calibration set; one row per judge and purpose."""
    if len(judges) < 2:
        raise ValueError("a bake-off needs at least two judges")
    rows: list[BakeoffRow] = []
    reports: dict[str, CalibrationReport] = {}
    for label, judge in judges.items():
        report = run_calibration(judge, items, settings, manifest=manifest, labels=labels)
        reports[label] = report
        n_total = sum(p.n for p in report.purposes.values()) or 1
        for purpose, p in report.purposes.items():
            rows.append(BakeoffRow(
                judge=label,
                purpose=purpose,
                agreement=p.agreement,
                kappa=p.kappa,
                kappa_interval=p.kappa_interval,
                ece=p.ece,
                unsure_rate=p.unsure_rate,
                adversarial_accuracy=p.adversarial_accuracy,
                hard_accuracy=p.hard_accuracy,
                cost_usd=report.usage.cost_usd * p.n / n_total,
                escalation_rate=report.cascade_escalation_rate,
                usable=p.usable,
            ))
    return rows, reports


def _f(x: float | None, digits: int = 3) -> str:
    return "n/a" if x is None else f"{x:.{digits}f}"


def bakeoff_markdown(rows: Sequence[BakeoffRow], labels: CalibrationLabels | None = None
                     ) -> str:
    head = ("| judge | purpose | agreement | kappa [CI] | ECE | unsure | adversarial | hard "
            "| cost USD | cascade escalation | usable |")
    lines = [head, "|" + "---|" * 11]
    for r in rows:
        ci = f"[{_f(r.kappa_interval[0])}, {_f(r.kappa_interval[1])}]" if r.kappa_interval else ""
        lines.append(
            f"| {r.judge} | {r.purpose} | {_f(r.agreement)} | {_f(r.kappa)} {ci} | {_f(r.ece)} "
            f"| {_f(r.unsure_rate)} | {_f(r.adversarial_accuracy)} | {_f(r.hard_accuracy)} "
            f"| {r.cost_usd:.4f} | {_f(r.escalation_rate)} | {'yes' if r.usable else 'no'} |"
        )
    lines.append("")
    if labels is not None and labels.source == "human":
        lines.append(f"Labels: human ({labels.label_provenance}, labeller {labels.labeller}).")
    else:
        lines.append(f"Labels: {SYNTHETIC_WARNING}")
    counts = Counter(r.judge for r in rows)
    lines.append(f"Judges compared: {', '.join(counts)}.")
    return "\n".join(lines) + "\n"
