"""MeshCore Companion Protocol codec.

Source of truth
---------------
Everything in this module is transcribed from the official specification at
``meshcore-dev/MeshCore``:

* ``docs/companion_protocol.md`` (retrieved 2026-08-27). **Do not trust that
  document's own "Last Updated" line** - it read 2026-03-08 while the file had
  in fact been changed on 2026-07-27, and the document warns that "some
  information may be inaccurate".
* The firmware itself, ``examples/companion_radio/MyMesh.cpp``, which is the
  authority. ``tools/verify_meshcore_constants.py`` compares every constant
  below against it and fails on any disagreement.
* ``docs/number_allocations.md`` for the ``data_type`` registry.

No undocumented command codes, characteristics or behaviours are used.  Where
the specification is explicit that a field is reserved or that clients must
ignore it, this codec does exactly that.  Anything the specification does not
cover is *not* guessed at - see ``docs/research/PHASE0-DECISIONS.md``.

Transport framing
-----------------
Over BLE, one GATT characteristic write or notification is exactly one protocol
frame; there is no additional framing, because the BLE link layer already
provides integrity and message boundaries.  Over USB/serial the specification
adds a delimiter and a little-endian length, handled by
:func:`encode_serial_frame` / :class:`SerialFrameDecoder`.
"""

from __future__ import annotations

import dataclasses
import enum
import struct

#: Nordic UART Service UUIDs, as used by MeshCore Companion firmware.
SERVICE_UUID = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
RX_CHARACTERISTIC_UUID = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
"""App writes commands here."""
TX_CHARACTERISTIC_UUID = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"
"""Firmware notifies responses here."""

#: The specification recommends requesting a 512-byte MTU so that 50-byte
#: commands such as SET_CHANNEL fit in one write.
PREFERRED_MTU = 512

#: MAX_CHANNEL_DATA_LENGTH: the largest GRP_DATA payload a companion radio will
#: accept, defined by the firmware as ``MAX_FRAME_SIZE - 9``.
#:
#: The protocol document states 163 (a 172-byte frame). Firmware v1.17.1 defines
#: ``MAX_FRAME_SIZE 176`` - "+4 for transport codes (region scoping)" - which
#: makes the current limit 167. The document is behind the firmware here, which
#: is the second place its staleness has shown (see the module docstring).
#:
#: We stay at 163 deliberately. It is the conservative value, it is what the
#: *published* specification says, and a radio running older firmware will
#: enforce it. Sending 167 would work on current firmware and be rejected with
#: ERR_CODE_ILLEGAL_ARG on anything older - four payload bytes are not worth a
#: failure mode that only appears on the oldest device in a deployment.
#:
#: ``tools/verify_meshcore_constants.py`` checks this against the firmware and
#: fails if we ever exceed it.
MAX_CHANNEL_DATA_LENGTH = 163

#: Path length sentinel.  Its meaning is *inverted* between directions, which is
#: an easy and expensive mistake to make:
#:   on send    0xFF means "flood the network";
#:   on receive 0xFF means "this arrived by a direct route".
PATH_FLOOD = 0xFF

#: Serial framing delimiters.
SERIAL_OUTBOUND_PREFIX = 0x3E  # '>' app -> firmware
SERIAL_INBOUND_PREFIX = 0x3C  # '<' firmware -> app

#: MeshCore text messages are capped at 133 characters by the specification.
MAX_TEXT_MESSAGE_CHARS = 133


class Command(enum.IntEnum):
    """Command codes written to the RX characteristic."""

    APP_START = 0x01
    SEND_CHANNEL_MESSAGE = 0x03
    SYNC_NEXT_MESSAGE = 0x0A
    GET_BATTERY = 0x14
    DEVICE_QUERY = 0x16
    GET_CHANNEL = 0x1F
    SET_CHANNEL = 0x20
    SEND_CHANNEL_DATA = 0x3E


