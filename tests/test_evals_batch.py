"""Batch mode: record-and-replay BatchLLM, the round driver, the ledger and resume.

Everything runs against ``batch_fakes.FakeBatches``; nothing reaches a vendor.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import anthropic
import pytest
from pydantic import BaseModel

from agentz.config import load_settings
from agentz.contracts import LLMError, LLMRefusal
from agentz.evals import cli
from agentz.evals.metrics import Status, compute_programmatic_metrics
from agentz.evals.runner import CaseRecord
from agentz.evals.scorecard import EXIT_HARNESS_ERROR
from agentz.llm.batch import (
    BatchDriver,
    BatchError,
    BatchLLM,
    BatchPending,
    BatchStore,
    ReplayMismatch,
    SpendRefused,
)
from agentz.models import StepName
from batch_fakes import FakeAnthropic, FakeBatches, errored, reply, succeed

SETTINGS = load_settings()


class Echo(BaseModel):
    value: str


def store(tmp_path: Path) -> BatchStore:
    llm = SETTINGS.pipeline.llm
    return BatchStore(tmp_path / "batch", input_usd_per_mtok=llm.input_usd_per_mtok,
                      output_usd_per_mtok=llm.output_usd_per_mtok)


def driver(st: BatchStore, fake: FakeBatches, cap: float = 20.0) -> BatchDriver:
    return BatchDriver(st, FakeAnthropic(fake), cap_usd=cap, assumed_output_tokens=100,
                       poll_s=1.0, sleep=lambda _s: None, log=lambda _m: None)


def ask_all(llm: BatchLLM, cases: list[str], out: dict[str, Any]) -> None:
    for cid in cases:
        try:
            res = llm.structured(step=StepName.INTAKE, case_id=cid, system="sys",
                                 user=f"case {cid}", payload={}, schema=Echo)
            out[cid] = res.output.value
        except BatchPending:  # a round: queued for the next batch
            continue
        except LLMRefusal:
            out[cid] = "refused"
        except LLMError as exc:
            out[cid] = f"error: {exc}"


def test_replay_answers_only_after_the_batch_and_final_replay_is_exact(tmp_path):
    st, fake = store(tmp_path), FakeBatches()
    llm = BatchLLM(SETTINGS, st, namespace="agent", model="claude-opus-5-5")
    out: dict[str, Any] = {}
    batches = driver(st, fake).run(lambda: ask_all(llm, ["a", "b"], out), label="t")
    assert batches == 1 and len(fake.created) == 1
    assert sorted(fake.submissions.values()) == [1, 1]
    st.begin_round(final=True)
    out.clear()
    ask_all(llm, ["a", "b"], out)
    assert out == {"a": "x", "b": "x"}
    # The final replay may not issue a request that no round recorded.
    with pytest.raises(ReplayMismatch):
        ask_all(llm, ["c"], out)
    events = [e["event"] for e in st.ledger()]
    assert events == ["submitting", "submitted", "ended"]
    assert st.spent_usd > 0


def test_a_changed_request_fails_loudly(tmp_path):
    st, fake = store(tmp_path), FakeBatches()
    llm = BatchLLM(SETTINGS, st, namespace="agent", model="claude-opus-5-5")
    rounds = iter(["first", "second", "third"])

    def nondeterministic() -> None:
        try:
            llm.structured(step=StepName.INTAKE, case_id="a", system="sys",
                           user=f"case a {next(rounds)}", payload={}, schema=Echo)
            llm.structured(step=StepName.INTAKE, case_id="a", system="sys",
                           user="second turn", payload={}, schema=Echo)
        except BatchPending:
            pass

    with pytest.raises(ReplayMismatch, match="not deterministic"):
        driver(st, fake).run(nondeterministic, label="t")


def test_errors_refusals_and_bounded_resubmission(tmp_path):
    def outcome(cid: str, params: dict[str, Any], n: int) -> dict[str, Any]:
        user = params["messages"][0]["content"]
        if user.endswith("invalid"):
            return errored("invalid_request_error")
        if user.endswith("flaky"):  # cancelled, then an API error, then fine
            return ({"type": "canceled"} if n == 1 else errored("api_error") if n == 2
                    else succeed(cid, params, n))
        if user.endswith("expired"):
            return {"type": "expired"}
        if user.endswith("refuse"):
            return {"type": "succeeded", "message": reply(params, refusal=True)}
        return succeed(cid, params, n)

    st, fake = store(tmp_path), FakeBatches(outcome=outcome)
    llm = BatchLLM(SETTINGS, st, namespace="agent", model="claude-opus-5-5")
    cases = ["invalid", "flaky", "expired", "refuse", "ok"]
    out: dict[str, Any] = {}
    driver(st, fake).run(lambda: ask_all(llm, cases, out), label="t")
    st.begin_round(final=True)
    out.clear()
    ask_all(llm, cases, out)
    by_case = {json.loads(p.read_text())["case_id"]: p.stem
               for p in st.requests_dir.glob("*.json")}
    sub = {c: fake.submissions[by_case[c]] for c in cases}
    assert sub == {"invalid": 1, "flaky": 3, "expired": 3, "refuse": 1, "ok": 1}
    assert out["ok"] == "x" and out["flaky"] == "x"
    assert out["refuse"] == "refused"  # recorded as a refusal, no fallback
    assert out["invalid"].startswith("error") and out["expired"].startswith("error")
    ended = [e for e in st.ledger() if e["event"] == "ended"]
    assert ended[0]["outcomes"][by_case["invalid"]] == "errored:invalid_request_error"


def test_spend_is_checked_before_every_submit(tmp_path):
    st, fake = store(tmp_path), FakeBatches()
    llm = BatchLLM(SETTINGS, st, namespace="agent", model="claude-opus-5-5")
    with pytest.raises(SpendRefused, match="per-run cap"):
        driver(st, fake, cap=1e-9).run(lambda: ask_all(llm, ["a"], {}), label="t")
    assert fake.created == []
    assert [e["event"] for e in st.ledger()] == ["refused"]


def test_the_cap_counts_what_the_run_spent_outside_the_store(tmp_path):
    """One cap per run: a batch round after the live latency sample counts its spend."""
    st, fake = store(tmp_path), FakeBatches()
    llm = BatchLLM(SETTINGS, st, namespace="agent", model="claude-opus-5-5")
    d = driver(st, fake, cap=5.0)
    d.run(lambda: ask_all(llm, ["a"], {}), label="t")
    assert d.spent_usd == pytest.approx(st.spent_usd) and st.spent_usd > 0
    d.other_spent_usd = 5.0 - st.spent_usd  # the live sample took the rest of the cap
    assert d.spent_usd == pytest.approx(5.0)
    with pytest.raises(SpendRefused, match=r"live sample \$"):
        d.run(lambda: ask_all(llm, ["a", "b"], {}), label="t2")
    refused = [e for e in st.ledger() if e["event"] == "refused"]
    assert refused and refused[0]["other_spent_usd"] == pytest.approx(5.0 - st.spent_usd)
    assert len(fake.created) == 1


def test_an_unconfirmed_submission_stops_the_run(tmp_path):
    st, fake = store(tmp_path), FakeBatches(fail_create=True)
    llm = BatchLLM(SETTINGS, st, namespace="agent", model="claude-opus-5-5")
    with pytest.raises(RuntimeError):
        driver(st, fake).run(lambda: ask_all(llm, ["a"], {}), label="t")
    fake.fail_create = False
    st2 = store(tmp_path)
    with pytest.raises(BatchError, match="no batch id"):
        driver(st2, fake).run(lambda: None, label="t")
    assert fake.created == []


def test_latency_is_not_evaluable_in_batch_mode_without_a_live_sample():
    from agentz.evals.registry import get_agent
    from agentz.evals.splits import GOLDEN_DIR, load_split

    split = load_split(GOLDEN_DIR)
    spec = get_agent("pipeline-stub", SETTINGS, None)
    cases = split.inputs[:5]
    records = [CaseRecord(case_id=c.case_id, result=spec.factory(split.world).run(c),
                          crashed=False, wall_ms=10) for c in cases]
    pairs = [(split.labels[r.case_id], r) for r in records]

    def latency(**kw: Any) -> dict[str, Any]:
        ms = compute_programmatic_metrics(pairs, SETTINGS, **kw)
        return {m.name: m for m in ms if m.name.startswith("latency")}

    batch = latency(mode="batch")
    assert all(m.status == Status.NOT_EVALUABLE for m in batch.values())
    assert "--live-sample" in batch["latency_p95"].note
    sampled = latency(mode="batch", latency_sample=records[:2])
    assert sampled["latency_p50"].n == 2 and "live sample of 2" in sampled["latency_p50"].note
    assert latency(mode="live")["latency_p50"].status != Status.NOT_EVALUABLE


# ------------------------------------------------------------------- end to end


def run_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake: FakeBatches,
            *extra: str) -> int:
    monkeypatch.setattr(anthropic, "Anthropic", lambda **_k: FakeAnthropic(fake))
    monkeypatch.setattr("agentz.llm.batch.time.sleep", lambda _s: None)
    return cli.main(["run", "--agent", "pipeline", "--mode", "batch", "--paid",
                     "--limit", "8", "--runs-dir", str(tmp_path), "--run-id", "b1", *extra])


def test_batch_run_end_to_end_resumes_without_paying_twice(tmp_path, monkeypatch, capsys):
    fake = FakeBatches(fail_retrieve=True)
    # 1. Stopped while waiting for the first batch: the ledger shows it submitted.
    assert run_cli(tmp_path, monkeypatch, fake) == EXIT_HARNESS_ERROR
    assert len(fake.created) == 1
    run_dir = tmp_path / "b1"
    assert not (run_dir / "results.jsonl").exists()  # only the final replay writes results
    # 2. Rerun: collects that batch instead of resubmitting it, then finishes the rounds.
    fake.fail_retrieve = False
    code = run_cli(tmp_path, monkeypatch, fake)
    assert code in (1, 2), capsys.readouterr().err
    assert max(fake.submissions.values()) == 1  # no request was ever paid for twice
    rounds = len(fake.created)
    assert rounds >= 3  # intake, then classifiers / media tool turns, then the decision
    card = json.loads((run_dir / "scorecard.json").read_text())
    assert card["run"]["mode"] == "batch"
    lat = {m["name"]: m for m in card["metrics"] if m["name"].startswith("latency")}
    assert all(m["status"] == "NOT_EVALUABLE" for m in lat.values())
    lines = (run_dir / "results.jsonl").read_text().splitlines()
    assert len(lines) == card["run"]["cases_run"] >= 8  # stratified: at least --limit
    assert "Mode: batch" in (run_dir / "scorecard.md").read_text()
    # 3. Rerun again: everything is answered from the cache; nothing is submitted.
    assert run_cli(tmp_path, monkeypatch, fake) == code
    assert len(fake.created) == rounds
    again = (run_dir / "results.jsonl").read_text().splitlines()

    def decisions(rows: list[str]) -> list[Any]:
        return [json.loads(r)["result"]["decision"] for r in rows]

    assert decisions(again) == decisions(lines)  # same answers, replayed from the cache


def heuristic_outcome(cid: str, params: dict[str, Any], n: int) -> dict[str, Any]:
    """A fake Claude judge that answers like the heuristic judge, so calibration passes."""
    from agentz.decision.claude import STATE_CLOSE, STATE_OPEN
    from agentz.evals.judge import HEURISTIC_HANDLERS
    from agentz.evals.rubrics import EXPLAINABILITY_QUESTION, GROUNDING_QUESTION, QUESTION_ID

    user = params["messages"][0]["content"]
    if params.get("tools") or STATE_OPEN not in user:
        return succeed(cid, params, n)
    state = json.loads(user.split(STATE_OPEN, 1)[1].rsplit(STATE_CLOSE, 1)[0])
    if not isinstance(state, dict) or ("reason" not in state and "rationale" not in state):
        return succeed(cid, params, n)  # an agent classifier, not a judge question
    purpose = "grounding" if "reason" in state else "explainability"
    question = GROUNDING_QUESTION if purpose == "grounding" else EXPLAINABILITY_QUESTION
    raw = HEURISTIC_HANDLERS[purpose](state, {QUESTION_ID: question})
    answer = {"answers": {QUESTION_ID: raw[QUESTION_ID]}}
    message = reply(params)
    message["content"] = [{"type": "text", "text": json.dumps(answer)}]
    return {"type": "succeeded", "message": message}


def test_judge_and_calibration_go_through_the_same_driver(tmp_path, monkeypatch, capsys):
    fake = FakeBatches(outcome=heuristic_outcome)
    monkeypatch.setattr(anthropic, "Anthropic", lambda **_k: FakeAnthropic(fake))
    monkeypatch.setattr("agentz.llm.batch.time.sleep", lambda _s: None)
    code = cli.main(["run", "--agent", "pipeline-stub", "--judge", "claude", "--labels", "synthetic",
                     "--calibrate-now",
                     "--mode", "batch", "--paid", "--limit", "8", "--runs-dir", str(tmp_path),
                     "--run-id", "j1"])
    assert code in (1, 2), capsys.readouterr().err
    # One round for the calibration set, one for the judged items: every item is
    # independent, so each phase needs exactly one batch.
    assert len(fake.created) == 2
    assert max(fake.submissions.values()) == 1
    card = json.loads((tmp_path / "j1" / "scorecard.json").read_text())
    assert card["judge"]["items_asked"] > 0
    assert card["run"]["mode"] == "live"  # the agent under test made no model calls


def test_bakeoff_in_batch_mode_uses_one_round(tmp_path, monkeypatch, capsys):
    fake = FakeBatches()
    monkeypatch.setattr(anthropic, "Anthropic", lambda **_k: FakeAnthropic(fake))
    monkeypatch.setattr("agentz.llm.batch.time.sleep", lambda _s: None)
    code = cli.main(["bakeoff", "--judges", "heuristic-stub,claude", "--mode", "batch",
                     "--paid", "--runs-dir", str(tmp_path)])
    assert code == 0, capsys.readouterr().err
    assert len(fake.created) == 1 and max(fake.submissions.values()) == 1
    assert "claude" in capsys.readouterr().out
