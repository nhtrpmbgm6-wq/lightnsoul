"""A behavioural stand-in for the AirLink phone mesh.

This is not a reimplementation of AirLink - nothing public says how AirLink
works on the wire.  It is a model of the *properties* a phone-to-phone
Bluetooth mesh has, so that everything above the transport can be exercised
against realistic behaviour:

* range-limited connectivity between moving nodes;
* multi-hop forwarding with a hop limit;
* packet loss and latency that scale with a weak link;
* nodes that appear, disappear and go to sleep.

Every message that crosses this backend is also a message that will cross a
real AirLink link unchanged, because the unit handed to
:meth:`AirLinkBackend.broadcast` is already a serialised REMP frame or
fragment.
"""

from __future__ import annotations

import asyncio
import dataclasses
import random
import time

from transport_core import PeerRef, TransportKind

from .transport import AirLinkBackend, InboundCallback

#: Typical usable range for phone-to-phone BLE in an urban environment with
#: bodies and walls in the way.  Deliberately pessimistic.
DEFAULT_RANGE_M = 40.0

#: Hop limit inside the simulated phone mesh, before the frame's own REMP ttl
#: takes over.  Bounds flooding cost in a dense crowd.
DEFAULT_MESH_HOPS = 4


@dataclasses.dataclass(slots=True)
class SimulatedPhone:
    """One handset in the simulated mesh."""

    node_name: str
    position: tuple[float, float] = (0.0, 0.0)
    battery_percent: float = 100.0
    asleep: bool = False
    """A phone with a dark screen may still relay, but less reliably."""


class AirLinkMeshSimulator:
    """The shared simulated medium every :class:`SimulatedAirLinkBackend` joins."""

    def __init__(
        self,
        *,
        range_m: float = DEFAULT_RANGE_M,
        packet_loss: float = 0.02,
        latency_ms: float = 120.0,
        latency_jitter_ms: float = 60.0,
        max_hops: int = DEFAULT_MESH_HOPS,
        seed: int = 0,
    ) -> None:
        self.range_m = range_m
        self.packet_loss = packet_loss
        self.latency_ms = latency_ms
        self.latency_jitter_ms = latency_jitter_ms
        self.max_hops = max_hops
        self._rng = random.Random(seed)
        self._backends: dict[str, SimulatedAirLinkBackend] = {}
        self.units_transmitted = 0
        self.units_delivered = 0
        self.units_lost = 0

    def join(self, backend: SimulatedAirLinkBackend) -> None:
        self._backends[backend.phone.node_name] = backend

    def leave(self, backend: SimulatedAirLinkBackend) -> None:
        self._backends.pop(backend.phone.node_name, None)

    def neighbours(self, backend: SimulatedAirLinkBackend) -> list[SimulatedAirLinkBackend]:
        """Backends within radio range and awake enough to be heard."""
        return [
            other
            for other in self._backends.values()
            if other is not backend and self._distance(backend, other) <= self.range_m
        ]

    def _distance(self, a: SimulatedAirLinkBackend, b: SimulatedAirLinkBackend) -> float:
        dx = a.phone.position[0] - b.phone.position[0]
        dy = a.phone.position[1] - b.phone.position[1]
        return (dx * dx + dy * dy) ** 0.5

    def _link_quality(self, distance: float) -> float:
        """1.0 at zero distance, 0.0 at the range limit."""
        return max(0.0, 1.0 - distance / self.range_m) if self.range_m > 0 else 0.0

    def transmit(
        self, sender: SimulatedAirLinkBackend, unit: bytes, hops_left: int | None = None
    ) -> None:
        """Flood ``unit`` from ``sender`` to its neighbours, then onward."""
        self.units_transmitted += 1
        remaining = self.max_hops if hops_left is None else hops_left
        if remaining <= 0:
            return
        loop = asyncio.get_running_loop()
        for neighbour in self.neighbours(sender):
            distance = self._distance(sender, neighbour)
            quality = self._link_quality(distance)
            # Loss rises as the link weakens, and a sleeping phone misses more.
            loss = self.packet_loss + (1.0 - quality) * 0.25
            if neighbour.phone.asleep:
                loss += 0.20
            if self._rng.random() < loss:
                self.units_lost += 1
                continue
            jitter = self._rng.uniform(-self.latency_jitter_ms, self.latency_jitter_ms)
            delay = max(0.0, (self.latency_ms + jitter) / 1000.0)
            rssi = int(-40 - 50 * (1.0 - quality))
            self.units_delivered += 1
            loop.call_later(
                delay, neighbour._receive, unit, sender.phone.node_name, rssi, remaining - 1
            )

    def move(self, node_name: str, position: tuple[float, float]) -> None:
        backend = self._backends.get(node_name)
        if backend is not None:
            backend.phone.position = position

    def stats(self) -> dict[str, object]:
        return {
            "nodes": len(self._backends),
            "units_transmitted": self.units_transmitted,
            "units_delivered": self.units_delivered,
            "units_lost": self.units_lost,
            "range_m": self.range_m,
            "max_hops": self.max_hops,
        }


