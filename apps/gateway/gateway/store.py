"""Repositories over the gateway database."""

from __future__ import annotations

import dataclasses
import time
from typing import Any

from remp import (
    Category,
    EmergencyPayload,
    Frame,
    MessageStatus,
    MessageType,
    Priority,
    short_id,
)
from routing_engine import MessageStore, OutboxEntry
from transport_core import TransportKind

from .db import Database
from .rbac import Role


class SqliteMessageStore(MessageStore):
    """Durable backing for the store-and-forward outbox.

    The frame is stored whole and re-decoded on load rather than reconstructed
    field by field.  That guarantees a message that survives a reboot is
    byte-identical to the one that was queued - including its signature, which
    would not survive a lossy round trip through columns.
    """

    def __init__(self, database: Database) -> None:
        self.db = database

    def put(self, entry: OutboxEntry) -> None:
        frame = entry.frame
        message_id = short_id(frame.message_id)
        location = frame.location
        with self.db.transaction() as connection:
            connection.execute(
                """
                INSERT INTO messages (
                    message_id, message_type, source_id, destination_id, priority,
                    category, timestamp, received_at, hop_count, ttl, sequence,
                    latitude, longitude, accuracy_m, payload_sealed, frame,
                    verified, enrolled, transport, direction
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(message_id) DO UPDATE SET
                    hop_count = excluded.hop_count,
                    ttl = excluded.ttl,
                    frame = excluded.frame
                """,
                (
                    message_id,
                    int(frame.message_type),
                    short_id(frame.source_id),
                    short_id(frame.destination_id),
                    int(frame.priority),
                    int(frame.category),
                    frame.timestamp,
                    entry.created_at or time.time(),
                    frame.hop_count,
                    frame.ttl,
                    frame.sequence,
                    location.latitude if location else None,
                    location.longitude if location else None,
                    location.accuracy_m if location else None,
                    self.db.sealed.seal(frame.payload, message_id),
                    frame.encode(),
                    0,
                    0,
                    ",".join(str(t) for t in entry.delivered_via),
                    "OUT",
                ),
            )
            connection.execute(
                """
                INSERT INTO message_status (
                    message_id, status, attempts, next_attempt_at, expires_at,
                    last_error, delivered_via, acknowledged_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(message_id) DO UPDATE SET
                    status = excluded.status,
                    attempts = excluded.attempts,
                    next_attempt_at = excluded.next_attempt_at,
                    expires_at = excluded.expires_at,
                    last_error = excluded.last_error,
                    delivered_via = excluded.delivered_via,
                    acknowledged_at = excluded.acknowledged_at,
                    updated_at = excluded.updated_at
                """,
                (
                    message_id,
                    str(entry.status),
                    entry.attempts,
                    entry.next_attempt_at,
                    entry.expires_at,
                    entry.last_error,
                    ",".join(str(t) for t in entry.delivered_via),
                    entry.acknowledged_at,
                    time.time(),
                ),
            )

    def get(self, message_id: bytes) -> OutboxEntry | None:
        row = self.db.query_one(
            "SELECT m.frame, s.* FROM messages m JOIN message_status s "
            "ON s.message_id = m.message_id WHERE m.message_id = ?",
            (short_id(message_id),),
        )
        return None if row is None else _row_to_entry(row)

    def all_entries(self) -> list[OutboxEntry]:
        rows = self.db.query(
            "SELECT m.frame, s.* FROM messages m JOIN message_status s "
            "ON s.message_id = m.message_id WHERE m.direction = 'OUT'"
        )
        return [_row_to_entry(row) for row in rows]

    def pending(self) -> list[OutboxEntry]:
        """Override so the common path is a query, not a full-table scan in Python."""
        rows = self.db.query(
            "SELECT m.frame, s.* FROM messages m JOIN message_status s "
            "ON s.message_id = m.message_id "
            "WHERE m.direction = 'OUT' AND s.status NOT IN "
            "('ACKNOWLEDGED','FAILED','EXPIRED','CLOSED')"
        )
        return [_row_to_entry(row) for row in rows]

    def delete(self, message_id: bytes) -> None:
        self.db.execute("DELETE FROM messages WHERE message_id = ?", (short_id(message_id),))


def _row_to_entry(row: Any) -> OutboxEntry:
    delivered = tuple(
        TransportKind(value) for value in row["delivered_via"].split(",") if value
    )
    return OutboxEntry(
        frame=Frame.decode(row["frame"]),
        status=MessageStatus(row["status"]),
        attempts=row["attempts"],
        created_at=row["updated_at"],
        next_attempt_at=row["next_attempt_at"] or 0.0,
        expires_at=row["expires_at"] or 0.0,
        last_error=row["last_error"],
        delivered_via=delivered,
        acknowledged_at=row["acknowledged_at"],
    )


