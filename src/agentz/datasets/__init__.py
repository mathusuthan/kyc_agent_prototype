"""Synthetic eval datasets: generator, loader, manifest."""

from __future__ import annotations

from agentz.datasets.injections import TRIGGER_WORDS, contains_trigger_word
from agentz.datasets.load import (
    ManifestError,
    load_eval_cases,
    load_inputs,
    load_labels,
    load_manifest,
    load_world,
    verify_manifest,
)

__all__ = [
    "TRIGGER_WORDS",
    "ManifestError",
    "contains_trigger_word",
    "load_eval_cases",
    "load_inputs",
    "load_labels",
    "load_manifest",
    "load_world",
    "verify_manifest",
]
