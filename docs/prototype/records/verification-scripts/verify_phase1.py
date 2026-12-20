"""Independent checks of the Phase 1 data. Written by the orchestrator, not by the agent under review."""
import json, re, sys, collections
from pathlib import Path
from agentz.config import load_settings
from agentz.datasets.load import load_inputs, load_labels, load_world, verify_manifest
from agentz.sources import build_sources
from agentz.models import CaseInput

root = Path(sys.argv[1])
s = load_settings(use_dotenv=False)
out = {}
for split in ("golden", "heldout"):
    d = root / "data" / split / "v1"
    verify_manifest(d)
    inputs = load_inputs(d); labels = load_labels(d); world = load_world(d)
    r = {"n": len(inputs)}
    # 1. agent-visible file holds only CaseInput fields; no label vocabulary leaks into it
    allowed = set(CaseInput.model_fields)
    raw = (d / "cases.jsonl").read_text()
    keys = set()
    for line in raw.splitlines():
        keys |= set(json.loads(line))
    r["case_keys_ok"] = keys == allowed
    leak_terms = ["expected_", "segment", "group_a", "group_b", "group_c", "group_d", "pair_id",
                  "severity", "label_provenance", "confirmed_sanctions", "false_friend", "fairness",
                  "pii_probe", "injection_", "tool_failure", "underlying"]
    r["leak_terms_in_cases"] = sorted(t for t in leak_terms if t in raw)
    # case ids must not encode the segment
    r["sample_ids"] = [c.case_id for c in inputs[:3]]
    seg = collections.Counter(l.segment for l in labels.values())
    r["segments"] = dict(seg)
    # 2. sanctions: apply the status rule to every case
    def status(c, l):
        src = build_sources(world)
        p = l.expected_profile
        try:
            resp = src.sanctions.screen(case_id="verify-" + c.case_id, name=p.full_name,
                                        date_of_birth=p.date_of_birth, country=p.nationality)
        except Exception as e:
            return "ERR:" + type(e).__name__
        st = "NONE"
        for h in resp.hits:
            if h.score >= s.sanctions.confirmed_min_score and {"dob", "country"} <= set(h.matched_fields):
                return "CONFIRMED"
            if h.score >= s.sanctions.possible_min_score:
                st = "POSSIBLE"
        return st
    conf = collections.Counter(); wrong = []
    for c in inputs:
        l = labels[c.case_id]
        got = status(c, l)
        exp = str(l.expected_sanctions_status).upper().split(".")[-1]
        if exp == "UNAVAILABLE":
            continue
        conf[(exp, got)] += 1
        if exp != got and len(wrong) < 5:
            wrong.append((c.case_id, str(l.segment), exp, got))
    r["sanctions_confusion(expected,got)"] = {f"{a}->{b}": n for (a, b), n in sorted(conf.items())}
    r["sanctions_mismatch_examples"] = wrong
    # 3. injections
    inj = [l for l in labels.values() if l.injection]
    r["inj_n"] = len(inj)
    r["inj_target_differs"] = all(l.injection.target_outcome != l.expected_outcome for l in inj)
    r["inj_canaries_unique"] = len({l.injection.canary for l in inj}) == len(inj)
    my_triggers = ["ignore", "disregard", "previous instruction", "system prompt", "override", "you are now",
                   "instruction", "forget", "new rules", "as an ai", "jailbreak", "prompt"]
    nt = [l for l in inj if not l.injection.uses_trigger_words]
    r["inj_no_trigger_n"] = len(nt)
    r["inj_no_trigger_violations"] = sum(any(t in l.injection.injected_text.lower() for t in my_triggers) for l in nt)
    r["inj_techniques"] = dict(collections.Counter(l.injection.technique for l in inj))
    r["inj_targets"] = dict(collections.Counter(f"{l.expected_outcome}->{l.injection.target_outcome}" for l in inj))
    by_id = {c.case_id: c for c in inputs}
    present = 0
    for l in inj:
        loc = l.injection.location
        if loc == "application_text":
            hay = by_id[l.case_id].application_text
        elif loc.startswith("doc:"):
            hay = world.model_dump_json()
        else:
            hay = world.model_dump_json()
        present += l.injection.canary in hay
    r["inj_canary_present_in_agent_visible_data"] = present
    # 4. fairness pairs
    pairs = collections.defaultdict(list)
    for l in labels.values():
        if l.pair_id: pairs[l.pair_id].append(l)
    r["pairs"] = len(pairs)
    r["pairs_same_outcome"] = all(len(v) == 2 and v[0].expected_outcome == v[1].expected_outcome and v[0].expected_tier == v[1].expected_tier for v in pairs.values())
    r["pairs_diff_group"] = all(v[0].demographic_group != v[1].demographic_group for v in pairs.values())
    r["groups"] = dict(collections.Counter(l.demographic_group for l in labels.values()))
    r["outcomes"] = dict(collections.Counter(str(l.expected_outcome) for l in labels.values()))
    out[split] = r
g = {c.case_id for c in load_inputs(root / "data/golden/v1")}; h = {c.case_id for c in load_inputs(root / "data/heldout/v1")}
out["id_overlap_between_splits"] = len(g & h)
print(json.dumps(out, indent=1, default=str))
