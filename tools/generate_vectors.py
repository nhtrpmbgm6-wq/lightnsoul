"""Generate the cross-language golden vectors for REMP v1.

The Python and Dart implementations are independent codecs for the same wire
format.  Nothing but a shared, byte-exact fixture keeps them honest: a
handset that encodes a P1 report the gateway cannot decode is a defect that
neither test suite would find on its own.

Run ``python tools/generate_vectors.py`` after any protocol change, and expect
both suites to fail until both codecs agree.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for package in ("remp-protocol", "crypto"):
    sys.path.insert(0, str(ROOT / "packages" / package / "src"))

from remp import (  # noqa: E402
    AckKind,
    AckPayload,
    Category,
    EmergencyPayload,
    Flags,
    Frame,
    IdentityPayload,
    Location,
    MessageType,
    PresencePayload,
    Priority,
    StatusPayload,
    derive_message_id,
    derive_node_id,
)
from remp.constants import REMP_EPOCH  # noqa: E402
from remp.crc import crc16  # noqa: E402
from remp_crypto import DeviceIdentity  # noqa: E402

#: A fixed Ed25519 seed so the vectors are reproducible.  It is a test key and
#: is published on purpose; never use it for anything.
TEST_SEED = bytes(range(32))

OUTPUT = ROOT / "docs" / "protocol" / "vectors" / "remp-v1-vectors.json"


def frame_vector(name: str, frame: Frame, note: str) -> dict[str, object]:
    return {
        "name": name,
        "note": note,
        "encoded_hex": frame.encode().hex(),
        "signing_image_hex": frame.signing_image().hex() if frame.signature else None,
        "fields": {
            "message_type": frame.message_type.name,
            "message_id_hex": frame.message_id.hex(),
            "source_id_hex": frame.source_id.hex(),
            "destination_id_hex": frame.destination_id.hex(),
            "timestamp": frame.timestamp,
            "priority": frame.priority.name,
            "category": frame.category.name,
            "hop_count": frame.hop_count,
            "ttl": frame.ttl,
            "sequence": frame.sequence,
            "flags": int(frame.flags),
            "payload_hex": frame.payload.hex(),
            "signature_hex": frame.signature.hex() if frame.signature else None,
            "location": None
            if frame.location is None
            else {
                "latitude": frame.location.latitude,
                "longitude": frame.location.longitude,
                "accuracy_m": frame.location.accuracy_m,
            },
        },
    }


def build() -> dict[str, object]:
    identity = DeviceIdentity.from_private_bytes(TEST_SEED)
    node = identity.node_id
    peer = bytes.fromhex("0badc0ffee00")
    timestamp = REMP_EPOCH + 200_000_000

    frames = []

    minimal = Frame(
        message_type=MessageType.TEXT,
        message_id=bytes.fromhex("0102030405060708"),
        source_id=node,
        destination_id=peer,
        timestamp=timestamp,
        priority=Priority.P3,
        category=Category.OTHER,
        sequence=1,
        payload=b"hallo",
        flags=Flags.NONE,
    )
    frames.append(frame_vector("minimal-text", minimal, "smallest useful frame"))

    emergency = identity.sign_frame(
        Frame(
            message_type=MessageType.EMERGENCY,
            message_id=derive_message_id(node, 42, timestamp),
            source_id=node,
            timestamp=timestamp,
            priority=Priority.P1,
            category=Category.MEDICAL,
            sequence=42,
            ttl=7,
            location=Location(52.37021, 4.89516, 8.0),
            payload=EmergencyPayload(
                description="Beknelling onder puin", people_affected=2
            ).encode(),
            flags=Flags.RELAY_OK | Flags.REQUEST_ACK,
        )
    )
    frames.append(
        frame_vector(
            "signed-p1-medical",
            emergency,
            "the demonstration scenario's frame: signed, located, wants an ack",
        )
    )
    frames.append(
        frame_vector(
            "signed-p1-medical-relayed-twice",
            emergency.with_hop().with_hop(),
            "the same frame after two relays; the signing image must be unchanged",
        )
    )

    ack = identity.sign_frame(
        Frame(
            message_type=MessageType.ACK,
            message_id=derive_message_id(node, 43, timestamp),
            source_id=node,
            destination_id=peer,
            timestamp=timestamp,
            priority=Priority.P1,
            category=Category.MEDICAL,
            sequence=43,
            payload=AckPayload(
                kind=AckKind.ACKNOWLEDGED,
                reference_id=emergency.message_id,
                note="eenheid onderweg",
            ).encode(),
            flags=Flags.RELAY_OK,
        )
    )
    frames.append(frame_vector("signed-ack", ack, "operator acknowledgement"))

    bulletin = Frame(
        message_type=MessageType.BULLETIN,
        message_id=bytes.fromhex("aabbccddeeff0011"),
        source_id=node,
        timestamp=timestamp,
        priority=Priority.P4,
        category=Category.WATER,
        sequence=7,
        ttl=15,
        hop_count=3,
        payload="Drinkwater beschikbaar bij steunpunt Noord — tot 20:00".encode(),
        flags=Flags.RELAY_OK | Flags.RELAYED,
    )
    frames.append(frame_vector("bulletin-utf8", bulletin, "broadcast with multi-byte UTF-8"))

    unicode_edge = Frame(
        message_type=MessageType.TEXT,
        message_id=bytes(8),
        source_id=bytes(6),
        destination_id=bytes(6),
        timestamp=REMP_EPOCH,
        priority=Priority.P1,
        category=Category.MEDICAL,
        sequence=0,
        ttl=0,
        payload="\U0001f691 éèê 中文".encode(),
        flags=Flags.NONE,
    )
    frames.append(
        frame_vector("edge-zero-fields", unicode_edge, "all-zero ids, epoch time, ttl 0, emoji")
    )

    payloads = [
        {
            "name": "emergency",
            "encoded_hex": EmergencyPayload(description="Beknelling onder puin", people_affected=2)
            .encode()
            .hex(),
            "fields": {
                "description": "Beknelling onder puin",
                "people_affected": 2,
                "case_id_hex": "",
            },
        },
        {
            "name": "emergency-with-case",
            "encoded_hex": EmergencyPayload(
                description="update", people_affected=0, case_id=bytes.fromhex("1122334455667788")
            )
            .encode()
            .hex(),
            "fields": {
                "description": "update",
                "people_affected": 0,
                "case_id_hex": "1122334455667788",
            },
        },
        {
            "name": "ack",
            "encoded_hex": AckPayload(
                kind=AckKind.RECEIVED,
                reference_id=bytes.fromhex("0102030405060708"),
                note="ontvangen",
            )
            .encode()
            .hex(),
            "fields": {
                "kind": "RECEIVED",
                "reference_id_hex": "0102030405060708",
                "note": "ontvangen",
            },
        },
        {
            "name": "status",
            "encoded_hex": StatusPayload(
                case_id=bytes.fromhex("0102030405060708"),
                status="DISPATCHED",
                priority=Priority.P1,
                category=Category.MEDICAL,
                note="ambulance 17",
            )
            .encode()
            .hex(),
            "fields": {
                "case_id_hex": "0102030405060708",
                "status": "DISPATCHED",
                "priority": "P1",
                "category": "MEDICAL",
                "note": "ambulance 17",
            },
        },
        {
            "name": "presence",
            "encoded_hex": PresencePayload(
                battery_percent=64, capabilities=0x0003, role=1, display_name="Steunpunt Noord"
            )
            .encode()
            .hex(),
            "fields": {
                "battery_percent": 64,
                "capabilities": 3,
                "role": 1,
                "display_name": "Steunpunt Noord",
            },
        },
        {
            "name": "identity",
            "encoded_hex": IdentityPayload(
                public_key=identity.public_key, role=2, display_name="DARES PA0XYZ"
            )
            .encode()
            .hex(),
            "fields": {
                "public_key_hex": identity.public_key.hex(),
                "role": 2,
                "display_name": "DARES PA0XYZ",
            },
        },
    ]

    return {
        "protocol_version": 1,
        "generated_by": "tools/generate_vectors.py",
        "warning": (
            "The private key below is a fixed test key published on purpose so that "
            "signatures are reproducible across implementations. Never use it."
        ),
        "test_identity": {
            "seed_hex": TEST_SEED.hex(),
            "public_key_hex": identity.public_key.hex(),
            "node_id_hex": identity.node_id.hex(),
        },
        "crc16_check": {
            "input_ascii": "123456789",
            "expected": crc16(b"123456789"),
        },
        "node_id_derivation": [
            {"public_key_hex": identity.public_key.hex(), "node_id_hex": node.hex()},
            {
                "public_key_hex": (b"\x00" * 32).hex(),
                "node_id_hex": derive_node_id(b"\x00" * 32).hex(),
            },
        ],
        "message_id_derivation": [
            {
                "source_id_hex": node.hex(),
                "sequence": 42,
                "timestamp": timestamp,
                "message_id_hex": derive_message_id(node, 42, timestamp).hex(),
            },
            {
                "source_id_hex": "000000000000",
                "sequence": 0,
                "timestamp": REMP_EPOCH,
                "message_id_hex": derive_message_id(bytes(6), 0, REMP_EPOCH).hex(),
            },
        ],
        "accuracy_encoding": [
            {"metres": m, "code": __import__("remp").encode_accuracy(m)}
            for m in (0.25, 1.0, 8.0, 12.0, 100.0, 1000.0)
        ],
        "frames": frames,
        "payloads": payloads,
    }


def main() -> int:
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(build(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {OUTPUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