class Response(enum.IntEnum):
    """Response and push codes received on the TX characteristic.

    The firmware splits these into ``RESP_CODE_*`` (replies to a command) and
    ``PUSH_CODE_*`` (asynchronous notifications); the byte values are
    authoritative and shared, so they live in one enumeration here.
    """

    OK = 0x00
    ERROR = 0x01
    CONTACT_START = 0x02
    CONTACT = 0x03
    CONTACT_END = 0x04
    SELF_INFO = 0x05
    MSG_SENT = 0x06
    CONTACT_MSG_RECV = 0x07
    CHANNEL_MSG_RECV = 0x08
    CURRENT_TIME = 0x09
    NO_MORE_MSGS = 0x0A
    BATTERY = 0x0C
    DEVICE_INFO = 0x0D
    CONTACT_MSG_RECV_V3 = 0x10
    CHANNEL_MSG_RECV_V3 = 0x11
    CHANNEL_INFO = 0x12
    CHANNEL_DATA_RECV = 0x1B

    # Push codes.  Every value the firmware can push is listed, including the
    # ones this adapter does not act on, because an unrecognised code is
    # otherwise counted as an unparsable frame - which on a healthy radio makes
    # the link look like it is corrupting data.  The names follow the firmware's
    # own ``PUSH_CODE_*`` defines in examples/companion_radio/MyMesh.cpp, cross
    # checked by tools/verify_meshcore_constants.py.
    ADVERTISEMENT = 0x80
    PATH_UPDATED = 0x81
    ACK = 0x82
    """The firmware calls this PUSH_CODE_SEND_CONFIRMED."""
    MESSAGES_WAITING = 0x83
    RAW_DATA = 0x84
    LOGIN_SUCCESS = 0x85
    LOGIN_FAIL = 0x86
    STATUS_RESPONSE = 0x87
    LOG_DATA = 0x88
    TRACE_DATA = 0x89
    NEW_ADVERT = 0x8A
    TELEMETRY_RESPONSE = 0x8B
    BINARY_RESPONSE = 0x8C
    PATH_DISCOVERY_RESPONSE = 0x8D
    CONTROL_DATA = 0x8E
    CONTACT_DELETED = 0x8F
    CONTACTS_FULL = 0x90


class ErrorCode(enum.IntEnum):
    """Byte 1 of a ``PACKET_ERROR`` frame."""

    UNSUPPORTED_COMMAND = 1
    NOT_FOUND = 2
    TABLE_FULL = 3
    BAD_STATE = 4
    FILE_IO_ERROR = 5
    ILLEGAL_ARG = 6


ERROR_DESCRIPTIONS: dict[int, str] = {
    ErrorCode.UNSUPPORTED_COMMAND: "unknown or unsupported command",
    ErrorCode.NOT_FOUND: "target not found (channel, contact or message)",
    ErrorCode.TABLE_FULL: "queue or table is full; retry later",
    ErrorCode.BAD_STATE: "device is in the wrong state for this operation",
    ErrorCode.FILE_IO_ERROR: "storage I/O failure",
    ErrorCode.ILLEGAL_ARG: "invalid argument (length, range or reserved field)",
}


class MeshCoreProtocolError(Exception):
    """A frame from the device could not be parsed, or the device reported an error."""


class MeshCoreDeviceError(MeshCoreProtocolError):
    """The device replied with ``PACKET_ERROR``."""

    def __init__(self, code: int) -> None:
        description = ERROR_DESCRIPTIONS.get(code, f"unknown error code {code}")
        super().__init__(f"MeshCore device error {code}: {description}")
        self.code = code


# --------------------------------------------------------------- commands ---


def build_app_start(app_name: str = "remp") -> bytes:
    """``CMD_APP_START``: 1 byte code, 7 reserved bytes, then the app name."""
    return bytes([Command.APP_START]) + bytes(7) + app_name.encode("utf-8")


def build_device_query() -> bytes:
    """``CMD_DEVICE_QUERY``.  The 0x03 argument is the documented literal."""
    return bytes([Command.DEVICE_QUERY, 0x03])


def build_get_battery() -> bytes:
    return bytes([Command.GET_BATTERY])


def build_sync_next_message() -> bytes:
    return bytes([Command.SYNC_NEXT_MESSAGE])


def build_get_channel(index: int) -> bytes:
    _check_channel(index)
    return bytes([Command.GET_CHANNEL, index])


def build_set_channel(index: int, name: str, secret: bytes) -> bytes:
    """``CMD_SET_CHANNEL``: index, 32-byte null-padded name, 16-byte secret."""
    _check_channel(index)
    if len(secret) != 16:
        raise MeshCoreProtocolError(
            f"channel secret must be 16 bytes; the 32-byte variant is documented as "
            f"unsupported and returns PACKET_ERROR (got {len(secret)})"
        )
    encoded = name.encode("utf-8")
    if len(encoded) > 32:
        raise MeshCoreProtocolError(f"channel name is {len(encoded)} bytes, maximum is 32")
    return bytes([Command.SET_CHANNEL, index]) + encoded.ljust(32, b"\x00") + secret


