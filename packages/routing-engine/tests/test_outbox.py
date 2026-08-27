"""Store-and-forward behaviour: priority, backoff, expiry and acknowledgement."""

from __future__ import annotations

import random

import pytest
from remp import MessageStatus, Priority
from remp_crypto import DeviceIdentity
from routing_engine import MemoryMessageStore, Outbox, RoutingEngine
from routing_engine.policy import DEFAULT_POLICIES, backoff_delay
from routing_helpers import frame_for, make_transport, registry_with
from transport_core import TransportKind, VirtualMedium


class FakeClock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


async def build_outbox(
    medium: VirtualMedium, *, connected: bool = True
) -> tuple[Outbox, FakeClock, object]:
    transport = make_transport(TransportKind.AIRLINK, medium)
    registry = await registry_with(transport)
    if not connected:
        transport.fail("no radio")
    clock = FakeClock()
    outbox = Outbox(
        MemoryMessageStore(),
        RoutingEngine(registry),
        clock=clock,
        rng=random.Random(7),
    )
    return outbox, clock, registry


async def test_enqueue_is_idempotent(medium: VirtualMedium, identity: DeviceIdentity) -> None:
    outbox, _, registry = await build_outbox(medium)
    try:
        frame = frame_for(identity)
        first = outbox.enqueue(frame)
        second = outbox.enqueue(frame)
        assert first is second
        assert outbox.depth() == 1
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_p1_is_attempted_before_p4(medium: VirtualMedium, identity: DeviceIdentity) -> None:
    outbox, _, registry = await build_outbox(medium)
    try:
        outbox.enqueue(frame_for(identity, priority=Priority.P4, sequence=1))
        outbox.enqueue(frame_for(identity, priority=Priority.P1, sequence=2))
        outbox.enqueue(frame_for(identity, priority=Priority.P2, sequence=3))
        assert [e.priority for e in outbox.due()] == [Priority.P1, Priority.P2, Priority.P4]
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_successful_send_without_ack_request_is_delivered(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    outbox, _, registry = await build_outbox(medium)
    try:
        entry = outbox.enqueue(frame_for(identity))
        assert await outbox.attempt(entry)
        assert entry.status is MessageStatus.DELIVERED
        assert entry.delivered_via == (TransportKind.AIRLINK,)
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_message_awaiting_ack_stays_in_the_queue(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    """'Handed to a radio' is not 'arrived'."""
    outbox, _, registry = await build_outbox(medium)
    try:
        entry = outbox.enqueue(frame_for(identity, request_ack=True))
        await outbox.attempt(entry)
        assert entry.status is MessageStatus.SENT
        assert not entry.terminal
        assert outbox.depth() == 1
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_acknowledgement_ends_the_retry_loop(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    outbox, _, registry = await build_outbox(medium)
    try:
        frame = frame_for(identity, request_ack=True)
        entry = outbox.enqueue(frame)
        await outbox.attempt(entry)
        acked = outbox.mark_acknowledged(frame.message_id, "operator confirmed")
        assert acked is not None
        assert acked.status is MessageStatus.ACKNOWLEDGED
        assert acked.terminal
        assert outbox.depth() == 0
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_failed_send_is_requeued_with_backoff(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    outbox, clock, registry = await build_outbox(medium, connected=False)
    try:
        entry = outbox.enqueue(frame_for(identity))
        assert not await outbox.attempt(entry)
        assert entry.status is MessageStatus.QUEUED
        assert entry.next_attempt_at > clock.now
        assert entry.last_error == "no transport available"
        assert outbox.due() == []  # not due yet
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_backoff_grows_exponentially_and_then_caps(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    outbox, clock, registry = await build_outbox(medium, connected=False)
    try:
        entry = outbox.enqueue(frame_for(identity, priority=Priority.P1))
        delays = []
        for _ in range(12):
            before = clock.now
            await outbox.attempt(entry)
            delays.append(entry.next_attempt_at - before)
            clock.advance(entry.next_attempt_at - before)
        assert delays[1] > delays[0]
        assert delays[3] > delays[2]
        policy = DEFAULT_POLICIES[Priority.P1]
        assert max(delays) <= policy.max_backoff_seconds
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_a_p1_keeps_retrying_for_a_full_day(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    """The scenario: a citizen is out of range of everything for hours."""
    outbox, clock, registry = await build_outbox(medium, connected=False)
    try:
        entry = outbox.enqueue(frame_for(identity, priority=Priority.P1))
        for _ in range(30):
            clock.advance(3600)
            outbox.expire_overdue()
            if entry.terminal:
                break
            await outbox.attempt(entry)
        # Over 24 hours the TTL is what stops it, not the retry limit.
        assert entry.status is MessageStatus.EXPIRED
        assert entry.attempts >= 12
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_a_message_that_becomes_sendable_later_goes_out(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    """The core store-and-forward promise: queue offline, send when a link appears."""
    transport = make_transport(TransportKind.AIRLINK, medium)
    registry = await registry_with(transport)
    clock = FakeClock()
    outbox = Outbox(
        MemoryMessageStore(), RoutingEngine(registry), clock=clock, rng=random.Random(1)
    )
    try:
        transport.fail("out of range")
        entry = outbox.enqueue(frame_for(identity, priority=Priority.P1))
        assert not await outbox.attempt(entry)
        assert entry.status is MessageStatus.QUEUED

        await transport.connect()  # a volunteer walks past with a handset
        clock.advance(3600)
        assert await outbox.run_once() == 1
        assert entry.status is MessageStatus.DELIVERED
    finally:
        await registry.stop()


async def test_p4_gives_up_after_its_retry_limit(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    outbox, clock, registry = await build_outbox(medium, connected=False)
    try:
        entry = outbox.enqueue(frame_for(identity, priority=Priority.P4))
        limit = DEFAULT_POLICIES[Priority.P4].retry_limit
        for _ in range(limit):
            await outbox.attempt(entry)
            clock.advance(entry.next_attempt_at - clock.now + 1)
        assert entry.status is MessageStatus.FAILED
        assert "giving up after" in entry.last_error
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_expiry_moves_a_message_out_of_the_queue(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    outbox, clock, registry = await build_outbox(medium, connected=False)
    try:
        outbox.enqueue(frame_for(identity, priority=Priority.P4))
        clock.advance(DEFAULT_POLICIES[Priority.P4].ttl_seconds + 1)
        expired = outbox.expire_overdue()
        assert [e.status for e in expired] == [MessageStatus.EXPIRED]
        assert outbox.depth() == 0
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_run_once_is_bounded(medium: VirtualMedium, identity: DeviceIdentity) -> None:
    """A large backlog must not monopolise a tick."""
    outbox, _, registry = await build_outbox(medium)
    try:
        for seq in range(50):
            outbox.enqueue(frame_for(identity, sequence=seq + 1))
        assert await outbox.run_once(max_messages=10) == 10
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_stats_reports_queue_depth_by_priority(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    outbox, _, registry = await build_outbox(medium, connected=False)
    try:
        outbox.enqueue(frame_for(identity, priority=Priority.P1, sequence=1))
        outbox.enqueue(frame_for(identity, priority=Priority.P1, sequence=2))
        outbox.enqueue(frame_for(identity, priority=Priority.P3, sequence=3))
        stats = outbox.stats()
        assert stats["by_priority"] == {"P1": 2, "P2": 0, "P3": 1, "P4": 0}
        assert stats["pending"] == 3
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_forward_and_close_transitions(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    outbox, _, registry = await build_outbox(medium)
    try:
        frame = frame_for(identity)
        outbox.enqueue(frame)
        forwarded = outbox.mark_forwarded(frame.message_id, TransportKind.MESHCORE_BLE)
        assert forwarded is not None and forwarded.status is MessageStatus.FORWARDED
        closed = outbox.close(frame.message_id, "case resolved")
        assert closed is not None and closed.terminal
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_transitions_on_an_unknown_message_return_none(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    outbox, _, registry = await build_outbox(medium)
    try:
        assert outbox.mark_acknowledged(b"\x00" * 8) is None
        assert outbox.mark_delivered(b"\x00" * 8) is None
        assert outbox.close(b"\x00" * 8) is None
    finally:
        await registry.stop()  # type: ignore[attr-defined]


@pytest.mark.parametrize("attempt", range(1, 10))
def test_backoff_is_never_negative_and_respects_the_cap(attempt: int) -> None:
    policy = DEFAULT_POLICIES[Priority.P2]
    for jitter in (0.0, 0.3, 1.0):
        delay = backoff_delay(policy, attempt, jitter)
        assert 0.0 <= delay <= policy.max_backoff_seconds


def test_jitter_only_ever_shortens_the_wait() -> None:
    """Jitter must never push an emergency retry later than policy allows."""
    policy = DEFAULT_POLICIES[Priority.P1]
    assert backoff_delay(policy, 3, 0.3) < backoff_delay(policy, 3, 0.0)


async def test_a_carried_frame_is_re_offered_a_few_times_then_retires(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    """Carry-forward: relaying once and forgetting cannot heal a partition."""
    from routing_engine.policy import CARRY_FORWARD_ATTEMPTS

    outbox, clock, registry = await build_outbox(medium)
    try:
        stranger = DeviceIdentity.generate()
        entry = outbox.enqueue_relay(frame_for(stranger, priority=Priority.P1))
        assert entry is not None and entry.carry

        for _ in range(CARRY_FORWARD_ATTEMPTS):
            assert not entry.terminal
            await outbox.attempt(entry)
            clock.advance(entry.next_attempt_at - clock.now + 1)
        assert entry.status is MessageStatus.FORWARDED
        assert entry.terminal
        assert entry.attempts == CARRY_FORWARD_ATTEMPTS
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_a_carried_frame_is_not_held_waiting_for_an_ack(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    """The ACK belongs to the originator; a carrier must not wait for it."""
    outbox, _, registry = await build_outbox(medium)
    try:
        stranger = DeviceIdentity.generate()
        entry = outbox.enqueue_relay(frame_for(stranger, request_ack=True))
        assert entry is not None
        await outbox.attempt(entry)
        assert entry.status is MessageStatus.FORWARDED
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_a_dead_frame_is_never_carried(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    outbox, _, registry = await build_outbox(medium)
    try:
        assert outbox.enqueue_relay(frame_for(DeviceIdentity.generate(), ttl=0)) is None
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_carrying_the_same_frame_twice_is_idempotent(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    outbox, _, registry = await build_outbox(medium)
    try:
        frame = frame_for(DeviceIdentity.generate())
        first = outbox.enqueue_relay(frame)
        assert outbox.enqueue_relay(frame) is first
        assert outbox.depth() == 1
    finally:
        await registry.stop()  # type: ignore[attr-defined]
