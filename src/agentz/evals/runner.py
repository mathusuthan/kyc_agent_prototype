"""Run an agent over a split and record one result per case.

The agent receives ``CaseInput`` only: never a label, a segment or an
``EvalCase``. The factory is called once per case with the split's world, so
every case gets fresh sources and fresh fault counters. A crash is recorded as
a failed case, never skipped.
"""

from __future__ import annotations

import hashlib
import math
import subprocess
import time
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from agentz.config import Settings
from agentz.contracts import KycAgent
from agentz.evals.splits import REPO_ROOT, SplitData
from agentz.models import CaseInput, CaseResult, ModelUsage
from agentz.sources.world import World

__all__ = [
    "AgentFactory",
    "AgentSpec",
    "CaseRecord",
    "MutantFactory",
    "RunManifest",
    "RunOutput",
    "config_sha256",
    "git_commit",
    "load_records",
    "run_split",
    "spread_sample",
    "stratified_sample",
]

AgentFactory = Callable[[World], KycAgent]
MutantFactory = Callable[[World, frozenset[str], bool], KycAgent]
"""(world, defect switches, compliance guardrail on) -> the same agent with defects switched on."""


@dataclass(frozen=True)
class AgentSpec:
    """An agent under test and what the scorecard must say about it."""

    label: str
    factory: AgentFactory
    release_valid: bool
    """True only for the real pipeline on a real model. Stand-ins are never release-valid."""
    model_ids: dict[str, str] = field(default_factory=dict)
    mutant: MutantFactory | None = None
    """Set for agents with real defect switches (the pipeline); the matrix uses it."""


class CaseRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: str
    result: CaseResult | None
    crashed: bool
    error: str | None = None
    wall_ms: int

    @property
    def latency_ms(self) -> int:
        """The larger of measured wall time and the latency the agent reported."""
        reported = self.result.latency_ms if self.result is not None else 0
        return max(self.wall_ms, reported)

    @property
    def cost_usd(self) -> float:
        return self.result.usage.cost_usd if self.result is not None else 0.0


class RunManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    split: str
    started_at: str
    agent_label: str
    model_ids: dict[str, str]
    release_valid: bool
    dataset_manifest_sha256: str
    dataset_manifest_verified: bool
    dataset_manifest_error: str | None
    config_sha256: str
    git_commit: str | None
    cases_total: int
    cases_run: int
    partial: bool
    limit: int | None
    crashed: int
    aggregate_only: bool
    usage: ModelUsage
    mode: Literal["live", "batch"] = "live"
    """batch: model calls went through the Message Batches API; latency is not measured."""


@dataclass(frozen=True)
class RunOutput:
    manifest: RunManifest
    records: list[CaseRecord]
    run_dir: Path | None


def config_sha256(settings: Settings) -> str:
    return hashlib.sha256(settings.model_dump_json().encode()).hexdigest()


def git_commit() -> str | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    sha = out.stdout.strip()
    return sha if out.returncode == 0 and sha else None


def stratified_sample(split: SplitData, limit: int, seed: int) -> list[CaseInput]:
    """Pick ``limit`` cases, proportional per segment (at least one each), deterministic.

    Uses labels only to choose which cases run; the agent still sees inputs only.
    """
    by_segment: dict[str, list[CaseInput]] = defaultdict(list)
    for case in split.inputs:
        by_segment[split.labels[case.case_id].segment.value].append(case)
    total = len(split.inputs)
    if limit >= total:
        return list(split.inputs)

    def rank(case: CaseInput) -> str:
        return hashlib.sha256(f"{seed}:{case.case_id}".encode()).hexdigest()

    quotas = {s: max(1, math.floor(limit * len(c) / total)) for s, c in by_segment.items()}
    remainders = sorted(
        by_segment, key=lambda s: (-(limit * len(by_segment[s]) / total) % 1, s)
    )
    i = 0
    while sum(quotas.values()) < limit and i < 10 * len(remainders):
        s = remainders[i % len(remainders)]
        if quotas[s] < len(by_segment[s]):
            quotas[s] += 1
        i += 1
    chosen = [
        c for s, cases in by_segment.items() for c in sorted(cases, key=rank)[: quotas[s]]
    ]
    return sorted(chosen, key=lambda c: c.case_id)