def build_send_channel_message(index: int, text: str, timestamp: int) -> bytes:
    """``CMD_SEND_CHANNEL_MESSAGE``: 0x00 marker, channel, uint32 LE time, text."""
    _check_channel(index)
    if len(text) > MAX_TEXT_MESSAGE_CHARS:
        raise MeshCoreProtocolError(
            f"MeshCore text messages are limited to {MAX_TEXT_MESSAGE_CHARS} characters; "
            f"split longer text into chunks"
        )
    return (
        bytes([Command.SEND_CHANNEL_MESSAGE, 0x00, index])
        + struct.pack("<I", timestamp & 0xFFFFFFFF)
        + text.encode("utf-8")
    )


def build_send_channel_data(
    index: int, data_type: int, payload: bytes, path: bytes | None = None
) -> bytes:
    """``CMD_SEND_CHANNEL_DATA``: the binary datagram REMP rides on.

    ``path=None`` floods (``path_len = 0xFF``); passing an explicit path sends
    by that direct route.  ``data_type`` 0x0000 is reserved and rejected by the
    firmware.
    """
    _check_channel(index)
    if data_type == 0x0000:
        raise MeshCoreProtocolError("data_type 0x0000 is DATA_TYPE_RESERVED and is rejected")
    if not 0 <= data_type <= 0xFFFF:
        raise MeshCoreProtocolError(f"data_type must be a uint16, got {data_type}")
    if len(payload) > MAX_CHANNEL_DATA_LENGTH:
        raise MeshCoreProtocolError(
            f"payload is {len(payload)} bytes; MAX_CHANNEL_DATA_LENGTH is "
            f"{MAX_CHANNEL_DATA_LENGTH}. Fragment before calling this."
        )
    if path is None:
        head = bytes([Command.SEND_CHANNEL_DATA, index, PATH_FLOOD])
    else:
        if len(path) >= PATH_FLOOD:
            raise MeshCoreProtocolError("path is too long")
        head = bytes([Command.SEND_CHANNEL_DATA, index, len(path)]) + path
    return head + struct.pack("<H", data_type) + payload


#: The protocol document describes channel indices as "0-7". That is the
#: documented minimum, not the limit: the channel index is a uint8 on the wire,
#: and firmware builds set their own ``MAX_GROUP_CHANNELS`` - a SenseCAP T1000-E
#: companion build reports **40**. The device tells you its real maximum in byte
#: 3 of DEVICE_INFO, so the codec validates only what the wire format can carry
#: and :class:`~meshcore_adapter.companion.CompanionClient` enforces the number
#: the device actually reported.
#:
#: Hard-coding 8 here would have made this adapter refuse 32 usable slots on a
#: T1000-E, and fail outright on a radio whose first eight slots were already
#: configured by its owner's app.
MAX_CHANNEL_INDEX = 255

#: What the specification guarantees on any conforming device.
DOCUMENTED_MIN_CHANNELS = 8


def _check_channel(index: int) -> None:
    if not 0 <= index <= MAX_CHANNEL_INDEX:
        raise MeshCoreProtocolError(
            f"channel index must fit a byte (0-{MAX_CHANNEL_INDEX}), got {index}"
        )


# -------------------------------------------------------------- responses ---


@dataclasses.dataclass(frozen=True, slots=True)
class DeviceInfo:
    """Parsed ``PACKET_DEVICE_INFO``."""

    firmware_version: int
    max_contacts: int = 0
    max_channels: int = 0
    ble_pin: int = 0
    firmware_build: str = ""
    model: str = ""
    version: str = ""


@dataclasses.dataclass(frozen=True, slots=True)
class BatteryInfo:
    """Parsed ``PACKET_BATTERY``."""

    millivolts: int
    used_storage_kb: int = 0
    total_storage_kb: int = 0

    @property
    def approximate_percent(self) -> int | None:
        """Very rough state of charge for a single-cell LiPo.

        Deliberately labelled *approximate*: the firmware reports volts, and
        volts are a poor proxy for charge under load.  The dashboard shows this
        as a coarse indicator, never as a number an operator should plan around.
        """
        if self.millivolts <= 0:
            return None
        fraction = (self.millivolts - 3300) / (4200 - 3300)
        return max(0, min(100, round(fraction * 100)))


