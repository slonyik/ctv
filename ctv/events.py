"""In-process pub/sub feeding the UI's Server-Sent Events stream."""
from __future__ import annotations

import asyncio
import json


class EventBus:
    def __init__(self) -> None:
        self._subs: set[asyncio.Queue] = set()

    def publish(self, type_: str, data: dict) -> None:
        msg = json.dumps({"type": type_, **data}, default=str)
        for q in list(self._subs):
            if q.full():  # slow client: drop oldest
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(msg)

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=200)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)
