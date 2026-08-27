"""In-process transports used by tests, the simulator and the demo harness.

:class:`VirtualMedium` models a shared broadcast medium with the impairments
that actually break mesh software in the field: loss, latency jitter, duplicate
delivery, and partitions.  It is not a radio simulator - it makes no attempt at
propagation physics - it is a *fault injector*, and every impairment it offers
maps to a failure the platform is required to survive (see
docs/testing/TESTPLAN.md).
"""

from __future__ import annotations

import asyncio
import dataclasses
import random
import time

from .provider import TransportProvider
from .types import (
    EnergyCost,
    PeerRef,
    Reachability,
    TransportCapabilities,
    TransportKind,
    TransportStatus,
)


@dataclasses.dataclass(slots=True)
class MediumConditions:
    """Impairments applied to every transmission on a medium."""

    packet_loss: float = 0.0
    """Probability in [0, 1] that a unit is silently dropped."""
    latency_ms: float = 0.0
    latency_jitter_ms: float = 0.0
    duplicate_probability: float = 0.0
    """Probability that a delivered unit is delivered twice - the mesh case that
    makes deduplication mandatory rather than an optimisation."""
    max_range_m: float = float("inf")
    """Nodes further apart than this cannot hear each other."""

    def sample_latency(self, rng: random.Random) -> float:
        if self.latency_jitter_ms <= 0:
            return self.latency_ms / 1000.0
        jitter = rng.uniform(-self.latency_jitter_ms, self.latency_jitter_ms)
        return max(0.0, (self.latency_ms + jitter) / 1000.0)


class VirtualMedium:
    """A shared broadcast medium that :class:`MockTransport` instances attach to."""

    def __init__(
        self,
        conditions: MediumConditions | None = None,
        seed: int = 0,
        name: str = "medium",
    ) -> None:
        self.name = name
        self.conditions = conditions or MediumConditions()
        self._rng = random.Random(seed)
        self._members: dict[str, MockTransport] = {}
        self._partitions: dict[str, str] = {}
        self.units_offered = 0
        self.units_delivered = 0
        self.units_dropped = 0

    # ---- membership ---------------------------------------------------------

    def attach(self, transport: MockTransport) -> None:
        self._members[transport.address] = transport

    def detach(self, transport: MockTransport) -> None:
        self._members.pop(transport.address, None)

    def members(self) -> list[MockTransport]:
        return list(self._members.values())

    # ---- fault injection ----------------------------------------------------

    def set_partition(self, address: str, partition: str) -> None:
        """Place a node in a named partition.

        Nodes in different partitions cannot hear each other.  The default
        partition is ``""``; putting half the nodes in ``"north"`` and half in
        ``"south"`` splits the network cleanly, which is the scenario that
        exposes store-and-forward bugs.
        """
        self._partitions[address] = partition

    def clear_partitions(self) -> None:
        self._partitions.clear()

    def _partition_of(self, address: str) -> str:
        return self._partitions.get(address, "")

    def _can_hear(self, sender: MockTransport, receiver: MockTransport) -> bool:
        if self._partition_of(sender.address) != self._partition_of(receiver.address):
            return False
        if self.conditions.max_range_m == float("inf"):
            return True
        return sender.distance_to(receiver) <= self.conditions.max_range_m

    # ---- transmission -------------------------------------------------------

    async def broadcast(
        self, sender: MockTransport, unit: bytes, target_address: str | None = None
    ) -> bool:
        """Deliver ``unit`` from ``sender`` to every reachable member.

        The return value models what a real radio can actually observe:

        * A **broadcast** returns True whenever the transmission happened.  A
          transmitter has no way to know whether anyone was listening, and
          pretending otherwise would hand the routing engine information the
          real system cannot have.
        * A **unicast** returns whether the addressed peer was reachable, which
          a connection-oriented bearer *does* learn from its link-layer
          acknowledgement.
        """
        self.units_offered += 1
        delivered_any = False
        for member in list(self._members.values()):
            if member is sender:
                continue
            if target_address is not None and member.address != target_address:
                continue
            if not self._can_hear(sender, member):
                continue
            if self._rng.random() < self.conditions.packet_loss:
                self.units_dropped += 1
                continue
            copies = 2 if self._rng.random() < self.conditions.duplicate_probability else 1
            for _ in range(copies):
                delay = self.conditions.sample_latency(self._rng)
                asyncio.get_running_loop().call_later(
                    delay, member._receive_from_medium, unit, sender.address
                )
                self.units_delivered += 1
            delivered_any = True
        # Broadcast: the transmission itself is the success criterion.
        # Unicast: success means the addressed peer was actually reachable.
        return True if target_address is None else delivered_any


