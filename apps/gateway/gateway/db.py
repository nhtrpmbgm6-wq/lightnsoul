"""SQLite storage for the gateway, with payload encryption at rest.

Encryption at rest, honestly
----------------------------
Requirement 15 asks for encryption at rest.  There are two layers and they
protect against different things, so both are documented rather than one being
presented as if it were the other:

**Application-layer (implemented here).**  Every message payload and every
free-text note is sealed with ChaCha20-Poly1305 under a key derived from the
gateway's key store.  A stolen ``remp.sqlite3`` file yields message metadata -
who talked to whom, when, at what priority - but no message content.  The
associated data binds each ciphertext to its row id, so rows cannot be swapped.

**Full-database (deployment).**  Column encryption cannot hide metadata.  A
deployment that needs that must put the data directory on an encrypted volume
(LUKS on the Raspberry Pi image, documented in
``docs/operations/DEPLOYMENT.md``) or build against SQLCipher.  This is called
out because a system that claims "encrypted at rest" while leaking a full
social graph would be worse than one that is honest about the boundary.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

SCHEMA_VERSION = 1

#: Tables required by the specification (requirement 15).  Kept as one script so
#: the schema is reviewable in one place.
SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS schema_info (
    version INTEGER NOT NULL,
    applied_at REAL NOT NULL
);

-- Devices this gateway has seen, by REMP node id.
CREATE TABLE IF NOT EXISTS devices (
    node_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT '',
    role INTEGER NOT NULL DEFAULT 0,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    battery_percent INTEGER,
    capabilities INTEGER NOT NULL DEFAULT 0,
    last_transport TEXT NOT NULL DEFAULT '',
    last_rssi_dbm INTEGER,
    last_snr_db REAL
);

-- Public keys.  'enrolled' marks a key verified out of band; privilege is
-- granted on that column, never on a bare node id (which is only 48 bits).
CREATE TABLE IF NOT EXISTS identities (
    node_id TEXT PRIMARY KEY,
    public_key TEXT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    role INTEGER NOT NULL DEFAULT 0,
    enrolled INTEGER NOT NULL DEFAULT 0,
    first_seen REAL NOT NULL,
    rotated_from TEXT
);

-- The gateway's own private material lives in the key store, not here.
CREATE TABLE IF NOT EXISTS keys (
    key_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    group_id TEXT,
    epoch INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    retired_at REAL
);

CREATE TABLE IF NOT EXISTS messages (
    message_id TEXT PRIMARY KEY,
    message_type INTEGER NOT NULL,
    source_id TEXT NOT NULL,
    destination_id TEXT NOT NULL,
    priority INTEGER NOT NULL,
    category INTEGER NOT NULL,
    timestamp REAL NOT NULL,
    received_at REAL NOT NULL,
    hop_count INTEGER NOT NULL DEFAULT 0,
    ttl INTEGER NOT NULL DEFAULT 0,
    sequence INTEGER NOT NULL DEFAULT 0,
    latitude REAL,
    longitude REAL,
    accuracy_m REAL,
    payload_sealed BLOB,
    frame BLOB NOT NULL,
    verified INTEGER NOT NULL DEFAULT 0,
    enrolled INTEGER NOT NULL DEFAULT 0,
    transport TEXT NOT NULL DEFAULT '',
    incident_id TEXT REFERENCES incidents(incident_id) ON DELETE SET NULL,
    direction TEXT NOT NULL DEFAULT 'IN'
);
CREATE INDEX IF NOT EXISTS idx_messages_received ON messages(received_at DESC);
CREATE INDEX IF NOT EXISTS idx_messages_priority ON messages(priority, received_at DESC);
CREATE INDEX IF NOT EXISTS idx_messages_incident ON messages(incident_id);

CREATE TABLE IF NOT EXISTS message_status (
    message_id TEXT PRIMARY KEY REFERENCES messages(message_id) ON DELETE CASCADE,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL,
    expires_at REAL,
    last_error TEXT NOT NULL DEFAULT '',
    delivered_via TEXT NOT NULL DEFAULT '',
    acknowledged_at REAL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_status_status ON message_status(status);

CREATE TABLE IF NOT EXISTS contacts (
    node_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT '',
    role INTEGER NOT NULL DEFAULT 0,
    notes_sealed BLOB,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS routes (
    route_id INTEGER PRIMARY KEY AUTOINCREMENT,
    destination_id TEXT NOT NULL,
    transport TEXT NOT NULL,
    hop_count INTEGER NOT NULL DEFAULT 0,
    last_success REAL,
    success_count INTEGER NOT NULL DEFAULT 0,
    failure_count INTEGER NOT NULL DEFAULT 0,
    UNIQUE(destination_id, transport)
);

CREATE TABLE IF NOT EXISTS gateways (
    node_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT '',
    transports TEXT NOT NULL DEFAULT '',
    last_seen REAL NOT NULL,
    battery_percent INTEGER,
    online INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS incidents (
    incident_id TEXT PRIMARY KEY,
    category INTEGER NOT NULL,
    priority INTEGER NOT NULL,
    status TEXT NOT NULL,
    summary_sealed BLOB,
    latitude REAL,
    longitude REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    closed_at REAL,
    reporter_id TEXT NOT NULL DEFAULT '',
    assigned_to TEXT NOT NULL DEFAULT '',
    message_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_incidents_status ON incidents(status, priority);

CREATE TABLE IF NOT EXISTS locations (
    location_id INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id TEXT NOT NULL,
    latitude REAL NOT NULL,
    longitude REAL NOT NULL,
    accuracy_m REAL,
    recorded_at REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'message'
);
CREATE INDEX IF NOT EXISTS idx_locations_node ON locations(node_id, recorded_at DESC);

CREATE TABLE IF NOT EXISTS audit_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    actor TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT 'ok'
);
CREATE INDEX IF NOT EXISTS idx_audit_at ON audit_events(at DESC);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);
"""


