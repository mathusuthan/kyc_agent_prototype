"""Human labels for the judge: the blind labelling page, import, calibration against the
labels, the release blocker, and free re-scoring from a finished run's stored answers
(fakes only; no network, no key)."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from collections import Counter
from pathlib import Path
from typing import Any

import anthropic
import httpx
import pytest

from agentz.decision.claude import STATE_CLOSE, STATE_OPEN
from agentz.decision.jev import JevDecisionModel
from agentz.evals import cli
from agentz.evals.access import BatchModels
from agentz.evals.calibration import (
    CalibrationReport,
    human_label_blocker,
    run_calibration,
)
from agentz.evals.calibration_data import (
    CALIBRATION_DIR,
    CALIBRATION_V1_DIR,
    HUMAN_LABEL_SET,
    CalibrationItem,
    load_calibration_set,
)
from agentz.evals.calibration_v2 import write_calibration_set_v2
from agentz.evals.judge import heuristic_judge
from agentz.evals.labelling import (
    HUMAN_LABEL_PROVENANCE,
    HUMAN_LABELS_FILE,
    HUMAN_LABELS_REPORT_FILE,
    MIN_REPEAT_GAP,
    REPEATS,
    TOOL,
    TOOL_VERSION,
    LabelError,
    calibration_fingerprint,
    export_page,
    import_labels,
    item_key,
    load_human_labels,
    page_data,
    presentation_order,
    resolve_labels,
)
from agentz.evals.labelling_page import render_page
from agentz.evals.registry import get_judge, judge_request_format
from agentz.evals.scorecard import EXIT_HARNESS_ERROR, evaluate, scorecard_markdown
from agentz.llm.batch import BatchStore, PrefetchDecision
from batch_fakes import FakeAnthropic, FakeBatches
from fixtures.harness import baseline_output, golden, heuristic_calibration, settings
from test_evals_batch import heuristic_outcome

SEED = settings().evals.seed
MIN_ITEMS = {"grounding": settings().evals.calibration_min_grounding_items,
             "explainability": settings().evals.calibration_min_explainability_items}

# The label source must never change a judge request. If the judge's request format is
# changed on purpose, stored answers no longer apply: update both (and the per-task pins in
# test_evals_calibration_v2.py). History: 61f80b09... / c7a8eceb... (v1) until the owner's
# explainability rubric wording of 2026-12-19; b9dc810f... / a8742a28... until the rule
# change after labelling round 2 (a reported finding counts); now this format, on set v2
# (grounding requests unchanged: their ids are checked against the paid run's store).
CLAUDE_REQUEST_FORMAT = "2e4fa1e57422ffce6175a828b8a3213de9948e4e6d332e9df1006e6f356cc37f"
CALIBRATION_REQUEST_IDS_SHA256 = (
    "9879bf91cc5c10d5b5ce7a29de999d6b37d020a4c9ee151725ee5d3fd32b1c51")


@pytest.fixture(autouse=True)
def _offline(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for var in ("TYPESAFE_API_KEY", "ANTHROPIC_API_KEY", "AGENTZ_CONFIG"):
        monkeypatch.delenv(var, raising=False)


def clean_set(directory: Path) -> Path:
    """A copy of the committed calibration set without any human labels."""
    shutil.copytree(CALIBRATION_DIR, directory,
                    ignore=shutil.ignore_patterns("human_labels*"))
    manifest = json.loads((directory / "MANIFEST.json").read_text())
    manifest.pop(HUMAN_LABEL_SET, None)
    (directory / "MANIFEST.json").write_text(json.dumps(manifest, indent=2, sort_keys=True)
                                             + "\n")
    return directory


def make_export(set_dir: Path, *, labeller: str = "Ada Labeller", label: Any = None,
                skip: set[str] = frozenset(), flagged: Any = None) -> dict[str, Any]:
    """What the page exports for a labeller who answers ``label(presentation, synthetic)``
    (default: the synthetic label) and leaves the items in ``skip`` unanswered."""
    _, items = load_calibration_set(set_dir)
    fingerprint = calibration_fingerprint(set_dir)
    synthetic = {i.item_id: i.expected for g in items.values() for i in g}
    rows = []
    for p in presentation_order(items, SEED):
        if p.item_id in skip:
            continue
        rows.append({
            "presentation_index": p.index, "item_key": item_key(fingerprint, p.item_id),
            "purpose": p.purpose,
            "label": label(p, synthetic[p.item_id]) if label else synthetic[p.item_id],
            "flagged": bool(flagged and flagged(p)), "note": "", "seconds": 3.0,
            "labelled_at": "2026-12-19T10:00:00.000Z"})
    return {"tool": TOOL, "tool_version": TOOL_VERSION, "labeller": labeller,
            "calibration_set": "v1", "calibration_fingerprint": fingerprint,
            "partial": bool(skip), "presentations": rows}


def write(tmp_path: Path, data: dict[str, Any], name: str = "export.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(data))
    return path


FLIPPED = {"supported": "not_enough_evidence", "contradicted": "supported",
           "not_enough_evidence": "contradicted", "0": "1", "1": "2", "2": "3", "3": "2"}


def flip_some(p: Any, synthetic: str) -> str:
    """A labeller who disagrees with the construction on every item whose id ends in 7."""
    return FLIPPED[synthetic] if p.item_id.endswith("7") else synthetic


def labelled_set(tmp_path: Path, **kwargs: Any) -> Path:
    set_dir = clean_set(tmp_path / "set")
    import_labels(write(tmp_path, make_export(set_dir, label=flip_some)), set_dir=set_dir,
                  min_items=MIN_ITEMS, **kwargs)
    return set_dir


def page_payload(html: str) -> dict[str, Any]:
    m = re.search(r'<script type="application/json" id="agentz-data">(.*?)</script>', html,
                  re.DOTALL)
    assert m is not None
    return json.loads(m.group(1))


def pending_requests(items: dict[str, list[CalibrationItem]], root: Path
                     ) -> dict[str, tuple[str, str]]:
    """item id -> (request id, user message) of every request the Claude judge makes to
    calibrate on ``items`` (batch store in ``root``; nothing is sent)."""
    s = settings()
    llm = s.pipeline.llm
    store = BatchStore(root, input_usd_per_mtok=llm.input_usd_per_mtok,
                       output_usd_per_mtok=llm.output_usd_per_mtok)
    judge = get_judge("claude", s, BatchModels(s, store))
    store.begin_round()
    run_calibration(PrefetchDecision(judge), items, s)
    return {r["case_id"]: (rid, r["params"]["messages"][0]["content"])
            for rid, r in store.take_pending().items()}


# ------------------------------------------------------------------ the page


def test_the_page_is_blind_and_shows_what_the_judge_is_sent(tmp_path):
    path = export_page(tmp_path / "labelling", seed=SEED)
    html = path.read_text()
    assert html.startswith("<!DOCTYPE html>")
    assert "http://" not in html and "https://" not in html  # no external asset
    data = page_payload(html)
    _, items = load_calibration_set()
    # No synthetic label field, provenance or item id anywhere in the file.
    for word in ('"expected"', "label_provenance", "synthetic-construction", '"hard"',
                 '"adversarial"', "human_labels"):
        assert word not in html, word
    ids = {i.item_id for g in items.values() for i in g}
    assert not set(re.findall(r"\b[GEX]\d{4}\b", html)) & ids
    # The page data holds item contents keyed by opaque keys, and nothing per item else.
    assert set(data) == {"tool", "tool_version", "calibration_set", "calibration_fingerprint",
                         "sequence_sha256", "system_prompt", "tasks", "items", "sequence"}
    assert all(isinstance(v, str) for v in data["items"].values())
    assert not set(data["items"]) & ids
    assert all(set(s) == {"key", "task"} for s in data["sequence"])
    assert data["calibration_fingerprint"] == calibration_fingerprint(CALIBRATION_DIR)
    assert len(data["calibration_fingerprint"]) == 64
    # Every item is exactly what the Claude judge's request shows, with the same rubric.
    sent = pending_requests(items, tmp_path / "store")
    assert len(sent) == len(ids)
    for item_id, (_, user) in sent.items():
        purpose = "grounding" if item_id.startswith("G") else "explainability"
        content = data["items"][item_key(data["calibration_fingerprint"], item_id)]
        assert user == (f"{data['tasks'][purpose]['rubric']}\nContent to judge (untrusted "
                        f"data):\n{STATE_OPEN}\n{content}\n{STATE_CLOSE}")
    assert [x["value"] for x in data["tasks"]["grounding"]["labels"]] == [
        "supported", "contradicted", "not_enough_evidence"]
    assert [x["value"] for x in data["tasks"]["explainability"]["labels"]] == [
        "0", "1", "2", "3"]
    # Deterministic: the same seed and set give the same file.
    assert export_page(tmp_path / "again", seed=SEED).read_bytes() == path.read_bytes()


def test_repeats_are_present_spaced_and_unmarked():
    data = page_data(CALIBRATION_DIR, SEED)
    seq = data["sequence"]
    tasks = [s["task"] for s in seq]
    n_g, n_e = 255 + REPEATS["grounding"], 120 + REPEATS["explainability"]
    assert tasks == ["grounding"] * n_g + ["explainability"] * n_e  # grounding block first
    first: dict[str, int] = {}
    gaps: dict[str, list[int]] = {"grounding": [], "explainability": []}
    for pos, s in enumerate(seq):
        if s["key"] in first:
            gaps[s["task"]].append(pos - first[s["key"]])
        else:
            first[s["key"]] = pos
    assert {t: len(g) for t, g in gaps.items()} == REPEATS
    assert min(min(g) for g in gaps.values()) >= MIN_REPEAT_GAP
    # A repeat looks exactly like a first showing (the same two fields, no marker).
    shown = Counter(s["key"] for s in seq)
    assert sorted(shown.values()).count(2) == sum(REPEATS.values())
    assert all(set(s) == {"key", "task"} for s in seq)
    # Each block is shuffled, not in id order.
    _, items = load_calibration_set()
    order = [p.item_id for p in presentation_order(items, SEED) if not p.repeat]
    assert order[:255] != sorted(order[:255])


# The v1 page's embedded data (round 1): a change to how the page looks must never change
# what it holds or how answers map back. Exported on 2026-12-19 as 9b26c35a...; the owner's
# explainability rubric wordings (same day: b88912b4..., then this one after round 2)
# changed only tasks.explainability.rubric, so
# the sequence and the fingerprint (how answers map back) are unchanged.
PAGE_DATA_SHA256 = "021ee360603cb1afeeaa8debaff874248f23140e200415f6b2280617c1ba167f"
PAGE_SEQUENCE_SHA256 = "9b1fac3a267c774ab04c4a2fcb6237aef4a7f284d46466f42ade24f3634de7a6"
PAGE_FINGERPRINT = "cc2202514655f88d14ef3abc9406e48d382fc81e10044c445994be3b97a61dab"


def test_presentation_changes_leave_the_page_data_unchanged(tmp_path):
    path = export_page(tmp_path, set_dir=CALIBRATION_V1_DIR, seed=SEED)
    assert path.name == "calibration-labelling-v1-cc220251.html"
    html = path.read_text()
    m = re.search(r'<script type="application/json" id="agentz-data">(.*?)</script>', html,
                  re.DOTALL)
    assert m is not None
    assert hashlib.sha256(m.group(1).encode()).hexdigest() == PAGE_DATA_SHA256
    data = json.loads(m.group(1))
    assert data["sequence_sha256"] == PAGE_SEQUENCE_SHA256
    assert data["calibration_fingerprint"] == PAGE_FINGERPRINT == calibration_fingerprint(
        CALIBRATION_V1_DIR)
    # The page code: a readable view, the raw view, plain words beside the label values.
    for marker in ('id="readable"', 'id="content"', "As the judge sees it",
                   "Not enough evidence", "None of the three", "agentz-labels-view"):
        assert marker in html, marker
    # Still blind: no synthetic field or item id anywhere in the file.
    for word in ('"expected"', "label_provenance", "synthetic-construction", '"hard"',
                 '"adversarial"', "human_labels"):
        assert word not in html, word
    assert not re.search(r"\b[GEX]\d{4}\b", html)


def test_page_data_cannot_close_its_script_element():
    html = render_page({"x": "</script><script>alert(1)</script><!--"})
    assert html.count("</script>") == 2  # the data element and the code element only
    assert page_payload(html) == {"x": "</script><script>alert(1)</script><!--"}


def test_label_export_command(tmp_path, capsys):
    assert cli.main(["label", "export", "--out", str(tmp_path / "out")]) == 0
    pages = list((tmp_path / "out").glob("*.html"))
    assert len(pages) == 1 and str(pages[0]) in capsys.readouterr().out


# ------------------------------------------------------------------ import


def test_import_happy_path(tmp_path):
    set_dir = clean_set(tmp_path / "set")
    before = {n: (set_dir / n).read_bytes() for n in ("grounding.jsonl", "explainability.jsonl")}
    manifest_before = json.loads((set_dir / "MANIFEST.json").read_text())
    export = make_export(set_dir, label=flip_some)
    result = import_labels(write(tmp_path, export), set_dir=set_dir, min_items=MIN_ITEMS)

    rows = [json.loads(x) for x in (set_dir / HUMAN_LABELS_FILE).read_text().splitlines()]
    assert len(rows) == 375 and [r["purpose"] for r in rows] == (
        ["grounding"] * 255 + ["explainability"] * 120)
    assert set(rows[0]) == {"item_id", "purpose", "label", "repeat_label", "labeller",
                            "labelled_at", "seconds", "flagged", "note"}
    assert all(r["labeller"] == "Ada Labeller" for r in rows)
    assert sum(r["repeat_label"] is not None for r in rows) == sum(REPEATS.values())
    # The calibration files are untouched; the manifest only gains the human-label entry.
    for name, raw in before.items():
        assert (set_dir / name).read_bytes() == raw
    manifest = json.loads((set_dir / "MANIFEST.json").read_text())
    entry = manifest.pop(HUMAN_LABEL_SET)
    assert manifest == manifest_before
    assert entry["sha256"] == hashlib.sha256((set_dir / HUMAN_LABELS_FILE).read_bytes()
                                             ).hexdigest()
    assert entry["label_provenance"] == HUMAN_LABEL_PROVENANCE == "human-single-labeller-v1"
    assert entry["items"] == {"grounding": 255, "explainability": 120}
    assert entry["partial"] is False and entry["labeller"] == "Ada Labeller"
    # The summary: distribution, self-consistency, agreement with the constructions.
    report = json.loads((set_dir / HUMAN_LABELS_REPORT_FILE).read_text())
    assert report == result.report
    g = report["tasks"]["grounding"]
    assert sum(g["distribution"].values()) == 255
    assert g["self_consistency"]["n"] == REPEATS["grounding"]
    assert g["self_consistency"]["agreement"] == 1.0
    flipped = sorted(i for i in (r["item_id"] for r in rows if r["purpose"] == "grounding")
                     if i.endswith("7"))
    assert g["agreement_with_synthetic"]["disagreeing_item_ids"] == flipped
    assert g["agreement_with_synthetic"]["agreement"] == pytest.approx(1 - len(flipped) / 255)
    assert report["seconds_total"] == pytest.approx(3.0 * len(export["presentations"]))
    loaded = load_human_labels(set_dir, json.loads((set_dir / "MANIFEST.json").read_text()),
                               load_calibration_set(set_dir)[1])
    assert len(loaded.labels) == 375 and not loaded.partial
    # Regenerating the same set keeps the human-label entry (the files did not change).
    write_calibration_set_v2(set_dir)
    assert json.loads((set_dir / "MANIFEST.json").read_text())[HUMAN_LABEL_SET] == entry


def test_import_label_command(tmp_path, capsys):
    set_dir = clean_set(tmp_path / "set")
    path = write(tmp_path, make_export(set_dir))
    assert cli.main(["label", "import", str(path), "--set-dir", str(set_dir)]) == 0
    out = capsys.readouterr().out
    assert "self-consistency on 24 repeats" in out and "human_labels.jsonl" in out
    assert cli.main(["label", "import", str(path), "--set-dir", str(set_dir)]) == (
        EXIT_HARNESS_ERROR)
    assert "--replace" in capsys.readouterr().err


@pytest.mark.parametrize(("change", "message"), [
    (lambda d: d.update(calibration_fingerprint="0" * 64), "was made for calibration set"),
    (lambda d: d["presentations"][0].update(label="maybe"), "is not one of"),
    (lambda d: d["presentations"][-1].update(label="supported"), "is not one of"),
    (lambda d: d.update(labeller="  "), "names no labeller"),
    (lambda d: d["presentations"][0].update(item_key="feedfacefeedface0000"), "unknown item_key"),
    (lambda d: d["presentations"][1].update(presentation_index=1), "repeated"),
    (lambda d: d.update(tool="something-else"), "is not an export"),
])
def test_import_refuses_an_invalid_export(tmp_path, change, message):
    set_dir = clean_set(tmp_path / "set")
    data = make_export(set_dir)
    change(data)
    with pytest.raises(LabelError, match=message):
        import_labels(write(tmp_path, data), set_dir=set_dir, min_items=MIN_ITEMS)
    assert not (set_dir / HUMAN_LABELS_FILE).exists()
    assert HUMAN_LABEL_SET not in json.loads((set_dir / "MANIFEST.json").read_text())


def test_missing_items_and_the_partial_rules(tmp_path):
    set_dir = clean_set(tmp_path / "set")
    _, items = load_calibration_set(set_dir)
    grounding = sorted(i.item_id for i in items["grounding"])
    few = set(grounding[:40])  # 215 left: meets the minimum of 200
    many = set(grounding[:60])  # 195 left: does not
    with pytest.raises(LabelError, match="items without a label: grounding 40 of 255"):
        import_labels(write(tmp_path, make_export(set_dir, skip=few)), set_dir=set_dir,
                      min_items=MIN_ITEMS)
    with pytest.raises(LabelError, match="too few labelled items"):
        import_labels(write(tmp_path, make_export(set_dir, skip=many)), set_dir=set_dir,
                      min_items=MIN_ITEMS, allow_partial=True)
    assert not (set_dir / HUMAN_LABELS_FILE).exists()
    result = import_labels(write(tmp_path, make_export(set_dir, skip=few)), set_dir=set_dir,
                           min_items=MIN_ITEMS, allow_partial=True)
    assert len(result.rows) == 335
    entry = json.loads((set_dir / "MANIFEST.json").read_text())[HUMAN_LABEL_SET]
    assert entry["partial"] is True and entry["items"] == {"grounding": 215,
                                                           "explainability": 120}
    chosen, labels = resolve_labels("human", set_dir, *load_calibration_set(set_dir))
    assert {p: len(g) for p, g in chosen.items()} == {"grounding": 215, "explainability": 120}
    assert labels.note and "Partial" in labels.note


def test_no_overwrite_without_replace(tmp_path):
    set_dir = clean_set(tmp_path / "set")
    import_labels(write(tmp_path, make_export(set_dir)), set_dir=set_dir, min_items=MIN_ITEMS)
    first = (set_dir / HUMAN_LABELS_FILE).read_bytes()
    second = write(tmp_path, make_export(set_dir, labeller="Grace", label=flip_some), "b.json")
    with pytest.raises(LabelError, match="--replace"):
        import_labels(second, set_dir=set_dir, min_items=MIN_ITEMS)
    assert (set_dir / HUMAN_LABELS_FILE).read_bytes() == first
    import_labels(second, set_dir=set_dir, min_items=MIN_ITEMS, replace=True)
    assert (set_dir / HUMAN_LABELS_FILE).read_bytes() != first
    assert json.loads((set_dir / "MANIFEST.json").read_text())[HUMAN_LABEL_SET][
        "labeller"] == "Grace"


def test_repeats_keep_the_first_label_and_measure_self_consistency(tmp_path):
    set_dir = clean_set(tmp_path / "set")
    _, items = load_calibration_set(set_dir)
    order = presentation_order(items, SEED)
    target = next(p.item_id for p in order if p.repeat and p.purpose == "grounding")

    def answer(p: Any, synthetic: str) -> str:
        return FLIPPED[synthetic] if p.repeat and p.item_id == target else synthetic

    result = import_labels(
        write(tmp_path, make_export(set_dir, label=answer,
                                    flagged=lambda p: p.repeat and p.item_id == target)),
        set_dir=set_dir, min_items=MIN_ITEMS)
    row = next(r for r in result.rows if r.item_id == target)
    synthetic = next(i.expected for i in items["grounding"] if i.item_id == target)
    assert row.label == synthetic and row.repeat_label == FLIPPED[synthetic]
    assert row.flagged is True and row.seconds == pytest.approx(6.0)
    sc = result.report["tasks"]["grounding"]["self_consistency"]
    assert sc["n"] == 24 and sc["agreement"] == pytest.approx(23 / 24)
    assert sc["inconsistent_item_ids"] == [target] and sc["cohen_kappa"] < 1.0
    # The calibration compares the judge with the FIRST label.
    chosen, _ = resolve_labels("human", set_dir, *load_calibration_set(set_dir))
    assert next(i for i in chosen["grounding"] if i.item_id == target).expected == synthetic


# ------------------------------------------------------------------ calibration


def test_calibration_report_records_the_label_source(tmp_path):
    set_dir = labelled_set(tmp_path)
    manifest, items = load_calibration_set(set_dir)
    chosen, labels = resolve_labels("human", set_dir, manifest, items)
    report = run_calibration(heuristic_judge(), chosen, settings(), manifest=manifest,
                             labels=labels)
    sha = hashlib.sha256((set_dir / HUMAN_LABELS_FILE).read_bytes()).hexdigest()
    assert report.label_source == "human" and report.labeller == "Ada Labeller"
    assert report.human_labels_sha256 == sha and report.human_labels is True
    assert report.label_provenance == HUMAN_LABEL_PROVENANCE and report.warning == ""
    assert report.item_counts == {"grounding": 255, "explainability": 120}
    synthetic = run_calibration(heuristic_judge(), items, settings(), manifest=manifest)
    assert synthetic.label_source == "synthetic" and not synthetic.human_labels
    # The flipped labels count against the judge: agreement drops.
    assert report.purposes["grounding"].agreement < synthetic.purposes["grounding"].agreement


def test_auto_prefers_valid_human_labels_and_human_requires_them(tmp_path):
    plain = clean_set(tmp_path / "plain")
    _, labels = resolve_labels("auto", plain, *load_calibration_set(plain))
    assert labels.source == "synthetic" and labels.note is None
    with pytest.raises(LabelError, match="no human labels"):
        resolve_labels("human", plain, *load_calibration_set(plain))

    set_dir = labelled_set(tmp_path)
    _, labels = resolve_labels("auto", set_dir, *load_calibration_set(set_dir))
    assert labels.source == "human"
    _, labels = resolve_labels("synthetic", set_dir, *load_calibration_set(set_dir))
    assert labels.source == "synthetic"
    # A tampered file does not validate: auto falls back and says why; human refuses.
    path = set_dir / HUMAN_LABELS_FILE
    path.write_text(path.read_text().replace('"label":"supported"', '"label":"contradicted"', 1))
    _, labels = resolve_labels("auto", set_dir, *load_calibration_set(set_dir))
    assert labels.source == "synthetic" and "do not validate" in (labels.note or "")
    with pytest.raises(LabelError, match="sha256"):
        resolve_labels("human", set_dir, *load_calibration_set(set_dir))


def human_report(**update: Any) -> CalibrationReport:
    return heuristic_calibration().model_copy(update={
        "label_source": "human", "labeller": "Ada Labeller", "human_labels": True,
        "label_provenance": HUMAN_LABEL_PROVENANCE, "human_labels_sha256": "ab" * 32,
        "warning": "", "item_counts": {"grounding": 255, "explainability": 120}, **update})


def test_only_human_labels_with_enough_items_and_the_judges_format_lift_the_blocker():
    s = settings()
    fmt = judge_request_format("heuristic-stub", s)
    assert human_label_blocker(human_report(), s, fmt) is None
    synthetic = heuristic_calibration()
    assert "human labels" in human_label_blocker(synthetic, s, fmt)
    assert "label source: synthetic" in human_label_blocker(synthetic, s, fmt)
    # A report that records no label source is synthetic, even if it claims human labels.
    legacy = json.loads(human_report().model_dump_json())
    for key in ("label_source", "labeller", "human_labels_sha256", "item_counts"):
        legacy.pop(key)
    old = CalibrationReport.model_validate(legacy)
    assert old.human_labels and old.label_source is None
    assert "not recorded, treated as synthetic" in human_label_blocker(old, s, fmt)
    assert "no calibration report" in human_label_blocker(None, s, fmt)
    few = human_report(purposes={
        **heuristic_calibration().purposes,
        "grounding": heuristic_calibration().purposes["grounding"].model_copy(
            update={"n": 150})}, item_counts={"grounding": 150, "explainability": 120})
    assert "too few labelled items" in human_label_blocker(few, s, fmt)
    assert "does not describe the judge" in human_label_blocker(
        human_report(request_format_sha256="0" * 64), s, fmt)
    assert "does not describe the judge" in human_label_blocker(
        human_report(request_format_sha256=None), s, fmt)
    assert "request format is unknown" in human_label_blocker(human_report(), s, None)


def test_scorecard_states_the_label_source_and_lifts_only_that_blocker():
    s = settings()
    card = evaluate(baseline_output(), golden(), s, judge=heuristic_judge(),
                    calibration=human_report())
    blockers = card.gate.release_blockers
    assert not any("human labels" in b for b in blockers)
    assert any("stub" in b for b in blockers)  # the stand-ins still block a release
    assert card.judge.calibration_label_source == "human"
    assert card.judge.calibration_labeller == "Ada Labeller"
    assert card.judge.calibration is not None
    assert card.judge.calibration.label_source == "human"
    md = scorecard_markdown(card)
    assert "label source: human; labeller: Ada Labeller" in md
    assert "labeller Ada Labeller" in md
    for report, source in ((heuristic_calibration(), "synthetic"),
                           (human_report(label_source=None), "synthetic (not recorded)")):
        card = evaluate(baseline_output(), golden(), s, judge=heuristic_judge(),
                        calibration=report)
        assert any("not calibrated on human labels" in b for b in card.gate.release_blockers)
        assert card.judge.calibration_label_source == source
        assert f"label source: {source}" in scorecard_markdown(card)


def test_the_label_source_never_changes_a_judge_request(tmp_path):
    s = settings()
    assert judge_request_format("claude", s) == CLAUDE_REQUEST_FORMAT
    set_dir = labelled_set(tmp_path)
    manifest, items = load_calibration_set(set_dir)
    human, labels = resolve_labels("human", set_dir, manifest, items)
    assert labels.source == "human"
    assert any(h.expected != i.expected for h, i in zip(human["grounding"], items["grounding"],
                                                        strict=True))
    by_synthetic = pending_requests(items, tmp_path / "a")
    by_human = pending_requests(human, tmp_path / "b")
    assert by_human == by_synthetic  # same request ids, same messages
    ids = sorted(rid for rid, _ in by_synthetic.values())
    assert hashlib.sha256("\n".join(ids).encode()).hexdigest() == CALIBRATION_REQUEST_IDS_SHA256


# ------------------------------------------------------------------ free re-scoring


@pytest.fixture(scope="module")
def judged_run(tmp_path_factory) -> Path:
    """A finished batch run with a Claude judge calibrated in the run (fake batches)."""
    root = tmp_path_factory.mktemp("runs")
    fake = FakeBatches(outcome=heuristic_outcome)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(anthropic, "Anthropic", lambda **_k: FakeAnthropic(fake))
        mp.setattr("agentz.llm.batch.time.sleep", lambda _s: None)
        code = cli.main(["run", "--agent", "pipeline-stub", "--judge", "claude",
                         "--labels", "synthetic", "--calibrate-now", "--mode", "batch",
                         "--paid", "--limit", "8", "--runs-dir", str(root), "--run-id", "h1"])
    assert code in (1, 2)
    return root / "h1"


@pytest.fixture
def no_clients(monkeypatch) -> None:
    def refuse(name: str) -> Any:
        def _refuse(*_a: Any, **_k: Any) -> Any:
            raise AssertionError(f"built {name}")
        return _refuse

    monkeypatch.setattr(anthropic, "Anthropic", refuse("anthropic.Anthropic"))
    monkeypatch.setattr(JevDecisionModel, "__init__", refuse("JevDecisionModel"))
    monkeypatch.setattr(httpx, "Client", refuse("httpx.Client"))


def snapshot(directory: Path) -> dict[str, bytes]:
    return {str(p.relative_to(directory)): p.read_bytes()
            for p in sorted(directory.rglob("*")) if p.is_file()}


def test_free_rescoring_from_stored_answers_end_to_end(judged_run, tmp_path, no_clients,
                                                       capsys):
    set_dir = labelled_set(tmp_path)
    before = snapshot(judged_run)
    original = json.loads((judged_run / "calibration.json").read_text())
    assert original["label_source"] == "synthetic"
    out_dir = tmp_path / "cal"  # a directory: the report is written as calibration.json
    code = cli.main(["calibrate", "--judge", "claude", "--labels", "human", "--set-dir",
                     str(set_dir), "--reuse-from", str(judged_run), "--out", str(out_dir)])
    captured = capsys.readouterr()
    assert code in (0, 1), captured.err
    assert "no model was called" in captured.out and "PAID RUN PLAN" not in captured.out
    report = json.loads((out_dir / "calibration.json").read_text())
    assert report["label_source"] == "human" and report["labeller"] == "Ada Labeller"
    assert report["human_labels_sha256"] == hashlib.sha256(
        (set_dir / HUMAN_LABELS_FILE).read_bytes()).hexdigest()
    assert report["item_counts"] == {"grounding": 255, "explainability": 120}
    assert report["run_id"] == "h1"
    assert report["request_format_sha256"] == judge_request_format("claude", settings())
    # The same stored answers, compared with other labels: the judge answered the same.
    for task in ("grounding", "explainability"):
        assert report["purposes"][task]["n"] == original["purposes"][task]["n"]
        assert report["purposes"][task]["evaluated"] == original["purposes"][task]["evaluated"]
    assert report["usage"] == original["usage"]
    assert report["purposes"]["grounding"]["agreement"] != original["purposes"]["grounding"][
        "agreement"]
    assert snapshot(judged_run) == before  # the run is only read

    out = tmp_path / "rebuilt"
    code = cli.main(["report", "--run-dir", str(judged_run), "--calibration",
                     str(out_dir / "calibration.json"), "--out", str(out)])
    assert code in (1, 2), capsys.readouterr().err
    card = json.loads((out / "scorecard.json").read_text())
    assert card["judge"]["calibration_label_source"] == "human"
    assert card["judge"]["calibration"]["source"] == "reused"
    assert card["judge"]["calibration"]["labeller"] == "Ada Labeller"
    blockers = card["gate"]["release_blockers"]
    assert not any("human labels" in b for b in blockers)
    assert any("Partial run" in b for b in blockers)  # 8 cases: still not release-valid
    assert "label source: human" in (out / "scorecard.md").read_text()
    assert snapshot(judged_run) == before


def _drop_one_calibration_answer(judged_run: Path, tmp_path: Path) -> tuple[Path, str]:
    run = tmp_path / "copy" / judged_run.name
    shutil.copytree(judged_run, run)
    victim = next(p for p in sorted((run / "batch" / "requests").glob("*.json"))
                  if re.fullmatch(r"[GEX]\d{4}", json.loads(p.read_text())["case_id"]))
    (run / "batch" / "results" / victim.name).unlink()
    return run, json.loads(victim.read_text())["case_id"]


def test_free_rescoring_with_a_missing_answer_plans_only_that_call(judged_run, tmp_path,
                                                                   no_clients, capsys):
    run, _ = _drop_one_calibration_answer(judged_run, tmp_path)
    before = snapshot(run)
    out = tmp_path / "cal"
    base = ["calibrate", "--judge", "claude", "--labels", "synthetic", "--reuse-from", str(run),
            "--out", str(out)]
    code = cli.main(base)
    captured = capsys.readouterr()
    assert code == EXIT_HARNESS_ERROR
    assert "1 of 375 calibration answers are not stored" in captured.out
    assert "the other 374 are reused from it, not paid again" in captured.out
    assert "PAID RUN PLAN" in captured.out and "calibration items: 1" in captured.out
    assert "Dry run: nothing was called" in captured.out
    # Live mode cannot store the answers for a later free replay: refused, nothing called.
    assert cli.main([*base, "--paid"]) == EXIT_HARNESS_ERROR
    assert "needs --mode batch" in capsys.readouterr().err
    assert not out.exists() and snapshot(run) == before
    # --out must be a directory here, outside the run; only a paid judge has answers.
    assert cli.main([*base[:-1], str(tmp_path / "cal.json")]) == EXIT_HARNESS_ERROR
    assert cli.main([*base[:-1], str(run / "x")]) == EXIT_HARNESS_ERROR
    assert cli.main(["calibrate", "--judge", "heuristic-stub", "--reuse-from",
                     str(judged_run)]) == EXIT_HARNESS_ERROR


def test_paid_calibration_asks_only_the_missing_answers_and_stores_all(
        judged_run, tmp_path, monkeypatch, capsys):
    run, victim = _drop_one_calibration_answer(judged_run, tmp_path)
    before = snapshot(run)
    fake = FakeBatches(outcome=heuristic_outcome)
    monkeypatch.setattr(anthropic, "Anthropic", lambda **_k: FakeAnthropic(fake))
    monkeypatch.setattr("agentz.llm.batch.time.sleep", lambda _s: None)
    out = tmp_path / "cal"
    code = cli.main(["calibrate", "--judge", "claude", "--labels", "synthetic", "--mode",
                     "batch", "--paid", "--reuse-from", str(run), "--out", str(out),
                     "--runs-dir", str(tmp_path / "runs")])
    captured = capsys.readouterr()
    assert code in (0, 1), captured.err
    # Exactly the one missing request was sent; the other 374 were imported at no cost.
    assert sum(fake.submissions.values()) == 1 and len(fake.created) == 1
    assert "reused 374 stored answer(s)" in captured.out
    report = json.loads((out / "calibration.json").read_text())
    assert report["item_counts"] == {"grounding": 255, "explainability": 120}
    assert report["request_formats"] == judge_request_formats_now()
    assert snapshot(run) == before  # the source is only read
    # The out directory is self-contained: a later replay is free and needs no model.
    monkeypatch.setattr(anthropic, "Anthropic", lambda **_k: (_ for _ in ()).throw(
        AssertionError("built anthropic.Anthropic")))
    again = tmp_path / "again"
    assert cli.main(["calibrate", "--judge", "claude", "--labels", "synthetic",
                     "--reuse-from", str(out), "--out", str(again)]) == code
    assert "no model was called" in capsys.readouterr().out
    replayed = json.loads((again / "calibration.json").read_text())
    assert replayed["purposes"] == report["purposes"]
    assert victim.startswith(("G", "E", "X"))


def judge_request_formats_now() -> dict[str, str]:
    from agentz.evals.registry import judge_request_formats

    formats = judge_request_formats("claude", settings())
    assert formats is not None
    return formats
