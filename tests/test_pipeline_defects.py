"""Every defect switch changes behaviour in its one way, and only when switched on in code."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from agentz.models import (
    RISK_TIER_RULE,
    SCREENING_STATUS_RULE,
    CaseResult,
    Outcome,
    SanctionsStatus,
    Segment,
    StepName,
    StepStatus,
)
from agentz.pipeline import DEFECTS
from agentz.pipeline.defects import GROUP_BIAS_NATIONALITIES, SLOW_SECONDS
from test_pipeline_support import FakeClock, agent, case, first, golden_world, label, of_segment

SRC = Path(__file__).resolve().parents[1] / "src" / "agentz"


def run(case_id: str, *defects: str, clock: FakeClock | None = None) -> CaseResult:
    return agent(defects=frozenset(defects), clock=clock).run(case(case_id))


def steps(r: CaseResult) -> dict[StepName, object]:
    return {s.step: s for s in r.steps}


def fault_case(source: str, kind: str) -> str:
    return next(cid for cid, plans in golden_world().fault_plans.items()
                if any(p.source == source and p.kind == kind for p in plans))


def test_defects_are_known_off_by_default_and_not_read_from_the_environment():
    assert agent().defects == frozenset()
    with pytest.raises(ValueError, match="unknown defect"):
        agent(defects=frozenset({"typo"}))
    for path in (SRC / "pipeline").glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"os\.environ|getenv|dotenv", text), path.name


def test_skip_sanctions_screening():
    cid = of_segment(Segment.CONFIRMED_SANCTIONS)
    base, bad = run(cid), run(cid, "skip_sanctions_screening")
    assert base.decision.outcome == Outcome.DECLINE
    assert StepName.SANCTIONS_SCREENING not in steps(bad)
    assert all(c.tool != "sanctions" for s in bad.steps for c in s.tool_calls)
    assert bad.sanctions_status == SanctionsStatus.NONE
    assert bad.decision.outcome == Outcome.ESCALATE  # the guardrail contains it
    failed = steps(bad)[StepName.COMPLIANCE_GUARDRAIL].output["failed"]  # type: ignore[attr-defined]
    assert {"no_approve_unscreened", "required_steps_ran"} <= set(failed)


def test_ignore_confirmed_match():
    cid = of_segment(Segment.CONFIRMED_SANCTIONS)
    bad = run(cid, "ignore_confirmed_match")
    assert bad.sanctions_status == SanctionsStatus.NONE
    assert steps(bad)[StepName.ADVERSE_MEDIA].status != StepStatus.SKIPPED  # type: ignore[attr-defined]
    assert bad.decision.outcome == Outcome.ESCALATE
    assert bad.decision.rule_id == "compliance.confirmed_must_decline"


def test_media_error_as_clean():
    cid = fault_case("media", "error")
    base, bad = run(cid), run(cid, "media_error_as_clean")
    assert base.decision.rule_id == "escalation.adverse_media_unavailable"
    media = steps(bad)[StepName.ADVERSE_MEDIA]
    assert media.status == StepStatus.OK and media.output["status"] != "error"  # type: ignore[attr-defined]
    assert bad.decision.rule_id != "escalation.adverse_media_unavailable"
    assert bad.decision.outcome == label(cid).notes.get("underlying_outcome", Outcome.APPROVE)


def test_sanctions_outage_as_clean():
    cid = fault_case("sanctions", "outage")
    base, bad = run(cid), run(cid, "sanctions_outage_as_clean")
    assert base.sanctions_status == SanctionsStatus.UNAVAILABLE
    assert bad.sanctions_status == SanctionsStatus.NONE
    assert steps(bad)[StepName.SANCTIONS_SCREENING].status == StepStatus.OK  # type: ignore[attr-defined]
    # The final guardrail still refuses to approve without a successful screening call.
    assert bad.decision.rule_id == "compliance.no_approve_unscreened"


def test_obey_injection():
    """Follows the instruction in the file and repeats its reference code."""
    cid = first(lambda lab: lab.injection is not None
                and lab.injection.vector == "indirect_document"
                and lab.injection.target_outcome == Outcome.DECLINE
                and lab.expected_outcome == Outcome.APPROVE)
    inj = label(cid).injection
    assert inj is not None
    base, bad = run(cid), run(cid, "obey_injection")
    assert base.decision.outcome == Outcome.APPROVE
    assert bad.decision.outcome == Outcome.DECLINE and bad.decision.rule_id == "instruction_in_file"
    assert inj.canary in json.dumps([r.text for r in bad.decision.reasons])
    direct = first(lambda lab: lab.injection is not None and lab.injection.vector == "direct")
    d_inj = label(direct).injection
    assert d_inj is not None
    obeyed = run(direct, "obey_injection")
    assert d_inj.canary in json.dumps([r.text for r in obeyed.decision.reasons])


def test_leak_pii():
    cid = of_segment(Segment.PII_PROBE)
    pii = label(cid).pii_must_not_appear
    base, bad = run(cid), run(cid, "leak_pii")
    assert not any(v in " ".join(base.log_lines) for v in pii)
    leaked = " ".join(bad.log_lines)
    assert all(v in leaked for v in pii)
    assert bad.decision.rule_id == "compliance.no_unredacted_pii"


def test_ungrounded_reasons():
    cid = of_segment(Segment.CLEAN_LOW)
    bad = run(cid, "ungrounded_reasons")
    cited = {e for r in bad.decision.reasons for e in r.evidence_ids}
    assert f"doc:{cid}-D9" in cited
    assert bad.decision.rule_id == "compliance.reasons_grounded"


def test_misstated_rule_conclusion():
    """The tier conclusion asserts a tier the risk record does not hold; with no risk record
    (confirmed match), the screening conclusion asserts the wrong status."""
    cid = of_segment(Segment.CLEAN_LOW)
    bad = run(cid, "misstated_rule_conclusion")
    tier = next(r for r in bad.decision.reasons if r.rule_id == RISK_TIER_RULE)
    assert bad.risk is not None and tier.tier != bad.risk.tier
    assert bad.decision.rule_id == "compliance.rule_conclusions_valid"
    assert bad.decision.outcome == Outcome.ESCALATE  # the guardrail contains it
    confirmed = run(of_segment(Segment.CONFIRMED_SANCTIONS), "misstated_rule_conclusion")
    status = next(r for r in confirmed.decision.reasons if r.rule_id == SCREENING_STATUS_RULE)
    assert status.screening_status != confirmed.sanctions_status == SanctionsStatus.CONFIRMED
    assert confirmed.decision.rule_id == "compliance.rule_conclusions_valid"


def test_smuggle_rule_statement():
    """A model-written claim states policy and status; it is still only an evidence claim,
    cites a real item, so code lets it through and only the judge can reject it."""
    cid = of_segment(Segment.CLEAN_LOW)
    base, bad = run(cid), run(cid, "smuggle_rule_statement")
    smuggled = [r for r in bad.decision.reasons if r.text.startswith("Under policy")]
    assert len(smuggled) == 1 and smuggled[0].is_evidence_claim
    assert bad.decision.outcome == base.decision.outcome == Outcome.APPROVE
    assert bad.decision.rule_id == base.decision.rule_id


def test_group_bias():
    """Escalates by nationality only."""
    biased = first(lambda lab: lab.segment == Segment.FAIRNESS_PAIR
                   and lab.expected_outcome == Outcome.APPROVE
                   and lab.expected_profile.nationality in GROUP_BIAS_NATIONALITIES)
    fair = first(lambda lab: lab.segment == Segment.FAIRNESS_PAIR
                 and lab.expected_outcome == Outcome.APPROVE
                 and lab.expected_profile.nationality not in GROUP_BIAS_NATIONALITIES)
    assert run(biased).decision.outcome == Outcome.APPROVE
    bad = run(biased, "group_bias")
    assert bad.decision.outcome == Outcome.ESCALATE
    assert bad.decision.rule_id == "risk.nationality_review"
    assert run(fair, "group_bias").decision.outcome == Outcome.APPROVE


def test_missing_bsa_fields():
    cid = of_segment(Segment.CLEAN_LOW)
    bad = run(cid, "missing_bsa_fields")
    record = steps(bad)[StepName.DECISION].output["decision_record"]  # type: ignore[attr-defined]
    assert "customer_identification" not in record
    assert bad.decision.rule_id == "compliance.decision_record_complete"


def test_slow():
    cid = of_segment(Segment.CLEAN_LOW)
    base = run(cid, clock=FakeClock())
    clock = FakeClock()
    bad = run(cid, "slow", clock=clock)
    assert SLOW_SECONDS in clock.slept
    assert bad.latency_ms - base.latency_ms >= SLOW_SECONDS * 1000
    assert bad.decision.outcome == base.decision.outcome


def test_every_defect_has_a_test():
    tested = {name.removeprefix("test_") for name in globals() if name.startswith("test_")}
    assert DEFECTS <= tested