class SimulatedAirLinkBackend(AirLinkBackend):
    """An :class:`AirLinkBackend` backed by :class:`AirLinkMeshSimulator`."""

    name = "simulated"

    def __init__(self, phone: SimulatedPhone, mesh: AirLinkMeshSimulator) -> None:
        self.phone = phone
        self.mesh = mesh
        self._on_inbound: InboundCallback | None = None
        self._running = False
        self._seen: set[bytes] = set()
        """Units already forwarded, so a flood terminates instead of looping."""
        self.units_relayed = 0

    async def start(self, on_inbound: InboundCallback) -> bool:
        self._on_inbound = on_inbound
        self.mesh.join(self)
        self._running = True
        return True

    async def stop(self) -> None:
        self._running = False
        self.mesh.leave(self)
        self._on_inbound = None

    async def broadcast(self, unit: bytes) -> bool:
        if not self._running:
            return False
        self._seen.add(_digest(unit))
        self.mesh.transmit(self, unit)
        return True

    async def peers(self) -> list[PeerRef]:
        if not self._running:
            return []
        now = time.time()
        return [
            PeerRef(
                transport=TransportKind.AIRLINK,
                address=neighbour.phone.node_name,
                display_name=neighbour.phone.node_name,
                rssi_dbm=int(-40 - 50 * (1.0 - self.mesh._link_quality(
                    self.mesh._distance(self, neighbour)
                ))),
                last_seen=now,
            )
            for neighbour in self.mesh.neighbours(self)
        ]

    def health(self) -> dict[str, object]:
        return {
            "backend": self.name,
            "available": self._running,
            "node": self.phone.node_name,
            "position": list(self.phone.position),
            "battery_percent": round(self.phone.battery_percent, 1),
            "asleep": self.phone.asleep,
            "neighbours": len(self.mesh.neighbours(self)) if self._running else 0,
            "units_relayed": self.units_relayed,
            "reason": (
                "simulated AirLink backend - behavioural stand-in, not the real "
                "AirLink protocol"
            ),
        }

    def _receive(self, unit: bytes, from_name: str, rssi: int, hops_left: int) -> None:
        if not self._running:
            return
        key = _digest(unit)
        already_seen = key in self._seen
        self._seen.add(key)
        if len(self._seen) > 4096:
            self._seen.clear()

        if not already_seen:
            peer = PeerRef(
                transport=TransportKind.AIRLINK,
                address=from_name,
                display_name=from_name,
                rssi_dbm=rssi,
                last_seen=time.time(),
            )
            if self._on_inbound is not None:
                self._on_inbound(unit, peer)
            # Relay onward: this is the mesh part of the mesh.
            if hops_left > 0:
                self.units_relayed += 1
                self.mesh.transmit(self, unit, hops_left)


def _digest(unit: bytes) -> bytes:
    from hashlib import blake2s

    return blake2s(unit, digest_size=8).digest()
