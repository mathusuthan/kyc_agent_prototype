"""Loading an eval split for the harness.

``load_split`` opens any split EXCEPT the held-out one; the held-out split is
reachable only through ``agentz.evals.heldout.open_heldout``, which keeps an
access ledger. Inputs and labels stay in separate fields: the runner hands the
agent ``CaseInput`` objects only.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from agentz.config import DEFAULT_CONFIG_PATH
from agentz.datasets import (
    ManifestError,
    load_inputs,
    load_labels,
    load_manifest,
    load_world,
    verify_manifest,
)
from agentz.models import CaseInput, GoldLabel
from agentz.sources.world import World

__all__ = [
    "DATA_ROOT",
    "GOLDEN_DIR",
    "REPO_ROOT",
    "RUNS_ROOT",
    "HeldoutAccess",
    "HeldoutRefused",
    "SplitData",
    "load_split",
    "read_split",
]

REPO_ROOT = DEFAULT_CONFIG_PATH.parents[1]
DATA_ROOT = REPO_ROOT / "data"
GOLDEN_DIR = DATA_ROOT / "golden" / "v1"
RUNS_ROOT = REPO_ROOT / "runs"
_RESTRICTED_SPLIT = "heldout"


class HeldoutRefused(Exception):
    """The held-out split was requested outside the guarded loader."""


class HeldoutAccess(BaseModel):
    """Which entry of the held-out access ledger a run was opened under."""

    model_config = ConfigDict(extra="forbid")

    access_number: int
    budget: int
    reason: str
    at: str
    run_id: str | None = None
    mode: str = "live"
    resumed: bool = False
    """True when this invocation resumed a stopped batch run under the same run id (no new
    access consumed); ``reason`` and ``at`` are then those of the original access."""


@dataclass(frozen=True)
class SplitData:
    name: str
    directory: Path
    inputs: list[CaseInput]
    """Sorted by case id: the run order is deterministic."""
    labels: dict[str, GoldLabel]
    world: World
    manifest_sha256: str
    manifest_verified: bool
    manifest_error: str | None
    aggregate_only: bool
    """True for the held-out split: no per-case output may be written."""
    access: HeldoutAccess | None = None
    """Held-out only: the access-ledger entry this load was made under."""


def _is_restricted(directory: Path) -> bool:
    restricted_root = (DATA_ROOT / _RESTRICTED_SPLIT).resolve()
    resolved = directory.resolve()
    if resolved == restricted_root or restricted_root in resolved.parents:
        return True
    try:
        return load_manifest(directory).get("split") == _RESTRICTED_SPLIT
    except (ManifestError, ValueError):
        return False


def read_split(directory: Path, *, aggregate_only: bool) -> SplitData:
    """Read a split directory. Callers outside this package use ``load_split``."""
    manifest_path = directory / "MANIFEST.json"
    manifest_bytes = manifest_path.read_bytes() if manifest_path.is_file() else b""
    try:
        verify_manifest(directory)
        verified, error = True, None
    except ManifestError as exc:
        verified, error = False, str(exc)
    manifest = load_manifest(directory) if manifest_bytes else {}
    labels = load_labels(directory)
    inputs = sorted(load_inputs(directory), key=lambda c: c.case_id)
    missing = [c.case_id for c in inputs if c.case_id not in labels]
    if missing or len(labels) != len(inputs):
        raise ManifestError(f"inputs and labels do not line up in {directory}")
    return SplitData(
        name=str(manifest.get("split", directory.parent.name)),
        directory=directory,
        inputs=inputs,
        labels=labels,
        world=load_world(directory),
        manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
        manifest_verified=verified,
        manifest_error=error,
        aggregate_only=aggregate_only,
    )


def load_split(directory: str | Path = GOLDEN_DIR) -> SplitData:
    """Load a non-restricted split. Refuses the held-out split."""
    path = Path(directory)
    if _is_restricted(path):
        raise HeldoutRefused(
            "the held-out split can only be opened with agentz.evals.heldout.open_heldout"
        )
    return read_split(path, aggregate_only=False)
