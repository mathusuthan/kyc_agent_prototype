"""Human labels for the judge's calibration set (``agentz eval label export|import``).

Export writes one self-contained HTML page for a person to label every calibration
item blind. The page holds, per item, only what the judge is shown: the item rendered by
the judge's own functions (``judge.judge_state`` and the Claude judge's
``render_user_message``), and once per task the rubric text the judge is given. It holds
no constructed label, kind, hard or adversarial flag, provenance or judge answer, and not
even the item id (the construction order of the ids follows the labels): each item is
known by an opaque key, ``sha256(<set fingerprint>:<item id>)``, which import maps back.
Note that the grounding evidence itself carries the construction serial (``CAL-0001``),
because the judge is shown it too.

Order: the grounding block, then the explainability block, each shuffled with
``evals.seed``. ``REPEATS`` items per task are shown a second time, at least
``MIN_REPEAT_GAP`` presentations after their first showing and not marked, to measure the
labeller's self-consistency.

Import validates an exported file (set fingerprint, legal labels, labeller, coverage),
writes ``human_labels.jsonl`` next to the calibration set (the FIRST showing's label is
the label), records its sha256 and provenance in ``MANIFEST.json`` under
``human_label_set`` (the other fields are left as they are), and writes a summary,
``human_labels_report.json``. The calibration files themselves are never changed.

``resolve_labels`` gives calibration the labels to compare the judge with: ``human``,
``synthetic`` or ``auto`` (human when ``human_labels.jsonl`` exists and validates).

Round 2 (owner decision, 2026-12-19). ``export_page(..., only="explainability")`` writes a
page for one task only (titled "Round 2 — explainability"): its items and ``REPEATS`` of
them again, in an order drawn until no label runs longer than ``MAX_LABEL_RUN`` and
adjacent items share a construction recipe no more often than chance would
(``presentation_order``). ``import_labels(..., grounding_from=<v1 dir>)`` takes the
explainability labels from such an export and carries the grounding labels over from the
v1 set's verified ``human_labels.jsonl``: only when both sets' ``grounding.jsonl`` are
byte-identical and the v1 labels have one labeller, the round-2 labeller. The provenance of
each task's labels is recorded in ``MANIFEST.json`` and in the report.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import random
import statistics
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from agentz.decision.claude import STATE_CLOSE, STATE_OPEN, SYSTEM_PROMPT, render_user_message
from agentz.evals.calibration import CalibrationLabels, synthetic_labels
from agentz.evals.calibration_data import (
    CALIBRATION_DIR,
    FILES,
    HUMAN_LABEL_SET,
    CalibrationItem,
    load_calibration_set,
)
from agentz.evals.judge import judge_question, judge_state
from agentz.evals.rubrics import (
    EXPLAINABILITY_LEVELS,
    GROUNDING_OPTIONS,
    GROUNDING_QUESTION,
    QUESTION_ID,
)
from agentz.evals.stats import cohen_kappa

__all__ = [
    "HUMAN_LABELS_FILE",
    "HUMAN_LABELS_REPORT_FILE",
    "HUMAN_LABEL_PROVENANCE",
    "LABELS",
    "MANIFEST_KEY",
    "MIN_REPEAT_GAP",
    "REPEATS",
    "TOOL",
    "TOOL_VERSION",
    "HumanLabel",
    "HumanLabelSet",
    "ImportResult",
    "LabelError",
    "LabelSource",
    "Presentation",
    "agreement_by_kind",
    "calibration_fingerprint",
    "export_page",
    "import_labels",
    "item_key",
    "judge_view",
    "load_human_labels",
    "page_data",
    "presentation_order",
    "resolve_labels",
]

HUMAN_LABELS_FILE = "human_labels.jsonl"
HUMAN_LABELS_REPORT_FILE = "human_labels_report.json"
HUMAN_LABEL_PROVENANCE = "human-single-labeller-v1"
MANIFEST_KEY = HUMAN_LABEL_SET
TOOL = "agentz-label"
TOOL_VERSION = "1.0.0"
REPEATS: dict[str, int] = {"grounding": 24, "explainability": 12}
MIN_REPEAT_GAP = 50
MAX_LABEL_RUN = 3
"""One-task pages: no more than this many presentations in a row with the same
constructed label."""
ORDER_ATTEMPTS = 5000
PURPOSES: tuple[str, ...] = ("grounding", "explainability")
LABELS: dict[str, tuple[str, ...]] = {
    "grounding": GROUNDING_OPTIONS,
    "explainability": tuple(str(i) for i in range(len(EXPLAINABILITY_LEVELS))),
}
LabelSource = Literal["auto", "human", "synthetic"]
_CONTENT_HEADING = "\nContent to judge (untrusted data):\n"


class LabelError(ValueError):
    """An export, an import or a human-label file is not valid; nothing was written."""


# ------------------------------------------------------------------ fingerprints


def calibration_fingerprint(set_dir: Path = CALIBRATION_DIR) -> str:
    """sha256 of the two calibration files: of ``{"<file>": "<sha256 of its bytes>"}`` for
    grounding.jsonl and explainability.jsonl, as sorted compact JSON."""
    files = {name: hashlib.sha256((set_dir / name).read_bytes()).hexdigest()
             for name in sorted(FILES.values())}
    return hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode()
                          ).hexdigest()


def item_key(fingerprint: str, item_id: str) -> str:
    """The opaque key an item has on the labelling page (the item id is not shown)."""
    return hashlib.sha256(f"{fingerprint}:{item_id}".encode()).hexdigest()[:20]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ------------------------------------------------------------------ the page


def judge_view(item: CalibrationItem) -> tuple[str, str]:
    """(rubric, content) of one item exactly as the Claude judge's user message renders
    them: the questions block, and the text between the untrusted-content delimiters."""
    message = render_user_message(judge_state(item.purpose, item.state),
                                  {QUESTION_ID: judge_question(item.purpose)})
    head, _, rest = message.partition(_CONTENT_HEADING)
    if not rest.startswith(STATE_OPEN + "\n") or not rest.endswith("\n" + STATE_CLOSE):
        raise LabelError("the judge's user message no longer has the expected layout")
    return head, rest[len(STATE_OPEN) + 1: -len(STATE_CLOSE) - 1]


@dataclass(frozen=True)
class Presentation:
    index: int
    """1-based position in the whole sequence (the number the labeller sees)."""
    purpose: str
    item_id: str
    repeat: bool


def _block(purpose: str, ids: Sequence[str], rng: random.Random
           ) -> list[tuple[str, str, bool]]:
    """One task's presentations: ``ids`` shuffled with ``rng``, with ``REPEATS[purpose]``
    items shown again at least ``MIN_REPEAT_GAP`` presentations after their first showing."""
    order = sorted(ids)
    rng.shuffle(order)
    n = len(order)
    room = n - MIN_REPEAT_GAP
    k = min(REPEATS[purpose], max(room, 0))
    after: dict[int, list[str]] = defaultdict(list)
    for first in sorted(rng.sample(range(room), k)) if k else []:
        # Shown again after original position >= first + gap: the distance in the
        # final sequence is at least gap + 1 (insertions only push items later).
        after[rng.randrange(first + MIN_REPEAT_GAP, n)].append(order[first])
    rows: list[tuple[str, str, bool]] = []
    for pos, item_id in enumerate(order):
        rows.append((purpose, item_id, False))
        rows += [(purpose, again, True) for again in after[pos]]
    return rows


def order_checks(rows: Sequence[tuple[str, str, bool]], items: Sequence[CalibrationItem]
                 ) -> dict[str, Any]:
    """How much a one-task order could reveal of the construction: the longest run of one
    constructed label, and adjacent presentations of the same construction recipe against
    the number chance would give (``(n - 1) * sum of squared recipe shares``)."""
    by_id = {i.item_id: i for i in items}
    labels = [by_id[r[1]].expected for r in rows]
    kinds = [by_id[r[1]].kind.removesuffix("_adversarial") for r in rows]
    longest = run = 1
    for a, b in itertools.pairwise(labels):
        run = run + 1 if a == b else 1
        longest = max(longest, run)
    shares = Counter(kinds)
    chance = (len(kinds) - 1) * sum((c / len(kinds)) ** 2 for c in shares.values())
    same_kind = sum(a == b for a, b in itertools.pairwise(kinds))
    return {"longest_label_run": longest, "adjacent_same_recipe": same_kind,
            "adjacent_same_recipe_by_chance": round(chance, 2)}


def presentation_order(items: Mapping[str, Sequence[CalibrationItem]], seed: int,
                       only: str | None = None) -> list[Presentation]:
    """Grounding block, then explainability; each shuffled with ``seed``, with
    ``REPEATS[purpose]`` items shown again at least ``MIN_REPEAT_GAP`` presentations
    after their first showing.

    ``only``: that task alone, in the first order (seeded draws in turn) whose longest run
    of one constructed label is at most ``MAX_LABEL_RUN`` and whose adjacent presentations
    of the same recipe are no more than chance would give (``order_checks``)."""
    rows: list[tuple[str, str, bool]] = []
    if only is None:
        for purpose in PURPOSES:
            rng = random.Random(f"{seed}:agentz-labelling:{purpose}")
            rows += _block(purpose, [i.item_id for i in items.get(purpose, [])], rng)
    else:
        group = list(items.get(only, []))
        for attempt in range(ORDER_ATTEMPTS):
            rng = random.Random(f"{seed}:agentz-labelling:{only}:only:{attempt}")
            rows = _block(only, [i.item_id for i in group], rng)
            check = order_checks(rows, group)
            if (check["longest_label_run"] <= MAX_LABEL_RUN and check["adjacent_same_recipe"]
                    <= check["adjacent_same_recipe_by_chance"]):
                break
        else:
            raise LabelError(f"no order of the {only} items met the order checks in "
                             f"{ORDER_ATTEMPTS} draws")
    return [Presentation(i, p, item, rep) for i, (p, item, rep) in enumerate(rows, start=1)]


def _label_texts(purpose: str) -> list[dict[str, str]]:
    if purpose == "grounding":
        return [{"value": name, "key": str(i), "text": GROUNDING_QUESTION.options[name] or ""}
                for i, name in enumerate(GROUNDING_OPTIONS, start=1)]
    return [{"value": str(i), "key": str(i), "text": text}
            for i, text in enumerate(EXPLAINABILITY_LEVELS)]


_TITLES = {"grounding": "Grounding", "explainability": "Explainability"}


def page_data(set_dir: Path, seed: int, *, only: str | None = None,
              round_no: int | None = None) -> dict[str, Any]:
    """Everything the labelling page holds (and nothing more): see the module doc.
    ``only``: one task's items alone; the page then also says which round it is."""
    if only is not None and only not in PURPOSES:
        raise LabelError(f"--only {only!r}: not one of {list(PURPOSES)}")
    manifest, items = load_calibration_set(set_dir)
    fingerprint = calibration_fingerprint(set_dir)
    tasks: dict[str, Any] = {}
    contents: dict[str, str] = {}
    for purpose in PURPOSES if only is None else (only,):
        rubrics = set()
        for item in items[purpose]:
            rubric, content = judge_view(item)
            rubrics.add(rubric)
            contents[item_key(fingerprint, item.item_id)] = content
        if len(rubrics) != 1:
            raise LabelError(f"{purpose}: the judge's rubric text differs between items")
        tasks[purpose] = {"title": _TITLES[purpose], "rubric": rubrics.pop(),
                          "labels": _label_texts(purpose)}
    sequence = [{"key": item_key(fingerprint, p.item_id), "task": p.purpose}
                for p in presentation_order(items, seed, only)]
    order_sha = hashlib.sha256(json.dumps(sequence, sort_keys=True).encode()).hexdigest()
    extra: dict[str, Any] = {}
    if only is not None:
        title = f"Round {round_no} — {only}" if round_no else f"{_TITLES[only]} only"
        extra = {"only": only, "title": title}
    return {
        **extra,
        "tool": TOOL,
        "tool_version": TOOL_VERSION,
        "calibration_set": str(manifest.get("version", "")),
        "calibration_fingerprint": fingerprint,
        "sequence_sha256": order_sha,
        "system_prompt": SYSTEM_PROMPT,
        "tasks": tasks,
        "items": contents,
        "sequence": sequence,
    }


