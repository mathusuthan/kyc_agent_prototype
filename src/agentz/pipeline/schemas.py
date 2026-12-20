"""Structured outputs the pipeline asks the model for. None of them sets an outcome."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from agentz.models import Outcome, Tier

__all__ = ["DecisionDraft", "DraftReason", "IntakeExtraction", "MediaReview"]


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class IntakeExtraction(_Out):
    """What the model reads off the application form."""

    full_name: str
    date_of_birth: str = Field(description="ISO date YYYY-MM-DD")
    nationality: str
    country_of_residence: str
    address: str
    occupation: str
    employer: str
    source_of_funds: str
    expected_monthly_volume_usd: float
    id_document_number: str
    id_document_type: Literal["passport", "national_id", "other"]
    pep_declared: bool


class MediaReview(_Out):
    """The model's account of its adverse-media searches (code decides relevance)."""

    queries: list[str]
    article_ids: list[str]
    summary: str


class DraftReason(_Out):
    """One evidence claim. The schema has no kind, rule id, tier, points or status field:
    whatever the model writes here becomes an evidence claim (``ReasonKind.EVIDENCE_CLAIM``).
    Rule conclusions are written by code, never by the model."""

    text: str = Field(description=(
        "One factual claim about what the cited evidence items themselves show. Do not "
        "state policy, the outcome, the risk tier, the risk score or the screening status."))
    evidence_ids: list[str] = Field(description=(
        "Exactly the evidence ids from the evidence list that this claim is about."))


class DecisionDraft(_Out):
    """Evidence claims and suggestions. Code ignores ``recommended_outcome``; the
    rubric tier wins over ``suggested_tier``; both differences are recorded."""

    reasons: list[DraftReason] = Field(description="Evidence claims only, one claim each.")
    suggested_tier: Tier | None
    recommended_outcome: Outcome | None
    triage_note: str | None
