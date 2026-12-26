"""In-process pub/sub feeding the UI's Server-Sent Events stream."""
from __future__ import annotations

import asyncio
import json


class EventBus:
    def __init__(self) -> None:
        self._subs: dict[asyncio.Queue, dict | None] = {}   # queue -> the listening user (None = guest)

    def publish(self, type_: str, data: dict, only_for: int | None = None) -> None:
        """only_for: a user id. The event then reaches only that user and admins (private jobs, personal toasts)."""
        msg = json.dumps({"type": type_, **data}, default=str)
        for q, user in list(self._subs.items()):
            if only_for is not None and not (user and (user["id"] == only_for or user["is_admin"])):
                continue
            if q.full():  # slow client: drop oldest
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(msg)

    def subscribe(self, user: dict | None = None) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=200)
        self._subs[q] = user
        return q

    def disconnect_user(self, user_id: int) -> None:
        """End this user's streams (they connected as who they were then: admin rights, a deleted account). The
        browser reconnects by itself and is signed in again as who they are now."""
        for q, user in list(self._subs.items()):
            if user and user["id"] == user_id:
                self._subs.pop(q, None)
                if q.full():
                    q.get_nowait()
                q.put_nowait(None)   # the stream ends at this

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.pop(q, None)
