"""The MeshCore companion client: connection sequence, command queue, events.

The specification is explicit that commands must be issued one at a time and
matched to their response, and that the device may disconnect after inactivity.
Both are handled here rather than by callers:

* A single-slot command queue serialises requests and matches each to its
  expected response code, with a timeout.
* Push codes (``MESSAGES_WAITING``, ``ADVERTISEMENT``, ``ACK``, inbound
  messages and datagrams) are routed to subscribers regardless of what command
  is in flight.
* Reconnection is exponential-backoff and never gives up, because the radio
  coming back is the normal case, not the exception.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable

from . import protocol as mc
from .link import CompanionLink, CompanionLinkError

logger = logging.getLogger("remp.meshcore.companion")

#: Per the specification's recommendation.
COMMAND_TIMEOUT = 5.0

EventHandler = Callable[[object], Awaitable[None]]


class CompanionClient:
    """Drives one MeshCore companion radio over a :class:`CompanionLink`."""

    def __init__(
        self,
        link: CompanionLink,
        *,
        app_name: str = "remp",
        command_timeout: float = COMMAND_TIMEOUT,
    ) -> None:
        self.link = link
        self.app_name = app_name
        self.command_timeout = command_timeout
        self.device_info: mc.DeviceInfo | None = None
        self.battery: mc.BatteryInfo | None = None
        self.channels: dict[int, mc.ChannelInfo] = {}
        self.connected = False
        self.last_error: str = ""
        self.messages_waiting = False

        self._lock = asyncio.Lock()
        self._pending: asyncio.Future[object] | None = None
        self._expected: set[int] = set()
        self._handlers: list[EventHandler] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._sync_task: asyncio.Task[None] | None = None
        self._background: set[asyncio.Task[None]] = set()
        self.counters = {
            "commands_sent": 0,
            "command_timeouts": 0,
            "device_errors": 0,
            "frames_received": 0,
            "unparsable_frames": 0,
        }

    # ---- subscriptions ------------------------------------------------------

    def on_event(self, handler: EventHandler) -> None:
        """Subscribe to parsed pushes: messages, datagrams, adverts, acks."""
        self._handlers.append(handler)

    # ---- connection ---------------------------------------------------------

    async def connect(self) -> bool:
        """Open the link and run the documented start-up sequence.

        Order matters and follows the specification: APP_START to identify the
        app, DEVICE_QUERY to learn the firmware's capabilities, then the channel
        table, then drain whatever the radio has been holding for us while we
        were away.
        """
        self._loop = asyncio.get_running_loop()
        self.link.set_frame_handler(self._on_frame)
        try:
            await self.link.open()
        except CompanionLinkError as exc:
            self.last_error = str(exc)
            logger.warning("cannot open %s: %s", self.link.description, exc)
            return False

        try:
            await self._command(mc.build_app_start(self.app_name), {mc.Response.SELF_INFO})
            info = await self._command(mc.build_device_query(), {mc.Response.DEVICE_INFO})
            if isinstance(info, mc.DeviceInfo):
                self.device_info = info
                logger.info(
                    "MeshCore companion ready: %s %s (firmware protocol v%d), "
                    "%d channels, %d contacts",
                    info.model,
                    info.version,
                    info.firmware_version,
                    info.max_channels,
                    info.max_contacts,
                )
            await self.refresh_channels()
            await self.refresh_battery()
        except (TimeoutError, mc.MeshCoreProtocolError) as exc:
            self.last_error = f"start-up sequence failed: {exc}"
            logger.warning("%s", self.last_error)
            await self.link.close()
            return False

        self.connected = True
        self._sync_task = asyncio.create_task(self._drain_loop(), name="meshcore-drain")
        return True

    async def disconnect(self) -> None:
        self.connected = False
        if self._sync_task is not None:
            self._sync_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._sync_task
            self._sync_task = None
        with contextlib.suppress(Exception):
            await self.link.close()

    async def run_with_reconnect(
        self, initial_backoff: float = 1.0, max_backoff: float = 60.0
    ) -> None:
        """Keep the radio connected forever, backing off between attempts.

        Intended to be run as a supervised task.  It never raises: a companion
        radio that is unplugged, out of battery or reflashed is an operational
        event, not a program error.
        """
        backoff = initial_backoff
        while True:
            if await self.connect():
                backoff = initial_backoff
                # Poll rather than wait on an event: a companion link can die
                # without telling anyone - the radio is unplugged, the battery
                # goes flat, the BLE stack drops the connection silently - so
                # there is no event to wait for. A one-second poll is the
                # cheapest reliable way to notice.
                while self.connected and self.link.is_open:  # noqa: ASYNC110
                    await asyncio.sleep(1.0)
                logger.info("MeshCore companion link dropped; reconnecting")
                self.connected = False
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, max_backoff)

    # ---- commands -----------------------------------------------------------

    async def _command(self, frame: bytes, expected: set[int]) -> object:
        """Send one command and wait for a response with one of ``expected``."""
        async with self._lock:
            if self._loop is None:
                self._loop = asyncio.get_running_loop()
            future: asyncio.Future[object] = self._loop.create_future()
            self._pending = future
            self._expected = expected
            self.counters["commands_sent"] += 1
            try:
                await self.link.write_frame(frame)
                if future.done():
                    # A synchronous link (simulator, loopback, a radio that
                    # answers inside the write callback) has already replied.
                    # Going through wait_for here would be worse than useless:
                    # when an outer cancellation lands on the same event-loop
                    # step as an already-resolved future, wait_for returns the
                    # result and swallows the CancelledError, leaving the
                    # calling task permanently uncancellable.
                    return future.result()
                return await asyncio.wait_for(future, self.command_timeout)
            except TimeoutError:
                self.counters["command_timeouts"] += 1
                logger.warning(
                    "no response to command %#04x within %.1fs on %s",
                    frame[0],
                    self.command_timeout,
                    self.link.description,
                )
                raise
            finally:
                self._pending = None
                self._expected = set()

    async def refresh_battery(self) -> mc.BatteryInfo | None:
        with contextlib.suppress(TimeoutError, mc.MeshCoreProtocolError):
            result = await self._command(mc.build_get_battery(), {mc.Response.BATTERY})
            if isinstance(result, mc.BatteryInfo):
                self.battery = result
        return self.battery

    async def refresh_channels(self, count: int = 8) -> dict[int, mc.ChannelInfo]:
        """Read the whole channel table.

        The specification's connection sequence calls for fetching all slots; a
        radio with fewer configured slots simply returns empty ones.
        """
        limit = min(count, self.device_info.max_channels or count) if self.device_info else count
        for index in range(limit):
            with contextlib.suppress(TimeoutError, mc.MeshCoreProtocolError):
                info = await self._command(mc.build_get_channel(index), {mc.Response.CHANNEL_INFO})
                if isinstance(info, mc.ChannelInfo):
                    self.channels[index] = info
        return self.channels

    async def set_channel(self, index: int, name: str, secret: bytes) -> bool:
        try:
            await self._command(mc.build_set_channel(index, name, secret), {mc.Response.OK})
        except (TimeoutError, mc.MeshCoreProtocolError) as exc:
            self.last_error = str(exc)
            return False
        self.channels[index] = mc.ChannelInfo(index=index, name=name, secret=secret)
        return True

    def find_channel(self, name: str) -> int | None:
        """Return the index of the channel with this name, if configured."""
        for index, info in sorted(self.channels.items()):
            if info.name == name:
                return index
        return None

    @property
    def channel_capacity(self) -> int:
        """How many channel slots this radio actually has.

        From byte 3 of DEVICE_INFO, falling back to the eight the specification
        guarantees. Real builds vary widely - a SenseCAP T1000-E companion
        reports 40 - and assuming eight would hide the rest.
        """
        if self.device_info is not None and self.device_info.max_channels:
            return self.device_info.max_channels
        return mc.DOCUMENTED_MIN_CHANNELS

    async def find_free_channel(self) -> int | None:
        """First slot with an empty name and an all-zero secret, excluding 0.

        Slot 0 is reserved for the public channel by convention, so it is never
        offered as free. Slots beyond those already cached are fetched lazily:
        a radio with 40 slots should not cost 40 round trips at start-up just in
        case, but it must not be treated as having 8 either when its owner has
        already filled the first eight from their phone.
        """
        for index in range(1, self.channel_capacity):
            info = self.channels.get(index)
            if info is None:
                with contextlib.suppress(TimeoutError, mc.MeshCoreProtocolError):
                    fetched = await self._command(
                        mc.build_get_channel(index), {mc.Response.CHANNEL_INFO}
                    )
                    if isinstance(fetched, mc.ChannelInfo):
                        self.channels[index] = fetched
                        info = fetched
            if info is None or (not info.name and info.secret == bytes(16)):
                return index
        return None

    async def send_channel_data(self, channel_index: int, data_type: int, payload: bytes) -> bool:
        """Transmit a binary datagram - how a REMP frame leaves for the LoRa mesh."""
        try:
            await self._command(
                mc.build_send_channel_data(channel_index, data_type, payload),
                {mc.Response.OK},
            )
        except mc.MeshCoreDeviceError as exc:
            self.counters["device_errors"] += 1
            self.last_error = str(exc)
            if exc.code == mc.ErrorCode.TABLE_FULL:
                # Documented as "retry later", so this is back-pressure rather
                # than a failure of the frame.
                logger.info("MeshCore send queue is full; the router will retry")
            return False
        except (TimeoutError, mc.MeshCoreProtocolError) as exc:
            self.last_error = str(exc)
            return False
        return True

    async def send_channel_text(self, channel_index: int, text: str) -> bool:
        try:
            await self._command(
                mc.build_send_channel_message(channel_index, text, int(time.time())),
                {mc.Response.MSG_SENT, mc.Response.OK},
            )
        except (TimeoutError, mc.MeshCoreProtocolError) as exc:
            self.last_error = str(exc)
            return False
        return True

    async def sync_next_message(self) -> object | None:
        """Pull one queued message from the radio.  ``None`` when empty."""
        try:
            result = await self._command(
                mc.build_sync_next_message(),
                {
                    mc.Response.NO_MORE_MSGS,
                    mc.Response.CHANNEL_MSG_RECV,
                    mc.Response.CHANNEL_MSG_RECV_V3,
                    mc.Response.CONTACT_MSG_RECV,
                    mc.Response.CONTACT_MSG_RECV_V3,
                    mc.Response.CHANNEL_DATA_RECV,
                },
            )
        except (TimeoutError, mc.MeshCoreProtocolError):
            return None
        if isinstance(result, mc.RawResponse) and result.code == mc.Response.NO_MORE_MSGS:
            return None
        return result

    async def drain_messages(self, limit: int = 50) -> int:
        """Pull queued messages until the radio says there are no more."""
        count = 0
        while count < limit:
            message = await self.sync_next_message()
            if message is None:
                break
            await self._dispatch(message)
            count += 1
        self.messages_waiting = False
        return count

    async def _drain_loop(self) -> None:
        """Drain whenever the radio says it has something, and periodically.

        The periodic sweep is a safety net: ``MESSAGES_WAITING`` is a push, and
        a push that is missed while the link was renegotiating would otherwise
        strand a message on the radio indefinitely.
        """
        await self.drain_messages()
        last_sweep = time.monotonic()
        while self.connected:
            try:
                await asyncio.sleep(2.0)
                if self.messages_waiting:
                    await self.drain_messages()
                elif time.monotonic() - last_sweep >= 30.0:
                    last_sweep = time.monotonic()
                    await self.drain_messages(limit=10)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("MeshCore drain loop error")
                await asyncio.sleep(2.0)

    # ---- inbound ------------------------------------------------------------

    def _on_frame(self, frame: bytes) -> None:
        """Called from the link with one complete companion-protocol frame."""
        self.counters["frames_received"] += 1
        try:
            parsed = mc.parse_response(frame)
        except mc.MeshCoreDeviceError as exc:
            self.counters["device_errors"] += 1
            if not self._resolve(exc):
                # An error with no command in flight: log it, do not lose it.
                self.last_error = str(exc)
                logger.warning("unsolicited MeshCore device error: %s", exc)
            return
        except mc.MeshCoreProtocolError as exc:
            self.counters["unparsable_frames"] += 1
            logger.debug("unparsable companion frame (%d bytes): %s", len(frame), exc)
            return

        code = frame[0]
        if code == mc.Response.MESSAGES_WAITING:
            self.messages_waiting = True

        if self._pending is not None and code in self._expected and self._resolve(parsed):
            return

        # Not a reply to anything in flight: it is a push.
        self._spawn(self._dispatch(parsed))

    def _resolve(self, value: object) -> bool:
        """Complete the in-flight command with ``value``.  Returns whether it did.

        The pending slot is cleared *here*, synchronously, rather than in
        :meth:`_command`'s ``finally``.  That block only runs once the awaiting
        coroutine is rescheduled, and a radio can push several frames inside a
        single synchronous callback burst - so leaving the slot occupied until
        then made every frame after the first one look like a duplicate reply to
        an already-completed command and silently discarded it.  On a fragmented
        REMP frame that meant losing a fragment and never reassembling.
        """
        future = self._pending
        if future is None or future.done():
            return False
        self._pending = None
        self._expected = set()
        if isinstance(value, Exception):
            future.set_exception(value)
        else:
            future.set_result(value)
        return True

    def _spawn(self, coro: object) -> None:
        """Run a coroutine as a background task, keeping a strong reference.

        asyncio only holds a weak reference to a running task, so a task nobody
        keeps can be garbage-collected mid-flight.  For a task that delivers an
        emergency message that would be a silent, unreproducible loss.
        """
        if self._loop is None:
            return
        task = self._loop.create_task(coro)  # type: ignore[arg-type]
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _dispatch(self, event: object) -> None:
        if isinstance(event, mc.BatteryInfo):
            self.battery = event
        for handler in self._handlers:
            try:
                await handler(event)
            except Exception:
                logger.exception("MeshCore event handler raised")

    # ---- status -------------------------------------------------------------

    def status(self) -> dict[str, object]:
        return {
            "link": self.link.description,
            "connected": self.connected,
            "model": self.device_info.model if self.device_info else "",
            "firmware": self.device_info.version if self.device_info else "",
            "firmware_protocol": self.device_info.firmware_version if self.device_info else 0,
            "battery_mv": self.battery.millivolts if self.battery else None,
            "battery_percent": self.battery.approximate_percent if self.battery else None,
            "channels": {i: c.name for i, c in sorted(self.channels.items()) if c.name},
            "messages_waiting": self.messages_waiting,
            "last_error": self.last_error,
            "counters": dict(self.counters),
        }
