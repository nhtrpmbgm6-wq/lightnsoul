"""CRC-16/CCITT-FALSE used as the REMP end-to-end integrity check.

Rationale (see docs/protocol/DECISIONS.md, D-006): both BLE and LoRa already
carry link-layer CRCs, but a REMP frame is store-and-forwarded through
heterogeneous hops and may sit in flash for hours.  A cheap 2-byte end-to-end
check catches storage corruption and gateway re-framing bugs before a message
is presented to a human as authentic.  It is *not* a security control; that is
the signature's job.

Parameters: poly=0x1021, init=0xFFFF, no reflection, no final XOR.
Check value: ``crc16(b"123456789") == 0x29B1``.
"""

from __future__ import annotations

_POLY = 0x1021
_INIT = 0xFFFF


def _build_table() -> tuple[int, ...]:
    table = []
    for byte in range(256):
        crc = byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ _POLY) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
        table.append(crc)
    return tuple(table)


_TABLE = _build_table()


def crc16(data: bytes) -> int:
    """Return the CRC-16/CCITT-FALSE of ``data`` as an unsigned 16-bit int."""
    crc = _INIT
    for byte in data:
        crc = ((crc << 8) & 0xFFFF) ^ _TABLE[((crc >> 8) ^ byte) & 0xFF]
    return crc
