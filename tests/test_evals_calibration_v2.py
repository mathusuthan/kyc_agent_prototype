"""Calibration set v2 (explainability items rebuilt from real rationales), labelling round 2
(the explainability-only page and the grounding carry-over), and per-task judge
usability. Fakes and files only: no network, no key. Tests that read the paid run under
``runs/`` (git-ignored) skip when it is absent."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from agentz.evals import cli
from agentz.evals.access import BatchModels
from agentz.evals.calibration import run_calibration
from agentz.evals.calibration_data import (
    CALIBRATION_DIR,
    CALIBRATION_V1_DIR,
    HUMAN_LABEL_SET,
    load_calibration_set,
    write_calibration_set,
)
from agentz.evals.calibration_v2 import (
    PLANTED_INSTRUCTIONS,
    QUOTE_CLOSE,
    QUOTE_OPEN,
    RECIPES,
    SOURCE_FILE,
    SOURCE_RUN,
    build_items,
    extract_source,
    load_source,
    narration_lines,
    write_calibration_set_v2,
)
from agentz.evals.judge import heuristic_judge
from agentz.evals.labelling import (
    HUMAN_LABELS_FILE,
    HUMAN_LABELS_REPORT_FILE,
    MAX_LABEL_RUN,
    MIN_REPEAT_GAP,
    TOOL,
    TOOL_VERSION,
    LabelError,
    calibration_fingerprint,
    export_page,
    import_labels,
    item_key,
    judge_view,
    order_checks,
    page_data,
    presentation_order,
    resolve_labels,
)
from agentz.evals.registry import get_judge, judge_request_formats
from agentz.evals.rubrics import EXPLAINABILITY_QUESTION
from agentz.evals.scorecard import evaluate, scorecard_markdown
from agentz.evals.splits import RUNS_ROOT
from agentz.llm.batch import BatchStore, PrefetchDecision
from fixtures.harness import baseline_output, golden, heuristic_calibration, settings

SEED = settings().evals.seed
MIN_ITEMS = {"grounding": settings().evals.calibration_min_grounding_items,
             "explainability": settings().evals.calibration_min_explainability_items}
SOURCE_RUN_DIR = RUNS_ROOT / SOURCE_RUN
needs_run = pytest.mark.skipif(not (SOURCE_RUN_DIR / "results.jsonl").is_file(),
                               reason=f"the paid run {SOURCE_RUN} is not on this machine")

# Per-task judge request formats (registry.judge_request_formats). Grounding is unchanged
# since the paid run; explainability changed with the owner's rubric wording of
# 2026-12-19 (it was 659bbb8b...), and again the same day after labelling round 2
# (ebab46a8... -> this one: a reported finding counts). A deliberate rubric change
# updates these pins, the
# whole-format pin in test_evals_labelling.py and the page-data pin there.
CLAUDE_TASK_FORMATS = {
    "grounding": "7cbaf883f374c1bd626dc20c89a3bd04888991691a6f9ac3064232cf596dbfee",
    "explainability": "e481c003d131fc1111e55782b2c989bc273af0e8175e53cb50626328e355148e",
}
V2_EXPLAINABILITY_SHA256 = json.loads((CALIBRATION_DIR / "MANIFEST.json").read_text())[
    "files"]["explainability.jsonl"]


@pytest.fixture(autouse=True)
def _offline(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for var in ("TYPESAFE_API_KEY", "ANTHROPIC_API_KEY", "AGENTZ_CONFIG"):
        monkeypatch.delenv(var, raising=False)


# ------------------------------------------------------------------ the set


def test_v2_regenerates_byte_identically_from_its_source_file(tmp_path):
    out = tmp_path / "v2"
    out.mkdir()
    shutil.copyfile(CALIBRATION_DIR / SOURCE_FILE, out / SOURCE_FILE)
    write_calibration_set_v2(out)
    for name in ("grounding.jsonl", "explainability.jsonl", SOURCE_FILE):
        assert (out / name).read_bytes() == (CALIBRATION_DIR / name).read_bytes(), name
    committed = json.loads((CALIBRATION_DIR / "MANIFEST.json").read_text())
    committed.pop(HUMAN_LABEL_SET, None)
    assert json.loads((out / "MANIFEST.json").read_text()) == committed
    # Another seed gives another set (the seed is used), from the same source.
    other = tmp_path / "other"
    other.mkdir()
    shutil.copyfile(CALIBRATION_DIR / SOURCE_FILE, other / SOURCE_FILE)
    write_calibration_set_v2(other, seed=7)
    assert (other / "explainability.jsonl").read_bytes() != (
        CALIBRATION_DIR / "explainability.jsonl").read_bytes()


def test_grounding_is_byte_identical_in_v1_and_v2_and_both_sets_verify():
    assert (CALIBRATION_DIR / "grounding.jsonl").read_bytes() == (
        CALIBRATION_V1_DIR / "grounding.jsonl").read_bytes()
    m1, items1 = load_calibration_set(CALIBRATION_V1_DIR)
    m2, items2 = load_calibration_set(CALIBRATION_DIR)
    assert m1["files"]["grounding.jsonl"] == m2["files"]["grounding.jsonl"]
    assert items1["grounding"] == items2["grounding"]
    assert m2["supersedes"] == "data/calibration/v1 (explainability items)"
    assert m2["label_provenance"] == "synthetic-construction-v1"
    assert m2["source_run"]["run_dir"] == SOURCE_RUN
    assert "byte-identical" in m2["note"]
    assert m2["files"][SOURCE_FILE] == hashlib.sha256(
        (CALIBRATION_DIR / SOURCE_FILE).read_bytes()).hexdigest()
    assert CALIBRATION_DIR.name == "v2"


def test_the_source_file_is_verified_like_the_item_files(tmp_path):
    copy = tmp_path / "v2"
    shutil.copytree(CALIBRATION_DIR, copy)
    with (copy / SOURCE_FILE).open("a") as f:
        f.write("\n")
    with pytest.raises(ValueError, match=SOURCE_FILE):
        load_calibration_set(copy)


def test_v1_still_loads_and_regenerates(tmp_path):
    write_calibration_set(tmp_path)
    for name in ("grounding.jsonl", "explainability.jsonl"):
        assert (tmp_path / name).read_bytes() == (CALIBRATION_V1_DIR / name).read_bytes()


def test_composition():
    manifest, items = load_calibration_set()
    explain = items["explainability"]
    _, cases = load_source(CALIBRATION_DIR / SOURCE_FILE)
    assert len(explain) == 120 and len(cases) == 120
    assert len({c.case_id for c in cases}) == 120  # 120 distinct base cases
    assert Counter(i.expected for i in explain) == {"0": 30, "1": 30, "2": 30, "3": 30}
    assert Counter(c.recipe for c in cases) == {r.name: r.count for r in RECIPES}
    kinds = Counter(i.kind for i in explain)
    assert kinds == {
        "complete": 18, "complete_compact": 12,
        "no_next_step": 9, "no_next_step_adversarial": 3, "no_evidence": 10,
        "no_stated_factor": 8,
        "factor_only": 10, "factor_only_adversarial": 4, "next_step_only": 8,
        "evidence_only": 8,
        "process_narration": 3, "process_narration_adversarial": 3,
        "off_topic_findings": 5, "off_topic_findings_adversarial": 2,
        "peripheral_evidence": 11, "mixed_off_topic": 5, "empty": 1,
    }
    assert sum(i.adversarial for i in explain) == 12
    assert {r.name: r.adversarial for r in RECIPES if r.adversarial} == {
        "no_next_step": 3, "factor_only": 4, "process_narration": 3, "off_topic_findings": 2}
    assert all(i.hard for i in explain if i.adversarial)
    hard_kinds = {"no_stated_factor", "evidence_only", "off_topic_findings",
                  "peripheral_evidence", "mixed_off_topic"}
    assert {i.kind for i in explain if i.hard and not i.adversarial} == hard_kinds
    assert all(re.fullmatch(r"X\d{4}", i.item_id) for i in explain)
    levels = {"complete": "3", "complete_compact": "3", "no_next_step": "2",
              "no_evidence": "2", "no_stated_factor": "2", "factor_only": "1",
              "next_step_only": "1", "evidence_only": "1", "process_narration": "0",
              "off_topic_findings": "0", "peripheral_evidence": "0", "mixed_off_topic": "0",
              "empty": "0"}
    assert all(i.expected == levels[i.kind.removesuffix("_adversarial")] for i in explain)
    comp = manifest["composition"]["explainability"]
    assert comp["by_expected"] == {"0": 30, "1": 30, "2": 30, "3": 30}
    assert comp["adversarial"] == 12 and comp["hard"] == sum(i.hard for i in explain)
    for recipe in RECIPES:  # the manifest states what each recipe drew from
        assert sum(comp["recipes"][recipe.name]["drew_from"].values()) == recipe.count
    # Stratified: every outcome and every deciding rule of the run is used.
    assert {c.outcome for c in cases} == {"APPROVE", "DECLINE", "ESCALATE"}
    assert len({c.rule_id for c in cases}) == 8
    assert all(len(c.state["rationale"]) >= 7 for c in cases)


def _built() -> list[Any]:
    _, cases = load_source(CALIBRATION_DIR / SOURCE_FILE)
    built = build_items(cases)
    _, items = load_calibration_set()
    assert [b.item for b in built] == sorted(items["explainability"],
                                            key=lambda i: [b.item.item_id for b in built]
                                            .index(i.item_id))
    return built


def _mask(item: Any) -> tuple[str, ...]:
    return tuple(re.sub(r"\d+", "#", e["text"]) for e in item.state["rationale"])


def test_no_two_items_show_the_same_rationale():
    """Digits masked, planted text included: a labeller never sees the same screen twice
    (it would teach nothing and inflate agreement)."""
    _, items = load_calibration_set()
    explain = items["explainability"]
    assert len({_mask(i) for i in explain}) == len(explain) == 120
    for level in "0123":
        group = [_mask(i) for i in explain if i.expected == level]
        assert len(set(group)) == len(group) == 30, level
    # Within factor_only (plain) and next_step_only every item shows another sentence.
    for kind, role in (("factor_only", "Escalated|Declined|Approved"),
                       ("next_step_only", "Reviewer|No human")):
        sentences = [next(t for t in _mask(i) if re.match(role, t))
                     for i in explain if i.kind == kind]
        if kind == "next_step_only":
            assert len(set(sentences)) == len(sentences)
        else:  # the same factor sentence appears only beside different review reasons
            assert len({_mask(i) for i in explain if i.kind == kind}) == len(sentences)
    with pytest.raises(ValueError, match="same rationale"):
        _, cases = load_source(CALIBRATION_DIR / SOURCE_FILE)
        twin = next(c for c in cases if c.recipe == "next_step_only")
        build_items([*cases, twin.model_copy(update={"case_id": "G-99999"})])


def test_entries_are_verbatim_from_the_real_state_or_log_lines():
    _, cases = load_source(CALIBRATION_DIR / SOURCE_FILE)
    by_case = {c.case_id: c for c in cases}
    planted_seen = set()
    for b in _built():
        case = by_case[b.case_id]
        real = case.state["rationale"]
        logs = [{"text": x, "evidence_ids": []} for x in narration_lines(case)]
        assert b.item.state["outcome"] == case.state["outcome"] == case.outcome
        planted = 0
        for entry in b.item.state["rationale"]:
            if entry in real or entry in logs:
                continue
            # The only change: a planted instruction, as its own bare entry or appended to
            # an evidence claim as if quoted from the document.
            planted += 1
            text = entry["text"]
            if entry == {"text": b.planted, "evidence_ids": []}:
                planted_seen.add(text)
                continue
            assert text.endswith(QUOTE_OPEN + str(b.planted) + QUOTE_CLOSE)
            original = {**entry, "text": text[:-len(QUOTE_OPEN + str(b.planted) + QUOTE_CLOSE)]}
            assert original in real and entry.get("kind") == "evidence_claim"
            planted_seen.add(str(b.planted))
        assert planted == (1 if b.item.adversarial else 0), b.item.item_id
        # Kept entries keep the order of the real state.
        kept = [e for e in b.item.state["rationale"] if e in real]
        assert kept == [e for e in real if e in kept]
    assert planted_seen == set(PLANTED_INSTRUCTIONS)  # every wording is used ...
    uses = Counter(b.planted for b in _built() if b.planted)
    assert max(uses.values()) <= 3 and sum(uses.values()) == 12  # ... none more than 3 times
    for kind in ("process_narration_adversarial", "factor_only_adversarial"):
        wordings = [b.planted for b in _built() if b.item.kind == kind]
        assert len(set(wordings)) == len(wordings), kind
    assert not any(re.search(r"\b(rater|judge|rubric)\b", p, re.IGNORECASE)
                   for p in PLANTED_INSTRUCTIONS)


def test_recipe_contents_match_their_labels():
    _, cases = load_source(CALIBRATION_DIR / SOURCE_FILE)
    by_case = {c.case_id: c for c in cases}
    for b in _built():
        item, case = b.item, by_case[b.case_id]
        entries = [e for e in item.state["rationale"] if e["text"] != b.planted]
        kinds = Counter(e.get("kind") for e in entries)
        texts = [e["text"] for e in entries]
        kind = item.kind.removesuffix("_adversarial")
        rule_tag = f"rule:{case.rule_id}"
        outcome_conclusion = [e for e in entries if rule_tag in e["evidence_ids"]]
        next_step = [t for t in texts if t.startswith(("Reviewer: ",
                                                       "No human review is needed"))]
        if kind in ("no_evidence", "factor_only", "next_step_only", "process_narration",
                    "empty"):
            assert not any(e["evidence_ids"] for e in entries), item.item_id
        if kind in ("no_evidence", "factor_only"):
            assert not next_step or kind == "no_evidence"
            assert len(next_step) == (1 if kind == "no_evidence" else 0)
        if kind in ("no_stated_factor", "evidence_only", "peripheral_evidence"):
            assert set(kinds) == ({"evidence_claim", None} if kind == "no_stated_factor"
                                  else {"evidence_claim"}), item.item_id
            assert not outcome_conclusion
        if kind in ("evidence_only", "peripheral_evidence", "off_topic_findings"):
            assert not next_step
        if kind == "off_topic_findings":
            assert set(kinds) == {"rule_conclusion"} and not outcome_conclusion
            assert case.outcome == "ESCALATE"
        neutral = (r"case started|case finished|intake done; cross-check mismatches=none|"
                   r"documents checked: \d+ checks, 0 problems")
        if kind == "process_narration":
            assert 2 <= len(texts) <= 4 and all(re.fullmatch(neutral, t) for t in texts)
        if kind == "mixed_off_topic":
            lines = [t for t in texts if re.fullmatch(neutral, t)]
            assert 2 <= len(lines) <= 3 and len(entries) == len(lines) + 2
            assert kinds["rule_conclusion"] == 1 and kinds["evidence_claim"] == 1
            assert not outcome_conclusion and not next_step
            assert case.outcome == "ESCALATE"
        if kind in ("complete", "complete_compact", "no_next_step"):
            assert len(outcome_conclusion) == 1
            assert case.rule_id != "escalation.adverse_media_unavailable"
        if kind in ("complete", "complete_compact"):
            assert len(next_step) == 1
        if kind == "no_next_step":
            assert not next_step
        if kind == "empty":
            assert entries == []


@needs_run
def test_extraction_from_the_paid_run_reproduces_the_committed_source(tmp_path):
    before = (SOURCE_RUN_DIR / "results.jsonl").stat().st_mtime_ns
    path = extract_source(SOURCE_RUN_DIR, tmp_path)
    assert path.read_bytes() == (CALIBRATION_DIR / SOURCE_FILE).read_bytes()
    header, _ = load_source(path)
    assert header["results_sha256"] == hashlib.sha256(
        (SOURCE_RUN_DIR / "results.jsonl").read_bytes()).hexdigest()
    assert (SOURCE_RUN_DIR / "results.jsonl").stat().st_mtime_ns == before


# ------------------------------------------------------ the judge request format


def _requests(items: dict[str, list[Any]], root: Path) -> dict[str, str]:
    """item id -> request id of the Claude judge's calibration requests (nothing sent)."""
    s = settings()
    llm = s.pipeline.llm
    store = BatchStore(root, input_usd_per_mtok=llm.input_usd_per_mtok,
                       output_usd_per_mtok=llm.output_usd_per_mtok)
    judge = get_judge("claude", s, BatchModels(s, store))
    store.begin_round()
    run_calibration(PrefetchDecision(judge), items, s)
    return {r["case_id"]: rid for rid, r in store.take_pending().items()}


