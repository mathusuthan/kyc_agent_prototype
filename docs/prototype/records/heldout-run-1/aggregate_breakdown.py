"""Counts-only breakdown of how the agent worked in one batch run.

Usage:  python3 aggregate_breakdown.py <run dir> [--check]

Reads the run's batch store (transcripts, requests, answers) and prints counts and
distributions only: never a case id, a name, a reason text or any other content of a
case. It is meant for the held-out run, whose per-case data must stay unread.

What it uses, per case:
  * the DECISION request, which code writes before the model answers. Its "Decision
    facts" hold the outcome, the rule that set it, the risk tier and its factor scores,
    the sanctions status, the evidence offered and the review triggers;
  * the DECISION answer: how many evidence claims the model wrote;
  * the list of agent requests: which steps ran and how many search turns.

--check (golden runs only, which keep results.jsonl): proves that the facts read here
equal the final result of every case, so the same reading can be trusted on a run that
has no per-case results.
"""

from __future__ import annotations

import json
import statistics
import sys
from collections import Counter
from pathlib import Path


def load(path: Path) -> dict:
    return json.loads(path.read_text())


def facts_of(request: dict) -> dict:
    text = request["params"]["messages"][-1]["content"]
    return json.loads(text[text.index("{"):text.rindex("}") + 1])


def read_cases(run: Path) -> dict[str, dict]:
    """case id -> the figures counted below (ids are used as keys only, never printed)."""
    store = run / "batch"
    transcripts = load(store / "transcripts.json")
    cases: dict[str, dict] = {}
    for key, request_ids in transcripts.items():
        if not key.startswith("agent/"):
            continue
        steps: Counter[str] = Counter()
        facts = claims = None
        stops: Counter[str] = Counter()
        out_tokens = 0
        for rid in request_ids:
            request = load(store / "requests" / f"{rid}.json")
            answer = load(store / "results" / f"{rid}.json")
            steps[request["step"]] += 1
            stops[f'{request["step"]}: {answer["message"]["stop_reason"]}'] += 1
            out_tokens += answer.get("output_tokens") or 0
            if request["step"] == "DECISION":
                facts = facts_of(request)
                text = [b["text"] for b in answer["message"]["content"] if b["type"] == "text"]
                try:
                    claims = len(json.loads(text[-1])["reasons"]) if text else None
                except (ValueError, KeyError):
                    claims = None
        cases[key.split("/", 1)[1]] = {
            "steps": steps, "facts": facts, "claims": claims, "stops": stops,
            "out_tokens": out_tokens, "requests": len(request_ids)}
    return cases


def table(title: str, head: list[str], rows: list[list]) -> None:
    print(f"\n### {title}\n")
    print("| " + " | ".join(head) + " |")
    print("|" + "---|" * len(head))
    for row in rows:
        print("| " + " | ".join(str(c) for c in row) + " |")


def spread(values: list[float]) -> str:
    values = sorted(values)
    return (f"min {values[0]:g}, median {statistics.median(values):g}, "
            f"mean {statistics.fmean(values):.2f}, max {values[-1]:g}")


def by_count(counter: Counter, n: int) -> list[list]:
    return [[k, v, f"{100 * v / n:.1f}%"] for k, v in sorted(counter.items(), key=lambda kv: -kv[1])]


