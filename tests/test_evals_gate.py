"""The gate rule table, fail-closed cases, release validity and exit codes."""

from __future__ import annotations

import pytest

from agentz.evals.judge import heuristic_judge
from agentz.evals.metrics import METRIC_SPECS, MetricResult, Status
from agentz.evals.scorecard import (
    EXIT_FAIL,
    EXIT_NOT_RELEASE_VALID,
    EXIT_PASS,
    GateVerdict,
    apply_gate,
    evaluate,
    scorecard_markdown,
    write_scorecard,
)
from agentz.evals.splits import SplitData
from agentz.models import Severity
from fixtures.harness import baseline_output, golden, heuristic_calibration, settings


def _all(status: Status = Status.PASS, **overrides: Status) -> list[MetricResult]:
    out = []
    for name, spec in METRIC_SPECS.items():
        out.append(MetricResult(
            name=name, severity=spec.severity, description=spec.description,
            higher_is_better=spec.higher_is_better, threshold=0.9, n=100, estimate=1.0,
            status=overrides.get(name, status),
        ))
    return out


def _first(severity: Severity) -> str:
    return next(n for n, s in METRIC_SPECS.items() if s.severity == severity)


CAT, SEV, SIG = _first(Severity.CATASTROPHIC), _first(Severity.SEVERE), _first(
    Severity.SIGNIFICANT)


@pytest.mark.parametrize(
    ("name", "status", "waived", "verdict"),
    [
        (CAT, Status.FAIL, False, GateVerdict.FAIL),
        (CAT, Status.NOT_EVALUABLE, False, GateVerdict.FAIL),
        (CAT, Status.NOT_EVALUABLE, True, GateVerdict.FAIL),  # catastrophic cannot be waived
        (SEV, Status.FAIL, False, GateVerdict.FAIL),
        (SEV, Status.FAIL, True, GateVerdict.FAIL),  # a waiver covers NOT_EVALUABLE only
        (SEV, Status.NOT_EVALUABLE, False, GateVerdict.FAIL),
        (SEV, Status.NOT_EVALUABLE, True, GateVerdict.PASS),
        (SIG, Status.FAIL, False, GateVerdict.PASS),
        (SIG, Status.NOT_EVALUABLE, False, GateVerdict.PASS),
    ],
)
def test_gate_rule_table(name, status, waived, verdict):
    waivers = {name: "Owner accepts: no labelled data yet (I-2)."} if waived else {}
    gate = apply_gate(_all(**{name: status}), release_blockers=[], waivers=waivers)
    assert gate.verdict == verdict
    if verdict == GateVerdict.PASS and status != Status.PASS:
        assert gate.warnings or gate.waivers_applied
    if waived and verdict == GateVerdict.PASS:
        assert "Owner accepts" in gate.waivers_applied[0]
    assert gate.exit_code == {GateVerdict.PASS: EXIT_PASS, GateVerdict.FAIL: EXIT_FAIL}[verdict]


def test_missing_metric_fails_closed():
    metrics = [m for m in _all() if m.name != CAT]
    gate = apply_gate(metrics, release_blockers=[], waivers={})
    assert gate.verdict == GateVerdict.FAIL
    assert any("missing" in f for f in gate.failures)


def test_release_blockers_cap_a_pass():
    gate = apply_gate(_all(), release_blockers=["Partial run"], waivers={})
    assert gate.verdict == GateVerdict.PASS_NOT_RELEASE_VALID
    assert gate.exit_code == EXIT_NOT_RELEASE_VALID and not gate.release_valid
    gate = apply_gate(_all(), release_blockers=[], waivers={})
    assert gate.verdict == GateVerdict.PASS and gate.exit_code == EXIT_PASS


def test_partial_run_and_unverified_manifest_block_release(tmp_path):
    out = baseline_output()
    partial = out.manifest.model_copy(update={"partial": True, "release_valid": True})
    card = evaluate(type(out)(manifest=partial, records=out.records, run_dir=None), golden(),
                    settings(), judge=heuristic_judge(), calibration=heuristic_calibration())
    assert any("Partial run" in b for b in card.gate.release_blockers)
    bad = partial.model_copy(update={"partial": False, "dataset_manifest_verified": False,
                                     "dataset_manifest_error": "hash mismatch"})
    card = evaluate(type(out)(manifest=bad, records=out.records, run_dir=None), golden(),
                    settings(), judge=heuristic_judge(), calibration=heuristic_calibration())
    assert any("does not verify" in b for b in card.gate.release_blockers)
    assert card.gate.verdict == GateVerdict.PASS_NOT_RELEASE_VALID


def test_no_judge_means_gate_fails_unless_waived():
    card = evaluate(baseline_output(), golden(), settings(), judge=None, calibration=None)
    assert card.gate.verdict == GateVerdict.FAIL
    assert any("grounding_judged" in f for f in card.gate.failures)
    assert any("explainability" in w for w in card.gate.warnings)


def test_scorecard_files_and_markdown(tmp_path):
    card = evaluate(baseline_output(), golden(), settings(), judge=heuristic_judge(),
                    calibration=heuristic_calibration())
    js, md = write_scorecard(card, tmp_path)
    text = md.read_text()
    assert "Gate: PASS (not release-valid)" in text
    assert "only zero failures can prove sanctions_recall >= 99.0%" in text
    assert "not human labels" in text
    assert js.read_text().startswith("{")
    assert scorecard_markdown(card) == text


def test_split_data_is_frozen():
    assert isinstance(golden(), SplitData)
    with pytest.raises(AttributeError):
        golden().aggregate_only = True  # type: ignore[misc]
