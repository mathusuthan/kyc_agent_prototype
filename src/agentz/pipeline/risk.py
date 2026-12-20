"""Step 5, risk scoring: pure code over ``settings.risk``.

Jurisdiction risk is the rating of the country of RESIDENCE. If the rating
cannot be fetched, the case goes to a human and the score uses the "high"
rating so it is never understated.
"""

from __future__ import annotations

from agentz.config import RiskSettings
from agentz.contracts import SourceError
from agentz.models import Actor, RiskScore, StepName, Tier
from agentz.pipeline.context import CaseContext, StepRun

__all__ = ["run_risk_scoring", "tier_for"]


def tier_for(points: int, cfg: RiskSettings) -> Tier:
    if points >= cfg.high_min_points:
        return Tier.HIGH
    return Tier.MEDIUM if points >= cfg.medium_min_points else Tier.LOW


def run_risk_scoring(ctx: CaseContext) -> None:
    run = StepRun(ctx, StepName.RISK_SCORING, Actor.CODE)
    profile = ctx.profile
    assert profile is not None
    cfg = ctx.settings.risk
    try:
        j = ctx.guard.jurisdiction(run.step, country=profile.country_of_residence)
        rating = j.rating
        ctx.jurisdiction_evidence_id = j.evidence_id
    except SourceError as exc:
        rating = "high"
        run.fail(f"jurisdiction rating unavailable ({type(exc).__name__}); scored as high")
        ctx.review("jurisdiction_unavailable", profile.country_of_residence)
    ctx.jurisdiction_rating = rating
    p = cfg.points
    factors = {
        "jurisdiction": p.jurisdiction[rating],
        "occupation": p.occupation[profile.occupation_category],
        "source_of_funds": p.source_of_funds[profile.source_of_funds_category],
        "monthly_volume": p.monthly_volume[profile.expected_monthly_volume_band],
        "adverse_media": p.adverse_media if ctx.relevant_articles else 0,
        "document_inconsistency": p.document_inconsistency if ctx.doc_inconsistencies else 0,
    }
    points = sum(factors.values())
    ctx.risk = RiskScore(points=points, tier=tier_for(points, cfg), factors=factors)
    run.output = {"points": points, "tier": ctx.risk.tier.value, "factors": factors,
                  "jurisdiction_rating": rating}
    ctx.log(f"risk scored: {points} points, tier {ctx.risk.tier.value}")
    run.finish()
