"""MeshCore adapter tests: codec conformance, client behaviour, transport."""

from __future__ import annotations

import struct

import meshcore_adapter as mca
import pytest
from meshcore_adapter import protocol as mc
from meshcore_adapter.companion import CompanionClient
from meshcore_adapter.link import SimulatedCompanionLink
from meshcore_adapter.transport import MeshCoreBLETransport
from remp import Category, Frame, MessageType, Priority
from remp.constants import MESHCORE_DATA_TYPE_REMP, REMP_EPOCH
from remp_crypto import DeviceIdentity
from transport_core import Reachability, TransportKind, TransportStatus

# ------------------------------------------------- specification conformance --


def test_service_uuids_match_the_specification() -> None:
    """Nordic UART Service UUIDs from MeshCore/docs/companion_protocol.md."""
    assert mca.SERVICE_UUID == "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
    assert mca.RX_CHARACTERISTIC_UUID == "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
    assert mca.TX_CHARACTERISTIC_UUID == "6e400003-b5a3-f393-e0a9-e50e24dcca9e"


def test_app_start_matches_the_documented_example() -> None:
    """Spec example: ``01 00 00 00 00 00 00 00`` + app name."""
    frame = mc.build_app_start("mccli")
    assert frame == bytes.fromhex("01000000000000006d63636c69")


def test_device_query_matches_the_documented_example() -> None:
    assert mc.build_device_query() == bytes.fromhex("1603")


def test_get_channel_matches_the_documented_example() -> None:
    assert mc.build_get_channel(1) == bytes.fromhex("1f01")


def test_send_channel_message_matches_the_documented_example() -> None:
    """Spec example: 'Hello' to channel 1 at timestamp 1234567890."""
    assert mc.build_send_channel_message(1, "Hello", 1234567890) == bytes.fromhex(
        "030001d2029649" + "48656c6c6f"
    )


def test_send_channel_data_flood_matches_the_documented_example() -> None:
    """Spec example: flood, DATA_TYPE_DEV, payload A1 B2 C3, channel 1."""
    assert mc.build_send_channel_data(1, 0xFFFF, bytes.fromhex("a1b2c3")) == bytes.fromhex(
        "3e01ffffffa1b2c3"
    )


def test_set_channel_is_fifty_bytes() -> None:
    frame = mc.build_set_channel(1, "REMP", b"\x11" * 16)
    assert len(frame) == 50
    assert frame[0] == 0x20
    assert frame[2:6] == b"REMP"
    assert frame[34:50] == b"\x11" * 16


def test_set_channel_rejects_a_thirty_two_byte_secret() -> None:
    """The spec states the 32-byte variant is unsupported and errors."""
    with pytest.raises(mc.MeshCoreProtocolError, match="16 bytes"):
        mc.build_set_channel(1, "REMP", b"\x11" * 32)


def test_channel_index_is_validated_against_the_wire_format_not_a_guess() -> None:
    """A channel index is a uint8; the device reports its own real maximum.

    Hard-coding "0-7" from the document would refuse 32 usable slots on a
    SenseCAP T1000-E, whose companion build reports 40 channels.
    """
    mc.build_get_channel(9)  # legal on a radio with more than 8 slots
    mc.build_get_channel(39)  # a T1000-E has 40
    with pytest.raises(mc.MeshCoreProtocolError, match="fit a byte"):
        mc.build_get_channel(256)
    with pytest.raises(mc.MeshCoreProtocolError, match="fit a byte"):
        mc.build_get_channel(-1)


def test_reserved_data_type_is_rejected() -> None:
    with pytest.raises(mc.MeshCoreProtocolError, match="DATA_TYPE_RESERVED"):
        mc.build_send_channel_data(1, 0x0000, b"x")


def test_oversized_datagram_is_rejected_before_transmission() -> None:
    with pytest.raises(mc.MeshCoreProtocolError, match="MAX_CHANNEL_DATA_LENGTH"):
        mc.build_send_channel_data(1, 0xFF10, b"x" * 164)


