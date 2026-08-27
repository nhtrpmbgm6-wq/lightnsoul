"""Round-trip and boundary tests for the structured payload codecs."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from remp import (
    AckKind,
    AckPayload,
    Category,
    DecodeError,
    EmergencyPayload,
    EncodeError,
    IdentityPayload,
    NodeCapability,
    PresencePayload,
    Priority,
    StatusPayload,
    SyncRequestPayload,
)

MID = bytes.fromhex("0102030405060708")


def test_ack_round_trip() -> None:
    p = AckPayload(kind=AckKind.ACKNOWLEDGED, reference_id=MID, note="eenheid onderweg")
    assert AckPayload.decode(p.encode()) == p


def test_ack_rejects_short_input() -> None:
    with pytest.raises(DecodeError):
        AckPayload.decode(b"\x00\x01\x02")


def test_ack_rejects_unknown_kind() -> None:
    with pytest.raises(DecodeError):
        AckPayload.decode(bytes([99]) + MID)


def test_emergency_round_trip_without_case() -> None:
    p = EmergencyPayload(description="Beknelling, 2 personen", people_affected=2)
    decoded = EmergencyPayload.decode(p.encode())
    assert decoded == p
    assert decoded.case_id == b""


def test_emergency_round_trip_with_case() -> None:
    p = EmergencyPayload(description="update", people_affected=255, case_id=MID)
    assert EmergencyPayload.decode(p.encode()) == p


def test_emergency_rejects_bad_case_id_length() -> None:
    with pytest.raises(EncodeError):
        EmergencyPayload(description="x", case_id=b"\x01\x02").encode()


def test_emergency_truncated_case_id_is_rejected() -> None:
    with pytest.raises(DecodeError):
        EmergencyPayload.decode(b"\x02\x01" + b"\x00\x00")


def test_status_round_trip() -> None:
    p = StatusPayload(
        case_id=MID,
        status="DISPATCHED",
        priority=Priority.P1,
        category=Category.MEDICAL,
        note="ambulance 17",
    )
    assert StatusPayload.decode(p.encode()) == p


def test_status_optional_fields_are_omitted_not_defaulted() -> None:
    """0xFF must decode back to None, not to Priority.P1 (which is 0)."""
    p = StatusPayload(case_id=MID, status="TRIAGED")
    decoded = StatusPayload.decode(p.encode())
    assert decoded.priority is None
    assert decoded.category is None


def test_status_rejects_unknown_status_name() -> None:
    with pytest.raises(EncodeError):
        StatusPayload(case_id=MID, status="INVENTED").encode()


def test_presence_round_trip() -> None:
    p = PresencePayload(
        battery_percent=64,
        capabilities=NodeCapability.RELAY | NodeCapability.MESHCORE_BRIDGE,
        role=1,
        display_name="Steunpunt Noord",
    )
    assert PresencePayload.decode(p.encode()) == p


def test_presence_rejects_impossible_battery() -> None:
    with pytest.raises(EncodeError):
        PresencePayload(battery_percent=140, capabilities=0, role=0).encode()


def test_presence_allows_unknown_battery_sentinel() -> None:
    p = PresencePayload(battery_percent=255, capabilities=0, role=0)
    assert PresencePayload.decode(p.encode()).battery_percent == 255


def test_identity_round_trip() -> None:
    p = IdentityPayload(public_key=b"\x11" * 32, role=2, display_name="DARES PA0XYZ")
    assert IdentityPayload.decode(p.encode()) == p


def test_identity_rejects_wrong_key_size() -> None:
    with pytest.raises(EncodeError):
        IdentityPayload(public_key=b"\x11" * 31, role=0).encode()


def test_sync_request_round_trip() -> None:
    p = SyncRequestPayload(since=1000, known_ids=(MID, bytes(8)))
    assert SyncRequestPayload.decode(p.encode()) == p


def test_sync_request_caps_known_ids() -> None:
    with pytest.raises(EncodeError):
        SyncRequestPayload(since=0, known_ids=tuple(MID for _ in range(16))).encode()


def test_sync_request_truncated_list_is_rejected() -> None:
    import struct

    with pytest.raises(DecodeError):
        SyncRequestPayload.decode(struct.pack("<IB", 5, 3) + MID)


@given(
    st.text(max_size=60),
    st.integers(min_value=0, max_value=255),
)
def test_emergency_property_round_trip(description: str, people: int) -> None:
    p = EmergencyPayload(description=description, people_affected=people)
    decoded = EmergencyPayload.decode(p.encode())
    assert decoded.people_affected == people
    # NUL is a padding sentinel in the tail-text encoding and is stripped.
    assert decoded.description == description.rstrip("\x00")