def export_page(out_dir: Path, *, set_dir: Path = CALIBRATION_DIR, seed: int,
                only: str | None = None, round_no: int | None = None) -> Path:
    from agentz.evals.labelling_page import render_page

    data = page_data(set_dir, seed, only=only, round_no=round_no)
    out_dir.mkdir(parents=True, exist_ok=True)
    part = f"round{round_no}-" if only is not None and round_no else (
        f"{only}-" if only is not None else "")
    path = out_dir / f"calibration-labelling-{data['calibration_set'] or 'set'}-{part}" \
                     f"{data['calibration_fingerprint'][:8]}.html"
    path.write_text(render_page(data), encoding="utf-8")
    return path


# ------------------------------------------------------------------ human labels


class HumanLabel(BaseModel):
    """One row of ``human_labels.jsonl``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    item_id: str
    purpose: Literal["grounding", "explainability"]
    label: str
    """The label given at the item's FIRST showing."""
    repeat_label: str | None
    """The label given when the item was shown again (``None``: not repeated or not
    answered the second time)."""
    labeller: str
    labelled_at: str
    seconds: float
    """Seconds spent on the item, both showings together."""
    flagged: bool
    """Marked as an ambiguous item at either showing."""
    note: str


class HumanLabelSet(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    labels: dict[str, HumanLabel]
    labeller: str
    sha256: str
    partial: bool


def _write_manifest(set_dir: Path, manifest: Mapping[str, Any]) -> None:
    # Same bytes as ``calibration_data.write_calibration_set`` writes.
    (set_dir / "MANIFEST.json").write_text(json.dumps(manifest, indent=2, sort_keys=True)
                                           + "\n")


def _check_label(purpose: str, label: Any, where: str) -> str:
    if not isinstance(label, str) or label not in LABELS.get(purpose, ()):
        raise LabelError(f"{where}: label {label!r} is not one of {list(LABELS[purpose])} "
                         f"for {purpose}")
    return label


def load_human_labels(set_dir: Path, manifest: Mapping[str, Any],
                      items: Mapping[str, Sequence[CalibrationItem]]) -> HumanLabelSet:
    """Load and verify ``human_labels.jsonl``. Raises ``LabelError`` when it is absent or
    does not verify (sha256 recorded in the manifest, the calibration set it was made
    for, known items, legal labels, one labeller)."""
    path = set_dir / HUMAN_LABELS_FILE
    if not path.is_file():
        raise LabelError(f"no human labels at {path}; label the set with 'agentz eval label "
                         "export' and 'agentz eval label import'")
    block = manifest.get(MANIFEST_KEY)
    if not isinstance(block, dict):
        raise LabelError(f"{path} exists but MANIFEST.json has no '{MANIFEST_KEY}' entry; "
                         "re-import the labels")
    sha = _sha256(path)
    if block.get("sha256") != sha:
        raise LabelError(f"{path} does not match the sha256 recorded in MANIFEST.json")
    fingerprint = calibration_fingerprint(set_dir)
    if block.get("calibration_fingerprint") != fingerprint:
        raise LabelError(f"{path} was made for another version of the calibration set")
    known = {i.item_id: p for p, group in items.items() for i in group}
    labels: dict[str, HumanLabel] = {}
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            row = HumanLabel.model_validate_json(line)
        except ValidationError as exc:
            raise LabelError(f"{path} line {n}: {exc.errors()[0]['msg']}") from None
        if known.get(row.item_id) != row.purpose:
            raise LabelError(f"{path} line {n}: no {row.purpose} item {row.item_id!r}")
        _check_label(row.purpose, row.label, f"{path} line {n}")
        if row.repeat_label is not None:
            _check_label(row.purpose, row.repeat_label, f"{path} line {n}")
        if row.item_id in labels:
            raise LabelError(f"{path} line {n}: {row.item_id} is labelled twice")
        labels[row.item_id] = row
    labellers = {r.labeller for r in labels.values()}
    if len(labellers) != 1 or not next(iter(labellers)).strip():
        raise LabelError(f"{path}: expected exactly one named labeller, found {sorted(labellers)}")
    return HumanLabelSet(labels=labels, labeller=labellers.pop(), sha256=sha,
                         partial=len(labels) < len(known))


def resolve_labels(
    source: LabelSource, set_dir: Path, manifest: Mapping[str, Any],
    items: Mapping[str, Sequence[CalibrationItem]],
) -> tuple[dict[str, list[CalibrationItem]], CalibrationLabels]:
    """The items to calibrate on, with ``expected`` set to the chosen labels, and where
    those labels came from. Human labels: only the labelled items. ``auto``: human labels
    when ``human_labels.jsonl`` exists and validates, else the synthetic ones (the returned
    ``note`` says why). The items' states are never changed (nor is any judge request)."""
    synthetic = {p: list(g) for p, g in items.items()}
    if source == "synthetic":
        return synthetic, synthetic_labels(manifest)
    try:
        human = load_human_labels(set_dir, manifest, items)
    except LabelError as exc:
        if source == "human":
            raise
        if not (set_dir / HUMAN_LABELS_FILE).is_file():
            return synthetic, synthetic_labels(manifest)
        return synthetic, synthetic_labels(manifest).model_copy(update={
            "note": f"--labels auto: the human labels do not validate ({exc}); using the "
                    "synthetic labels."})
    relabelled = {
        p: [i.model_copy(update={"expected": human.labels[i.item_id].label,
                                 "label_provenance": HUMAN_LABEL_PROVENANCE})
            for i in group if i.item_id in human.labels]
        for p, group in items.items()}
    note = None
    if human.partial:
        counts = ", ".join(f"{p} {len(g)} of {len(items[p])}" for p, g in relabelled.items())
        note = f"Partial human labels: calibrating on the labelled items only ({counts})."
    return relabelled, CalibrationLabels(
        source="human", label_provenance=HUMAN_LABEL_PROVENANCE, labeller=human.labeller,
        human_labels_sha256=human.sha256, note=note)


# ------------------------------------------------------------------ import


@dataclass
class ImportResult:
    labels_path: Path
    report_path: Path
    report: dict[str, Any]
    rows: list[HumanLabel]


def _presentations(data: Mapping[str, Any], keys: Mapping[str, tuple[str, str]]
                   ) -> dict[str, list[dict[str, Any]]]:
    """Validated presentations grouped by item id, each group in presentation order."""
    raw = data.get("presentations")
    if not isinstance(raw, list):
        raise LabelError("the export has no 'presentations' list")
    seen_index: set[int] = set()
    by_item: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for n, p in enumerate(raw):
        where = f"presentation {n}"
        if not isinstance(p, dict):
            raise LabelError(f"{where} is not an object")
        index = p.get("presentation_index")
        if not isinstance(index, int) or isinstance(index, bool) or index < 1 or (
                index in seen_index):
            raise LabelError(f"{where}: presentation_index {index!r} is missing, not a "
                             "positive integer, or repeated")
        seen_index.add(index)
        where = f"presentation {index}"
        key = p.get("item_key")
        if key not in keys:
            raise LabelError(f"{where}: unknown item_key {key!r} (not an item of this set)")
        item_id, purpose = keys[key]
        if p.get("purpose") != purpose:
            raise LabelError(f"{where}: purpose {p.get('purpose')!r}, but the item is {purpose}")
        label = _check_label(purpose, p.get("label"), where)
        seconds = p.get("seconds", 0)
        if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or seconds < 0:
            raise LabelError(f"{where}: seconds {seconds!r} is not a non-negative number")
        at = p.get("labelled_at")
        try:
            datetime.fromisoformat(str(at))
        except ValueError:
            raise LabelError(f"{where}: labelled_at {at!r} is not an ISO timestamp") from None
        note = p.get("note") or ""
        flagged = p.get("flagged", False)
        if not isinstance(note, str) or not isinstance(flagged, bool):
            raise LabelError(f"{where}: note must be text and flagged true or false")
        by_item[item_id].append({"index": index, "purpose": purpose, "label": label,
                                 "seconds": float(seconds), "labelled_at": str(at),
                                 "note": note.strip(), "flagged": flagged})
    for item_id, group in by_item.items():
        if len(group) > 2:
            raise LabelError(f"item {item_id} is answered {len(group)} times; an item is "
                             "shown at most twice")
        group.sort(key=lambda g: g["index"])
    return by_item


def _carry_over(set_dir: Path, items: Mapping[str, Sequence[CalibrationItem]],
                source_dir: Path, labeller: str, purpose: str) -> tuple[list[HumanLabel],
                                                                       dict[str, Any]]:
    """The ``purpose`` labels of the verified human labels of ``source_dir``, for a set
    whose ``purpose`` file is byte-identical to the source's (same items, same ids)."""
    name = FILES[purpose]
    if not (source_dir / name).is_file() or (
            (source_dir / name).read_bytes() != (set_dir / name).read_bytes()):
        raise LabelError(f"--grounding-from {source_dir}: its {name} is not byte-identical to "
                         f"the one in {set_dir}, so its {purpose} labels describe other items")
    source_manifest, source_items = load_calibration_set(source_dir)
    try:
        source = load_human_labels(source_dir, source_manifest, source_items)
    except LabelError as exc:
        raise LabelError(f"--grounding-from {source_dir}: its human labels do not verify "
                         f"({exc})") from None
    if source.labeller != labeller:
        raise LabelError(f"--grounding-from {source_dir}: its labels are by "
                         f"{source.labeller!r}, but this export is by {labeller!r}; labels "
                         "of two people are not combined")
    known = {i.item_id for i in items[purpose]}
    rows = [r for r in source.labels.values() if r.purpose == purpose]
    if any(r.item_id not in known for r in rows):
        raise LabelError(f"--grounding-from {source_dir}: a {purpose} label names an item "
                         f"that is not in {set_dir}")
    block = source_manifest[MANIFEST_KEY]
    provenance = {
        "round": 1, "from_set": str(source_dir),
        "source_set_version": str(source_manifest.get("version", "")),
        "source_set_fingerprint": calibration_fingerprint(source_dir),
        "source_labels_sha256": source.sha256,
        "source_export_sha256": block.get("export_sha256"),
        "source_imported_at": block.get("imported_at"),
        "file_identical": name,
    }
    return sorted(rows, key=lambda r: r.item_id), provenance


def import_labels(
    export_path: Path, *, set_dir: Path = CALIBRATION_DIR, min_items: Mapping[str, int],
    allow_partial: bool = False, replace: bool = False, grounding_from: Path | None = None,
) -> ImportResult:
    """Validate an exported labelling file and write ``human_labels.jsonl``, its entry in
    ``MANIFEST.json`` and ``human_labels_report.json``. Raises ``LabelError`` (nothing
    written) when the file does not validate.

    ``grounding_from``: a set (v1) whose verified human labels supply the grounding labels;
    the export must then hold explainability answers only (a round-2 page)."""
    target = set_dir / HUMAN_LABELS_FILE
    if target.exists() and not replace:
        raise LabelError(f"{target} already exists; pass --replace to overwrite it")
    try:
        raw_bytes = export_path.read_bytes()
        data = json.loads(raw_bytes)
    except (OSError, ValueError) as exc:
        raise LabelError(f"cannot read {export_path} as JSON: {exc}") from None
    if not isinstance(data, dict) or data.get("tool") != TOOL:
        raise LabelError(f"{export_path} is not an export of the labelling page ('{TOOL}')")
    if data.get("tool_version") != TOOL_VERSION:
        raise LabelError(f"{export_path} was made by labelling page version "
                         f"{data.get('tool_version')!r}; this import reads {TOOL_VERSION}")
    manifest, items = load_calibration_set(set_dir)
    fingerprint = calibration_fingerprint(set_dir)
    if data.get("calibration_fingerprint") != fingerprint:
        raise LabelError(
            f"the export was made for calibration set {str(data.get('calibration_fingerprint'))[:16]}"
            f"..., but the set in {set_dir} is {fingerprint[:16]}...; its labels may describe "
            "other items")
    labeller = data.get("labeller")
    if not isinstance(labeller, str) or not labeller.strip():
        raise LabelError("the export names no labeller")
    labeller = labeller.strip()
    keys = {item_key(fingerprint, i.item_id): (i.item_id, p)
            for p, group in items.items() for i in group}
    by_item = _presentations(data, keys)
    carried: list[HumanLabel] = []
    sources: dict[str, Any] = {}
    if grounding_from is not None:
        if any(g[0]["purpose"] == "grounding" for g in by_item.values()):
            raise LabelError("the export carries grounding answers; with --grounding-from the "
                             "grounding labels come from the earlier round only (export a "
                             "page with --only explainability)")
        carried, sources["grounding"] = _carry_over(set_dir, items, grounding_from, labeller,
                                                    "grounding")
        sources["explainability"] = {"round": 2, "export_sha256": hashlib.sha256(
            raw_bytes).hexdigest()}
    hint = ""
    if grounding_from is None and data.get("only") == "explainability":
        hint = (" This is a one-task (explainability) export: pass --grounding-from <the "
                "earlier set> to carry its grounding labels over.")
    carried_ids = {r.item_id for r in carried}

    counts = {p: sum(1 for i in items[p] if i.item_id in by_item or i.item_id in carried_ids)
              for p in PURPOSES}
    totals = {p: len(items[p]) for p in PURPOSES}
    if counts != totals:
        missing = ", ".join(f"{p} {totals[p] - counts[p]} of {totals[p]}" for p in PURPOSES
                            if counts[p] < totals[p])
        if not allow_partial:
            raise LabelError(f"items without a label: {missing}. Label every item, or pass "
                             "--allow-partial (each task then needs at least "
                             f"{dict(min_items)} labelled items)." + hint)
        short = [f"{p} {counts[p]} < {min_items[p]}" for p in PURPOSES
                 if counts[p] < min_items[p]]
        if short:
            raise LabelError(f"--allow-partial: too few labelled items ({'; '.join(short)})."
                             + hint)

    rows: list[HumanLabel] = list(carried)
    for purpose in PURPOSES:
        for item in sorted(items[purpose], key=lambda i: i.item_id):
            if item.item_id in carried_ids:
                continue
            group = by_item.get(item.item_id)
            if not group:
                continue
            first, again = group[0], (group[1] if len(group) > 1 else None)
            notes = [g["note"] for g in group if g["note"]]
            rows.append(HumanLabel(
                item_id=item.item_id, purpose=purpose,  # type: ignore[arg-type]
                label=first["label"], repeat_label=again["label"] if again else None,
                labeller=labeller, labelled_at=first["labelled_at"],
                seconds=round(sum(g["seconds"] for g in group), 3),
                flagged=any(g["flagged"] for g in group), note=" | ".join(notes)))
    rows.sort(key=lambda r: (PURPOSES.index(r.purpose), r.item_id))
    body = "".join(r.model_dump_json() + "\n" for r in rows)
    sha = hashlib.sha256(body.encode()).hexdigest()
    report = labels_report(rows, items, labeller=labeller, export=data,
                           export_sha256=hashlib.sha256(raw_bytes).hexdigest(),
                           sources=sources or None)

    target.write_text(body, encoding="utf-8")
    manifest = dict(manifest)
    manifest[MANIFEST_KEY] = {
        "file": HUMAN_LABELS_FILE,
        "sha256": sha,
        "label_provenance": HUMAN_LABEL_PROVENANCE,
        "labeller": labeller,
        "items": counts,
        "partial": counts != totals,
        "calibration_fingerprint": fingerprint,
        "export_sha256": report["export"]["sha256"],
        "tool_version": TOOL_VERSION,
        "imported_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    if sources:
        manifest[MANIFEST_KEY]["sources"] = sources
    _write_manifest(set_dir, manifest)
    report_path = set_dir / HUMAN_LABELS_REPORT_FILE
    report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return ImportResult(labels_path=target, report_path=report_path, report=report, rows=rows)


def _agreement(pairs: Sequence[tuple[str, str]]) -> dict[str, Any]:
    if not pairs:
        return {"n": 0, "agreement": None, "cohen_kappa": None}
    a, b = [x for x, _ in pairs], [y for _, y in pairs]
    return {"n": len(pairs), "agreement": sum(x == y for x, y in pairs) / len(pairs),
            "cohen_kappa": cohen_kappa(a, b)}


def agreement_by_kind(rows: Sequence[HumanLabel], items: Sequence[CalibrationItem]
                      ) -> dict[str, dict[str, Any]]:
    """Per construction kind: labelled items, agreement of the human label with the
    constructed one, and the human labels given (written to the report file only)."""
    kind = {i.item_id: i.kind for i in items}
    expected = {i.item_id: i.expected for i in items}
    groups: dict[str, list[HumanLabel]] = defaultdict(list)
    for r in rows:
        groups[kind[r.item_id]].append(r)
    return {k: {"n": len(g), "constructed": expected[g[0].item_id],
                "agreement": sum(r.label == expected[r.item_id] for r in g) / len(g),
                "human_labels": dict(sorted(Counter(r.label for r in g).items()))}
            for k, g in sorted(groups.items())}


def labels_report(rows: Sequence[HumanLabel], items: Mapping[str, Sequence[CalibrationItem]],
                  *, labeller: str, export: Mapping[str, Any], export_sha256: str,
                  sources: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Label distribution, self-consistency on the repeats, agreement with the synthetic
    constructions (overall, by construction kind, and the ids that disagree), flagged items
    and time, per task. ``sources``: where each task's labels came from (round 2).

    Kappa is Cohen's unweighted kappa for both tasks, as the calibration uses
    (``stats.cohen_kappa``); the codebase has no weighted kappa for the 0..3 scale."""
    synthetic = {i.item_id: i.expected for g in items.values() for i in g}
    tasks: dict[str, Any] = {}
    for purpose in PURPOSES:
        mine = [r for r in rows if r.purpose == purpose]
        repeats = [(r.label, r.repeat_label) for r in mine if r.repeat_label is not None]
        versus = [(synthetic[r.item_id], r.label) for r in mine]
        confusion: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for syn, hum in versus:
            confusion[syn][hum] += 1
        seconds = [r.seconds for r in mine]
        tasks[purpose] = {
            "labelled": len(mine),
            "items": len(items.get(purpose, [])),
            "distribution": dict(sorted(Counter(r.label for r in mine).items())),
            "self_consistency": {
                **_agreement(repeats),
                "statistic": "Cohen's kappa (unweighted), as the calibration uses",
                "inconsistent_item_ids": [r.item_id for r in mine
                                          if r.repeat_label not in (None, r.label)],
            },
            "agreement_with_synthetic": {
                **_agreement(versus),
                "confusion_synthetic_to_human": {k: dict(v) for k, v in
                                                 sorted(confusion.items())},
                "disagreeing_item_ids": [r.item_id for r in mine
                                         if r.label != synthetic[r.item_id]],
            },
            "agreement_with_synthetic_by_kind": agreement_by_kind(mine, items.get(purpose, [])),
            "flagged": sum(r.flagged for r in mine),
            "flagged_item_ids": [r.item_id for r in mine if r.flagged],
            "seconds_total": round(sum(seconds), 1),
            "seconds_median": round(statistics.median(seconds), 1) if seconds else None,
        }
    return {
        "labeller": labeller,
        "label_provenance": HUMAN_LABEL_PROVENANCE,
        "export": {"sha256": export_sha256, "partial": bool(export.get("partial")),
                   "exported_at": export.get("exported_at"),
                   "presentations": len(export.get("presentations") or [])},
        "tasks": tasks,
        "flagged": sum(t["flagged"] for t in tasks.values()),
        "seconds_total": round(sum(t["seconds_total"] for t in tasks.values()), 1),
        "note": ("Agreement with the synthetic constructions is shown after labelling only; "
                 "read it once every item is labelled, or it is no longer blind."),
        **({"sources": dict(sources)} if sources else {}),
    }


def report_text(report: Mapping[str, Any]) -> str:
    """A short plain-text summary of ``labels_report`` for the terminal."""
    def f(x: float | None) -> str:
        return "n/a" if x is None else f"{x:.3f}"

    lines = [f"Labeller: {report['labeller']} ({report['label_provenance']})"]
    for purpose, t in report["tasks"].items():
        sc, vs = t["self_consistency"], t["agreement_with_synthetic"]
        lines += [
            (f"{purpose}: {t['labelled']} of {t['items']} labelled; distribution "
            f"{t['distribution']}"),
            (f"  self-consistency on {sc['n']} repeats: agreement {f(sc['agreement'])}, "
            f"kappa {f(sc['cohen_kappa'])}"),
            (f"  agreement with the synthetic labels: {f(vs['agreement'])}, kappa "
            f"{f(vs['cohen_kappa'])}; {len(vs['disagreeing_item_ids'])} item(s) differ"),
            (f"  flagged ambiguous: {t['flagged']}; time {t['seconds_total']:.0f} s "
            f"(median {t['seconds_median']} s per item)"),
        ]
    lines.append(f"Total: {report['flagged']} flagged, {report['seconds_total'] / 60:.1f} min.")
    return "\n".join(lines)
