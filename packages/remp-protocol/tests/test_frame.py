"""Codec tests for the REMP v1 frame, including property-based round trips."""

from __future__ import annotations

import dataclasses

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from remp import (
    BROADCAST_ID,
    MESHCORE_GRP_DATA_MTU,
    Category,
    ChecksumError,
    DecodeError,
    EncodeError,
    Flags,
    Frame,
    Location,
    MessageType,
    Priority,
    UnsupportedVersionError,
)
from remp.constants import REMP_EPOCH
from remp.frame import COORD_SCALE, decode_accuracy, encode_accuracy

NODE_A = bytes.fromhex("a1a2a3a4a5a6")
NODE_B = bytes.fromhex("b1b2b3b4b5b6")
MID = bytes.fromhex("0102030405060708")


def make_frame(**overrides: object) -> Frame:
    base = {
        "message_type": MessageType.EMERGENCY,
        "message_id": MID,
        "source_id": NODE_A,
        "destination_id": NODE_B,
        "timestamp": REMP_EPOCH + 1_000_000,
        "priority": Priority.P1,
        "category": Category.MEDICAL,
        "payload": b"hello",
    }
    base.update(overrides)
    return Frame(**base)  # type: ignore[arg-type]


def test_round_trip_minimal() -> None:
    frame = make_frame()
    assert Frame.decode(frame.encode()) == frame


def test_round_trip_with_location_and_signature() -> None:
    frame = make_frame(location=Location(52.37021, 4.89516, 8.0), signature=b"\x5a" * 64)
    decoded = Frame.decode(frame.encode())
    assert decoded.signature == b"\x5a" * 64
    assert decoded.location is not None
    assert decoded.location.latitude == pytest.approx(52.37021, abs=1 / COORD_SCALE)
    assert decoded.flags & Flags.SIGNED
    assert decoded.flags & Flags.HAS_LOCATION


def test_flags_are_derived_not_trusted() -> None:
    """A caller cannot set SIGNED without a signature, or clear it with one."""
    lying = make_frame(flags=Flags.SIGNED | Flags.HAS_LOCATION)
    assert not lying.flags & Flags.SIGNED
    assert not lying.flags & Flags.HAS_LOCATION

    honest = make_frame(signature=b"\x01" * 64, flags=Flags.NONE)
    assert honest.flags & Flags.SIGNED


def test_p1_medical_with_location_fits_a_single_lora_datagram() -> None:
    """The core sizing constraint of the whole platform.

    A signed P1 report with a GPS fix and a 40-character description must ride
    one MeshCore GRP_DATA datagram, otherwise every emergency call fragments and
    the delivery probability drops with the square of the loss rate.
    """
    frame = make_frame(
        location=Location(52.37021, 4.89516, 8.0),
        signature=b"\x5a" * 64,
        payload=b"Beknelling onder puin, twee personen bij ",
    )
    assert len(frame.encode()) <= MESHCORE_GRP_DATA_MTU


def test_broadcast_detection() -> None:
    assert make_frame(destination_id=BROADCAST_ID).is_broadcast
    assert not make_frame().is_broadcast


def test_with_hop_increments_and_decrements() -> None:
    frame = make_frame(ttl=3)
    hopped = frame.with_hop()
    assert hopped.hop_count == 1
    assert hopped.ttl == 2
    assert hopped.flags & Flags.RELAYED


def test_with_hop_refuses_dead_frame() -> None:
    with pytest.raises(EncodeError):
        make_frame(ttl=0).with_hop()


def test_signing_image_is_stable_across_relays() -> None:
    """The whole point of excluding hop_count/RELAYED from the signed image."""
    frame = make_frame(signature=b"\x77" * 64, ttl=9)
    relayed = frame.with_hop().with_hop()
    assert frame.signing_image() == relayed.signing_image()


def test_signing_image_changes_when_payload_changes() -> None:
    frame = make_frame(signature=b"\x77" * 64)
    tampered = dataclasses.replace(frame, payload=b"hellp")
    assert frame.signing_image() != tampered.signing_image()


def test_corrupt_crc_is_rejected() -> None:
    raw = bytearray(make_frame().encode())
    raw[-1] ^= 0xFF
    with pytest.raises(ChecksumError):
        Frame.decode(bytes(raw))


def test_corrupt_payload_is_rejected_by_crc() -> None:
    raw = bytearray(make_frame().encode())
    raw[40] ^= 0x01
    with pytest.raises(DecodeError):
        Frame.decode(bytes(raw))


def test_unknown_version_is_rejected() -> None:
    raw = bytearray(make_frame().encode())
    raw[0] = (9 << 4) | (raw[0] & 0x0F)
    # Recompute the CRC so the version check, not the checksum, is what fires.
    import struct

    from remp.crc import crc16

    body = bytes(raw[:-2])
    raw[-2:] = struct.pack("<H", crc16(body))
    with pytest.raises(UnsupportedVersionError):
        Frame.decode(bytes(raw))