@dataclasses.dataclass(frozen=True, slots=True)
class IncidentView:
    """An incident as the dashboard and API see it."""

    incident_id: str
    category: str
    priority: str
    status: str
    summary: str
    latitude: float | None
    longitude: float | None
    created_at: float
    updated_at: float
    closed_at: float | None
    reporter_id: str
    assigned_to: str
    message_count: int

    def to_dict(self) -> dict[str, object]:
        return dataclasses.asdict(self)


class GatewayRepository:
    """Everything the API reads and writes that is not the outbox."""

    def __init__(self, database: Database) -> None:
        self.db = database

    # ---- inbound messages ---------------------------------------------------

    def record_inbound(
        self,
        frame: Frame,
        *,
        transport: str,
        verified: bool,
        enrolled: bool,
        rssi_dbm: int | None = None,
        snr_db: float | None = None,
    ) -> str:
        """Persist a received frame.  Returns its hex message id."""
        message_id = short_id(frame.message_id)
        location = frame.location
        now = time.time()
        with self.db.transaction() as connection:
            connection.execute(
                """
                INSERT INTO messages (
                    message_id, message_type, source_id, destination_id, priority,
                    category, timestamp, received_at, hop_count, ttl, sequence,
                    latitude, longitude, accuracy_m, payload_sealed, frame,
                    verified, enrolled, transport, direction
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'IN')
                ON CONFLICT(message_id) DO NOTHING
                """,
                (
                    message_id,
                    int(frame.message_type),
                    short_id(frame.source_id),
                    short_id(frame.destination_id),
                    int(frame.priority),
                    int(frame.category),
                    frame.timestamp,
                    now,
                    frame.hop_count,
                    frame.ttl,
                    frame.sequence,
                    location.latitude if location else None,
                    location.longitude if location else None,
                    location.accuracy_m if location else None,
                    self.db.sealed.seal(frame.payload, message_id),
                    frame.encode(),
                    int(verified),
                    int(enrolled),
                    transport,
                ),
            )
            connection.execute(
                """
                INSERT INTO message_status (message_id, status, updated_at)
                VALUES (?, ?, ?) ON CONFLICT(message_id) DO NOTHING
                """,
                (message_id, str(MessageStatus.DELIVERED), now),
            )
            connection.execute(
                """
                INSERT INTO devices (node_id, first_seen, last_seen, last_transport,
                                     last_rssi_dbm, last_snr_db)
                VALUES (?,?,?,?,?,?)
                ON CONFLICT(node_id) DO UPDATE SET
                    last_seen = excluded.last_seen,
                    last_transport = excluded.last_transport,
                    last_rssi_dbm = excluded.last_rssi_dbm,
                    last_snr_db = excluded.last_snr_db
                """,
                (short_id(frame.source_id), now, now, transport, rssi_dbm, snr_db),
            )
            if location is not None:
                connection.execute(
                    "INSERT INTO locations (node_id, latitude, longitude, accuracy_m,"
                    " recorded_at, source) VALUES (?,?,?,?,?,'message')",
                    (
                        short_id(frame.source_id),
                        location.latitude,
                        location.longitude,
                        location.accuracy_m,
                        now,
                    ),
                )
        return message_id

    def message_payload(self, message_id: str) -> bytes:
        row = self.db.query_one(
            "SELECT payload_sealed FROM messages WHERE message_id = ?", (message_id,)
        )
        if row is None:
            raise KeyError(message_id)
        return self.db.sealed.open(row["payload_sealed"], message_id) or b""

    def message_view(self, message_id: str) -> dict[str, object] | None:
        row = self.db.query_one(
            "SELECT m.*, s.status, s.attempts, s.last_error, s.delivered_via, "
            "s.acknowledged_at FROM messages m LEFT JOIN message_status s "
            "ON s.message_id = m.message_id WHERE m.message_id = ?",
            (message_id,),
        )
        return None if row is None else self._render_message(row)

    def list_messages(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
        priority: Priority | None = None,
        category: Category | None = None,
        status: str | None = None,
        incident_id: str | None = None,
        direction: str | None = None,
    ) -> list[dict[str, object]]:
        clauses, params = [], []
        if direction is not None:
            clauses.append("m.direction = ?")
            params.append(direction)
        if priority is not None:
            clauses.append("m.priority = ?")
            params.append(int(priority))
        if category is not None:
            clauses.append("m.category = ?")
            params.append(int(category))
        if status is not None:
            clauses.append("s.status = ?")
            params.append(status)
        if incident_id is not None:
            clauses.append("m.incident_id = ?")
            params.append(incident_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.db.query(
            "SELECT m.*, s.status, s.attempts, s.last_error, s.delivered_via, "
            f"s.acknowledged_at FROM messages m LEFT JOIN message_status s "
            f"ON s.message_id = m.message_id {where} "
            "ORDER BY m.priority ASC, m.received_at DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        )
        return [self._render_message(row) for row in rows]

    def _render_message(self, row: Any) -> dict[str, object]:
        message_id = row["message_id"]
        payload = self.db.sealed.open(row["payload_sealed"], message_id) or b""
        return {
            "message_id": message_id,
            "message_type": MessageType(row["message_type"]).name,
            "source_id": row["source_id"],
            "destination_id": row["destination_id"],
            "priority": Priority(row["priority"]).name,
            "category": Category(row["category"]).name,
            "timestamp": row["timestamp"],
            "received_at": row["received_at"],
            "hop_count": row["hop_count"],
            "ttl": row["ttl"],
            "latitude": row["latitude"],
            "longitude": row["longitude"],
            "accuracy_m": row["accuracy_m"],
            "text": _render_payload_text(MessageType(row["message_type"]), payload),
            "verified": bool(row["verified"]),
            "enrolled": bool(row["enrolled"]),
            "transport": row["transport"],
            "direction": row["direction"],
            "incident_id": row["incident_id"],
            "status": row["status"] if "status" in row.keys() else None,
            "attempts": row["attempts"] if "attempts" in row.keys() else 0,
            "last_error": row["last_error"] if "last_error" in row.keys() else "",
            "delivered_via": (row["delivered_via"] or "").split(",")
            if "delivered_via" in row.keys() and row["delivered_via"]
            else [],
        }

    # ---- incidents ----------------------------------------------------------

    def create_incident(
        self,
        incident_id: str,
        *,
        category: Category,
        priority: Priority,
        summary: str,
        latitude: float | None,
        longitude: float | None,
        reporter_id: str,
    ) -> IncidentView:
        now = time.time()
        self.db.execute(
            """
            INSERT INTO incidents (incident_id, category, priority, status,
                summary_sealed, latitude, longitude, created_at, updated_at,
                reporter_id, message_count)
            VALUES (?,?,?,'RECEIVED',?,?,?,?,?,?,1)
            ON CONFLICT(incident_id) DO UPDATE SET
                updated_at = excluded.updated_at,
                message_count = incidents.message_count + 1
            """,
            (
                incident_id,
                int(category),
                int(priority),
                self.db.sealed.seal(summary, incident_id),
                latitude,
                longitude,
                now,
                now,
                reporter_id,
            ),
        )
        view = self.get_incident(incident_id)
        assert view is not None
        return view

    def link_message_to_incident(self, message_id: str, incident_id: str) -> None:
        self.db.execute(
            "UPDATE messages SET incident_id = ? WHERE message_id = ?",
            (incident_id, message_id),
        )

    def get_incident(self, incident_id: str) -> IncidentView | None:
        row = self.db.query_one(
            "SELECT * FROM incidents WHERE incident_id = ?", (incident_id,)
        )
        return None if row is None else self._render_incident(row)

    def list_incidents(
        self, *, status: str | None = None, limit: int = 100
    ) -> list[IncidentView]:
        if status:
            rows = self.db.query(
                "SELECT * FROM incidents WHERE status = ? "
                "ORDER BY priority ASC, updated_at DESC LIMIT ?",
                (status, limit),
            )
        else:
            rows = self.db.query(
                "SELECT * FROM incidents ORDER BY priority ASC, updated_at DESC LIMIT ?",
                (limit,),
            )
        return [self._render_incident(row) for row in rows]

    def update_incident(
        self,
        incident_id: str,
        *,
        status: str | None = None,
        priority: Priority | None = None,
        assigned_to: str | None = None,
    ) -> IncidentView | None:
        assignments, params = [], []
        if status is not None:
            assignments.append("status = ?")
            params.append(status)
            if status in {"RESOLVED", "CLOSED"}:
                assignments.append("closed_at = ?")
                params.append(time.time())
        if priority is not None:
            assignments.append("priority = ?")
            params.append(int(priority))
        if assigned_to is not None:
            assignments.append("assigned_to = ?")
            params.append(assigned_to)
        if not assignments:
            return self.get_incident(incident_id)
        assignments.append("updated_at = ?")
        params.append(time.time())
        self.db.execute(
            f"UPDATE incidents SET {', '.join(assignments)} WHERE incident_id = ?",
            (*params, incident_id),
        )
        return self.get_incident(incident_id)

    def _render_incident(self, row: Any) -> IncidentView:
        return IncidentView(
            incident_id=row["incident_id"],
            category=Category(row["category"]).name,
            priority=Priority(row["priority"]).name,
            status=row["status"],
            summary=self.db.sealed.open_text(row["summary_sealed"], row["incident_id"]),
            latitude=row["latitude"],
            longitude=row["longitude"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            closed_at=row["closed_at"],
            reporter_id=row["reporter_id"],
            assigned_to=row["assigned_to"],
            message_count=row["message_count"],
        )

    # ---- identities and devices --------------------------------------------

    def record_identity(
        self, node_id: str, public_key: str, display_name: str, role: int, enrolled: bool
    ) -> None:
        self.db.execute(
            """
            INSERT INTO identities (node_id, public_key, display_name, role, enrolled, first_seen)
            VALUES (?,?,?,?,?,?)
            ON CONFLICT(node_id) DO UPDATE SET
                display_name = excluded.display_name,
                role = excluded.role,
                enrolled = MAX(identities.enrolled, excluded.enrolled)
            """,
            (node_id, public_key, display_name, role, int(enrolled), time.time()),
        )

    def list_nodes(self, limit: int = 200) -> list[dict[str, object]]:
        rows = self.db.query(
            """
            SELECT d.*, i.display_name AS identity_name, i.role, i.enrolled
            FROM devices d LEFT JOIN identities i ON i.node_id = d.node_id
            ORDER BY d.last_seen DESC LIMIT ?
            """,
            (limit,),
        )
        return [
            {
                "node_id": row["node_id"],
                "display_name": row["identity_name"] or row["display_name"],
                "role": Role.from_wire(row["role"] or 0),
                "enrolled": bool(row["enrolled"] or 0),
                "first_seen": row["first_seen"],
                "last_seen": row["last_seen"],
                "battery_percent": row["battery_percent"],
                "last_transport": row["last_transport"],
                "rssi_dbm": row["last_rssi_dbm"],
                "snr_db": row["last_snr_db"],
                "online": (time.time() - row["last_seen"]) < 900,
            }
            for row in rows
        ]

    def update_device_presence(
        self, node_id: str, *, battery_percent: int | None, capabilities: int, display_name: str
    ) -> None:
        now = time.time()
        self.db.execute(
            """
            INSERT INTO devices (node_id, display_name, first_seen, last_seen,
                                 battery_percent, capabilities)
            VALUES (?,?,?,?,?,?)
            ON CONFLICT(node_id) DO UPDATE SET
                display_name = CASE WHEN excluded.display_name != ''
                                    THEN excluded.display_name
                                    ELSE devices.display_name END,
                last_seen = excluded.last_seen,
                battery_percent = excluded.battery_percent,
                capabilities = excluded.capabilities
            """,
            (node_id, display_name, now, now, battery_percent, capabilities),
        )

    # ---- audit --------------------------------------------------------------

    def audit(
        self,
        action: str,
        *,
        actor: str = "system",
        role: str = "",
        subject: str = "",
        detail: str = "",
        outcome: str = "ok",
    ) -> None:
        self.db.execute(
            "INSERT INTO audit_events (at, actor, role, action, subject, detail, outcome)"
            " VALUES (?,?,?,?,?,?,?)",
            (time.time(), actor, role, action, subject, detail, outcome),
        )

    def list_audit(self, limit: int = 200) -> list[dict[str, object]]:
        return [
            dict(row)
            for row in self.db.query(
                "SELECT * FROM audit_events ORDER BY at DESC LIMIT ?", (limit,)
            )
        ]

    # ---- statistics ---------------------------------------------------------

    def statistics(self) -> dict[str, object]:
        counts = {
            row["status"]: row["n"]
            for row in self.db.query(
                "SELECT status, COUNT(*) AS n FROM message_status GROUP BY status"
            )
        }
        by_priority = {
            Priority(row["priority"]).name: row["n"]
            for row in self.db.query(
                "SELECT priority, COUNT(*) AS n FROM messages GROUP BY priority"
            )
        }
        open_incidents = self.db.query_one(
            "SELECT COUNT(*) AS n FROM incidents WHERE status NOT IN ('CLOSED','RESOLVED')"
        )
        return {
            "messages_total": (
                self.db.query_one("SELECT COUNT(*) AS n FROM messages") or {"n": 0}
            )["n"],
            "messages_by_status": counts,
            "messages_by_priority": by_priority,
            "incidents_open": open_incidents["n"] if open_incidents else 0,
            "nodes_known": (
                self.db.query_one("SELECT COUNT(*) AS n FROM devices") or {"n": 0}
            )["n"],
        }


def _render_payload_text(message_type: MessageType, payload: bytes) -> str:
    """Best-effort human-readable rendering of a payload for the dashboard."""
    if message_type is MessageType.EMERGENCY:
        try:
            report = EmergencyPayload.decode(payload)
        except Exception:
            return payload.decode("utf-8", errors="replace")
        parts = [report.description]
        if report.people_affected:
            parts.append(f"({report.people_affected} personen)")
        return " ".join(part for part in parts if part)
    if message_type in (MessageType.TEXT, MessageType.BULLETIN):
        return payload.decode("utf-8", errors="replace")
    return payload.hex()
