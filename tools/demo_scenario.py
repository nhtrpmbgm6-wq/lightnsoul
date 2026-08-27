"""The demonstration scenario from requirement 27, end to end and runnable.

    python tools/demo_scenario.py

Every step below runs the real production code paths: real REMP frames, real
Ed25519 signatures, real MeshCore Companion Protocol datagrams, the real
gateway with its real database, and the real routing engine.  What is simulated
is only the radio: the AirLink phone mesh uses the behavioural simulator (no
public AirLink interface exists), and the LoRa side uses two simulated MeshCore
companion radios speaking the documented protocol to each other.

The scenario:

  1. Mobile internet is switched off.
  2. Wi-Fi is switched off.
  3. Citizen A makes a medical P1 report.
  4. It travels over Bluetooth to Citizen B / a local bridge.
  5. The bridge hands it to MeshCore.
  6. MeshCore LoRa carries it to the noodsteunpunt.
  7. The gateway receives it.
  8. The dashboard shows it.
  9. The operator acknowledges receipt.
 10. The ACK returns over the same or an alternative route.
 11. Citizen A sees: MELDING ONTVANGEN.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for path in (
    "packages/remp-protocol/src",
    "packages/crypto/src",
    "packages/transport-core/src",
    "packages/routing-engine/src",
    "packages/meshcore-adapter/src",
    "packages/airlink-adapter/src",
    "apps/gateway",
):
    sys.path.insert(0, str(ROOT / path))

from airlink_adapter import (  # noqa: E402
    AirLinkMeshSimulator,
    AirLinkTransport,
    SimulatedAirLinkBackend,
    SimulatedPhone,
)
from gateway.config import GatewayConfig  # noqa: E402
from gateway.service import GatewayService  # noqa: E402
from meshcore_adapter import SimulatedCompanionLink  # noqa: E402
from meshcore_adapter.transport import MeshCoreBLETransport  # noqa: E402
from remp import (  # noqa: E402
    AckKind,
    AckPayload,
    Category,
    EmergencyPayload,
    Flags,
    Frame,
    Location,
    MessageStatus,
    MessageType,
    Priority,
    clamp_timestamp,
    derive_message_id,
    short_id,
)
from remp_crypto import DeviceIdentity, SequenceCounter  # noqa: E402
from routing_engine import (  # noqa: E402
    MemoryMessageStore,
    Outbox,
    ReceivedMessage,
    ReceivePipeline,
    RoutingEngine,
    UnknownSenderPolicy,
)
from transport_core import TransportRegistry  # noqa: E402

STEP = 0


def step(text: str) -> None:
    global STEP
    STEP += 1
    print(f"\n\033[1m{STEP:2d}. {text}\033[0m")


def detail(text: str) -> None:
    print(f"      {text}")


class Citizen:
    """A handset: AirLink only, no radio of its own, no internet."""

    def __init__(self, name: str, mesh: AirLinkMeshSimulator, position: tuple[float, float]):
        self.name = name
        self.identity = DeviceIdentity.generate()
        self.sequence = SequenceCounter()
        self.registry = TransportRegistry()
        backend = SimulatedAirLinkBackend(SimulatedPhone(name, position), mesh)
        self.registry.register(AirLinkTransport(backend))
        self.engine = RoutingEngine(self.registry)
        self.outbox = Outbox(MemoryMessageStore(), self.engine)
        self.pipeline = ReceivePipeline(
            self.identity,
            self.engine,
            unknown_sender_policy=UnknownSenderPolicy.ACCEPT_UNVERIFIED,
            relay_sink=self.outbox.enqueue_relay,
        )
        self.received: list[ReceivedMessage] = []
        self.pipeline.on_message(self._collect)
        self._task: asyncio.Task[None] | None = None

    async def _collect(self, message: ReceivedMessage) -> None:
        self.received.append(message)

    async def start(self) -> None:
        await self.registry.start()
        self._task = asyncio.create_task(self._pump())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
        await self.registry.stop()

    async def _pump(self) -> None:
        while True:
            inbound = await self.registry.receive(timeout=0.2)
            if inbound is not None:
                await self.pipeline.process(inbound)
            await self.outbox.run_once()

    def report_emergency(self, description: str, latitude: float, longitude: float) -> Frame:
        now = clamp_timestamp(int(time.time()))
        sequence = self.sequence.next()
        frame = self.identity.sign_frame(
            Frame(
                message_type=MessageType.EMERGENCY,
                message_id=derive_message_id(self.identity.node_id, sequence, now),
                source_id=self.identity.node_id,
                timestamp=now,
                priority=Priority.P1,
                category=Category.MEDICAL,
                sequence=sequence,
                location=Location(latitude, longitude, 8.0),
                payload=EmergencyPayload(description=description, people_affected=2).encode(),
                flags=Flags.RELAY_OK | Flags.REQUEST_ACK,
            )
        )
        self.outbox.enqueue(frame)
        return frame

    def status_of(self, message_id: bytes) -> MessageStatus | None:
        entry = self.outbox._store.get(message_id)
        return None if entry is None else entry.status


class Bridge:
    """The AirLink bridge: hears the phone mesh, speaks MeshCore.

    This is the node the brief calls an AirLink Bridge.  Because AirLink has no
    public interface, the phone-mesh side is the behavioural simulator; the
    MeshCore side is the real, documented Companion Protocol.
    """

    def __init__(self, mesh: AirLinkMeshSimulator, link: SimulatedCompanionLink):
        self.identity = DeviceIdentity.generate()
        self.registry = TransportRegistry()
        backend = SimulatedAirLinkBackend(SimulatedPhone("bridge", (20.0, 0.0)), mesh)
        self.registry.register(AirLinkTransport(backend))
        self.registry.register(MeshCoreBLETransport(link))
        self.engine = RoutingEngine(self.registry)
        self.outbox = Outbox(MemoryMessageStore(), self.engine)
        self.pipeline = ReceivePipeline(
            self.identity,
            self.engine,
            unknown_sender_policy=UnknownSenderPolicy.RELAY_ONLY,
            relay_sink=self.outbox.enqueue_relay,
            relay_enabled=True,
        )
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        await self.registry.start()
        self._task = asyncio.create_task(self._pump())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
        await self.registry.stop()

    async def _pump(self) -> None:
        while True:
            inbound = await self.registry.receive(timeout=0.2)
            if inbound is not None:
                await self.pipeline.process(inbound)
            await self.outbox.run_once()


async def wait_for(predicate, timeout: float, description: str) -> bool:
    """Poll ``predicate`` until it is true or ``timeout`` elapses.

    The timeouts below are deliberately generous. A healthy run completes each
    step in well under a second, so a long timeout costs nothing; but a first
    send attempt that lands before the bridge has finished connecting falls into
    the P1 backoff schedule (5 s, then 10 s, then 20 s), and a timeout tuned to
    the happy path turns that into an intermittently failing demonstration.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.1)
    print(f"      TIMED OUT waiting for {description} after {timeout:.0f}s")
    return False


