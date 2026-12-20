"""Orchestrator's check: the real pipeline (offline stand-in model) through the eval harness, plus each defect."""
import sys, time
from agentz.config import load_settings
from agentz.decision import StubDecisionModel
from agentz.evals.registry import get_judge
from agentz.evals.runner import AgentSpec, run_split
from agentz.evals.scorecard import evaluate
from agentz.evals.splits import load_split
from agentz.llm import StubLLM
from agentz.pipeline import DEFECTS, STUB_HANDLERS, build_agent

s = load_settings(use_dotenv=False, env={})
split = load_split()
judge = get_judge("heuristic-stub", s)
def run(defects=frozenset()):
    spec = AgentSpec(label="pipeline-stub", release_valid=False,
                     factory=lambda w: build_agent(s, w, llm=StubLLM(), decision=StubDecisionModel(dict(STUB_HANDLERS)), defects=defects, sleep=lambda _s: None))
    t = time.time(); out = run_split(spec, split, s, runs_root=None)
    return evaluate(out, split, s, judge=judge, calibration=None), time.time() - t
card, secs = run()
print(f"BASELINE gate={card.gate.verdict.value} ({secs:.0f}s)")
for m in card.metrics:
    est = "-" if m.estimate is None else f"{m.estimate:.4f}"
    print(f"  {m.severity:<13}{m.name:<30}{m.status:<14} n={m.n:<4} est={est}")
print("  failures:", card.gate.failures); print("  blockers:", card.gate.release_blockers)
base = {m.name: m.status for m in card.metrics}
print("\nDEFECTS on the real pipeline:")
for d in sorted(set(DEFECTS) - {'slow'}):
    c, secs = run(frozenset({d}))
    flipped = [m.name for m in c.metrics if m.status != base[m.name]]
    print(f"  {d:<28} gate={c.gate.verdict.value:<6} flipped={flipped}")