def spread_sample(split: SplitData, n: int, seed: int) -> list[CaseInput]:
    """Exactly ``min(n, cases)`` cases, spread over segments as far as ``n`` allows.

    Below the number of segments, one case from each of the ``n`` largest segments
    (ties by name); otherwise one per segment and the rest in proportion to segment
    size (largest remainder). Deterministic for a given seed. Uses labels only to
    choose which cases run.
    """
    by_segment: dict[str, list[CaseInput]] = defaultdict(list)
    for case in split.inputs:
        by_segment[split.labels[case.case_id].segment.value].append(case)
    total = len(split.inputs)
    n = max(0, min(n, total))
    order = sorted(by_segment, key=lambda s: (-len(by_segment[s]), s))
    quotas = dict.fromkeys(order, 0)
    if n < len(order):
        for s in order[:n]:
            quotas[s] = 1
    else:
        rest = n - len(order)
        spare = {s: len(by_segment[s]) - 1 for s in order}
        pool = sum(spare.values())
        shares = {s: rest * spare[s] / pool if pool else 0.0 for s in order}
        for s in order:
            quotas[s] = 1 + min(spare[s], math.floor(shares[s]))
        for s in sorted(order, key=lambda s: (-(shares[s] % 1), order.index(s))):
            if sum(quotas.values()) >= n:
                break
            if quotas[s] < len(by_segment[s]):
                quotas[s] += 1
        while sum(quotas.values()) < n:  # rounding left a gap: fill any segment with room
            s = next(s for s in order if quotas[s] < len(by_segment[s]))
            quotas[s] += 1

    def rank(case: CaseInput) -> str:
        return hashlib.sha256(f"{seed}:{case.case_id}".encode()).hexdigest()

    chosen = [c for s in order for c in sorted(by_segment[s], key=rank)[: quotas[s]]]
    return sorted(chosen, key=lambda c: c.case_id)


def _run_case(spec: AgentSpec, world: World, case: CaseInput, clock: Callable[[], float]) -> CaseRecord:
    start = clock()
    try:
        agent = spec.factory(world)
        result = agent.run(case.model_copy(deep=True))
        if not isinstance(result, CaseResult):
            raise TypeError(f"agent returned {type(result).__name__}, not CaseResult")
        if result.case_id != case.case_id:
            raise ValueError(f"agent returned case_id {result.case_id!r} for {case.case_id!r}")
        # Round-trip so a later mutation by the agent cannot change what we score.
        result = CaseResult.model_validate_json(result.model_dump_json())
        error, crashed = None, False
    except Exception as exc:  # noqa: BLE001 - every agent failure is a recorded case failure
        result, crashed = None, True
        error = f"{type(exc).__name__}: {exc}"
    wall_ms = round((clock() - start) * 1000)
    return CaseRecord(
        case_id=case.case_id, result=result, crashed=crashed, error=error, wall_ms=wall_ms
    )


def run_split(
    spec: AgentSpec,
    split: SplitData,
    settings: Settings,
    *,
    runs_root: Path | None,
    run_id: str | None = None,
    limit: int | None = None,
    clock: Callable[[], float] = time.perf_counter,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    mode: Literal["live", "batch"] = "live",
    cases: Sequence[CaseInput] | None = None,
) -> RunOutput:
    """Run ``spec`` over ``split``; write ``runs/<run_id>/`` when ``runs_root`` is given.

    ``cases`` (a chosen subset, e.g. the live latency sample) overrides ``limit``'s
    stratified sample. Per-case results go to ``results.jsonl`` except for an
    aggregate-only (held-out) split, where only the manifest is written.
    """
    started = now()
    if cases is not None:
        cases = list(cases)
    elif limit is not None:
        cases = stratified_sample(split, limit, settings.evals.seed)
    else:
        cases = list(split.inputs)
    records = [_run_case(spec, split.world, case, clock) for case in cases]
    usage = ModelUsage()
    for rec in records:
        if rec.result is not None:
            usage = usage.add(rec.result.usage)
    rid = run_id or f"{split.name}-{_slug(spec.label)}-{started.strftime('%Y%m%dT%H%M%SZ')}"
    manifest = RunManifest(
        run_id=rid,
        split=split.name,
        started_at=started.isoformat(),
        agent_label=spec.label,
        model_ids=dict(spec.model_ids),
        release_valid=spec.release_valid,
        dataset_manifest_sha256=split.manifest_sha256,
        dataset_manifest_verified=split.manifest_verified,
        dataset_manifest_error=split.manifest_error,
        config_sha256=config_sha256(settings),
        git_commit=git_commit(),
        cases_total=len(split.inputs),
        cases_run=len(records),
        partial=len(records) < len(split.inputs),
        limit=limit,
        crashed=sum(r.crashed for r in records),
        aggregate_only=split.aggregate_only,
        usage=usage,
        mode=mode,
    )
    run_dir = None
    if runs_root is not None:
        run_dir = runs_root / rid
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "manifest.json").write_text(manifest.model_dump_json(indent=2) + "\n")
        if not split.aggregate_only:
            with open(run_dir / "results.jsonl", "w", encoding="utf-8") as fh:
                for rec in records:
                    fh.write(rec.model_dump_json() + "\n")
    return RunOutput(manifest=manifest, records=records, run_dir=run_dir)


def load_records(run_dir: Path) -> tuple[RunManifest, list[CaseRecord]]:
    manifest = RunManifest.model_validate_json((run_dir / "manifest.json").read_text())
    lines = (run_dir / "results.jsonl").read_text(encoding="utf-8").splitlines()
    return manifest, [CaseRecord.model_validate_json(x) for x in lines if x.strip()]


def _slug(text: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in text)[:40] or "agent"