@dataclasses.dataclass(frozen=True, slots=True)
class ChannelInfo:
    index: int
    name: str
    secret: bytes


@dataclasses.dataclass(frozen=True, slots=True)
class ChannelMessage:
    channel_index: int
    text: str
    timestamp: int
    path_len: int
    text_type: int
    snr_db: float | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class ContactMessage:
    pubkey_prefix: bytes
    text: str
    timestamp: int
    path_len: int
    text_type: int
    snr_db: float | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class ChannelData:
    """Parsed ``PACKET_CHANNEL_DATA_RECV`` - how a REMP frame arrives."""

    channel_index: int
    data_type: int
    payload: bytes
    path_len: int
    snr_db: float


@dataclasses.dataclass(frozen=True, slots=True)
class RawResponse:
    """A response this codec recognises by code but does not parse further."""

    code: int
    data: bytes


def _decode_snr(raw: int) -> float:
    """SNR is a signed int8 scaled by 4."""
    return (raw - 256 if raw >= 128 else raw) / 4.0


def _decode_cstring(data: bytes) -> str:
    return data.split(b"\x00", 1)[0].decode("utf-8", errors="replace").strip()


def parse_response(data: bytes) -> object:
    """Parse one frame from the TX characteristic.

    Returns a typed object for the codes this adapter needs, a
    :class:`RawResponse` for recognised codes it does not interpret, and raises
    :class:`MeshCoreProtocolError` for a frame that is truncated or unknown.
    """
    if not data:
        raise MeshCoreProtocolError("empty response frame")
    code = data[0]

    if code == Response.OK:
        return RawResponse(code, data[1:])
    if code == Response.ERROR:
        raise MeshCoreDeviceError(data[1] if len(data) > 1 else 0)
    if code == Response.DEVICE_INFO:
        return _parse_device_info(data)
    if code == Response.BATTERY:
        return _parse_battery(data)
    if code == Response.CHANNEL_INFO:
        return _parse_channel_info(data)
    if code in (Response.CHANNEL_MSG_RECV, Response.CHANNEL_MSG_RECV_V3):
        return _parse_channel_message(data)
    if code in (Response.CONTACT_MSG_RECV, Response.CONTACT_MSG_RECV_V3):
        return _parse_contact_message(data)
    if code == Response.CHANNEL_DATA_RECV:
        return _parse_channel_data(data)
    if code in {r.value for r in Response}:
        return RawResponse(code, data[1:])
    raise MeshCoreProtocolError(f"unknown response code {code:#04x}")


def _parse_device_info(data: bytes) -> DeviceInfo:
    if len(data) < 2:
        raise MeshCoreProtocolError("truncated DEVICE_INFO")
    firmware_version = data[1]
    if firmware_version < 3 or len(data) < 80:
        return DeviceInfo(firmware_version=firmware_version)
    return DeviceInfo(
        firmware_version=firmware_version,
        max_contacts=data[2] * 2,
        max_channels=data[3],
        ble_pin=struct.unpack_from("<I", data, 4)[0],
        firmware_build=_decode_cstring(data[8:20]),
        model=_decode_cstring(data[20:60]),
        version=_decode_cstring(data[60:80]),
    )


def _parse_battery(data: bytes) -> BatteryInfo:
    if len(data) < 3:
        raise MeshCoreProtocolError("truncated BATTERY")
    millivolts = struct.unpack_from("<H", data, 1)[0]
    if len(data) >= 11:
        used, total = struct.unpack_from("<II", data, 3)
        return BatteryInfo(millivolts=millivolts, used_storage_kb=used, total_storage_kb=total)
    return BatteryInfo(millivolts=millivolts)


def _parse_channel_info(data: bytes) -> ChannelInfo:
    if len(data) < 50:
        raise MeshCoreProtocolError("truncated CHANNEL_INFO")
    return ChannelInfo(index=data[1], name=_decode_cstring(data[2:34]), secret=data[34:50])


