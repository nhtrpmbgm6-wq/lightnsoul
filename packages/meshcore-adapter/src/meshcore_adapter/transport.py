"""REMP over MeshCore: a :class:`TransportProvider` backed by a companion radio.

How a REMP frame rides MeshCore
-------------------------------
REMP frames are carried as MeshCore ``PAYLOAD_TYPE_GRP_DATA`` datagrams, sent
with ``CMD_SEND_CHANNEL_DATA`` (0x3E) and received as ``CHANNEL_DATA_RECV``
(0x1B).  This is the mechanism MeshCore documents for third-party applications:
a 16-bit ``data_type`` identifies the owning application and the firmware
carries the payload opaquely.

Two consequences shape everything above:

* **163 bytes per datagram.**  ``MAX_CHANNEL_DATA_LENGTH`` is a hard firmware
  limit, so this transport declares an MTU of 163 and relies on the transport
  layer's fragmentation for anything larger.  A signed P1 report with a
  position fix fits in one datagram by design (see the REMP sizing test).
* **The data_type is currently in the development range.**  ``0xFF10`` needs no
  registration but must be replaced with an allocated value from
  ``0x0100-0xFEFF`` before any public deployment.  See
  ``docs/research/PHASE0-DECISIONS.md``, item D-003.
"""

from __future__ import annotations

import logging
import time

from remp import MESHCORE_DATA_TYPE_REMP, MESHCORE_GRP_DATA_MTU
from transport_core import (
    EnergyCost,
    PeerRef,
    Reachability,
    TransportCapabilities,
    TransportKind,
    TransportProvider,
    TransportStatus,
)

from . import protocol as mc
from .companion import CompanionClient
from .link import CompanionLink

logger = logging.getLogger("remp.meshcore.transport")

#: Name of the REMP channel created on the companion radio.
DEFAULT_CHANNEL_NAME = "REMP"


