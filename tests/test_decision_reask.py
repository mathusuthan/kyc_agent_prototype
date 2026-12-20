"""The Claude judge's reply schema, strict validation and the one bounded re-ask.

The failure shapes are the ones the paid run of 2026-12-19
(``golden-pipeline-claude-batch-all-5fceecaf-1fd5aab2``, batch round 4) stored: 16 empty
probability lists under ``verdict``, 2 under an invented ``verdict_placeholder``, and 1
placeholder written before a thinking block that ran to ``max_tokens``.
"""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agentz.config import load_settings
from agentz.decision import ClaudeDecisionModel, Score, YesNo
from agentz.decision.claude import SYSTEM_PROMPT, reply_model
from agentz.decision.types import labels_for
from agentz.evals.judge import ask_judge
from agentz.evals.plan import plan_paid_run
from agentz.evals.rubrics import EXPLAINABILITY_QUESTION, GROUNDING_QUESTION, QUESTION_ID
from agentz.evals.splits import RUNS_ROOT, load_split
from agentz.llm.batch import (
    BatchDriver,
    BatchError,
    BatchLLM,
    BatchStore,
    PrefetchDecision,
    ReuseSource,
    SpendRefused,
    canonical_json,
)
from batch_fakes import FakeAnthropic, FakeBatches, reply
from test_llm_anthropic import make, msg, text

SETTINGS = load_settings(use_dotenv=False)
MODEL = "claude-opus-5-5"

EMPTY = '{"answers":[{"probabilities":[],"question_id":"verdict"}]}'
INVENTED = '{"answers":[{"probabilities":[],"question_id":"verdict_placeholder"}]}'
PLACEHOLDER = '{"answers":[{"probabilities":[],"question_id":"x"}]}'
VALID = json.dumps({"answers": {QUESTION_ID: {
    "supported": 0.96, "contradicted": 0.02, "not_enough_evidence": 0.02}}})


def thinking(t: str) -> SimpleNamespace:
    return SimpleNamespace(type="thinking", thinking=t, signature="sig")


STORED_FAILURES = {
    "empty list": msg([text(EMPTY)], out=31),
    "invented question id": msg([text(INVENTED)], out=32),
    "placeholder then thinking to max_tokens": msg(
        [text(PLACEHOLDER), thinking("Let me look at the evidence...")], stop="max_tokens",
        out=4096),
}
STATE = {"reason": "The applicant was born on 1980-01-01.",
         "evidence": [{"evidence_id": "doc:1", "text": "Date of birth: 1980-01-01"}]}


# --------------------------------------------------------------------- the schema

UNSUPPORTED = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
               "minLength", "maxLength", "pattern", "maxItems", "uniqueItems", "contains",
               "oneOf", "not", "patternProperties", "minProperties", "maxProperties",
               "propertyNames", "if", "then", "else", "dependentRequired", "$ref", "$defs",
               "anyOf"}


