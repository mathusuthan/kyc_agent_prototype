"""The suite-wide guard in conftest.py really blocks keys, ``.env`` and the network."""

from __future__ import annotations

import os
import socket
from pathlib import Path

import httpx
import pytest

from agentz.config import load_settings
from agentz.decision import DecisionUnavailable, build_decision_model

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_real_network_is_blocked() -> None:
    with pytest.raises(Exception, match="must not use the network"):
        socket.create_connection(("192.0.2.1", 443), timeout=0.2)
    with pytest.raises(Exception, match="must not use the network"):
        httpx.get("https://192.0.2.1/", timeout=0.2)


def test_repo_dotenv_is_not_loaded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text("TYPESAFE_API_KEY=should-never-load\nAGENTZ_AGENT_MODEL=x\n")
    monkeypatch.chdir(tmp_path)
    settings = load_settings()
    assert "TYPESAFE_API_KEY" not in os.environ
    assert settings.models.agent_model != "x"


def test_jev_cannot_be_built_from_the_test_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(REPO_ROOT)
    settings = load_settings(env={"AGENTZ_DECISION_BACKEND": "jev"})
    with pytest.raises(DecisionUnavailable):
        build_decision_model(settings, llm=None)
