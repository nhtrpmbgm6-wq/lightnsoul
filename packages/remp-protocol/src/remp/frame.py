"""The REMP frame: an immutable value object plus its binary codec.

Wire layout (REMP v1, all multi-byte integers little-endian)::

    offset size field
    ------ ---- -----------------------------------------------------------
    0      1    version (high nibble) | message_type (low nibble)
    1      1    flags                       (see Flags)
    2      8    message_id
    10     6    source_id
    16     6    destination_id              (all zero = broadcast)
    22     4    timestamp                   (seconds since REMP_EPOCH)
    26     1    priority (bits 7..6) | category (bits 5..2) | reserved (1..0)
    27     1    hop_count (bits 7..4) | ttl (bits 3..0)
    28     4    sequence                    (per-source monotonic counter)
    --- fixed header ends at 32 ---
    32     9    location block              (only if Flags.HAS_LOCATION)
                  +0 4  latitude   int32, degrees * 1e5
                  +4 4  longitude  int32, degrees * 1e5
                  +8 1  accuracy code (see encode_accuracy)
    ...    2    payload_length              uint16
    ...    n    payload
    ...   64    signature                   (only if Flags.SIGNED)
    ...    2    crc16 over everything before it

The signature covers every byte from offset 0 up to and including the payload,
i.e. the whole frame except the signature and the CRC.  ``hop_count`` and the
``RELAYED`` flag are mutated by forwarders, so they are *excluded* from the
signed image - see :meth:`Frame.signing_image`.
"""

from __future__ import annotations

import dataclasses
import math
import struct
from typing import Final

from .constants import (
    BROADCAST_ID,
    DEFAULT_TTL,
    MAX_FRAME_SIZE,
    MAX_HOP_COUNT,
    MAX_PAYLOAD_SIZE,
    MAX_TTL,
    MESSAGE_ID_SIZE,
    NODE_ID_SIZE,
    PROTOCOL_VERSION,
    REMP_EPOCH,
    SIGNATURE_SIZE,
    Category,
    Flags,
    MessageType,
    Priority,
)
from .crc import crc16
from .errors import (
    ChecksumError,
    DecodeError,
    EncodeError,
    FrameTooLargeError,
    UnsupportedVersionError,
)

FIXED_HEADER_SIZE: Final = 32
LOCATION_BLOCK_SIZE: Final = 9
CRC_SIZE: Final = 2

#: Coordinates are stored as degrees * 1e5 in an int32.  That is ~1.1 m of
#: resolution at the equator, which is far finer than a phone's civilian GPS fix
#: and two bytes cheaper per coordinate than the 1e-7 encoding GeoJSON implies.
COORD_SCALE: Final = 100_000

_HEADER = struct.Struct("<BB8s6s6sIBBI")
assert _HEADER.size == FIXED_HEADER_SIZE
_LOCATION = struct.Struct("<iiB")
assert _LOCATION.size == LOCATION_BLOCK_SIZE

#: Accuracy is logarithmically encoded into one byte:
#: ``metres = 2 ** ((code - ACCURACY_OFFSET) / 8)``.  Code 255 means "unknown".
#: The offset puts code 0 at 0.25 m so that RTK-grade and assisted-GPS fixes are
#: representable, and code 254 at roughly 900 km.  Each step is a factor of
#: 2**(1/8) (~9%), so the worst-case relative error is under 4.5%.
ACCURACY_UNKNOWN: Final = 255
ACCURACY_OFFSET: Final = 16


def encode_accuracy(metres: float | None) -> int:
    """Encode a GPS accuracy radius in metres to the 1-byte log scale."""
    if metres is None or metres <= 0:
        return ACCURACY_UNKNOWN
    code = round(math.log2(metres) * 8) + ACCURACY_OFFSET
    return max(0, min(254, code))


def decode_accuracy(code: int) -> float | None:
    """Inverse of :func:`encode_accuracy`.  ``None`` means unknown."""
    if code == ACCURACY_UNKNOWN:
        return None
    return float(2.0 ** ((code - ACCURACY_OFFSET) / 8))


@dataclasses.dataclass(frozen=True, slots=True)
class Location:
    """A position fix carried inside a frame."""

    latitude: float
    longitude: float
    accuracy_m: float | None = None

    def __post_init__(self) -> None:
        if not -90.0 <= self.latitude <= 90.0:
            raise EncodeError(f"latitude out of range: {self.latitude}")
        if not -180.0 <= self.longitude <= 180.0:
            raise EncodeError(f"longitude out of range: {self.longitude}")

    def quantised(self) -> Location:
        """Return this location rounded to what the wire format can represent.

        Callers that need encode/decode round-tripping to compare equal (tests,
        deduplication keys) should quantise before comparing.
        """
        return Location(
            latitude=round(self.latitude * COORD_SCALE) / COORD_SCALE,
            longitude=round(self.longitude * COORD_SCALE) / COORD_SCALE,
            accuracy_m=decode_accuracy(encode_accuracy(self.accuracy_m)),
        )