def test_text_message_length_limit_is_enforced() -> None:
    with pytest.raises(mc.MeshCoreProtocolError, match="133"):
        mc.build_send_channel_message(0, "x" * 134, 0)


# ------------------------------------------------------------ response parsing --


def test_parse_error_raises_with_the_documented_meaning() -> None:
    with pytest.raises(mc.MeshCoreDeviceError, match="queue or table is full") as excinfo:
        mc.parse_response(bytes([0x01, 3]))
    assert excinfo.value.code == mc.ErrorCode.TABLE_FULL


def test_parse_device_info() -> None:
    frame = (
        bytes([0x0D, 10, 25, 8])
        + struct.pack("<I", 123456)
        + b"build123".ljust(12, b"\x00")
        + b"Heltec V3".ljust(40, b"\x00")
        + b"v1.16.0".ljust(20, b"\x00")
    )
    info = mc.parse_response(frame)
    assert isinstance(info, mc.DeviceInfo)
    assert info.firmware_version == 10
    assert info.max_contacts == 50  # documented as the raw value * 2
    assert info.max_channels == 8
    assert info.ble_pin == 123456
    assert info.model == "Heltec V3"
    assert info.version == "v1.16.0"


def test_parse_old_firmware_device_info_degrades_gracefully() -> None:
    info = mc.parse_response(bytes([0x0D, 2]))
    assert isinstance(info, mc.DeviceInfo)
    assert info.firmware_version == 2
    assert info.model == ""


def test_parse_battery() -> None:
    battery = mc.parse_response(bytes([0x0C]) + struct.pack("<HII", 3900, 100, 4096))
    assert isinstance(battery, mc.BatteryInfo)
    assert battery.millivolts == 3900
    assert battery.total_storage_kb == 4096
    assert battery.approximate_percent == 67


def test_parse_channel_info() -> None:
    frame = bytes([0x12, 2]) + b"noodnet".ljust(32, b"\x00") + b"\xaa" * 16
    info = mc.parse_response(frame)
    assert isinstance(info, mc.ChannelInfo)
    assert (info.index, info.name, info.secret) == (2, "noodnet", b"\xaa" * 16)


def test_parse_channel_message_v3_with_snr() -> None:
    frame = bytes([0x11, 40, 0, 0, 1, 0xFF, 0]) + struct.pack("<I", 1700000000) + b"hallo"
    message = mc.parse_response(frame)
    assert isinstance(message, mc.ChannelMessage)
    assert message.snr_db == 10.0  # 40 / 4
    assert message.channel_index == 1
    assert message.text == "hallo"


def test_parse_channel_message_v1_without_snr() -> None:
    frame = bytes([0x08, 1, 0xFF, 0]) + struct.pack("<I", 1700000000) + b"hoi"
    message = mc.parse_response(frame)
    assert isinstance(message, mc.ChannelMessage)
    assert message.snr_db is None
    assert message.text == "hoi"


def test_parse_contact_message_skips_the_signature_when_present() -> None:
    """txt_type 2 carries a 4-byte signature before the text."""
    base = bytes([0x07]) + b"\x01\x02\x03\x04\x05\x06" + bytes([0xFF, 2])
    frame = base + struct.pack("<I", 1700000000) + b"SIGN" + b"tekst"
    message = mc.parse_response(frame)
    assert isinstance(message, mc.ContactMessage)
    assert message.text == "tekst"
    assert message.pubkey_prefix == b"\x01\x02\x03\x04\x05\x06"


def test_parse_channel_data_recv() -> None:
    payload = b"\xde\xad\xbe\xef"
    frame = (
        bytes([0x1B, 0xF8, 0, 0, 3, 0xFF])
        + struct.pack("<H", 0xFF10)
        + bytes([len(payload)])
        + payload
    )
    data = mc.parse_response(frame)
    assert isinstance(data, mc.ChannelData)
    assert data.channel_index == 3
    assert data.data_type == 0xFF10
    assert data.payload == payload
    assert data.snr_db == -2.0  # 0xF8 = -8, / 4


