"""The only way to open the held-out split.

Every load needs a written reason and appends to an access ledger
(``runs/heldout-access.jsonl``). Once the ledger holds the configured budget
of accesses, further loads are refused: the split is spent and needs
regenerating. A held-out split is aggregate-only: the runner writes no
per-case results for it and the scorecard keeps no case ids.

Accesses are counted per run. A run with a run id consumes one access the first time it
opens the split; resuming a stopped BATCH run under the same run id (``resumable``)
consumes none: the ledger gets a ``resume`` line, which is not counted. Any other reuse of
a run id already in the ledger is refused, so one access never covers two evaluations.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from agentz.config import Settings
from agentz.evals.runner import git_commit
from agentz.evals.splits import DATA_ROOT, RUNS_ROOT, HeldoutAccess, SplitData, read_split

__all__ = [
    "HELDOUT_DIR",
    "LEDGER_PATH",
    "HeldoutBudgetExceeded",
    "HeldoutReasonMissing",
    "HeldoutRunIdUsed",
    "ledger_count",
    "ledger_entry",
    "open_heldout",
]

HELDOUT_DIR = DATA_ROOT / "heldout" / "v1"
LEDGER_PATH = RUNS_ROOT / "heldout-access.jsonl"
MIN_REASON_CHARS = 15
RESUME_EVENT = "resume"


class HeldoutReasonMissing(ValueError):
    """No (or a too short) reason was given for opening the held-out split."""


class HeldoutBudgetExceeded(RuntimeError):
    """The access ledger already holds the configured number of held-out loads."""


class HeldoutRunIdUsed(RuntimeError):
    """The run id already has an access, and this is not the resume of a stopped batch run."""


def _lines(ledger: Path) -> list[str]:
    if not ledger.is_file():
        return []
    return [line for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]


def _parse(line: str) -> dict | None:
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    return entry if isinstance(entry, dict) else None


def ledger_count(ledger: Path = LEDGER_PATH) -> int:
    """Accesses consumed: every line except ``resume`` lines (an unreadable line counts)."""
    return sum(1 for line in _lines(ledger)
               if (_parse(line) or {}).get("event") != RESUME_EVENT)


def ledger_entry(run_id: str, ledger: Path = LEDGER_PATH) -> dict | None:
    """The access a run id consumed, or ``None``."""
    for line in _lines(ledger):
        entry = _parse(line)
        if entry and entry.get("event") != RESUME_EVENT and entry.get("run_id") == run_id:
            return entry
    return None


def open_heldout(
    reason: str,
    settings: Settings,
    *,
    ledger: Path = LEDGER_PATH,
    directory: Path = HELDOUT_DIR,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    run_id: str | None = None,
    mode: str = "live",
    resumable: bool = False,
) -> SplitData:
    """Load the held-out split for one evaluation, recording why.

    ``run_id``: the run this load is for. ``resumable``: the caller found that run stopped
    before it finished (batch mode, no scorecard yet); if the ledger already holds that
    run id's access, from a batch run, this load consumes none."""
    if not isinstance(reason, str) or len(reason.strip()) < MIN_REASON_CHARS:
        raise HeldoutReasonMissing(
            f"opening the held-out split needs a reason of at least {MIN_REASON_CHARS} characters"
        )
    budget = settings.evals.heldout_access_budget
    previous = ledger_entry(run_id, ledger) if run_id is not None else None
    if previous is not None:
        if not (resumable and mode == "batch" and previous.get("mode") == "batch"):
            raise HeldoutRunIdUsed(
                f"run id {run_id!r} already used held-out access #{previous.get('access_number')}"
                " and is not a stopped batch run to resume; give the evaluation a new --run-id "
                "(it will consume a new access)")
        _append(ledger, {"event": RESUME_EVENT, "at": now().isoformat(),
                         "reason": reason.strip(), "run_id": run_id,
                         "resumes_access_number": previous.get("access_number"),
                         "git_commit": git_commit()})
        access = HeldoutAccess(access_number=int(previous.get("access_number") or 0),
                               budget=budget, reason=str(previous.get("reason", "")),
                               at=str(previous.get("at", "")), run_id=run_id, mode=mode,
                               resumed=True)
        return _read(directory, access)
    used = ledger_count(ledger)
    if used >= budget:
        raise HeldoutBudgetExceeded(
            f"the held-out split has been opened {used} times (budget {budget}); it is spent. "
            "Regenerate it with a new seed before using it again."
        )
    entry = {
        "at": now().isoformat(),
        "reason": reason.strip(),
        "access_number": used + 1,
        "budget": budget,
        "git_commit": git_commit(),
        "directory": str(directory),
        "run_id": run_id,
        "mode": mode,
    }
    _append(ledger, entry)
    access = HeldoutAccess(access_number=used + 1, budget=budget, reason=entry["reason"],
                           at=entry["at"], run_id=run_id, mode=mode)
    return _read(directory, access)


def _append(ledger: Path, entry: dict) -> None:
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with open(ledger, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")


def _read(directory: Path, access: HeldoutAccess) -> SplitData:
    return dataclasses.replace(read_split(directory, aggregate_only=True), access=access)
