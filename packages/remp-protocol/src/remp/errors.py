"""Exception hierarchy for the REMP codec.

Every decode failure raises a subclass of :class:`RempError` so that callers can
distinguish "this is not a REMP frame at all" (drop silently, it may belong to
another application sharing the radio) from "this is a corrupt REMP frame"
(count it, it indicates a link problem).
"""

from __future__ import annotations


class RempError(Exception):
    """Base class for all REMP protocol errors."""


class DecodeError(RempError):
    """The byte string is malformed and cannot be decoded."""


class UnsupportedVersionError(DecodeError):
    """The frame declares a protocol version this implementation cannot parse."""

    def __init__(self, version: int) -> None:
        super().__init__(f"unsupported REMP protocol version: {version}")
        self.version = version


class ChecksumError(DecodeError):
    """The trailing CRC-16 does not match the frame body."""


class EncodeError(RempError):
    """The frame cannot be encoded (field out of range, payload too large, ...)."""


class FrameTooLargeError(EncodeError):
    """The encoded frame exceeds :data:`remp.constants.MAX_FRAME_SIZE`."""
