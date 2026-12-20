"""``agentz`` CLI with the stub model. The anthropic mode is only tested for its cost refusal."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from agentz import cli
from test_pipeline_support import GOLDEN, SETTINGS


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # no .env is loaded from the repo
    for var in ("AGENTZ_MAX_RUN_COST_USD", "AGENTZ_DECISION_BACKEND"):
        monkeypatch.delenv(var, raising=False)


def agentz(tmp_path: Path, *args: str) -> int:
    return cli.main(["--runs-dir", str(tmp_path / "runs"), *args])


def test_run_case_review_and_audit_round_trip(tmp_path, capsys):
    assert agentz(tmp_path, "run-case", "--case-id", "G-00006", "--operator", "analyst-1") == 0
    out = capsys.readouterr().out
    assert '"case_id": "G-00006"' in out and '"release_valid": false' in out
    assert agentz(tmp_path, "review", "list") == 0
    listed = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert [i["case_id"] for i in listed] == ["G-00006"]
    assert agentz(tmp_path, "review", "decide", "G-00006", "--reviewer", "analyst-1",
                  "--action", "approve") == 1
    assert "maker-checker" in capsys.readouterr().err
    assert agentz(tmp_path, "review", "decide", "G-00006", "--reviewer", "checker-2",
                  "--action", "decline") == 0
    capsys.readouterr()
    assert agentz(tmp_path, "audit", "verify") == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] and report["records"] == 8  # 7 steps + 1 human action


def test_run_split_with_limit_writes_results(tmp_path, capsys):
    assert agentz(tmp_path, "run", "--limit", "5") == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["cases"] == 5 and summary["decision_backend"] == "stub"
    rows = Path(summary["results"]).read_text().splitlines()
    assert len(rows) == 5 and json.loads(rows[0])["case_id"]


def test_audit_verify_fails_on_a_tampered_file(tmp_path, capsys):
    agentz(tmp_path, "run", "--limit", "1")
    path = tmp_path / "runs" / "audit.jsonl"
    path.write_text(path.read_text().replace('"INTAKE"', '"INTAKE2"', 1))
    capsys.readouterr()
    assert agentz(tmp_path, "audit", "verify", str(path)) == 1


def _no_vendor(monkeypatch):
    import anthropic

    def no_models(*_a, **_k):
        raise AssertionError("models must not be built when the run is refused")

    monkeypatch.setattr(cli, "_models", no_models)
    monkeypatch.setattr(anthropic, "Anthropic", no_models)


def test_anthropic_without_paid_prints_the_plan_and_stops(tmp_path, capsys, monkeypatch):
    _no_vendor(monkeypatch)
    assert agentz(tmp_path, "run", "--llm", "anthropic", "--limit", "3",
                  "--profile", str(tmp_path / "no-profile.json")) == 3
    out = capsys.readouterr().out
    assert "PAID RUN PLAN (dry run" in out and "Pass --paid" in out
    assert SETTINGS.models.agent_model in out and "cases: 3" in out
    assert "estimated cost: $" in out and "cap: $" in out
    assert "out ~" in out and "(ASSUMED:" in out and "MEASURED:" not in out


def test_the_cost_plan_reads_the_default_usage_profile_whatever_the_runs_dir(
        tmp_path, capsys, monkeypatch):
    from agentz.evals import plan as plan_module

    _no_vendor(monkeypatch)
    profile = tmp_path / "elsewhere" / "usage-profile.json"
    profile.parent.mkdir()
    profile.write_text(json.dumps({"schema": 2, "components": {"agent": {
        SETTINGS.models.agent_model: {"vendor": "Anthropic", "calls": 10, "input_tokens": 1000,
                                      "output_tokens": 1230, "cost_usd": 0.1,
                                      "run_id": "profile-run"}}}}))
    monkeypatch.setattr(plan_module, "PROFILE_PATH", profile)
    # --runs-dir is tmp_path/runs, which holds no profile: the default location is read.
    assert agentz(tmp_path, "run-case", "--case-id", "G-00006", "--llm", "anthropic") == 3
    out = capsys.readouterr().out
    assert "MEASURED: 123/call over 10 calls, run profile-run" in out
    assert str(profile) in out


def test_run_case_and_run_report_latency(tmp_path, capsys):
    assert agentz(tmp_path, "run-case", "--case-id", "G-00006") == 0
    out = capsys.readouterr().out
    summary = json.loads(out[out.rindex("\n{") + 1:])
    result = json.loads(out[:out.rindex("\n{") + 1])
    assert summary["latency_ms"] == result["latency_ms"]
    assert isinstance(summary["latency_ms"], int)
    assert agentz(tmp_path, "run", "--limit", "4") == 0
    summary = json.loads(capsys.readouterr().out)
    rows = [json.loads(r) for r in Path(summary["results"]).read_text().splitlines()]
    lat = sorted(r["latency_ms"] for r in rows)
    assert summary["latency_ms"] == {"median": (lat[1] + lat[2]) / 2, "max": lat[-1]}


def test_anthropic_full_split_refuses_over_the_cost_cap(tmp_path, capsys, monkeypatch):
    _no_vendor(monkeypatch)
    assert agentz(tmp_path, "run", "--llm", "anthropic", "--paid") == 3
    captured = capsys.readouterr()
    assert "EXCEEDS the cap" in captured.out
    assert "AGENTZ_MAX_RUN_COST_USD" in captured.err and "--limit" in captured.err


def test_eval_delegates_or_explains(tmp_path, capsys, monkeypatch):
    monkeypatch.setitem(sys.modules, "agentz.evals.cli", None)  # simulate absence
    assert cli.main(["eval", "run"]) == 2
    assert "not available" in capsys.readouterr().err


def test_unknown_case_is_reported(tmp_path, capsys):
    assert agentz(tmp_path, "run-case", "--case-id", "NOPE", "--data-dir", str(GOLDEN)) == 2
