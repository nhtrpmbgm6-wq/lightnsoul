"""Byte-level links to a MeshCore companion radio.

The companion protocol is transport-agnostic: the same frames go over BLE, USB
serial and TCP.  This module isolates that choice behind :class:`CompanionLink`
so :class:`~meshcore_adapter.companion.CompanionClient` never learns which one
it is talking over - which is also what makes the client testable against
:class:`SimulatedCompanionLink` with no hardware present.
"""

from __future__ import annotations

import abc
import asyncio
import contextlib
import logging
import struct
import time
from collections.abc import Callable

from . import protocol as mc

logger = logging.getLogger("remp.meshcore.link")

FrameHandler = Callable[[bytes], None]


class CompanionLinkError(Exception):
    """The link could not be opened, or failed while open."""


class CompanionLink(abc.ABC):
    """A bidirectional stream of companion-protocol frames."""

    def __init__(self) -> None:
        self._handler: FrameHandler | None = None
        self._open = False

    def set_frame_handler(self, handler: FrameHandler) -> None:
        self._handler = handler

    def _emit(self, frame: bytes) -> None:
        if self._handler is not None and frame:
            try:
                self._handler(frame)
            except Exception:
                logger.exception("companion frame handler raised")

    @property
    def is_open(self) -> bool:
        return self._open

    @abc.abstractmethod
    async def open(self) -> None: ...

    @abc.abstractmethod
    async def close(self) -> None: ...

    @abc.abstractmethod
    async def write_frame(self, frame: bytes) -> None: ...

    @property
    @abc.abstractmethod
    def description(self) -> str:
        """Human-readable identity of the far end, for logs and the dashboard."""


class BleCompanionLink(CompanionLink):
    """BLE link using ``bleak``.

    ``bleak`` is an optional dependency: the gateway and the simulator do not
    need it, and importing it eagerly would make the whole platform unusable on
    a host without a Bluetooth stack.  The import therefore happens inside
    :meth:`open`, and its absence is reported as a clear operational error
    rather than an ImportError at start-up.

    One characteristic write or notification is exactly one protocol frame; no
    additional framing is applied, per the specification.
    """

    def __init__(self, address: str, *, request_mtu: int = mc.PREFERRED_MTU) -> None:
        super().__init__()
        self.address = address
        self.request_mtu = request_mtu
        self._client: object | None = None

    @property
    def description(self) -> str:
        return f"ble:{self.address}"

    async def open(self) -> None:
        try:
            from bleak import BleakClient
        except ImportError as exc:  # pragma: no cover - depends on host
            raise CompanionLinkError(
                "BLE support requires the 'bleak' package: install this project with "
                "the [ble] extra, or use a serial/TCP link instead"
            ) from exc

        client = BleakClient(self.address)
        await client.connect()
        # bleak negotiates the MTU itself on most backends; requesting a larger
        # one is a no-op where unsupported and is documented as required for
        # 50-byte commands such as SET_CHANNEL.
        with contextlib.suppress(Exception):
            await client._backend._acquire_mtu()  # type: ignore[attr-defined]
        await client.start_notify(
            mc.TX_CHARACTERISTIC_UUID, lambda _sender, data: self._emit(bytes(data))
        )
        self._client = client
        self._open = True
        logger.info("connected to MeshCore companion over BLE at %s", self.address)

    async def close(self) -> None:
        self._open = False
        client = self._client
        self._client = None
        if client is None:
            return
        with contextlib.suppress(Exception):
            await client.stop_notify(mc.TX_CHARACTERISTIC_UUID)  # type: ignore[attr-defined]
        with contextlib.suppress(Exception):
            await client.disconnect()  # type: ignore[attr-defined]

    async def write_frame(self, frame: bytes) -> None:
        if self._client is None or not self._open:
            raise CompanionLinkError("BLE link is not open")
        # Write with response: the specification recommends it for reliability.
        await self._client.write_gatt_char(  # type: ignore[attr-defined]
            mc.RX_CHARACTERISTIC_UUID, frame, response=True
        )


