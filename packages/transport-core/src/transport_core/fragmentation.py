"""Fragmentation and reassembly for transports with an MTU below the frame size.

Why this exists
---------------
A signed REMP frame carrying a GPS fix and a short description is ~142 bytes and
fits a MeshCore ``GRP_DATA`` datagram (163 bytes).  Anything longer - a
volunteer's enriched case note, a bulletin, an identity announcement with a
display name - does not.  Rather than crippling the protocol to the smallest
bearer, the transport layer fragments.

Wire layout of a fragment::

    offset size field
    0      1    0xF6  magic, distinguishes a fragment from a bare REMP frame
                      (a REMP frame's first byte is 0x1n for version 1)
    1      2    group_id   uint16, identifies the frame being carried
    3      1    index      0-based fragment number
    4      1    total      number of fragments, 1-255
    5      n    fragment payload

Six bytes of overhead per fragment.  ``group_id`` is derived from the frame's
message id, so two nodes fragmenting the same frame produce identical fragments
and a reassembler that hears both copies still converges.

Reassembly is bounded in both count and age: an attacker who floods first
fragments of frames whose remainder never arrives must not be able to exhaust a
handset's memory.
"""

from __future__ import annotations

import dataclasses
import struct
import time
from collections.abc import Iterator

from .types import FrameTooLargeForTransport

FRAGMENT_MAGIC = 0xF6
FRAGMENT_HEADER_SIZE = 5
MAX_FRAGMENTS = 255

_HEADER = struct.Struct("<BHBB")
assert _HEADER.size == FRAGMENT_HEADER_SIZE


def is_fragment(data: bytes) -> bool:
    """True if ``data`` is a fragment rather than an unfragmented payload.

    Checks the magic byte *and* that the index/total pair is internally
    consistent.  A REMP v1 frame can never start with 0xF6 - its first byte is
    ``(version << 4) | type``, i.e. 0x10-0x1F - but this codec is also used to
    carry opaque payloads in tests and by future transports, so it does not
    lean on that invariant alone.  See :func:`fragment` for the other half of
    the guarantee.
    """
    if len(data) < FRAGMENT_HEADER_SIZE or data[0] != FRAGMENT_MAGIC:
        return False
    index, total = data[3], data[4]
    return total > 0 and index < total


def fragment(frame_bytes: bytes, mtu: int, group_id: int) -> list[bytes]:
    """Split ``frame_bytes`` into fragments that each fit ``mtu``.

    Returns a single-element list containing the original bytes when the frame
    already fits, so callers can always send the returned list without a
    special case (and pay no overhead in the common path).
    """
    if mtu <= FRAGMENT_HEADER_SIZE:
        raise FrameTooLargeForTransport(f"mtu {mtu} leaves no room for a fragment header")
    # A payload that fits is sent as-is, which is the common path and costs
    # nothing.  The one exception is a payload that itself begins with the
    # fragment magic: sent bare it would be mistaken for a fragment by the
    # receiver and silently dropped, so it is wrapped as a single 1-of-1
    # fragment instead.  A REMP frame never triggers this, but making the codec
    # total rather than relying on that invariant is what stops a future
    # transport carrying different bytes from failing in a way nobody can
    # reproduce.
    if len(frame_bytes) <= mtu and not (frame_bytes and frame_bytes[0] == FRAGMENT_MAGIC):
        return [frame_bytes]

    chunk_size = mtu - FRAGMENT_HEADER_SIZE
    total = (len(frame_bytes) + chunk_size - 1) // chunk_size
    if total > MAX_FRAGMENTS:
        raise FrameTooLargeForTransport(
            f"frame of {len(frame_bytes)} bytes needs {total} fragments at mtu {mtu}, "
            f"maximum is {MAX_FRAGMENTS}"
        )
    return [
        _HEADER.pack(FRAGMENT_MAGIC, group_id & 0xFFFF, index, total)
        + frame_bytes[index * chunk_size : (index + 1) * chunk_size]
        for index in range(total)
    ]


def group_id_for(message_id: bytes) -> int:
    """Derive the 16-bit fragment group id from a REMP message id."""
    return struct.unpack_from("<H", message_id, 0)[0]


@dataclasses.dataclass(slots=True)
class _Assembly:
    total: int
    parts: dict[int, bytes]
    first_seen: float

    @property
    def complete(self) -> bool:
        return len(self.parts) == self.total

    def join(self) -> bytes:
        return b"".join(self.parts[i] for i in range(self.total))


class Reassembler:
    """Collects fragments and yields completed frames.

    Bounded by ``max_pending`` incomplete groups and ``timeout_seconds``; the
    oldest incomplete group is evicted first.  Both bounds are deliberately
    small: a handset in a disaster area has better uses for its RAM than
    half-received bulletins.
    """

    __slots__ = ("_clock", "_max_pending", "_pending", "_timeout", "dropped_incomplete")

    def __init__(
        self,
        max_pending: int = 32,
        timeout_seconds: float = 120.0,
        clock: object | None = None,
    ) -> None:
        self._pending: dict[int, _Assembly] = {}
        self._max_pending = max_pending
        self._timeout = timeout_seconds
        self._clock = clock or time.monotonic
        self.dropped_incomplete = 0

    def _now(self) -> float:
        return float(self._clock())  # type: ignore[operator]

    def _evict(self) -> None:
        cutoff = self._now() - self._timeout
        for group_id in [g for g, a in self._pending.items() if a.first_seen < cutoff]:
            del self._pending[group_id]
            self.dropped_incomplete += 1
        while len(self._pending) > self._max_pending:
            oldest = min(self._pending, key=lambda g: self._pending[g].first_seen)
            del self._pending[oldest]
            self.dropped_incomplete += 1

    def feed(self, data: bytes) -> bytes | None:
        """Feed one received transport unit.

        Returns the complete frame when ``data`` was the last missing fragment,
        the data itself when it was never a fragment, and ``None`` while a frame
        is still incomplete.
        """
        if not is_fragment(data):
            return data
        magic, group_id, index, total = _HEADER.unpack_from(data, 0)
        del magic
        if total == 0 or index >= total:
            return None  # malformed; drop quietly, the medium is shared
        payload = data[FRAGMENT_HEADER_SIZE:]

        assembly = self._pending.get(group_id)
        if assembly is None or assembly.total != total:
            # A mismatched total means a new frame reused the group id; start over.
            assembly = _Assembly(total=total, parts={}, first_seen=self._now())
            self._pending[group_id] = assembly
        assembly.parts[index] = payload

        if assembly.complete:
            del self._pending[group_id]
            return assembly.join()
        self._evict()
        return None

    @property
    def pending_groups(self) -> int:
        return len(self._pending)

    def pending_ids(self) -> Iterator[int]:
        return iter(self._pending)
