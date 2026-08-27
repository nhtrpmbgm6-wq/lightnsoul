"""The :class:`TransportProvider` contract.

Every bearer - Bluetooth mesh, LoRa over a companion radio, plain IP, a future
HF gateway - implements this and nothing else is exposed upward.  The contract
is deliberately narrow, and every method has a defined behaviour in the failure
case, because "the transport went away" is the normal state of this system
rather than an exception.
"""

from __future__ import annotations

import abc
import asyncio
import contextlib
import time
from collections.abc import AsyncIterator

from .fragmentation import Reassembler, fragment, group_id_for
from .types import (
    EnergyCost,
    InboundFrame,
    NotConnectedError,
    PeerRef,
    Reachability,
    TransportCapabilities,
    TransportKind,
    TransportMetrics,
    TransportStatus,
)


class TransportProvider(abc.ABC):
    """Abstract bearer.

    Lifecycle::

        discover() -> connect() -> send()/receive() -> disconnect()

    Implementations must never raise out of :meth:`send` for an ordinary link
    failure; they return ``False`` and record it in :attr:`metrics`.  A raised
    exception means a programming error or a permanently broken provider, and
    the registry will quarantine the provider rather than retry it.
    """

    #: Subclasses override with their static capabilities.
    capabilities: TransportCapabilities

    def __init__(self) -> None:
        self.metrics = TransportMetrics()
        self._inbox: asyncio.Queue[InboundFrame] = asyncio.Queue(maxsize=512)
        self._reassembler = Reassembler()
        self._peers: dict[str, PeerRef] = {}

    # ---- required interface -------------------------------------------------

    @abc.abstractmethod
    async def discover(self, timeout: float = 10.0) -> list[PeerRef]:
        """Scan the medium and return the peers found.

        Must return an empty list rather than raising when the medium is
        unavailable; "no peers" and "no radio" are handled identically by the
        router, and only :meth:`get_status` distinguishes them.
        """

    @abc.abstractmethod
    async def connect(self, peer: PeerRef | None = None) -> bool:
        """Attach to the medium, optionally to one specific peer.

        ``peer=None`` means "attach to the medium generally", which is what a
        broadcast mesh does.  Returns success; never raises for an ordinary
        failure.
        """

    @abc.abstractmethod
    async def disconnect(self) -> None:
        """Detach.  Must be idempotent and must not raise."""

    @abc.abstractmethod
    async def _send_unit(self, unit: bytes, peer: PeerRef | None) -> bool:
        """Transmit one already-MTU-sized unit.  Implemented by subclasses.

        :meth:`send` handles fragmentation, metrics and status checks around it.
        """

    # ---- provided behaviour -------------------------------------------------

    async def send(self, frame_bytes: bytes, peer: PeerRef | None = None) -> bool:
        """Send a complete REMP frame, fragmenting if the MTU requires it.

        All-or-nothing: if any fragment fails, the whole send is reported as a
        failure so the routing engine can try another transport rather than
        leaving a torso in the mesh.
        """
        if not self.get_status().can_send:
            self.metrics.record_failure()
            raise NotConnectedError(f"{self.capabilities.kind} is {self.get_status()}")

        units = self._prepare_units(frame_bytes)
        for unit in units:
            if not await self._send_unit(unit, peer):
                self.metrics.record_failure()
                return False
        self.metrics.record_success()
        return True

    def _prepare_units(self, frame_bytes: bytes) -> list[bytes]:
        mtu = self.capabilities.max_frame_bytes
        if len(frame_bytes) <= mtu:
            return [frame_bytes]
        if not self.capabilities.supports_fragmentation:
            from .types import FrameTooLargeForTransport

            raise FrameTooLargeForTransport(
                f"{self.capabilities.kind} mtu is {mtu}, frame is {len(frame_bytes)} bytes "
                "and this transport cannot fragment"
            )
        # message_id lives at offset 2 of a REMP frame; see remp.frame.
        return fragment(frame_bytes, mtu, group_id_for(frame_bytes[2:10]))

    async def receive(self, timeout: float | None = None) -> InboundFrame | None:
        """Return the next inbound frame, or ``None`` on timeout."""
        if timeout is None:
            return await self._inbox.get()
        try:
            return await asyncio.wait_for(self._inbox.get(), timeout)
        except TimeoutError:
            return None

    async def stream(self) -> AsyncIterator[InboundFrame]:
        """Yield inbound frames until the provider is disconnected."""
        while True:
            frame = await self.receive(timeout=1.0)
            if frame is not None:
                yield frame
            elif not self.get_status().can_send:
                return

    def get_status(self) -> TransportStatus:
        return self.metrics.status

    def get_reachability(self) -> Reachability:
        return self.metrics.reachability

    def get_estimated_latency_ms(self) -> float:
        return self.metrics.estimated_latency_ms

    def get_estimated_energy_cost(self) -> EnergyCost:
        return self.metrics.energy_cost

    def known_peers(self) -> list[PeerRef]:
        return list(self._peers.values())

    # ---- helpers for implementations ---------------------------------------

    def _deliver(
        self,
        unit: bytes,
        peer: PeerRef | None = None,
        rssi_dbm: int | None = None,
        snr_db: float | None = None,
    ) -> None:
        """Called by an implementation when the medium yields a unit.

        Handles reassembly and drops the unit if the inbox is full - back
        pressure is preferable to unbounded queue growth on a device that may be
        offline for hours.
        """
        assembled = self._reassembler.feed(unit)
        if assembled is None:
            return
        inbound = InboundFrame(
            payload=assembled,
            transport=self.capabilities.kind,
            peer=peer,
            received_at=time.time(),
            rssi_dbm=rssi_dbm,
            snr_db=snr_db,
        )
        self.metrics.frames_received += 1
        with contextlib.suppress(asyncio.QueueFull):
            self._inbox.put_nowait(inbound)

    def _remember_peer(self, peer: PeerRef) -> None:
        self._peers[peer.key] = peer
        self.metrics.peer_count = len(self._peers)

    def _forget_peer(self, peer: PeerRef) -> None:
        self._peers.pop(peer.key, None)
        self.metrics.peer_count = len(self._peers)

    def _set_status(
        self, status: TransportStatus, reachability: Reachability | None = None
    ) -> None:
        self.metrics.status = status
        if reachability is not None:
            self.metrics.reachability = reachability
        elif not status.can_send:
            self.metrics.reachability = Reachability.NONE

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return (
            f"<{type(self).__name__} kind={self.capabilities.kind} "
            f"status={self.get_status()} peers={self.metrics.peer_count}>"
        )


class TransportUnavailable(TransportProvider):
    """A provider that reports a bearer this platform cannot offer.

    Used instead of ``None`` so that the rest of the system can enumerate every
    transport the platform *knows about*, and the dashboard can show
    "DARES: UNAVAILABLE (no gateway configured)" rather than silently omitting
    it.  Silent omission is how an operator ends up believing a route exists.
    """

    def __init__(self, kind: TransportKind, reason: str) -> None:
        super().__init__()
        self.reason = reason
        self.capabilities = TransportCapabilities(
            kind=kind,
            max_frame_bytes=0,
            supports_broadcast=False,
            supports_unicast=False,
            supports_fragmentation=False,
            trust_level=0,
        )
        self.metrics.status = TransportStatus.UNAVAILABLE

    async def discover(self, timeout: float = 10.0) -> list[PeerRef]:
        return []

    async def connect(self, peer: PeerRef | None = None) -> bool:
        return False

    async def disconnect(self) -> None:
        return None

    async def _send_unit(self, unit: bytes, peer: PeerRef | None) -> bool:
        return False
