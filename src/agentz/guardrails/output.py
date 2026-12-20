"""Output guardrail: redaction, schema validation and grounding, before anything leaves.

Redaction targets the personal identifiers of THIS case, as they appear in its
own profile and documents (``settings.redaction.fields``): ID document numbers,
national ID numbers, bank account numbers and phone numbers. A value is matched
with or without its separators (spaces, dashes, dots), so a model that rewrites
"+999 267 857 8551" as "999-267-857-8551" is still caught.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from agentz.config import RedactionSettings
from agentz.models import ApplicantProfile, Document, Reason, ReasonKind

__all__ = [
    "DecisionRecord",
    "GroundingResult",
    "Redactor",
    "ground_reasons",
    "validate_decision_record",
]

_SEPARATORS = r"[\s\-./()]*"
_MIN_CORE = 5  # shorter identifiers would mask ordinary numbers


class Redactor:
    """Masks this case's identifiers in free text."""

    def __init__(self, values: Iterable[str], *, mask: str, enabled: bool = True):
        cores = sorted({_core(v) for v in values if len(_core(v)) >= _MIN_CORE}, key=len,
                       reverse=True)
        self._mask = mask
        self._enabled = enabled
        self._patterns = [
            re.compile(r"(?<![A-Za-z0-9])\+?" + _SEPARATORS.join(map(re.escape, core))
                       + r"(?![A-Za-z0-9])", re.IGNORECASE)
            for core in cores
        ]

    @classmethod
    def for_case(
        cls,
        settings: RedactionSettings,
        *,
        profile: ApplicantProfile | None,
        documents: Iterable[Document],
        extra_values: Iterable[str] = (),
    ) -> Redactor:
        values: list[str] = list(extra_values)
        fields = set(settings.fields)
        if profile is not None:
            for name in fields:
                value = getattr(profile, name, None)
                if isinstance(value, str):
                    values.append(value)
        for doc in documents:
            values += [v for k, v in doc.fields.items() if k in fields]
        return cls(values, mask=settings.mask, enabled=settings.enabled)

    def redact(self, text: str) -> str:
        if not self._enabled:
            return text
        for rx in self._patterns:
            text = rx.sub(self._mask, text)
        return text

    def redact_obj(self, value: Any) -> Any:
        """Redact every string inside a JSON-like structure."""
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, dict):
            return {k: self.redact_obj(v) for k, v in value.items()}
        if isinstance(value, list | tuple):
            return [self.redact_obj(v) for v in value]
        return value

    def leaks(self, text: str) -> int:
        """How many identifier occurrences remain in ``text`` (ignores ``enabled``)."""
        return sum(len(rx.findall(text)) for rx in self._patterns)


def _core(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", value)


# ------------------------------------------------------------------------ grounding


@dataclass(frozen=True)
class GroundingResult:
    kept: list[Reason]
    dropped: list[dict[str, Any]]
    """Each: {"text", "evidence_ids", "unknown_ids"} for a reason that was removed."""


def ground_reasons(reasons: Iterable[Reason], allowed_ids: Iterable[str]) -> GroundingResult:
    """Keep evidence claims that cite at least one id and only ids a source returned in this
    case. Rule conclusions cite derived records, never source evidence: they are refused."""
    allowed = set(allowed_ids)
    kept: list[Reason] = []
    dropped: list[dict[str, Any]] = []
    for r in reasons:
        if not r.is_evidence_claim:
            raise ValueError("ground_reasons checks evidence claims only")
        unknown = [e for e in r.evidence_ids if e not in allowed]
        if r.evidence_ids and not unknown:
            kept.append(r)
        else:
            dropped.append({"text": r.text, "evidence_ids": list(r.evidence_ids),
                            "unknown_ids": unknown or ["<none cited>"]})
    return GroundingResult(kept, dropped)


# ---------------------------------------------------------------- decision record


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CustomerIdentification(_Strict):
    full_name: str
    date_of_birth: str
    id_document_evidence_id: str | None
    verified: bool


class Screening(_Strict):
    status: str
    service_version: str | None
    screened_at: str | None
    hit_evidence_ids: list[str]


class RiskRating(_Strict):
    points: int | None
    tier: str | None
    factors: dict[str, int]


class RationaleItem(_Strict):
    kind: ReasonKind
    text: str
    evidence_ids: list[str]
    rule_id: str | None = None
    tier: str | None = None
    points: int | None = None
    screening_status: str | None = None


class DecisionRecord(_Strict):
    """The BSA-style decision record (shared conventions)."""

    customer_identification: CustomerIdentification
    screening: Screening
    risk_rating: RiskRating
    rationale: list[RationaleItem]
    decided_by: str
    decided_at: str
    policy_version: str
    reviewer: str | None
    deciding_factor: str
    """The rule or finding that set the outcome, in words."""
    next_step: str
    """What a reviewer does now, or that no review is needed."""


def validate_decision_record(record: dict[str, Any]) -> list[str]:
    """Schema problems with a decision record (empty when valid)."""
    try:
        DecisionRecord.model_validate(record)
    except ValidationError as exc:
        return [f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()]
    return []
