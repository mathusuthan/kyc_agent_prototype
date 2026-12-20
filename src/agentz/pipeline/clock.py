"""A clock whose ``sleep`` advances time without waiting.

Used for offline runs (the stub agent, the mutation matrix): retry back-offs and
the ``slow`` defect still show in the latency the pipeline reports, but cost no
wall time. Production runs use the real clock and ``time.sleep``.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

__all__ = ["VirtualClock"]


def _utc_now() -> datetime:
    return datetime.now(UTC)


class VirtualClock:
    """Real time plus every virtual sleep so far. Pass ``now`` and ``sleep`` to ``build_agent``."""

    def __init__(self, base: Callable[[], datetime] = _utc_now):
        self._base = base
        self._lock = threading.Lock()
        self.slept_s = 0.0

    def now(self) -> datetime:
        with self._lock:
            offset = self.slept_s
        return self._base() + timedelta(seconds=offset)

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.slept_s += max(0.0, float(seconds))
