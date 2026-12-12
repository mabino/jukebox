"""Change notification for server-sent events.

Subscribers receive a coalesced "something changed" signal and re-render their
own state (vote flags and permissions differ per person), so a burst of votes
costs each listener one render rather than one per vote.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any


class Hub:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any] | None]] = set()
        self.version = 0

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def changed(self) -> None:
        self.version += 1
        for queue in list(self._subscribers):
            if queue.empty():
                queue.put_nowait(None)

    def toast(self, message: str, *, to: str | None = None) -> None:
        """A transient notice (e.g. "couldn't download X"); to=email limits recipients."""
        event = {"message": message, "to": to}
        for queue in list(self._subscribers):
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(event)

    @contextlib.asynccontextmanager
    async def subscribe(self) -> AsyncIterator[asyncio.Queue[dict[str, Any] | None]]:
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=32)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)