def test_truncated_frame_is_rejected() -> None:
    encoded = make_frame().encode()
    for cut in range(1, len(encoded)):
        with pytest.raises(DecodeError):
            Frame.decode(encoded[:cut])


def test_declared_payload_length_must_match_body() -> None:
    """A lying length prefix must not let an attacker read past the payload."""
    import struct

    from remp.crc import crc16
    from remp.frame import FIXED_HEADER_SIZE

    raw = bytearray(make_frame().encode())
    struct.pack_into("<H", raw, FIXED_HEADER_SIZE, 999)
    body = bytes(raw[:-2])
    raw[-2:] = struct.pack("<H", crc16(body))
    with pytest.raises(DecodeError):
        Frame.decode(bytes(raw))


@pytest.mark.parametrize("metres", [0.5, 1, 5, 12, 100, 1000, 30000])
def test_accuracy_encoding_is_within_ten_percent(metres: float) -> None:
    decoded = decode_accuracy(encode_accuracy(metres))
    assert decoded is not None
    assert abs(decoded - metres) / metres < 0.10


def test_accuracy_unknown_round_trips() -> None:
    assert decode_accuracy(encode_accuracy(None)) is None


@settings(max_examples=250, deadline=None)
@given(
    message_type=st.sampled_from([t for t in MessageType if t is not MessageType.RESERVED_F]),
    priority=st.sampled_from(list(Priority)),
    category=st.sampled_from(list(Category)),
    message_id=st.binary(min_size=8, max_size=8),
    source_id=st.binary(min_size=6, max_size=6),
    destination_id=st.binary(min_size=6, max_size=6),
    epoch_offset=st.integers(min_value=0, max_value=2_000_000_000),
    hop_count=st.integers(min_value=0, max_value=15),
    ttl=st.integers(min_value=0, max_value=15),
    sequence=st.integers(min_value=0, max_value=0xFFFFFFFF),
    payload=st.binary(min_size=0, max_size=300),
    signed=st.booleans(),
    lat=st.floats(min_value=-90, max_value=90, allow_nan=False),
    lon=st.floats(min_value=-180, max_value=180, allow_nan=False),
    has_location=st.booleans(),
    request_ack=st.booleans(),
)
def test_round_trip_property(
    message_type: MessageType,
    priority: Priority,
    category: Category,
    message_id: bytes,
    source_id: bytes,
    destination_id: bytes,
    epoch_offset: int,
    hop_count: int,
    ttl: int,
    sequence: int,
    payload: bytes,
    signed: bool,
    lat: float,
    lon: float,
    has_location: bool,
    request_ack: bool,
) -> None:
    frame = Frame(
        message_type=message_type,
        message_id=message_id,
        source_id=source_id,
        destination_id=destination_id,
        timestamp=REMP_EPOCH + epoch_offset,
        priority=priority,
        category=category,
        hop_count=hop_count,
        ttl=ttl,
        sequence=sequence,
        payload=payload,
        signature=b"\xab" * 64 if signed else None,
        location=Location(lat, lon).quantised() if has_location else None,
        flags=Flags.REQUEST_ACK if request_ack else Flags.NONE,
    )
    assert Frame.decode(frame.encode()) == frame


@settings(max_examples=200, deadline=None)
@given(st.binary(min_size=0, max_size=200))
def test_arbitrary_bytes_never_crash_the_decoder(blob: bytes) -> None:
    """Anything can arrive on a shared radio channel; only DecodeError is allowed."""
    try:
        Frame.decode(blob)
    except DecodeError:
        pass


def test_clamp_timestamp_keeps_a_broken_clock_able_to_transmit() -> None:
    """A dead RTC must not be able to silence a call for help."""
    from remp import MAX_TIMESTAMP, MIN_TIMESTAMP, clamp_timestamp

    assert clamp_timestamp(0) == MIN_TIMESTAMP
    assert clamp_timestamp(-1) == MIN_TIMESTAMP
    assert clamp_timestamp(1 << 40) == MAX_TIMESTAMP
    assert clamp_timestamp(REMP_EPOCH + 1000) == REMP_EPOCH + 1000

    frame = make_frame(timestamp=clamp_timestamp(0))
    assert Frame.decode(frame.encode()).timestamp == MIN_TIMESTAMP


def test_timestamp_plausibility_flags_a_wrong_clock() -> None:
    from remp import clamp_timestamp, timestamp_is_plausible

    now = REMP_EPOCH + 200_000_000
    assert timestamp_is_plausible(now - 60, now)
    assert not timestamp_is_plausible(clamp_timestamp(0), now)