class SerialCompanionLink(CompanionLink):
    """USB/serial link, applying the documented ``'>'``/``'<'`` framing."""

    def __init__(self, device: str, baudrate: int = 115200) -> None:
        super().__init__()
        self.device = device
        self.baudrate = baudrate
        self._decoder = mc.SerialFrameDecoder()
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def description(self) -> str:
        return f"serial:{self.device}"

    async def open(self) -> None:
        try:
            import serial_asyncio  # type: ignore[import-not-found]
        except ImportError as exc:  # pragma: no cover - depends on host
            raise CompanionLinkError(
                "serial support requires 'pyserial-asyncio'; install it or use a "
                "BLE or TCP link instead"
            ) from exc
        try:
            self._reader, self._writer = await serial_asyncio.open_serial_connection(
                url=self.device, baudrate=self.baudrate
            )
        except Exception as exc:
            # pyserial raises SerialException for a missing device, a busy port
            # or a permission problem - all of which are ordinary operational
            # states on a bench, not programming errors. Reported, not raised:
            # plugging into the wrong /dev/ttyACM* must not take a gateway down.
            raise CompanionLinkError(f"cannot open {self.device}: {exc}") from exc
        self._open = True
        self._task = asyncio.create_task(self._read_loop(), name="meshcore-serial-read")

    async def close(self) -> None:
        self._open = False
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        if self._writer is not None:
            self._writer.close()
            with contextlib.suppress(Exception):
                await self._writer.wait_closed()
            self._writer = None

    async def write_frame(self, frame: bytes) -> None:
        if self._writer is None or not self._open:
            raise CompanionLinkError("serial link is not open")
        self._writer.write(mc.encode_serial_frame(frame))
        await self._writer.drain()

    async def _read_loop(self) -> None:
        assert self._reader is not None
        try:
            while True:
                chunk = await self._reader.read(256)
                if not chunk:
                    break
                for frame in self._decoder.feed(chunk):
                    self._emit(frame)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("serial read loop failed")
        finally:
            self._open = False


class TcpCompanionLink(CompanionLink):
    """TCP link to a companion radio exposed over Wi-Fi (Unified Companion).

    MeshCore's Unified Companion firmware offers Bluetooth, USB and Wi-Fi from
    one image.  The Wi-Fi path uses the same frames with the serial framing, so
    this reuses :class:`~meshcore_adapter.protocol.SerialFrameDecoder`.
    """

    def __init__(self, host: str, port: int = 5000) -> None:
        super().__init__()
        self.host = host
        self.port = port
        self._decoder = mc.SerialFrameDecoder()
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def description(self) -> str:
        return f"tcp:{self.host}:{self.port}"

    async def open(self) -> None:
        try:
            self._reader, self._writer = await asyncio.open_connection(self.host, self.port)
        except OSError as exc:
            raise CompanionLinkError(f"cannot reach {self.description}: {exc}") from exc
        self._open = True
        self._task = asyncio.create_task(self._read_loop(), name="meshcore-tcp-read")

    async def close(self) -> None:
        self._open = False
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        if self._writer is not None:
            self._writer.close()
            with contextlib.suppress(Exception):
                await self._writer.wait_closed()
            self._writer = None

    async def write_frame(self, frame: bytes) -> None:
        if self._writer is None or not self._open:
            raise CompanionLinkError("TCP link is not open")
        self._writer.write(mc.encode_serial_frame(frame))
        await self._writer.drain()

    async def _read_loop(self) -> None:
        assert self._reader is not None
        try:
            while True:
                chunk = await self._reader.read(1024)
                if not chunk:
                    break
                for frame in self._decoder.feed(chunk):
                    self._emit(frame)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("TCP read loop failed")
        finally:
            self._open = False


