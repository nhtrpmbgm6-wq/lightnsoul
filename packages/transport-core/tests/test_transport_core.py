"""Tests for fragmentation, the provider contract, the medium and the registry."""

from __future__ import annotations

import asyncio

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from remp import Category, DecodeError, Frame, MessageType, Priority
from remp.constants import REMP_EPOCH

from transport_core import (
    EnergyCost,
    FrameTooLargeForTransport,
    LoopbackTransport,
    MediumConditions,
    MockTransport,
    NotConnectedError,
    PeerRef,
    Reachability,
    Reassembler,
    TransportKind,
    TransportRegistry,
    TransportStatus,
    TransportUnavailable,
    VirtualMedium,
    fragment,
    group_id_for,
    is_fragment,
)
from transport_core.fragmentation import FRAGMENT_HEADER_SIZE


def sample_frame(payload: bytes = b"hulp gevraagd") -> bytes:
    return Frame(
        message_type=MessageType.EMERGENCY,
        message_id=bytes.fromhex("0102030405060708"),
        source_id=bytes.fromhex("aabbccddeeff"),
        timestamp=REMP_EPOCH + 1,
        priority=Priority.P1,
        category=Category.MEDICAL,
        payload=payload,
    ).encode()


# ----------------------------------------------------------- fragmentation ---


def test_small_frame_is_not_fragmented() -> None:
    data = sample_frame()
    units = fragment(data, mtu=500, group_id=1)
    assert units == [data]
    assert not is_fragment(units[0])


def test_fragment_and_reassemble() -> None:
    data = sample_frame(b"x" * 400)
    units = fragment(data, mtu=64, group_id=0x1234)
    assert len(units) > 1
    assert all(len(u) <= 64 for u in units)
    assert all(is_fragment(u) for u in units)

    reassembler = Reassembler()
    results = [reassembler.feed(u) for u in units]
    assert results[:-1] == [None] * (len(units) - 1)
    assert results[-1] == data


def test_reassembly_is_order_independent() -> None:
    data = sample_frame(b"y" * 300)
    units = fragment(data, mtu=48, group_id=7)
    reassembler = Reassembler()
    out = [reassembler.feed(u) for u in reversed(units)]
    assert out[-1] == data


def test_duplicate_fragments_are_absorbed() -> None:
    """A mesh delivers the same fragment more than once; that must be harmless."""
    data = sample_frame(b"z" * 200)
    units = fragment(data, mtu=48, group_id=9)
    reassembler = Reassembler()
    doubled = [u for unit in units for u in (unit, unit)]
    assert any(reassembler.feed(u) == data for u in doubled)


def test_a_bare_frame_passes_through_the_reassembler() -> None:
    data = sample_frame()
    assert Reassembler().feed(data) == data


def test_incomplete_groups_expire() -> None:
    now = [0.0]
    reassembler = Reassembler(timeout_seconds=10, clock=lambda: now[0])
    units = fragment(sample_frame(b"q" * 300), mtu=48, group_id=3)
    reassembler.feed(units[0])
    assert reassembler.pending_groups == 1
    now[0] = 100.0
    reassembler.feed(fragment(sample_frame(b"r" * 300), mtu=48, group_id=4)[0])
    assert reassembler.dropped_incomplete >= 1


def test_pending_groups_are_capped() -> None:
    reassembler = Reassembler(max_pending=4)
    for group in range(20):
        reassembler.feed(fragment(sample_frame(b"w" * 300), mtu=48, group_id=group)[0])
    assert reassembler.pending_groups <= 4


def test_malformed_fragment_header_is_not_treated_as_a_fragment() -> None:
    """It is passed up as an opaque unit; the REMP decoder is what rejects it.

    Swallowing it here instead would hide a transport that is corrupting data,
    because nothing further up would ever see the malformed bytes.
    """
    reassembler = Reassembler()
    for blob in (bytes([0xF6, 0x01, 0x00, 5, 3]), bytes([0xF6, 0x01, 0x00, 0, 0])):
        assert reassembler.feed(blob) == blob
        with pytest.raises(DecodeError):
            Frame.decode(blob)
    assert reassembler.pending_groups == 0


def test_mismatched_total_restarts_the_group() -> None:
    """Group ids are only 16 bits and will collide eventually."""
    reassembler = Reassembler()
    first = fragment(sample_frame(b"a" * 300), mtu=48, group_id=5)
    second = fragment(sample_frame(b"b" * 100), mtu=48, group_id=5)
    reassembler.feed(first[0])
    out = [reassembler.feed(u) for u in second]
    assert out[-1] is not None


def test_mtu_smaller_than_the_header_is_rejected() -> None:
    with pytest.raises(FrameTooLargeForTransport):
        fragment(sample_frame(), mtu=FRAGMENT_HEADER_SIZE, group_id=1)


