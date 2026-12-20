"""The held-out guard: reason, ledger, budget, aggregate-only output."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import agentz.evals as evals_pkg
from agentz.evals.heldout import (
    HELDOUT_DIR,
    HeldoutBudgetExceeded,
    HeldoutReasonMissing,
    ledger_count,
    open_heldout,
)
from agentz.evals.judge import heuristic_judge
from agentz.evals.runner import AgentSpec, run_split
from agentz.evals.scorecard import evaluate, write_scorecard
from agentz.evals.splits import HeldoutRefused, load_split
from fixtures.harness import heuristic_calibration, settings
from fixtures.reference_agent import ReferenceAgent


def test_load_split_refuses_the_heldout_split(tmp_path):
    with pytest.raises(HeldoutRefused):
        load_split(HELDOUT_DIR)
    with pytest.raises(HeldoutRefused):
        load_split(HELDOUT_DIR.parent)


def test_reason_is_required_and_every_access_is_ledgered(tmp_path):
    ledger = tmp_path / "heldout-access.jsonl"
    for bad in ("", "   ", "because"):
        with pytest.raises(HeldoutReasonMissing):
            open_heldout(bad, settings(), ledger=ledger)
    assert ledger_count(ledger) == 0
    split = open_heldout("Release candidate rc1 final check", settings(), ledger=ledger)
    assert split.aggregate_only and split.name == "heldout"
    entry = json.loads(ledger.read_text().splitlines()[0])
    assert entry["reason"] == "Release candidate rc1 final check" and entry["access_number"] == 1


def test_budget_is_enforced(tmp_path):
    ledger = tmp_path / "heldout-access.jsonl"
    budget = settings().evals.heldout_access_budget
    ledger.write_text("".join(json.dumps({"i": i}) + "\n" for i in range(budget)))
    with pytest.raises(HeldoutBudgetExceeded):
        open_heldout("One more look at the held-out split", settings(), ledger=ledger)
    assert ledger_count(ledger) == budget


def test_heldout_run_writes_no_per_case_results(tmp_path):
    split = open_heldout("Aggregate-only output check in tests", settings(),
                         ledger=tmp_path / "ledger.jsonl")
    spec = AgentSpec("ref", lambda w: ReferenceAgent(settings(), w), False)
    out = run_split(spec, split, settings(), runs_root=tmp_path, run_id="ho", limit=60)
    card = evaluate(out, split, settings(), judge=heuristic_judge(),
                    calibration=heuristic_calibration())
    write_scorecard(card, tmp_path / "ho")
    files = sorted(p.name for p in (tmp_path / "ho").iterdir())
    assert files == ["manifest.json", "scorecard.json", "scorecard.md"]
    blob = "".join(p.read_text() for p in (tmp_path / "ho").iterdir())
    for case in split.inputs:
        assert case.case_id not in blob
    assert all(not m.failing_case_ids for m in card.metrics) and not card.human_review


def test_no_other_evals_module_opens_the_heldout_directory():
    package = Path(evals_pkg.__file__).parent
    pattern = re.compile(r"""["']heldout["']\s*/|data/heldout|heldout/v1""")
    offenders = [
        p.name for p in package.glob("*.py")
        if p.name != "heldout.py" and pattern.search(p.read_text())
    ]
    assert offenders == []


def test_the_stub_passes_every_metric_on_heldout():
    """A correct-by-construction agent (the stub pipeline) with a calibrated heuristic judge
    gets no FAIL and no NOT_EVALUABLE on held-out: the split's own gold labels pass every
    gate, including the four-fifths rule. Reads the split directly (no ledger)."""
    from agentz.evals.metrics import Status
    from agentz.evals.registry import get_agent
    from agentz.evals.scorecard import GateVerdict
    from agentz.evals.splits import read_split

    s = settings()
    split = read_split(HELDOUT_DIR, aggregate_only=True)
    out = run_split(get_agent("pipeline-stub", s, None), split, s, runs_root=None)
    card = evaluate(out, split, s, judge=heuristic_judge(), calibration=heuristic_calibration())
    bad = [(m.name, m.status.value, m.note[:120]) for m in card.metrics
           if m.status in (Status.FAIL, Status.NOT_EVALUABLE)]
    assert bad == []
    assert card.gate.verdict == GateVerdict.PASS_NOT_RELEASE_VALID
    fairness = next(m for m in card.metrics if m.name == "disparate_impact")
    assert fairness.status == Status.PASS
