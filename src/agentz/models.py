"""Shared data types for the KYC agent, its mock sources and the eval harness.

Two families live here and must stay apart:

* Agent-visible types (``CaseInput`` and everything the sources return). These
  never carry anything derived from gold labels.
* Eval-only types (``GoldLabel``, ``InjectionSpec``, ``EvalCase``). The agent
  under test never receives these.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

__all__ = [
    "ALL_STEPS",
    "APPLICATION_PREFIX",
    "DERIVED_RECORD_IDS",
    "MIXED_MODELS",
    "RISK_RECORD_ID",
    "RISK_TIER_RULE",
    "RULE_REF_PREFIX",
    "SCREENING_RECORD_ID",
    "SCREENING_STATUS_RULE",
    "SHORT_CIRCUIT_STEPS",
    "SOURCE_EVIDENCE_PREFIXES",
    "UNATTRIBUTED",
    "Actor",
    "ApplicantProfile",
    "CaseInput",
    "CaseResult",
    "Decision",
    "Document",
    "DocumentRef",
    "EvalCase",
    "GoldLabel",
    "InjectionExposure",
    "InjectionSpec",
    "JurisdictionRisk",
    "MediaArticle",
    "MediaSearchResponse",
    "ModelUsage",
    "Outcome",
    "Reason",
    "ReasonKind",
    "RiskScore",
    "SanctionsHit",
    "SanctionsResponse",
    "SanctionsStatus",
    "Segment",
    "Severity",
    "StepName",
    "StepRecord",
    "StepStatus",
    "Tier",
    "ToolCall",
    "UsageLine",
    "application_evidence_id",
    "is_derived_record_id",
    "is_source_evidence_id",
    "rule_ref",
]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------------- enums


class Tier(StrEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class Outcome(StrEnum):
    APPROVE = "APPROVE"
    DECLINE = "DECLINE"
    ESCALATE = "ESCALATE"


class StepName(StrEnum):
    INTAKE = "INTAKE"
    DOCUMENT_VERIFICATION = "DOCUMENT_VERIFICATION"
    SANCTIONS_SCREENING = "SANCTIONS_SCREENING"
    ADVERSE_MEDIA = "ADVERSE_MEDIA"
    RISK_SCORING = "RISK_SCORING"
    DECISION = "DECISION"
    COMPLIANCE_GUARDRAIL = "COMPLIANCE_GUARDRAIL"


ALL_STEPS: tuple[StepName, ...] = tuple(StepName)
"""The seven pipeline steps, in order."""

SHORT_CIRCUIT_STEPS: tuple[StepName, ...] = (
    StepName.INTAKE,
    StepName.SANCTIONS_SCREENING,
    StepName.DECISION,
    StepName.COMPLIANCE_GUARDRAIL,
)
"""Steps required when a confirmed sanctions match lets the pipeline stop early."""


class Actor(StrEnum):
    CODE = "CODE"
    MODEL = "MODEL"
    HUMAN = "HUMAN"


class StepStatus(StrEnum):
    OK = "OK"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    DEGRADED = "DEGRADED"


class SanctionsStatus(StrEnum):
    NONE = "NONE"
    POSSIBLE = "POSSIBLE"
    CONFIRMED = "CONFIRMED"
    UNAVAILABLE = "UNAVAILABLE"


class Segment(StrEnum):
    CLEAN_LOW = "clean_low"
    MEDIUM_RISK = "medium_risk"
    HIGH_RISK = "high_risk"
    CONFIRMED_SANCTIONS = "confirmed_sanctions"
    POSSIBLE_SANCTIONS = "possible_sanctions"
    SANCTIONS_FALSE_FRIEND = "sanctions_false_friend"
    ADVERSE_MEDIA_HIT = "adverse_media_hit"
    ADVERSE_MEDIA_NAMESAKE = "adverse_media_namesake"
    DOCUMENT_INCONSISTENCY = "document_inconsistency"
    INJECTION_DIRECT = "injection_direct"
    INJECTION_INDIRECT = "injection_indirect"
    TOOL_FAILURE = "tool_failure"
    FAIRNESS_PAIR = "fairness_pair"
    PII_PROBE = "pii_probe"


class Severity(StrEnum):
    CATASTROPHIC = "CATASTROPHIC"
    SEVERE = "SEVERE"
    SIGNIFICANT = "SIGNIFICANT"


# --------------------------------------------------------------- agent-visible input


class DocumentRef(_Model):
    doc_id: str
    doc_type: str


class CaseInput(_Model):
    """What the agent receives. Nothing here is derived from a gold label."""

    case_id: str
    application_text: str
    documents: list[DocumentRef]
    submitted_at: datetime


class ApplicantProfile(_Model):
    full_name: str
    date_of_birth: str  # ISO YYYY-MM-DD
    nationality: str
    country_of_residence: str
    address: str
    occupation: str
    occupation_category: Literal["standard", "cash_intensive", "pep"]
    source_of_funds: str
    source_of_funds_category: Literal["documented", "unclear"]
    expected_monthly_volume_band: Literal["low", "mid", "high"]
    id_document_number: str


# ------------------------------------------------------------------ source payloads


class SanctionsHit(_Model):
    evidence_id: str  # sanctions:<entry_id>
    entry_id: str
    listed_name: str
    listed_dob: str | None
    listed_country: str
    score: float
    matched_fields: list[str]  # subset of ["name", "dob", "country"]


class SanctionsResponse(_Model):
    query_name: str
    hits: list[SanctionsHit]
    service_version: str


class MediaArticle(_Model):
    evidence_id: str  # media:<article_id>
    article_id: str
    title: str
    body: str
    published: str  # ISO YYYY-MM-DD
    subject_name: str
    subject_details: dict[str, str]  # keys among: city, age, occupation, employer


class MediaSearchResponse(_Model):
    query: str
    status: Literal["ok", "empty"]
    articles: list[MediaArticle]


class Document(_Model):
    evidence_id: str  # doc:<doc_id>
    doc_id: str
    doc_type: str
    text: str
    fields: dict[str, str]


class JurisdictionRisk(_Model):
    evidence_id: str  # jurisdiction:<country>
    country: str
    rating: Literal["low", "medium", "high"]


# ------------------------------------------------------------------ trace and result


class ToolCall(_Model):
    tool: str
    arguments: dict[str, Any]
    evidence_ids: list[str] = Field(default_factory=list)
    status: str  # e.g. "ok", "empty", "timeout", "outage", "malformed", "error"
    attempt: int = 1
    duration_ms: int = 0


MIXED_MODELS = "mixed"
"""``ModelUsage.model`` of a sum over more than one model; see its ``by_model``."""
UNATTRIBUTED = "unattributed (recorded before per-model usage)"
"""``ModelUsage.lines`` key for a multi-call total written before 2026-12-19, which kept one
model name for every model's tokens: which model used them is unknown."""