def test_frame_needing_too_many_fragments_is_rejected() -> None:
    with pytest.raises(FrameTooLargeForTransport):
        fragment(b"x" * 100_000, mtu=20, group_id=1)


def test_group_id_is_derived_from_the_message_id() -> None:
    assert group_id_for(bytes.fromhex("3412000000000000")) == 0x1234


@settings(max_examples=100, deadline=None)
@given(
    payload=st.binary(min_size=1, max_size=900),
    mtu=st.integers(min_value=FRAGMENT_HEADER_SIZE + 1, max_value=600),
)
def test_fragmentation_round_trip_property(payload: bytes, mtu: int) -> None:
    units = fragment(payload, mtu=mtu, group_id=42)
    assert all(len(u) <= mtu for u in units)
    reassembler = Reassembler()
    result = None
    for unit in units:
        result = reassembler.feed(unit) or result
    assert result == payload


# ------------------------------------------------------------- mock medium ---


async def make_pair(**kwargs: object) -> tuple[VirtualMedium, MockTransport, MockTransport]:
    medium = VirtualMedium(**kwargs)  # type: ignore[arg-type]
    a = MockTransport("A", medium, display_name="phone-A")
    b = MockTransport("B", medium, display_name="phone-B")
    await a.connect()
    await b.connect()
    return medium, a, b


async def test_mock_transport_delivers_between_peers() -> None:
    _, a, b = await make_pair()
    data = sample_frame()
    assert await a.send(data)
    received = await b.receive(timeout=1.0)
    assert received is not None
    assert received.payload == data
    assert received.transport is TransportKind.MOCK


async def test_sender_does_not_hear_itself() -> None:
    _, a, b = await make_pair()
    await a.send(sample_frame())
    assert await a.receive(timeout=0.2) is None


async def test_unicast_reaches_only_the_addressed_peer() -> None:
    medium = VirtualMedium()
    a, b, c = (MockTransport(name, medium) for name in "ABC")
    for node in (a, b, c):
        await node.connect()
    await a.send(sample_frame(), peer=PeerRef(TransportKind.MOCK, "B"))
    assert await b.receive(timeout=0.5) is not None
    assert await c.receive(timeout=0.2) is None


async def test_total_packet_loss_delivers_nothing() -> None:
    _, a, b = await make_pair(conditions=MediumConditions(packet_loss=1.0))
    await a.send(sample_frame())
    assert await b.receive(timeout=0.3) is None


async def test_partitioned_nodes_cannot_hear_each_other() -> None:
    medium, a, b = await make_pair()
    medium.set_partition("A", "north")
    medium.set_partition("B", "south")
    await a.send(sample_frame())
    assert await b.receive(timeout=0.3) is None

    medium.clear_partitions()
    await a.send(sample_frame())
    assert await b.receive(timeout=0.5) is not None


async def test_out_of_range_nodes_cannot_hear_each_other() -> None:
    medium = VirtualMedium(conditions=MediumConditions(max_range_m=100))
    near = MockTransport("near", medium, position=(0, 0))
    far = MockTransport("far", medium, position=(500, 0))
    await near.connect()
    await far.connect()
    await near.send(sample_frame())
    assert await far.receive(timeout=0.3) is None


async def test_a_failed_node_stops_transmitting() -> None:
    _, a, b = await make_pair()
    a.fail("battery flat")
    with pytest.raises(NotConnectedError):
        await a.send(sample_frame())
    assert a.get_status() is TransportStatus.FAILED


async def test_send_over_mtu_fragments_and_reassembles_end_to_end() -> None:
    medium = VirtualMedium()
    a = MockTransport("A", medium, mtu=64)
    b = MockTransport("B", medium, mtu=64)
    await a.connect()
    await b.connect()
    data = sample_frame(b"n" * 400)
    assert await a.send(data)
    received = await b.receive(timeout=2.0)
    assert received is not None
    assert received.payload == data


async def test_discovery_lists_reachable_members() -> None:
    _, a, _ = await make_pair()
    peers = await a.discover()
    assert [p.address for p in peers] == ["B"]


async def test_loopback_transport_round_trips() -> None:
    transport = LoopbackTransport()
    await transport.connect()
    data = sample_frame()
    assert await transport.send(data)
    received = await transport.receive(timeout=1.0)
    assert received is not None and received.payload == data


async def test_send_on_a_disconnected_transport_raises_not_connected() -> None:
    medium = VirtualMedium()
    a = MockTransport("A", medium)
    with pytest.raises(NotConnectedError):
        await a.send(sample_frame())


# ---------------------------------------------------------------- registry ---