async def run() -> int:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    print("\n\033[1mREMP demonstration scenario\033[0m")
    print("Requirement 27, end to end, over real protocol code.\n")

    step("Mobile internet is switched off.")
    detail("No transport in this scenario uses IP. The gateway's IP transport")
    detail("is disabled outright, so there is nothing to fall back to.")

    step("Wi-Fi is switched off.")
    detail("Same: nothing below depends on an IP network existing.")

    # --- build the network -------------------------------------------------
    mesh = AirLinkMeshSimulator(range_m=45.0, packet_loss=0.02, seed=27)
    citizen_radio = SimulatedCompanionLink("bridge-radio")
    post_radio = SimulatedCompanionLink("steunpunt-radio")
    citizen_radio.peer_with(post_radio)  # one LoRa mesh

    alice = Citizen("burger-A", mesh, (0.0, 0.0))
    bob = Citizen("burger-B", mesh, (30.0, 0.0))
    bridge = Bridge(mesh, citizen_radio)

    data_dir = Path(tempfile.mkdtemp(prefix="remp-demo-"))
    config = GatewayConfig(
        node_name="Noodsteunpunt Noord",
        data_dir=data_dir,
        keystore_passphrase="demo-passphrase",
        api_token="demo-token",
        enable_meshcore=False,  # we attach the radio by hand, below
        enable_ip=False,  # requirement: no IP anywhere in this scenario
        enable_airlink=False,
        outbox_tick_seconds=0.5,
    )
    gateway = GatewayService(config)
    gateway.registry.register(MeshCoreBLETransport(post_radio))

    await alice.start()
    await bob.start()
    await bridge.start()
    await gateway.start()

    try:
        # --- step 3 --------------------------------------------------------
        step("Citizen A makes a medical P1 report.")
        frame = alice.report_emergency("Beknelling onder puin, twee personen", 52.37021, 4.89516)
        encoded = frame.encode()
        detail(f"message id     {short_id(frame.message_id)}")
        detail(f"priority       {frame.priority.name} / {frame.category.name}")
        detail(f"position       {frame.location.latitude}, {frame.location.longitude}")
        detail(f"signed         yes, Ed25519, {len(frame.signature)} bytes")
        detail(f"encoded size   {len(encoded)} bytes")
        assert len(encoded) <= 163, "a P1 report must fit one MeshCore datagram"
        detail("fits a single MeshCore GRP_DATA datagram (limit 163 bytes)")

        # --- step 4 --------------------------------------------------------
        step("The report travels over Bluetooth to Citizen B and the bridge.")
        heard = await wait_for(
            lambda: any(
                short_id(m.frame.message_id) == short_id(frame.message_id) for m in bob.received
            ),
            timeout=30.0,
            description="citizen B to hear the report",
        )
        if heard:
            received = bob.received[-1]
            detail(f"citizen B received it over {received.transport}")
            detail(f"hop count      {received.frame.hop_count}")
            detail(
                "verified       "
                + ("yes" if received.verified else "no - sender not yet known to B")
            )

        # --- steps 5 and 6 -------------------------------------------------
        step("The AirLink bridge hands the report to MeshCore, which carries it over LoRa.")
        await wait_for(
            lambda: any(dt == 0xFF10 for _, dt, _ in citizen_radio.sent_datagrams),
            timeout=30.0,
            description="the bridge to transmit on MeshCore",
        )
        detail(f"datagrams sent on the LoRa side: {len(citizen_radio.sent_datagrams)}")
        for channel, data_type, payload in citizen_radio.sent_datagrams[:3]:
            detail(f"  channel {channel}  data_type {data_type:#06x}  {len(payload)} bytes")

        # --- step 7 --------------------------------------------------------
        step("The gateway at the noodsteunpunt receives the report.")
        arrived = await wait_for(
            lambda: gateway.repository.message_view(short_id(frame.message_id)) is not None,
            timeout=45.0,
            description="the gateway to store the report",
        )
        if not arrived:
            return 1
        stored = gateway.repository.message_view(short_id(frame.message_id))
        assert stored is not None
        detail(f"stored as      {stored['message_id']}")
        detail(f"text           {stored['text']}")
        detail(f"arrived via    {stored['transport']}")
        detail(f"hop count      {stored['hop_count']}")
        detail(
            "verified       "
            + ("yes" if stored["verified"] else "no - unenrolled citizen, shown as unverified")
        )

        # --- step 8 --------------------------------------------------------
        step("The dashboard shows the report.")
        incidents = gateway.repository.list_incidents()
        for incident in incidents:
            detail(
                f"{incident.priority}  {incident.category:<8} {incident.status:<10} "
                f"{incident.summary}"
            )
            detail(f"       at {incident.latitude}, {incident.longitude}")
        detail(f"live websocket events published: {gateway.events.published}")

        # --- step 9 --------------------------------------------------------
        step("The operator acknowledges receipt.")
        ack = await gateway.acknowledge(
            short_id(frame.message_id),
            kind=AckKind.ACKNOWLEDGED,
            note="eenheid onderweg",
            actor="operator-demo",
            role="operator",
        )
        assert ack is not None
        detail(f"ACK message id {short_id(ack.message_id)}")
        detail(f"addressed to   {short_id(ack.destination_id)} (citizen A)")
        detail(f"priority       {ack.priority.name} - an ACK inherits its subject's urgency")

        # --- step 10 -------------------------------------------------------
        step("The ACK returns over the same route.")
        await wait_for(
            lambda: any(m.frame.message_type is MessageType.ACK for m in alice.received),
            timeout=60.0,
            description="the ACK to reach citizen A",
        )
        acks = [m for m in alice.received if m.frame.message_type is MessageType.ACK]
        if acks:
            payload = AckPayload.decode(acks[-1].frame.payload)
            detail(f"received via   {acks[-1].transport}")
            detail(f"kind           {payload.kind.name}")
            detail(f"note           {payload.note}")
            detail(f"references     {short_id(payload.reference_id)}")
            alice.outbox.mark_acknowledged(payload.reference_id, payload.note)

        # --- step 11 -------------------------------------------------------
        step("Citizen A sees the result.")
        status = alice.status_of(frame.message_id)
        if status is MessageStatus.ACKNOWLEDGED:
            print("\n      \033[1;32m*** MELDING ONTVANGEN ***\033[0m")
            detail("The citizen's handset shows the report was received and confirmed.")
        else:
            print(f"\n      report status: {status}")
            detail("The report has not been acknowledged yet; it stays queued and is retried.")

        # --- what this proved ---------------------------------------------
        print("\n\033[1mWhat this run demonstrated\033[0m")
        network = gateway.network_status()
        print(f"  gateway node id            {network['node_id']}")
        print(
            f"  transports available       "
            f"{[t['kind'] for t in network['transports'] if t['status'] == 'CONNECTED']}"
        )
        print("  IP used anywhere           no")
        print(f"  frames handled by gateway  {network['pipeline']['received']}")
        print(f"  incidents open             {network['statistics']['incidents_open']}")
        print(f"  AirLink                    {network['airlink']['summary'][:60]}...")
        print(f"\n  gateway data written to    {data_dir}")
        print(
            f"  start the dashboard with:  REMP_DATA_DIR={data_dir} "
            "REMP_KEYSTORE_PASSPHRASE=demo-passphrase REMP_API_TOKEN=demo-token "
            "python -m gateway.main"
        )

        return 0 if status is MessageStatus.ACKNOWLEDGED else 1
    finally:
        await alice.stop()
        await bob.stop()
        await bridge.stop()
        await gateway.stop()


def main() -> int:
    return asyncio.run(run())


if __name__ == "__main__":
    raise SystemExit(main())
