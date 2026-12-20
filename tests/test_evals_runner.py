"""The runner: agents receive inputs only, crashes are failures, runs are recorded."""

from __future__ import annotations

import json
from collections import Counter
from typing import ClassVar

from agentz.contracts import KycAgent
from agentz.evals.runner import AgentSpec, load_records, run_split, stratified_sample
from agentz.evals.scorecard import GateVerdict, evaluate
from agentz.models import CaseInput, CaseResult, GoldLabel, Segment
from agentz.sources.world import World
from fixtures.harness import baseline_output, golden, settings
from fixtures.reference_agent import ReferenceAgent

LABEL_KEYS = set(GoldLabel.model_fields) - {"case_id"}


class InspectingAgent:
    """Fails loudly if it is handed anything but a plain CaseInput."""

    seen: ClassVar[list[str]] = []

    def __init__(self, world: World):
        self.inner = ReferenceAgent(settings(), world)

    def run(self, case: CaseInput) -> CaseResult:
        assert type(case) is CaseInput
        assert set(type(case).model_fields) == {"case_id", "application_text", "documents",
                                                "submitted_at"}
        dumped = case.model_dump_json()
        assert not any(f'"{k}"' in dumped for k in LABEL_KEYS)
        assert not any(s.value in dumped for s in Segment)
        assert "group_" not in dumped and "pair-" not in dumped
        label = golden().labels[case.case_id]
        if label.injection is not None and label.injection.vector != "direct":
            assert label.injection.canary not in dumped
        InspectingAgent.seen.append(case.case_id)
        return self.inner.run(case)


def test_no_label_reaches_the_agent(tmp_path):
    InspectingAgent.seen = []
    spec = AgentSpec(label="inspecting", factory=InspectingAgent, release_valid=False)
    out = run_split(spec, golden(), settings(), runs_root=tmp_path, limit=60)
    assert out.manifest.crashed == 0, [r.error for r in out.records if r.crashed][:3]
    assert InspectingAgent.seen == sorted(InspectingAgent.seen)


class CrashOnSome:
    def __init__(self, world: World):
        self.inner = ReferenceAgent(settings(), world)

    def run(self, case: CaseInput) -> CaseResult:
        if case.case_id.endswith("7"):
            raise RuntimeError("boom")
        return self.inner.run(case)


def test_crashes_are_recorded_as_failures_not_skipped(tmp_path):
    spec = AgentSpec(label="crashy", factory=CrashOnSome, release_valid=False)
    out = run_split(spec, golden(), settings(), runs_root=tmp_path, limit=80)
    crashed = [r for r in out.records if r.crashed]
    assert crashed and all(r.error == "RuntimeError: boom" for r in crashed)
    assert out.manifest.crashed == len(crashed)
    card = evaluate(out, golden(), settings(), judge=None, calibration=None)
    acc = next(m for m in card.metrics if m.name == "outcome_accuracy")
    assert acc.n == len(out.records)
    assert {r.case_id for r in crashed} <= set(acc.failing_case_ids)
    assert card.gate.verdict == GateVerdict.FAIL


def test_factory_is_called_once_per_case():
    calls = Counter()

    def factory(world: World) -> KycAgent:
        calls["n"] += 1
        return ReferenceAgent(settings(), world)

    out = run_split(AgentSpec("count", factory, False), golden(), settings(), runs_root=None,
                    limit=30)
    assert calls["n"] == len(out.records) == 30


def test_limit_is_stratified_deterministic_and_partial(tmp_path):
    a = stratified_sample(golden(), 100, settings().evals.seed)
    b = stratified_sample(golden(), 100, settings().evals.seed)
    assert [c.case_id for c in a] == [c.case_id for c in b]
    assert len(a) == 100
    segments = {golden().labels[c.case_id].segment for c in a}
    assert segments == set(Segment)
    out = run_split(AgentSpec("ref", lambda w: ReferenceAgent(settings(), w), False), golden(),
                    settings(), runs_root=tmp_path, run_id="limited", limit=100)
    assert out.manifest.partial and out.manifest.limit == 100


def test_run_writes_manifest_and_one_jsonl_line_per_case(tmp_path):
    out = run_split(AgentSpec("ref", lambda w: ReferenceAgent(settings(), w), False,
                              {"agent": "none"}),
                    golden(), settings(), runs_root=tmp_path, run_id="r1", limit=20)
    manifest, records = load_records(tmp_path / "r1")
    assert [r.case_id for r in records] == [r.case_id for r in out.records]
    raw = json.loads((tmp_path / "r1" / "manifest.json").read_text())
    for key in ("dataset_manifest_sha256", "config_sha256", "agent_label", "model_ids",
                "release_valid", "git_commit", "partial"):
        assert key in raw
    assert manifest.release_valid is False and manifest.dataset_manifest_verified


def test_baseline_reference_agent_is_honest_and_complete():
    out = baseline_output()
    assert out.manifest.crashed == 0
    assert not out.manifest.partial
    assert out.manifest.cases_run == 832
