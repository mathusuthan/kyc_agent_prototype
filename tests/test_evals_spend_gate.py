"""The money gate: no paid path starts without --paid, and each prints its plan first."""

from __future__ import annotations

from typing import Any

import anthropic
import pytest

from agentz.config import load_settings
from agentz.decision import jev
from agentz.evals import access, cli
from agentz.evals.scorecard import EXIT_HARNESS_ERROR

SETTINGS = load_settings()
REAL_CONTEXT = cli._Context


@pytest.fixture
def no_vendor(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Any attempt to build a vendor client or model access fails the test."""
    touched: list[str] = []

    def refuse(name: str) -> Any:
        def _refuse(*_a: Any, **_k: Any) -> Any:
            touched.append(name)
            raise AssertionError(f"{name} was built without --paid")
        return _refuse

    monkeypatch.setattr(anthropic, "Anthropic", refuse("anthropic.Anthropic"))
    monkeypatch.setattr(jev.JevDecisionModel, "__init__", refuse("JevDecisionModel"))
    monkeypatch.setattr(access.LiveModels, "__init__", refuse("LiveModels"))
    monkeypatch.setattr(access.BatchModels, "__init__", refuse("BatchModels"))
    monkeypatch.setattr(cli, "_Context", refuse("eval context"))
    return touched


PAID_COMMANDS = [
    ["run", "--agent", "pipeline", "--limit", "5"],
    ["run", "--agent", "pipeline", "--limit", "5", "--mode", "batch", "--live-sample", "3"],
    ["run", "--agent", "pipeline-stub", "--limit", "5", "--judge", "claude"],
    ["run", "--agent", "pipeline-stub", "--limit", "5", "--judge", "jev", "--calibrate-now"],
    ["run", "--agent", "reference", "--limit", "5", "--judge", "jev-cascade"],
    ["calibrate", "--judge", "claude"],
    ["calibrate", "--judge", "jev", "--mode", "batch"],
    ["calibrate", "--judge", "jev-cascade"],
    ["bakeoff", "--judges", "heuristic-stub,claude,jev"],
    ["matrix", "--agent", "pipeline"],
    ["heldout", "--agent", "pipeline", "--mode", "batch", "--live-sample", "3", "--reason",
     "Release candidate check on the held-out split"],
]


@pytest.mark.parametrize("argv", PAID_COMMANDS, ids=lambda a: " ".join(a))
def test_paid_paths_print_the_plan_and_stop_without_paid(argv, tmp_path, capsys, no_vendor):
    code = cli.main([*argv, *(["--runs-dir", str(tmp_path)] if argv[0] != "matrix" else [])])
    out = capsys.readouterr().out
    assert code == EXIT_HARNESS_ERROR
    assert no_vendor == []
    assert "PAID RUN PLAN (dry run: nothing has been called)" in out
    assert "Dry run: nothing was called. Pass --paid" in out
    assert "models:" in out and SETTINGS.models.agent_model in out
    assert "estimated cost: $" in out and "how it was estimated:" in out
    assert f"cap: ${SETTINGS.budgets.per_run_max_cost_usd:.2f}" in out
    if "--mode" in argv:
        assert "times 0.5 for the Message Batches API" in out
    if "--live-sample" in argv:  # exactly N, the same N the run will use
        assert "live latency sample: 3 cases" in out and "live latency sample (3 cases)" in out
        assert "one cap for the whole run" in out


def test_heldout_with_a_paid_agent_plans_without_opening_heldout(tmp_path, capsys, no_vendor,
                                                                monkeypatch):
    def no_open(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("planning must not spend a held-out access")

    monkeypatch.setattr(cli, "open_heldout", no_open)
    code = cli.main(["heldout", "--agent", "pipeline", "--reason", "plan only",
                     "--runs-dir", str(tmp_path)])
    assert code == EXIT_HARNESS_ERROR
    assert "Dry run" in capsys.readouterr().out


def test_free_paths_need_no_flag(tmp_path, capsys, no_vendor, monkeypatch):
    monkeypatch.setattr(cli, "_Context", REAL_CONTEXT)  # vendor clients stay blocked
    assert cli.main(["calibrate", "--judge", "heuristic-stub", "--labels", "synthetic", "--out",
                     str(tmp_path / "c.json")]) == 0
    assert "PAID RUN PLAN" not in capsys.readouterr().out


def test_batch_mode_is_refused_for_offline_runs(tmp_path, capsys, no_vendor):
    assert cli.main(["run", "--agent", "pipeline-stub", "--mode", "batch", "--limit", "3",
                     "--runs-dir", str(tmp_path)]) == EXIT_HARNESS_ERROR
    assert "paid agents or judges only" in capsys.readouterr().err


def test_paid_run_over_the_cap_refuses_before_building_anything(tmp_path, capsys, no_vendor):
    code = cli.main(["run", "--agent", "pipeline", "--paid", "--runs-dir", str(tmp_path)])
    captured = capsys.readouterr()
    assert code == EXIT_HARNESS_ERROR and no_vendor == []
    assert "EXCEEDS the cap" in captured.out and "refusing to start" in captured.err


def _out_lines(plan: str, component: str) -> list[str]:
    """The 'out' line under every component row whose name starts with ``component``."""
    lines = plan.splitlines()
    return [lines[i + 2] for i, x in enumerate(lines) if x.strip().startswith(component)]


def test_plan_marks_each_figure_measured_or_assumed(tmp_path, capsys, no_vendor):
    import json

    from agentz.evals.plan import update_usage_profile
    from agentz.models import ModelUsage

    model = SETTINGS.models.agent_model
    argv = ["run", "--agent", "pipeline", "--limit", "5", "--judge", "claude",
            "--calibrate-now", "--runs-dir", str(tmp_path)]
    cli.main(argv)
    assumed = capsys.readouterr().out
    for comp in ("agent:", "judge (claude)", "calibration (claude)"):
        rows = _out_lines(assumed, comp)
        assert rows and all("ASSUMED: 400/call" in r for r in rows), comp
    assert "estimated: request characters / 1.9" in assumed
    # A profile in the old format (one total per component, models mixed) is not used.
    profile = tmp_path / "usage-profile.json"
    profile.write_text(json.dumps({"components": {"agent": {
        "calls": 257, "input_tokens": 276166, "output_tokens": 30603, "run_id": "old"}}}))
    cli.main(argv)
    old = capsys.readouterr().out
    assert "old format" in old and all("ASSUMED" in r for r in _out_lines(old, "agent:"))
    def measured_calls(model: str, n: int, out_per_call: int) -> ModelUsage:
        total = ModelUsage()
        for _ in range(n):
            total = total.add(ModelUsage(model=model, vendor="Anthropic", calls=1,
                                         input_tokens=500, output_tokens=out_per_call))
        return total

    # Measured agent and judge figures; calibration has none, so it uses the judge's.
    update_usage_profile({"agent": measured_calls(model, 10, 200),
                          "judge": measured_calls(SETTINGS.models.judge_model, 4, 150)},
                         run_id="r1", path=profile)
    cli.main(argv)
    measured = capsys.readouterr().out
    agent = _out_lines(measured, "agent:")
    assert agent and all("MEASURED: 200/call over 10 calls, run r1" in r for r in agent)
    assert "MEASURED: 150/call over 4 calls, run r1" in _out_lines(measured, "judge (claude)")[0]
    cal = _out_lines(measured, "calibration (claude)")[0]
    assert "MEASURED: the judge's figure" in cal and "150/call over 4 calls" in cal
    # A measured figure for another model id is not used for this one.
    update_usage_profile({"agent": measured_calls("claude-other", 3, 1)}, run_id="r2",
                         path=profile)
    data = json.loads(profile.read_text())
    assert set(data["components"]["agent"]) == {model, "claude-other"}


def _fake_store(root, run_id: str, *, jev: dict[str, int], claude: dict[str, int]) -> None:
    """A batch store shaped like a real one: cached Jev answers and agent requests."""
    import json

    from agentz.decision.claude import PURPOSE_STEPS, SYSTEM_PROMPT

    qids = {"injection_screen": ["t0", "t1"], "media_relevance": ["a0"],
            "name_variant": ["same_person"]}
    batch = root / run_id / "batch"
    (batch / "decisions" / "agent-jev").mkdir(parents=True)
    (batch / "requests").mkdir(parents=True)
    n = 0
    for purpose, count in jev.items():
        for _ in range(count):
            n += 1
            answers = {q: {"question_id": q} for q in qids[purpose]}
            (batch / "decisions" / "agent-jev" / f"{n:04d}.json").write_text(
                json.dumps({"answers": answers, "usage": {}}))
    for purpose, count in claude.items():
        for _ in range(count):
            n += 1
            (batch / "requests" / f"r{n:04d}.json").write_text(json.dumps({
                "namespace": "agent", "step": PURPOSE_STEPS[purpose].value, "case_id": "c",
                "params": {"system": SYSTEM_PROMPT, "messages": []}}))
    for step in ("INTAKE", "DECISION"):  # ordinary agent calls are not classifier calls
        n += 1
        (batch / "requests" / f"r{n:04d}.json").write_text(json.dumps({
            "namespace": "agent", "step": step, "params": {"system": "other"}}))


def test_measured_escalation_reads_the_batch_store(tmp_path):
    from agentz.evals.plan import measured_escalation

    assert measured_escalation(tmp_path / "none") is None
    _fake_store(tmp_path, "run-x", jev={"injection_screen": 10, "media_relevance": 4},
                claude={"injection_screen": 2})
    m = measured_escalation(tmp_path / "run-x")
    assert m is not None and m.run_id == "run-x"
    assert m.jev_calls == {"injection_screen": 10, "media_relevance": 4}
    assert m.claude_calls == {"injection_screen": 2}
    assert m.rate("injection_screen") == 0.2 and m.rate("media_relevance") == 0.0
    assert m.rate("name_variant") is None


def test_plan_prints_an_expected_cascade_figure_but_caps_the_upper_bound(
        tmp_path, capsys, no_vendor, monkeypatch):
    import json
    import re

    monkeypatch.setenv("AGENTZ_DECISION_BACKEND", "jev")
    _fake_store(tmp_path, "run-x", jev={"injection_screen": 10, "media_relevance": 4},
                claude={"injection_screen": 2})
    (tmp_path / "usage-profile.json").write_text(json.dumps(
        {"schema": 2, "components": {"agent": {SETTINGS.models.agent_model: {
            "calls": 5, "input_tokens": 1, "output_tokens": 1000, "run_id": "run-x"}}}}))
    monkeypatch.setenv("AGENTZ_MAX_RUN_COST_USD", "0.0001")
    code = cli.main(["run", "--agent", "pipeline", "--limit", "5", "--paid",
                     "--runs-dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert code == EXIT_HARNESS_ERROR and no_vendor == []
    upper = float(re.search(r"estimated cost: \$([\d.]+) \(UPPER BOUND", out)[1])
    expected = float(re.search(r"expected cost: \$([\d.]+) \(MEASURED", out)[1])
    assert expected < upper
    assert "MEASURED: 2 Claude / 10 Jev injection_screen calls = 20.0% escalated, run run-x" in out
    assert "MEASURED: 0 Claude / 4 Jev media_relevance calls = 0.0% escalated" in out
    assert "EXCEEDS the cap" in out  # the cap check uses the upper bound


def test_plan_without_a_measured_run_has_no_expected_figure(tmp_path, capsys, no_vendor,
                                                             monkeypatch):
    monkeypatch.setenv("AGENTZ_DECISION_BACKEND", "jev")
    cli.main(["run", "--agent", "pipeline", "--limit", "3", "--runs-dir", str(tmp_path)])
    out = capsys.readouterr().out
    assert "expected cost" not in out and "UPPER BOUND" not in out
    assert "no escalation rate was measured" in out


@pytest.fixture(scope="module")
def stub_calibration(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """A calibration report made offline by the heuristic stub (before ``no_vendor``)."""
    import json

    path = tmp_path_factory.mktemp("cal") / "stub.json"
    assert cli.main(["calibrate", "--judge", "heuristic-stub", "--labels", "synthetic",
                     "--out", str(path)]) == 0
    data: dict[str, Any] = json.loads(path.read_text())
    return data


def _calibration_file(tmp_path: Any, base: dict[str, Any], judge: str, name: str,
                      **update: Any) -> Any:
    """``base`` relabelled as ``judge``'s report (its request format), with ``update``."""
    import json

    from agentz.evals.registry import judge_request_format, judge_request_formats

    path = tmp_path / f"cal-{name}.json"
    path.write_text(json.dumps({**base, "judge_name": judge,
                                "request_format_sha256": judge_request_format(judge, SETTINGS),
                                "request_formats": judge_request_formats(judge, SETTINGS),
                                **update}))
    return path


def test_the_plan_states_the_calibration_label_source_and_release_validity(
        tmp_path, capsys, stub_calibration, no_vendor):
    from agentz.evals.labelling import HUMAN_LABEL_PROVENANCE

    base = stub_calibration
    human = _calibration_file(
        tmp_path, base, "claude", "human", label_source="human", labeller="Ada Labeller", human_labels=True,
        label_provenance=HUMAN_LABEL_PROVENANCE, human_labels_sha256="ab" * 32, warning="",
        item_counts={"grounding": 255, "explainability": 120})
    synthetic = _calibration_file(tmp_path, base, "claude", "synthetic")
    old_format = _calibration_file(tmp_path, base, "claude", "old",
                                   request_format_sha256="0" * 64,
                                   request_formats={"grounding": "0" * 64,
                                                    "explainability": "0" * 64})
    capsys.readouterr()

    def plan(*argv: str) -> str:
        assert cli.main([*argv, "--runs-dir", str(tmp_path / "runs")]) == EXIT_HARNESS_ERROR
        out = capsys.readouterr().out
        assert "Dry run: nothing was called" in out
        return out

    heldout = ["heldout", "--agent", "pipeline", "--judge", "claude", "--mode", "batch",
               "--live-sample", "60", "--reason", "Release candidate check on held-out"]
    out = plan(*heldout, "--calibration", str(human))
    assert "label source: human; labeller Ada Labeller" in out
    assert "release-valid: possible" in out and "WOULD BE REFUSED" not in out
    out = plan(*heldout, "--calibration", str(synthetic))
    assert "label source: not recorded" in out or "label source: synthetic" in out
    assert "release-valid: NO" in out and "not calibrated on human labels" in out
    # An older judge request format: the plan warns, as --paid would refuse it.
    out = plan(*heldout, "--calibration", str(old_format))
    assert "calibration: WOULD BE REFUSED with --paid (exit 3)" in out
    assert "release-valid: NO" in out
    # A stand-in agent, a partial run, or no calibration: never release-valid.
    out = plan("run", "--agent", "pipeline-stub", "--judge", "claude", "--limit", "5",
               "--calibration", str(human))
    assert "release-valid: NO" in out and "stand-in" in out and "--limit 5" in out
    out = plan("run", "--agent", "pipeline", "--judge", "claude", "--mode", "batch")
    assert "calibration: none" in out and "no calibration report" in out
    out = plan("run", "--agent", "pipeline", "--judge", "claude", "--mode", "batch",
               "--calibrate-now", "--labels", "synthetic")
    assert "made in this run (--calibrate-now) on synthetic labels" in out
    assert "release-valid: NO" in out
    assert no_vendor == []


def test_the_usage_profile_keeps_a_figure_per_step_and_the_plan_uses_it(tmp_path, capsys,
                                                                       monkeypatch):
    """A paid batch run (fakes) records each agent step's calls and output tokens under its
    model; the next plan prices each step with its own mean. Old-format entries (no steps)
    still read, at the component's pooled mean."""
    import json

    from agentz.evals.plan import step_usage_from_store, update_usage_profile
    from agentz.models import ModelUsage
    from batch_fakes import FakeAnthropic, FakeBatches

    fake = FakeBatches()
    monkeypatch.setattr(anthropic, "Anthropic", lambda **_k: FakeAnthropic(fake))
    monkeypatch.setattr("agentz.llm.batch.time.sleep", lambda _s: None)
    runs = tmp_path / "runs"
    assert cli.main(["run", "--agent", "pipeline", "--mode", "batch", "--limit", "6",
                     "--runs-dir", str(runs), "--run-id", "r1", "--paid"]) in (1, 2)
    profile = json.loads((runs / "usage-profile.json").read_text())
    entry = profile["components"]["agent"][SETTINGS.models.agent_model]
    steps = entry["steps"]
    assert {"INTAKE", "DECISION"} <= set(steps)
    assert sum(s["calls"] for s in steps.values()) == entry["calls"]
    assert sum(s["output_tokens"] for s in steps.values()) == entry["output_tokens"]
    from_store = step_usage_from_store(runs / "r1" / "batch")
    assert {k: v.calls for k, v in from_store.items()} == {k: s["calls"] for k, s in
                                                           steps.items()}
    capsys.readouterr()

    # Give DECISION a distinct measured size: the plan uses it for that step only.
    model = SETTINGS.models.agent_model
    path = tmp_path / "profile.json"
    def calls(n: int, out_per_call: int) -> ModelUsage:
        total = ModelUsage()
        for _ in range(n):
            total = total.add(ModelUsage(model=model, vendor="Anthropic", calls=1,
                                         input_tokens=100, output_tokens=out_per_call))
        return total

    decision, intake = calls(4, 440), calls(6, 40)
    update_usage_profile({"agent": decision.add(intake)}, run_id="p1", path=path,
                         steps={"agent": {"DECISION": decision, "INTAKE": intake}})
    monkeypatch.setattr(anthropic, "Anthropic", lambda **_k: (_ for _ in ()).throw(
        AssertionError("a plan builds no client")))
    argv = ["run", "--agent", "pipeline", "--limit", "5", "--runs-dir", str(tmp_path / "x")]
    monkeypatch.setattr("agentz.evals.cli._profile_path", lambda _a: path)
    assert cli.main(argv) == EXIT_HARNESS_ERROR
    out = capsys.readouterr().out
    decision = _out_lines(out, "agent:DECISION")
    intake = _out_lines(out, "agent:INTAKE")
    assert decision and "MEASURED: 440/call for DECISION over 4 calls, run p1" in decision[0]
    assert intake and "MEASURED: 40/call for INTAKE over 6 calls, run p1" in intake[0]
    others = [r for r in _out_lines(out, "agent:") if "DECISION" not in r and "INTAKE" not in r]
    assert others and all("MEASURED: 200/call over 10 calls, run p1" in r for r in others)
    assert "step (an agent step or classifier purpose" in out
    # The previous format (no "steps") still reads, at the pooled mean.
    data = json.loads(path.read_text())
    del data["components"]["agent"][model]["steps"]
    path.write_text(json.dumps(data))
    assert cli.main(argv) == EXIT_HARNESS_ERROR
    rows = _out_lines(capsys.readouterr().out, "agent:")
    assert rows and all("MEASURED: 200/call over 10 calls, run p1" in r for r in rows)