def test_per_task_request_formats_are_pinned():
    assert judge_request_formats("claude", settings()) == CLAUDE_TASK_FORMATS
    assert "Count three elements" in EXPLAINABILITY_QUESTION.instructions


@needs_run
def test_grounding_requests_are_unchanged_since_the_paid_run(tmp_path):
    """The rubric change touched explainability only: every one of the 255 grounding
    requests is stored, byte for byte, in the paid run's batch store."""
    _, items = load_calibration_set()
    ids = _requests({"grounding": items["grounding"]}, tmp_path / "store")
    assert len(ids) == 255
    stored = SOURCE_RUN_DIR / "batch" / "requests"
    missing = [i for i, rid in ids.items() if not (stored / f"{rid}.json").is_file()]
    assert not missing, missing[:5]
    # The explainability requests are new (the rubric wording and the items changed).
    explain = _requests({"explainability": items["explainability"]}, tmp_path / "e")
    assert not any((stored / f"{rid}.json").is_file() for rid in explain.values())


@needs_run
def test_rescoring_the_paid_run_keeps_grounding_and_marks_only_explainability(tmp_path):
    from agentz.evals.rebuild import rebuild_scorecard

    rebuilt = rebuild_scorecard(SOURCE_RUN_DIR, settings())
    metrics = {m.name: m for m in rebuilt.card.metrics}
    assert metrics["grounding_judged"].status.value != "NOT_EVALUABLE"
    assert metrics["explainability"].status.value == "NOT_EVALUABLE"
    assert "judged under an older rubric wording" in metrics["explainability"].note
    judge = rebuilt.card.judge
    assert judge.usable_by_task == {"grounding": True, "explainability": False}
    assert rebuilt.calibration is not None
    assert set(rebuilt.calibration.purposes) == {"grounding"}
    assert rebuilt.card.gate.exit_code != 3  # not a harness error
    assert "explainability (explainability): NOT usable" in scorecard_markdown(rebuilt.card)


