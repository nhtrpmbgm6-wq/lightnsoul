"""Bench bring-up for a MeshCore companion radio.

The first thing to run when a real radio is on the desk. It connects, runs the
documented start-up sequence, and prints what the radio actually says - so that
"does our adapter work against real firmware" is answered in seconds rather
than inferred from a gateway that silently fails to connect.

    # USB companion firmware (recommended for bring-up: one unknown, not two)
    python tools/meshcore_bringup.py serial:/dev/ttyACM0

    # BLE companion firmware. Disconnect your phone app first - a companion
    # radio serves one client at a time.
    python tools/meshcore_bringup.py ble:FE:01:81:F4:0E:12

    # Wi-Fi Unified Companion
    python tools/meshcore_bringup.py tcp:192.168.4.1:5000

    # No hardware: prove the tool itself works
    python tools/meshcore_bringup.py sim

Options:

    --listen SECONDS    after the handshake, watch what the mesh sends us.
                        With other MeshCore nodes in range this exercises our
                        parser against real firmware output - which is exactly
                        where an unrecognised push code would have shown up.
    --send-test         transmit one REMP-sized datagram and report whether the
                        radio accepted it. Needs a free channel slot.
    --duty-cycle N      transmit N datagrams as fast as the radio accepts them
                        and report the achieved rate. This is the measurement
                        the whole simulation rests on (phase 5, step 11).
    --verbose           also show the adapter's own log output, for when this
                        tool's summary is not enough to see what went wrong.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for _package in ("remp-protocol", "transport-core", "meshcore-adapter"):
    sys.path.insert(0, str(ROOT / "packages" / _package / "src"))

from meshcore_adapter import protocol as mc  # noqa: E402
from meshcore_adapter.companion import CompanionClient  # noqa: E402
from meshcore_adapter.link import (  # noqa: E402
    BleCompanionLink,
    CompanionLink,
    SerialCompanionLink,
    SimulatedCompanionLink,
    TcpCompanionLink,
)
from remp import MESHCORE_DATA_TYPE_REMP  # noqa: E402

GREEN, RED, YELLOW, DIM, BOLD, OFF = (
    "\033[32m",
    "\033[31m",
    "\033[33m",
    "\033[2m",
    "\033[1m",
    "\033[0m",
)


def ok(text: str) -> None:
    print(f"  {GREEN}ok{OFF}    {text}")


def warn(text: str) -> None:
    print(f"  {YELLOW}warn{OFF}  {text}")


def bad(text: str) -> None:
    print(f"  {RED}FAIL{OFF}  {text}")


def step(text: str) -> None:
    print(f"\n{BOLD}{text}{OFF}")


def build_link(spec: str) -> CompanionLink:
    """Turn a link specification into a link. Same syntax as REMP_MESHCORE_LINK."""
    if spec == "sim":
        return SimulatedCompanionLink("bench")
    scheme, _, target = spec.partition(":")
    if scheme == "serial":
        return SerialCompanionLink(target)
    if scheme == "ble":
        return BleCompanionLink(target)
    if scheme == "tcp":
        host, _, port = target.rpartition(":")
        return TcpCompanionLink(host or target, int(port) if port.isdigit() else 5000)
    raise SystemExit(
        f"unrecognised link '{spec}'. Use serial:/dev/ttyACM0, ble:<address>, tcp:host:port or sim"
    )


async def run(args: argparse.Namespace) -> int:
    link = build_link(args.link)
    client = CompanionClient(link, app_name="remp-bringup")
    received: list[object] = []

    async def collect(event: object) -> None:
        received.append(event)
        name = type(event).__name__
        if isinstance(event, mc.RawResponse):
            name = f"push {event.code:#04x}"
        print(f"  {DIM}<-{OFF} {name}")

    client.on_event(collect)
    failures = 0

    step(f"1. Connecting to {link.description}")
    if not await client.connect():
        bad(f"could not complete the start-up sequence: {client.last_error}")
        print(
            "\n  Things worth checking, in order:\n"
            "    - is another client holding the radio? A companion radio serves\n"
            "      one at a time, so disconnect your phone app first\n"
            "    - for serial: right device, and are you in the dialout group?\n"
            "    - for BLE: is the radio paired and in range? Some builds set a\n"
            "      PIN (a T1000-E companion build uses 123456)\n"
            "    - is the firmware a *companion* build rather than repeater or\n"
            "      room server?"
        )
        return 1
    ok("connected and the radio answered APP_START and DEVICE_QUERY")

    step("2. What the radio says it is")
    info = client.device_info
    if info is None:
        bad("no DEVICE_INFO - cannot tell what this radio supports")
        return 1
    print(f"        model              {info.model or '(not reported)'}")
    print(f"        firmware           {info.version or '(not reported)'}")
    print(f"        protocol version   {info.firmware_version}")
    print(f"        channel slots      {info.max_channels}")
    print(f"        contact slots      {info.max_contacts}")
    if info.ble_pin:
        print(f"        BLE pin            {info.ble_pin}")

    # CMD_SEND_CHANNEL_DATA is what REMP rides on; it is not in the oldest
    # firmware. The protocol document's baseline is v1.12.0 / version code 3.
    if info.firmware_version < 3:
        bad(
            f"protocol version {info.firmware_version} is older than this adapter "
            "supports; reflash from meshcore.io/flasher"
        )
        failures += 1
    else:
        ok(f"protocol version {info.firmware_version} is recent enough")

    if info.max_channels > mc.DOCUMENTED_MIN_CHANNELS:
        ok(
            f"{info.max_channels} channel slots - more than the document's 8, "
            "which this adapter now uses rather than assuming"
        )

    step("3. Battery and storage")
    battery = await client.refresh_battery()
    if battery is None:
        warn("no battery reading - not fatal, some builds omit it")
    else:
        percent = battery.approximate_percent
        print(f"        {battery.millivolts} mV" + (f"  (~{percent}%)" if percent else ""))
        print(f"        storage {battery.used_storage_kb} / {battery.total_storage_kb} kB")
        if percent is not None and percent < 20:
            warn("battery is low; charge before a field test")

    step("4. Channel table")
    await client.refresh_channels(count=min(8, client.channel_capacity))
    configured = {i: c.name for i, c in sorted(client.channels.items()) if c.name}
    if configured:
        for index, name in configured.items():
            print(f"        {index}: {name}")
    else:
        print("        (no channels configured)")
    free = await client.find_free_channel()
    if free is None:
        bad(
            f"all {client.channel_capacity} channel slots are in use - REMP needs "
            "one. Free a slot in your MeshCore app."
        )
        failures += 1
    else:
        ok(f"slot {free} is free for the REMP channel")

    if args.send_test or args.duty_cycle:
        step("5. Transmitting")
        if free is None:
            bad("skipped: no free channel slot")
            failures += 1
        else:
            from hashlib import sha256

            secret = sha256(b"#REMP").digest()[:16]
            if not await client.set_channel(free, "REMP", secret):
                bad(f"could not create the REMP channel: {client.last_error}")
                failures += 1
            else:
                ok(f"created channel {free} 'REMP'")
                payload = bytes(range(64))
                count = args.duty_cycle or 1
                started = time.monotonic()
                accepted = 0
                for _ in range(count):
                    if await client.send_channel_data(free, MESHCORE_DATA_TYPE_REMP, payload):
                        accepted += 1
                    else:
                        # ERR_CODE_TABLE_FULL is documented back-pressure, not a
                        # failure: the radio is telling us to slow down.
                        print(f"  {DIM}--{OFF} refused: {client.last_error}")
                elapsed = max(1e-6, time.monotonic() - started)

                if accepted == 0:
                    bad(
                        "the radio accepted nothing - check the firmware supports "
                        "CMD_SEND_CHANNEL_DATA (0x3E)"
                    )
                    failures += 1
                elif count == 1:
                    ok("the radio accepted a 64-byte REMP datagram")
                else:
                    rate = accepted / elapsed * 60.0
                    ok(f"{accepted}/{count} accepted in {elapsed:.1f}s")
                    print(f"\n        {BOLD}achieved rate: {rate:.1f} datagrams/minute{OFF}")
                    print(
                        "        The simulator assumes 12/minute. Put the measured\n"
                        "        figure into Impairments.lora_units_per_minute and\n"
                        "        re-run the reference scenario; every delivery number\n"
                        "        in the test plan depends on it.\n"
                        f"        {DIM}Note: this measures what the radio *accepts*, which is\n"
                        "        an upper bound on what it puts on air.{OFF}"
                    )

    if args.listen:
        step(f"6. Listening for {args.listen}s")
        print(f"  {DIM}Anything below came off the air from real firmware.{OFF}")
        before = len(received)
        await asyncio.sleep(args.listen)
        heard = len(received) - before
        counters = client.counters
        if heard:
            ok(f"{heard} event(s) received")
        else:
            warn("nothing heard - normal if no other MeshCore nodes are in range")
        if counters["unparsable_frames"]:
            bad(
                f"{counters['unparsable_frames']} unparsable frame(s) - our decoder "
                "does not understand something this firmware sends. Report the bytes."
            )
            failures += 1
        else:
            ok("every frame the radio sent was understood")

    step("Summary")
    for name, value in client.counters.items():
        print(f"        {name:<20} {value}")
    if failures:
        print(f"\n{RED}{failures} problem(s) found.{OFF}")
    else:
        print(f"\n{GREEN}Bring-up passed. This radio is usable for a REMP test.{OFF}")

    await client.disconnect()
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="meshcore-bringup",
        description="Connect to a MeshCore companion radio and report what it is.",
        epilog="Start with the USB companion firmware: one unknown is easier than two.",
    )
    parser.add_argument("link", help="serial:/dev/ttyACM0 | ble:<address> | tcp:host:port | sim")
    parser.add_argument(
        "--listen",
        type=float,
        metavar="SECONDS",
        help="watch what the mesh sends after the handshake",
    )
    parser.add_argument("--send-test", action="store_true", help="transmit one REMP-sized datagram")
    parser.add_argument(
        "--duty-cycle",
        type=int,
        metavar="N",
        help="transmit N datagrams and report the achieved rate",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="show the adapter's own log output as well",
    )
    args = parser.parse_args(argv)

    # The adapter logs its failures, and this tool reports the same failures in
    # a form a person can act on. Without this the connect error is printed
    # twice, which reads like two separate faults. --verbose is for when you
    # want the library's view instead.
    logging.basicConfig(
        format=f"  {DIM}log{OFF}   %(name)s: %(message)s",
        level=logging.DEBUG if args.verbose else logging.ERROR,
    )
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
