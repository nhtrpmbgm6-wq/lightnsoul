"""Store-and-forward outbox.

This is the component that makes the platform usable when a phone has been out
of range for six hours.  Its contract:

* Nothing is ever lost silently.  A message leaves the outbox only by reaching
  a terminal status, and every transition is recorded.
* Priority beats age.  A P1 queued a second ago goes before a P4 queued
  yesterday, always.
* Retries back off exponentially with de-synchronising jitter, and keep going
  for as long as the priority's policy allows - 24 hours for P1.
* The queue survives a reboot: state lives in a :class:`MessageStore`, and the
  outbox holds no authoritative state of its own.
"""

from __future__ import annotations

import abc
import dataclasses
import logging
import random
import time

from remp import Frame, MessageStatus, Priority
from transport_core import TransportKind

from .engine import RoutePlan, RoutingEngine
from .policy import (
    CARRY_FORWARD_ATTEMPTS,
    CARRY_FORWARD_INTERVAL_SECONDS,
    CARRY_FORWARD_TTL_SECONDS,
    backoff_delay,
)

logger = logging.getLogger("remp.outbox")

#: Fraction of the computed backoff that may be shaved off at random, to break
#: up the thundering herd when a gateway comes back and every handset in the
#: neighbourhood retries at once.
JITTER_FRACTION = 0.30


@dataclasses.dataclass(slots=True)
class OutboxEntry:
    """One message awaiting delivery, with its full retry state."""

    frame: Frame
    status: MessageStatus = MessageStatus.QUEUED
    attempts: int = 0
    created_at: float = 0.0
    next_attempt_at: float = 0.0
    expires_at: float = 0.0
    last_error: str = ""
    transports_tried: tuple[TransportKind, ...] = ()
    delivered_via: tuple[TransportKind, ...] = ()
    acknowledged_at: float | None = None
    carry: bool = False
    """True when this node is only *carrying* the frame for someone else.

    A carried entry is re-offered a few times so that a node which later meets
    a peer it could not reach before still passes the message on.  It is never
    waiting for an ACK - the acknowledgement belongs to the originator - so it
    retires once its small offer budget is spent."""

    @property
    def message_id(self) -> bytes:
        return self.frame.message_id

    @property
    def priority(self) -> Priority:
        return self.frame.priority

    @property
    def terminal(self) -> bool:
        from remp import TERMINAL_STATUSES

        if self.carry and self.status is MessageStatus.FORWARDED:
            # A carried frame is done once it has been offered; there is nothing
            # further to wait for, because the ACK goes to the originator.
            return self.attempts >= CARRY_FORWARD_ATTEMPTS
        return self.status in TERMINAL_STATUSES

    def sort_key(self) -> tuple[int, float]:
        """Priority first, then oldest-due first within a priority class."""
        return (int(self.priority), self.next_attempt_at)


class MessageStore(abc.ABC):
    """Persistence for the outbox.

    Kept abstract so the same outbox code runs on the gateway (SQLite with
    encryption at rest), in the mobile app (SQLCipher via the Dart port) and in
    the simulator (memory).
    """

    @abc.abstractmethod
    def put(self, entry: OutboxEntry) -> None: ...

    @abc.abstractmethod
    def get(self, message_id: bytes) -> OutboxEntry | None: ...

    @abc.abstractmethod
    def all_entries(self) -> list[OutboxEntry]: ...

    @abc.abstractmethod
    def delete(self, message_id: bytes) -> None: ...

    def pending(self) -> list[OutboxEntry]:
        return [e for e in self.all_entries() if not e.terminal]


class MemoryMessageStore(MessageStore):
    """In-process store for tests and the simulator."""

    def __init__(self) -> None:
        self._entries: dict[bytes, OutboxEntry] = {}

    def put(self, entry: OutboxEntry) -> None:
        self._entries[entry.message_id] = entry

    def get(self, message_id: bytes) -> OutboxEntry | None:
        return self._entries.get(message_id)

    def all_entries(self) -> list[OutboxEntry]:
        return list(self._entries.values())

    def delete(self, message_id: bytes) -> None:
        self._entries.pop(message_id, None)