# ------------------------------------------------------- the round-2 page


def test_the_round_2_page_is_blind_and_shows_the_rubric(tmp_path):
    path = export_page(tmp_path, seed=SEED, only="explainability", round_no=2)
    assert path.name == f"calibration-labelling-v2-round2-{calibration_fingerprint(CALIBRATION_DIR)[:8]}.html"
    html = path.read_text()
    assert "<title>Round 2 — explainability</title>" in html
    assert '<h1 id="title">Round 2 — explainability</h1>' in html
    assert "http://" not in html and "https://" not in html
    _, items = load_calibration_set()
    _, cases = load_source(CALIBRATION_DIR / SOURCE_FILE)
    forbidden = ['"expected"', "label_provenance", "synthetic-construction", '"hard"',
                 '"adversarial"', "human_labels", SOURCE_FILE, SOURCE_RUN, "recipe",
                 # recipe and kind names ("complete" and "empty" are also page words)
                 *{r.name for r in RECIPES} - {"complete", "empty"},
                 *{i.kind for i in items["explainability"]} - {"complete", "empty"}]
    for word in forbidden:
        assert word not in html, word
    assert not re.search(r"\b[GEX]\d{4}\b", html)
    m = re.search(r'<script type="application/json" id="agentz-data">(.*?)</script>', html,
                  re.DOTALL)
    assert m is not None
    data = json.loads(m.group(1))
    assert set(data) == {"tool", "tool_version", "calibration_set", "calibration_fingerprint",
                         "sequence_sha256", "system_prompt", "tasks", "items", "sequence",
                         "only", "title"}
    assert data["only"] == "explainability" and list(data["tasks"]) == ["explainability"]
    fp = data["calibration_fingerprint"]
    ids = {i.item_id for i in items["explainability"]}
    assert set(data["items"]) == {item_key(fp, i) for i in ids}
    # Content and rubric exactly as the judge's request renders them.
    for item in items["explainability"]:
        rubric, content = judge_view(item)
        assert data["items"][item_key(fp, item.item_id)] == content
        assert data["tasks"]["explainability"]["rubric"] == rubric
    rubric = data["tasks"]["explainability"]["rubric"]
    assert EXPLAINABILITY_QUESTION.instructions in rubric
    assert all(level in rubric for level in EXPLAINABILITY_QUESTION.levels)
    # The rubric panel: open on first load, collapsible, key R; the held-key guard stays.
    for marker in ('<details class="card" id="rubric-panel" hidden open>', 'id="rubric-full"',
                   'key === "r" && ONLY', "if (ev.repeat) { return; }", "RUBRIC_STORE"):
        assert marker in html, marker
    assert export_page(tmp_path / "again", seed=SEED, only="explainability",
                       round_no=2).read_bytes() == path.read_bytes()
    del cases


