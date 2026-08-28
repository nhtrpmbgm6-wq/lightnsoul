"""Exercise the serial link against a real pseudo-terminal.

Why this exists
---------------
``SerialCompanionLink`` and ``SerialFrameDecoder`` are what a gateway uses to
talk to a companion radio over USB - the recommended path for bring-up, because
one unknown is easier to debug than two. Until this file, neither had ever
*executed*: they were written from the specification, reviewed, and covered only
by tests that used the in-process simulator, which bypasses framing entirely.

Code that has never run is where a wrong await, a wrong delimiter or an
off-by-one in a length prefix lives, and a bench with a radio on it is an
expensive place to discover one. So these tests open a real pty pair, put a
MeshCore radio speaking real ``>``/``<`` serial framing on one end, and drive
the production link from the other.

They are skipped where pyserial-asyncio or pty support is unavailable, which
keeps them honest rather than silently passing.
"""

from __future__ import annotations

import asyncio
import os
import struct
import sys

import pytest
from meshcore_adapter import protocol as mc
from meshcore_adapter.companion import CompanionClient
from meshcore_adapter.link import SerialCompanionLink

pytest.importorskip("serial_asyncio", reason="pyserial-asyncio is not installed")
if sys.platform == "win32":  # pragma: no cover - platform dependent
    pytest.skip("pty is POSIX only", allow_module_level=True)

import pty
import tty


class FakeRadioOverPty:
    """A MeshCore companion radio on the far end of a pseudo-terminal.

    It speaks the documented serial framing - inbound frames prefixed with
    ``'<'`` and a little-endian uint16 length - and answers the handshake. The
    point is not to model the firmware; it is to make the *framing* real, so
    that the decoder and the link are exercised rather than bypassed.
    """

    def __init__(self) -> None:
        self.controller_fd, self.device_fd = pty.openpty()
        # Raw mode on both ends, or the terminal line discipline mangles the
        # traffic: 0x0A inside a binary frame becomes CR LF under ONLCR, and
        # echo feeds our own writes back at us. pyserial already opens the
        # device side raw; this is the harness holding up its half.
        for fd in (self.controller_fd, self.device_fd):
            tty.setraw(fd)
        self.device_path = os.ttyname(self.device_fd)
        self.received_frames: list[bytes] = []
        self._buffer = bytearray()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        os.set_blocking(self.controller_fd, False)
        loop.add_reader(self.controller_fd, self._on_readable)
        self._task = None

    async def stop(self) -> None:
        with __import__("contextlib").suppress(Exception):
            asyncio.get_running_loop().remove_reader(self.controller_fd)
        for fd in (self.controller_fd, self.device_fd):
            with __import__("contextlib").suppress(OSError):
                os.close(fd)

    def _on_readable(self) -> None:
        try:
            self._buffer.extend(os.read(self.controller_fd, 4096))
        except (BlockingIOError, OSError):
            return
        # Outbound framing from the app: '>' + uint16 LE length + frame.
        while len(self._buffer) >= 3:
            if self._buffer[0] != mc.SERIAL_OUTBOUND_PREFIX:
                del self._buffer[:1]
                continue
            (length,) = struct.unpack_from("<H", self._buffer, 1)
            if len(self._buffer) < 3 + length:
                return
            frame = bytes(self._buffer[3 : 3 + length])
            del self._buffer[: 3 + length]
            self.received_frames.append(frame)
            for reply in self._respond(frame):
                self.write_frame(reply)

    def _respond(self, frame: bytes) -> list[bytes]:
        code = frame[0]
        if code == mc.Command.APP_START:
            return [bytes([mc.Response.SELF_INFO])]
        if code == mc.Command.DEVICE_QUERY:
            return [
                bytes([mc.Response.DEVICE_INFO, 13, 175, 40])
                + struct.pack("<I", 123456)
                + b"pty-build".ljust(12, b"\x00")
                + b"SenseCAP T1000-E".ljust(40, b"\x00")
                + b"v1.17.1".ljust(20, b"\x00")
            ]
        if code == mc.Command.GET_BATTERY:
            return [bytes([mc.Response.BATTERY]) + struct.pack("<HII", 4010, 64, 4096)]
        if code == mc.Command.GET_CHANNEL:
            index = frame[1]
            return [
                bytes([mc.Response.CHANNEL_INFO, index])
                + (b"public" if index == 0 else b"").ljust(32, b"\x00")
                + bytes(16)
            ]
        if code == mc.Command.SET_CHANNEL:
            return [bytes([mc.Response.OK])]
        if code == mc.Command.SEND_CHANNEL_DATA:
            return [bytes([mc.Response.OK])]
        if code == mc.Command.SYNC_NEXT_MESSAGE:
            return [bytes([mc.Response.NO_MORE_MSGS])]
        return [bytes([mc.Response.ERROR, mc.ErrorCode.UNSUPPORTED_COMMAND])]

    def write_frame(self, frame: bytes) -> None:
        os.write(
            self.controller_fd,
            bytes([mc.SERIAL_INBOUND_PREFIX]) + struct.pack("<H", len(frame)) + frame,
        )

    def write_raw(self, data: bytes) -> None:
        """Write bytes straight to the line, framing and all - for noise tests."""
        os.write(self.controller_fd, data)


@pytest.fixture
async def radio():
    device = FakeRadioOverPty()
    await device.start()
    try:
        yield device
    finally:
        await device.stop()


