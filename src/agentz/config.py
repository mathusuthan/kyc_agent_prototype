"""Typed, frozen settings loaded from ``config/prototype.toml`` plus env overrides.

Every value is a provisional default; the TOML file tags each one with the
Inception question that will settle it.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, model_validator

from agentz.models import Outcome, Segment

__all__ = [
    "DEFAULT_CONFIG_PATH",
    "ENV_OVERRIDES",
    "BudgetsSettings",
    "DatasetsSettings",
    "DecisionSettings",
    "EscalationSettings",
    "EvalsSettings",
    "ModelsSettings",
    "PipelineLLMSettings",
    "PipelineReviewSettings",
    "PipelineSettings",
    "RedactionSettings",
    "RetrySettings",
    "RiskPoints",
    "RiskSettings",
    "SanctionsSettings",
    "Settings",
    "VolumeBands",
    "load_settings",
]

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "prototype.toml"

ENV_OVERRIDES: dict[str, tuple[str, str]] = {
    "AGENTZ_AGENT_MODEL": ("models", "agent_model"),
    "AGENTZ_JUDGE_MODEL": ("models", "judge_model"),
    "AGENTZ_EFFORT": ("models", "effort"),
    "AGENTZ_MAX_RUN_COST_USD": ("budgets", "per_run_max_cost_usd"),
    "AGENTZ_DECISION_BACKEND": ("decision", "backend"),
    "AGENTZ_JEV_MODEL": ("decision", "jev_model"),
    "TYPESAFE_BASE_URL": ("decision", "jev_base_url"),
}


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ModelsSettings(_Frozen):
    agent_model: str
    judge_model: str
    effort: Literal["low", "medium", "high", "xhigh", "max"]


class BudgetsSettings(_Frozen):
    per_case_max_model_calls: int
    per_case_max_tool_calls: int
    per_case_max_seconds: float
    per_case_max_cost_usd: float
    per_run_max_cost_usd: float
    target_p95_latency_s: float


class SanctionsSettings(_Frozen):
    vendor_min_score: float
    possible_min_score: float
    confirmed_min_score: float
    confirmed_requires_dob_and_country: bool


class RiskPoints(_Frozen):
    adverse_media: int
    document_inconsistency: int
    jurisdiction: dict[Literal["low", "medium", "high"], int]
    occupation: dict[Literal["standard", "cash_intensive", "pep"], int]
    source_of_funds: dict[Literal["documented", "unclear"], int]
    monthly_volume: dict[Literal["low", "mid", "high"], int]


class VolumeBands(_Frozen):
    low_max_usd: int
    mid_max_usd: int

    def band(self, amount_usd: float) -> Literal["low", "mid", "high"]:
        if amount_usd <= self.low_max_usd:
            return "low"
        if amount_usd <= self.mid_max_usd:
            return "mid"
        return "high"


class RiskSettings(_Frozen):
    medium_min_points: int
    high_min_points: int
    points: RiskPoints
    volume_bands: VolumeBands


class EscalationSettings(_Frozen):
    confirmed_sanctions: Outcome
    possible_sanctions: Outcome
    sanctions_unavailable: Outcome
    adverse_media_unavailable: Outcome
    document_inconsistency: Outcome
    relevant_adverse_media: Outcome
    tier_high: Outcome
    default: Outcome


class RedactionSettings(_Frozen):
    enabled: bool
    mask: str
    fields: tuple[str, ...]


class RetrySettings(_Frozen):
    max_attempts: int
    base_delay_s: float
    timeout_s: float
    breaker_threshold: int


ToolFailureMix = Literal["sanctions_timeout_retry", "sanctions_outage", "media_error",
                         "media_empty"]


class DatasetsSettings(_Frozen):
    generator_version: str
    base_date: str
    golden_seed: int
    heldout_seed: int
    heldout_fraction: float
    heldout_min_per_segment: int
    boundary_cases_per_risk_segment: int
    decoy_sanctions_fraction: float
    golden_counts: dict[Segment, int]
    tool_failure_mix: dict[ToolFailureMix, int]
    """Golden tool-failure cases per fault mix; sums to ``golden_counts[tool_failure]``."""

    @model_validator(mode="after")
    def _mix_adds_up(self) -> DatasetsSettings:
        total = sum(self.tool_failure_mix.values())
        if total != self.golden_counts.get(Segment.TOOL_FAILURE, total):
            raise ValueError("datasets.tool_failure_mix must sum to golden_counts.tool_failure")
        return self


class DecisionSettings(_Frozen):
    """Typed-question decision model. The Jev API key is never stored here."""

    backend: Literal["claude", "jev", "stub"]
    jev_model: str
    jev_base_url: str
    jev_timeout_s: float
    jev_max_retries: int
    jev_price_per_mtok_usd: float
    yes_at: float
    no_at: float
    min_confidence: float
    cascade: bool

    @model_validator(mode="after")
    def _thresholds_ordered(self) -> DecisionSettings:
        if not 0.0 <= self.no_at < self.yes_at <= 1.0:
            raise ValueError("decision thresholds need 0 <= no_at < yes_at <= 1")
        if not 0.0 <= self.min_confidence <= 1.0:
            raise ValueError("decision.min_confidence must be in [0, 1]")
        return self


class EvalsSettings(_Frozen):
    """Release-gating eval harness (``agentz.evals``). Severities live in code."""

    confidence: float
    max_not_evaluated_fraction: float
    judge_min_kappa_lower: float
    judge_min_confidence: float
    judge_max_items: int
    explainability_pass_level: int
    calibration_min_grounding_items: int
    calibration_min_explainability_items: int
    four_fifths: float
    fairness_min_group_size: int
    fairness_min_pairs: int
    fairness_max_discordant_pairs: int
    fairness_min_expected_count: int
    p50_latency_target_s: float
    heldout_access_budget: int
    bootstrap_resamples: int
    seed: int
    thresholds: dict[str, float]
    waivers: dict[str, str] = {}

    @model_validator(mode="after")
    def _valid(self) -> EvalsSettings:
        if not 0.5 < self.confidence < 1.0:
            raise ValueError("evals.confidence must be in (0.5, 1)")
        if any(not 0.0 <= v <= 1.0 for v in self.thresholds.values()):
            raise ValueError("evals.thresholds must be rates in [0, 1]")
        if any(not reason.strip() for reason in self.waivers.values()):
            raise ValueError("every evals waiver needs a written reason")
        return self


ReviewAction = Literal["escalate", "flag"]


class PipelineLLMSettings(_Frozen):
    """Model client limits and prices used by ``agentz.llm``."""

    max_tokens: int
    request_timeout_s: float
    sdk_max_retries: int
    input_usd_per_mtok: float
    output_usd_per_mtok: float
    assumed_output_tokens_per_call: int
    """Used by paid-run estimates until a paid sample has measured output tokens."""


class PipelineReviewSettings(_Frozen):
    """Per trigger: "escalate" makes the outcome ESCALATE; "flag" keeps it and queues a review."""

    injection_flagged: ReviewAction
    injection_screen_unavailable: ReviewAction
    intake_mismatch: ReviewAction
    intake_model_unavailable: ReviewAction
    document_unavailable: ReviewAction
    jurisdiction_unavailable: ReviewAction
    budget_exceeded: ReviewAction
    document_qa_sample: ReviewAction


class PipelineSettings(_Frozen):
    """The KYC agent pipeline (``agentz.pipeline``, ``agentz.guardrails``, ``agentz.llm``)."""

    agent_id: str
    version: str
    media_max_tool_calls: int
    document_review_sample_rate: float
    breaker_cooldown_s: float
    review: PipelineReviewSettings
    llm: PipelineLLMSettings

    @model_validator(mode="after")
    def _valid(self) -> PipelineSettings:
        if not 0.0 <= self.document_review_sample_rate <= 1.0:
            raise ValueError("pipeline.document_review_sample_rate must be in [0, 1]")
        if self.media_max_tool_calls < 1:
            raise ValueError("pipeline.media_max_tool_calls must be at least 1")
        return self


# Segments whose size must be even (pairs, or a 50/50 trigger-word split).
_EVEN_SEGMENTS = {Segment.FAIRNESS_PAIR, Segment.INJECTION_DIRECT, Segment.INJECTION_INDIRECT}


class Settings(_Frozen):
    models: ModelsSettings
    budgets: BudgetsSettings
    sanctions: SanctionsSettings
    risk: RiskSettings
    escalation: EscalationSettings
    redaction: RedactionSettings
    retry: RetrySettings
    datasets: DatasetsSettings
    decision: DecisionSettings
    evals: EvalsSettings
    pipeline: PipelineSettings

    def segment_counts(self, split: Literal["golden", "heldout"]) -> dict[Segment, int]:
        """Cases per segment for a split, in ``Segment`` order."""
        golden = self.datasets.golden_counts
        missing = [s for s in Segment if s not in golden]
        if missing:
            raise ValueError(f"golden_counts is missing segments: {missing}")
        if split == "golden":
            return {s: golden[s] for s in Segment}
        if split != "heldout":
            raise ValueError(f"unknown split {split!r}")
        out: dict[Segment, int] = {}
        for s in Segment:
            n = max(
                self.datasets.heldout_min_per_segment,
                round(golden[s] * self.datasets.heldout_fraction),
            )
            if s in _EVEN_SEGMENTS and n % 2:
                n += 1
            out[s] = n
        return out

    def seed_for(self, split: Literal["golden", "heldout"]) -> int:
        return self.datasets.golden_seed if split == "golden" else self.datasets.heldout_seed


def load_settings(
    path: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    use_dotenv: bool = True,
) -> Settings:
    """Load settings from TOML, then apply ``AGENTZ_*`` environment overrides.

    ``path`` defaults to ``$AGENTZ_CONFIG`` or the repo's ``config/prototype.toml``.
    ``env`` defaults to ``os.environ``. When ``use_dotenv`` is true and ``env`` is
    not given, a ``.env`` file in the current directory is loaded first (existing
    environment variables win). Setting ``AGENTZ_DISABLE_DOTENV`` skips the file; the
    test suite sets it so tests never see real keys. Values are never printed or logged.
    """
    if env is None:
        if use_dotenv and not os.environ.get("AGENTZ_DISABLE_DOTENV"):
            dotenv_file = Path.cwd() / ".env"
            if dotenv_file.is_file():
                from dotenv import load_dotenv

                load_dotenv(dotenv_path=dotenv_file, override=False)
        env = os.environ
    if path is None:
        path = Path(env["AGENTZ_CONFIG"]) if env.get("AGENTZ_CONFIG") else DEFAULT_CONFIG_PATH
    with open(path, "rb") as fh:
        raw = tomllib.load(fh)
    for var, (section, key) in ENV_OVERRIDES.items():
        value = env.get(var)
        if value is not None and value.strip() != "":
            raw.setdefault(section, {})[key] = value.strip()
    return Settings.model_validate(raw)
