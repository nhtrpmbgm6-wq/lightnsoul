"""Wire-level constants and enumerations for REMP v1.

The canonical human-readable specification lives in ``docs/protocol/REMP-v1.md``.
This module is the single source of truth for the *numbers*; the Dart port in
``apps/mobile/packages/remp/`` mirrors it and both are pinned to the shared
golden vectors in ``docs/protocol/vectors/remp-v1-vectors.json``.
"""

from __future__ import annotations

import enum

#: Protocol version encoded in the high nibble of byte 0.  Bumping this is a
#: breaking change; decoders reject versions they do not know rather than
#: guessing, because a mis-parsed emergency call is worse than a dropped one.
PROTOCOL_VERSION = 1

#: REMP timestamps are seconds since 2020-01-01T00:00:00Z rather than the Unix
#: epoch.  This buys ~50 extra years of headroom inside a uint32 and keeps the
#: field at 4 bytes, which matters on a 163-byte LoRa datagram.
REMP_EPOCH = 1577836800

#: Node identifiers are the first 6 bytes of SHA-256 over the Ed25519 public
#: key.  6 bytes matches the MeshCore contact public-key prefix length, so a
#: REMP identity maps 1:1 onto a MeshCore contact without a translation table.
NODE_ID_SIZE = 6

#: Globally unique message identifier, used for deduplication across every
#: transport.  8 bytes derived from (source_id, sequence, timestamp) - see
#: :func:`remp.ids.derive_message_id`.
MESSAGE_ID_SIZE = 8

#: Ed25519 detached signature length.
SIGNATURE_SIZE = 64

#: Largest frame this implementation will encode or accept.  Frames larger than
#: a transport's MTU are fragmented by ``transport_core.fragmentation``; this
#: cap bounds reassembly buffers on memory-constrained handsets.
MAX_FRAME_SIZE = 1024

#: Largest application payload.  MAX_FRAME_SIZE minus the worst-case header
#: (fixed 32 + location 9 + signature 64 + crc 2 + payload length prefix 2).
MAX_PAYLOAD_SIZE = MAX_FRAME_SIZE - 32 - 9 - SIGNATURE_SIZE - 2 - 2

#: MeshCore ``PAYLOAD_TYPE_GRP_DATA`` datagram payload limit, from
#: MeshCore/docs/companion_protocol.md (MAX_CHANNEL_DATA_LENGTH = 163).
#: A REMP frame that exceeds this must be fragmented before it can ride LoRa.
MESHCORE_GRP_DATA_MTU = 163

#: 16-bit MeshCore application identifier carried in CMD_SEND_CHANNEL_DATA.
#: 0xFF00-0xFFFE is the "testing/development" range that MeshCore explicitly
#: allows without registration (docs/number_allocations.md).  Before any public
#: deployment this MUST be replaced with a registered value in 0x0100-0xFEFF.
MESHCORE_DATA_TYPE_REMP = 0xFF10

#: Broadcast destination: a node id of all zeroes.
BROADCAST_ID = b"\x00" * NODE_ID_SIZE

#: Default time-to-live in hops for a newly created frame.
DEFAULT_TTL = 7

#: Maximum representable ttl / hop_count (both are 4-bit fields).
MAX_TTL = 15
MAX_HOP_COUNT = 15


class MessageType(enum.IntEnum):
    """Low nibble of byte 0.  Determines how ``payload`` is interpreted."""

    #: Free-text or structured emergency report from a citizen.
    EMERGENCY = 0x0
    #: Plain person-to-person or person-to-post text message.
    TEXT = 0x1
    #: Delivery/processing acknowledgement.  Payload is an :class:`AckPayload`.
    ACK = 0x2
    #: Status change on an existing case (triaged, dispatched, closed, ...).
    STATUS = 0x3
    #: Broadcast situational information from an authority to the public.
    BULLETIN = 0x4
    #: Node presence beacon carrying capabilities and battery.
    PRESENCE = 0x5
    #: Public-key distribution / identity announcement.
    IDENTITY = 0x6
    #: Request for the peer to resend messages it holds for us.
    SYNC_REQUEST = 0x7
    #: Reserved for future use; decoders must reject unknown types.
    RESERVED_F = 0xF


class Priority(enum.IntEnum):
    """Two-bit priority.  Lower numeric value == more urgent."""

    P1 = 0  #: Life-threatening.  Pre-empts everything, sent on every transport.
    P2 = 1  #: Urgent.  Sent on the best two transports.
    P3 = 2  #: Operationally important.
    P4 = 3  #: Informational.  May be deferred or dropped under congestion.


class Category(enum.IntEnum):
    """Four-bit incident category."""

    MEDICAL = 0
    FIRE = 1
    SECURITY = 2
    ENERGY = 3
    WATER = 4
    FOOD = 5
    SHELTER = 6
    INFRASTRUCTURE = 7
    COMMUNICATION = 8
    TRANSPORT = 9
    OTHER = 10


class Flags(enum.IntFlag):
    """Byte 1 of the frame header."""

    NONE = 0
    #: A 64-byte Ed25519 signature is present before the CRC.
    SIGNED = 1 << 0
    #: A 9-byte location block is present after the fixed header.
    HAS_LOCATION = 1 << 1
    #: Sender wants an ACK frame back.
    REQUEST_ACK = 1 << 2
    #: Payload is ciphertext (group key or peer key); see ``docs/security``.
    ENCRYPTED = 1 << 3
    #: Intermediate nodes may relay this frame.  Cleared for link-local frames.
    RELAY_OK = 1 << 4
    #: This frame was relayed at least once (set by the first forwarder).
    RELAYED = 1 << 5
    #: Payload is a fragment reassembled by the transport layer.  Informational.
    FRAGMENTED = 1 << 6
    #: Reserved; encoders must leave clear, decoders must ignore.
    RESERVED_7 = 1 << 7


class MessageStatus(enum.StrEnum):
    """Lifecycle states tracked by the store-and-forward outbox.

    These are *local* states, not wire values; they are exchanged as strings
    over the gateway REST/WebSocket API and stored in the ``message_status``
    table.
    """

    DRAFT = "DRAFT"
    QUEUED = "QUEUED"
    SENDING = "SENDING"
    SENT = "SENT"
    DELIVERED = "DELIVERED"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    FORWARDED = "FORWARDED"
    FAILED = "FAILED"
    EXPIRED = "EXPIRED"
    CLOSED = "CLOSED"


#: States from which no further transition happens.
TERMINAL_STATUSES = frozenset(
    {MessageStatus.ACKNOWLEDGED, MessageStatus.FAILED, MessageStatus.EXPIRED, MessageStatus.CLOSED}
)


class AckKind(enum.IntEnum):
    """First byte of an ACK payload."""

    RECEIVED = 0  #: A node has the frame in its store.
    DELIVERED = 1  #: The frame reached its destination node.
    ACKNOWLEDGED = 2  #: A human/operator has acted on it.
    REJECTED = 3  #: Rejected (bad signature, unauthorised, duplicate case).