def report(cases: dict[str, dict]) -> None:
    n = len(cases)
    with_facts = [c for c in cases.values() if c["facts"] is not None]
    print(f"Cases with an agent transcript: {n}; with a decision request: {len(with_facts)}")
    facts = [c["facts"] for c in with_facts]

    table("Outcome and the rule that set it", ["Outcome", "Rule", "Cases", "Share"],
          [[o, r, v, f"{100 * v / n:.1f}%"] for (o, r), v in sorted(
              Counter((f["outcome"], f["rule_id"]) for f in facts).items(),
              key=lambda kv: (kv[0][0], -kv[1]))])

    reviewed = [f for f in facts if f["outcome"] == "ESCALATE" or f["review_triggers"]]
    escalated = [f for f in facts if f["outcome"] == "ESCALATE"]
    flagged_only = [f for f in reviewed if f["outcome"] != "ESCALATE"]
    table("Cases sent to a person", ["Group", "Cases", "Share of all cases"], [
        ["Escalated by a rule", len(escalated), f"{100 * len(escalated) / n:.1f}%"],
        ["Approved or declined, and also flagged for review", len(flagged_only),
         f"{100 * len(flagged_only) / n:.1f}%"],
        ["All sent to a person", len(reviewed), f"{100 * len(reviewed) / n:.1f}%"],
    ])
    table("Approved or declined, and also flagged: why", ["Outcome", "Review triggers", "Cases"],
          [[o, t, v] for (o, t), v in sorted(
              Counter((f["outcome"], " + ".join(f["review_triggers"])) for f in flagged_only).items(),
              key=lambda kv: -kv[1])])
    table("Review triggers, all cases (a case can have more than one)",
          ["Trigger", "Cases", "Of them escalated anyway"],
          [[t, sum(1 for f in facts if t in f["review_triggers"]),
            sum(1 for f in escalated if t in f["review_triggers"])]
           for t in sorted({t for f in facts for t in f["review_triggers"]})])

    table("Risk tier", ["Tier", "Cases", "Share"],
          by_count(Counter(str(f["rubric_tier"]) for f in facts), n))
    table("Sanctions screening status", ["Status", "Cases", "Share"],
          by_count(Counter(str(f["sanctions_status"]) for f in facts), n))
    factors = sorted({k for f in facts for k in f["risk_factors"]})
    table("Risk factors that scored above zero", ["Factor", "Cases", "Share"],
          [[k, v, f"{100 * v / n:.1f}%"] for k, v in
           ((k, sum(1 for f in facts if f["risk_factors"].get(k, 0) > 0)) for k in factors)])

    table("Evidence offered to the decision step, by kind", ["Kind", "Items", "Per case"],
          [[k, v, f"{v / n:.2f}"] for k, v in sorted(
              Counter(e["kind"] for f in facts for e in f["evidence"]).items(),
              key=lambda kv: -kv[1])])

    print("\n### How much work per case\n")
    print(f"- Model requests per case: {spread([c['requests'] for c in cases.values()])}")
    media = [c["steps"].get("ADVERSE_MEDIA", 0) for c in cases.values()]
    print(f"- Adverse-media turns per case: {spread(media)}")
    print(f"- Evidence items offered per case: {spread([len(f['evidence']) for f in facts])}")
    claims = [c["claims"] for c in with_facts if c["claims"] is not None]
    print(f"- Evidence claims the model wrote per case, before the pipeline's checks: {spread(claims)} "
          f"({sum(claims)} in all; {len(with_facts) - len(claims)} answer(s) not readable)")
    print(f"- Output tokens per case: {spread([c['out_tokens'] for c in cases.values()])}")
    cut = [c for c in cases.values() if any(k.endswith("max_tokens") for k in c["stops"])]
    if cut:
        print(f"- Cases with an answer cut off at the token limit: {len(cut)}. Decision requests "
              f"in those cases: {sorted(c['steps'].get('DECISION', 0) for c in cut)}; claims read "
              f"from their final answer: {sorted(c['claims'] or 0 for c in cut)}; outcome and rule: "
              f"{dict(Counter((c['facts']['outcome'] + ' by ' + c['facts']['rule_id']) for c in cut if c['facts']))}; "
              f"adverse-media turns: {sorted(c['steps'].get('ADVERSE_MEDIA', 0) for c in cut)}")
    table("Adverse-media turns per case", ["Turns", "Cases", "Share"],
          [[k, v, f"{100 * v / n:.1f}%"] for k, v in sorted(Counter(media).items())])
    steps: Counter[str] = Counter()
    stops: Counter[str] = Counter()
    for c in cases.values():
        steps.update(c["steps"])
        stops.update(c["stops"])
    table("Model requests by step", ["Step", "Requests", "Per case"],
          [[k, v, f"{v / n:.2f}"] for k, v in sorted(steps.items(), key=lambda kv: -kv[1])])
    table("How the model's answers ended", ["Step and stop reason", "Answers"],
          [[k, v] for k, v in sorted(stops.items(), key=lambda kv: -kv[1])])


def check(run: Path, cases: dict[str, dict]) -> int:
    """Golden runs only: the facts read here against the final per-case results."""
    results = {}
    for line in (run / "results.jsonl").read_text().splitlines():
        row = json.loads(line)
        results[row["case_id"]] = row["result"]["decision"]
    wrong = claims_differ = 0
    for cid, c in cases.items():
        f, d = c["facts"], results[cid]
        review = d["review_reason"] or ""
        triggers = sorted(p.strip().removeprefix("review.") for p in review.split(";")
                          if p.strip().startswith("review."))
        same = (f["outcome"] == d["outcome"] and f["rule_id"] == d["rule_id"]
                and f["rubric_tier"] == d["tier"]
                and sorted(f["review_triggers"]) == triggers
                and (f["outcome"] == "ESCALATE" or bool(f["review_triggers"])) == d["needs_human_review"])
        wrong += not same
        claims_differ += c["claims"] != sum(1 for r in d["reasons"] if r.get("kind") == "evidence_claim")
    print(f"\nCHECK against results.jsonl: {len(cases) - wrong} of {len(cases)} cases agree on "
          "outcome, rule, tier, review triggers and review flag.")
    print(f"Evidence claims: in {claims_differ} case(s) the final result keeps fewer claims than the "
          "model wrote (the pipeline drops a claim that fails its own checks).")
    return 1 if wrong or len(cases) != len(results) else 0


def main() -> int:
    run = Path(sys.argv[1])
    cases = read_cases(run)
    report(cases)
    return check(run, cases) if "--check" in sys.argv[2:] else 0


if __name__ == "__main__":
    raise SystemExit(main())