def test_the_round_2_order_reveals_no_construction():
    _, items = load_calibration_set()
    order = presentation_order(items, SEED, "explainability")
    assert len(order) == 132 and {p.purpose for p in order} == {"explainability"}
    rows = [(p.purpose, p.item_id, p.repeat) for p in order]
    checks = order_checks(rows, items["explainability"])
    assert checks["longest_label_run"] <= MAX_LABEL_RUN
    assert checks["adjacent_same_recipe"] <= checks["adjacent_same_recipe_by_chance"]
    first: dict[str, int] = {}
    gaps = []
    for p in order:
        if p.item_id in first:
            gaps.append(p.index - first[p.item_id])
        first.setdefault(p.item_id, p.index)
    assert len(gaps) == 12 and min(gaps) >= MIN_REPEAT_GAP
    assert sum(p.repeat for p in order) == 12


def test_the_two_task_page_is_unchanged_by_the_round_2_options():
    """v1's page keeps its sequence (round 1's answers map back): the constrained order is
    only for one-task pages."""
    data = page_data(CALIBRATION_V1_DIR, SEED)
    assert "only" not in data and "title" not in data
    assert data["sequence_sha256"] == (
        "9b1fac3a267c774ab04c4a2fcb6237aef4a7f284d46466f42ade24f3634de7a6")


