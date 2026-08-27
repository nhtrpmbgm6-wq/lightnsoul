"""Replay protection.

The mesh floods frames, so a node legitimately sees the same ``message_id``
several times over different paths.  Two distinct mechanisms are therefore
needed and are often confused:

**Deduplication** (:class:`DeduplicationCache`)
    "Have I already processed this exact message?"  Bounded, time-windowed, and
    the answer to a *benign* duplicate.  Lives on the fast path of every
    received frame.

**Replay protection** (:class:`ReplayGuard`)
    "Is this an old signed frame being re-injected by an attacker to fake a
    fresh emergency?"  Uses the per-source monotonic ``sequence`` counter plus a
    sliding window, in the style of IPsec's anti-replay window, so that
    out-of-order delivery over a mesh does not cause false rejections.

Both must survive a reboot with a flat battery, so both expose their state for
persistence.
"""

from __future__ import annotations

import dataclasses
import time
from collections import OrderedDict
from collections.abc import Iterator

#: Width of the anti-replay sliding window, in sequence numbers.  64 is the
#: IPsec default and comfortably covers mesh reordering; a legitimate frame
#: arriving more than 64 sequence numbers late is indistinguishable from a
#: replay and is rejected.
DEFAULT_WINDOW = 64


class DeduplicationCache:
    """A bounded, time-windowed set of message ids that have been seen.

    Eviction is by age first and by capacity second; capacity is a hard bound so
    a flood cannot exhaust a handset's memory.
    """

    __slots__ = ("_capacity", "_clock", "_entries", "_ttl_seconds")

    def __init__(
        self,
        capacity: int = 4096,
        ttl_seconds: float = 24 * 3600,
        clock: object | None = None,
    ) -> None:
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        self._entries: OrderedDict[bytes, float] = OrderedDict()
        self._capacity = capacity
        self._ttl_seconds = ttl_seconds
        self._clock = clock or time.monotonic

    def _now(self) -> float:
        return float(self._clock())  # type: ignore[operator]

    def _expire(self) -> None:
        cutoff = self._now() - self._ttl_seconds
        while self._entries:
            _oldest_id, seen_at = next(iter(self._entries.items()))
            if seen_at >= cutoff:
                break
            self._entries.popitem(last=False)

    def seen(self, message_id: bytes) -> bool:
        """Return True without recording; use :meth:`add` to record."""
        self._expire()
        return message_id in self._entries

    def add(self, message_id: bytes) -> bool:
        """Record ``message_id``.  Returns True if it is new, False if duplicate."""
        self._expire()
        if message_id in self._entries:
            # Refresh so a message that keeps circulating keeps being suppressed.
            self._entries.move_to_end(message_id)
            self._entries[message_id] = self._now()
            return False
        self._entries[message_id] = self._now()
        while len(self._entries) > self._capacity:
            self._entries.popitem(last=False)
        return True

    def __len__(self) -> int:
        self._expire()
        return len(self._entries)

    def __iter__(self) -> Iterator[bytes]:
        self._expire()
        return iter(self._entries)


@dataclasses.dataclass(slots=True)
class _SourceWindow:
    highest: int
    bitmap: int
    """Bit *i* set means (highest - i - 1) has been seen."""


class ReplayGuard:
    """Per-source sliding-window anti-replay over the REMP ``sequence`` field.

    Usage::

        if not guard.accept(frame.source_id, frame.sequence):
            drop("replay")

    A source that is seen for the first time is accepted at whatever sequence it
    presents; the window anchors there.  That is unavoidable without a trusted
    registry, and it is not a weakness: an attacker replaying a captured frame
    to a node that has *never* heard from that source is delivering the message
    for the first time as far as that node is concerned, and the signature still
    proves the content is authentic.  What the guard prevents is the damaging
    case - re-injecting yesterday's P1 call into a network that has moved on.
    """

    __slots__ = ("_window_size", "_windows")

    def __init__(self, window_size: int = DEFAULT_WINDOW) -> None:
        if not 1 <= window_size <= 4096:
            raise ValueError("window_size must be between 1 and 4096")
        self._windows: dict[bytes, _SourceWindow] = {}
        self._window_size = window_size

    def accept(self, source_id: bytes, sequence: int) -> bool:
        """Return True if ``sequence`` is fresh for ``source_id``, recording it."""
        window = self._windows.get(source_id)
        if window is None:
            self._windows[source_id] = _SourceWindow(highest=sequence, bitmap=0)
            return True

        if sequence > window.highest:
            shift = sequence - window.highest
            if shift > self._window_size:
                # Everything previously recorded now falls outside the window.
                window.bitmap = 0
            else:
                # The old highest itself becomes a "seen" bit as the window
                # slides.  The boundary case shift == window_size matters: the
                # old highest lands at the last in-window offset, so it must
                # still be marked.  Treating that as "clear everything" let a
                # replay of the previous highest through at exactly one window's
                # distance - found by the property test below.
                window.bitmap = ((window.bitmap << shift) | (1 << (shift - 1))) & (
                    (1 << self._window_size) - 1
                )
            window.highest = sequence
            return True

        if sequence == window.highest:
            return False

        offset = window.highest - sequence - 1
        if offset >= self._window_size:
            return False  # too old to prove freshness
        if window.bitmap & (1 << offset):
            return False  # already seen
        window.bitmap |= 1 << offset
        return True

    def highest_seen(self, source_id: bytes) -> int | None:
        window = self._windows.get(source_id)
        return None if window is None else window.highest

    def export_state(self) -> dict[str, tuple[int, int]]:
        """Serialisable state for persistence across reboots."""
        return {sid.hex(): (w.highest, w.bitmap) for sid, w in self._windows.items()}

    @classmethod
    def from_state(
        cls, state: dict[str, tuple[int, int]], window_size: int = DEFAULT_WINDOW
    ) -> ReplayGuard:
        guard = cls(window_size=window_size)
        guard._windows = {
            bytes.fromhex(sid): _SourceWindow(highest=h, bitmap=b) for sid, (h, b) in state.items()
        }
        return guard


class SequenceCounter:
    """Monotonic outbound sequence counter for this device.

    Persisted after every increment.  On restore the counter jumps forward by
    ``reboot_gap`` so that any sequence numbers issued but not yet flushed to
    storage before a crash are never reused - reuse would make our own frames
    look like replays to every peer that already saw them.
    """

    __slots__ = ("_reboot_gap", "_value")

    def __init__(self, value: int = 0, reboot_gap: int = 16) -> None:
        self._value = value
        self._reboot_gap = reboot_gap

    @classmethod
    def restore(cls, persisted_value: int, reboot_gap: int = 16) -> SequenceCounter:
        return cls(value=persisted_value + reboot_gap, reboot_gap=reboot_gap)

    @property
    def value(self) -> int:
        return self._value

    def next(self) -> int:
        self._value = (self._value + 1) & 0xFFFFFFFF
        return self._value
