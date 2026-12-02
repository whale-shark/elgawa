"""In-memory log ring + live fan-out for the web console (stdlib only)."""
from __future__ import annotations

import itertools
import logging
import queue
from collections import deque


class RingSink(logging.Handler):
    """Retains the last `capacity` log records and pushes each new record
    to every subscriber queue. The console reads the ring first (so a page
    opened later still shows history) and then follows live records."""

    def __init__(self, capacity: int = 800) -> None:
        super().__init__()
        self.ring = deque(maxlen=max(50, int(capacity)))
        self._seq = itertools.count(1)
        self._subs: list[queue.Queue] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            entry = {
                "seq": next(self._seq),
                "ts": record.created,
                "level": record.levelname,
                "name": record.name,
                "msg": record.getMessage(),
            }
        except Exception:  # never break logging over the console
            return
        self.ring.append(entry)
        for q in list(self._subs):
            try:
                q.put_nowait(entry)
            except Exception:
                pass  # slow subscriber: drop, never block the bridge

    def since(self, after_seq: int = 0, limit: int = 200) -> list[dict]:
        return [e for e in self.ring if e["seq"] > after_seq][-limit:]

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=1000)
        self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        try:
            self._subs.remove(q)
        except ValueError:
            pass
