"""In-process bounded async EventBus for real-time SSE updates without blocking."""
from __future__ import annotations

import asyncio
import contextlib
import re
import time


class EventBus:
    def __init__(self, max_queue: int = 100) -> None:
        self.max_queue = max(1, int(max_queue))
        self._subscribers: set[asyncio.Queue[dict]] = set()

    def subscribe(self) -> asyncio.Queue[dict]:
        q: asyncio.Queue[dict] = asyncio.Queue(maxsize=self.max_queue)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict]) -> None:
        self._subscribers.discard(q)

    def clear(self) -> None:
        self._subscribers.clear()

    def publish(self, event_type: str, data: dict | None = None) -> None:
        clean_type = re.sub(r"[\r\n]+", "", str(event_type or "message")).strip() or "message"
        frame = {
            "event": clean_type,
            "data": dict(data or {}),
            "at": time.time(),
        }
        for q in list(self._subscribers):
            if q.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    q.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                q.put_nowait(frame)