class Outbox:
    """Priority queue with exponential backoff over a :class:`MessageStore`."""

    def __init__(
        self,
        store: MessageStore,
        engine: RoutingEngine,
        *,
        clock: object | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self._store = store
        self._engine = engine
        self._clock = clock or time.time
        self._rng = rng or random.Random()
        self.plans: dict[bytes, RoutePlan] = {}
        """Most recent plan per message, for the audit log and dashboard."""

    def _now(self) -> float:
        return float(self._clock())  # type: ignore[operator]

    # ---- enqueue ------------------------------------------------------------

    def enqueue(self, frame: Frame, *, status: MessageStatus = MessageStatus.QUEUED) -> OutboxEntry:
        """Add ``frame`` to the outbox, or return the existing entry.

        Idempotent on message id: re-submitting the same message (a user
        tapping send twice, a UI retry) must not create a second copy that
        floods the mesh with duplicates.
        """
        existing = self._store.get(frame.message_id)
        if existing is not None:
            return existing
        now = self._now()
        policy = self._engine.policy(frame.priority)
        entry = OutboxEntry(
            frame=frame,
            status=status,
            created_at=now,
            next_attempt_at=now,
            expires_at=now + policy.ttl_seconds,
        )
        self._store.put(entry)
        logger.info(
            "queued %s %s, expires in %ds",
            frame.priority.name,
            frame.message_id.hex(),
            policy.ttl_seconds,
        )
        return entry

    def enqueue_relay(self, frame: Frame) -> OutboxEntry | None:
        """Carry a frame that is being relayed on someone else's behalf.

        Returns ``None`` when the frame may not be relayed at all, so a caller
        cannot accidentally hold something whose ttl has run out.
        """
        if not frame.relay_allowed:
            return None
        existing = self._store.get(frame.message_id)
        if existing is not None:
            return existing
        now = self._now()
        policy = self._engine.policy(frame.priority)
        entry = OutboxEntry(
            frame=frame,
            status=MessageStatus.QUEUED,
            carry=True,
            created_at=now,
            next_attempt_at=now,
            expires_at=now + min(policy.ttl_seconds, CARRY_FORWARD_TTL_SECONDS),
        )
        self._store.put(entry)
        return entry

    # ---- scheduling ---------------------------------------------------------

    def due(self, now: float | None = None) -> list[OutboxEntry]:
        """Entries ready to be attempted, most urgent first."""
        current = now if now is not None else self._now()
        ready = [
            entry
            for entry in self._store.pending()
            if entry.next_attempt_at <= current and entry.status is not MessageStatus.SENDING
        ]
        ready.sort(key=OutboxEntry.sort_key)
        return ready

    def expire_overdue(self, now: float | None = None) -> list[OutboxEntry]:
        """Move entries past their TTL to EXPIRED.  Returns the ones expired."""
        current = now if now is not None else self._now()
        expired = []
        for entry in self._store.pending():
            if entry.expires_at <= current:
                entry.status = MessageStatus.EXPIRED
                entry.last_error = "time to live exhausted before delivery"
                self._store.put(entry)
                expired.append(entry)
                logger.warning(
                    "message %s (%s) expired after %d attempts without delivery",
                    entry.message_id.hex(),
                    entry.priority.name,
                    entry.attempts,
                )
        return expired

    # ---- the pump -----------------------------------------------------------

    async def attempt(self, entry: OutboxEntry) -> bool:
        """Try to send one entry once.  Returns whether any transport took it."""
        now = self._now()
        entry.status = MessageStatus.SENDING
        entry.attempts += 1
        self._store.put(entry)

        plan, succeeded = await self._engine.dispatch(entry.frame)
        self.plans[entry.message_id] = plan
        entry.transports_tried = tuple(dict.fromkeys(entry.transports_tried + plan.chosen))

        policy = self._engine.policy(entry.priority)
        if entry.carry:
            # Carried frames follow their own, much smaller budget and never
            # wait for an acknowledgement.
            entry.status = MessageStatus.FORWARDED if succeeded else MessageStatus.QUEUED
            entry.delivered_via = tuple(dict.fromkeys(entry.delivered_via + tuple(succeeded)))
            entry.next_attempt_at = now + CARRY_FORWARD_INTERVAL_SECONDS
            if entry.attempts >= CARRY_FORWARD_ATTEMPTS:
                entry.status = MessageStatus.FORWARDED
            self._store.put(entry)
            return bool(succeeded)

        if succeeded:
            entry.status = MessageStatus.SENT
            entry.delivered_via = tuple(dict.fromkeys(entry.delivered_via + tuple(succeeded)))
            entry.last_error = ""
            # A SENT message is not done: it stays in the outbox until it is
            # acknowledged or expires, because "handed to a radio" is not
            # "arrived".  It is rescheduled at the policy's backoff so that an
            # unacknowledged P1 is re-sent rather than quietly forgotten.
            if entry.frame.wants_ack:
                entry.next_attempt_at = now + self._backoff(policy, entry.attempts)
            else:
                entry.status = MessageStatus.DELIVERED
        else:
            entry.status = MessageStatus.QUEUED
            entry.last_error = (
                "no transport available"
                if not plan.deliverable
                else "all chosen transports refused"
            )
            entry.next_attempt_at = now + self._backoff(policy, entry.attempts)

        if entry.attempts >= policy.retry_limit and entry.status not in (
            MessageStatus.DELIVERED,
            MessageStatus.SENT,
        ):
            entry.status = MessageStatus.FAILED
            entry.last_error = f"giving up after {entry.attempts} attempts: {entry.last_error}"
            logger.error("message %s FAILED: %s", entry.message_id.hex(), entry.last_error)

        self._store.put(entry)
        return bool(succeeded)

    def _backoff(self, policy: object, attempts: int) -> float:
        jitter = self._rng.uniform(0.0, JITTER_FRACTION)
        return backoff_delay(policy, attempts, jitter)  # type: ignore[arg-type]

    async def run_once(self, max_messages: int = 25) -> int:
        """Attempt every due message, most urgent first.  Returns how many were sent.

        ``max_messages`` bounds the work done in one tick so that a large
        backlog cannot starve the receive path or hold the event loop.
        """
        self.expire_overdue()
        sent = 0
        for entry in self.due()[:max_messages]:
            if await self.attempt(entry):
                sent += 1
        return sent

    # ---- status transitions -------------------------------------------------

    def mark_acknowledged(self, message_id: bytes, note: str = "") -> OutboxEntry | None:
        """Record that the far end acknowledged this message.

        This is the transition that finally takes a message out of the retry
        loop, and it is the only one triggered by a remote party.
        """
        entry = self._store.get(message_id)
        if entry is None:
            return None
        entry.status = MessageStatus.ACKNOWLEDGED
        entry.acknowledged_at = self._now()
        entry.last_error = note
        self._store.put(entry)
        logger.info(
            "message %s acknowledged after %d attempt(s) via %s",
            message_id.hex(),
            entry.attempts,
            ", ".join(entry.delivered_via) or "unknown transport",
        )
        return entry

    def mark_delivered(self, message_id: bytes) -> OutboxEntry | None:
        entry = self._store.get(message_id)
        if entry is None:
            return None
        if entry.status not in (MessageStatus.ACKNOWLEDGED, MessageStatus.CLOSED):
            entry.status = MessageStatus.DELIVERED
            self._store.put(entry)
        return entry

    def mark_forwarded(self, message_id: bytes, via: TransportKind) -> OutboxEntry | None:
        entry = self._store.get(message_id)
        if entry is None:
            return None
        entry.status = MessageStatus.FORWARDED
        entry.delivered_via = tuple(dict.fromkeys((*entry.delivered_via, via)))
        self._store.put(entry)
        return entry

    def close(self, message_id: bytes, note: str = "") -> OutboxEntry | None:
        entry = self._store.get(message_id)
        if entry is None:
            return None
        entry.status = MessageStatus.CLOSED
        entry.last_error = note
        self._store.put(entry)
        return entry

    # ---- introspection ------------------------------------------------------

    def depth(self) -> int:
        return len(self._store.pending())

    def depth_by_priority(self) -> dict[str, int]:
        counts = {p.name: 0 for p in Priority}
        for entry in self._store.pending():
            counts[entry.priority.name] += 1
        return counts

    def stats(self) -> dict[str, object]:
        entries = self._store.all_entries()
        by_status: dict[str, int] = {}
        for entry in entries:
            by_status[str(entry.status)] = by_status.get(str(entry.status), 0) + 1
        return {
            "total": len(entries),
            "pending": len([e for e in entries if not e.terminal]),
            "by_status": by_status,
            "by_priority": self.depth_by_priority(),
            "total_attempts": sum(e.attempts for e in entries),
        }