def test_parse_channel_data_rejects_a_lying_length() -> None:
    frame = bytes([0x1B, 0, 0, 0, 0, 0xFF]) + struct.pack("<H", 1) + bytes([200]) + b"short"
    with pytest.raises(mc.MeshCoreProtocolError, match="claims 200"):
        mc.parse_response(frame)


def test_unknown_response_code_is_reported() -> None:
    with pytest.raises(mc.MeshCoreProtocolError, match="unknown response code"):
        mc.parse_response(bytes([0x7E]))


def test_empty_frame_is_rejected() -> None:
    with pytest.raises(mc.MeshCoreProtocolError):
        mc.parse_response(b"")


# ------------------------------------------------------------- serial framing --


def test_serial_frame_encoding() -> None:
    assert mc.encode_serial_frame(b"\x01\x02") == b">\x02\x00\x01\x02"


def test_serial_decoder_handles_a_split_frame() -> None:
    decoder = mc.SerialFrameDecoder()
    payload = bytes([0x0C, 0x30, 0x0F])
    wire = b"<" + struct.pack("<H", len(payload)) + payload
    assert decoder.feed(wire[:2]) == []
    assert decoder.feed(wire[2:]) == [payload]


def test_serial_decoder_handles_two_frames_in_one_read() -> None:
    decoder = mc.SerialFrameDecoder()
    one = b"<" + struct.pack("<H", 1) + b"\x00"
    two = b"<" + struct.pack("<H", 2) + b"\x01\x02"
    assert decoder.feed(one + two) == [b"\x00", b"\x01\x02"]


def test_serial_decoder_resynchronises_after_line_noise() -> None:
    decoder = mc.SerialFrameDecoder()
    good = b"<" + struct.pack("<H", 1) + b"\x05"
    assert decoder.feed(b"\xff\xff garbage " + good) == [b"\x05"]
    assert decoder.resyncs >= 1


def test_serial_decoder_refuses_an_absurd_declared_length() -> None:
    decoder = mc.SerialFrameDecoder()
    decoder.feed(b"<" + struct.pack("<H", 60000))
    assert decoder.feed(b"") == []
    assert decoder.resyncs >= 1


# ------------------------------------------------------------ companion client --


async def test_client_runs_the_documented_start_up_sequence() -> None:
    link = SimulatedCompanionLink("radio-1")
    client = CompanionClient(link)
    try:
        assert await client.connect()
        assert link.app_started
        assert client.device_info is not None
        assert client.device_info.model == "Simulated MeshCore"
        assert client.battery is not None
        assert 0 in client.channels
    finally:
        await client.disconnect()


async def test_client_creates_a_channel_in_a_free_slot() -> None:
    link = SimulatedCompanionLink("radio-1")
    client = CompanionClient(link)
    try:
        await client.connect()
        slot = await client.find_free_channel()
        assert slot == 1  # slot 0 is reserved for the public channel
        assert await client.set_channel(slot, "REMP", b"\x22" * 16)
        assert client.find_channel("REMP") == 1
    finally:
        await client.disconnect()


async def test_client_reports_a_device_error_without_raising_to_the_caller() -> None:
    link = SimulatedCompanionLink("radio-1")
    client = CompanionClient(link)
    try:
        await client.connect()
        # 164 bytes exceeds MAX_CHANNEL_DATA_LENGTH; the builder rejects it.
        assert not await client.send_channel_data(0, 0xFF10, b"x" * 200)
        assert "MAX_CHANNEL_DATA_LENGTH" in client.last_error
    finally:
        await client.disconnect()


async def test_client_times_out_cleanly_on_a_mute_radio() -> None:
    class MuteLink(SimulatedCompanionLink):
        async def write_frame(self, frame: bytes) -> None:
            return None  # radio accepts the write and never answers

    client = CompanionClient(MuteLink("mute"), command_timeout=0.05)
    assert not await client.connect()
    assert "start-up sequence failed" in client.last_error
    assert client.counters["command_timeouts"] >= 1