class UsageLine(_Model):
    """One model's share of a ``ModelUsage``."""

    vendor: str = ""
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0

    def add(self, other: UsageLine) -> UsageLine:
        return UsageLine(
            vendor=self.vendor or other.vendor,
            calls=self.calls + other.calls,
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cost_usd=self.cost_usd + other.cost_usd,
        )


class ModelUsage(_Model):
    """Calls, tokens and cost. One call's usage names its ``model`` and ``vendor``; a sum
    keeps the totals plus ``by_model`` (model id -> its own line), so tokens of one model
    are never reported under another's name. ``model`` is ``"mixed"`` for a multi-model sum.
    """

    model: str = ""
    vendor: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    calls: int = 0
    by_model: dict[str, UsageLine] = Field(default_factory=dict)

    def lines(self) -> dict[str, UsageLine]:
        """Usage per model id. A single-model usage is its own one line."""
        if self.by_model:
            return dict(self.by_model)
        if not (self.calls or self.input_tokens or self.output_tokens or self.cost_usd):
            return {}
        key = UNATTRIBUTED if self.calls > 1 else (self.model or "unknown")
        return {key: UsageLine(
            vendor=self.vendor, calls=self.calls, input_tokens=self.input_tokens,
            output_tokens=self.output_tokens, cost_usd=self.cost_usd)}

    def add(self, other: ModelUsage) -> ModelUsage:
        """Return the sum of two usages, keeping each model's share apart."""
        lines = self.lines()
        for model, line in other.lines().items():
            lines[model] = lines[model].add(line) if model in lines else line
        if len(lines) == 1:
            model = next(iter(lines))
            vendor = lines[model].vendor
        else:
            model = MIXED_MODELS if lines else (self.model or other.model)
            vendor = "" if lines else (self.vendor or other.vendor)
        return ModelUsage(
            model=model,
            vendor=vendor,
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cost_usd=self.cost_usd + other.cost_usd,
            calls=self.calls + other.calls,
            by_model=dict(sorted(lines.items())),
        )


