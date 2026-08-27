"""Value types shared by every transport implementation.

Nothing above this layer is allowed to know whether a frame travelled over
Bluetooth, LoRa, IP or a courier with a USB stick.  Everything a router needs in
order to choose between links is expressed here as numbers with units.
"""

from __future__ import annotations

import dataclasses
import enum
import time


class TransportKind(enum.StrEnum):
    """Which physical/logical bearer a provider represents."""

    AIRLINK = "airlink"
    MESHCORE_BLE = "meshcore-ble"
    LOCAL_BLUETOOTH = "local-bluetooth"
    IP = "ip"
    MOCK = "mock"
    LORA_DIRECT = "lora-direct"
    WIFI_DIRECT = "wifi-direct"
    DARES = "dares"
    RADIO_MAIL = "radio-mail"
    SATELLITE = "satellite"


class TransportStatus(enum.StrEnum):
    """Lifecycle state of a provider.

    ``DEGRADED`` is deliberately distinct from ``DISCONNECTED``: a BLE link that
    is up but has lost three of its last five writes is still usable for a P1
    call and useless for bulk sync, and the router must be able to tell the
    difference.
    """

    UNAVAILABLE = "UNAVAILABLE"
    """The platform cannot offer this transport at all (no radio, no permission)."""
    IDLE = "IDLE"
    """Available but not connected."""
    DISCOVERING = "DISCOVERING"
    CONNECTING = "CONNECTING"
    CONNECTED = "CONNECTED"
    DEGRADED = "DEGRADED"
    DISCONNECTED = "DISCONNECTED"
    FAILED = "FAILED"

    @property
    def can_send(self) -> bool:
        return self in (TransportStatus.CONNECTED, TransportStatus.DEGRADED)


class Reachability(enum.IntEnum):
    """How far a transport can carry a frame.  Higher reaches further."""

    NONE = 0
    """Nothing is reachable right now."""
    LINK_LOCAL = 1
    """Only directly paired peers (one BLE hop)."""
    NEIGHBOURHOOD = 2
    """A local multi-hop mesh - AirLink, Wi-Fi Direct groups."""
    REGIONAL = 3
    """A LoRa mesh or HF link spanning kilometres."""
    GLOBAL = 4
    """A real uplink: IP, satellite, radio mail into the internet."""


class EnergyCost(enum.IntEnum):
    """Coarse energy classes, in ascending cost per delivered frame.

    Deliberately coarse.  A phone cannot measure per-radio draw accurately, and
    a router that pretends to millijoule precision would be making decisions on
    noise.  What it *can* know is the ordering, and the ordering is stable.
    """

    NEGLIGIBLE = 0
    """Already-on shared bearer, e.g. an existing BLE connection."""
    LOW = 1
    HIGH = 2
    """Duty-cycled long-range radio, sustained scanning."""
    VERY_HIGH = 3
    """Cellular/satellite modem wake-up, HF transmit."""


@dataclasses.dataclass(frozen=True, slots=True)
class TransportCapabilities:
    """Static properties of a transport, known without probing the medium."""

    kind: TransportKind
    max_frame_bytes: int
    """Largest REMP frame that fits one transport unit before fragmentation."""
    supports_broadcast: bool
    supports_unicast: bool
    supports_fragmentation: bool
    """False for bearers where reassembly is impractical (e.g. a beacon-only link)."""
    trust_level: int
    """0-3.  How much the platform trusts frames arriving on this bearer to be
    from where they claim: 0 = open radio anyone can inject on, 3 = an
    authenticated, operator-controlled link.  Used by the routing engine to
    decide whether an unsigned frame may be acted on at all."""
    monetary_cost_per_frame: float = 0.0
    """Euros.  Non-zero only for metered bearers such as satellite."""


@dataclasses.dataclass(slots=True)
class TransportMetrics:
    """Live, measured properties.  Updated by the provider as traffic flows."""

    status: TransportStatus = TransportStatus.IDLE
    reachability: Reachability = Reachability.NONE
    estimated_latency_ms: float = 0.0
    """One-way estimate for a single frame, including media access delay."""
    energy_cost: EnergyCost = EnergyCost.LOW
    peer_count: int = 0
    frames_sent: int = 0
    frames_received: int = 0
    send_failures: int = 0
    last_success_at: float | None = None
    last_failure_at: float | None = None

    @property
    def recent_success_ratio(self) -> float:
        """Share of send attempts that succeeded, 1.0 when nothing was tried yet.

        Optimistic on an untried transport on purpose: refusing to try a link
        because it has no track record is how a network partitions itself.
        """
        attempts = self.frames_sent + self.send_failures
        return 1.0 if attempts == 0 else self.frames_sent / attempts

    def record_success(self, now: float | None = None) -> None:
        self.frames_sent += 1
        self.last_success_at = now if now is not None else time.time()

    def record_failure(self, now: float | None = None) -> None:
        self.send_failures += 1
        self.last_failure_at = now if now is not None else time.time()


@dataclasses.dataclass(frozen=True, slots=True)
class PeerRef:
    """A peer as a transport sees it, before REMP identity is established.

    ``address`` is bearer-specific and opaque above this layer: a BLE MAC or
    CoreBluetooth UUID, an ``ip:port``, a MeshCore contact key prefix.
    ``node_id`` is filled in once the peer's REMP identity is known.
    """

    transport: TransportKind
    address: str
    display_name: str = ""
    node_id: bytes | None = None
    rssi_dbm: int | None = None
    snr_db: float | None = None
    last_seen: float = 0.0

    @property
    def key(self) -> str:
        return f"{self.transport}:{self.address}"


@dataclasses.dataclass(frozen=True, slots=True)
class InboundFrame:
    """A frame as delivered upward by a transport, with its provenance."""

    payload: bytes
    """The raw REMP frame bytes, already reassembled if it was fragmented."""
    transport: TransportKind
    peer: PeerRef | None = None
    received_at: float = 0.0
    rssi_dbm: int | None = None
    snr_db: float | None = None


class TransportError(Exception):
    """Base class for transport failures."""


class NotConnectedError(TransportError):
    """A send was attempted while the transport was not able to send."""


class FrameTooLargeForTransport(TransportError):
    """The frame exceeds the MTU and the transport cannot fragment."""
