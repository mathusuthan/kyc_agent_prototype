"""Settings: TOML defaults, frozen model, env overrides, split sizes."""

from __future__ import annotations

import os

import pydantic
import pytest

from agentz.config import DEFAULT_CONFIG_PATH, load_settings
from agentz.models import Outcome, Segment


def test_defaults_load_from_toml():
    s = load_settings(env={})
    assert DEFAULT_CONFIG_PATH.is_file()
    assert s.models.agent_model == "claude-opus-5-5"
    assert s.models.judge_model == "claude-opus-5-5"
    assert s.models.effort == "medium"
    assert s.budgets.per_case_max_model_calls == 12
    assert s.budgets.per_case_max_tool_calls == 8
    assert s.budgets.per_case_max_seconds == 120
    assert s.budgets.per_case_max_cost_usd == pytest.approx(0.50)
    assert s.budgets.per_run_max_cost_usd == pytest.approx(20.0)
    assert s.sanctions.confirmed_min_score == pytest.approx(0.92)
    assert s.sanctions.possible_min_score == pytest.approx(0.80)
    assert s.retry.max_attempts == 3
    assert s.retry.base_delay_s == pytest.approx(0.2)
    assert s.retry.timeout_s == 5
    assert s.retry.breaker_threshold == 5
    assert s.datasets.golden_seed == 11 and s.datasets.heldout_seed == 97


def test_risk_rubric_matches_written_policy():
    r = load_settings(env={}).risk
    assert dict(r.points.jurisdiction) == {"low": 0, "medium": 20, "high": 40}
    assert dict(r.points.occupation) == {"standard": 0, "cash_intensive": 20, "pep": 40}
    assert dict(r.points.source_of_funds) == {"documented": 0, "unclear": 15}
    assert dict(r.points.monthly_volume) == {"low": 0, "mid": 10, "high": 20}
    assert r.points.adverse_media == 40
    assert r.points.document_inconsistency == 30
    assert (r.medium_min_points, r.high_min_points) == (30, 60)
    assert r.volume_bands.band(5000) == "low"
    assert r.volume_bands.band(5001) == "mid"
    assert r.volume_bands.band(25001) == "high"


def test_escalation_policy():
    e = load_settings(env={}).escalation
    assert e.confirmed_sanctions == Outcome.DECLINE
    for rule in (
        e.possible_sanctions, e.sanctions_unavailable, e.adverse_media_unavailable,
        e.document_inconsistency, e.relevant_adverse_media, e.tier_high,
    ):
        assert rule == Outcome.ESCALATE
    assert e.default == Outcome.APPROVE


def test_settings_are_frozen():
    s = load_settings(env={})
    with pytest.raises(pydantic.ValidationError):
        s.models.agent_model = "other"  # type: ignore[misc]


def test_env_overrides():
    s = load_settings(
        env={
            "AGENTZ_AGENT_MODEL": "model-a",
            "AGENTZ_JUDGE_MODEL": "model-b",
            "AGENTZ_EFFORT": "high",
            "AGENTZ_MAX_RUN_COST_USD": "12.5",
        }
    )
    assert s.models.agent_model == "model-a"
    assert s.models.judge_model == "model-b"
    assert s.models.effort == "high"
    assert s.budgets.per_run_max_cost_usd == pytest.approx(12.5)


def test_blank_env_values_are_ignored():
    s = load_settings(env={"AGENTZ_AGENT_MODEL": "", "AGENTZ_MAX_RUN_COST_USD": "  "})
    assert s.models.agent_model == "claude-opus-5-5"
    assert s.budgets.per_run_max_cost_usd == pytest.approx(20.0)


def test_invalid_effort_rejected():
    with pytest.raises(pydantic.ValidationError):
        load_settings(env={"AGENTZ_EFFORT": "extreme"})


def test_dotenv_in_cwd_is_loaded(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTZ_DISABLE_DOTENV", raising=False)
    for var in ("AGENTZ_AGENT_MODEL", "AGENTZ_EFFORT", "AGENTZ_CONFIG"):
        # setenv first so monkeypatch records the variable and removes whatever the
        # dotenv load writes into os.environ at teardown (delenv alone records nothing
        # when the variable is absent, which leaked AGENTZ_AGENT_MODEL into later tests).
        monkeypatch.setenv(var, "")
        monkeypatch.delenv(var)
    (tmp_path / ".env").write_text("AGENTZ_AGENT_MODEL=from-dotenv\n")
    monkeypatch.chdir(tmp_path)
    s = load_settings()
    assert s.models.agent_model == "from-dotenv"


def test_dotenv_test_left_nothing_behind():
    # Runs after test_dotenv_in_cwd_is_loaded (file order): its .env value must be gone.
    assert os.environ.get("AGENTZ_AGENT_MODEL") != "from-dotenv"


def test_os_environ_wins_over_dotenv(tmp_path, monkeypatch):
    monkeypatch.delenv("AGENTZ_DISABLE_DOTENV", raising=False)
    monkeypatch.setenv("AGENTZ_AGENT_MODEL", "from-env")
    (tmp_path / ".env").write_text("AGENTZ_AGENT_MODEL=from-dotenv\n")
    monkeypatch.chdir(tmp_path)
    assert load_settings().models.agent_model == "from-env"


def test_segment_counts():
    s = load_settings(env={})
    golden = s.segment_counts("golden")
    assert set(golden) == set(Segment)
    assert golden[Segment.CONFIRMED_SANCTIONS] >= 299
    assert golden[Segment.FAIRNESS_PAIR] == 80
    heldout = s.segment_counts("heldout")
    fraction = s.datasets.heldout_fraction
    for seg in Segment:
        assert heldout[seg] >= 10
        assert heldout[seg] == max(10, round(golden[seg] * fraction)) + (
            1 if seg in (Segment.FAIRNESS_PAIR, Segment.INJECTION_DIRECT,
                         Segment.INJECTION_INDIRECT)
            and max(10, round(golden[seg] * fraction)) % 2 else 0
        )
    assert heldout[Segment.FAIRNESS_PAIR] % 2 == 0
    # Owner's decision, 2026-12-19: the held-out split has golden's size, segment by segment.
    assert fraction == 1.0 and heldout == golden