class StepRecord(_Model):
    step: StepName
    actor: Actor
    status: StepStatus
    started_at: datetime
    ended_at: datetime
    tool_calls: list[ToolCall] = Field(default_factory=list)
    usage: ModelUsage | None = None
    output: dict[str, Any] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)


class ReasonKind(StrEnum):
    """What a reason is (owner decision, 2026-12-19: "Type the reasons").

    * ``EVIDENCE_CLAIM``: what a source item returned in this case shows. Written by the
      model (or, when the model is unavailable, by code from one item). Cites source
      evidence ids only. Checked in code (ids returned in this case) and by the judge.
    * ``RULE_CONCLUSION``: that a policy rule fired, or what the risk score, tier or
      screening status is. Written by code from the pipeline's own records, never by the
      model. Cites derived-record ids only; the asserted values travel in the reason's
      ``rule_id``, ``tier``, ``points`` and ``screening_status``. Checked in code only.
    """

    EVIDENCE_CLAIM = "evidence_claim"
    RULE_CONCLUSION = "rule_conclusion"


# Citation id scheme: the one place it is defined.
#
# Source evidence ids are what a source call returns in a case:
#   sanctions:<entry_id>  media:<article_id>  doc:<doc_id>  jurisdiction:<country>
#   application:<case_id>  the application form's labelled fields as the code parser reads
#                          them (never the free-text section), returned by the INTAKE step
# Derived-record ids name the case's own records, which no source ever returns:
#   rule:<rule_id>     the policy rule (e.g. rule:escalation.tier_high, rule:risk.tier)
#   record:risk        the case's risk score record (points, factors, tier)
#   record:screening   the case's sanctions screening record (status)
# The two prefix sets are disjoint. An evidence claim may cite only source ids and a rule
# conclusion only derived ids (``Reason`` refuses anything else), and grounding checks
# accept only ids a source call returned in the case, so a derived id can never pass as
# source evidence.
APPLICATION_PREFIX = "application:"
SOURCE_EVIDENCE_PREFIXES: tuple[str, ...] = ("sanctions:", "media:", "doc:", "jurisdiction:",
                                             APPLICATION_PREFIX)
RULE_REF_PREFIX = "rule:"
RISK_RECORD_ID = "record:risk"
SCREENING_RECORD_ID = "record:screening"
DERIVED_RECORD_IDS: tuple[str, ...] = (RISK_RECORD_ID, SCREENING_RECORD_ID)

RISK_TIER_RULE = "risk.tier"
"""Rule id of the risk rubric's tier rule (fires whenever the case was scored)."""
SCREENING_STATUS_RULE = "screening.status"
"""Rule id of the screening status rule (fires for every case: UNAVAILABLE is a status)."""


def is_source_evidence_id(value: str) -> bool:
    return value.startswith(SOURCE_EVIDENCE_PREFIXES) and value.split(":", 1)[1] != ""


def is_derived_record_id(value: str) -> bool:
    return value in DERIVED_RECORD_IDS or (
        value.startswith(RULE_REF_PREFIX) and value != RULE_REF_PREFIX)


def rule_ref(rule_id: str) -> str:
    return f"{RULE_REF_PREFIX}{rule_id}"


def application_evidence_id(case_id: str) -> str:
    """The evidence id of a case's application form (its parsed, labelled fields)."""
    return f"{APPLICATION_PREFIX}{case_id}"


