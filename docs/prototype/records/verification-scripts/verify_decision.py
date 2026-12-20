"""Orchestrator's independent check of the Jev client against the documented API shape."""
import json, httpx, traceback
from agentz.decision import (JevDecisionModel, YesNo, Choice, Score, CascadeDecisionModel, StubDecisionModel,
                             DecisionUnavailable, DecisionError, build_decision_model, yes_no_verdict)
from agentz.config import load_settings

KEY = "tsk-test-SECRET-0123456789"
seen = []
def ok_handler(req: httpx.Request) -> httpx.Response:
    seen.append(req)
    body = json.loads(req.content)
    ans = {}
    for qid, q in body["questions"].items():
        if q["type"] == "noul": ans[qid] = {"type": "noul", "noul": 0.98}
        elif q["type"] == "choice":
            ks = list(q["criteria"]); p = {k: 0.0 for k in ks}; p[ks[1]] = 1.0
            ans[qid] = {"type": "choice", "choice": ks[1], "confidence": 1.0, "probabilities": p}
        else:
            ans[qid] = {"type": "score", "score": 1.48, "confidence": 0.28,
                        "legend": {str(i): t for i, t in enumerate(q["criteria"])},
                        "probabilities": {"0": 0.0, "1": 0.52, "2": 0.48}}
    return httpx.Response(200, json={"model": "jev-1.16.0", "answers": ans, "usage": {"input_tokens": 1_000_000, "output_tokens": 40}},
                          headers={"x-typesafe-request-id": "req_abc"})
m = JevDecisionModel(api_key=KEY, transport=httpx.MockTransport(ok_handler), sleep=lambda s: None)
qs = {"a": YesNo(instructions="Is it about billing?", yes_means="mentions a charge", no_means="does not"),
      "b": Choice(instructions="Which team?", options={"returns": "wrong items", "billing": "charges", "ship": None}),
      "c": Score(instructions="How severe?", levels=["cosmetic", "degraded", "blocking"])}
r = m.ask(purpose="grounding", case_id="X-1", state={"reason": "r", "evidence": "e"}, questions=qs)
req = seen[0]; body = json.loads(req.content)
print("url:", req.method, req.url)
print("auth header ok:", req.headers["authorization"] == f"Bearer {KEY}", "| content-type:", req.headers.get("content-type"))
print("top-level keys:", sorted(body))
print("model:", body["model"], "| state:", body["state"])
print("questions:", json.dumps(body["questions"]))
for k, a in r.answers.items():
    print(k, a.kind, a.value, round(a.confidence, 3), a.calibrated, a.backend, a.model, a.request_id, a.probabilities)
print("usage cost:", r.usage)
print("verdict a:", yes_no_verdict(r.answers["a"], yes_at=0.7, no_at=0.3))

def expect(label, handler, exc, retries_expected=None):
    calls = []; sleeps = []
    def h(req):
        calls.append(1); return handler(len(calls))
    mm = JevDecisionModel(api_key=KEY, transport=httpx.MockTransport(h), sleep=sleeps.append)
    try:
        mm.ask(purpose="grounding", case_id="X", state="s", questions={"a": qs["a"]}); got = "NO EXCEPTION"
        msg = ""
    except Exception as e:
        got = type(e).__name__; msg = "".join(traceback.format_exception(e)) + repr(e) + repr(mm)
    print(f"{label}: {got} (want {exc}) calls={len(calls)} sleeps={sleeps} key_leak={KEY in msg}")
expect("401", lambda n: httpx.Response(401, json={"detail": f"bad key {KEY}"}), "DecisionUnavailable")
expect("400 too long", lambda n: httpx.Response(400, json={"detail": {"error": "max_tokens_exceeded"}}), "DecisionError")
expect("422", lambda n: httpx.Response(422, json={"detail": [{"loc": ["questions"], "msg": "bad", "type": "x"}]}), "DecisionError")
expect("429 then ok", lambda n: httpx.Response(429, headers={"retry-after": "2"}) if n < 3 else ok_handler(httpx.Request("POST", "https://x", json={"questions": {"a": {"type": "noul"}}})), "NO EXCEPTION")
expect("529 forever", lambda n: httpx.Response(529), "DecisionUnavailable")
expect("garbage 200", lambda n: httpx.Response(200, json={"model": "jev-1.16.0", "answers": {"a": {"type": "noul", "noul": 1.7}}, "usage": {"input_tokens": 1, "output_tokens": 1}}), "DecisionError")
expect("wrong key back", lambda n: httpx.Response(200, json={"model": "jev-1.16.0", "answers": {"zzz": {"type": "noul", "noul": 0.5}}, "usage": {"input_tokens": 1, "output_tokens": 1}}), "DecisionError")
def boom(n): raise httpx.ConnectError("down")
expect("connect error", boom, "DecisionUnavailable")
for alias in ("jev-latest", "jev-preview"):
    try: JevDecisionModel(api_key=KEY, model=alias); print(alias, "ACCEPTED (bad)")
    except Exception as e: print(alias, "refused:", type(e).__name__)
# factory: default backend, jev without key, no silent fallback
s = load_settings(use_dotenv=False, env={})
print("default backend:", s.decision.backend, "| jev model:", s.decision.jev_model, "| key on settings:", "TYPESAFE" in s.model_dump_json().upper() and "api_key" in s.model_dump_json().lower())
s2 = load_settings(use_dotenv=False, env={"AGENTZ_DECISION_BACKEND": "jev"})
try: build_decision_model(s2, llm=None, env={}); print("jev no key: BUILT (bad)")
except Exception as e: print("jev no key:", type(e).__name__, "-", str(e)[:110])
# cascade blindness
got = {}
def weak(state, questions): return {k: {"yes": 0.55} for k in questions}
def strong(state, questions): got["state"] = state; got["q"] = questions; return {k: {"yes": 0.97} for k in questions}
c = CascadeDecisionModel(StubDecisionModel({"grounding": weak}), StubDecisionModel({"grounding": strong}), yes_at=0.7, no_at=0.3, min_confidence=0.5)
rr = c.ask(purpose="grounding", case_id="X", state="the state", questions={"a": qs["a"]})
print("cascade answer p_yes:", rr.answers["a"].probabilities["yes"], "| fallback saw state:", got["state"], "| stats:", c.stats)
