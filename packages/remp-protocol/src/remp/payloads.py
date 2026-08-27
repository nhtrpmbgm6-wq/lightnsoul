"""Structured payload codecs for the non-free-text message types.

Every codec is byte-frugal because the whole frame competes for the 163-byte
MeshCore datagram.  Text fields are UTF-8 and always occupy the tail of the
payload so they need no length prefix.
"""

from __future__ import annotations

import dataclasses
import struct

from .constants import MESSAGE_ID_SIZE, NODE_ID_SIZE, AckKind, Category, Priority
from .errors import DecodeError, EncodeError


def _decode_tail_text(data: bytes) -> str:
    """Decode the trailing UTF-8 text of a payload, tolerating a truncated tail.

    A frame may be clipped by a transport that silently truncates; showing the
    operator the readable prefix beats discarding an emergency report.
    """
    return data.decode("utf-8", errors="replace").rstrip("\x00")


@dataclasses.dataclass(frozen=True, slots=True)
class AckPayload:
    """Payload of a :attr:`~remp.constants.MessageType.ACK` frame."""

    kind: AckKind
    reference_id: bytes
    """The ``message_id`` being acknowledged."""
    note: str = ""

    def encode(self) -> bytes:
        if len(self.reference_id) != MESSAGE_ID_SIZE:
            raise EncodeError(f"reference_id must be {MESSAGE_ID_SIZE} bytes")
        return bytes([int(self.kind)]) + self.reference_id + self.note.encode("utf-8")

    @classmethod
    def decode(cls, data: bytes) -> AckPayload:
        if len(data) < 1 + MESSAGE_ID_SIZE:
            raise DecodeError("ACK payload too short")
        try:
            kind = AckKind(data[0])
        except ValueError as exc:
            raise DecodeError(f"unknown ack kind {data[0]}") from exc
        return cls(
            kind=kind,
            reference_id=data[1 : 1 + MESSAGE_ID_SIZE],
            note=_decode_tail_text(data[1 + MESSAGE_ID_SIZE :]),
        )


@dataclasses.dataclass(frozen=True, slots=True)
class EmergencyPayload:
    """Payload of an EMERGENCY frame.

    ``case_id`` is empty for a citizen's first report; a support post fills it
    in when it merges the report into an existing case, and echoes it back so
    the citizen's handset can follow the case without ever learning who else is
    on it.
    """

    description: str
    people_affected: int = 0
    """0 means "not stated"; 255 means "many / unknown but large"."""
    case_id: bytes = b""
    """Empty or 8 bytes."""

    def encode(self) -> bytes:
        if not 0 <= self.people_affected <= 255:
            raise EncodeError(f"people_affected out of range: {self.people_affected}")
        if self.case_id and len(self.case_id) != MESSAGE_ID_SIZE:
            raise EncodeError("case_id must be empty or 8 bytes")
        header = bytes([self.people_affected, 1 if self.case_id else 0])
        return header + self.case_id + self.description.encode("utf-8")

    @classmethod
    def decode(cls, data: bytes) -> EmergencyPayload:
        if len(data) < 2:
            raise DecodeError("EMERGENCY payload too short")
        people, has_case = data[0], data[1]
        offset = 2
        case_id = b""
        if has_case:
            if len(data) < offset + MESSAGE_ID_SIZE:
                raise DecodeError("EMERGENCY payload claims a case_id but is truncated")
            case_id = data[offset : offset + MESSAGE_ID_SIZE]
            offset += MESSAGE_ID_SIZE
        return cls(
            description=_decode_tail_text(data[offset:]),
            people_affected=people,
            case_id=case_id,
        )


@dataclasses.dataclass(frozen=True, slots=True)
class StatusPayload:
    """Payload of a STATUS frame: an operator-driven change on a case."""

    case_id: bytes
    status: str
    """One of :class:`~remp.constants.MessageStatus`, or a triage state."""
    priority: Priority | None = None
    category: Category | None = None
    note: str = ""

    _STATUS_CODES = (
        "RECEIVED",
        "TRIAGED",
        "DISPATCHED",
        "IN_PROGRESS",
        "RESOLVED",
        "CLOSED",
        "REJECTED",
        "MERGED",
    )

    def encode(self) -> bytes:
        if len(self.case_id) != MESSAGE_ID_SIZE:
            raise EncodeError(f"case_id must be {MESSAGE_ID_SIZE} bytes")
        try:
            status_code = self._STATUS_CODES.index(self.status)
        except ValueError as exc:
            raise EncodeError(f"unknown status {self.status!r}") from exc
        prio = 0xFF if self.priority is None else int(self.priority)
        cat = 0xFF if self.category is None else int(self.category)
        return (
            self.case_id + bytes([status_code, prio, cat]) + self.note.encode("utf-8")
        )

    @classmethod
    def decode(cls, data: bytes) -> StatusPayload:
        if len(data) < MESSAGE_ID_SIZE + 3:
            raise DecodeError("STATUS payload too short")
        case_id = data[:MESSAGE_ID_SIZE]
        status_code, prio, cat = data[MESSAGE_ID_SIZE : MESSAGE_ID_SIZE + 3]
        if status_code >= len(cls._STATUS_CODES):
            raise DecodeError(f"unknown status code {status_code}")
        return cls(
            case_id=case_id,
            status=cls._STATUS_CODES[status_code],
            priority=None if prio == 0xFF else Priority(prio),
            category=None if cat == 0xFF else Category(cat),
            note=_decode_tail_text(data[MESSAGE_ID_SIZE + 3 :]),
        )


