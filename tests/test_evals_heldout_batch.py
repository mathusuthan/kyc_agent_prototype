"""``agentz eval heldout`` in batch mode: the access ledger, aggregate-only output, the plan.

Runs against a small held-out-like split (a stratified subset of the real held-out cases,
written to tmp_path with its own manifest) and ``batch_fakes``; nothing reaches a vendor
and nothing is written under runs/.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

import anthropic
import pytest
from anthropic.types import Message

from agentz.config import load_settings
from agentz.datasets import load_eval_cases
from agentz.datasets.generate import write_split
from agentz.evals import access, cli
from agentz.evals import heldout as guard
from agentz.evals.heldout import (
    HeldoutBudgetExceeded,
    HeldoutReasonMissing,
    HeldoutRunIdUsed,
    ledger_count,
    open_heldout,
)
from agentz.evals.scorecard import EXIT_HARNESS_ERROR
from agentz.sources.world import World
from batch_fakes import FakeAnthropic, FakeBatches, reply

SETTINGS = load_settings()
REASON = "Release candidate check on the held-out split"
CASE_ID = re.compile(r"\bH-\d{5}\b")


@pytest.fixture(scope="module")
def small_heldout(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Two cases per segment of the real held-out split, with the full world."""
    cases = load_eval_cases(guard.HELDOUT_DIR)
    by_segment: dict[str, list[Any]] = defaultdict(list)
    for ec in cases:
        by_segment[ec.label.segment.value].append(ec)
    chosen = sorted((ec for group in by_segment.values() for ec in group[:2]),
                    key=lambda ec: ec.input.case_id)
    world = World.model_validate_json((guard.HELDOUT_DIR / "world.json").read_text())
    out = tmp_path_factory.mktemp("heldout") / "v1"
    write_split(chosen, world, out, split="heldout", seed=97, settings=SETTINGS)
    return out


