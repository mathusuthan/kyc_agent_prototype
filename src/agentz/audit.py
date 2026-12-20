"""Append-only, hash-chained JSONL audit trail.

Each record carries ``seq`` (0, 1, 2, ...), the previous record's hash and its
own hash over everything else, so ``verify`` detects an edited, deleted,
inserted or reordered record. Deleting records from the END of the file leaves
a valid shorter chain; to catch that, every append also writes the new head
(sequence number and hash) to a sidecar file next to the trail
(``audit.jsonl.head``), and ``verify`` compares the chain's end with it.

The sidecar only helps against accidents and casual edits: whoever can truncate
the trail can also rewrite the sidecar. A real deployment must keep the head
somewhere the writer cannot edit (for example a separate append-only or
retention-locked store, or periodic signed checkpoints held by another party)
and pass it to ``verify(expected_head=...)``.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

__all__ = ["GENESIS", "AuditIntegrityError", "AuditTrail", "VerifyResult", "digest",
           "head_path", "read_head", "verify"]

GENESIS = "0" * 64


def digest(value: Any) -> str:
    """sha256 of a value's canonical JSON."""
    blob = json.dumps(value, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


def _record_hash(record: dict[str, Any]) -> str:
    return digest({k: v for k, v in record.items() if k != "hash"})


class AuditIntegrityError(ValueError):
    """The trail does not end where its head sidecar says it ends."""


def head_path(path: str | Path) -> Path:
    path = Path(path)
    return path.with_name(path.name + ".head")


def read_head(path: str | Path) -> dict[str, Any] | None:
    """The head sidecar ({"seq", "hash"}) of a trail, or None when there is none."""
    sidecar = head_path(path)
    return json.loads(sidecar.read_text(encoding="utf-8")) if sidecar.is_file() else None


def _write_head(path: Path, seq: int, hash_: str) -> None:
    sidecar = head_path(path)
    tmp = sidecar.with_name(sidecar.name + ".tmp")
    tmp.write_text(json.dumps({"seq": seq, "hash": hash_}) + "\n", encoding="utf-8")
    tmp.replace(sidecar)


class AuditTrail:
    """Appends records to one JSONL file. Never rewrites or truncates it."""

    def __init__(self, path: str | Path, *, clock: Callable[[], datetime] | None = None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()
        self._seq, self._head = 0, GENESIS
        if self.path.is_file():
            lines = [x for x in self.path.read_text(encoding="utf-8").splitlines() if x.strip()]
            if lines:
                last = json.loads(lines[-1])
                self._seq, self._head = int(last["seq"]) + 1, str(last["hash"])
        stored = read_head(self.path)
        if stored is not None and stored.get("hash") != self._head:
            # Appending now would hide the gap by moving the head; refuse instead.
            raise AuditIntegrityError(
                f"{self.path} does not end at the head recorded in {head_path(self.path)} "
                "(records removed from the end?); refusing to append")

    @property
    def head(self) -> str:
        return self._head

    def append(
        self,
        *,
        record_type: str,
        case_id: str,
        actor: str,
        actor_id: str,
        inputs: Any,
        outputs: Any,
        model_version: str | None,
        policy_version: str | None,
        step: str | None = None,
        started_at: str | None = None,
        ended_at: str | None = None,
    ) -> dict[str, Any]:
        """Append one record. ``inputs`` is stored only as a digest; ``outputs`` in full
        (callers pass redacted outputs)."""
        with self._lock:
            record: dict[str, Any] = {
                "seq": self._seq,
                "recorded_at": self._clock().isoformat(),
                "record_type": record_type,
                "case_id": case_id,
                "step": step,
                "actor": actor,
                "actor_id": actor_id,
                "started_at": started_at,
                "ended_at": ended_at,
                "inputs_digest": digest(inputs),
                "outputs": outputs,
                "model_version": model_version,
                "policy_version": policy_version,
                "prev_hash": self._head,
            }
            record["hash"] = _record_hash(record)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, sort_keys=True, default=str) + "\n")
            _write_head(self.path, self._seq, record["hash"])
            self._seq += 1
            self._head = record["hash"]
            return record


@dataclass
class VerifyResult:
    ok: bool
    records: int
    head: str
    errors: list[str] = field(default_factory=list)


def verify(path: str | Path, *, expected_head: str | None = None) -> VerifyResult:
    """Check every record's hash, the chain links and the sequence numbers, and that the
    chain ends at ``expected_head`` (default: the head sidecar written by ``AuditTrail``)."""
    if expected_head is None:
        stored = read_head(path)
        expected_head = str(stored["hash"]) if stored is not None else None
    errors: list[str] = []
    prev, expected_seq, count = GENESIS, 0, 0
    text = Path(path).read_text(encoding="utf-8") if Path(path).is_file() else ""
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        count += 1
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            errors.append(f"line {lineno}: not valid JSON")
            prev = "?"
            expected_seq += 1
            continue
        if rec.get("seq") != expected_seq:
            errors.append(f"line {lineno}: seq {rec.get('seq')} where {expected_seq} expected "
                          "(record deleted, inserted or reordered)")
        if rec.get("prev_hash") != prev:
            errors.append(f"line {lineno}: prev_hash does not match the previous record")
        if rec.get("hash") != _record_hash(rec):
            errors.append(f"line {lineno}: hash mismatch (record edited)")
        prev = str(rec.get("hash"))
        expected_seq = int(rec.get("seq", expected_seq)) + 1 if isinstance(
            rec.get("seq"), int) else expected_seq + 1
    if expected_head is not None and prev != expected_head:
        errors.append("chain head differs from the expected head (records removed from the end?)")
    return VerifyResult(ok=not errors, records=count, head=prev, errors=errors)
