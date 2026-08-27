"""AirLink adapter tests: honest unavailability, and a working simulated mesh."""

from __future__ import annotations

import asyncio

import pytest
from airlink_adapter import (
    AIRLINK_STATUS_SUMMARY,
    CAPABILITY_MATRIX,
    AirLinkMeshSimulator,
    AirLinkTransport,
    NullAirLinkBackend,
    SimulatedAirLinkBackend,
    SimulatedPhone,
    capability_report,
)
from remp import Category, Frame, MessageType, Priority
from remp.constants import REMP_EPOCH
from remp_crypto import DeviceIdentity
from transport_core import NotConnectedError, TransportKind, TransportStatus


def remp_frame(payload: bytes = b"hulp") -> bytes:
    identity = DeviceIdentity.generate()
    return identity.sign_frame(
        Frame(
            message_type=MessageType.EMERGENCY,
            message_id=b"\x07" * 8,
            source_id=identity.node_id,
            timestamp=REMP_EPOCH + 10,
            priority=Priority.P1,
            category=Category.MEDICAL,
            payload=payload,
        )
    ).encode()


# ------------------------------------------------------------- availability --


def test_the_capability_matrix_is_honest() -> None:
    """Nothing about AirLink is claimed as publicly implementable."""
    assert CAPABILITY_MATRIX
    assert all(not status.publicly_implementable for status in CAPABILITY_MATRIX)
    assert all(status.substitute and status.evidence for status in CAPABILITY_MATRIX)


def test_capability_report_is_serialisable() -> None:
    report = capability_report()
    assert len(report) == len(CAPABILITY_MATRIX)
    assert all(
        set(entry) == {"capability", "publicly_implementable", "substitute", "evidence"}
        for entry in report
    )


def test_status_summary_states_the_limitation_plainly() -> None:
    assert "NOT YET PUBLICLY IMPLEMENTABLE" in AIRLINK_STATUS_SUMMARY


# ------------------------------------------------------- unavailable backend --


async def test_the_default_transport_reports_unavailable_with_a_reason() -> None:
    """It must appear on the dashboard as unavailable, not silently vanish."""
    transport = AirLinkTransport()
    assert transport.get_status() is TransportStatus.UNAVAILABLE
    assert not await transport.connect()
    assert transport.get_status() is TransportStatus.UNAVAILABLE
    health = transport.status()["backend"]
    assert isinstance(health, dict)
    assert health["available"] is False
    assert "NOT YET PUBLICLY IMPLEMENTABLE" in str(health["reason"])


async def test_sending_over_an_unavailable_transport_is_refused_cleanly() -> None:
    transport = AirLinkTransport()
    with pytest.raises(NotConnectedError):
        await transport.send(remp_frame())


async def test_null_backend_never_raises() -> None:
    backend = NullAirLinkBackend()
    assert not await backend.start(lambda unit, peer: None)
    assert not await backend.broadcast(b"x")
    assert await backend.peers() == []
    await backend.stop()  # idempotent, no exception


# ---------------------------------------------------------- simulated mesh ----


async def build_mesh(
    positions: dict[str, tuple[float, float]], **kwargs: object
) -> tuple[AirLinkMeshSimulator, dict[str, AirLinkTransport]]:
    mesh = AirLinkMeshSimulator(**kwargs)  # type: ignore[arg-type]
    transports: dict[str, AirLinkTransport] = {}
    for name, position in positions.items():
        backend = SimulatedAirLinkBackend(SimulatedPhone(name, position), mesh)
        transport = AirLinkTransport(backend)
        await transport.connect()
        transports[name] = transport
    return mesh, transports


async def test_two_phones_in_range_exchange_a_frame() -> None:
    """The core claim: two smartphones, no infrastructure, a message arrives."""
    _, nodes = await build_mesh({"A": (0, 0), "B": (10, 0)}, packet_loss=0.0)
    try:
        frame = remp_frame()
        assert await nodes["A"].send(frame)
        inbound = await nodes["B"].receive(timeout=2.0)
        assert inbound is not None
        assert inbound.payload == frame
        assert inbound.transport is TransportKind.AIRLINK
        assert inbound.rssi_dbm is not None
    finally:
        for node in nodes.values():
            await node.disconnect()


async def test_phones_out_of_range_do_not_hear_each_other() -> None:
    _, nodes = await build_mesh({"A": (0, 0), "B": (500, 0)}, packet_loss=0.0)
    try:
        await nodes["A"].send(remp_frame())
        assert await nodes["B"].receive(timeout=0.5) is None
    finally:
        for node in nodes.values():
            await node.disconnect()


