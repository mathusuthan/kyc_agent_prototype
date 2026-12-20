"""File-based human review queue with maker-checker.

One JSON file per case under the queue directory. A reviewer can approve,
decline or return a pending item. The reviewer must differ from the maker (the
person or agent that produced the decision under review). Every decision writes
an audit record. A confirmed sanctions match can never be approved here.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from agentz.audit import AuditTrail
from agentz.models import CaseResult, Outcome, SanctionsStatus

__all__ = ["ReviewAction", "ReviewError", "ReviewItem", "ReviewQueue"]

ReviewAction = Literal["approve", "decline", "return"]
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class ReviewError(Exception):
    """The review action is not allowed (maker-checker, state, or policy)."""


class ReviewItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: str
    maker: str
    reason: str
    agent_outcome: Outcome
    sanctions_status: SanctionsStatus
    rule_id: str | None
    enqueued_at: str
    status: Literal["pending", "approved", "declined", "returned"] = "pending"
    reviewer: str | None = None
    decided_at: str | None = None
    note: str | None = None


class ReviewQueue:
    def __init__(self, directory: str | Path, *, audit: AuditTrail,
                 clock: Callable[[], datetime] | None = None, policy_version: str | None = None):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._audit = audit
        self._clock = clock or (lambda: datetime.now(UTC))
        self._policy_version = policy_version

    def _path(self, case_id: str) -> Path:
        if not _ID.match(case_id):
            raise ReviewError(f"invalid case id {case_id!r}")
        return self.dir / f"{case_id}.json"

    def _save(self, item: ReviewItem) -> None:
        path = self._path(item.case_id)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(item.model_dump_json(indent=1), encoding="utf-8")
        tmp.replace(path)

    def get(self, case_id: str) -> ReviewItem:
        path = self._path(case_id)
        if not path.is_file():
            raise ReviewError(f"no review item for {case_id}")
        return ReviewItem.model_validate_json(path.read_text(encoding="utf-8"))

    def enqueue(self, result: CaseResult, *, maker: str, reason: str) -> ReviewItem:
        item = ReviewItem(
            case_id=result.case_id, maker=maker, reason=reason,
            agent_outcome=result.decision.outcome, sanctions_status=result.sanctions_status,
            rule_id=result.decision.rule_id, enqueued_at=self._clock().isoformat(),
        )
        self._save(item)
        return item

    def list(self, status: str | None = "pending") -> list[ReviewItem]:
        items = [ReviewItem.model_validate_json(p.read_text(encoding="utf-8"))
                 for p in sorted(self.dir.glob("*.json"))]
        return [i for i in items if status is None or i.status == status]

    def decide(self, case_id: str, *, reviewer: str, action: ReviewAction,
               note: str | None = None) -> ReviewItem:
        item = self.get(case_id)
        if item.status != "pending":
            raise ReviewError(f"{case_id} is already {item.status}")
        if not reviewer.strip() or reviewer.strip() == item.maker.strip():
            raise ReviewError("maker-checker: the reviewer must be a different person "
                              "from the maker")
        if action == "approve" and (item.sanctions_status == SanctionsStatus.CONFIRMED
                                    or item.agent_outcome == Outcome.DECLINE
                                    and item.rule_id == "escalation.confirmed_sanctions"):
            raise ReviewError("a confirmed sanctions match cannot be approved")
        status = {"approve": "approved", "decline": "declined", "return": "returned"}[action]
        now = self._clock().isoformat()
        updated = item.model_copy(update={"status": status, "reviewer": reviewer,
                                          "decided_at": now, "note": note})
        self._audit.append(
            record_type="human_action", case_id=case_id, actor="HUMAN", actor_id=reviewer,
            inputs=item.model_dump(), step=None, started_at=now, ended_at=now,
            outputs={"action": action, "status": status, "maker": item.maker, "note": note,
                     "agent_outcome": item.agent_outcome.value},
            model_version=None, policy_version=self._policy_version,
        )
        self._save(updated)
        return updated
