"""Reporting fixes of 2026-12-19: calibration in the scorecard and its reuse, the exact
live sample, usage per model and vendor, and ``agentz eval report`` (fakes only)."""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path
from typing import Any

import anthropic
import httpx
import pytest

from agentz.decision import DecisionResult, StubDecisionModel
from agentz.decision.jev import JevDecisionModel
from agentz.evals import cli
from agentz.evals.calibration import JudgeIdentity, calibration_gate_reason
from agentz.evals.judge import heuristic_judge
from agentz.evals.plan import update_usage_profile
from agentz.evals.runner import AgentSpec, run_split, spread_sample
from agentz.evals.scorecard import EXIT_HARNESS_ERROR, evaluate, scorecard_markdown
from agentz.evals.splits import RUNS_ROOT
from agentz.llm.stub import StubLLM
from agentz.models import MIXED_MODELS, UNATTRIBUTED, ModelUsage
from agentz.sources.world import World
from batch_fakes import FakeAnthropic, FakeBatches
from fixtures.harness import golden, heuristic_calibration, settings
from test_evals_batch import heuristic_outcome

CLAUDE = "claude-opus-5-5"
JEV = "jev-1.16.0"


@pytest.fixture(autouse=True)
def _offline(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for var in ("TYPESAFE_API_KEY", "ANTHROPIC_API_KEY", "AGENTZ_CONFIG"):
        monkeypatch.delenv(var, raising=False)


def card_json(run_dir: Path) -> dict[str, Any]:
    return json.loads((run_dir / "scorecard.json").read_text())


# ------------------------------------------------------------- 1. calibration


def test_calibration_is_in_the_scorecard_and_can_be_reused(tmp_path, monkeypatch):
    base = ["run", "--agent", "reference", "--limit", "30", "--judge", "heuristic-stub",
            "--labels", "synthetic", "--runs-dir", str(tmp_path)]
    cli.main([*base, "--calibrate-now", "--run-id", "a"])
    report = tmp_path / "a" / "calibration.json"
    assert json.loads(report.read_text())["run_id"] == "a"
    cal = card_json(tmp_path / "a")["judge"]["calibration"]
    assert cal["source"] == "calibrated in this run" and cal["made_by_run"] == "a"
    assert cal["backends"] == ["stub"] and cal["models"] == ["stub"]
    assert cal["label_provenance"] == "synthetic-construction-v1" and not cal["human_labels"]
    assert cal["min_kappa_lower"] == settings().evals.judge_min_kappa_lower
    for task in ("grounding", "explainability"):
        p = cal["purposes"][task]
        assert p["n"] > 0 and p["agreement"] is not None and p["kappa_interval"]
        assert p["confusion"] and p["unsure_rate"] is not None
        assert p["adversarial_accuracy"] is not None and cal["kappa_met"][task] is True
    md = (tmp_path / "a" / "scorecard.md").read_text()
    assert "| grounding | " in md and "| explainability | " in md
    assert "grounding confusion (expected -> judge answer)" in md
    assert "calibrated in this run (a)" in md

    # Reuse: no calibration is run, and the scorecard says where the report came from.
    def no_calibration(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a reused calibration must not be run again")

    monkeypatch.setattr(cli, "_calibrate_judge", no_calibration)
    cli.main([*base, "--calibration", str(report), "--run-id", "b"])
    card = card_json(tmp_path / "b")
    cal = card["judge"]["calibration"]
    assert cal["source"] == "reused" and cal["made_by_run"] == "a"
    assert cal["reused_from"] == str(report) and card["judge"]["usable"] is True
    assert "calibration" not in card["usage"]["components"]
    assert any("reused" in n for n in card["usage"]["notes"])
    assert f"reused from {report} (calibrated by run a)" in (
        tmp_path / "b" / "scorecard.md").read_text()
    assert json.loads((tmp_path / "b" / "calibration.json").read_text())["run_id"] == "a"


def test_reuse_is_refused_for_a_different_judge_model(tmp_path):
    report = heuristic_calibration().model_copy(update={"models": ["stub-v2"], "run_id": "x"})
    path = tmp_path / "other.json"
    path.write_text(report.model_dump_json())
    cli.main(["run", "--agent", "reference", "--limit", "30", "--judge", "heuristic-stub",
              "--calibration", str(path), "--runs-dir", str(tmp_path), "--run-id", "r"])
    card = card_json(tmp_path / "r")
    assert card["judge"]["usable"] is False and "model id" in card["judge"]["gate_reason"]
    judged = {m["name"]: m["status"] for m in card["metrics"]}
    assert judged["grounding_judged"] == judged["explainability"] == "NOT_EVALUABLE"
    # Same at the unit level, for a backend that differs.
    claude = JudgeIdentity(name="heuristic-stub", backends=["claude"], models=["stub"])
    reason = calibration_gate_reason(heuristic_calibration(), heuristic_judge(), identity=claude)
    assert reason and "backend" in reason


# ------------------------------------------------------------- 2. live sample


def test_live_sample_runs_exactly_n_cases_spread_over_segments():
    split = golden()
    segments = {split.labels[c.case_id].segment for c in split.inputs}
    s = len(segments)
    for n in (5, s, s + 7):
        picked = spread_sample(split, n, 7)
        assert len(picked) == n
        assert len({split.labels[c.case_id].segment for c in picked}) == min(n, s)
        assert [c.case_id for c in picked] == [c.case_id for c in spread_sample(split, n, 7)]
    args = argparse.Namespace(command="run", agent="pipeline", judge=None, mode="batch",
                              live_sample=5)
    cases = cli._live_cases(args, split, settings())
    assert len(cases) == 5
    spec = AgentSpec("x", lambda world: _ClaudeLikeAgent(), False)
    out = run_split(spec, split, settings(), runs_root=None, cases=cases, limit=5)
    assert out.manifest.cases_run == 5 and [r.case_id for r in out.records] == [
        c.case_id for c in cases]


class _ClaudeLikeAgent:
    def run(self, case: Any) -> Any:
        raise RuntimeError("not needed: only the case count is checked")


# ------------------------------------------------------------- 3. usage per model


class _ClaudeLike(StubLLM):
    model_name = CLAUDE

    def _usage(self) -> ModelUsage:
        return ModelUsage(model=CLAUDE, vendor="Anthropic", input_tokens=1000, output_tokens=100,
                          cost_usd=0.002, calls=1)


class _JevLike:
    name = "jev"

    def __init__(self) -> None:
        from agentz.pipeline import STUB_HANDLERS

        self._inner = StubDecisionModel(dict(STUB_HANDLERS))

    def ask(self, **kw: Any) -> DecisionResult:
        res = self._inner.ask(**kw)
        return res.model_copy(update={"usage": ModelUsage(
            model=JEV, vendor="TypeSafe Jev", input_tokens=500, output_tokens=7,
            cost_usd=0.00002, calls=1)})


def test_usage_is_kept_per_model_and_vendor_in_a_claude_plus_jev_run(tmp_path):
    from agentz.pipeline import build_agent
    from agentz.pipeline.clock import VirtualClock

    def factory(world: World) -> Any:
        clock = VirtualClock()
        return build_agent(settings(), world, llm=_ClaudeLike(), decision=_JevLike(),
                           clock=clock.now, sleep=clock.sleep)

    out = run_split(AgentSpec("mixed", factory, False), golden(), settings(), runs_root=None,
                    limit=20)
    usage = out.manifest.usage
    assert usage.model == MIXED_MODELS  # never one model's name over another's tokens
    lines = usage.by_model
    assert set(lines) == {CLAUDE, JEV}
    assert lines[CLAUDE].vendor == "Anthropic" and lines[JEV].vendor == "TypeSafe Jev"
    assert lines[CLAUDE].calls > 0 and lines[JEV].calls > 0
    assert lines[CLAUDE].input_tokens == 1000 * lines[CLAUDE].calls
    assert lines[JEV].input_tokens == 500 * lines[JEV].calls
    assert sum(x.calls for x in lines.values()) == usage.calls
    assert sum(x.cost_usd for x in lines.values()) == pytest.approx(usage.cost_usd)

    card = evaluate(out, golden(), settings(), judge=None, calibration=None)
    assert card.usage is not None and set(card.usage.total.by_model) == {CLAUDE, JEV}
    cost = next(m for m in card.metrics if m.name == "cost_per_case")
    assert cost.estimate == pytest.approx(usage.cost_usd / 20)
    assert CLAUDE in cost.note and JEV in cost.note and "judge" in cost.note
    md = scorecard_markdown(card)
    assert f"| agent | {CLAUDE} | Anthropic | {lines[CLAUDE].calls} |" in md
    assert f"| agent | {JEV} | TypeSafe Jev | {lines[JEV].calls} |" in md

    profile = tmp_path / "usage-profile.json"
    update_usage_profile({"agent": usage}, run_id="m", path=profile)
    agent = json.loads(profile.read_text())["components"]["agent"]
    assert agent[CLAUDE]["calls"] == lines[CLAUDE].calls
    assert agent[JEV]["output_tokens"] == lines[JEV].output_tokens


def test_an_old_multi_model_total_is_never_attributed_to_one_model(tmp_path):
    old = ModelUsage(model=JEV, input_tokens=276166, output_tokens=30603, calls=257)
    assert list(old.lines()) == [UNATTRIBUTED]
    profile = tmp_path / "p.json"
    update_usage_profile({"agent": old}, run_id="old", path=profile)
    assert json.loads(profile.read_text())["components"] == {}


# ------------------------------------------------------------- report


@pytest.fixture(scope="module")
def finished_run(tmp_path_factory) -> tuple[Path, int]:
    """A finished batch run with a Claude judge calibrated in the run (fake batches)."""
    root = tmp_path_factory.mktemp("runs")
    fake = FakeBatches(outcome=heuristic_outcome)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(anthropic, "Anthropic", lambda **_k: FakeAnthropic(fake))
        mp.setattr("agentz.llm.batch.time.sleep", lambda _s: None)
        code = cli.main(["run", "--agent", "pipeline-stub", "--judge", "claude",
                         "--labels", "synthetic", "--calibrate-now", "--mode", "batch",
                         "--paid", "--limit", "8",
                         "--runs-dir", str(root), "--run-id", "j1"])
    assert code in (1, 2)
    return root / "j1", code


@pytest.fixture
def batch_run(finished_run, tmp_path) -> tuple[Path, int]:
    """A private copy of the finished run, so a test may damage it."""
    run_dir, code = finished_run
    copy = tmp_path / "copy" / run_dir.name
    shutil.copytree(run_dir, copy)
    return copy, code


@pytest.fixture
def no_clients(monkeypatch) -> None:
    def refuse(name: str) -> Any:
        def _refuse(*_a: Any, **_k: Any) -> Any:
            raise AssertionError(f"report built {name}")
        return _refuse

    monkeypatch.setattr(anthropic, "Anthropic", refuse("anthropic.Anthropic"))
    monkeypatch.setattr(JevDecisionModel, "__init__", refuse("JevDecisionModel"))
    monkeypatch.setattr(httpx, "Client", refuse("httpx.Client"))


def snapshot(directory: Path) -> dict[str, bytes]:
    return {str(p.relative_to(directory)): p.read_bytes()
            for p in sorted(directory.rglob("*")) if p.is_file()}


def test_report_rebuilds_offline_and_builds_no_client(batch_run, tmp_path, no_clients, capsys):
    run_dir, code = batch_run
    before = snapshot(run_dir)
    original = card_json(run_dir)
    out = tmp_path / "rebuilt"
    assert cli.main(["report", "--run-dir", str(run_dir), "--out", str(out)]) == code
    assert snapshot(run_dir) == before  # the run directory is only read
    card = card_json(out)
    strip = ("note",)

    def metrics(c: dict[str, Any]) -> list[dict[str, Any]]:
        return [{k: v for k, v in m.items() if k not in strip} for m in c["metrics"]]

    assert metrics(card) == metrics(original) and card["gate"] == original["gate"]
    assert card["judge"]["items_asked"] == original["judge"]["items_asked"]
    cal = card["judge"]["calibration"]
    assert cal == original["judge"]["calibration"]
    assert cal["source"] == "calibrated in this run" and cal["made_by_run"] == "j1"
    assert (out / "calibration.json").is_file()
    assert "no model was called" in " ".join(card["notes"])


def test_report_exits_3_on_a_missing_answer_and_writes_nothing(batch_run, tmp_path, no_clients,
                                                                capsys):
    run_dir, _ = batch_run
    judge_requests = [p for p in (run_dir / "batch" / "requests").glob("*.json")
                      if json.loads(p.read_text())["case_id"].startswith("G-")]
    victim = run_dir / "batch" / "results" / judge_requests[0].name
    victim.unlink()
    out = tmp_path / "rebuilt"
    assert cli.main(["report", "--run-dir", str(run_dir), "--out", str(out)]) == (
        EXIT_HARNESS_ERROR)
    err = capsys.readouterr().err
    assert "not on disk" in err and "no model was called" in err
    assert not (out / "scorecard.json").exists()


def test_report_needs_out_for_a_run_under_runs(capsys):
    assert cli.main(["report", "--run-dir", str(RUNS_ROOT / "any-run")]) == EXIT_HARNESS_ERROR
    assert "--out" in capsys.readouterr().err
    assert cli.main(["report", "--run-dir", str(RUNS_ROOT / "any-run"), "--out",
                     str(RUNS_ROOT / "any-run" / "x")]) == EXIT_HARNESS_ERROR


def relabelled_split(tmp_path: Path, *, cases_too: bool = False, chain: bool = True,
                     forged_hash: bool = False) -> Path:
    """A copy of the golden split whose labels (and, with ``cases_too``, cases) changed,
    with a manifest that records the one it replaces."""
    import hashlib

    from agentz.datasets.generate import manifest_bytes
    from agentz.evals.splits import GOLDEN_DIR

    split = tmp_path / "split"
    shutil.copytree(GOLDEN_DIR, split)
    old_bytes = (split / "MANIFEST.json").read_bytes()
    old = json.loads(old_bytes)
    lines = (split / "labels.jsonl").read_text().splitlines()
    first = json.loads(lines[0])
    first["notes"]["relabelled"] = "yes"
    lines[0] = json.dumps(first)
    (split / "labels.jsonl").write_text("\n".join(lines) + "\n")
    files = dict(old["files"])
    files["labels.jsonl"] = hashlib.sha256((split / "labels.jsonl").read_bytes()).hexdigest()
    if cases_too:
        rows = (split / "cases.jsonl").read_text().splitlines()
        case0 = json.loads(rows[0])
        case0["application_text"] += " "
        rows[0] = json.dumps(case0)
        (split / "cases.jsonl").write_text("\n".join(rows) + "\n")
        files["cases.jsonl"] = hashlib.sha256((split / "cases.jsonl").read_bytes()).hexdigest()
    new = {k: v for k, v in old.items() if k != "supersedes"}
    new.update(files=files, generator_version="9.9.9")
    if chain:
        sha = hashlib.sha256(old_bytes).hexdigest()
        new["supersedes"] = {"manifest_sha256": "0" * 64 if forged_hash else sha,
                             "manifest": old}
    (split / "MANIFEST.json").write_bytes(manifest_bytes(new))
    return split


def test_report_rescores_with_new_labels_when_only_the_labels_changed(batch_run, tmp_path,
                                                                     no_clients, capsys):
    run_dir, code = batch_run
    original = card_json(run_dir)
    split = relabelled_split(tmp_path)
    out = tmp_path / "rebuilt"
    assert cli.main(["report", "--run-dir", str(run_dir), "--out", str(out),
                     "--split-dir", str(split)]) == code, capsys.readouterr().err
    card = card_json(out)
    note = next(n for n in card["notes"] if n.startswith("Labels changed since the run"))
    current = json.loads((split / "MANIFEST.json").read_text())
    old = current["supersedes"]["manifest"]
    assert "cases.jsonl" in note and "world.json" in note and "9.9.9" in note
    assert old["files"]["labels.jsonl"][:16] in note
    assert current["files"]["labels.jsonl"][:16] in note
    assert card["judge"]["items_asked"] == original["judge"]["items_asked"]  # answers apply


@pytest.mark.parametrize(("kwargs", "why"), [
    ({"cases_too": True}, "cases.jsonl changed"),
    ({"chain": False}, "not in the current manifest's supersedes chain"),
    ({"forged_hash": True}, "does not match its recorded sha256"),
])
def test_report_refuses_a_dataset_whose_cases_or_world_changed(batch_run, tmp_path, no_clients,
                                                               capsys, kwargs, why):
    run_dir, _ = batch_run
    split = relabelled_split(tmp_path, **kwargs)
    out = tmp_path / "rebuilt"
    assert cli.main(["report", "--run-dir", str(run_dir), "--out", str(out),
                     "--split-dir", str(split)]) == EXIT_HARNESS_ERROR
    assert why in capsys.readouterr().err
    assert not (out / "scorecard.json").exists()
