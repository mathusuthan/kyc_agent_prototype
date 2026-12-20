"""Rebuild a finished run's scorecard from what is on disk (``agentz eval report``).

Inputs: the run's manifest and per-case results, its batch store (stored judge and
calibration answers, cached Jev decisions), its ``calibration.json`` and, when
present, the sibling ``<run_id>-live-sample`` run. The judge is replayed through a
read-only batch store (``ReplayModels``): no vendor client is built, nothing is
written under the run directory, and a request without a stored answer raises
``MissingAnswer``; nothing is ever asked of a model instead.

A task whose judge request format (its rubric wording, the system prompt or the reply
schema) changed since the run (``stale_tasks``) is not replayed: its stored answers were
made under the older wording and today's requests have no stored answer. Its judged metric
is NOT_EVALUABLE with that reason, and its calibration is not rebuilt; the other task is
scored as usual. This is not a harness error.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from anthropic.types import Message

from agentz.config import Settings
from agentz.datasets import load_manifest
from agentz.datasets.generate import UNCHANGED_INPUT_FILES, manifest_bytes
from agentz.decision import DecisionModel
from agentz.evals.access import ReplayModels
from agentz.evals.calibration import (
    CalibrationReport,
    check_request_format,
    recorded_task_formats,
    run_calibration,
)
from agentz.evals.calibration_data import CALIBRATION_DIR, load_calibration_set
from agentz.evals.labelling import LabelSource, resolve_labels
from agentz.evals.registry import (
    get_judge,
    is_paid_judge,
    judge_identity,
    judge_request_format,
    judge_request_formats,
)
from agentz.evals.runner import RunManifest, RunOutput, config_sha256, load_records
from agentz.evals.scorecard import CALIBRATION_FILE, Scorecard, evaluate, with_reused
from agentz.evals.splits import GOLDEN_DIR, load_split
from agentz.llm.batch import REUSED_DECISIONS_FILE, BatchStore
from agentz.models import ModelUsage

__all__ = [
    "Rebuilt",
    "rebuild_scorecard",
    "relabelled_note",
    "reused_usage_from_batch_store",
    "stale_tasks",
    "usage_from_batch_store",
]


@dataclass
class Rebuilt:
    card: Scorecard
    calibration: CalibrationReport | None
    calibrated_in_run: bool
    notes: list[str] = field(default_factory=list)


def usage_from_batch_store(root: Path, *, namespace: str, decision_dirs: list[str]
                           ) -> ModelUsage:
    """Per-model usage of one namespace, read from a batch store: every stored Claude
    result of that namespace, plus the cached answers of the given decision namespaces
    (Jev). This is what the run was billed for at batch prices."""
    usage = ModelUsage()
    requests = root / "requests"
    for path in sorted(requests.glob("*.json")) if requests.is_dir() else []:
        req = json.loads(path.read_text())
        if req.get("namespace") != namespace:
            continue
        res_path = root / "results" / path.name
        if not res_path.is_file():
            continue
        res = json.loads(res_path.read_text())
        if res.get("type") != "succeeded":
            continue
        u = res["message"]["usage"]
        tokens_in = (u["input_tokens"] + (u.get("cache_creation_input_tokens") or 0)
                     + (u.get("cache_read_input_tokens") or 0))
        usage = usage.add(ModelUsage(
            model=req["params"]["model"], vendor="Anthropic", input_tokens=tokens_in,
            output_tokens=u["output_tokens"], cost_usd=float(res.get("cost_usd", 0.0)),
            calls=1))
    for name in decision_dirs:
        directory = root / "decisions" / name
        for path in sorted(directory.glob("*.json")) if directory.is_dir() else []:
            u = ModelUsage.model_validate(json.loads(path.read_text())["usage"])
            # Only Jev answers are cached as decisions; old files lack the vendor.
            usage = usage.add(u.model_copy(update={"vendor": u.vendor or "TypeSafe Jev"}))
    return usage


_CALIBRATION_ITEM_ID = re.compile(r"^[GEX]\d{4}$")
"""Calibration item ids: v1 grounding G, v1 explainability E, v2 explainability X."""
"""Calibration items are asked under their item id (``G0001`` grounding, ``E0001``
explainability); run items under a case id (``G-00001``, ``H-00001``)."""


def _component(namespace: str, case_id: str) -> str:
    if namespace.startswith("agent"):
        return "agent"
    if namespace.startswith("judge"):
        return "calibration" if _CALIBRATION_ITEM_ID.match(case_id) else "judge"
    return namespace


def reused_usage_from_batch_store(root: Path, settings: Settings) -> dict[str, ModelUsage]:
    """Per component (agent, judge, calibration): the usage of answers this run imported
    with ``--reuse-from`` instead of paying for them. Model answers are the stored results
    marked ``reused_from``, costed as the run's usage counted them (this run's batch
    prices); cached decisions (Jev) are the ones listed in each decision directory's
    ``reused.jsonl``, at the usage they carry. Read-only."""
    out: dict[str, ModelUsage] = {}

    def add(component: str, usage: ModelUsage) -> None:
        out[component] = out[component].add(usage) if component in out else usage

    llm = settings.pipeline.llm
    results = root / "results"
    if results.is_dir():
        store = BatchStore(root, input_usd_per_mtok=llm.input_usd_per_mtok,
                           output_usd_per_mtok=llm.output_usd_per_mtok, read_only=True)
        for path in sorted(results.glob("*.json")):
            res = json.loads(path.read_text())
            if not res.get("reused_from") or res.get("type") != "succeeded":
                continue
            req_path = root / "requests" / path.name
            req = json.loads(req_path.read_text()) if req_path.is_file() else {}
            message = Message.model_validate(res["message"])
            u = message.usage
            add(_component(str(req.get("namespace", "")), str(req.get("case_id", ""))),
                ModelUsage(model=str(req.get("params", {}).get("model") or message.model),
                           vendor="Anthropic",
                           input_tokens=u.input_tokens + (u.cache_creation_input_tokens or 0)
                           + (u.cache_read_input_tokens or 0),
                           output_tokens=u.output_tokens, cost_usd=store.cost(message),
                           calls=1))
    decisions = root / "decisions"
    for directory in sorted(decisions.iterdir()) if decisions.is_dir() else []:
        listing = directory / REUSED_DECISIONS_FILE
        if not listing.is_file():
            continue
        seen: set[str] = set()
        for line in listing.read_text().splitlines():
            entry = json.loads(line) if line.strip() else {}
            key = str(entry.get("key", ""))
            answer = directory / f"{key}.json"
            if not key or key in seen or not answer.is_file():
                continue
            seen.add(key)
            u = ModelUsage.model_validate(json.loads(answer.read_text())["usage"])
            add(_component(directory.name, str(entry.get("case_id", ""))),
                u.model_copy(update={"vendor": u.vendor or "TypeSafe Jev"}))
    return dict(sorted(out.items()))


def relabelled_note(split_dir: Path, current_sha256: str, verified: bool, run_sha256: str
                    ) -> str:
    """Accept a dataset whose labels changed since the run, and say so; refuse anything else.

    The run recorded the sha256 of the manifest it used. The current manifest must verify
    and name that manifest in its ``supersedes`` chain (each entry holds the old manifest
    whole and the sha256 of its bytes, which is checked); the old manifest's cases and world
    hashes must equal today's. Then only labels (and the generator version) moved, and the
    agent's stored answers are still answers to exactly the inputs it would see today."""
    def refuse(why: str) -> ValueError:
        return ValueError(f"{split_dir} is not the dataset this run used (manifest sha256 "
                          f"{current_sha256[:16]}... vs {run_sha256[:16]}...): {why}")

    if not verified:
        raise refuse("the current manifest does not verify")
    current = load_manifest(split_dir)
    entry = current.get("supersedes")
    while isinstance(entry, dict):
        old = entry.get("manifest")
        if not isinstance(old, dict) or (
                hashlib.sha256(manifest_bytes(old)).hexdigest() != entry.get("manifest_sha256")):
            raise refuse("a superseded manifest entry does not match its recorded sha256")
        if entry["manifest_sha256"] == run_sha256:
            break
        entry = old.get("supersedes")
    else:
        raise refuse("the run's manifest is not in the current manifest's supersedes chain")
    old_files, new_files = old.get("files") or {}, current["files"]
    moved = [n for n in UNCHANGED_INPUT_FILES if old_files.get(n) != new_files.get(n)]
    if moved:
        raise refuse(f"{', '.join(moved)} changed, not only the labels")
    same = "; ".join(f"{n} {new_files[n][:16]}..." for n in UNCHANGED_INPUT_FILES)
    return (f"Labels changed since the run, nothing else: the run used dataset manifest "
            f"{run_sha256[:16]}... (generator {old.get('generator_version')}, labels.jsonl "
            f"{str(old_files.get('labels.jsonl'))[:16]}...); scored with manifest "
            f"{current_sha256[:16]}... (generator {current.get('generator_version')}, "
            f"labels.jsonl {new_files['labels.jsonl'][:16]}...). Unchanged (sha256 equal in "
            f"both manifests and verified on disk): {same}.")


