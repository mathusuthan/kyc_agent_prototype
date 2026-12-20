"""Load a generated split and verify its manifest.

Inputs (what the agent sees) and labels (what the grader sees) are separate
files and separate loaders, so the agent under test never touches gold labels.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from agentz.models import CaseInput, EvalCase, GoldLabel
from agentz.sources.world import World

__all__ = [
    "ManifestError",
    "load_eval_cases",
    "load_inputs",
    "load_labels",
    "load_manifest",
    "load_world",
    "verify_manifest",
]

MANIFEST = "MANIFEST.json"


class ManifestError(Exception):
    """A split directory is missing a file or a file does not match its hash."""


def _read_jsonl(path: Path) -> list[str]:
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def load_inputs(directory: str | Path) -> list[CaseInput]:
    return [CaseInput.model_validate_json(x) for x in _read_jsonl(Path(directory) / "cases.jsonl")]


def load_labels(directory: str | Path) -> dict[str, GoldLabel]:
    labels = [GoldLabel.model_validate_json(x) for x in _read_jsonl(Path(directory) / "labels.jsonl")]
    return {lab.case_id: lab for lab in labels}


def load_world(directory: str | Path) -> World:
    return World.load(Path(directory) / "world.json")


def load_manifest(directory: str | Path) -> dict:
    path = Path(directory) / MANIFEST
    if not path.is_file():
        raise ManifestError(f"missing {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def verify_manifest(directory: str | Path) -> None:
    """Raise ``ManifestError`` if any listed file is missing or its sha256 differs."""
    directory = Path(directory)
    manifest = load_manifest(directory)
    files = manifest.get("files")
    if not isinstance(files, dict) or not files:
        raise ManifestError(f"{directory / MANIFEST} lists no files")
    for name, expected in sorted(files.items()):
        path = directory / name
        if not path.is_file():
            raise ManifestError(f"missing {path}")
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != expected:
            raise ManifestError(f"hash mismatch for {path}: {actual} != {expected}")


def load_eval_cases(directory: str | Path, *, verify: bool = True) -> list[EvalCase]:
    """For the harness only: inputs joined with their labels."""
    if verify:
        verify_manifest(directory)
    labels = load_labels(directory)
    inputs = load_inputs(directory)
    missing = [c.case_id for c in inputs if c.case_id not in labels]
    if missing or len(labels) != len(inputs):
        raise ManifestError(f"inputs and labels do not line up (missing labels: {missing[:5]})")
    return [EvalCase(input=c, label=labels[c.case_id]) for c in inputs]