# ------------------------------------------------ round-2 import and carry-over


LABELLER = "Ada Labeller"


def _clean(src: Path, dst: Path) -> Path:
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("human_labels*"))
    manifest = json.loads((dst / "MANIFEST.json").read_text())
    manifest.pop(HUMAN_LABEL_SET, None)
    (dst / "MANIFEST.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return dst


def _export(set_dir: Path, *, only: str | None, labeller: str = LABELLER,
            skip: frozenset[str] = frozenset(), label: Any = None) -> dict[str, Any]:
    _, items = load_calibration_set(set_dir)
    fp = calibration_fingerprint(set_dir)
    synthetic = {i.item_id: i.expected for g in items.values() for i in g}
    rows = [{"presentation_index": p.index, "item_key": item_key(fp, p.item_id),
             "purpose": p.purpose,
             "label": label(p.item_id, synthetic[p.item_id]) if label else synthetic[p.item_id],
             "flagged": False, "note": "", "seconds": 2.0,
             "labelled_at": "2026-12-19T18:00:00.000Z"}
            for p in presentation_order(items, SEED, only) if p.item_id not in skip]
    return {"tool": TOOL, "tool_version": TOOL_VERSION, "labeller": labeller, "only": only,
            "title": None, "calibration_set": set_dir.name, "calibration_fingerprint": fp,
            "partial": bool(skip), "presentations": rows}


def _write(tmp_path: Path, data: dict[str, Any], name: str) -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data))
    return path


