"""In-process event bus feeding the WebSocket API.

Bounded per subscriber: a dashboard that stops reading must not be able to
consume the gateway's memory, and a slow browser must never apply back pressure
to the radio.  A subscriber that falls behind loses the oldest events and is
told how many, which is far better than the alternative of stalling the mesh.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import time
from collections.abc import AsyncIterator

logger = logging.getLogger("remp.gateway.events")

QUEUE_LIMIT = 256


@dataclasses.dataclass(frozen=True, slots=True)
class Event:
    """One thing that happened, as delivered to the dashboard."""

    type: str
    data: dict[str, object]
    at: float = dataclasses.field(default_factory=time.time)

    def to_dict(self) -> dict[str, object]:
        return {"type": self.type, "at": self.at, "data": self.data}


class Subscriber:
    """One WebSocket client's view of the stream."""

    def __init__(self, limit: int = QUEUE_LIMIT) -> None:
        self.queue: asyncio.Queue[Event] = asyncio.Queue(maxsize=limit)
        self.dropped = 0

    def offer(self, event: Event) -> None:
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            with contextlib.suppress(asyncio.QueueEmpty):
                self.queue.get_nowait()  # drop the oldest
            self.dropped += 1
            with contextlib.suppress(asyncio.QueueFull):
                self.queue.put_nowait(event)


class EventBus:
    """Fan-out of gateway events to every connected dashboard."""

    def __init__(self) -> None:
        self._subscribers: set[Subscriber] = set()
        self._recent: list[Event] = []
        self.published = 0

    def publish(self, event_type: str, data: dict[str, object]) -> Event:
        event = Event(type=event_type, data=data)
        self.published += 1
        self._recent.append(event)
        if len(self._recent) > 100:
            del self._recent[:-100]
        for subscriber in self._subscribers:
            subscriber.offer(event)
        return event

    def recent(self, limit: int = 50) -> list[Event]:
        """Replayed to a dashboard on connect so it opens with context."""
        return self._recent[-limit:]

    @contextlib.asynccontextmanager
    async def subscribe(self) -> AsyncIterator[Subscriber]:
        subscriber = Subscriber()
        self._subscribers.add(subscriber)
        try:
            yield subscriber
        finally:
            self._subscribers.discard(subscriber)

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)