async def test_a_frame_reaches_a_distant_phone_by_multi_hop_relay() -> None:
    """A and C cannot hear each other; B in the middle carries the message."""
    _, nodes = await build_mesh(
        {"A": (0, 0), "B": (30, 0), "C": (60, 0)}, packet_loss=0.0, range_m=40.0
    )
    try:
        frame = remp_frame()
        assert await nodes["A"].send(frame)
        inbound = await nodes["C"].receive(timeout=3.0)
        assert inbound is not None
        assert inbound.payload == frame
    finally:
        for node in nodes.values():
            await node.disconnect()


async def test_a_flood_terminates_instead_of_looping_forever() -> None:
    """Five phones all in range of each other: everyone hears it exactly once."""
    _, nodes = await build_mesh(
        {name: (index * 5.0, 0.0) for index, name in enumerate("ABCDE")},
        packet_loss=0.0,
        range_m=100.0,
    )
    try:
        frame = remp_frame()
        await nodes["A"].send(frame)
        await asyncio.sleep(1.5)
        for name in "BCDE":
            first = await nodes[name].receive(timeout=0.5)
            assert first is not None, f"{name} never received the frame"
            assert await nodes[name].receive(timeout=0.2) is None, f"{name} got a duplicate"
    finally:
        for node in nodes.values():
            await node.disconnect()


async def test_discovery_lists_phones_in_range_with_signal_strength() -> None:
    _, nodes = await build_mesh({"A": (0, 0), "B": (10, 0), "C": (500, 0)})
    try:
        peers = await nodes["A"].discover()
        assert [peer.address for peer in peers] == ["B"]
        assert peers[0].rssi_dbm is not None and peers[0].rssi_dbm < 0
    finally:
        for node in nodes.values():
            await node.disconnect()


async def test_a_phone_that_walks_away_stops_being_reachable() -> None:
    """Node movement is one of the required simulator impairments."""
    mesh, nodes = await build_mesh({"A": (0, 0), "B": (10, 0)}, packet_loss=0.0)
    try:
        assert len(await nodes["A"].discover()) == 1
        mesh.move("B", (1000.0, 0.0))
        assert await nodes["A"].discover() == []
        await nodes["A"].send(remp_frame())
        assert await nodes["B"].receive(timeout=0.5) is None
    finally:
        for node in nodes.values():
            await node.disconnect()


async def test_a_weak_link_loses_more_frames_than_a_strong_one() -> None:
    mesh_close, close = await build_mesh({"A": (0, 0), "B": (2, 0)}, packet_loss=0.0, seed=5)
    mesh_far, far = await build_mesh({"A": (0, 0), "B": (38, 0)}, packet_loss=0.0, seed=5)
    try:
        for _ in range(30):
            await close["A"].send(remp_frame())
            await far["A"].send(remp_frame())
        await asyncio.sleep(0.6)
        assert mesh_close.units_lost < mesh_far.units_lost
    finally:
        for node in (*close.values(), *far.values()):
            await node.disconnect()


async def test_a_sleeping_phone_misses_more_but_is_not_dead() -> None:
    mesh, nodes = await build_mesh({"A": (0, 0), "B": (5, 0)}, packet_loss=0.0, seed=11)
    try:
        backend_b = nodes["B"].backend
        assert isinstance(backend_b, SimulatedAirLinkBackend)
        backend_b.phone.asleep = True
        for _ in range(40):
            await nodes["A"].send(remp_frame(b"x" * 8))
        await asyncio.sleep(0.6)
        assert mesh.units_lost > 0
        assert mesh.units_delivered > 0
    finally:
        for node in nodes.values():
            await node.disconnect()


async def test_a_disconnected_backend_leaves_the_mesh() -> None:
    mesh, nodes = await build_mesh({"A": (0, 0), "B": (5, 0)}, packet_loss=0.0)
    await nodes["B"].disconnect()
    try:
        assert await nodes["A"].discover() == []
        assert mesh.stats()["nodes"] == 1
    finally:
        await nodes["A"].disconnect()


async def test_simulated_backend_health_is_labelled_as_a_stand_in() -> None:
    """Nobody must ever mistake simulated AirLink for the real thing."""
    _, nodes = await build_mesh({"A": (0, 0)})
    try:
        health = nodes["A"].status()["backend"]
        assert isinstance(health, dict)
        assert health["backend"] == "simulated"
        assert "not the real" in str(health["reason"])
    finally:
        await nodes["A"].disconnect()


async def test_frames_larger_than_the_airlink_mtu_are_fragmented() -> None:
    _, nodes = await build_mesh({"A": (0, 0), "B": (5, 0)}, packet_loss=0.0)
    try:
        frame = remp_frame(b"n" * 500)
        assert len(frame) > nodes["A"].capabilities.max_frame_bytes
        assert await nodes["A"].send(frame)
        inbound = await nodes["B"].receive(timeout=3.0)
        assert inbound is not None
        assert inbound.payload == frame
    finally:
        for node in nodes.values():
            await node.disconnect()
