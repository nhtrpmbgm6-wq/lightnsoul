"""Identifier derivation for REMP.

Two identifiers matter:

``node_id``
    6 bytes, ``SHA-256(ed25519_public_key)[:6]``.  Deterministic from the key,
    so any node that has seen an IDENTITY frame can verify that a source_id
    really belongs to the key that signed the frame.  6 bytes deliberately
    matches MeshCore's contact public-key prefix.

``message_id``
    8 bytes, ``SHA-256(source_id || sequence || timestamp)[:8]``.  Deterministic
    so that a node retrying the *same* message after a reboot produces the same
    id and downstream dedup still works, yet unique across sources because the
    source_id is mixed in.
"""

from __future__ import annotations

import hashlib
import struct

from .constants import MESSAGE_ID_SIZE, NODE_ID_SIZE, REMP_EPOCH
from .errors import EncodeError


def derive_node_id(public_key: bytes) -> bytes:
    """Return the 6-byte node id for an Ed25519 public key."""
    if len(public_key) != 32:
        raise EncodeError(f"ed25519 public key must be 32 bytes, got {len(public_key)}")
    return hashlib.sha256(public_key).digest()[:NODE_ID_SIZE]


def node_id_matches(node_id: bytes, public_key: bytes) -> bool:
    """Constant-time-ish check that ``node_id`` was derived from ``public_key``."""
    try:
        return derive_node_id(public_key) == node_id
    except EncodeError:
        return False


def derive_message_id(source_id: bytes, sequence: int, timestamp: int) -> bytes:
    """Return the deterministic 8-byte message id for a (source, seq, time) triple."""
    if len(source_id) != NODE_ID_SIZE:
        raise EncodeError(f"source_id must be {NODE_ID_SIZE} bytes, got {len(source_id)}")
    if not 0 <= sequence <= 0xFFFFFFFF:
        raise EncodeError(f"sequence out of range: {sequence}")
    epoch_offset = timestamp - REMP_EPOCH
    if not 0 <= epoch_offset <= 0xFFFFFFFF:
        raise EncodeError(f"timestamp outside representable range: {timestamp}")
    material = source_id + struct.pack("<II", sequence, epoch_offset)
    return hashlib.sha256(material).digest()[:MESSAGE_ID_SIZE]


#: The window a REMP timestamp can represent: the epoch plus a uint32 of
#: seconds, i.e. 2020-01-01 to roughly 2156.
MIN_TIMESTAMP = REMP_EPOCH
MAX_TIMESTAMP = REMP_EPOCH + 0xFFFFFFFF


def clamp_timestamp(value: int) -> int:
    """Force ``value`` into the range the wire format can represent.

    A handset whose real-time clock is dead reports 1970, or 2106, or whatever
    its uninitialised register holds.  The codec cannot encode that, and
    refusing to encode it means the device cannot call for help at all - which
    is the one outcome this platform exists to prevent.  So the timestamp is
    clamped and the message goes out.

    This is safe precisely because nothing load-bearing depends on a sender's
    clock:

    * deduplication keys on ``message_id``, not time;
    * replay protection uses the per-source ``sequence`` counter, not time;
    * message expiry is measured by each node against *its own* clock, from
      the moment it first saw the frame.

    A receiver that cares can spot a clamped timestamp - it will sit exactly on
    a boundary, or wildly disagree with its own clock - and present the message
    with its arrival time instead of its claimed one.
    """
    return max(MIN_TIMESTAMP, min(MAX_TIMESTAMP, value))


def timestamp_is_plausible(value: int, now: int, tolerance_seconds: int = 86400) -> bool:
    """Whether a claimed timestamp is close enough to ours to display as-is."""
    return abs(value - now) <= tolerance_seconds


def short_id(value: bytes) -> str:
    """Human-facing short form used in logs and on the dashboard."""
    return value.hex().upper()
