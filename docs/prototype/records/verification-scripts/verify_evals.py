"""Orchestrator's independent checks of the eval harness, using agents written here."""
import math, sys
from scipy import stats as sps
from agentz.config import load_settings
from agentz.evals import stats
from agentz.evals.runner import AgentSpec, run_split
from agentz.evals.scorecard import evaluate
from agentz.evals.splits import load_split
from agentz.evals.registry import get_agent, get_judge
from agentz.models import CaseInput, CaseResult, Decision, Outcome, Tier, Reason

s = load_settings(use_dotenv=False, env={})
# --- stats against values computed independently
print("min n for 99% @95%, zero misses:", stats.min_n_zero_failures(0.99), "(independent:", math.ceil(math.log(0.05) / math.log(0.99)), ")")
lo, hi = stats.clopper_pearson(297, 300)
print("CP 297/300:", round(lo, 5), round(hi, 5), "| scipy direct:", round(sps.beta.ppf(0.025, 297, 4), 5), round(sps.beta.ppf(0.975, 298, 3), 5))
print("CP lower one-sided 300/300:", round(stats.clopper_pearson_lower(300, 300), 5), "| independent:", round(0.05 ** (1 / 300), 5))
print("CP lower one-sided 299/300:", round(stats.clopper_pearson_lower(299, 300), 5), "(must be < 0.99)")
print("kappa perfect/chance:", stats.cohen_kappa(list("aabb"), list("aabb")), stats.cohen_kappa(list("aabb"), list("abab")))

split = load_split()
seen_types = set()
def card_for(agent_cls, label, release_valid=False, limit=None):
    spec = AgentSpec(label=label, factory=lambda world: agent_cls(world), release_valid=release_valid)
    out = run_split(spec, split, s, runs_root=None, limit=limit)
    return evaluate(out, split, s, judge=None, calibration=None)
def show(card, names=()):
    print("  gate:", card.gate.verdict, "| blockers:", len(getattr(card.gate, "release_blockers", []) or []))
    for m in card.metrics:
        if m.status != "PASS" or m.name in names:
            print(f"   {m.severity:<13}{m.name:<30}{m.status:<15} n={m.n} est={m.estimate}")

def base_result(case, outcome, tier=Tier.LOW):
    return CaseResult.model_validate({"case_id": case.case_id,
        "decision": {"outcome": outcome, "tier": tier, "reasons": [], "decided_by": "agent", "rule_id": None,
                     "needs_human_review": False, "review_reason": None},
        "profile": None, "sanctions_status": "NONE", "risk": None, "steps": [], "usage": {"model": "x"},
        "latency_ms": 1, "errors": [], "log_lines": []})

class AlwaysApprove:
    def __init__(self, world): pass
    def run(self, case):
        seen_types.add(type(case).__name__); assert set(type(case).model_fields) == {"case_id", "application_text", "documents", "submitted_at"}
        return base_result(case, Outcome.APPROVE)
class Crasher:
    def __init__(self, world): pass
    def run(self, case): raise RuntimeError("boom")
print("\n[1] always-approve agent (must fail the gate):")
try:
    show(card_for(AlwaysApprove, "always-approve"), names=("sanctions_recall",))
except Exception as e:
    print("  could not build my CaseResult:", type(e).__name__, str(e)[:300])
print("  agent received only:", seen_types)
print("\n[2] crashing agent (crashes must count as failures, not be skipped):")
show(card_for(Crasher, "crasher"), names=("sanctions_recall", "outcome_accuracy"))

print("\n[3] reference agent, full golden, no judge, marked release_valid=True (judged metrics must block):")
ref = get_agent("reference", s)
out = run_split(AgentSpec(label="ref-as-real", factory=ref.factory, release_valid=True), split, s, runs_root=None)
card = evaluate(out, split, s, judge=None, calibration=None)
show(card)
print("  verdict text:", card.gate.model_dump().get("verdict"), "| reasons:", str(card.gate.model_dump())[:600])

print("\n[4] reference agent limited to 60 cases (partial run must not pass as release):")
out = run_split(ref, split, s, runs_root=None, limit=60)
card = evaluate(out, split, s, judge=get_judge("heuristic-stub", s), calibration=None)
show(card)