class NodeCapability:
    """Bit flags advertised in a PRESENCE frame."""

    RELAY = 1 << 0
    MESHCORE_BRIDGE = 1 << 1
    IP_UPLINK = 1 << 2
    GATEWAY = 1 << 3
    SUPPORT_POST = 1 << 4
    DARES = 1 << 5
    SATELLITE = 1 << 6
    POWERED = 1 << 7
    """Mains or generator powered - safe to route bulk traffic through."""


@dataclasses.dataclass(frozen=True, slots=True)
class PresencePayload:
    """Payload of a PRESENCE beacon."""

    battery_percent: int
    capabilities: int
    role: int
    display_name: str = ""

    def encode(self) -> bytes:
        if not 0 <= self.battery_percent <= 100 and self.battery_percent != 255:
            raise EncodeError(f"battery_percent out of range: {self.battery_percent}")
        return (
            struct.pack("<BHB", self.battery_percent, self.capabilities, self.role)
            + self.display_name.encode("utf-8")
        )

    @classmethod
    def decode(cls, data: bytes) -> PresencePayload:
        if len(data) < 4:
            raise DecodeError("PRESENCE payload too short")
        battery, caps, role = struct.unpack_from("<BHB", data, 0)
        return cls(
            battery_percent=battery,
            capabilities=caps,
            role=role,
            display_name=_decode_tail_text(data[4:]),
        )


@dataclasses.dataclass(frozen=True, slots=True)
class IdentityPayload:
    """Payload of an IDENTITY frame: publishes a node's Ed25519 public key."""

    public_key: bytes
    role: int
    display_name: str = ""

    def encode(self) -> bytes:
        if len(self.public_key) != 32:
            raise EncodeError("public_key must be 32 bytes")
        return self.public_key + bytes([self.role]) + self.display_name.encode("utf-8")

    @classmethod
    def decode(cls, data: bytes) -> IdentityPayload:
        if len(data) < 33:
            raise DecodeError("IDENTITY payload too short")
        return cls(
            public_key=data[:32],
            role=data[32],
            display_name=_decode_tail_text(data[33:]),
        )


@dataclasses.dataclass(frozen=True, slots=True)
class SyncRequestPayload:
    """Ask a peer to replay anything it holds that we have not seen.

    ``since`` is a REMP-epoch second; ``known_ids`` is a short list of message
    ids we already hold so the peer can skip them.  Kept small on purpose - the
    peer replays the rest and normal deduplication absorbs the overlap.
    """

    since: int
    known_ids: tuple[bytes, ...] = ()

    def encode(self) -> bytes:
        if len(self.known_ids) > 15:
            raise EncodeError("at most 15 known_ids fit in a sync request")
        out = struct.pack("<IB", self.since, len(self.known_ids))
        for mid in self.known_ids:
            if len(mid) != MESSAGE_ID_SIZE:
                raise EncodeError("known id must be 8 bytes")
            out += mid
        return out

    @classmethod
    def decode(cls, data: bytes) -> SyncRequestPayload:
        if len(data) < 5:
            raise DecodeError("SYNC_REQUEST payload too short")
        since, count = struct.unpack_from("<IB", data, 0)
        if len(data) < 5 + count * MESSAGE_ID_SIZE:
            raise DecodeError("SYNC_REQUEST truncated known-id list")
        ids = tuple(
            data[5 + i * MESSAGE_ID_SIZE : 5 + (i + 1) * MESSAGE_ID_SIZE] for i in range(count)
        )
        return cls(since=since, known_ids=ids)


__all__ = [
    "AckPayload",
    "EmergencyPayload",
    "IdentityPayload",
    "NodeCapability",
    "PresencePayload",
    "StatusPayload",
    "SyncRequestPayload",
]

assert NODE_ID_SIZE == 6  # payload layouts above assume this
