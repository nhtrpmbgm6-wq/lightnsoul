"""REMP - Resilient Emergency Messaging Protocol, version 1.

A compact, signed, transport-agnostic message format for emergency
communication over degraded or absent infrastructure.  See
``docs/protocol/REMP-v1.md`` for the normative specification.
"""

from __future__ import annotations

from .constants import (
    BROADCAST_ID,
    DEFAULT_TTL,
    MAX_FRAME_SIZE,
    MAX_PAYLOAD_SIZE,
    MESHCORE_DATA_TYPE_REMP,
    MESHCORE_GRP_DATA_MTU,
    MESSAGE_ID_SIZE,
    NODE_ID_SIZE,
    PROTOCOL_VERSION,
    REMP_EPOCH,
    SIGNATURE_SIZE,
    TERMINAL_STATUSES,
    AckKind,
    Category,
    Flags,
    MessageStatus,
    MessageType,
    Priority,
)
from .errors import (
    ChecksumError,
    DecodeError,
    EncodeError,
    FrameTooLargeError,
    RempError,
    UnsupportedVersionError,
)
from .frame import Frame, Location, decode_accuracy, encode_accuracy
from .ids import (
    MAX_TIMESTAMP,
    MIN_TIMESTAMP,
    clamp_timestamp,
    derive_message_id,
    derive_node_id,
    node_id_matches,
    short_id,
    timestamp_is_plausible,
)
from .payloads import (
    AckPayload,
    EmergencyPayload,
    IdentityPayload,
    NodeCapability,
    PresencePayload,
    StatusPayload,
    SyncRequestPayload,
)

__version__ = "1.0.0"

__all__ = [
    "AckKind",
    "AckPayload",
    "BROADCAST_ID",
    "Category",
    "ChecksumError",
    "DEFAULT_TTL",
    "DecodeError",
    "EmergencyPayload",
    "EncodeError",
    "Flags",
    "Frame",
    "FrameTooLargeError",
    "IdentityPayload",
    "Location",
    "MAX_TIMESTAMP",
    "MIN_TIMESTAMP",
    "MAX_FRAME_SIZE",
    "MAX_PAYLOAD_SIZE",
    "MESHCORE_DATA_TYPE_REMP",
    "MESHCORE_GRP_DATA_MTU",
    "MESSAGE_ID_SIZE",
    "MessageStatus",
    "MessageType",
    "NODE_ID_SIZE",
    "NodeCapability",
    "PROTOCOL_VERSION",
    "PresencePayload",
    "Priority",
    "REMP_EPOCH",
    "RempError",
    "SIGNATURE_SIZE",
    "StatusPayload",
    "SyncRequestPayload",
    "TERMINAL_STATUSES",
    "UnsupportedVersionError",
    "__version__",
    "clamp_timestamp",
    "decode_accuracy",
    "derive_message_id",
    "derive_node_id",
    "encode_accuracy",
    "node_id_matches",
    "short_id",
    "timestamp_is_plausible",
]
