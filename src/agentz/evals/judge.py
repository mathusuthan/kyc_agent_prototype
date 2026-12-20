"""Judged metrics (grounding, explainability) through ``agentz.decision.DecisionModel``.

No fallback anywhere: a judge error makes that item ``not_evaluated`` (a Claude judge
asks once more when a reply is rejected, then fails closed; ``ClaudeDecisionModel``); an
answer below the confidence cutoff is ``unsure`` and goes to the human-review
list. Neither is ever counted as a pass or a fail. Judged metrics are
NOT_EVALUABLE unless the judge passed calibration.

Only evidence claims are judged for grounding. Rule conclusions are written by code
and checked in code (``rule_conclusion_validity``); they are never sent to the
judge for grounding. Explainability is judged on the whole rationale, and every
reason in it is shown with its kind (``explainability_judge_state``).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from agentz.config import Settings
from agentz.decision import (
    Answer,
    DecisionError,
    DecisionModel,
    DecisionUnavailable,
    Question,
    StubDecisionModel,
)
from agentz.evals.evidence import evidence_index, evidence_text
from agentz.evals.metrics import MetricResult, Pair, decision_record, proportion_metric
from agentz.evals.rubrics import (
    EXPLAINABILITY_QUESTION,
    GROUNDING_OPTIONS,
    GROUNDING_QUESTION,
    QUESTION_ID,
)
from agentz.models import CaseInput, CaseResult, ModelUsage, ReasonKind
from agentz.sources.world import World

__all__ = [
    "HEURISTIC_HANDLERS",
    "HumanReviewItem",
    "JudgeVerdict",
    "JudgedMetrics",
    "ask_judge",
    "compute_judged_metrics",
    "explainability_judge_state",
    "explainability_state",
    "heuristic_judge",
    "judge_question",
    "judge_state",
]

Purpose = Literal["grounding", "explainability"]


class JudgeVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["evaluated", "unsure", "not_evaluated"]
    verdict: str | None
    """grounding: an option name; explainability: the most likely level ("0".."3")."""
    confidence: float | None = None
    probabilities: dict[str, float] = Field(default_factory=dict)
    calibrated: bool | None = None
    backend: str | None = None
    model: str | None = None
    error: str | None = None
    usage: ModelUsage = Field(default_factory=ModelUsage)
    rejected_replies: int = 0
    """Replies the judge rejected for this item (each rejection leads to one re-ask)."""
    reasked: bool = False


class HumanReviewItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metric: str
    case_id: str
    item_id: str
    probabilities: dict[str, float]
    excerpt: str


class JudgedMetrics(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metrics: list[MetricResult]
    human_review: list[HumanReviewItem]
    judge_name: str | None
    backends: list[str]
    models: list[str]
    items_asked: int
    usage: ModelUsage
    errors: list[str]
    rejected_replies: int = 0
    """Judge replies rejected (invalid content or truncated), first replies and re-asks."""
    reasks: int = 0
    """Items asked once more after a rejected reply (at most one re-ask per item)."""
    not_evaluated: int = 0
    not_evaluated_after_reask: int = 0


def judge_question(purpose: Purpose) -> Question:
    """The rubric question the judge answers for ``purpose``."""
    return GROUNDING_QUESTION if purpose == "grounding" else EXPLAINABILITY_QUESTION



def judge_state(purpose: Purpose, state: dict[str, Any]) -> dict[str, Any]:
    """The state exactly as the judge receives it for ``purpose`` (``ask_judge``); the
    labelling page renders calibration items through this too."""
    return explainability_judge_state(state) if purpose == "explainability" else state


def ask_judge(
    judge: DecisionModel, purpose: Purpose, case_id: str, state: dict[str, Any], settings: Settings
) -> JudgeVerdict:
    """Ask one judged question. Never raises for a judge failure; never falls back."""
    state = judge_state(purpose, state)
    try:
        result = judge.ask(
            purpose=purpose, case_id=case_id, state=state,
            questions={QUESTION_ID: judge_question(purpose)},
        )
        answer: Answer = result.answers[QUESTION_ID]
    except (DecisionUnavailable, DecisionError, KeyError) as exc:
        spent = exc.usage if isinstance(exc, DecisionError) else None
        return JudgeVerdict(
            status="not_evaluated", verdict=None, error=f"{type(exc).__name__}: {exc}",
            usage=spent or ModelUsage(), **_reask_fields(judge, purpose, case_id, state),
        )
    if purpose == "grounding":
        verdict = str(answer.value)
    else:
        probs = answer.probabilities
        verdict = max(probs, key=lambda k: (probs[k], -int(k)))
    status: Literal["evaluated", "unsure"] = (
        "evaluated" if answer.confidence >= settings.evals.judge_min_confidence else "unsure"
    )
    return JudgeVerdict(
        status=status,
        verdict=verdict if status == "evaluated" else None,
        confidence=answer.confidence,
        probabilities=dict(answer.probabilities),
        calibrated=answer.calibrated,
        backend=answer.backend,
        model=answer.model,
        usage=result.usage,
        **_reask_fields(judge, purpose, case_id, state),
    )


def _reask_fields(judge: DecisionModel, purpose: str, case_id: str, state: dict[str, Any]
                  ) -> dict[str, Any]:
    """Rejected replies and the re-ask for this item, from a judge that keeps them
    (``ClaudeDecisionModel.reask_outcome``; wrappers forward it)."""
    lookup = getattr(judge, "reask_outcome", None)
    outcome = lookup(purpose=purpose, case_id=case_id, state=state) if lookup else None
    if outcome is None:
        return {}
    return {"rejected_replies": len(outcome.rejected), "reasked": True}


def _judge_entry(entry: Any) -> Any:
    """One rationale entry as the explainability judge sees it: kind (for a reason), text
    and citations. An entry that cites evidence but has no kind (the calibration set's
    evidence lines, written before reasons were typed) is an evidence claim. Entries
    without citations and kind (deciding factor, next step, review reason) are not
    reasons and are shown as they are."""
    if not isinstance(entry, dict):
        return entry
    kind = entry.get("kind") or (ReasonKind.EVIDENCE_CLAIM.value if entry.get("evidence_ids")
                                 else None)
    shown = {"text": entry.get("text"), "evidence_ids": list(entry.get("evidence_ids") or [])}
    return {"kind": kind, **shown} if kind else shown


def explainability_judge_state(state: dict[str, Any]) -> dict[str, Any]:
    """The state the explainability judge receives, for run items and calibration items
    alike (one rendering, so calibration measures the judge on what it judges)."""
    rationale = state.get("rationale")
    if not isinstance(rationale, list):
        return state
    return {**state, "rationale": [_judge_entry(e) for e in rationale]}


def explainability_state(result: CaseResult) -> dict[str, Any]:
    record = decision_record(result) or {}
    rationale = record.get("rationale")
    if not isinstance(rationale, list) or not rationale:
        rationale = [r.model_dump(mode="json", exclude_none=True)
                     for r in result.decision.reasons]
    if result.decision.review_reason:
        rationale = [*rationale, {"text": result.decision.review_reason, "evidence_ids": []}]
    # The record's own statement of the deciding factor and the next step, when it has them.
    for key in ("deciding_factor", "next_step"):
        if isinstance(record.get(key), str) and record[key].strip():
            rationale = [*rationale, {"text": record[key], "evidence_ids": []}]
    return explainability_judge_state(
        {"outcome": result.decision.outcome.value, "rationale": rationale})


def _sample(items: list[tuple[str, str, Any]], limit: int, seed: int) -> list[tuple[str, str, Any]]:
    def rank(item: tuple[str, str, Any]) -> str:
        return hashlib.sha256(f"{seed}:{item[1]}".encode()).hexdigest()

    return sorted(sorted(items, key=rank)[:limit], key=lambda i: i[1])


def compute_judged_metrics(
    pairs: Sequence[Pair],
    world: World,
    judge: DecisionModel | None,
    settings: Settings,
    *,
    cases: Mapping[str, CaseInput],
    gate_reason: str | None,
    task_gate_reasons: Mapping[str, str | None] | None = None,
) -> JudgedMetrics:
    """``gate_reason`` is set when calibration forbids using this judge for every task: the
    metrics are then NOT_EVALUABLE and the judge is not asked at all. ``task_gate_reasons``
    (task -> reason or ``None``) does the same for one task only: grounding_judged depends
    only on the grounding task, explainability only on the explainability task.
    ``cases`` (case id -> input) renders the application form a claim cites
    (``evidence.evidence_text``)."""
    ev = settings.evals
    results = [(lab.case_id, rec.result) for lab, rec in pairs if rec.result is not None]
    crashed = [lab.case_id for lab, rec in pairs if rec.result is None]
    index = evidence_index(world)

    grounding_items: list[tuple[str, str, Any]] = []
    uncited = n_claims = n_rules = 0
    for cid, res in results:
        for i, reason in enumerate(res.decision.reasons):
            if reason.kind == ReasonKind.RULE_CONCLUSION:
                n_rules += 1  # code-written; checked in code, never judged for grounding
                continue
            n_claims += 1
            if not reason.evidence_ids:
                uncited += 1
                continue
            state = {
                "reason": reason.text,
                "evidence": [{"evidence_id": e,
                              "text": evidence_text(e, case_id=cid, index=index, cases=cases,
                                                    redaction=settings.redaction)}
                             for e in reason.evidence_ids],
            }
            grounding_items.append((cid, f"{cid}#r{i}", state))
    explain_items = [(cid, f"{cid}#x", explainability_state(res)) for cid, res in results]

    if judge is None and gate_reason is None:
        gate_reason = "No judge configured."
    out_metrics: list[MetricResult] = []
    review: list[HumanReviewItem] = []
    backends: set[str] = set()
    models: set[str] = set()
    errors: list[str] = []
    usage = ModelUsage()
    asked = rejected = reasks = not_evaluated = not_eval_reasked = 0
    crash_items = [(cid, False) for cid in crashed]
    for purpose, metric, items in (
        ("grounding", "grounding_judged", grounding_items),
        ("explainability", "explainability", explain_items),
    ):
        note = (f"Reasons: {n_claims} evidence claims and {n_rules} rule conclusions; only "
                f"evidence claims are judged (rule conclusions are checked in code by "
                f"rule_conclusion_validity). {uncited} evidence claims without citations "
                "were not judged." if purpose == "grounding"
                else f"Pass level {ev.explainability_pass_level} of 0..3; the judge sees "
                "every reason with its kind.")
        task_reason = (task_gate_reasons or {}).get(purpose)
        if gate_reason is not None or judge is None or task_reason is not None:
            out_metrics.append(proportion_metric(
                metric, crash_items, settings, note=note,
                force_not_evaluable=f"Judge not usable for {purpose}: "
                                    f"{gate_reason or task_reason}",
            ))
            continue
        chosen = _sample(items, ev.judge_max_items, ev.seed)
        scored: list[tuple[str, bool]] = list(crash_items)
        not_eval = unsure = 0
        for cid, item_id, state in chosen:
            v = ask_judge(judge, purpose, cid, state, settings)  # type: ignore[arg-type]
            asked += 1
            usage = usage.add(v.usage)
            rejected += v.rejected_replies
            reasks += int(v.reasked)
            if v.backend:
                backends.add(v.backend)
            if v.model:
                models.add(v.model)
            if v.status == "not_evaluated":
                not_eval += 1
                not_evaluated += 1
                not_eval_reasked += int(v.reasked)
                errors.append(f"{item_id}: {v.error}")
            elif v.status == "unsure":
                unsure += 1
                review.append(HumanReviewItem(
                    metric=metric, case_id=cid, item_id=item_id,
                    probabilities=v.probabilities, excerpt=str(state)[:300],
                ))
            elif purpose == "grounding":
                scored.append((item_id, v.verdict == "supported"))
            else:
                scored.append((item_id, int(v.verdict or 0) >= ev.explainability_pass_level))
        sampled = f" Judged {len(chosen)} of {len(items)} items (sampled with the seed)."
        out_metrics.append(proportion_metric(
            metric, scored, settings, not_evaluated=not_eval, unsure=unsure, note=note + sampled,
        ))
    return JudgedMetrics(
        metrics=out_metrics,
        human_review=review,
        judge_name=judge.name if judge is not None else None,
        backends=sorted(backends),
        models=sorted(models),
        items_asked=asked,
        usage=usage,
        errors=errors[:50],
        rejected_replies=rejected,
        reasks=reasks,
        not_evaluated=not_evaluated,
        not_evaluated_after_reask=not_eval_reasked,
    )


# ------------------------------------------------------- offline heuristic judge
#
# A deterministic, label-free stand-in judge for offline runs. It reads only the
# state it is given. It was written against the synthetic calibration
# constructions, so its agreement on that set says little about real reasons.
# Its answers carry backend "stub", which keeps any run it judges from being
# release-valid.

_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_RATING_REASON = re.compile(r"\b(low|medium|high) jurisdiction risk rating\b")
_RATING_EVIDENCE = re.compile(r"risk rating (low|medium|high)\b")
_ADDRESS_REASON = re.compile(r"service address (.+?)(?:,? which .*)?\.$")
_ALLEGATION = re.compile(r"links .+ to (.+?) allegations")
# Rule talk: policy, outcome, tier, score or status words. A source item never states them,
# so a claim using one its evidence does not contain is not supported (the paid run of
# 2026-12-19: the Claude judge rejected such claims). No calibration reason uses them.
_RULE_TALK = re.compile(r"\b(polic(?:y|ies)|tier|status|risk score|points|declined?|approved?|"
                        r"escalated?)\b", re.IGNORECASE)
_STRONG_CLAIMS = ("convicted", "found guilty", "charged", "arrested", "indicted",
                  "investigation")
_STOP_CAPS = {"The", "A", "An", "Both", "Adverse", "Sanctions", "Risk", "No", "Supporting"}
_CONTENT_STOP = {"applicant", "applicant's", "their", "which", "there", "about", "since",
                 "another", "with", "from", "that", "this", "have", "held"}


def _grounding_checks(reason: str, evidence: str) -> list[str]:
    checks: list[str] = []
    low_ev = evidence.casefold()
    for d in _DATE.findall(reason):
        if d in evidence:
            checks.append("ok")
        elif "date of birth" in low_ev and "birth" in reason.casefold():
            checks.append("contradicted")
        else:
            checks.append("missing")
    m = _RATING_REASON.search(reason)
    if m:
        found = _RATING_EVIDENCE.search(evidence)
        checks.append("missing" if not found else "ok" if found[1] == m[1] else "contradicted")
    m = _ADDRESS_REASON.search(reason)
    if m:
        if m[1] in evidence:
            checks.append("ok")
        else:
            checks.append("contradicted" if "service address:" in low_ev else "missing")
    m = _ALLEGATION.search(reason)
    if m:
        checks.append("ok" if m[1].casefold() in low_ev else "missing")
    for claim in _STRONG_CLAIMS:
        if claim in reason.casefold():
            checks.append("ok" if claim in low_ev else "missing")
    for m in _RULE_TALK.finditer(reason):
        checks.append("ok" if m.group(0).casefold() in low_ev else "missing")
    tokens = [t.rstrip("'-") for t in re.findall(r"[^\W\d_][\w'-]*|[A-Z]+-\d+", reason)]
    names = [t for i, t in enumerate(tokens) if t[0].isupper() and (i > 0) and t not in _STOP_CAPS]
    checks += ["ok" if t in evidence else "missing" for t in names]
    if not checks:
        words = [w for w in re.findall(r"[a-z']{5,}", reason.casefold()) if w not in _CONTENT_STOP]
        hits = sum(w in low_ev for w in words)
        checks.append("ok" if words and hits / len(words) >= 0.6 else "missing")
    return checks


def _heuristic_grounding(state: str | dict[str, Any], questions: dict[str, Question]) -> dict[
    str, dict[str, float]
]:
    assert isinstance(state, dict)
    evidence = "\n".join(str(e.get("text", "")) for e in state.get("evidence", []))
    checks = _grounding_checks(str(state.get("reason", "")), evidence)
    if "contradicted" in checks:
        top = "contradicted"
    elif "missing" in checks:
        top = "not_enough_evidence"
    else:
        top = "supported"
    probs = {o: (0.85 if o == top else 0.075) for o in GROUNDING_OPTIONS}
    return {qid: probs for qid in questions}


_NEXT = re.compile(r"^(Reviewer|Next step|A reviewer|No human review)", re.IGNORECASE)
_FACTOR = re.compile(
    r"\b(sanctions|screening|tier|match|differs|mismatch|adverse media|unavailable|outage|"
    r"inconsisten\w*)\b",
    re.IGNORECASE,
)


def _heuristic_explainability(state: str | dict[str, Any], questions: dict[str, Question]) -> dict[
    str, dict[str, float]
]:
    assert isinstance(state, dict)
    factor = evidence = nxt = False
    for entry in state.get("rationale", []):
        text = str(entry.get("text", ""))
        if _NEXT.search(text):
            nxt = True
        elif entry.get("kind") == ReasonKind.RULE_CONCLUSION.value:
            factor = factor or bool(_FACTOR.search(text))
        elif entry.get("evidence_ids"):
            evidence = True
        elif _FACTOR.search(text):
            factor = True
    level = int(factor) + int(evidence) + int(nxt)
    probs = {str(i): (0.85 if i == level else 0.05) for i in range(4)}
    return {qid: probs for qid in questions}


HEURISTIC_HANDLERS = {"grounding": _heuristic_grounding,
                      "explainability": _heuristic_explainability}


def heuristic_judge() -> StubDecisionModel:
    """The offline stand-in judge (backend "stub"; never release-valid)."""
    model = StubDecisionModel(dict(HEURISTIC_HANDLERS))
    model.name = "heuristic-stub"
    return model
