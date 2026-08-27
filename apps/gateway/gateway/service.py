"""The gateway service: transports, routing, pipeline, outbox and persistence.

This is the composition root.  Everything below it is independently testable;
this class is where the pieces are wired into a running noodsteunpunt.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from pathlib import Path

from airlink_adapter import (
    AIRLINK_STATUS_SUMMARY,
    AirLinkMeshSimulator,
    AirLinkTransport,
    NullAirLinkBackend,
    SimulatedAirLinkBackend,
    SimulatedPhone,
    capability_report,
)
from meshcore_adapter import (
    BleCompanionLink,
    CompanionLink,
    SerialCompanionLink,
    SimulatedCompanionLink,
    TcpCompanionLink,
)
from meshcore_adapter.transport import MeshCoreBLETransport
from remp import (
    AckKind,
    AckPayload,
    Category,
    EmergencyPayload,
    Flags,
    Frame,
    IdentityPayload,
    MessageStatus,
    MessageType,
    PresencePayload,
    Priority,
    StatusPayload,
    clamp_timestamp,
    derive_message_id,
    short_id,
)
from remp_crypto import DeviceIdentity, FileKeyStore, MemoryKeyStore, SequenceCounter
from routing_engine import (
    KeyDirectory,
    Outbox,
    ReceivedMessage,
    ReceivePipeline,
    RoutingEngine,
    UnknownSenderPolicy,
)
from transport_core import (
    IPMode,
    IPTransport,
    TransportKind,
    TransportRegistry,
    TransportStatus,
    TransportUnavailable,
)

from .config import GatewayConfig
from .db import Database, SealedStore
from .events import EventBus
from .rbac import Role
from .store import GatewayRepository, SqliteMessageStore

logger = logging.getLogger("remp.gateway")

#: Transports the platform knows about but that are not implemented yet.  They
#: are registered as explicitly unavailable so an operator sees the full picture
#: rather than a short list that looks complete.
PLANNED_TRANSPORTS: dict[TransportKind, str] = {
    TransportKind.DARES: "planned: no DARES/Winlink gateway adapter configured",
    TransportKind.RADIO_MAIL: "planned: no radio-mail (Winlink/VARA) adapter configured",
    TransportKind.SATELLITE: "planned: no satellite terminal configured",
    TransportKind.LORA_DIRECT: "planned: use a MeshCore companion radio instead",
    TransportKind.WIFI_DIRECT: "planned: not implemented on this platform",
    TransportKind.LOCAL_BLUETOOTH: "not applicable on a gateway host",
}


class GatewayService:
    """One noodsteunpunt / gateway node."""

    def __init__(self, config: GatewayConfig) -> None:
        self.config = config
        self.started_at = time.time()
        self.events = EventBus()

        config.data_dir.mkdir(parents=True, exist_ok=True)
        self.keystore = self._open_keystore(config)
        self.identity: DeviceIdentity = self.keystore.get_or_create_identity()
        self.sequence = SequenceCounter()

        self.db = Database(
            config.database_path, SealedStore(self.identity.export_private_bytes() * 2)
        )
        self.repository = GatewayRepository(self.db)
        self.message_store = SqliteMessageStore(self.db)

        self.registry = TransportRegistry()
        self.engine = RoutingEngine(self.registry)
        self.outbox = Outbox(self.message_store, self.engine)
        self.directory = KeyDirectory()
        self.pipeline = ReceivePipeline(
            self.identity,
            self.engine,
            directory=self.directory,
            # A gateway sits between citizens and a crisis organisation.  It
            # accepts unverified citizen reports - refusing them would make the
            # platform useless to anyone not enrolled in advance - but every
            # message it stores records whether it was verified, and the
            # dashboard shows that distinction on every row.
            unknown_sender_policy=UnknownSenderPolicy.ACCEPT_UNVERIFIED,
            relay_enabled=config.relay_enabled,
            # Carry what we relay: a noodsteunpunt is exactly the node that
            # bridges two halves of a partitioned network, and it can only do
            # that if it still holds the message when the other half reappears.
            relay_sink=self.outbox.enqueue_relay,
        )
        self.pipeline.on_message(self._on_message)

        self._tasks: list[asyncio.Task[None]] = []
        self._airlink_mesh: AirLinkMeshSimulator | None = None
        self.running = False
        self.restore_sequence_counter()

    # ---- start-up -----------------------------------------------------------

    @staticmethod
    def _open_keystore(config: GatewayConfig) -> FileKeyStore | MemoryKeyStore:
        if not config.keystore_passphrase:
            logger.warning(
                "no key store passphrase configured; using an ephemeral in-memory "
                "identity. Peers will not recognise this gateway across restarts."
            )
            return MemoryKeyStore()
        return FileKeyStore(config.keystore_path, config.keystore_passphrase)

    def restore_sequence_counter(self) -> None:
        """Resume our outbound sequence above anything we have already sent."""
        row = self.db.query_one(
            "SELECT MAX(sequence) AS s FROM messages WHERE source_id = ? AND direction = 'OUT'",
            (short_id(self.identity.node_id),),
        )
        highest = (row["s"] if row and row["s"] is not None else 0) or 0
        self.sequence = SequenceCounter.restore(int(highest))

    def _register(self, provider: object) -> None:
        """Register a provider unless one of that kind is already present.

        Lets an embedder - the demonstration harness, an integration test, a
        site with an unusual radio - inject its own transport before start()
        and have the service leave it alone, instead of the service overwriting
        it with a placeholder.
        """
        kind = provider.capabilities.kind  # type: ignore[attr-defined]
        if self.registry.get(kind) is None:
            self.registry.register(provider)  # type: ignore[arg-type]

    def build_transports(self) -> None:
        """Register every transport this deployment offers, available or not."""
        if self.config.enable_meshcore:
            link = self._build_meshcore_link()
            if link is not None:
                self._register(
                    MeshCoreBLETransport(link, channel_name=self.config.meshcore_channel)
                )
            else:
                self._register(
                    TransportUnavailable(
                        TransportKind.MESHCORE_BLE,
                        "no MeshCore companion radio configured (set REMP_MESHCORE_LINK)",
                    )
                )
        else:
            self._register(
                TransportUnavailable(TransportKind.MESHCORE_BLE, "disabled by configuration")
            )

        if self.config.enable_ip:
            self._register(
                IPTransport(IPMode.LAN, udp_port=self.config.ip_udp_port)
            )
        else:
            self._register(
                TransportUnavailable(TransportKind.IP, "disabled by configuration")
            )

        if self.config.enable_airlink:
            self._airlink_mesh = AirLinkMeshSimulator()
            backend = SimulatedAirLinkBackend(
                SimulatedPhone(self.config.node_name, (0.0, 0.0)), self._airlink_mesh
            )
            self._register(AirLinkTransport(backend))
        else:
            self._register(
                AirLinkTransport(NullAirLinkBackend(AIRLINK_STATUS_SUMMARY))
            )

        for kind, reason in PLANNED_TRANSPORTS.items():
            self._register(TransportUnavailable(kind, reason))

    def _build_meshcore_link(self) -> CompanionLink | None:
        spec = self.config.meshcore_link.strip()
        if not spec:
            return None
        if spec == "sim":
            return SimulatedCompanionLink(f"{self.config.node_name}-radio")
        scheme, _, target = spec.partition(":")
        if scheme == "ble":
            return BleCompanionLink(target)
        if scheme == "serial":
            return SerialCompanionLink(target)
        if scheme == "tcp":
            host, _, port = target.rpartition(":")
            return TcpCompanionLink(host or target, int(port) if port.isdigit() else 5000)
        logger.error("unrecognised REMP_MESHCORE_LINK value: %r", spec)
        return None

    async def start(self) -> None:
        for warning in self.config.warnings():
            logger.warning("%s", warning)
        self.build_transports()
        await self.registry.start()
        self.registry.on_status_change(
            lambda kind, status: self.events.publish(
                "transport.status", {"kind": str(kind), "status": str(status)}
            )
        )
        self.running = True
        self._tasks = [
            asyncio.create_task(self._receive_loop(), name="remp-receive"),
            asyncio.create_task(self._outbox_loop(), name="remp-outbox"),
            asyncio.create_task(self._maintenance_loop(), name="remp-maintenance"),
        ]
        self.repository.audit(
            "gateway.start",
            subject=short_id(self.identity.node_id),
            detail=f"node={self.config.node_name}",
        )
        logger.info(
            "gateway '%s' started as node %s",
            self.config.node_name,
            short_id(self.identity.node_id),
        )
        await self.announce_identity()

    async def stop(self) -> None:
        self.running = False
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()
        await self.registry.stop()
        self.repository.audit("gateway.stop", subject=short_id(self.identity.node_id))
        self.db.close()

    # ---- loops --------------------------------------------------------------

    async def _receive_loop(self) -> None:
        while True:
            try:
                inbound = await self.registry.receive(timeout=1.0)
                if inbound is not None:
                    await self.pipeline.process(inbound)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("receive loop error")
                await asyncio.sleep(0.5)

    async def _outbox_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(self.config.outbox_tick_seconds)
                sent = await self.outbox.run_once()
                if sent:
                    self.events.publish("outbox.tick", {"sent": sent, "depth": self.outbox.depth()})
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("outbox loop error")
                await asyncio.sleep(1.0)

    async def _maintenance_loop(self) -> None:
        """Retention, presence beacons and periodic identity re-announcement."""
        while True:
            try:
                await asyncio.sleep(300.0)
                removed = self.db.apply_retention(
                    self.config.retention_days, self.config.audit_retention_days
                )
                if any(removed.values()):
                    self.repository.audit("retention.applied", detail=str(removed))
                await self.announce_presence()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("maintenance loop error")
                await asyncio.sleep(30.0)

    # ---- outbound -----------------------------------------------------------

    def _next_frame_header(self) -> tuple[int, int, bytes]:
        # Clamped so that a gateway whose RTC battery has died still transmits.
        now = clamp_timestamp(int(time.time()))
        sequence = self.sequence.next()
        return now, sequence, derive_message_id(self.identity.node_id, sequence, now)

    async def announce_identity(self) -> None:
        frame = self.pipeline.build_identity_announcement(
            self.sequence, self.config.node_name, Role.OPERATOR.wire_value
        )
        self.outbox.enqueue(frame)

    async def announce_presence(self) -> None:
        from remp.payloads import NodeCapability

        now, sequence, message_id = self._next_frame_header()
        capabilities = NodeCapability.GATEWAY | NodeCapability.RELAY | NodeCapability.POWERED
        if self.registry.get(TransportKind.MESHCORE_BLE) is not None:
            capabilities |= NodeCapability.MESHCORE_BRIDGE
        frame = self.identity.sign_frame(
            Frame(
                message_type=MessageType.PRESENCE,
                message_id=message_id,
                source_id=self.identity.node_id,
                timestamp=now,
                priority=Priority.P4,
                sequence=sequence,
                payload=PresencePayload(
                    battery_percent=255,
                    capabilities=int(capabilities),
                    role=Role.OPERATOR.wire_value,
                    display_name=self.config.node_name,
                ).encode(),
            )
        )
        self.outbox.enqueue(frame)

    def send_message(
        self,
        *,
        message_type: MessageType,
        payload: bytes,
        priority: Priority,
        category: Category,
        destination: bytes | None = None,
        request_ack: bool = False,
        latitude: float | None = None,
        longitude: float | None = None,
    ) -> Frame:
        """Queue an outbound message from this gateway."""
        from remp import BROADCAST_ID, Location

        now, sequence, message_id = self._next_frame_header()
        flags = Flags.RELAY_OK | (Flags.REQUEST_ACK if request_ack else Flags.NONE)
        location = (
            Location(latitude, longitude)
            if latitude is not None and longitude is not None
            else None
        )
        frame = self.identity.sign_frame(
            Frame(
                message_type=message_type,
                message_id=message_id,
                source_id=self.identity.node_id,
                destination_id=destination or BROADCAST_ID,
                timestamp=now,
                priority=priority,
                category=category,
                sequence=sequence,
                location=location,
                payload=payload,
                flags=flags,
            )
        )
        self.outbox.enqueue(frame)
        self.events.publish(
            "message.queued",
            {"message_id": short_id(frame.message_id), "priority": priority.name},
        )
        return frame

    async def acknowledge(
        self, message_id: str, *, kind: AckKind = AckKind.ACKNOWLEDGED, note: str = "",
        actor: str = "operator", role: str = ""
    ) -> Frame | None:
        """Send an ACK back to the originator of a stored message.

        This is step 9-11 of the demonstration scenario: the operator confirms
        receipt and the citizen's handset shows MELDING ONTVANGEN.
        """
        row = self.db.query_one(
            "SELECT frame FROM messages WHERE message_id = ?", (message_id,)
        )
        if row is None:
            return None
        original = Frame.decode(row["frame"])
        ack = self.pipeline.build_ack(original, kind, self.sequence, note)
        self.outbox.enqueue(ack)
        self.db.execute(
            "UPDATE message_status SET status = ?, acknowledged_at = ?, updated_at = ? "
            "WHERE message_id = ?",
            (str(MessageStatus.ACKNOWLEDGED), time.time(), time.time(), message_id),
        )
        self.repository.audit(
            "message.acknowledged", actor=actor, role=role, subject=message_id, detail=note
        )
        self.events.publish(
            "message.acknowledged", {"message_id": message_id, "kind": kind.name, "note": note}
        )
        return ack

    async def forward(self, message_id: str, *, actor: str = "operator", role: str = "") -> Frame | None:
        """Re-inject a stored message into the mesh with a fresh hop budget."""
        row = self.db.query_one(
            "SELECT frame FROM messages WHERE message_id = ?", (message_id,)
        )
        if row is None:
            return None
        original = Frame.decode(row["frame"])
        if original.ttl == 0:
            # Forwarding a dead frame would be a no-op that looks like success.
            self.repository.audit(
                "message.forward",
                actor=actor,
                role=role,
                subject=message_id,
                outcome="refused",
                detail="ttl exhausted",
            )
            return None
        forwarded = original.with_hop()
        self.outbox.enqueue(forwarded)
        self.outbox.mark_forwarded(original.message_id, TransportKind.MESHCORE_BLE)
        self.repository.audit(
            "message.forward", actor=actor, role=role, subject=message_id
        )
        self.events.publish("message.forwarded", {"message_id": message_id})
        return forwarded

    # ---- inbound ------------------------------------------------------------

    async def _on_message(self, message: ReceivedMessage) -> None:
        frame = message.frame
        message_id = self.repository.record_inbound(
            frame,
            transport=str(message.transport),
            verified=message.verified,
            enrolled=message.enrolled,
            rssi_dbm=message.rssi_dbm,
            snr_db=message.snr_db,
        )

        if frame.message_type is MessageType.EMERGENCY:
            await self._handle_emergency(message, message_id)
        elif frame.message_type is MessageType.ACK:
            self._handle_ack(frame)
        elif frame.message_type is MessageType.IDENTITY:
            self._handle_identity(frame, message)
        elif frame.message_type is MessageType.PRESENCE:
            self._handle_presence(frame)
        elif frame.message_type is MessageType.STATUS:
            self._handle_status(frame)

        view = self.repository.message_view(message_id)
        self.events.publish("message.received", {"message": view})

    async def _handle_emergency(self, message: ReceivedMessage, message_id: str) -> None:
        frame = message.frame
        try:
            report = EmergencyPayload.decode(frame.payload)
        except Exception:
            report = EmergencyPayload(description=frame.payload.decode("utf-8", "replace"))

        incident_id = short_id(report.case_id) if report.case_id else message_id
        location = frame.location
        incident = self.repository.create_incident(
            incident_id,
            category=frame.category,
            priority=frame.priority,
            summary=report.description,
            latitude=location.latitude if location else None,
            longitude=location.longitude if location else None,
            reporter_id=short_id(frame.source_id),
        )
        self.repository.link_message_to_incident(message_id, incident_id)
        self.repository.audit(
            "incident.created" if incident_id == message_id else "incident.updated",
            subject=incident_id,
            detail=f"{frame.priority.name} {frame.category.name}",
        )
        self.events.publish("incident.updated", {"incident": incident.to_dict()})

        if frame.wants_ack:
            # Confirm receipt immediately.  A citizen staring at "sending" while
            # the gateway sits on their P1 is the failure mode this whole
            # platform exists to avoid; a human acknowledgement follows later.
            await self.acknowledge(
                message_id,
                kind=AckKind.RECEIVED,
                note="ontvangen door noodsteunpunt",
                actor="gateway",
            )

    def _handle_ack(self, frame: Frame) -> None:
        try:
            payload = AckPayload.decode(frame.payload)
        except Exception:
            return
        entry = self.outbox.mark_acknowledged(payload.reference_id, payload.note)
        self.events.publish(
            "message.acknowledged",
            {
                "message_id": short_id(payload.reference_id),
                "kind": payload.kind.name,
                "note": payload.note,
                "known": entry is not None,
            },
        )

    def _handle_identity(self, frame: Frame, message: ReceivedMessage) -> None:
        try:
            payload = IdentityPayload.decode(frame.payload)
        except Exception:
            return
        self.repository.record_identity(
            short_id(frame.source_id),
            payload.public_key.hex(),
            payload.display_name,
            payload.role,
            enrolled=self.directory.is_enrolled(frame.source_id),
        )
        self.events.publish(
            "node.identity",
            {"node_id": short_id(frame.source_id), "display_name": payload.display_name},
        )

    def _handle_presence(self, frame: Frame) -> None:
        try:
            payload = PresencePayload.decode(frame.payload)
        except Exception:
            return
        self.repository.update_device_presence(
            short_id(frame.source_id),
            battery_percent=None if payload.battery_percent == 255 else payload.battery_percent,
            capabilities=payload.capabilities,
            display_name=payload.display_name,
        )
        self.events.publish(
            "node.presence",
            {
                "node_id": short_id(frame.source_id),
                "display_name": payload.display_name,
                "battery_percent": payload.battery_percent,
            },
        )

    def _handle_status(self, frame: Frame) -> None:
        try:
            payload = StatusPayload.decode(frame.payload)
        except Exception:
            return
        incident = self.repository.update_incident(
            short_id(payload.case_id), status=payload.status, priority=payload.priority
        )
        if incident is not None:
            self.events.publish("incident.updated", {"incident": incident.to_dict()})

    # ---- status -------------------------------------------------------------

    def network_status(self) -> dict[str, object]:
        meshcore = self.registry.get(TransportKind.MESHCORE_BLE)
        return {
            "node_id": short_id(self.identity.node_id),
            "node_name": self.config.node_name,
            "public_key": self.identity.public_key.hex(),
            "uptime_seconds": round(time.time() - self.started_at, 1),
            "running": self.running,
            "best_reachability": self.registry.best_reachability().name,
            "transports": self.registry.snapshot(),
            "meshcore": meshcore.status() if hasattr(meshcore, "status") else None,
            "outbox": self.outbox.stats(),
            "pipeline": dict(self.pipeline.counters),
            "known_identities": len(self.directory),
            "warnings": self.config.warnings(),
            "airlink": {
                "summary": AIRLINK_STATUS_SUMMARY,
                "capabilities": capability_report(),
            },
            "statistics": self.repository.statistics(),
        }

    def transport_states(self) -> dict[str, str]:
        return {
            str(p.capabilities.kind): str(p.get_status()) for p in self.registry.all_providers()
        }

    def is_online(self) -> bool:
        """Whether any transport can currently carry a frame."""
        return any(
            p.get_status() in (TransportStatus.CONNECTED, TransportStatus.DEGRADED)
            for p in self.registry.all_providers()
        )


def default_data_dir() -> Path:
    return Path.home() / ".remp"
