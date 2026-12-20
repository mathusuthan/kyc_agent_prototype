"""Fable's own check of the judge fix: schema, strict validation, one re-ask."""
import json
from pydantic import ValidationError
from agentz.contracts import LLMError, LLMInvalidOutput, LLMRefusal, LLMResult
from agentz.models import ModelUsage
from agentz.decision import ClaudeDecisionModel
from agentz.decision.claude import reply_schema
from agentz.decision.types import DecisionError, DecisionUnavailable
from agentz.evals.rubrics import EXPLAINABILITY_QUESTION, GROUNDING_QUESTION, QUESTION_ID

BAD = {"minimum","maximum","multipleOf","minLength","maxLength","oneOf","not","maxItems","patternProperties"}
def walk(n, objs):
    if isinstance(n, dict):
        assert not (BAD & set(n)), n
        if n.get("type") == "object":
            objs.append(n); assert n.get("additionalProperties") is False and sorted(n["required"]) == sorted(n["properties"]), n
        for v in n.values(): walk(v, objs)
    elif isinstance(n, list):
        for v in n: walk(v, objs)
for name, q in (("grounding", GROUNDING_QUESTION), ("explainability", EXPLAINABILITY_QUESTION)):
    s = reply_schema({QUESTION_ID: q}); objs = []; walk(s, objs)
    print(name, "schema:", json.dumps(s)[:330], "| objects:", len(objs))

class Fake:
    def __init__(self, replies): self.replies = list(replies); self.calls = 0; self.attempts = []
    def structured(self, *, step, case_id, system, user, payload, schema):
        self.calls += 1; self.attempts.append(payload.get("attempt", 1)); r = self.replies.pop(0)
        usage = ModelUsage(model="claude-opus-5-5", calls=1, input_tokens=100, output_tokens=30, cost_usd=0.001)
        if r == "REFUSE":
            e = LLMRefusal("refused"); e.usage = usage; raise e
        try: out = schema.model_validate_json(r)
        except ValidationError as exc:
            e = LLMInvalidOutput(f"invalid: {str(exc)[:60]}"); e.usage = usage; raise e
        return LLMResult(output=out, usage=usage, refused=False)

def good(a=0.96, b=0.02, c=0.02): return json.dumps({"answers": {QUESTION_ID: {"supported": a, "contradicted": b, "not_enough_evidence": c}}})
OLD_EMPTY = '{"answers":[{"probabilities":[],"question_id":"verdict"}]}'
cases = {
  "valid first time": [good()],
  "old-style empty list, then valid": [OLD_EMPTY, good()],
  "all zeros, then valid": [good(0, 0, 0), good()],
  "all zeros twice": [good(0, 0, 0), good(0, 0, 0), good()],
  "sum 0.5 twice": [good(0.3, 0.1, 0.1), good(0.3, 0.1, 0.1), good()],
  "negative twice": [good(1.2, -0.1, -0.1), good(1.2, -0.1, -0.1), good()],
  "NaN twice": ['{"answers":{"verdict":{"supported":NaN,"contradicted":0,"not_enough_evidence":0}}}'] * 2 + [good()],
  "missing label twice": ['{"answers":{"verdict":{"supported":1.0}}}'] * 2 + [good()],
  "extra question twice": ['{"answers":{"verdict":{"supported":1,"contradicted":0,"not_enough_evidence":0},"x":{}}}'] * 2 + [good()],
  "refusal": ["REFUSE", good()],
}
for name, replies in cases.items():
    llm = Fake(replies); m = ClaudeDecisionModel(llm, "claude-opus-5-5")
    try:
        r = m.ask(purpose="grounding", case_id="G-1", state={"reason": "x", "evidence": []}, questions={QUESTION_ID: GROUNDING_QUESTION})
        a = r.answers[QUESTION_ID]; res = f"ACCEPTED {getattr(a,'label',None) or getattr(a,'verdict',None) or a}"[:70]; usage = r.usage
    except (DecisionError, DecisionUnavailable) as exc:
        res = f"FAILED CLOSED ({type(exc).__name__})"; usage = getattr(exc, "usage", None)
    print(f"{name:34s} calls={llm.calls} attempts={llm.attempts} billed_calls={usage.calls if usage else None} -> {res}")
