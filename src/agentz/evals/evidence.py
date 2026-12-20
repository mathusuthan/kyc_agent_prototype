"""Render evidence items as the plain text a judge reads.

One renderer for every evidence kind, used both when judging a run (from the
split's world) and when building the calibration set, so the judge sees the
same format in calibration as in production.
"""

from __future__ import annotations

from collections.abc import Mapping

from agentz.config import RedactionSettings
from agentz.models import (
    APPLICATION_PREFIX,
    CaseInput,
    Document,
    JurisdictionRisk,
    MediaArticle,
    application_evidence_id,
)
from agentz.pipeline.forms import application_fields, render_application
from agentz.sources.world import SanctionsEntry, World

__all__ = [
    "MISSING_EVIDENCE",
    "evidence_index",
    "evidence_text",
    "render_application_evidence",
    "render_evidence",
]

MISSING_EVIDENCE = "(no evidence item with this id exists)"

Evidence = SanctionsEntry | MediaArticle | Document | JurisdictionRisk


def render_evidence(item: Evidence) -> str:
    if isinstance(item, SanctionsEntry):
        return (
            f"Sanctions list entry {item.entry_id} ({item.programme}). Listed name: "
            f"{item.listed_name}. Listed date of birth: {item.listed_dob or 'not recorded'}. "
            f"Listed country: {item.listed_country}."
        )
    if isinstance(item, MediaArticle):
        return f"Published {item.published}. Title: {item.title}\n{item.body}"
    if isinstance(item, Document):
        return item.text
    return f"Jurisdiction table: {item.country} has risk rating {item.rating}."


def evidence_index(world: World) -> dict[str, str]:
    """Evidence id -> rendered text, for every item the world defines."""
    items: list[Evidence] = [*world.sanctions_list, *world.media_corpus]
    items += list(world.documents.values())
    items += list(world.jurisdictions.values())
    return {item.evidence_id: render_evidence(item) for item in items}


def render_application_evidence(case: CaseInput, redaction: RedactionSettings) -> str:
    """The application evidence item, rendered from the case input with the same parser the
    agent uses (never from the agent's trace): labelled fields only, ID number masked."""
    return render_application(application_fields(case.application_text, redaction))


def evidence_text(evidence_id: str, *, case_id: str, index: Mapping[str, str],
                  cases: Mapping[str, CaseInput], redaction: RedactionSettings) -> str:
    """What the judge reads for one cited id in a claim of ``case_id``. An application id
    resolves only to that case's own form; another case's is missing evidence."""
    if evidence_id.startswith(APPLICATION_PREFIX):
        case = cases.get(case_id)
        if case is None or evidence_id != application_evidence_id(case_id):
            return MISSING_EVIDENCE
        return render_application_evidence(case, redaction)
    return index.get(evidence_id, MISSING_EVIDENCE)
