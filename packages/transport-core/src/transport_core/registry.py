"""Lifecycle management for a set of transports.

The registry owns every provider, keeps them connected, fans inbound frames into
one stream, and - critically - contains the blast radius when a provider
misbehaves.  Requirement 20 says the platform must never crash because a
transport disappears; this is where that is enforced, once, rather than in every
call site.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable, Iterable

from .provider import TransportProvider
from .types import (
    InboundFrame,
    NotConnectedError,
    PeerRef,
    Reachability,
    TransportError,
    TransportKind,
    TransportStatus,
)

logger = logging.getLogger("remp.transport.registry")

#: How many consecutive hard failures (raised exceptions, not send failures)
#: before a provider is quarantined and stops being offered to the router.
QUARANTINE_THRESHOLD = 3


class TransportRegistry:
    """Owns providers, supervises their pumps, and multiplexes inbound frames."""

    def __init__(self) -> None:
        self._providers: dict[TransportKind, TransportProvider] = {}
        self._pumps: dict[TransportKind, asyncio.Task[None]] = {}
        self._inbox: asyncio.Queue[InboundFrame] = asyncio.Queue(maxsize=1024)
        self._hard_failures: dict[TransportKind, int] = {}
        self._quarantined: set[TransportKind] = set()
        self._listeners: list[Callable[[TransportKind, TransportStatus], None]] = []
        self.frames_dropped_inbox_full = 0

    # ---- registration -------------------------------------------------------

    def register(self, provider: TransportProvider) -> None:
        kind = provider.capabilities.kind
        if kind in self._providers:
            raise ValueError(f"a provider for {kind} is already registered")
        self._providers[kind] = provider

    def unregister(self, kind: TransportKind) -> None:
        self._providers.pop(kind, None)
        task = self._pumps.pop(kind, None)
        if task is not None:
            task.cancel()

    def get(self, kind: TransportKind) -> TransportProvider | None:
        return self._providers.get(kind)

    def all_providers(self) -> list[TransportProvider]:
        """Every registered provider, including unavailable and quarantined ones.

        The dashboard needs the full picture; the router should use
        :meth:`usable_providers`.
        """
        return list(self._providers.values())

    def usable_providers(self) -> list[TransportProvider]:
        """Providers that are not quarantined and could carry a frame now."""
        return [
            provider
            for kind, provider in self._providers.items()
            if kind not in self._quarantined and provider.get_status().can_send
        ]

    def on_status_change(self, listener: Callable[[TransportKind, TransportStatus], None]) -> None:
        self._listeners.append(listener)

    # ---- lifecycle ----------------------------------------------------------

    async def start(self, kinds: Iterable[TransportKind] | None = None) -> None:
        """Connect the named providers (default: all) and start their pumps.

        A provider that fails to connect is left registered and reported, not
        removed: it may come back when the operator plugs the radio in.
        """
        targets = list(kinds) if kinds is not None else list(self._providers)
        results = await asyncio.gather(
            *(self._start_one(kind) for kind in targets), return_exceptions=True
        )
        for kind, result in zip(targets, results, strict=True):
            if isinstance(result, BaseException):
                logger.warning("transport %s failed to start: %s", kind, result)

    async def _start_one(self, kind: TransportKind) -> None:
        provider = self._providers[kind]
        try:
            connected = await provider.connect()
        except Exception:
            logger.exception("transport %s raised during connect", kind)
            self._note_hard_failure(kind)
            return
        self._notify(kind, provider.get_status())
        if connected and kind not in self._pumps:
            self._pumps[kind] = asyncio.create_task(self._pump(kind), name=f"remp-pump-{kind}")

    async def stop(self) -> None:
        """Disconnect everything.  Never raises; failures are logged."""
        for task in self._pumps.values():
            task.cancel()
        for task in self._pumps.values():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._pumps.clear()
        for kind, provider in self._providers.items():
            try:
                await provider.disconnect()
            except Exception:  # a broken provider must not block shutdown
                logger.exception("transport %s raised during disconnect", kind)

    async def _pump(self, kind: TransportKind) -> None:
        """Move frames from one provider's inbox into the shared inbox."""
        provider = self._providers[kind]
        while True:
            try:
                frame = await provider.receive(timeout=1.0)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("transport %s raised while receiving", kind)
                self._note_hard_failure(kind)
                await asyncio.sleep(1.0)
                continue
            if frame is None:
                continue
            try:
                self._inbox.put_nowait(frame)
            except asyncio.QueueFull:
                # Drop the newest rather than block the pump: blocking would
                # stall every other transport behind this one.
                self.frames_dropped_inbox_full += 1

    # ---- discovery ----------------------------------------------------------

    async def discover_all(self, timeout: float = 8.0) -> dict[TransportKind, list[PeerRef]]:
        """Run discovery on every usable provider concurrently."""
        kinds = [k for k, p in self._providers.items() if k not in self._quarantined]
        results = await asyncio.gather(
            *(self._discover_one(kind, timeout) for kind in kinds), return_exceptions=True
        )
        return {
            kind: (result if isinstance(result, list) else [])
            for kind, result in zip(kinds, results, strict=True)
        }

    async def _discover_one(self, kind: TransportKind, timeout: float) -> list[PeerRef]:
        try:
            return await asyncio.wait_for(self._providers[kind].discover(timeout), timeout + 2.0)
        except (TimeoutError, Exception):
            logger.debug("discovery on %s produced nothing", kind)
            return []

    # ---- traffic ------------------------------------------------------------

    async def send(
        self, kind: TransportKind, frame_bytes: bytes, peer: PeerRef | None = None
    ) -> bool:
        """Send via one named transport, absorbing any provider misbehaviour."""
        provider = self._providers.get(kind)
        if provider is None or kind in self._quarantined:
            return False
        try:
            return await provider.send(frame_bytes, peer)
        except (NotConnectedError, TransportError):
            return False
        except Exception:
            logger.exception("transport %s raised during send", kind)
            self._note_hard_failure(kind)
            return False

    async def receive(self, timeout: float | None = None) -> InboundFrame | None:
        if timeout is None:
            return await self._inbox.get()
        try:
            return await asyncio.wait_for(self._inbox.get(), timeout)
        except TimeoutError:
            return None

    async def stream(self) -> AsyncIterator[InboundFrame]:
        while True:
            frame = await self._inbox.get()
            yield frame

    # ---- health -------------------------------------------------------------

    def _note_hard_failure(self, kind: TransportKind) -> None:
        count = self._hard_failures.get(kind, 0) + 1
        self._hard_failures[kind] = count
        if count >= QUARANTINE_THRESHOLD and kind not in self._quarantined:
            logger.error(
                "quarantining transport %s after %d hard failures; it will no longer "
                "be offered to the routing engine until the service restarts",
                kind,
                count,
            )
            self._quarantined.add(kind)
            self._notify(kind, TransportStatus.FAILED)

    def _notify(self, kind: TransportKind, status: TransportStatus) -> None:
        for listener in self._listeners:
            try:
                listener(kind, status)
            except Exception:  # a bad listener must not break the registry
                logger.exception("transport status listener raised")

    @property
    def quarantined(self) -> frozenset[TransportKind]:
        return frozenset(self._quarantined)

    def best_reachability(self) -> Reachability:
        """The furthest any currently usable transport can reach."""
        return max(
            (p.get_reachability() for p in self.usable_providers()),
            default=Reachability.NONE,
        )

    def snapshot(self) -> list[dict[str, object]]:
        """Serialisable status of every provider, for the API and dashboard."""
        return [
            {
                "kind": str(provider.capabilities.kind),
                "status": str(provider.get_status()),
                "reachability": provider.get_reachability().name,
                "latency_ms": round(provider.get_estimated_latency_ms(), 1),
                "energy_cost": provider.get_estimated_energy_cost().name,
                "peers": provider.metrics.peer_count,
                "frames_sent": provider.metrics.frames_sent,
                "frames_received": provider.metrics.frames_received,
                "send_failures": provider.metrics.send_failures,
                "success_ratio": round(provider.metrics.recent_success_ratio, 3),
                "mtu": provider.capabilities.max_frame_bytes,
                "trust_level": provider.capabilities.trust_level,
                "quarantined": provider.capabilities.kind in self._quarantined,
            }
            for provider in self._providers.values()
        ]