class SimulatedCompanionLink(CompanionLink):
    """An in-process MeshCore companion radio.

    Implements enough of the firmware's observable behaviour to exercise the
    client, the transport and the whole message pipeline with no hardware:
    APP_START/DEVICE_QUERY/BATTERY/GET_CHANNEL/SET_CHANNEL, the message queue
    with ``MESSAGES_WAITING``/``SYNC_NEXT_MESSAGE``/``NO_MORE_MSGS``, and
    ``SEND_CHANNEL_DATA`` -> ``CHANNEL_DATA_RECV`` on peered devices.

    It is explicitly a *model of the documented protocol*, not a model of the
    firmware's internals, and it is only as accurate as the specification it was
    written from.  Field testing against real hardware remains phase 5.
    """

    def __init__(
        self,
        name: str = "sim-companion",
        *,
        firmware_version: int = 10,
        battery_mv: int = 4050,
        model: str = "Simulated MeshCore",
        deliver_immediately: bool = True,
        max_channels: int = 8,
    ) -> None:
        super().__init__()
        self.name = name
        self.firmware_version = firmware_version
        self.battery_mv = battery_mv
        self.model = model
        self.deliver_immediately = deliver_immediately
        self.max_channels = max_channels
        """Real builds vary: a SenseCAP T1000-E companion reports 40."""
        self.channels: dict[int, mc.ChannelInfo] = {
            0: mc.ChannelInfo(index=0, name="public", secret=bytes(16))
        }
        self.sent_datagrams: list[tuple[int, int, bytes]] = []
        """(channel_index, data_type, payload) for everything transmitted."""
        self.peers: list[SimulatedCompanionLink] = []
        self._queue: list[bytes] = []
        self.app_started = False

    @property
    def description(self) -> str:
        return f"sim:{self.name}"

    def peer_with(self, other: SimulatedCompanionLink) -> None:
        """Put two simulated radios on the same LoRa mesh."""
        if other not in self.peers:
            self.peers.append(other)
        if self not in other.peers:
            other.peers.append(self)

    async def open(self) -> None:
        self._open = True

    async def close(self) -> None:
        self._open = False

    async def write_frame(self, frame: bytes) -> None:
        if not self._open:
            raise CompanionLinkError("simulated link is not open")
        for response in self._handle_command(frame):
            self._emit(response)

    def _handle_command(self, frame: bytes) -> list[bytes]:
        code = frame[0]
        if code == mc.Command.APP_START:
            self.app_started = True
            # PACKET_SELF_INFO; this simulator does not model the radio-settings
            # body, so it emits the code with an empty payload.  Clients must
            # not depend on fields the specification leaves device-specific.
            return [bytes([mc.Response.SELF_INFO])]
        if code == mc.Command.DEVICE_QUERY:
            return [self._device_info()]
        if code == mc.Command.GET_BATTERY:
            return [bytes([mc.Response.BATTERY]) + struct.pack("<HII", self.battery_mv, 128, 4096)]
        if code == mc.Command.GET_CHANNEL:
            index = frame[1]
            info = self.channels.get(index, mc.ChannelInfo(index, "", bytes(16)))
            return [
                bytes([mc.Response.CHANNEL_INFO, index])
                + info.name.encode("utf-8").ljust(32, b"\x00")
                + info.secret
            ]
        if code == mc.Command.SET_CHANNEL:
            index = frame[1]
            self.channels[index] = mc.ChannelInfo(
                index=index,
                name=frame[2:34].split(b"\x00", 1)[0].decode("utf-8"),
                secret=frame[34:50],
            )
            return [bytes([mc.Response.OK])]
        if code == mc.Command.SYNC_NEXT_MESSAGE:
            if self._queue:
                return [self._queue.pop(0)]
            return [bytes([mc.Response.NO_MORE_MSGS])]
        if code == mc.Command.SEND_CHANNEL_DATA:
            return self._handle_send_channel_data(frame)
        if code == mc.Command.SEND_CHANNEL_MESSAGE:
            return [bytes([mc.Response.MSG_SENT])]
        return [bytes([mc.Response.ERROR, mc.ErrorCode.UNSUPPORTED_COMMAND])]

    def _device_info(self) -> bytes:
        return (
            bytes([mc.Response.DEVICE_INFO, self.firmware_version, 50, self.max_channels])
            + struct.pack("<I", 123456)
            + b"sim-build".ljust(12, b"\x00")
            + self.model.encode("utf-8").ljust(40, b"\x00")
            + b"v1.16.0".ljust(20, b"\x00")
        )

    def _handle_send_channel_data(self, frame: bytes) -> list[bytes]:
        channel = frame[1]
        path_len = frame[2]
        offset = 3 if path_len == mc.PATH_FLOOD else 3 + path_len
        data_type = struct.unpack_from("<H", frame, offset)[0]
        payload = frame[offset + 2 :]
        if len(payload) > mc.MAX_CHANNEL_DATA_LENGTH:
            return [bytes([mc.Response.ERROR, mc.ErrorCode.ILLEGAL_ARG])]
        self.sent_datagrams.append((channel, data_type, payload))
        for peer in self.peers:
            peer._receive_datagram(channel, data_type, payload)
        return [bytes([mc.Response.OK])]

    def _receive_datagram(self, channel: int, data_type: int, payload: bytes) -> None:
        frame = (
            bytes([mc.Response.CHANNEL_DATA_RECV, 40, 0, 0, channel, mc.PATH_FLOOD])
            + struct.pack("<H", data_type)
            + bytes([len(payload)])
            + payload
        )
        if self.deliver_immediately:
            self._emit(frame)
        else:
            # Model the store-and-poll path: notify, and hand the frame over
            # only when the client asks for it.
            self._queue.append(frame)
            self._emit(bytes([mc.Response.MESSAGES_WAITING]))

    def inject_channel_text(self, channel: int, text: str) -> None:
        """Deliver an inbound MeshCore text message, as a human peer would send."""
        self._emit(
            bytes([mc.Response.CHANNEL_MSG_RECV, channel, mc.PATH_FLOOD, 0])
            + struct.pack("<I", int(time.time()))
            + text.encode("utf-8")
        )
