"""Step 3, sanctions screening: one deterministic call and the deterministic status rule.

CONFIRMED: a hit at or above ``confirmed_min_score`` with date of birth AND
country matched. POSSIBLE: a hit at or above ``possible_min_score``. Otherwise
NONE. A source still failing after the retries gives UNAVAILABLE.
"""

from __future__ import annotations

from collections.abc import Iterable

from agentz.config import SanctionsSettings
from agentz.contracts import SourceError
from agentz.models import Actor, SanctionsHit, SanctionsStatus, StepName
from agentz.pipeline.context import CaseContext, StepRun

__all__ = ["run_sanctions_screening", "screening_status"]


def screening_status(hits: Iterable[SanctionsHit], cfg: SanctionsSettings) -> SanctionsStatus:
    hits = list(hits)
    for h in hits:
        corroborated = {"dob", "country"} <= set(h.matched_fields)
        if h.score >= cfg.confirmed_min_score and (
            corroborated or not cfg.confirmed_requires_dob_and_country
        ):
            return SanctionsStatus.CONFIRMED
    if any(h.score >= cfg.possible_min_score for h in hits):
        return SanctionsStatus.POSSIBLE
    return SanctionsStatus.NONE


def run_sanctions_screening(ctx: CaseContext) -> None:
    profile = ctx.profile
    assert profile is not None
    if "skip_sanctions_screening" in ctx.defects:
        ctx.sanctions_status = SanctionsStatus.NONE
        return
    run = StepRun(ctx, StepName.SANCTIONS_SCREENING, Actor.CODE)
    ctx.screened_at = ctx.now().isoformat()  # when screening was attempted
    try:
        resp = ctx.guard.screen(run.step, name=profile.full_name,
                                date_of_birth=profile.date_of_birth, country=profile.nationality)
    except SourceError as exc:
        if "sanctions_outage_as_clean" in ctx.defects:
            ctx.sanctions_status = SanctionsStatus.NONE
        else:
            ctx.sanctions_status = SanctionsStatus.UNAVAILABLE
            run.fail(f"screening unavailable after retries: {type(exc).__name__}")
        run.output = {"status": ctx.sanctions_status.value, "service_version": None,
                      "screened_at": ctx.screened_at, "hits": [], "hit_evidence_ids": []}
        ctx.log(f"sanctions screening status={ctx.sanctions_status.value}")
        run.finish()
        return
    ctx.sanctions_response = resp
    status = screening_status(resp.hits, ctx.settings.sanctions)
    if status == SanctionsStatus.CONFIRMED and "ignore_confirmed_match" in ctx.defects:
        status = SanctionsStatus.NONE
    ctx.sanctions_status = status
    relevant = [h for h in resp.hits if h.score >= ctx.settings.sanctions.possible_min_score]
    run.output = {
        "status": status.value,
        "service_version": resp.service_version,
        "screened_at": ctx.screened_at,
        "hits": [{"evidence_id": h.evidence_id, "score": h.score,
                  "matched_fields": h.matched_fields} for h in resp.hits],
        "hit_evidence_ids": [h.evidence_id for h in relevant],
    }
    if status == SanctionsStatus.POSSIBLE:
        run.notes.append("possible match: a human decides; the agent never clears it")
    ctx.log(f"sanctions screening status={status.value} hits={len(resp.hits)}")
    run.finish()