class ExplodingTransport(MockTransport):
    """A provider that misbehaves, to prove the registry contains the damage."""

    async def _send_unit(self, unit: bytes, peer: PeerRef | None) -> bool:
        raise RuntimeError("radio driver panic")


async def test_registry_fans_in_from_multiple_transports() -> None:
    medium = VirtualMedium()
    local = MockTransport("local", medium, kind=TransportKind.MOCK)
    peer = MockTransport("peer", medium, kind=TransportKind.MOCK)
    await peer.connect()

    registry = TransportRegistry()
    registry.register(local)
    await registry.start()
    try:
        await peer.send(sample_frame())
        received = await registry.receive(timeout=2.0)
        assert received is not None
        assert received.payload == sample_frame()
    finally:
        await registry.stop()


async def test_registry_quarantines_a_provider_that_keeps_raising() -> None:
    medium = VirtualMedium()
    bad = ExplodingTransport("bad", medium)
    registry = TransportRegistry()
    registry.register(bad)
    await registry.start()
    try:
        for _ in range(3):
            assert await registry.send(TransportKind.MOCK, sample_frame()) is False
        assert TransportKind.MOCK in registry.quarantined
        assert registry.usable_providers() == []
    finally:
        await registry.stop()


async def test_registry_survives_a_provider_that_fails_to_connect() -> None:
    registry = TransportRegistry()
    registry.register(TransportUnavailable(TransportKind.DARES, "no gateway configured"))
    await registry.start()  # must not raise
    try:
        assert registry.usable_providers() == []
        assert await registry.send(TransportKind.DARES, sample_frame()) is False
        # But it is still visible, so an operator can see why it is missing.
        assert len(registry.all_providers()) == 1
        assert registry.snapshot()[0]["status"] == "UNAVAILABLE"
    finally:
        await registry.stop()


async def test_registry_reports_best_reachability() -> None:
    medium = VirtualMedium()
    near = MockTransport("near", medium, reachability=Reachability.LINK_LOCAL)
    far = MockTransport(
        "far", medium, kind=TransportKind.IP, reachability=Reachability.GLOBAL
    )
    registry = TransportRegistry()
    registry.register(near)
    registry.register(far)
    await registry.start()
    try:
        assert registry.best_reachability() is Reachability.GLOBAL
    finally:
        await registry.stop()


async def test_registry_rejects_duplicate_registration() -> None:
    medium = VirtualMedium()
    registry = TransportRegistry()
    registry.register(MockTransport("a", medium))
    with pytest.raises(ValueError, match="already registered"):
        registry.register(MockTransport("b", medium))


async def test_registry_notifies_status_listeners() -> None:
    seen: list[tuple[TransportKind, TransportStatus]] = []
    medium = VirtualMedium()
    registry = TransportRegistry()
    registry.register(MockTransport("a", medium))
    registry.on_status_change(lambda k, s: seen.append((k, s)))
    await registry.start()
    try:
        assert seen == [(TransportKind.MOCK, TransportStatus.CONNECTED)]
    finally:
        await registry.stop()


async def test_a_raising_listener_does_not_break_the_registry() -> None:
    medium = VirtualMedium()
    registry = TransportRegistry()
    registry.register(MockTransport("a", medium))

    def bad_listener(kind: TransportKind, status: TransportStatus) -> None:
        raise RuntimeError("listener bug")

    registry.on_status_change(bad_listener)
    await registry.start()  # must not raise
    await registry.stop()


def test_metrics_success_ratio_is_optimistic_when_untried() -> None:
    medium = VirtualMedium()
    assert MockTransport("a", medium).metrics.recent_success_ratio == 1.0


def test_unavailable_provider_reports_no_capability() -> None:
    provider = TransportUnavailable(TransportKind.SATELLITE, "no terminal")
    assert provider.get_status() is TransportStatus.UNAVAILABLE
    assert not provider.get_status().can_send
    assert provider.get_estimated_energy_cost() is EnergyCost.LOW


def test_a_payload_starting_with_the_fragment_magic_still_round_trips() -> None:
    """Found by the property test: a bare payload must never be mistaken for a fragment."""
    payload = bytes([0xF6, 0x00, 0x00, 0x00, 0x00])
    units = fragment(payload, mtu=64, group_id=1)
    assert is_fragment(units[0])  # wrapped rather than sent bare
    reassembler = Reassembler()
    assert [reassembler.feed(u) for u in units][-1] == payload


def test_a_blob_with_the_magic_but_an_impossible_header_is_not_a_fragment() -> None:
    assert not is_fragment(bytes([0xF6, 0, 0, 3, 0]))  # total == 0
    assert not is_fragment(bytes([0xF6, 0, 0, 5, 3]))  # index >= total