async def test_client_drains_queued_messages_after_a_waiting_push() -> None:
    """The store-and-poll path: notify, then hand over on request."""
    a = SimulatedCompanionLink("a", deliver_immediately=False)
    b = SimulatedCompanionLink("b", deliver_immediately=False)
    a.peer_with(b)
    client_b = CompanionClient(b)
    received: list[object] = []
    client_b.on_event(lambda event: _collect(received, event))
    try:
        await client_b.connect()
        await a.open()
        await a.write_frame(mc.build_send_channel_data(0, 0xFF10, b"payload"))
        assert client_b.messages_waiting
        assert await client_b.drain_messages() == 1
        assert isinstance(received[-1], mc.ChannelData)
        assert received[-1].payload == b"payload"  # type: ignore[union-attr]
    finally:
        await client_b.disconnect()


async def _collect(sink: list[object], event: object) -> None:
    sink.append(event)


# ---------------------------------------------------------------- transport ----


def remp_frame(identity: DeviceIdentity, payload: bytes = b"medisch, beknelling") -> Frame:
    return identity.sign_frame(
        Frame(
            message_type=MessageType.EMERGENCY,
            message_id=b"\x01" * 8,
            source_id=identity.node_id,
            timestamp=REMP_EPOCH + 1000,
            priority=Priority.P1,
            category=Category.MEDICAL,
            payload=payload,
        )
    )


async def test_transport_declares_the_meshcore_datagram_mtu() -> None:
    transport = MeshCoreBLETransport(SimulatedCompanionLink("r"))
    assert transport.capabilities.max_frame_bytes == mc.MAX_CHANNEL_DATA_LENGTH == 163
    assert transport.capabilities.kind is TransportKind.MESHCORE_BLE


async def test_transport_connects_and_provisions_its_channel() -> None:
    transport = MeshCoreBLETransport(SimulatedCompanionLink("r"))
    try:
        assert await transport.connect()
        assert transport.get_status() is TransportStatus.CONNECTED
        assert transport.get_reachability() is Reachability.REGIONAL
        assert transport.channel_index == 1
        assert transport.client.find_channel("REMP") == 1
    finally:
        await transport.disconnect()


async def test_transport_carries_a_remp_frame_between_two_radios() -> None:
    """Phase 2 milestone: phone -> MeshCore node -> MeshCore node -> phone."""
    link_a, link_b = SimulatedCompanionLink("a"), SimulatedCompanionLink("b")
    link_a.peer_with(link_b)
    a = MeshCoreBLETransport(link_a)
    b = MeshCoreBLETransport(link_b)
    try:
        assert await a.connect()
        assert await b.connect()
        frame = remp_frame(DeviceIdentity.generate())
        encoded = frame.encode()
        assert len(encoded) <= mc.MAX_CHANNEL_DATA_LENGTH

        assert await a.send(encoded)
        inbound = await b.receive(timeout=2.0)
        assert inbound is not None
        assert Frame.decode(inbound.payload) == frame
        assert inbound.snr_db == 10.0
    finally:
        await a.disconnect()
        await b.disconnect()


async def test_transport_fragments_a_frame_that_exceeds_the_datagram_limit() -> None:
    link_a, link_b = SimulatedCompanionLink("a"), SimulatedCompanionLink("b")
    link_a.peer_with(link_b)
    a, b = MeshCoreBLETransport(link_a), MeshCoreBLETransport(link_b)
    try:
        await a.connect()
        await b.connect()
        frame = remp_frame(DeviceIdentity.generate(), payload=b"n" * 400)
        encoded = frame.encode()
        assert len(encoded) > mc.MAX_CHANNEL_DATA_LENGTH

        assert await a.send(encoded)
        assert len(link_a.sent_datagrams) > 1
        assert all(len(p) <= mc.MAX_CHANNEL_DATA_LENGTH for _, _, p in link_a.sent_datagrams)

        inbound = await b.receive(timeout=2.0)
        assert inbound is not None
        assert Frame.decode(inbound.payload) == frame
    finally:
        await a.disconnect()
        await b.disconnect()