@dataclasses.dataclass(frozen=True, slots=True)
class Frame:
    """A decoded REMP frame.

    Instances are immutable; forwarders use :meth:`with_hop` to produce the
    mutated copy they retransmit.
    """

    message_type: MessageType
    message_id: bytes
    source_id: bytes
    destination_id: bytes = BROADCAST_ID
    timestamp: int = 0
    """Absolute Unix seconds.  Converted to/from the REMP epoch on the wire."""
    priority: Priority = Priority.P3
    category: Category = Category.OTHER
    hop_count: int = 0
    ttl: int = DEFAULT_TTL
    sequence: int = 0
    location: Location | None = None
    payload: bytes = b""
    signature: bytes | None = None
    flags: Flags = Flags.RELAY_OK

    def __post_init__(self) -> None:
        _check_len("message_id", self.message_id, MESSAGE_ID_SIZE)
        _check_len("source_id", self.source_id, NODE_ID_SIZE)
        _check_len("destination_id", self.destination_id, NODE_ID_SIZE)
        if self.signature is not None:
            _check_len("signature", self.signature, SIGNATURE_SIZE)
        if not 0 <= self.hop_count <= MAX_HOP_COUNT:
            raise EncodeError(f"hop_count out of range: {self.hop_count}")
        if not 0 <= self.ttl <= MAX_TTL:
            raise EncodeError(f"ttl out of range: {self.ttl}")
        if not 0 <= self.sequence <= 0xFFFFFFFF:
            raise EncodeError(f"sequence out of range: {self.sequence}")
        if len(self.payload) > MAX_PAYLOAD_SIZE:
            raise EncodeError(f"payload too large: {len(self.payload)} > {MAX_PAYLOAD_SIZE}")
        epoch_offset = self.timestamp - REMP_EPOCH
        if not 0 <= epoch_offset <= 0xFFFFFFFF:
            raise EncodeError(f"timestamp outside representable range: {self.timestamp}")
        # Keep the derived flag bits consistent with the optional members so a
        # caller can never build a frame whose header lies about its own body.
        object.__setattr__(self, "flags", self._normalised_flags())

    def _normalised_flags(self) -> Flags:
        flags = self.flags & ~(Flags.SIGNED | Flags.HAS_LOCATION | Flags.RESERVED_7)
        if self.signature is not None:
            flags |= Flags.SIGNED
        if self.location is not None:
            flags |= Flags.HAS_LOCATION
        return flags

    # ---- derived properties -------------------------------------------------

    @property
    def is_broadcast(self) -> bool:
        return self.destination_id == BROADCAST_ID

    @property
    def wants_ack(self) -> bool:
        return bool(self.flags & Flags.REQUEST_ACK)

    @property
    def relay_allowed(self) -> bool:
        return bool(self.flags & Flags.RELAY_OK) and self.ttl > 0

    @property
    def message_id_hex(self) -> str:
        return self.message_id.hex()

    # ---- mutation helpers ---------------------------------------------------

    def with_hop(self) -> Frame:
        """Return the copy a relay should transmit: +1 hop, -1 ttl, RELAYED set.

        Raises :class:`EncodeError` when the frame has already exhausted its
        ttl, so that a caller cannot accidentally create an immortal frame.
        """
        if self.ttl <= 0:
            raise EncodeError("cannot relay a frame with ttl 0")
        return dataclasses.replace(
            self,
            hop_count=min(self.hop_count + 1, MAX_HOP_COUNT),
            ttl=self.ttl - 1,
            flags=self.flags | Flags.RELAYED,
        )

    def with_signature(self, signature: bytes) -> Frame:
        """Return a copy carrying ``signature`` (and the SIGNED flag)."""
        return dataclasses.replace(self, signature=signature)

    # ---- codec --------------------------------------------------------------

    def signing_image(self) -> bytes:
        """The exact bytes an Ed25519 signature is computed over.

        Three fields are *mutable in flight* and are therefore neutralised here
        before hashing: ``hop_count`` and ``ttl`` (both changed by every relay)
        and the ``RELAYED`` flag.  If they were covered, a signature would only
        ever verify at the first hop, which defeats the entire point of an
        end-to-end signature in a store-and-forward mesh.

        The cost is that a hostile relay can lower a frame's ttl to strangle it.
        That is accepted: the same relay can simply drop the frame, so ttl
        integrity buys nothing, whereas forging the *content*, source, priority
        or position of an emergency call is exactly what must be impossible.
        """
        neutral = dataclasses.replace(
            self,
            hop_count=0,
            ttl=0,
            flags=(self.flags & ~Flags.RELAYED) | Flags.SIGNED,
            signature=None,
        )
        return neutral._encode_body(force_signed_flag=True)

    def _encode_body(self, *, force_signed_flag: bool = False) -> bytes:
        flags = self.flags | (Flags.SIGNED if force_signed_flag else Flags.NONE)
        parts = [
            _HEADER.pack(
                (PROTOCOL_VERSION << 4) | int(self.message_type),
                int(flags),
                self.message_id,
                self.source_id,
                self.destination_id,
                self.timestamp - REMP_EPOCH,
                (int(self.priority) << 6) | (int(self.category) << 2),
                (self.hop_count << 4) | self.ttl,
                self.sequence,
            )
        ]
        if self.location is not None:
            parts.append(
                _LOCATION.pack(
                    round(self.location.latitude * COORD_SCALE),
                    round(self.location.longitude * COORD_SCALE),
                    encode_accuracy(self.location.accuracy_m),
                )
            )
        parts.append(struct.pack("<H", len(self.payload)))
        parts.append(self.payload)
        return b"".join(parts)

    def encode(self) -> bytes:
        """Serialise to the REMP v1 wire format."""
        body = self._encode_body()
        if self.signature is not None:
            body += self.signature
        frame = body + struct.pack("<H", crc16(body))
        if len(frame) > MAX_FRAME_SIZE:
            raise FrameTooLargeError(f"frame is {len(frame)} bytes, max {MAX_FRAME_SIZE}")
        return frame

    @classmethod
    def decode(cls, data: bytes | bytearray | memoryview) -> Frame:
        """Parse a REMP v1 frame.  Raises :class:`DecodeError` on any problem."""
        buf = bytes(data)
        if len(buf) < FIXED_HEADER_SIZE + 2 + CRC_SIZE:
            raise DecodeError(f"frame too short: {len(buf)} bytes")
        if len(buf) > MAX_FRAME_SIZE:
            raise DecodeError(f"frame too long: {len(buf)} bytes")

        version = buf[0] >> 4
        if version != PROTOCOL_VERSION:
            raise UnsupportedVersionError(version)

        body, trailing_crc = buf[:-CRC_SIZE], struct.unpack_from("<H", buf, len(buf) - CRC_SIZE)[0]
        if crc16(body) != trailing_crc:
            raise ChecksumError("CRC-16 mismatch")

        (
            ver_type,
            raw_flags,
            message_id,
            source_id,
            destination_id,
            epoch_offset,
            prio_cat,
            hop_ttl,
            sequence,
        ) = _HEADER.unpack_from(body, 0)

        try:
            message_type = MessageType(ver_type & 0x0F)
        except ValueError as exc:
            raise DecodeError(f"unknown message_type: {ver_type & 0x0F:#x}") from exc
        flags = Flags(raw_flags)
        priority = Priority((prio_cat >> 6) & 0x03)
        try:
            category = Category((prio_cat >> 2) & 0x0F)
        except ValueError as exc:
            raise DecodeError(f"unknown category: {(prio_cat >> 2) & 0x0F}") from exc

        offset = FIXED_HEADER_SIZE
        location: Location | None = None
        if flags & Flags.HAS_LOCATION:
            if len(body) < offset + LOCATION_BLOCK_SIZE:
                raise DecodeError("truncated location block")
            lat_i, lon_i, acc = _LOCATION.unpack_from(body, offset)
            offset += LOCATION_BLOCK_SIZE
            location = Location(
                latitude=lat_i / COORD_SCALE,
                longitude=lon_i / COORD_SCALE,
                accuracy_m=decode_accuracy(acc),
            )

        if len(body) < offset + 2:
            raise DecodeError("truncated payload length")
        (payload_len,) = struct.unpack_from("<H", body, offset)
        offset += 2
        signature_len = SIGNATURE_SIZE if flags & Flags.SIGNED else 0
        if len(body) != offset + payload_len + signature_len:
            raise DecodeError(
                f"length mismatch: body has {len(body)} bytes, header implies "
                f"{offset + payload_len + signature_len}"
            )
        payload = body[offset : offset + payload_len]
        signature = body[offset + payload_len :] if signature_len else None

        return cls(
            message_type=message_type,
            message_id=message_id,
            source_id=source_id,
            destination_id=destination_id,
            timestamp=epoch_offset + REMP_EPOCH,
            priority=priority,
            category=category,
            hop_count=(hop_ttl >> 4) & 0x0F,
            ttl=hop_ttl & 0x0F,
            sequence=sequence,
            location=location,
            payload=payload,
            signature=signature,
            flags=flags,
        )


def _check_len(name: str, value: bytes, expected: int) -> None:
    if len(value) != expected:
        raise EncodeError(f"{name} must be {expected} bytes, got {len(value)}")
