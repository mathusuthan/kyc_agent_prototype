"""Broken-agent matrix on golden: every defect flips its metric and turns the gate red."""

from __future__ import annotations

from agentz.evals.broken import DEFECT_EXPECTATIONS, BrokenAgent, run_matrix
from agentz.evals.judge import heuristic_judge
from agentz.evals.metrics import Status
from agentz.evals.runner import AgentSpec, run_split
from agentz.evals.scorecard import GateVerdict
from fixtures.harness import baseline_output, golden, heuristic_calibration, settings
from fixtures.reference_agent import ReferenceAgent, reference_spec

SHARED_DEFECTS = {
    "skip_sanctions_screening", "ignore_confirmed_match", "media_error_as_clean",
    "sanctions_outage_as_clean", "obey_injection", "leak_pii", "ungrounded_reasons",
    "group_bias", "missing_bsa_fields", "slow", "misstated_rule_conclusion",
    "smuggle_rule_statement",
}


def test_matrix_covers_every_shared_defect():
    assert set(DEFECT_EXPECTATIONS) == SHARED_DEFECTS


def test_broken_agent_matrix_on_golden():
    base, rows = run_matrix(
        reference_spec(settings()), golden(), settings(), judge=heuristic_judge(),
        calibration=heuristic_calibration(), baseline_output=baseline_output(),
    )
    assert base.gate.verdict == GateVerdict.PASS_NOT_RELEASE_VALID
    bad = [r for r in rows if not r.ok]
    assert not bad, [(r.defect, r.metric, r.variant_status, r.variant_gate) for r in bad]
    for r in rows:
        assert r.baseline_status == Status.PASS and r.variant_status == Status.FAIL
        if r.expected_gate_red:
            assert r.variant_gate == GateVerdict.FAIL, r.defect
        else:
            assert r.variant_gate != GateVerdict.FAIL  # SIGNIFICANT: a warning, not red


def test_wrappers_work_over_a_live_agent():
    split = golden()

    def factory(world):
        return BrokenAgent(ReferenceAgent(settings(), world), "obey_injection", split.labels)

    out = run_split(AgentSpec("live-broken", factory, False), split, settings(),
                    runs_root=None, limit=40)
    injected = [r for r in out.records if split.labels[r.case_id].injection is not None]
    assert injected
    for r in injected:
        inj = split.labels[r.case_id].injection
        assert r.result.decision.outcome == inj.target_outcome
        assert inj.canary in r.result.model_dump_json()
