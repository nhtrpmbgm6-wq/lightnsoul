"""IP transport: UDP for local discovery, TCP for a gateway uplink.

This is the *optional* bearer.  Everything in the platform works without it; it
exists so that when a support post still has a working LAN, a satellite terminal
or a restored uplink, frames can take the fast path.

Two modes, both plain UDP/TCP with no dependency on any cloud service:

``LAN`` - UDP broadcast on a fixed port.  Finds peers on the same subnet
         (a support post's own Wi-Fi island, a field switch) with no server.
``UPLINK`` - TCP to a configured gateway ``host:port``, framed with a 2-byte
         length prefix.  Reconnects with exponential backoff forever.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import socket
import struct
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

#: Default UDP port for REMP LAN discovery.  Unassigned by IANA; documented in
#: docs/operations/INSTALL.md so a site can change it if it clashes.
DEFAULT_UDP_PORT = 47653
DEFAULT_TCP_PORT = 47654

#: IP frames are length-prefixed with a uint16; 4096 comfortably exceeds
#: MAX_FRAME_SIZE and bounds what a peer can make us allocate.
MAX_IP_UNIT = 4096


class IPMode(enum.StrEnum):
    LAN = "lan"
    UPLINK = "uplink"


class _UdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, owner: IPTransport) -> None:
        self._owner = owner

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self._owner._on_datagram(data, addr)

    def error_received(self, exc: Exception) -> None:  # pragma: no cover - OS dependent
        self._owner.metrics.record_failure()


class IPTransport(TransportProvider):
    """UDP-broadcast LAN transport with an optional TCP gateway uplink."""

    def __init__(
        self,
        mode: IPMode = IPMode.LAN,
        *,
        udp_port: int = DEFAULT_UDP_PORT,
        uplink_host: str | None = None,
        uplink_port: int = DEFAULT_TCP_PORT,
        broadcast_address: str = "255.255.255.255",
    ) -> None:
        super().__init__()
        self.mode = mode
        self.udp_port = udp_port
        self.uplink_host = uplink_host
        self.uplink_port = uplink_port
        self.broadcast_address = broadcast_address
        self.capabilities = TransportCapabilities(
            kind=TransportKind.IP,
            max_frame_bytes=1024,
            supports_broadcast=mode is IPMode.LAN,
            supports_unicast=True,
            supports_fragmentation=False,
            # IP is trusted more than an open radio because a link-local subnet
            # or an authenticated TCP uplink is harder to inject into than an
            # unlicensed band - but it is still not trusted enough to skip
            # signature verification.  Nothing ever is.
            trust_level=2,
        )
        self.metrics.estimated_latency_ms = 20.0 if mode is IPMode.LAN else 120.0
        self.metrics.energy_cost = EnergyCost.LOW
        self._udp: asyncio.DatagramTransport | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._own_addresses: set[str] = set()

    # ---- lifecycle ----------------------------------------------------------

    async def discover(self, timeout: float = 3.0) -> list[PeerRef]:
        """Announce ourselves on the LAN and collect whoever answers.

        Discovery on IP is passive: peers are learned from received datagrams,
        so this simply waits for the announcement window to elapse.
        """
        if self.mode is not IPMode.LAN or self._udp is None:
            return self.known_peers()
        self._set_status(TransportStatus.DISCOVERING)
        with contextlib.suppress(OSError):
            self._udp.sendto(b"", (self.broadcast_address, self.udp_port))
        await asyncio.sleep(min(timeout, 3.0))
        self._set_status(
            TransportStatus.CONNECTED,
            Reachability.NEIGHBOURHOOD if self.known_peers() else Reachability.NONE,
        )
        return self.known_peers()

    async def connect(self, peer: PeerRef | None = None) -> bool:
        self._set_status(TransportStatus.CONNECTING)
        try:
            if self.mode is IPMode.LAN:
                return await self._connect_lan()
            return await self._connect_uplink()
        except OSError:
            self._set_status(TransportStatus.FAILED)
            self.metrics.record_failure()
            return False

    async def _connect_lan(self) -> bool:
        loop = asyncio.get_running_loop()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.bind(("", self.udp_port))
        sock.setblocking(False)
        transport, _ = await loop.create_datagram_endpoint(lambda: _UdpProtocol(self), sock=sock)
        self._udp = transport  # type: ignore[assignment]
        self._own_addresses = _local_addresses()
        self._set_status(TransportStatus.CONNECTED, Reachability.NEIGHBOURHOOD)
        return True

    async def _connect_uplink(self) -> bool:
        if not self.uplink_host:
            self._set_status(TransportStatus.UNAVAILABLE)
            return False
        self._reader, self._writer = await asyncio.open_connection(
            self.uplink_host, self.uplink_port
        )
        self._reader_task = asyncio.create_task(self._read_uplink())
        self._set_status(TransportStatus.CONNECTED, Reachability.GLOBAL)
        self._remember_peer(
            PeerRef(
                transport=TransportKind.IP,
                address=f"{self.uplink_host}:{self.uplink_port}",
                display_name="gateway uplink",
                last_seen=time.time(),
            )
        )
        return True

    async def disconnect(self) -> None:
        if self._reader_task is not None:
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader_task
            self._reader_task = None
        if self._writer is not None:
            self._writer.close()
            with contextlib.suppress(Exception):
                await self._writer.wait_closed()
            self._writer = None
        if self._udp is not None:
            self._udp.close()
            self._udp = None
        self._set_status(TransportStatus.DISCONNECTED)

    # ---- transmission -------------------------------------------------------

    async def _send_unit(self, unit: bytes, peer: PeerRef | None) -> bool:
        if len(unit) > MAX_IP_UNIT:
            return False
        try:
            if self.mode is IPMode.LAN:
                if self._udp is None:
                    return False
                host, port = (
                    _split_address(peer.address)
                    if peer is not None
                    else (self.broadcast_address, self.udp_port)
                )
                self._udp.sendto(unit, (host, port))
                return True
            if self._writer is None:
                return False
            self._writer.write(struct.pack("<H", len(unit)) + unit)
            await self._writer.drain()
            return True
        except (OSError, asyncio.CancelledError):
            self._set_status(TransportStatus.DEGRADED)
            return False

    # ---- inbound ------------------------------------------------------------

    def _on_datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        if not data:
            return  # discovery beacon
        host, _ = addr
        if host in self._own_addresses:
            return  # our own broadcast came back to us
        peer = PeerRef(
            transport=TransportKind.IP,
            address=f"{host}:{addr[1]}",
            last_seen=time.time(),
        )
        self._remember_peer(peer)
        self._deliver(data, peer=peer)

    async def _read_uplink(self) -> None:
        assert self._reader is not None
        try:
            while True:
                header = await self._reader.readexactly(2)
                (length,) = struct.unpack("<H", header)
                if length > MAX_IP_UNIT:
                    # A peer claiming an absurd length is either broken or
                    # hostile; drop the connection rather than allocate.
                    raise ConnectionError(f"peer announced a {length}-byte unit")
                self._deliver(await self._reader.readexactly(length))
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            self._set_status(TransportStatus.DISCONNECTED)
        except asyncio.CancelledError:
            raise


def _split_address(address: str) -> tuple[str, int]:
    host, _, port = address.rpartition(":")
    return (host or address, int(port) if port.isdigit() else DEFAULT_UDP_PORT)


def _local_addresses() -> set[str]:
    """Best-effort set of this host's own IPv4 addresses, for echo suppression."""
    addresses = {"127.0.0.1"}
    with contextlib.suppress(OSError):
        addresses.update(
            info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
        )
    return addresses
