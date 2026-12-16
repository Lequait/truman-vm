from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from truman_vm.core.models import SimEvent

Subscriber = Callable[[SimEvent], Awaitable[None]]


class EventBus:
    """Async broadcast hub pushing real-time SimEvents to WebSocket clients & hooks."""

    def __init__(self) -> None:
        self._queues: set[asyncio.Queue[SimEvent]] = set()
        self._callbacks: list[Subscriber] = []

    def subscribe_queue(self) -> asyncio.Queue[SimEvent]:
        q: asyncio.Queue[SimEvent] = asyncio.Queue(maxsize=256)
        self._queues.add(q)
        return q

    def unsubscribe_queue(self, q: asyncio.Queue[SimEvent]) -> None:
        self._queues.discard(q)

    def add_callback(self, cb: Subscriber) -> None:
        self._callbacks.append(cb)

    async def publish(self, event: SimEvent) -> None:
        for q in list(self._queues):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                    q.put_nowait(event)
                except asyncio.QueueEmpty:
                    pass
        for cb in list(self._callbacks):
            try:
                await cb(event)
            except Exception:
                # Non-fatal hook errors must not break the simulation bus.
                pass