@pytest.fixture
def guarded(tmp_path: Path, small_heldout: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The ledger and the split the CLI opens, both under tmp_path. Returns the ledger."""
    ledger = tmp_path / "heldout-access.jsonl"
    monkeypatch.setattr(guard, "LEDGER_PATH", ledger)
    monkeypatch.setattr(guard, "HELDOUT_DIR", small_heldout)
    monkeypatch.setattr("agentz.llm.batch.time.sleep", lambda _s: None)
    return ledger


class _LiveMessages:
    """Live calls for the latency sample, answered like the batch fake answers."""

    def __init__(self, batches: FakeBatches):
        self.batches = batches
        self.calls = 0

    def create(self, **params: Any) -> Message:
        self.calls += 1
        return Message.model_validate(reply(params))


class _FakeClient(FakeAnthropic):
    def __init__(self, batches: FakeBatches):
        self.messages = _LiveMessages(batches)  # type: ignore[assignment]


def _use_fakes(monkeypatch: pytest.MonkeyPatch, fake: FakeBatches) -> None:
    monkeypatch.setattr(anthropic, "Anthropic", lambda **_k: _FakeClient(fake))


def heldout(tmp_path: Path, *extra: str) -> int:
    return cli.main(["heldout", "--agent", "pipeline", "--mode", "batch", "--reason", REASON,
                     "--runs-dir", str(tmp_path / "runs"), *extra])


def _ledger(ledger: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in ledger.read_text().splitlines()] if ledger.is_file() else []


# ------------------------------------------------------------------- the ledger


def test_a_dry_run_plan_consumes_no_access(tmp_path, guarded, monkeypatch, capsys):
    def refuse(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a dry run must not build a vendor client")

    monkeypatch.setattr(anthropic, "Anthropic", refuse)
    assert heldout(tmp_path, "--live-sample", "3") == EXIT_HARNESS_ERROR
    out = capsys.readouterr().out
    assert "PAID RUN PLAN (dry run" in out and "live latency sample: 3 cases" in out
    assert "held-out: 0 of 5 accesses used; this run would consume access #1" in out
    assert not guarded.exists() and ledger_count(guarded) == 0
    assert not (tmp_path / "runs").exists()


def test_a_paid_batch_run_consumes_one_access_and_its_resume_none(tmp_path, guarded, monkeypatch,
                                                                  capsys):
    fake = FakeBatches(fail_retrieve=True)
    _use_fakes(monkeypatch, fake)
    # 1. Stopped while waiting for the first batch: one access consumed.
    assert heldout(tmp_path, "--paid", "--run-id", "h1") == EXIT_HARNESS_ERROR
    assert ledger_count(guarded) == 1
    assert _ledger(guarded)[0]["run_id"] == "h1" and _ledger(guarded)[0]["mode"] == "batch"
    # 2. The same run id resumes the stopped run: no new access, the reason still required.
    fake.fail_retrieve = False
    assert cli.main(["heldout", "--agent", "pipeline", "--mode", "batch", "--paid",
                     "--reason", "  ", "--run-id", "h1", "--runs-dir",
                     str(tmp_path / "runs")]) == EXIT_HARNESS_ERROR
    assert "reason" in capsys.readouterr().err
    code = heldout(tmp_path, "--paid", "--run-id", "h1")
    out = capsys.readouterr()
    assert code in (1, 2), out.err
    assert "resuming run h1 under access #1" in out.out
    assert ledger_count(guarded) == 1
    assert [e.get("event") for e in _ledger(guarded)] == [None, "resume"]
    card = json.loads((tmp_path / "runs" / "h1" / "scorecard.json").read_text())
    assert card["heldout_access"]["access_number"] == 1 and card["heldout_access"]["resumed"]
    # 3. A finished run id is not reused: a new evaluation needs a new run id.
    assert heldout(tmp_path, "--paid", "--run-id", "h1") == EXIT_HARNESS_ERROR
    assert "already used held-out access #1" in capsys.readouterr().err
    assert ledger_count(guarded) == 1
    # 4. A new run id is a new access.
    assert heldout(tmp_path, "--paid", "--run-id", "h2") in (1, 2)
    assert ledger_count(guarded) == 2


def test_open_heldout_counts_one_access_per_run_id(tmp_path, small_heldout):
    ledger = tmp_path / "ledger.jsonl"

    def load(run_id: str, *, mode: str = "batch", resumable: bool = False,
             reason: str = REASON) -> Any:
        return open_heldout(reason, SETTINGS, ledger=ledger, directory=small_heldout,
                            run_id=run_id, mode=mode, resumable=resumable)

    first = load("a")
    assert first.access is not None and first.access.access_number == 1
    again = load("a", resumable=True)
    assert again.access is not None and again.access.resumed and ledger_count(ledger) == 1
    with pytest.raises(HeldoutReasonMissing):
        load("a", resumable=True, reason="short")
    with pytest.raises(HeldoutRunIdUsed):  # not a stopped batch run: no free second look
        load("a")
    load("live", mode="live")
    with pytest.raises(HeldoutRunIdUsed):  # a live run is never resumed for free
        load("live", mode="batch", resumable=True)
    budget = SETTINGS.evals.heldout_access_budget
    for i in range(budget - 2):
        load(f"x{i}")
    assert ledger_count(ledger) == budget
    with pytest.raises(HeldoutBudgetExceeded):
        load("one-more")
    # Spent: a stopped batch run that already holds an access may still be resumed.
    assert load("a", resumable=True).access.resumed  # type: ignore[union-attr]
    assert ledger_count(ledger) == budget


# ------------------------------------------------------------- aggregate only


def test_a_heldout_batch_run_with_a_live_sample_is_aggregate_only(tmp_path, guarded,
                                                                  monkeypatch, capsys):
    fake = FakeBatches()
    _use_fakes(monkeypatch, fake)
    caps: list[float] = []
    real_init = access.LiveModels.__init__

    def record(self: Any, settings: Any, **kw: Any) -> None:
        caps.append(kw.get("cap_usd"))
        real_init(self, settings, **kw)

    monkeypatch.setattr(access.LiveModels, "__init__", record)
    code = heldout(tmp_path, "--paid", "--run-id", "h1", "--live-sample", "3",
                   "--judge", "heuristic-stub", "--calibrate-now", "--labels", "synthetic")
    out = capsys.readouterr()
    assert code in (1, 2), out.err
    run_dir = tmp_path / "runs" / "h1"
    assert sorted(p.name for p in run_dir.iterdir()) == [
        "README.txt", "batch", "calibration.json", "manifest.json", "scorecard.json",
        "scorecard.md"]
    assert "must not" in (run_dir / "README.txt").read_text() or "Do not read" in (
        run_dir / "README.txt").read_text()
    sample_dir = tmp_path / "runs" / "h1-live-sample"
    assert sorted(p.name for p in sample_dir.iterdir()) == ["manifest.json"]
    # No held-out case id in the scorecard (JSON and Markdown), the sample, or the output.
    texts = [(run_dir / n).read_text() for n in ("scorecard.json", "scorecard.md",
                                                  "manifest.json", "calibration.json")]
    texts += [(sample_dir / "manifest.json").read_text(), out.out, out.err]
    assert [CASE_ID.findall(t)[:3] for t in texts if CASE_ID.search(t)] == []
    card = json.loads(texts[0])
    assert card["run"]["split"] == "heldout" and card["run"]["aggregate_only"]
    assert card["run"]["mode"] == "batch"
    assert all(m["failing_case_ids"] == [] for m in card["metrics"])
    assert card["human_review"] == []
    lat = {m["name"]: m for m in card["metrics"] if m["name"].startswith("latency")}
    assert lat["latency_p50"]["n"] == 3  # measured on the live sample
    access_ = card["heldout_access"]
    assert (access_["access_number"], access_["budget"]) == (1, SETTINGS.evals.heldout_access_budget)
    md = texts[1]
    assert "Split: heldout (held-out, aggregate-only)" in md
    assert f"Held-out access: #1 of a budget of {SETTINGS.evals.heldout_access_budget}" in md
    # One cap for the run: the live sample got the cap less what the batch rounds spent.
    spent = sum(json.loads(p.read_text()).get("cost_usd", 0.0)
                for p in (run_dir / "batch" / "results").glob("*.json"))
    assert caps == [pytest.approx(SETTINGS.budgets.per_run_max_cost_usd - spent)]
    # 'report' refuses a held-out run and prints nothing per case.
    assert cli.main(["report", "--run-dir", str(run_dir), "--out",
                     str(tmp_path / "rebuilt")]) == EXIT_HARNESS_ERROR
    err = capsys.readouterr()
    assert "held-out run" in err.err and not CASE_ID.search(err.out + err.err)
    assert not (tmp_path / "rebuilt").exists()
    # 'gate' re-applies the gate to the stored (aggregate) scorecard.
    assert cli.main(["gate", "--run-dir", str(run_dir)]) == code
    gate = capsys.readouterr()
    assert "Held-out access: #1" in gate.out and not CASE_ID.search(gate.out + gate.err)


def test_refusals_before_the_run_cost_no_access(tmp_path, guarded, monkeypatch, capsys):
    """Over the cap, a calibration report with another judge request format, or unusable
    labels: each is refused before the split is opened."""
    _use_fakes(monkeypatch, FakeBatches())
    monkeypatch.setenv("AGENTZ_MAX_RUN_COST_USD", "0.000001")
    assert heldout(tmp_path, "--paid") == EXIT_HARNESS_ERROR
    assert "EXCEEDS the cap" in capsys.readouterr().out
    monkeypatch.delenv("AGENTZ_MAX_RUN_COST_USD")
    report = tmp_path / "cal.json"
    assert cli.main(["calibrate", "--judge", "heuristic-stub", "--labels", "synthetic",
                     "--out", str(report)]) == 0
    data = json.loads(report.read_text())
    report.write_text(json.dumps({**data, "request_format_sha256": "0" * 64,
                                  "request_formats": dict.fromkeys(data["request_formats"],
                                                                   "0" * 64)}))
    assert heldout(tmp_path, "--paid", "--judge", "heuristic-stub", "--calibration",
                   str(report)) == EXIT_HARNESS_ERROR
    assert "--calibration refused" in capsys.readouterr().err
    from agentz.evals import labelling

    def no_labels(*_a: Any, **_k: Any) -> Any:
        raise labelling.LabelError("no human labels yet")

    monkeypatch.setattr(cli, "resolve_labels", no_labels)
    assert heldout(tmp_path, "--paid", "--judge", "heuristic-stub", "--calibrate-now",
                   "--labels", "human") == EXIT_HARNESS_ERROR
    assert "labels: no human labels yet" in capsys.readouterr().err
    assert not guarded.exists()
    assert not (tmp_path / "runs").exists() or not any((tmp_path / "runs").iterdir())