def _walk(node: Any, path: str = "$") -> int:
    """Assert every structured-outputs rule on the schema; return the object count."""
    objects = 0
    if isinstance(node, dict):
        assert not UNSUPPORTED & set(node), (path, UNSUPPORTED & set(node))
        if "minItems" in node:
            assert node["minItems"] in (0, 1), path
        if "additionalProperties" in node:
            assert node["additionalProperties"] is False, path
        if node.get("type") == "object":
            objects += 1
            assert node["additionalProperties"] is False, path
            assert node["required"] == list(node["properties"]), path  # all required
        for key, value in node.items():
            objects += _walk(value, f"{path}.{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            objects += _walk(value, f"{path}[{i}]")
    return objects


@pytest.mark.parametrize("questions", [
    {QUESTION_ID: GROUNDING_QUESTION},  # a choice
    {QUESTION_ID: EXPLAINABILITY_QUESTION},  # a score
    {"same_person": YesNo(instructions="Same person?"),
     "rel": Score(instructions="How relevant?", levels=["none", "some", "full"])},
], ids=["choice", "score", "yes_no and score"])
def test_the_schema_sent_names_every_question_and_label_as_required(questions):
    llm, _ = make([])
    params = llm.structured_params(SYSTEM_PROMPT, "user", reply_model(questions))
    schema = params["output_config"]["format"]["schema"]
    assert _walk(schema) == 2 + len(questions)
    answers = schema["properties"]["answers"]
    assert list(answers["properties"]) == list(questions)
    for qid, question in questions.items():
        labels = answers["properties"][qid]["properties"]
        assert list(labels) == labels_for(question)
        assert all(v == {"type": "number"} for v in labels.values())


# --------------------------------------------------- the stored failures, replayed


def _judge(responses: list[Any]) -> tuple[ClaudeDecisionModel, Any]:
    llm, calls = make(responses, max_tokens=4096, per_case_max_cost_usd=10.0)
    return ClaudeDecisionModel(llm, MODEL), calls


@pytest.mark.parametrize("bad", STORED_FAILURES.values(), ids=STORED_FAILURES.keys())
def test_a_stored_failure_is_reasked_and_accepted_when_the_second_reply_is_valid(bad):
    judge, calls = _judge([bad, msg([text(VALID)], out=120)])
    v = ask_judge(judge, "grounding", "c1", STATE, SETTINGS)
    assert v.status == "evaluated" and v.verdict == "supported"
    assert len(calls.requests) == 2 and calls.requests[0] == calls.requests[1]
    assert v.rejected_replies == 1 and v.reasked is True
    assert v.usage.calls == 2 and v.usage.output_tokens == bad.usage.output_tokens + 120


@pytest.mark.parametrize("bad", STORED_FAILURES.values(), ids=STORED_FAILURES.keys())
def test_a_stored_failure_twice_is_not_evaluated_never_a_verdict(bad):
    judge, calls = _judge([bad, bad])
    v = ask_judge(judge, "grounding", "c1", STATE, SETTINGS)
    assert v.status == "not_evaluated" and v.verdict is None and v.probabilities == {}
    assert len(calls.requests) == 2  # one re-ask, then fail closed
    assert v.rejected_replies == 2 and v.reasked is True
    assert v.usage.calls == 2  # both calls were billed and are counted


def test_a_refusal_is_not_reasked():
    judge, calls = _judge([msg([], stop="refusal", category="cyber")])
    v = ask_judge(judge, "grounding", "c1", STATE, SETTINGS)
    assert v.status == "not_evaluated" and len(calls.requests) == 1
    assert v.rejected_replies == 0 and v.reasked is False


@pytest.mark.parametrize("probs", [
    {"supported": 0.0, "contradicted": 0.0, "not_enough_evidence": 0.0},
    {"supported": -0.2, "contradicted": 0.6, "not_enough_evidence": 0.6},
    {"supported": float("nan"), "contradicted": 0.5, "not_enough_evidence": 0.5},
    {"supported": 0.5, "contradicted": 0.2, "not_enough_evidence": 0.2},
], ids=["all zero", "negative", "NaN", "sum 0.9"])
def test_placeholder_numbers_that_fit_the_schema_are_rejected(probs):
    body = json.dumps({"answers": {QUESTION_ID: probs}})  # json writes NaN as the API could
    judge, calls = _judge([msg([text(body)]), msg([text(body)])])
    v = ask_judge(judge, "grounding", "c1", STATE, SETTINGS)
    assert v.status == "not_evaluated" and v.verdict is None
    assert len(calls.requests) == 2


# ------------------------------------------------------------------- batch mode


def _store(root: Path) -> BatchStore:
    llm = SETTINGS.pipeline.llm
    return BatchStore(root, input_usd_per_mtok=llm.input_usd_per_mtok,
                      output_usd_per_mtok=llm.output_usd_per_mtok)


def _driver(st: BatchStore, fake: FakeBatches, cap: float = 20.0, rounds: int = 40
            ) -> BatchDriver:
    return BatchDriver(st, FakeAnthropic(fake), cap_usd=cap, assumed_output_tokens=100,
                       poll_s=1.0, sleep=lambda _s: None, log=lambda _m: None,
                       max_rounds=rounds)


# Three items in case c1 (so other requests of the case are pending while one is
# re-asked) and one in c2. "BAD" items get a stored failure first; "BAD2" items again.
ITEMS = [("c1", "ok one"), ("c1", "BAD first"), ("c1", "ok two"), ("c2", "BAD2 twice")]


def _outcome() -> Any:
    seen: dict[str, set[str]] = defaultdict(set)

    def outcome(cid: str, params: dict[str, Any], n: int) -> dict[str, Any]:
        body = canonical_json(params)
        seen[body].add(cid)
        reask = len(seen[body]) > 1  # the same request under another request id
        user = params["messages"][0]["content"]
        bad = "BAD2" in user or ("BAD" in user and not reask)
        message = reply(params)
        message["content"] = [{"type": "text", "text": EMPTY if bad else VALID}]
        return {"type": "succeeded", "message": message}

    return outcome


def _ask_items(judge: Any) -> dict[str, Any]:
    return {f"{cid}/{reason}": ask_judge(judge, "grounding", cid,
                                         {**STATE, "reason": reason}, SETTINGS)
            for cid, reason in ITEMS}


def _batch_judge(st: BatchStore) -> ClaudeDecisionModel:
    return ClaudeDecisionModel(BatchLLM(SETTINGS, st, namespace="judge-claude", model=MODEL),
                               MODEL)


def _run(st: BatchStore, fake: FakeBatches, **kw: Any) -> dict[str, Any]:
    judge = _batch_judge(st)
    _driver(st, fake, **kw).run(lambda: _ask_items(PrefetchDecision(judge)), label="judge")
    st.begin_round(final=True)
    return _ask_items(judge)


def test_batch_reask_is_a_new_request_in_a_later_round_and_is_paid_for(tmp_path):
    fake = FakeBatches(outcome=_outcome())
    st = _store(tmp_path / "batch")
    verdicts = _run(st, fake)
    assert len(fake.created) == 2  # the first asks, then the two re-asks
    assert verdicts["c1/ok one"].status == verdicts["c1/ok two"].status == "evaluated"
    reasked = verdicts["c1/BAD first"]
    assert reasked.status == "evaluated" and reasked.rejected_replies == 1
    failed = verdicts["c2/BAD2 twice"]
    assert failed.status == "not_evaluated" and failed.verdict is None
    assert failed.rejected_replies == 2

    ledger = st.ledger()
    first = next(e for e in ledger if e["event"] == "submitting")
    (reask,) = [e for e in ledger if e["event"] == "reask"]
    assert reask["round"] > first["round"]
    assert len(reask["reask_of"]) == 2
    for rid, parent in reask["reask_of"].items():
        assert rid != parent and parent in first["request_ids"] and rid not in first[
            "request_ids"]
        stored = json.loads((st.requests_dir / f"{rid}.json").read_text())
        assert stored["reask_of"] == parent
        assert stored["params"] == json.loads((st.requests_dir / f"{parent}.json").read_text()
                                              )["params"]
    # Every call is paid and counted: 4 first asks + 2 re-asks.
    results = [json.loads(p.read_text()) for p in st.results_dir.glob("*.json")]
    assert len(results) == 6 and max(fake.submissions.values()) == 1
    assert sum(v.usage.calls for v in verdicts.values()) == 6
    assert sum(v.usage.cost_usd for v in verdicts.values()) == pytest.approx(st.spent_usd)

    # Resumed (a new process on the same store): nothing is asked or re-asked again.
    st2 = _store(tmp_path / "batch")
    again = _run(st2, fake)
    assert len(fake.created) == 2
    assert [e["event"] for e in st2.ledger()].count("reask") == 1
    assert {k: (v.status, v.verdict) for k, v in again.items()} == {
        k: (v.status, v.verdict) for k, v in verdicts.items()}


def test_batch_reask_round_is_checked_against_the_cap_first(tmp_path):
    fake = FakeBatches(outcome=_outcome())
    st = _store(tmp_path / "batch")
    with pytest.raises(BatchError, match="pending after 1 rounds"):
        _run(st, fake, rounds=1)  # the first asks only
    assert len(fake.created) == 1
    with pytest.raises(SpendRefused):
        _run(_store(tmp_path / "batch"), fake, cap=st.spent_usd + 1e-9)
    assert len(fake.created) == 1  # the re-ask round was refused before submitting
    events = [e["event"] for e in _store(tmp_path / "batch").ledger()]
    assert events[-1] == "refused" and "reask" not in events
    _run(_store(tmp_path / "batch"), fake)  # a higher cap: the re-asks go out once
    assert len(fake.created) == 2 and max(fake.submissions.values()) == 1


# ------------------------------------------ agent requests are untouched (byte-identical)

SOURCE_RUN = RUNS_ROOT / "golden-pipeline-claude-batch-all-5fceecaf-1fd5aab2"


@pytest.mark.skipif(not (SOURCE_RUN / "batch" / "requests").is_dir(),
                    reason="the paid run of 2026-12-19 is not on this machine")
def test_agent_requests_are_byte_identical_to_the_paid_run():
    """Every INTAKE, ADVERSE_MEDIA and DECISION request of the golden cases, rendered
    offline on the stored answers, has a request id in the paid run's batch store with the
    same JSON. Only the classifier fallback's requests are new (its reply schema changed),
    and a case after such a request is counted new from there (its answer is unknown
    offline)."""
    from agentz.pipeline import build_agent
    from agentz.pipeline.clock import VirtualClock

    jev = load_settings(env={"AGENTZ_DECISION_BACKEND": "jev"}, use_dotenv=False)
    split = load_split()

    def factory(world: Any, llm: Any, decision: Any) -> Any:
        clock = VirtualClock()
        return build_agent(jev, world, llm=llm, decision=decision, clock=clock.now,
                           sleep=clock.sleep)

    plan = plan_paid_run(jev, split=split, cases=split.inputs, agent_factory=factory,
                         judge=None, calibration_items=None, mode="batch", paid_agent=True,
                         paid_judge=False, reuse=ReuseSource(SOURCE_RUN),
                         profile_path=Path("/nonexistent/usage-profile.json"))
    by_name = {c.name: c for c in plan.components}
    n = len(split.inputs)
    assert by_name["agent:INTAKE"].calls == 0 and by_name["agent:INTAKE"].reused_calls == n
    assert by_name["agent:ADVERSE_MEDIA"].calls == 0
    assert by_name["agent:ADVERSE_MEDIA"].reused_calls > n
    classifier = by_name["agent:classifier media_relevance"]
    decision = by_name["agent:DECISION"]
    assert classifier.reused_calls == 0  # new reply schema: never reused
    assert decision.calls == classifier.calls  # only the cases broken by a new classifier call
    assert decision.reused_calls == n - decision.calls