def _parse_channel_message(data: bytes) -> ChannelMessage:
    offset = 1
    snr: float | None = None
    if data[0] == Response.CHANNEL_MSG_RECV_V3:
        if len(data) < 11:
            raise MeshCoreProtocolError("truncated CHANNEL_MSG_RECV_V3")
        snr = _decode_snr(data[1])
        offset = 4  # SNR + 2 reserved bytes
    if len(data) < offset + 7:
        raise MeshCoreProtocolError("truncated CHANNEL_MSG_RECV")
    return ChannelMessage(
        channel_index=data[offset],
        path_len=data[offset + 1],
        text_type=data[offset + 2],
        timestamp=struct.unpack_from("<I", data, offset + 3)[0],
        text=data[offset + 7 :].decode("utf-8", errors="replace"),
        snr_db=snr,
    )


def _parse_contact_message(data: bytes) -> ContactMessage:
    offset = 1
    snr: float | None = None
    if data[0] == Response.CONTACT_MSG_RECV_V3:
        if len(data) < 20:
            raise MeshCoreProtocolError("truncated CONTACT_MSG_RECV_V3")
        snr = _decode_snr(data[1])
        offset = 4
    if len(data) < offset + 12:
        raise MeshCoreProtocolError("truncated CONTACT_MSG_RECV")
    pubkey_prefix = data[offset : offset + 6]
    path_len = data[offset + 6]
    text_type = data[offset + 7]
    timestamp = struct.unpack_from("<I", data, offset + 8)[0]
    text_offset = offset + 12
    if text_type == 2:
        text_offset += 4  # 4-byte signature, present only for txt_type 2
    return ContactMessage(
        pubkey_prefix=pubkey_prefix,
        path_len=path_len,
        text_type=text_type,
        timestamp=timestamp,
        text=data[text_offset:].decode("utf-8", errors="replace"),
        snr_db=snr,
    )


def _parse_channel_data(data: bytes) -> ChannelData:
    """Parse ``PACKET_CHANNEL_DATA_RECV`` (0x1B).

    Note the documented quirk: *no path bytes follow* on receive regardless of
    ``path_len``; only the encoded length field is reported.
    """
    if len(data) < 9:
        raise MeshCoreProtocolError("truncated CHANNEL_DATA_RECV")
    snr = _decode_snr(data[1])
    channel_index = data[4]
    path_len = data[5]
    data_type = struct.unpack_from("<H", data, 6)[0]
    length = data[8]
    if 9 + length > len(data):
        raise MeshCoreProtocolError(
            f"CHANNEL_DATA_RECV claims {length} payload bytes but the frame holds {len(data) - 9}"
        )
    return ChannelData(
        channel_index=channel_index,
        data_type=data_type,
        payload=data[9 : 9 + length],
        path_len=path_len,
        snr_db=snr,
    )


# ----------------------------------------------------------- serial framing ---


def encode_serial_frame(frame: bytes) -> bytes:
    """Wrap a command for the USB/serial interface: ``'>' + uint16 LE + frame``."""
    return bytes([SERIAL_OUTBOUND_PREFIX]) + struct.pack("<H", len(frame)) + frame


class SerialFrameDecoder:
    """Incremental decoder for the ``'<' + uint16 LE + frame`` inbound framing.

    Serial delivers a byte stream with no message boundaries, so this must cope
    with a frame split across reads and with resynchronising after line noise.
    """

    #: Bound on a declared frame length.  A byte-stream desync can present an
    #: arbitrary uint16; refusing to buffer more than this stops a garbled link
    #: from consuming memory.
    MAX_FRAME = 4096

    def __init__(self) -> None:
        self._buffer = bytearray()
        self.resyncs = 0

    def feed(self, chunk: bytes) -> list[bytes]:
        """Add bytes and return every complete frame now available."""
        self._buffer.extend(chunk)
        frames: list[bytes] = []
        while True:
            start = self._buffer.find(bytes([SERIAL_INBOUND_PREFIX]))
            if start == -1:
                # Nothing usable; keep only a byte in case a prefix straddles reads.
                if self._buffer:
                    self.resyncs += 1
                self._buffer.clear()
                return frames
            if start > 0:
                del self._buffer[:start]
                self.resyncs += 1
            if len(self._buffer) < 3:
                return frames
            (length,) = struct.unpack_from("<H", self._buffer, 1)
            if length > self.MAX_FRAME:
                del self._buffer[:1]  # bogus length: skip the prefix and resync
                self.resyncs += 1
                continue
            if len(self._buffer) < 3 + length:
                return frames
            frames.append(bytes(self._buffer[3 : 3 + length]))
            del self._buffer[: 3 + length]
