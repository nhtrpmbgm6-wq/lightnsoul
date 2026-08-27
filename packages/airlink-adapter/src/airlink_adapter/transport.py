"""The AirLink transport and the narrow backend interface behind it.

Read :mod:`airlink_adapter.availability` first: AirLink has no public
third-party interface today.  This module exists so that the *rest* of the
platform can be finished, tested and deployed now, and so that adopting a real
AirLink interface later is a single, small, well-defined piece of work.
"""

from __future__ import annotations

import abc
import logging
import time
from collections.abc import Callable

from transport_core import (
    EnergyCost,
    PeerRef,
    Reachability,
    TransportCapabilities,
    TransportKind,
    TransportProvider,
    TransportStatus,
)

from .availability import AIRLINK_STATUS_SUMMARY

logger = logging.getLogger("remp.airlink")

#: Conservative MTU for a phone-to-phone Bluetooth mesh hop.  Chosen to be
#: comfortably below a negotiated BLE ATT MTU of 247 so that a REMP frame that
#: fits a MeshCore datagram also fits an AirLink hop without fragmentation.
DEFAULT_AIRLINK_MTU = 200

InboundCallback = Callable[[bytes, PeerRef], None]


class AirLinkBackend(abc.ABC):
    """Everything a real AirLink integration would have to provide.

    Deliberately five methods.  The narrower this interface is, the smaller the
    change when a public AirLink API appears, and the less of this platform is
    exposed to whatever shape that API turns out to have.
    """

    #: Human-readable name of the backend, shown on the dashboard.
    name: str = "airlink"

    @abc.abstractmethod
    async def start(self, on_inbound: InboundCallback) -> bool:
        """Join the mesh.  Returns whether the backend is now operational."""

    @abc.abstractmethod
    async def stop(self) -> None:
        """Leave the mesh.  Must be idempotent and must not raise."""

    @abc.abstractmethod
    async def broadcast(self, unit: bytes) -> bool:
        """Transmit one unit to every reachable peer."""

    @abc.abstractmethod
    async def peers(self) -> list[PeerRef]:
        """Currently reachable peers."""

    @abc.abstractmethod
    def health(self) -> dict[str, object]:
        """Diagnostics for the dashboard: link quality, mesh size, backend state."""


class NullAirLinkBackend(AirLinkBackend):
    """The backend used when no AirLink implementation is available.

    It reports honestly rather than pretending: every operation fails and
    :meth:`health` explains why.  That is what makes ``AirLink: UNAVAILABLE``
    appear on the dashboard with a reason attached, instead of the transport
    quietly vanishing from the list - which is how an operator ends up
    believing a route exists when it does not.
    """

    name = "none"

    def __init__(self, reason: str = AIRLINK_STATUS_SUMMARY) -> None:
        self.reason = reason

    async def start(self, on_inbound: InboundCallback) -> bool:
        logger.info("AirLink backend unavailable: %s", self.reason)
        return False

    async def stop(self) -> None:
        return None

    async def broadcast(self, unit: bytes) -> bool:
        return False

    async def peers(self) -> list[PeerRef]:
        return []

    def health(self) -> dict[str, object]:
        return {"backend": self.name, "available": False, "reason": self.reason}


class AirLinkTransport(TransportProvider):
    """REMP over AirLink, delegating to whichever backend is installed.

    Construct with :class:`NullAirLinkBackend` (the default) on a platform with
    no AirLink support, with
    :class:`~airlink_adapter.simulator.SimulatedAirLinkBackend` for development
    and demonstrations, and with a real backend when one becomes possible.
    """

    def __init__(
        self,
        backend: AirLinkBackend | None = None,
        *,
        mtu: int = DEFAULT_AIRLINK_MTU,
    ) -> None:
        super().__init__()
        self.backend = backend or NullAirLinkBackend()
        self.capabilities = TransportCapabilities(
            kind=TransportKind.AIRLINK,
            max_frame_bytes=mtu,
            supports_broadcast=True,
            # A phone mesh is a broadcast medium; REMP addresses inside its own
            # frame.  Unicast is not claimed, because claiming it would make the
            # router choose this bearer for addressed traffic it cannot target.
            supports_unicast=False,
            supports_fragmentation=True,
            # An open phone mesh anyone can join.  Trust comes from the REMP
            # signature, never from the bearer.
            trust_level=1,
        )
        self.metrics.estimated_latency_ms = 250.0
        """Per hop, including BLE connection interval and mesh forwarding."""
        self.metrics.energy_cost = EnergyCost.LOW
        if isinstance(self.backend, NullAirLinkBackend):
            self.metrics.status = TransportStatus.UNAVAILABLE

    async def discover(self, timeout: float = 10.0) -> list[PeerRef]:
        peers = await self.backend.peers()
        for peer in peers:
            self._remember_peer(peer)
        if peers and self.get_status().can_send:
            self.metrics.reachability = Reachability.NEIGHBOURHOOD
        return peers

    async def connect(self, peer: PeerRef | None = None) -> bool:
        self._set_status(TransportStatus.CONNECTING)
        if not await self.backend.start(self._on_inbound):
            self._set_status(TransportStatus.UNAVAILABLE)
            return False
        self._set_status(TransportStatus.CONNECTED, Reachability.NEIGHBOURHOOD)
        await self.discover()
        return True

    async def disconnect(self) -> None:
        await self.backend.stop()
        self._set_status(TransportStatus.DISCONNECTED)

    async def _send_unit(self, unit: bytes, peer: PeerRef | None) -> bool:
        return await self.backend.broadcast(unit)

    def _on_inbound(self, unit: bytes, peer: PeerRef) -> None:
        self._remember_peer(peer)
        self._deliver(unit, peer=peer, rssi_dbm=peer.rssi_dbm)

    def status(self) -> dict[str, object]:
        return {
            "kind": str(self.capabilities.kind),
            "status": str(self.get_status()),
            "peers": self.metrics.peer_count,
            "mtu": self.capabilities.max_frame_bytes,
            "backend": self.backend.health(),
            "last_seen": time.time() if self.metrics.peer_count else None,
        }