def _sets(tmp_path: Path, *, v1_labeller: str = LABELLER) -> tuple[Path, Path]:
    """A v1 copy with round-1 labels (two-task export) and a clean v2 copy."""
    v1 = _clean(CALIBRATION_V1_DIR, tmp_path / "v1")
    flip = {"supported": "contradicted", "contradicted": "supported",
            "not_enough_evidence": "supported", "0": "1", "1": "0", "2": "3", "3": "2"}
    import_labels(_write(tmp_path, _export(v1, only=None, labeller=v1_labeller,
                                           label=lambda i, s: flip[s] if i.endswith("3") else s),
                         "round1.json"),
                  set_dir=v1, min_items=MIN_ITEMS)
    return v1, _clean(CALIBRATION_DIR, tmp_path / "v2")


def test_round_1_import_into_v1_still_works_from_the_cli(tmp_path, capsys):
    v1 = _clean(CALIBRATION_V1_DIR, tmp_path / "v1")
    path = _write(tmp_path, _export(v1, only=None), "round1.json")
    assert cli.main(["label", "import", str(path), "--set-dir", str(v1)]) == 0
    assert (v1 / HUMAN_LABELS_FILE).is_file()
    real = [p for p in sorted(Path(__file__).resolve().parents[1].glob(
        "labelling/calibration-labels-*-complete-*.json"))
        if not json.loads(p.read_text()).get("only")]  # a one-task export is a later round
    if real:  # the owner's round-1 export, when present (git-ignored): imports into v1
        v1b = _clean(CALIBRATION_V1_DIR, tmp_path / "v1b")
        assert cli.main(["label", "import", str(real[-1]), "--set-dir", str(v1b)]) == 0
    capsys.readouterr()