async def test_transport_ignores_datagrams_belonging_to_other_applications() -> None:
    """A shared mesh carries other apps' traffic; it must not reach our decoder."""
    link_a, link_b = SimulatedCompanionLink("a"), SimulatedCompanionLink("b")
    link_a.peer_with(link_b)
    b = MeshCoreBLETransport(link_b)
    try:
        await b.connect()
        await link_a.open()
        await link_a.write_frame(mc.build_send_channel_data(0, 0x0100, b"someone else"))
        assert await b.receive(timeout=0.3) is None
    finally:
        await b.disconnect()


async def test_transport_uses_the_registered_remp_data_type() -> None:
    link_a, link_b = SimulatedCompanionLink("a"), SimulatedCompanionLink("b")
    link_a.peer_with(link_b)
    a = MeshCoreBLETransport(link_a)
    try:
        await a.connect()
        await a.send(remp_frame(DeviceIdentity.generate()).encode())
        assert link_a.sent_datagrams[0][1] == MESHCORE_DATA_TYPE_REMP
        assert 0xFF00 <= MESHCORE_DATA_TYPE_REMP <= 0xFFFE  # documented dev range
    finally:
        await a.disconnect()


async def test_transport_reports_failure_when_the_radio_is_absent() -> None:
    class DeadLink(SimulatedCompanionLink):
        async def open(self) -> None:
            from meshcore_adapter.link import CompanionLinkError

            raise CompanionLinkError("no such device")

    transport = MeshCoreBLETransport(DeadLink("dead"))
    assert not await transport.connect()
    assert transport.get_status() is TransportStatus.FAILED
    assert not transport.get_status().can_send


async def test_transport_degrades_when_no_channel_slot_is_free() -> None:
    link = SimulatedCompanionLink("full")
    for index in range(8):
        link.channels[index] = mc.ChannelInfo(index, f"busy{index}", b"\x01" * 16)
    transport = MeshCoreBLETransport(link)
    assert not await transport.connect()
    assert transport.get_status() is TransportStatus.DEGRADED


def test_every_firmware_push_code_parses_rather_than_erroring() -> None:
    """A push we do not act on must not be counted as a corrupt frame.

    The firmware defines fourteen PUSH_CODE_* values; this adapter acts on four.
    Before the firmware cross-check the other ten raised, landed in the
    unparsable-frame counter, and would have made a perfectly healthy radio look
    like it was corrupting data. See tools/verify_meshcore_constants.py.
    """
    for code in range(0x80, 0x91):
        parsed = mc.parse_response(bytes([code, 0x00, 0x01]))
        assert isinstance(parsed, mc.RawResponse)
        assert parsed.code == code


def test_a_genuinely_unknown_code_is_still_reported() -> None:
    """Tolerating known pushes must not turn into tolerating anything."""
    with pytest.raises(mc.MeshCoreProtocolError, match="unknown response code"):
        mc.parse_response(bytes([0x7E]))
    with pytest.raises(mc.MeshCoreProtocolError, match="unknown response code"):
        mc.parse_response(bytes([0x91]))


async def test_a_radio_with_more_than_eight_channels_offers_the_extra_slots() -> None:
    """The T1000-E case: eight slots full, thirty-two free, and we must find one.

    Before the firmware cross-check this returned None and the transport
    reported DEGRADED - on a radio with 32 empty slots, because the adapter
    trusted the document's "0-7" instead of the capacity the device reports.
    """
    link = SimulatedCompanionLink("t1000e", max_channels=40)
    for index in range(8):
        link.channels[index] = mc.ChannelInfo(index, f"busy{index}", b"\x01" * 16)
    client = CompanionClient(link)
    try:
        await client.connect()
        assert client.channel_capacity == 40
        assert await client.find_free_channel() == 8
    finally:
        await client.disconnect()


async def test_capacity_falls_back_to_the_documented_minimum() -> None:
    client = CompanionClient(SimulatedCompanionLink("plain"))
    try:
        await client.connect()
        assert client.channel_capacity == 8
    finally:
        await client.disconnect()