class MockTransport(TransportProvider):
    """A transport backed by a :class:`VirtualMedium`.

    Used to exercise every layer above the radio without any hardware, and as
    the stand-in for bearers that have no public API yet.
    """

    def __init__(
        self,
        address: str,
        medium: VirtualMedium,
        *,
        kind: TransportKind = TransportKind.MOCK,
        mtu: int = 512,
        reachability: Reachability = Reachability.NEIGHBOURHOOD,
        latency_ms: float = 50.0,
        energy_cost: EnergyCost = EnergyCost.LOW,
        trust_level: int = 1,
        position: tuple[float, float] = (0.0, 0.0),
        display_name: str = "",
    ) -> None:
        super().__init__()
        self.address = address
        self.display_name = display_name or address
        self.position = position
        self._medium = medium
        self._declared_reachability = reachability
        self.capabilities = TransportCapabilities(
            kind=kind,
            max_frame_bytes=mtu,
            supports_broadcast=True,
            supports_unicast=True,
            supports_fragmentation=True,
            trust_level=trust_level,
        )
        self.metrics.estimated_latency_ms = latency_ms
        self.metrics.energy_cost = energy_cost

    def distance_to(self, other: MockTransport) -> float:
        """Planar distance in metres.  Adequate at neighbourhood scale."""
        dx = self.position[0] - other.position[0]
        dy = self.position[1] - other.position[1]
        return (dx * dx + dy * dy) ** 0.5

    async def discover(self, timeout: float = 10.0) -> list[PeerRef]:
        self._set_status(TransportStatus.DISCOVERING)
        peers = [
            PeerRef(
                transport=self.capabilities.kind,
                address=member.address,
                display_name=member.display_name,
                last_seen=time.time(),
            )
            for member in self._medium.members()
            if member is not self and self._medium._can_hear(self, member)
        ]
        for peer in peers:
            self._remember_peer(peer)
        self._set_status(
            TransportStatus.CONNECTED if self._attached else TransportStatus.IDLE,
            self._declared_reachability if peers else Reachability.NONE,
        )
        return peers

    _attached = False

    async def connect(self, peer: PeerRef | None = None) -> bool:
        self._medium.attach(self)
        self._attached = True
        self._set_status(TransportStatus.CONNECTED, self._declared_reachability)
        return True

    async def disconnect(self) -> None:
        self._medium.detach(self)
        self._attached = False
        self._set_status(TransportStatus.DISCONNECTED, Reachability.NONE)

    async def _send_unit(self, unit: bytes, peer: PeerRef | None) -> bool:
        return await self._medium.broadcast(
            self, unit, target_address=peer.address if peer is not None else None
        )

    def _receive_from_medium(self, unit: bytes, from_address: str) -> None:
        """Called by the medium (via the event loop) when a unit arrives."""
        peer = PeerRef(
            transport=self.capabilities.kind,
            address=from_address,
            last_seen=time.time(),
        )
        self._remember_peer(peer)
        self._deliver(unit, peer=peer, rssi_dbm=-70)

    # ---- fault injection on this node --------------------------------------

    def fail(self, reason: str = "injected failure") -> None:
        """Simulate this node's radio dying (battery flat, antenna broken)."""
        self._medium.detach(self)
        self._attached = False
        self.metrics.status = TransportStatus.FAILED
        self.metrics.reachability = Reachability.NONE
        self.failure_reason = reason

    failure_reason: str | None = None

    def degrade(self) -> None:
        """Simulate a link that is up but unreliable."""
        self._set_status(TransportStatus.DEGRADED, self._declared_reachability)


class LoopbackTransport(TransportProvider):
    """A transport that delivers everything sent on it straight back to itself.

    Useful for wiring up a single-process end-to-end test of the message
    pipeline without any medium at all.
    """

    capabilities = TransportCapabilities(
        kind=TransportKind.MOCK,
        max_frame_bytes=1024,
        supports_broadcast=True,
        supports_unicast=True,
        supports_fragmentation=True,
        trust_level=3,
    )

    async def discover(self, timeout: float = 10.0) -> list[PeerRef]:
        return []

    async def connect(self, peer: PeerRef | None = None) -> bool:
        self._set_status(TransportStatus.CONNECTED, Reachability.LINK_LOCAL)
        return True

    async def disconnect(self) -> None:
        self._set_status(TransportStatus.DISCONNECTED)

    async def _send_unit(self, unit: bytes, peer: PeerRef | None) -> bool:
        self._deliver(unit)
        return True