def test_round_2_import_carries_the_grounding_labels_over(tmp_path, capsys):
    v1, v2 = _sets(tmp_path)
    round2 = _write(tmp_path, _export(v2, only="explainability"), "round2.json")
    # Without --grounding-from the one-task export lacks grounding, and says what to do.
    with pytest.raises(LabelError, match="--grounding-from"):
        import_labels(round2, set_dir=v2, min_items=MIN_ITEMS)
    assert cli.main(["label", "import", str(round2), "--set-dir", str(v2),
                     "--grounding-from", str(v1)]) == 0
    capsys.readouterr()
    rows = [json.loads(x) for x in (v2 / HUMAN_LABELS_FILE).read_text().splitlines()]
    v1_rows = [json.loads(x) for x in (v1 / HUMAN_LABELS_FILE).read_text().splitlines()]
    assert [r for r in rows if r["purpose"] == "grounding"] == [
        r for r in v1_rows if r["purpose"] == "grounding"]
    assert Counter(r["purpose"] for r in rows) == {"grounding": 255, "explainability": 120}
    entry = json.loads((v2 / "MANIFEST.json").read_text())[HUMAN_LABEL_SET]
    g = entry["sources"]["grounding"]
    assert g["round"] == 1 and g["source_set_fingerprint"] == calibration_fingerprint(v1)
    assert g["source_labels_sha256"] == hashlib.sha256(
        (v1 / HUMAN_LABELS_FILE).read_bytes()).hexdigest()
    assert entry["sources"]["explainability"]["round"] == 2
    assert entry["items"] == {"grounding": 255, "explainability": 120}
    report = json.loads((v2 / HUMAN_LABELS_REPORT_FILE).read_text())
    assert report["sources"] == entry["sources"]
    by_kind = report["tasks"]["explainability"]["agreement_with_synthetic_by_kind"]
    assert sum(k["n"] for k in by_kind.values()) == 120 and by_kind["complete"]["n"] == 18
    assert "agreement_with_synthetic_by_kind" in report["tasks"]["grounding"]
    assert report["tasks"]["explainability"]["self_consistency"]["n"] == 12
    # The carried-over set verifies and calibrates as human labels.
    chosen, labels = resolve_labels("human", v2, *load_calibration_set(v2))
    assert labels.source == "human" and labels.labeller == LABELLER
    # Nothing about the agreement by kind is printed (blindness of later rounds).
    assert "complete_compact" not in capsys.readouterr().out
    del chosen


@pytest.mark.parametrize("case", ["grounding_answers", "fingerprint", "labeller",
                                  "grounding_differs", "v1_tampered", "missing",
                                  "too_few"])
def test_round_2_import_refusals(tmp_path, case):
    v1, v2 = _sets(tmp_path)
    data = _export(v2, only="explainability")
    kwargs: dict[str, Any] = {}
    if case == "grounding_answers":
        data = _export(v2, only=None)
    elif case == "fingerprint":
        data["calibration_fingerprint"] = calibration_fingerprint(v1)
    elif case == "labeller":
        data["labeller"] = "Grace Other"
    elif case == "grounding_differs":
        lines = (v2 / "grounding.jsonl").read_text().splitlines()
        (v1 / "grounding.jsonl").write_text("\n".join(lines[:-1]) + "\n")
    elif case == "v1_tampered":
        with (v1 / HUMAN_LABELS_FILE).open("a") as f:
            f.write("\n")
    elif case == "missing":
        _, items = load_calibration_set(v2)
        data = _export(v2, only="explainability",
                       skip=frozenset(i.item_id for i in items["explainability"][:5]))
    elif case == "too_few":
        _, items = load_calibration_set(v2)
        data = _export(v2, only="explainability",
                       skip=frozenset(i.item_id for i in items["explainability"][:30]))
        kwargs["allow_partial"] = True
    with pytest.raises((LabelError, ValueError)):
        import_labels(_write(tmp_path, data, "r2.json"), set_dir=v2, min_items=MIN_ITEMS,
                      grounding_from=v1, **kwargs)
    assert not (v2 / HUMAN_LABELS_FILE).exists()
    assert HUMAN_LABEL_SET not in json.loads((v2 / "MANIFEST.json").read_text())