STALE_REASON = ("the run's {task} answers were judged under an older rubric wording (judge "
                "request format {old}..., today {new}...); they are not re-judged, and a "
                "rebuild calls no model.")


def stale_tasks(judge_name: str, settings: Settings, judge_cfg: dict[str, Any],
                recorded: CalibrationReport | None) -> dict[str, str]:
    """Tasks whose run answers were made under another judge request format than today's,
    with the reason. The run's per-task formats come from its scorecard
    (``judge.request_formats``) or else from its ``calibration.json`` (``request_formats``,
    or a known older whole format: ``calibration.LEGACY_TASK_FORMATS``); unknown: none."""
    current = judge_request_formats(judge_name, settings)
    if not current:
        return {}
    run_formats: dict[str, str] = dict(judge_cfg.get("request_formats") or {})
    if not run_formats and recorded is not None and recorded.judge_name == judge_name:
        run_formats = recorded_task_formats(recorded, judge_request_format(judge_name, settings),
                                            current)
    return {task: STALE_REASON.format(task=task, old=run_formats[task][:12],
                                      new=fmt[:12])
            for task, fmt in current.items()
            if task in run_formats and run_formats[task] != fmt}


def _original(run_dir: Path) -> dict[str, Any]:
    path = run_dir / "scorecard.json"
    try:
        return json.loads(path.read_text()) if path.is_file() else {}
    except ValueError:
        return {}