class MeshCoreBLETransport(TransportProvider):
    """Carries REMP frames over a MeshCore LoRa mesh via a companion radio.

    Named for the usual attachment (BLE to a companion radio) but works over any
    :class:`~meshcore_adapter.link.CompanionLink` - the same class serves a
    phone paired over Bluetooth, a gateway with a USB radio, and a Wi-Fi
    Unified Companion.
    """

    def __init__(
        self,
        link: CompanionLink,
        *,
        channel_name: str = DEFAULT_CHANNEL_NAME,
        channel_secret: bytes | None = None,
        data_type: int = MESHCORE_DATA_TYPE_REMP,
        app_name: str = "remp",
    ) -> None:
        super().__init__()
        self.client = CompanionClient(link, app_name=app_name)
        self.channel_name = channel_name
        self.channel_secret = channel_secret
        self.data_type = data_type
        self.channel_index: int | None = None
        self.capabilities = TransportCapabilities(
            kind=TransportKind.MESHCORE_BLE,
            max_frame_bytes=MESHCORE_GRP_DATA_MTU,
            supports_broadcast=True,
            # MeshCore has direct contact messaging, but REMP addresses inside
            # its own frame and rides the group channel, so at this layer every
            # transmission is a broadcast onto the channel.  Unicast is not
            # claimed rather than faked.
            supports_unicast=False,
            supports_fragmentation=True,
            # An open LoRa channel: anyone in radio range can inject.  Trust
            # comes from the REMP signature, never from the bearer.
            trust_level=1,
        )
        # LoRa at typical MeshCore settings, plus store-and-forward hops.
        self.metrics.estimated_latency_ms = 4000.0
        self.metrics.energy_cost = EnergyCost.NEGLIGIBLE
        """The companion radio has its own battery; the phone only drives BLE."""
        self.client.on_event(self._on_companion_event)

    # ---- lifecycle ----------------------------------------------------------

    async def discover(self, timeout: float = 10.0) -> list[PeerRef]:
        """Report the companion radio itself as the peer.

        Scanning for MeshCore radios is the platform BLE scanner's job and is
        done by the app's pairing flow, not here: once a radio is chosen it is
        a configured attachment, not something rediscovered on every send.
        """
        if not self.client.connected:
            return []
        info = self.client.device_info
        peer = PeerRef(
            transport=TransportKind.MESHCORE_BLE,
            address=self.client.link.description,
            display_name=(info.model if info else "MeshCore companion"),
            last_seen=time.time(),
        )
        self._remember_peer(peer)
        return [peer]

    async def connect(self, peer: PeerRef | None = None) -> bool:
        self._set_status(TransportStatus.CONNECTING)
        if not await self.client.connect():
            self._set_status(TransportStatus.FAILED)
            logger.warning("MeshCore companion unavailable: %s", self.client.last_error)
            return False

        index = await self._ensure_channel()
        if index is None:
            # The radio is reachable but has no slot for us.  Reporting DEGRADED
            # rather than FAILED is deliberate: an operator can free a slot and
            # the transport will recover without a restart.  The companion
            # client is torn down all the same - a connect that returns False
            # must not leave a background drain task running against a radio
            # this transport is not using.
            await self.client.disconnect()
            self._set_status(TransportStatus.DEGRADED, Reachability.NONE)
            logger.error(
                "no MeshCore channel slot available for '%s'; free a slot on the radio",
                self.channel_name,
            )
            return False

        self.channel_index = index
        self._set_status(TransportStatus.CONNECTED, Reachability.REGIONAL)
        await self.discover()
        return True

    async def _ensure_channel(self) -> int | None:
        """Find or create the REMP channel on the radio."""
        existing = self.client.find_channel(self.channel_name)
        if existing is not None:
            return existing
        if self.channel_secret is None:
            # Without a configured secret, derive a hashtag-style key from the
            # channel name.  MeshCore documents this derivation and is explicit
            # that such channels are *not* private - which is fine, because REMP
            # provides its own confidentiality when it is wanted.
            from hashlib import sha256

            self.channel_secret = sha256(f"#{self.channel_name}".encode()).digest()[:16]
        slot = await self.client.find_free_channel()
        if slot is None:
            return None
        if not await self.client.set_channel(slot, self.channel_name, self.channel_secret):
            return None
        return slot

    async def disconnect(self) -> None:
        await self.client.disconnect()
        self._set_status(TransportStatus.DISCONNECTED)

    # ---- traffic ------------------------------------------------------------

    async def _send_unit(self, unit: bytes, peer: PeerRef | None) -> bool:
        if self.channel_index is None:
            return False
        if len(unit) > mc.MAX_CHANNEL_DATA_LENGTH:
            # The provider's fragmentation should have prevented this; treat it
            # as a bug worth surfacing rather than a silent truncation.
            logger.error(
                "refusing to send a %d-byte unit over MeshCore (limit %d)",
                len(unit),
                mc.MAX_CHANNEL_DATA_LENGTH,
            )
            return False
        return await self.client.send_channel_data(self.channel_index, self.data_type, unit)

    async def _on_companion_event(self, event: object) -> None:
        """Turn companion pushes into inbound REMP units."""
        if isinstance(event, mc.ChannelData):
            if event.data_type != self.data_type:
                return  # another application sharing the mesh; not ours
            peer = PeerRef(
                transport=TransportKind.MESHCORE_BLE,
                address=f"channel:{event.channel_index}",
                last_seen=time.time(),
                snr_db=event.snr_db,
            )
            self._deliver(event.payload, peer=peer, snr_db=event.snr_db)
        elif isinstance(event, mc.BatteryInfo):
            # A companion radio that is nearly flat is about to stop being a
            # route; reflect that so the router can prefer alternatives.
            percent = event.approximate_percent
            if percent is not None and percent < 10:
                self._set_status(TransportStatus.DEGRADED, Reachability.REGIONAL)

    # ---- status -------------------------------------------------------------

    def status(self) -> dict[str, object]:
        return {
            **self.client.status(),
            "channel_index": self.channel_index,
            "channel_name": self.channel_name,
            "data_type": f"{self.data_type:#06x}",
            "mtu": self.capabilities.max_frame_bytes,
        }