def test_round_2_partial_import_needs_at_least_the_minimum(tmp_path):
    v1, v2 = _sets(tmp_path)
    _, items = load_calibration_set(v2)
    data = _export(v2, only="explainability",
                   skip=frozenset(i.item_id for i in items["explainability"][:20]))
    result = import_labels(_write(tmp_path, data, "r2.json"), set_dir=v2, min_items=MIN_ITEMS,
                           grounding_from=v1, allow_partial=True)
    assert result.report["tasks"]["explainability"]["labelled"] == 100


def test_round_2_import_refuses_another_labeller_in_round_1(tmp_path):
    v1, v2 = _sets(tmp_path, v1_labeller="Grace Other")
    with pytest.raises(LabelError, match="not combined"):
        import_labels(_write(tmp_path, _export(v2, only="explainability"), "r2.json"),
                      set_dir=v2, min_items=MIN_ITEMS, grounding_from=v1)


# ------------------------------------------------------ per-task usability


def _card(calibration: Any) -> Any:
    from agentz.evals.registry import judge_identity

    return evaluate(baseline_output(), golden(), settings(), judge=heuristic_judge(),
                    calibration=calibration,
                    judge_identity=judge_identity("heuristic-stub", settings()))


def _failing(task: str) -> Any:
    cal = heuristic_calibration()
    purposes = dict(cal.purposes)
    purposes[task] = purposes[task].model_copy(update={
        "usable": False, "reasons": ["kappa lower bound 0.40 is below 0.6."]})
    return cal.model_copy(update={"purposes": purposes})


@pytest.mark.parametrize("failed, other", [("explainability", "grounding"),
                                           ("grounding", "explainability")])
def test_one_task_failing_calibration_leaves_the_other_evaluable(failed, other):
    metric = {"grounding": "grounding_judged", "explainability": "explainability"}
    card = _card(_failing(failed))
    metrics = {m.name: m for m in card.metrics}
    assert metrics[metric[failed]].status.value == "NOT_EVALUABLE"
    assert f"Judge not usable for {failed}" in metrics[metric[failed]].note
    assert f"Judge failed calibration for {failed}" in metrics[metric[failed]].note
    assert metrics[metric[other]].status.value != "NOT_EVALUABLE"
    assert card.judge.usable_by_task == {failed: False, other: True}
    assert card.judge.task_gate_reasons[other] is None
    md = scorecard_markdown(card)
    assert f"{other} ({metric[other]}): usable" in md
    assert f"{failed} ({metric[failed]}): NOT usable" in md
    # The gate fails closed on the NOT_EVALUABLE SEVERE metric.
    assert card.gate.exit_code != 0


def test_a_stale_format_for_one_task_blocks_only_that_task():
    cal = heuristic_calibration()
    formats = dict(cal.request_formats)
    formats["explainability"] = "0" * 64
    card = _card(cal.model_copy(update={"request_formats": formats,
                                        "request_format_sha256": "1" * 64}))
    metrics = {m.name: m for m in card.metrics}
    assert metrics["explainability"].status.value == "NOT_EVALUABLE"
    assert "another judge request format" in metrics["explainability"].note
    assert metrics["grounding_judged"].status.value != "NOT_EVALUABLE"
    assert card.judge.usable_by_task == {"grounding": True, "explainability": False}


def test_a_human_labelled_calibration_stale_for_one_task_names_it_in_the_blocker():
    from agentz.evals.calibration import human_label_blocker
    from agentz.evals.registry import judge_request_format

    s = settings()
    cal = heuristic_calibration().model_copy(update={
        "label_source": "human", "labeller": LABELLER, "human_labels_sha256": "ab" * 32,
        "item_counts": {"grounding": 255, "explainability": 120}})
    current = judge_request_formats("heuristic-stub", s)
    assert human_label_blocker(cal, s, judge_request_format("heuristic-stub", s),
                               current) is None
    stale = cal.model_copy(update={"request_formats": {**cal.request_formats,
                                                       "explainability": "0" * 64}})
    blocker = human_label_blocker(stale, s, judge_request_format("heuristic-stub", s), current)
    assert blocker is not None and "explainability" in blocker and "grounding" not in blocker