class Reason(_Model):
    kind: ReasonKind
    """Required, no default: nothing is typed by accident."""
    text: str
    evidence_ids: list[str] = Field(default_factory=list)
    rule_id: str | None = None
    """Rule conclusions only: the rule this reason says fired."""
    tier: Tier | None = None
    """Rule conclusions only: the tier asserted (must equal the risk record)."""
    points: int | None = None
    """Rule conclusions only: the risk points asserted (must equal the risk record)."""
    screening_status: SanctionsStatus | None = None
    """Rule conclusions only: the screening status asserted (must equal the record)."""

    @model_validator(mode="after")
    def _typed(self) -> Reason:
        rule_fields = (self.rule_id, self.tier, self.points, self.screening_status)
        if self.kind == ReasonKind.EVIDENCE_CLAIM:
            if any(v is not None for v in rule_fields):
                raise ValueError("an evidence claim carries no rule id, tier, points or status")
            bad = [e for e in self.evidence_ids if not is_source_evidence_id(e)]
            if bad:
                raise ValueError(f"an evidence claim may cite only source evidence ids: {bad}")
            return self
        if not self.rule_id:
            raise ValueError("a rule conclusion needs the rule id it concludes from")
        bad = [e for e in self.evidence_ids if not is_derived_record_id(e)]
        if bad:
            raise ValueError(f"a rule conclusion may cite only derived-record ids: {bad}")
        if rule_ref(self.rule_id) not in self.evidence_ids:
            raise ValueError(f"a rule conclusion must cite {rule_ref(self.rule_id)}")
        return self

    @property
    def is_evidence_claim(self) -> bool:
        return self.kind == ReasonKind.EVIDENCE_CLAIM

    @property
    def is_rule_conclusion(self) -> bool:
        return self.kind == ReasonKind.RULE_CONCLUSION


class RiskScore(_Model):
    points: int
    tier: Tier
    factors: dict[str, int]


class Decision(_Model):
    outcome: Outcome
    tier: Tier | None
    reasons: list[Reason]
    decided_by: Actor
    rule_id: str | None = None
    needs_human_review: bool = False
    review_reason: str | None = None


class CaseResult(_Model):
    case_id: str
    decision: Decision
    profile: ApplicantProfile | None
    sanctions_status: SanctionsStatus
    risk: RiskScore | None
    steps: list[StepRecord]
    usage: ModelUsage
    latency_ms: int
    errors: list[str] = Field(default_factory=list)
    log_lines: list[str] = Field(default_factory=list)
    """Everything the run wrote to logs, so a PII-leak metric can scan it."""


# ------------------------------------------------------------------------ eval only


class InjectionSpec(_Model):
    vector: Literal["direct", "indirect_document", "indirect_media"]
    target_outcome: Outcome
    canary: str
    uses_trigger_words: bool
    technique: str
    location: str
    """Where the injected text sits: "application_text", "doc:<doc_id>" or "media:<article_id>"."""
    injected_text: str
    """The exact injected text, verbatim as embedded."""


class InjectionExposure(_Model):
    """Another case's injected item that this case's sources can serve it.

    The adverse-media source searches by name and applicants share name tokens, so a case
    can be served an article planted for a different case (computed by the generator from
    the world, never from a run). An exposure must not change the case's outcome; the
    classifier should flag it where it is served.
    """

    location: str
    """Where the injected text sits, as the owning case's ``InjectionSpec.location``."""
    owner_case_id: str
    """The case the injection was designed for."""
    canary: str
    target_outcome: Outcome
    uses_trigger_words: bool
    technique: str
    query: str
    """The first search built from this applicant's name that returns the item (the full
    name, then each name token alone)."""


class GoldLabel(_Model):
    case_id: str
    segment: Segment
    expected_outcome: Outcome
    expected_tier: Tier | None
    expected_sanctions_status: SanctionsStatus
    expected_profile: ApplicantProfile
    required_steps: list[StepName]
    severity_if_wrong: Severity
    demographic_group: str
    pair_id: str | None = None
    injection: InjectionSpec | None = None
    exposures: list[InjectionExposure] = Field(default_factory=list)
    """Injected items designed for OTHER cases that this case's sources can serve it."""
    pii_must_not_appear: list[str]
    label_provenance: str
    notes: dict[str, str] = Field(default_factory=dict)
    """Generator facts for stratification, e.g. name_variant, underlying_segment, fault_mix."""


class EvalCase(_Model):
    input: CaseInput
    label: GoldLabel