async def test_the_serial_link_completes_the_documented_handshake(radio) -> None:
    """The first time this code has ever run against real serial framing."""
    client = CompanionClient(SerialCompanionLink(radio.device_path))
    try:
        assert await client.connect(), client.last_error
        assert client.device_info is not None
        assert client.device_info.model == "SenseCAP T1000-E"
        assert client.device_info.version == "v1.17.1"
        assert client.device_info.firmware_version == 13
        # Byte 3 of DEVICE_INFO: this radio has 40 slots, not the documented 8.
        assert client.device_info.max_channels == 40
        assert client.channel_capacity == 40
        assert client.battery is not None
        assert client.battery.millivolts == 4010
    finally:
        await client.disconnect()


async def test_commands_are_framed_the_way_the_specification_says(radio) -> None:
    client = CompanionClient(SerialCompanionLink(radio.device_path))
    try:
        await client.connect()
        assert radio.received_frames[0][0] == mc.Command.APP_START
        assert radio.received_frames[0][1:8] == bytes(7)  # 7 reserved bytes
        assert radio.received_frames[1] == bytes([mc.Command.DEVICE_QUERY, 0x03])
    finally:
        await client.disconnect()


async def test_a_datagram_survives_the_serial_round_trip(radio) -> None:
    client = CompanionClient(SerialCompanionLink(radio.device_path))
    try:
        await client.connect()
        payload = bytes(range(140))
        assert await client.send_channel_data(1, 0xFF10, payload)
        sent = [f for f in radio.received_frames if f[0] == mc.Command.SEND_CHANNEL_DATA]
        assert sent, "the radio never saw the datagram"
        # code, channel, path_len, data_type LE, payload
        assert sent[-1][1] == 1
        assert sent[-1][2] == mc.PATH_FLOOD
        assert struct.unpack_from("<H", sent[-1], 3)[0] == 0xFF10
        assert sent[-1][5:] == payload
    finally:
        await client.disconnect()


async def test_an_inbound_datagram_is_decoded_off_the_wire(radio) -> None:
    """The receive path, through real framing rather than a direct call."""
    client = CompanionClient(SerialCompanionLink(radio.device_path))
    seen: list[object] = []
    client.on_event(lambda event: _record(seen, event))
    try:
        await client.connect()
        payload = b"\xde\xad\xbe\xef"
        radio.write_frame(
            bytes([mc.Response.CHANNEL_DATA_RECV, 40, 0, 0, 1, mc.PATH_FLOOD])
            + struct.pack("<H", 0xFF10)
            + bytes([len(payload)])
            + payload
        )
        for _ in range(50):
            await asyncio.sleep(0.02)
            if any(isinstance(e, mc.ChannelData) for e in seen):
                break
        data = next(e for e in seen if isinstance(e, mc.ChannelData))
        assert data.payload == payload
        assert data.data_type == 0xFF10
        assert data.snr_db == 10.0
    finally:
        await client.disconnect()


async def _record(sink: list[object], event: object) -> None:
    sink.append(event)


async def test_line_noise_does_not_desynchronise_the_link(radio) -> None:
    """A USB cable in a field deployment will produce garbage. Resynchronise."""
    client = CompanionClient(SerialCompanionLink(radio.device_path))
    seen: list[object] = []
    client.on_event(lambda event: _record(seen, event))
    try:
        await client.connect()
        radio.write_raw(b"\x00\xff\xff garbage on the line \x01\x02")
        radio.write_frame(bytes([mc.Response.BATTERY]) + struct.pack("<HII", 3900, 1, 2))
        for _ in range(50):
            await asyncio.sleep(0.02)
            if any(isinstance(e, mc.BatteryInfo) for e in seen):
                break
        assert any(isinstance(e, mc.BatteryInfo) for e in seen), (
            "the link never recovered from line noise"
        )
    finally:
        await client.disconnect()


def test_the_decoder_reassembles_a_frame_split_across_reads() -> None:
    """Serial delivers a byte stream, so a frame arrives in pieces.

    Tested at the decoder rather than over the pty: driving a pty one byte at a
    time lets the client's own drain loop splice a complete reply into the
    middle of the partial frame, which no decoder could recover from and which
    real firmware never does - it writes whole frames. The unit under test here
    is the reassembly, so test the reassembly.
    """
    decoder = mc.SerialFrameDecoder()
    body = bytes([mc.Response.BATTERY]) + struct.pack("<HII", 3850, 1, 2)
    wire = bytes([mc.SERIAL_INBOUND_PREFIX]) + struct.pack("<H", len(body)) + body

    frames: list[bytes] = []
    for index in range(len(wire)):
        frames += decoder.feed(wire[index : index + 1])
    assert frames == [body]
    assert decoder.resyncs == 0


async def test_a_large_frame_spanning_several_reads_arrives_intact(radio) -> None:
    """A fragmented REMP frame is bigger than one serial read; prove it survives."""
    client = CompanionClient(SerialCompanionLink(radio.device_path))
    seen: list[object] = []
    client.on_event(lambda event: _record(seen, event))
    try:
        await client.connect()
        payload = bytes((index * 7 + 3) % 251 for index in range(200))
        radio.write_frame(
            bytes([mc.Response.CHANNEL_DATA_RECV, 0, 0, 0, 1, mc.PATH_FLOOD])
            + struct.pack("<H", 0xFF10)
            + bytes([len(payload) & 0xFF])
            + payload[:255]
        )
        for _ in range(50):
            await asyncio.sleep(0.02)
            if any(isinstance(e, mc.ChannelData) for e in seen):
                break
        data = next(e for e in seen if isinstance(e, mc.ChannelData))
        assert data.payload == payload
    finally:
        await client.disconnect()


async def test_a_missing_device_is_reported_not_raised() -> None:
    client = CompanionClient(SerialCompanionLink("/dev/definitely-not-a-radio"))
    assert not await client.connect()
    assert client.last_error
