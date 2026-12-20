"""Hash-chained audit trail (tamper detection) and the maker-checker review queue."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentz.audit import AuditIntegrityError, AuditTrail, head_path, read_head, verify
from agentz.models import Outcome, Segment
from agentz.review import ReviewError, ReviewQueue
from test_pipeline_support import FakeClock, agent, case, of_segment


def trail(tmp_path: Path, n: int = 4) -> tuple[Path, AuditTrail]:
    path = tmp_path / "audit.jsonl"
    audit = AuditTrail(path, clock=FakeClock())
    for i in range(n):
        audit.append(record_type="step", case_id="C1", step=f"S{i}", actor="CODE",
                     actor_id="agent", inputs={"i": i}, outputs={"value": i},
                     model_version=None, policy_version="policy-x")
    return path, audit


def lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


def write(path: Path, rows: list[str]) -> None:
    path.write_text("\n".join(rows) + "\n", encoding="utf-8")


def test_intact_chain_verifies_and_reopening_continues_it(tmp_path):
    path, audit = trail(tmp_path)
    assert verify(path, expected_head=audit.head).ok
    again = AuditTrail(path)
    again.append(record_type="step", case_id="C2", actor="CODE", actor_id="agent", inputs={},
                 outputs={}, model_version=None, policy_version=None)
    result = verify(path)
    assert result.ok and result.records == 5
    rec = json.loads(lines(path)[0])
    assert rec["prev_hash"] == "0" * 64 and rec["inputs_digest"] and rec["recorded_at"]


def test_edit_is_detected(tmp_path):
    path, _ = trail(tmp_path)
    rows = lines(path)
    rec = json.loads(rows[1])
    rec["outputs"]["value"] = 99
    rows[1] = json.dumps(rec, sort_keys=True)
    write(path, rows)
    result = verify(path)
    assert not result.ok and any("edited" in e for e in result.errors)


def test_deletion_is_detected(tmp_path):
    path, audit = trail(tmp_path)
    rows = lines(path)
    write(path, rows[:1] + rows[2:])
    assert not verify(path).ok
    write(path, rows[:-1])  # tail deletion: the chain is valid, the head sidecar is not
    assert not verify(path).ok
    assert not verify(path, expected_head=audit.head).ok
    assert "expected head" in verify(path).errors[-1]
    with pytest.raises(AuditIntegrityError):  # appending would hide the gap
        AuditTrail(path)
    head_path(path).unlink()  # whoever can edit the trail can edit the sidecar too
    assert verify(path).ok
    assert not verify(path, expected_head=audit.head).ok  # an externally kept head still works


def test_every_append_updates_the_head_sidecar(tmp_path):
    path, audit = trail(tmp_path)
    head = read_head(path)
    assert head == {"seq": 3, "hash": audit.head}
    assert verify(path).ok and verify(path).head == audit.head


def test_reordering_is_detected(tmp_path):
    path, _ = trail(tmp_path)
    rows = lines(path)
    rows[1], rows[2] = rows[2], rows[1]
    write(path, rows)
    result = verify(path)
    assert not result.ok and any("reordered" in e for e in result.errors)


# ------------------------------------------------------------------------ review


def queue_with(tmp_path: Path, segment: Segment) -> tuple[ReviewQueue, str, Path]:
    audit_path = tmp_path / "audit.jsonl"
    audit = AuditTrail(audit_path)
    queue = ReviewQueue(tmp_path / "review", audit=audit)
    result = agent().run(case(of_segment(segment)))
    queue.enqueue(result, maker="analyst-1", reason="test")
    return queue, result.case_id, audit_path


def test_maker_checker(tmp_path):
    queue, cid, audit_path = queue_with(tmp_path, Segment.HIGH_RISK)
    with pytest.raises(ReviewError, match="maker-checker"):
        queue.decide(cid, reviewer="analyst-1", action="approve")
    item = queue.decide(cid, reviewer="reviewer-2", action="decline", note="source of funds")
    assert item.status == "declined" and item.reviewer == "reviewer-2"
    assert queue.list() == [] and queue.list("declined")[0].case_id == cid
    with pytest.raises(ReviewError, match="already"):
        queue.decide(cid, reviewer="reviewer-3", action="approve")
    records = [json.loads(x) for x in lines(audit_path)]
    human = [r for r in records if r["record_type"] == "human_action"]
    assert len(human) == 1 and human[0]["actor"] == "HUMAN"
    assert human[0]["actor_id"] == "reviewer-2" and human[0]["outputs"]["maker"] == "analyst-1"
    assert verify(audit_path).ok


def test_return_sends_the_case_back(tmp_path):
    queue, cid, _ = queue_with(tmp_path, Segment.POSSIBLE_SANCTIONS)
    assert queue.decide(cid, reviewer="reviewer-2", action="return").status == "returned"


def test_confirmed_match_cannot_be_approved_through_the_queue(tmp_path):
    queue, cid, _ = queue_with(tmp_path, Segment.CONFIRMED_SANCTIONS)
    assert queue.get(cid).agent_outcome == Outcome.DECLINE
    with pytest.raises(ReviewError, match="confirmed sanctions"):
        queue.decide(cid, reviewer="reviewer-2", action="approve")
    assert queue.decide(cid, reviewer="reviewer-2", action="decline").status == "declined"


def test_queue_rejects_path_like_case_ids(tmp_path):
    queue = ReviewQueue(tmp_path / "q", audit=AuditTrail(tmp_path / "a.jsonl"))
    with pytest.raises(ReviewError):
        queue.get("../etc/passwd")