def _agent_usage(manifest: RunManifest, store_root: Path, notes: list[str]) -> RunManifest:
    """A run recorded before per-model usage kept one total under one model name. Split it
    again from the batch store when the store accounts for exactly that total."""
    usage = manifest.usage
    if usage.by_model or usage.calls <= 1 or manifest.mode != "batch":
        return manifest
    derived = usage_from_batch_store(store_root, namespace="agent", decision_dirs=["agent-jev"])
    same = (derived.calls, derived.input_tokens, derived.output_tokens) == (
        usage.calls, usage.input_tokens, usage.output_tokens)
    if not same:
        notes.append(f"Agent usage could not be split by model: the batch store accounts for "
                     f"{derived.calls} calls, the manifest for {usage.calls}.")
        return manifest
    notes.append("Agent usage split by model from the batch store (the run recorded one total "
                 f"under the name {usage.model!r}); calls and tokens match the manifest.")
    return manifest.model_copy(update={"usage": derived})


def rebuild_scorecard(
    run_dir: Path,
    settings: Settings,
    *,
    judge_name: str | None = None,
    calibration_path: Path | None = None,
    split_dir: Path | None = None,
    set_dir: Path = CALIBRATION_DIR,
    labels: LabelSource | None = None,
) -> Rebuilt:
    """Score a finished run again from disk only. Raises ``MissingAnswer`` (a
    ``BatchControl``) when an answer the scorecard needs is not stored.

    ``labels``: the labels a calibration made in the run is rebuilt against (default: the
    ones its ``calibration.json`` recorded; synthetic when it recorded none). A report
    given as ``calibration_path`` is used as it is."""
    manifest, records = load_records(run_dir)
    if split_dir is None:
        if manifest.split != "golden":
            raise ValueError(f"split {manifest.split!r}: pass --split-dir")
        split_dir = GOLDEN_DIR
    split = load_split(split_dir)
    notes: list[str] = [(f"Rebuilt from disk by 'agentz eval report' from {run_dir}; no model "
                         "was called.")]
    if split.manifest_sha256 != manifest.dataset_manifest_sha256:
        notes.append(relabelled_note(split_dir, split.manifest_sha256, split.manifest_verified,
                                     manifest.dataset_manifest_sha256))
    if config_sha256(settings) != manifest.config_sha256:
        notes.append("The config differs from the run's (sha256 "
                     f"{manifest.config_sha256[:16]}... then): thresholds are today's; every "
                     "replayed judge request still had to match a stored one byte for byte.")
    original = _original(run_dir)
    judge_cfg = original.get("judge") or {}
    judge_name = judge_name or judge_cfg.get("judge_name")

    llm = settings.pipeline.llm
    store = BatchStore(run_dir / "batch", input_usd_per_mtok=llm.input_usd_per_mtok,
                       output_usd_per_mtok=llm.output_usd_per_mtok, read_only=True)
    access = ReplayModels(settings, store)
    judge: DecisionModel | None = None
    if judge_name:
        judge = get_judge(judge_name, settings, access if is_paid_judge(judge_name) else None)

    calibration: CalibrationReport | None = None
    reused_from: str | None = None
    in_run = False
    stored = run_dir / CALIBRATION_FILE
    recorded = (CalibrationReport.model_validate_json(stored.read_text())
                if stored.is_file() else None)
    stale = stale_tasks(judge_name, settings, judge_cfg, recorded) if judge_name else {}
    for task in stale:
        notes.append(f"{task}: {stale[task]}")
    if calibration_path is not None:
        calibration = CalibrationReport.model_validate_json(calibration_path.read_text())
        if judge_name:
            check_request_format(calibration, judge_name,
                                 judge_request_format(judge_name, settings),
                                 judge_request_formats(judge_name, settings))
        reused_from = str(calibration_path)
    elif stored.is_file():
        calibration = CalibrationReport.model_validate_json(stored.read_text())
        if calibration.run_id not in (None, manifest.run_id):
            prior = (judge_cfg.get("calibration") or {}).get("reused_from")
            reused_from = prior or str(stored)
        else:
            calibration = None  # made in this run: rebuilt from its stored answers below
    if calibration is None and judge is not None and (
            stored.is_file() or judge_cfg.get("calibration_label_provenance")
            or not original):
        cal_manifest, items = load_calibration_set(set_dir)
        source = labels or (recorded.label_source if recorded is not None else None) or "synthetic"
        items, label_info = resolve_labels(source, set_dir, cal_manifest, items)
        if label_info.note:
            notes.append(label_info.note)
        if (recorded is not None and recorded.label_source == "human"
                and label_info.human_labels_sha256 != recorded.human_labels_sha256):
            notes.append(f"The run calibrated on human labels sha256 "
                         f"{str(recorded.human_labels_sha256)[:16]}...; rebuilt on "
                         f"{label_info.source} labels "
                         f"{str(label_info.human_labels_sha256)[:16]}...")
        items = {task: group for task, group in items.items() if task not in stale}
        store.begin_round(final=True)
        calibration = run_calibration(judge, items, settings, manifest=cal_manifest,
                                      labels=label_info)
        calibration = calibration.model_copy(update={"purposes": {
            task: r for task, r in calibration.purposes.items() if task not in stale}})
        formats = {task: fmt for task, fmt in
                   (judge_request_formats(judge.name, settings) or {}).items()
                   if task in items}
        calibration = calibration.model_copy(update={
            "run_id": manifest.run_id,
            "request_format_sha256": (judge_request_format(judge.name, settings)
                                      if not stale else None),
            "request_formats": formats})
        in_run = True
        notes.append("Calibration rebuilt from the run's stored calibration answers"
                     + (f" for {', '.join(items)} only ({', '.join(stale)}: older rubric "
                        "wording, not replayed)." if stale else "."))

    manifest = _agent_usage(manifest, store.root, notes)
    sample: RunOutput | None = None
    sample_dir = run_dir.parent / f"{manifest.run_id}-live-sample"
    if (sample_dir / "manifest.json").is_file():
        s_manifest, s_records = load_records(sample_dir)
        sample = RunOutput(manifest=s_manifest, records=s_records, run_dir=sample_dir)
    store.begin_round(final=True)
    card = evaluate(
        RunOutput(manifest=manifest, records=records, run_dir=run_dir), split, settings,
        judge=judge, calibration=calibration, latency_sample=sample,
        judge_identity=judge_identity(judge_name, settings) if judge_name else None,
        calibration_reused_from=reused_from, stale_tasks=stale or None)
    card = card.model_copy(update={"notes": [*card.notes, *notes]})
    reused = reused_usage_from_batch_store(store.root, settings)
    if reused and card.usage is not None:
        card = card.model_copy(update={"usage": with_reused(card.usage, reused)})
    return Rebuilt(card=card, calibration=calibration, calibrated_in_run=in_run, notes=notes)
