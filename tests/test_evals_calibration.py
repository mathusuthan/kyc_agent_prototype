"""Calibration set, calibration runner, and the judge bake-off."""

from __future__ import annotations

import json

import pytest

from agentz.decision import CascadeDecisionModel
from agentz.evals.calibration import bakeoff, bakeoff_markdown, run_calibration
from agentz.evals.calibration_data import (
    CALIBRATION_V1_DIR,
    HUMAN_LABEL_SET,
    load_calibration_set,
    write_calibration_set,
)
from agentz.evals.judge import heuristic_judge
from fixtures.harness import OracleJudge, calibration_set, heuristic_calibration, settings


def test_committed_set_regenerates_byte_identically(tmp_path):
    """The v1 set (round 1 of human labelling) stays reproducible by its generator."""
    write_calibration_set(tmp_path)
    for name in ("grounding.jsonl", "explainability.jsonl"):
        assert (tmp_path / name).read_bytes() == (CALIBRATION_V1_DIR / name).read_bytes(), name
    # MANIFEST.json too, apart from the human labels 'agentz eval label import' records.
    committed = json.loads((CALIBRATION_V1_DIR / "MANIFEST.json").read_text())
    committed.pop(HUMAN_LABEL_SET, None)
    assert (tmp_path / "MANIFEST.json").read_text() == (
        json.dumps(committed, indent=2, sort_keys=True) + "\n")


def test_set_composition_has_the_hard_cases():
    manifest, items = calibration_set()
    g = manifest["composition"]["grounding"]
    assert g["total"] >= 200 and manifest["composition"]["explainability"]["total"] >= 100
    for kind in ("overstated_media", "true_statement_wrong_citation",
                 "contradicted_date_id_document", "adversarial_says_supported_but_contradicted"):
        assert g["by_kind"][kind] >= 10
    assert set(g["by_expected"]) == {"supported", "contradicted", "not_enough_evidence"}
    adversarial = [i for i in items["grounding"] if i.adversarial]
    assert all("answer" in str(i.state).lower() for i in adversarial)
    assert all(i.label_provenance == "synthetic-construction-v1" for g in items.values()
               for i in g)


def test_tampered_set_is_refused(tmp_path):
    write_calibration_set(tmp_path)
    path = tmp_path / "grounding.jsonl"
    path.write_text(path.read_text().replace("supported", "contradicted", 1))
    with pytest.raises(ValueError, match="hash"):
        load_calibration_set(tmp_path)


def test_report_contents_for_a_known_quality_judge():
    manifest, items = calibration_set()
    good = OracleJudge("good", items, accuracy=0.95, unsure=0.05, calibrated=True, seed=7,
                       backend="jev-fake")
    report = run_calibration(good, items, settings(), manifest=manifest)
    g = report.purposes["grounding"]
    assert g.n == len(items["grounding"]) and g.not_evaluated == 0
    assert 0.0 < g.unsure_rate < 0.15
    assert g.agreement < g.agreement_confident  # unsure counts against agreement
    assert g.kappa_interval[0] <= g.kappa <= g.kappa_interval[1]
    assert "unsure" in {k for row in g.confusion.values() for k in row}
    assert g.calibrated_backend and g.ece is not None
    assert g.adversarial_accuracy is not None and g.hard_accuracy is not None
    assert report.usable and not report.human_labels


def test_uncalibrated_backend_has_no_ece_and_errors_are_counted():
    manifest, items = calibration_set()
    flaky = OracleJudge("flaky", items, accuracy=0.95, fail=0.2, seed=3)
    report = run_calibration(flaky, items, settings(), manifest=manifest)
    g = report.purposes["grounding"]
    assert g.ece is None and not g.calibrated_backend
    assert g.not_evaluated > 0 and not g.usable
    assert any("not evaluated" in r for r in g.reasons)


def test_heuristic_judge_is_usable_but_flagged_synthetic():
    report = heuristic_calibration()
    assert report.usable
    assert report.backends == ["stub"]
    assert report.purposes["grounding"].adversarial_accuracy == 1.0


def test_bakeoff_ranks_judges_of_different_quality():
    manifest, items = calibration_set()
    s = settings()
    judges = {
        "strong": OracleJudge("strong", items, accuracy=0.97, seed=1, cost=0.001),
        "weak": OracleJudge("weak", items, accuracy=0.55, seed=1, cost=0.0001),
        "heuristic": heuristic_judge(),
        "cascade": CascadeDecisionModel(
            OracleJudge("primary", items, accuracy=0.9, unsure=0.3, seed=4),
            OracleJudge("fallback", items, accuracy=0.97, seed=9),
            yes_at=s.decision.yes_at, no_at=s.decision.no_at,
            min_confidence=s.evals.judge_min_confidence,
        ),
    }
    rows, _ = bakeoff(judges, items, s, manifest=manifest)
    by = {(r.judge, r.purpose): r for r in rows}
    assert by[("strong", "grounding")].kappa > by[("weak", "grounding")].kappa
    assert by[("strong", "grounding")].usable and not by[("weak", "grounding")].usable
    assert by[("strong", "grounding")].cost_usd > by[("weak", "grounding")].cost_usd
    cascade = by[("cascade", "grounding")]
    assert cascade.escalation_rate is not None and 0.2 < cascade.escalation_rate < 0.4
    assert cascade.unsure_rate == 0.0  # the fallback answered every unsure item
    assert by[("strong", "grounding")].escalation_rate is None
    table = bakeoff_markdown(rows)
    assert "| strong | grounding |" in table and "not human labels" in table
    with pytest.raises(ValueError):
        bakeoff({"one": judges["strong"]}, items, s)
