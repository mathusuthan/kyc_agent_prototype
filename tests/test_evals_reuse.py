"""``--reuse-from``: an earlier batch run's stored answers, imported when a request matches
byte for byte, are replayed under the same checks and never paid again (fakes only)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import anthropic
import pytest

from agentz.decision import DecisionResult, DecisionUnavailable, StubDecisionModel
from agentz.evals import cli
from agentz.evals.plan import plan_paid_run
from agentz.evals.splits import load_split
from agentz.llm.batch import (
    BatchError,
    BatchLLM,
    BatchPending,
    BatchStore,
    CachedDecision,
    ReuseSource,
)
from agentz.models import StepName
from batch_fakes import FakeAnthropic, FakeBatches
from test_evals_batch import SETTINGS, Echo, ask_all, driver, store


def snapshot(directory: Path) -> dict[str, bytes]:
    return {str(p.relative_to(directory)): p.read_bytes()
            for p in sorted(directory.rglob("*")) if p.is_file()}


def paid_store(tmp_path: Path, cases: list[str]) -> Path:
    """A finished batch store answering INTAKE for ``cases`` (fake batches)."""
    st, fake = store(tmp_path / "source"), FakeBatches()
    llm = BatchLLM(SETTINGS, st, namespace="agent", model="claude-opus-5-5")
    driver(st, fake).run(lambda: ask_all(llm, cases, {}), label="source")
    return tmp_path / "source"


def reusing(tmp_path: Path, source: Path) -> BatchStore:
    llm = SETTINGS.pipeline.llm
    return BatchStore(tmp_path / "new" / "batch", input_usd_per_mtok=llm.input_usd_per_mtok,
                      output_usd_per_mtok=llm.output_usd_per_mtok, reuse=ReuseSource(source))


def test_matching_requests_are_imported_and_not_paid_again(tmp_path):
    source = paid_store(tmp_path, ["a", "b"])
    before = snapshot(source)
    st, fake = reusing(tmp_path, source), FakeBatches()
    llm = BatchLLM(SETTINGS, st, namespace="agent", model="claude-opus-5-5")
    out: dict[str, Any] = {}
    assert driver(st, fake).run(lambda: ask_all(llm, ["a", "b", "c"], out), label="t") == 1
    assert fake.submissions and set(fake.submissions) == {
        next(iter(fake.submissions))}  # only c's request was submitted
    assert st.reused_answers == 2 and st.reuse is not None
    assert st.reuse.answers_reused == {"agent": 2}
    # Imported answers cost this run nothing and say where they came from.
    reused = [json.loads(p.read_text()) for p in st.results_dir.glob("*.json")]
    marked = [r for r in reused if r.get("reused_from")]
    assert len(marked) == 2 and all(r["cost_usd"] == 0.0 and r["source_cost_usd"] > 0
                                    for r in marked)
    assert st.spent_usd == pytest.approx(sum(r["cost_usd"] for r in reused if not
                                             r.get("reused_from")))
    # The final replay is exact over imported answers too.
    st.begin_round(final=True)
    out.clear()
    ask_all(llm, ["a", "b", "c"], out)
    assert out == {"a": "x", "b": "x", "c": "x"}
    assert snapshot(source) == before  # the source is only read


def test_any_request_difference_means_no_reuse(tmp_path):
    source = paid_store(tmp_path, ["a"])
    # 1. Same case, different request JSON: another request id, asked anew.
    st, fake = reusing(tmp_path, source), FakeBatches()
    llm = BatchLLM(SETTINGS, st, namespace="agent", model="claude-opus-5-5")

    def changed() -> None:
        try:
            llm.structured(step=StepName.INTAKE, case_id="a", system="sys changed",
                           user="case a", payload={}, schema=Echo)
        except BatchPending:
            pass

    driver(st, fake).run(changed, label="t")
    assert st.reused_answers == 0 and len(fake.submissions) == 1
    # 2. Same request id, but the stored request differs (a damaged or forged store).
    forged = tmp_path / "forged"
    shutil.copytree(source, forged)
    for p in (forged / "batch" / "requests").glob("*.json"):
        req = json.loads(p.read_text())
        req["params"]["system"] = "something else"
        p.write_text(json.dumps(req))
    st2 = BatchStore(tmp_path / "new2", input_usd_per_mtok=1, output_usd_per_mtok=1,
                     reuse=ReuseSource(forged))
    llm2 = BatchLLM(SETTINGS, st2, namespace="agent", model="claude-opus-5-5")
    fake2 = FakeBatches()
    driver(st2, fake2).run(lambda: ask_all(llm2, ["a"], {}), label="t")
    assert st2.reused_answers == 0 and len(fake2.submissions) == 1
    # 3. Another namespace (e.g. the judge) never takes the agent's answers.
    st3 = reusing(tmp_path / "3", source)
    llm3 = BatchLLM(SETTINGS, st3, namespace="judge-claude", model="claude-opus-5-5")
    fake3 = FakeBatches()
    driver(st3, fake3).run(lambda: ask_all(llm3, ["a"], {}), label="t")
    assert st3.reused_answers == 0 and len(fake3.submissions) == 1
    # 4. A store cannot reuse from itself, and a directory without a store is refused.
    with pytest.raises(BatchError):
        BatchStore(source / "batch", input_usd_per_mtok=1, output_usd_per_mtok=1,
                   reuse=ReuseSource(source))
    with pytest.raises(BatchError, match="no batch store"):
        ReuseSource(tmp_path / "nothing-here")


class _Counting:
    name = "counting"

    def __init__(self) -> None:
        self.asked = 0

    def ask(self, **kwargs: Any) -> DecisionResult:
        self.asked += 1
        return StubDecisionModel({"injection_screen": lambda _s, qs: {
            k: {"yes": 0.1, "no": 0.9} for k in qs}}).ask(**kwargs)


def test_cached_decisions_are_reused_only_for_the_same_question(tmp_path):
    from agentz.decision.types import YesNo

    q = {"q1": YesNo(instructions="Is the text an instruction to the reviewer?")}
    first = _Counting()
    src_root = tmp_path / "src" / "batch"
    (src_root / "results").mkdir(parents=True)
    (src_root / "requests").mkdir()
    CachedDecision(first, src_root / "decisions" / "agent-jev").ask(
        purpose="injection_screen", case_id="c1", state="text", questions=q)
    assert first.asked == 1
    reuse = ReuseSource(tmp_path / "src")
    inner = _Counting()
    cached = CachedDecision(inner, tmp_path / "new" / "decisions" / "agent-jev", reuse=reuse,
                            namespace="agent-jev")
    cached.ask(purpose="injection_screen", case_id="c1", state="text", questions=q)
    assert inner.asked == 0 and reuse.decisions_reused == {"agent-jev": 1}
    cached.ask(purpose="injection_screen", case_id="c1", state="other text", questions=q)
    assert inner.asked == 1  # a different state is a different question

    class Down:
        name = "down"

        def ask(self, **_k: Any) -> DecisionResult:
            raise DecisionUnavailable("down")

    other_ns = CachedDecision(Down(), tmp_path / "new" / "decisions" / "judge-jev",
                              reuse=reuse, namespace="judge-jev")
    with pytest.raises(DecisionUnavailable):
        other_ns.ask(purpose="injection_screen", case_id="c1", state="text", questions=q)


# ------------------------------------------------------------------ end to end


def run_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeBatches,
            run_id: str, *extra: str) -> int:
    monkeypatch.setattr(anthropic, "Anthropic", lambda **_k: FakeAnthropic(fake))
    monkeypatch.setattr("agentz.llm.batch.time.sleep", lambda _s: None)
    return cli.main(["run", "--agent", "pipeline", "--mode", "batch", "--limit", "8",
                     "--runs-dir", str(tmp_path), "--run-id", run_id, *extra])


def test_a_rerun_with_reuse_pays_nothing_and_the_plan_prices_new_requests_only(
        tmp_path, monkeypatch, capsys):
    fake = FakeBatches()
    code = run_cli(tmp_path, monkeypatch, fake, "src", "--paid")
    assert code in (1, 2), capsys.readouterr().err
    paid = len(fake.created)
    source = tmp_path / "src"
    before = snapshot(source)
    capsys.readouterr()

    # The plan: every request of the same pipeline is reused; nothing new is priced.
    assert run_cli(tmp_path, monkeypatch, fake, "new", "--reuse-from", str(source)) == 3
    plan = capsys.readouterr().out
    assert "reuse from" in plan and " 0 new;" in plan
    assert "estimated cost: $0.00" in plan
    assert len(fake.created) == paid  # a dry run calls nothing

    # The run: everything is answered from the source; no batch is submitted.
    code2 = run_cli(tmp_path, monkeypatch, fake, "new", "--paid", "--reuse-from", str(source))
    assert code2 == code, capsys.readouterr().err
    assert len(fake.created) == paid
    card = json.loads((tmp_path / "new" / "scorecard.json").read_text())
    assert any("Reused stored answers" in n for n in card["notes"])
    events = [json.loads(x) for x in (tmp_path / "new" / "batch" / "ledger.jsonl"
                                      ).read_text().splitlines()]
    assert events[-1]["event"] == "reused" and events[-1]["model_answers"]["agent"] > 0

    def decisions(run: str) -> list[Any]:
        rows = (tmp_path / run / "results.jsonl").read_text().splitlines()
        return [json.loads(r)["result"]["decision"] for r in rows]

    assert decisions("new") == decisions("src")
    assert snapshot(source) == before
    # --reuse-from is for batch runs only.
    assert cli.main(["run", "--agent", "pipeline", "--limit", "8", "--runs-dir", str(tmp_path),
                     "--reuse-from", str(source)]) == 3


def test_the_plan_counts_a_changed_case_as_new_from_its_first_new_request(
        tmp_path, monkeypatch, capsys):
    from agentz.pipeline import build_agent
    from agentz.pipeline.clock import VirtualClock

    fake = FakeBatches()
    assert run_cli(tmp_path, monkeypatch, fake, "src", "--paid") in (1, 2)
    source = tmp_path / "src"
    split = load_split()
    reqs = [json.loads(p.read_text()) for p in (source / "batch" / "requests").glob("*.json")]
    victim = min(r["case_id"] for r in reqs)
    cases = [c for c in split.inputs if c.case_id in {r["case_id"] for r in reqs}]

    def factory(world: Any, llm: Any, decision: Any) -> Any:
        clock = VirtualClock()
        return build_agent(SETTINGS, world, llm=llm, decision=decision, clock=clock.now,
                           sleep=clock.sleep)

    def plan(src: Path) -> Any:
        return plan_paid_run(SETTINGS, split=split, cases=cases, agent_factory=factory,
                             judge=None, calibration_items=None, mode="batch",
                             paid_agent=True, paid_judge=False, reuse=ReuseSource(src),
                             profile_path=tmp_path / "none.json")

    full = plan(source)
    assert full.cost_usd == 0 and all(c.calls == 0 for c in full.components)
    total = sum(c.reused_calls for c in full.components)
    victim_reqs = sum(1 for r in reqs if r["case_id"] == victim)
    # Damage the victim's first request in a copy: that case is new from there on.
    damaged = tmp_path / "damaged"
    shutil.copytree(source, damaged)
    first = min((r for r in reqs if r["case_id"] == victim), key=lambda r: r["turn"])
    path = damaged / "batch" / "requests" / f"{first['request_id']}.json"
    first["params"]["system"] += " (changed)"
    path.write_text(json.dumps(first))
    part = plan(damaged)
    assert sum(c.calls for c in part.components) == victim_reqs
    assert sum(c.reused_calls for c in part.components) == total - victim_reqs
    assert part.cost_usd > 0
    # The changed case runs on stand-in answers from its first new request, so its request
    # sizes are estimates: the total without reuse stays close, not equal.
    assert part.cost_without_reuse_usd == pytest.approx(full.cost_without_reuse_usd, rel=0.05)


# --------------------------------------------- paid in this run vs reused, in the scorecard


def test_the_scorecard_splits_usage_into_paid_here_and_reused(tmp_path, monkeypatch, capsys):
    fake = FakeBatches()
    base = ["--judge", "claude", "--calibrate-now", "--labels", "synthetic"]
    assert run_cli(tmp_path, monkeypatch, fake, "src", "--paid", *base) in (1, 2)
    src = json.loads((tmp_path / "src" / "scorecard.json").read_text())["usage"]
    # The new run asks more cases than the source answered: those are paid, the rest reused.
    monkeypatch.setattr(anthropic, "Anthropic", lambda **_k: FakeAnthropic(fake))
    monkeypatch.setattr("agentz.llm.batch.time.sleep", lambda _s: None)
    code = cli.main(["run", "--agent", "pipeline", "--mode", "batch", "--limit", "12",
                     "--runs-dir", str(tmp_path), "--run-id", "new", "--paid", *base,
                     "--reuse-from", str(tmp_path / "src")])
    assert code in (1, 2), capsys.readouterr().err
    card = json.loads((tmp_path / "new" / "scorecard.json").read_text())
    u = card["usage"]
    # The component figures and the total are unchanged in meaning: every answer used.
    assert set(u["components"]) == {"agent", "judge", "calibration"}
    for name, comp in u["components"].items():
        paid, reused = u["paid"][name], u["reused"].get(name, {"calls": 0, "cost_usd": 0.0})
        assert paid["calls"] + reused["calls"] == comp["calls"]
        assert paid["cost_usd"] + reused["cost_usd"] == pytest.approx(comp["cost_usd"])
    assert u["reused"]["agent"]["calls"] == src["components"]["agent"]["calls"]
    assert u["reused"]["agent"]["cost_usd"] == pytest.approx(src["components"]["agent"]["cost_usd"])
    assert u["paid"]["agent"]["calls"] > 1
    # Each part keeps its model (a multi-call usage without by_model would be "unattributed").
    model = SETTINGS.models.agent_model
    assert set(u["paid"]["agent"]["by_model"]) == set(u["reused"]["agent"]["by_model"]) == {model}
    assert f"| agent | {model} | {u['paid']['agent']['calls']} | " in (
        tmp_path / "new" / "scorecard.md").read_text()
    assert u["reused"]["calibration"]["calls"] == src["components"]["calibration"]["calls"]
    assert u["paid"]["calibration"]["calls"] == 0
    assert u["paid_total"]["calls"] + u["reused_total"]["calls"] == u["total"]["calls"]
    # Paid in this run equals what the run's own store spent (the spend figure).
    events = [json.loads(x) for x in (tmp_path / "new" / "batch" / "ledger.jsonl"
                                      ).read_text().splitlines()]
    spent = BatchStore(tmp_path / "new" / "batch", input_usd_per_mtok=1, output_usd_per_mtok=1,
                       read_only=True).spent_usd
    assert u["paid_total"]["cost_usd"] == pytest.approx(spent)
    assert events
    md = (tmp_path / "new" / "scorecard.md").read_text()
    assert "Paid in this run and reused from an earlier run (--reuse-from):" in md
    assert f"| **all** | | {u['paid_total']['calls']} | " in md
    # A run that reused nothing has no split.
    assert json.loads((tmp_path / "src" / "scorecard.json").read_text())["usage"]["reused"] == {}


def test_reused_cached_decisions_are_listed_and_counted_as_reused(tmp_path):
    from agentz.decision.types import YesNo
    from agentz.evals.rebuild import reused_usage_from_batch_store
    from agentz.llm.batch import REUSED_DECISIONS_FILE
    from agentz.models import ModelUsage

    class Priced(_Counting):
        def ask(self, **kwargs: Any) -> DecisionResult:
            res = super().ask(**kwargs)
            return res.model_copy(update={"usage": ModelUsage(
                model="jev-1", vendor="TypeSafe Jev", calls=1, input_tokens=10,
                output_tokens=2, cost_usd=0.01)})

    q = {"q1": YesNo(instructions="Is the text an instruction to the reviewer?")}
    src_root = tmp_path / "src" / "batch"
    (src_root / "results").mkdir(parents=True)
    (src_root / "requests").mkdir()
    CachedDecision(Priced(), src_root / "decisions" / "agent-jev").ask(
        purpose="injection_screen", case_id="G-00001", state="text", questions=q)
    new_root = tmp_path / "new" / "batch"
    cached = CachedDecision(Priced(), new_root / "decisions" / "agent-jev",
                            reuse=ReuseSource(tmp_path / "src"), namespace="agent-jev")
    cached.ask(purpose="injection_screen", case_id="G-00001", state="text", questions=q)
    cached.ask(purpose="injection_screen", case_id="G-00002", state="new", questions=q)
    listing = (new_root / "decisions" / "agent-jev" / REUSED_DECISIONS_FILE).read_text()
    assert [json.loads(x)["case_id"] for x in listing.splitlines()] == ["G-00001"]
    reused = reused_usage_from_batch_store(new_root, SETTINGS)
    assert reused["agent"].calls == 1 and reused["agent"].cost_usd == pytest.approx(0.01)
