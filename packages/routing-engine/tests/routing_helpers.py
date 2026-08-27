"""Helpers for building a small synthetic network of transports in tests."""

from __future__ import annotations

import dataclasses

from remp import Category, Flags, Frame, MessageType, Priority, derive_message_id
from remp.constants import REMP_EPOCH
from remp_crypto import DeviceIdentity
from transport_core import (
    EnergyCost,
    MockTransport,
    Reachability,
    TransportCapabilities,
    TransportKind,
    TransportRegistry,
    VirtualMedium,
)


def make_transport(
    kind: TransportKind,
    medium: VirtualMedium,
    *,
    address: str | None = None,
    reachability: Reachability = Reachability.NEIGHBOURHOOD,
    latency_ms: float = 50.0,
    energy: EnergyCost = EnergyCost.LOW,
    mtu: int = 512,
    trust: int = 1,
    cost: float = 0.0,
    fragments: bool = True,
) -> MockTransport:
    transport = MockTransport(
        address or str(kind),
        medium,
        kind=kind,
        mtu=mtu,
        reachability=reachability,
        latency_ms=latency_ms,
        energy_cost=energy,
        trust_level=trust,
    )
    transport.capabilities = dataclasses.replace(
        transport.capabilities,
        monetary_cost_per_frame=cost,
        supports_fragmentation=fragments,
    )
    return transport


def frame_for(
    identity: DeviceIdentity,
    *,
    priority: Priority = Priority.P1,
    payload: bytes = b"hulp",
    destination: bytes | None = None,
    sequence: int = 1,
    ttl: int = 7,
    request_ack: bool = False,
    sign: bool = True,
) -> Frame:
    timestamp = REMP_EPOCH + 100_000
    frame = Frame(
        message_type=MessageType.EMERGENCY,
        message_id=derive_message_id(identity.node_id, sequence, timestamp),
        source_id=identity.node_id,
        destination_id=destination if destination is not None else b"\x00" * 6,
        timestamp=timestamp,
        priority=priority,
        category=Category.MEDICAL,
        sequence=sequence,
        ttl=ttl,
        payload=payload,
        flags=Flags.RELAY_OK | (Flags.REQUEST_ACK if request_ack else Flags.NONE),
    )
    return identity.sign_frame(frame) if sign else frame


async def registry_with(*transports: MockTransport) -> TransportRegistry:
    registry = TransportRegistry()
    for transport in transports:
        registry.register(transport)
    await registry.start()
    return registry


__all__ = ["frame_for", "make_transport", "registry_with"]
