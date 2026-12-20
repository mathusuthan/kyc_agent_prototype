"""The eval CLI: exit codes and files (no network; stand-in agent and judge only)."""

from __future__ import annotations

import json

import pytest

from agentz.evals.cli import main
from agentz.evals.heldout import HELDOUT_DIR
from agentz.evals.registry import agent_names, get_agent, judge_names
from agentz.evals.scorecard import EXIT_FAIL, EXIT_HARNESS_ERROR, EXIT_NOT_RELEASE_VALID
from fixtures.harness import settings


@pytest.fixture(autouse=True)
def _offline(tmp_path, monkeypatch):
    """No .env, no vendor key: the CLI must never reach a real model API from tests."""
    monkeypatch.chdir(tmp_path)
    for var in ("TYPESAFE_API_KEY", "ANTHROPIC_API_KEY", "AGENTZ_CONFIG"):
        monkeypatch.delenv(var, raising=False)


def test_registry_has_the_stand_ins():
    assert "reference" in agent_names()
    assert {"heuristic-stub", "jev"} <= set(judge_names())
    assert get_agent("reference", settings()).release_valid is False


def test_calibrate_run_and_gate(tmp_path):
    report = tmp_path / "cal.json"
    assert main(["calibrate", "--judge", "heuristic-stub", "--labels", "synthetic", "--out",
                 str(report)]) == 0
    assert json.loads(report.read_text())["human_labels"] is False
    code = main(["run", "--agent", "reference", "--limit", "60", "--judge", "heuristic-stub",
                 "--calibration", str(report), "--runs-dir", str(tmp_path), "--run-id", "x"])
    # 60 cases cannot support the catastrophic thresholds: fail closed.
    assert code == EXIT_FAIL
    card = json.loads((tmp_path / "x" / "scorecard.json").read_text())
    assert card["run"]["partial"] is True
    assert any("Partial run" in b for b in card["gate"]["release_blockers"])
    assert main(["gate", "--run-dir", str(tmp_path / "x")]) == EXIT_FAIL


def test_gate_without_failures_is_not_release_valid(tmp_path):
    report = tmp_path / "cal.json"
    main(["calibrate", "--judge", "heuristic-stub", "--labels", "synthetic", "--out",
          str(report)])
    code = main(["run", "--agent", "reference", "--judge", "heuristic-stub", "--calibration",
                 str(report), "--runs-dir", str(tmp_path), "--run-id", "full"])
    assert code == EXIT_NOT_RELEASE_VALID
    assert (tmp_path / "full" / "results.jsonl").is_file()


def test_harness_errors_exit_3(tmp_path, capsys):
    assert main(["gate", "--run-dir", str(tmp_path / "missing")]) == EXIT_HARNESS_ERROR
    assert main(["run", "--agent", "reference", "--split-dir", str(HELDOUT_DIR),
                 "--runs-dir", str(tmp_path)]) == EXIT_HARNESS_ERROR
    assert "held-out" in capsys.readouterr().err
    assert main(["bakeoff", "--judges", "heuristic-stub"]) == EXIT_HARNESS_ERROR
    # Jev is paid: without --paid the plan is printed and nothing runs.
    assert main(["calibrate", "--judge", "jev", "--out", str(tmp_path / "j.json")]) == (
        EXIT_HARNESS_ERROR
    )
    assert "Dry run: nothing was called" in capsys.readouterr().out
    # With --paid but no key, Jev is unavailable, and there is no silent fallback.
    assert main(["calibrate", "--judge", "jev", "--paid", "--out", str(tmp_path / "j.json"),
                 "--runs-dir", str(tmp_path)]) == EXIT_HARNESS_ERROR
    assert "TYPESAFE_API_KEY" in capsys.readouterr().err
    assert not (tmp_path / "j.json").exists()


def test_a_reused_calibration_must_carry_the_judges_request_format(tmp_path, capsys):
    """``--calibration`` refuses a report made with another judge request format (system
    prompt, reply schema, rubric) or one that records none; a fresh one is accepted."""
    from agentz.evals.registry import judge_request_format, judge_request_formats

    report = tmp_path / "cal.json"
    assert main(["calibrate", "--judge", "heuristic-stub", "--labels", "synthetic", "--out",
                 str(report)]) == 0
    data = json.loads(report.read_text())
    assert data["request_format_sha256"] == judge_request_format("heuristic-stub", settings())
    base = ["run", "--agent", "reference", "--limit", "30", "--judge", "heuristic-stub",
            "--runs-dir", str(tmp_path)]
    assert main([*base, "--calibration", str(report), "--run-id", "same"]) != (
        EXIT_HARNESS_ERROR)
    assert (tmp_path / "same" / "scorecard.json").is_file()
    capsys.readouterr()

    assert data["request_formats"] == judge_request_formats("heuristic-stub", settings())
    other_tasks = dict.fromkeys(data["request_formats"], "0" * 64)
    for name, changed in (
            ("other", {**data, "request_format_sha256": "0" * 64,
                       "request_formats": other_tasks}),
            ("absent", {k: v for k, v in data.items()
                        if k not in ("request_format_sha256", "request_formats")})):
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(changed))
        assert main([*base, "--calibration", str(path), "--run-id", name]) == (
            EXIT_HARNESS_ERROR)
        err = capsys.readouterr().err
        assert "--calibration refused" in err and "--calibrate-now" in err
        assert not (tmp_path / name).exists()  # refused before the agent ran


def test_the_claude_judge_format_changed_so_old_claude_reports_are_refused():
    from agentz.evals.calibration import (
        CalibrationRefused,
        CalibrationReport,
        check_request_format,
    )
    from agentz.evals.registry import judge_request_format
    from agentz.evals.splits import RUNS_ROOT

    s = settings()
    claude = judge_request_format("claude", s)
    assert claude is not None and claude != judge_request_format("jev-cascade", s)
    effort = s.model_copy(update={"models": s.models.model_copy(update={"effort": "low"})})
    assert judge_request_format("claude", effort) != claude
    old = [RUNS_ROOT / "calibration-claude-opus-5-5-2026-12-19.json",
           RUNS_ROOT / "golden-pipeline-claude-batch-all-5fceecaf-1fd5aab2" / "calibration.json"]
    from agentz.evals.calibration import format_mismatch
    from agentz.evals.registry import judge_request_formats

    tasks = judge_request_formats("claude", s)
    for path in [p for p in old if p.is_file()]:  # the paid reports, read only
        report = CalibrationReport.model_validate_json(path.read_text())
        with pytest.raises(CalibrationRefused, match="--calibrate-now"):
            check_request_format(report, "claude", claude)
        with pytest.raises(CalibrationRefused, match="--calibrate-now"):
            check_request_format(report, "claude", claude, tasks)  # per task: none matches
    # The judge-fix run's report (before the explainability rubric wording of 2026-12-19):
    # its grounding format is today's, so it is accepted, stale for explainability only.
    fix = RUNS_ROOT / "golden-pipeline-claude-batch-all-judge-fix" / "calibration.json"
    if fix.is_file():
        report = CalibrationReport.model_validate_json(fix.read_text())
        check_request_format(report, "claude", claude, tasks)
        assert format_mismatch(report, claude, tasks) == ["explainability"]