class SealedStore:
    """Seals and opens the confidential columns.

    The key is derived from the gateway's key-store secret with HKDF, so it is
    not the same value as the signing identity and rotating one does not force
    rotating the other.
    """

    def __init__(self, root_secret: bytes) -> None:
        if len(root_secret) < 32:
            raise ValueError("database root secret must be at least 32 bytes")
        self._key = HKDF(
            algorithm=SHA256(), length=32, salt=None, info=b"REMP-v1 gateway-db"
        ).derive(root_secret)

    def seal(self, plaintext: str | bytes | None, row_id: str) -> bytes | None:
        """Encrypt a value, binding it to ``row_id`` so rows cannot be swapped."""
        if plaintext is None:
            return None
        data = plaintext.encode("utf-8") if isinstance(plaintext, str) else plaintext
        nonce = os.urandom(12)
        return nonce + ChaCha20Poly1305(self._key).encrypt(
            nonce, data, row_id.encode("utf-8")
        )

    def open(self, sealed: bytes | None, row_id: str) -> bytes | None:
        if sealed is None:
            return None
        if len(sealed) < 12 + 16:
            raise ValueError("sealed value is too short to be valid")
        try:
            return ChaCha20Poly1305(self._key).decrypt(
                sealed[:12], sealed[12:], row_id.encode("utf-8")
            )
        except InvalidTag as exc:
            raise ValueError(
                f"sealed value for row {row_id} failed authentication: wrong key or "
                "the database has been tampered with"
            ) from exc

    def open_text(self, sealed: bytes | None, row_id: str) -> str:
        opened = self.open(sealed, row_id)
        return "" if opened is None else opened.decode("utf-8", errors="replace")


class Database:
    """Thin, explicit wrapper over ``sqlite3``.

    No ORM: the schema is small, the queries are few, and an emergency gateway
    that a volunteer may have to debug at 3am on a Raspberry Pi is better served
    by SQL you can read than by a mapping layer you have to learn.
    """

    def __init__(self, path: Path | str, sealed: SealedStore) -> None:
        self.path = Path(path)
        self.sealed = sealed
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(
            self.path, check_same_thread=False, isolation_level=None
        )
        self._connection.row_factory = sqlite3.Row
        self._connection.executescript(SCHEMA)
        self._record_schema_version()

    def _record_schema_version(self) -> None:
        row = self._connection.execute("SELECT MAX(version) AS v FROM schema_info").fetchone()
        if row is None or row["v"] is None:
            self._connection.execute(
                "INSERT INTO schema_info (version, applied_at) VALUES (?, ?)",
                (SCHEMA_VERSION, time.time()),
            )

    @property
    def connection(self) -> sqlite3.Connection:
        return self._connection

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Run a unit of work atomically.

        Used for anything that touches more than one table, so a power cut
        cannot leave a message stored with no status row - which would make it
        invisible to the outbox and silently undeliverable.
        """
        self._connection.execute("BEGIN")
        try:
            yield self._connection
        except BaseException:
            self._connection.execute("ROLLBACK")
            raise
        else:
            self._connection.execute("COMMIT")

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        return self._connection.execute(sql, params)

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        return list(self._connection.execute(sql, params).fetchall())

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        return self._connection.execute(sql, params).fetchone()

    def close(self) -> None:
        self._connection.close()

    # ---- settings -----------------------------------------------------------

    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self.query_one("SELECT value FROM settings WHERE key = ?", (key,))
        return default if row is None else json.loads(row["value"])

    def set_setting(self, key: str, value: Any) -> None:
        self.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
            "updated_at = excluded.updated_at",
            (key, json.dumps(value), time.time()),
        )

    # ---- retention ----------------------------------------------------------

    def apply_retention(self, message_days: int, audit_days: int, now: float | None = None) -> dict[str, int]:
        """Delete data past its retention window.

        Only terminal messages are deleted: a message still being retried is
        operationally live no matter how old it is, and deleting it would be
        deleting an undelivered call for help.
        """
        current = now if now is not None else time.time()
        message_cutoff = current - message_days * 86400
        audit_cutoff = current - audit_days * 86400
        with self.transaction() as connection:
            deleted_messages = connection.execute(
                "DELETE FROM messages WHERE message_id IN ("
                "  SELECT m.message_id FROM messages m"
                "  JOIN message_status s ON s.message_id = m.message_id"
                "  WHERE m.received_at < ?"
                "    AND s.status IN ('ACKNOWLEDGED','CLOSED','EXPIRED','FAILED','DELIVERED')"
                ")",
                (message_cutoff,),
            ).rowcount
            deleted_locations = connection.execute(
                "DELETE FROM locations WHERE recorded_at < ?", (message_cutoff,)
            ).rowcount
            deleted_audit = connection.execute(
                "DELETE FROM audit_events WHERE at < ?", (audit_cutoff,)
            ).rowcount
        return {
            "messages": max(0, deleted_messages),
            "locations": max(0, deleted_locations),
            "audit_events": max(0, deleted_audit),
        }
