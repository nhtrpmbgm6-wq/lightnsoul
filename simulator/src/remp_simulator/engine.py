"""The REMP network simulator.

Deliberately a deterministic, tick-driven model rather than an asyncio one.
A hundred handsets exchanging thousands of frames under injected loss needs to
be *reproducible*: a run that fails must fail the same way when re-run with the
same seed, or debugging it is guesswork.  ``asyncio`` scheduling is not
reproducible at that scale, so the event loop is replaced by an explicit clock.

What is real and what is modelled
---------------------------------
Real, exercising the production code paths:

* REMP frames - encoded, signed and decoded by :mod:`remp` and
  :mod:`remp_crypto`, so a frame that would not fit a LoRa datagram does not
  fit here either;
* deduplication, via the same :class:`~remp_crypto.DeduplicationCache`;
* hop counting, ttl expiry and relay rules, from :class:`remp.Frame`;
* store-and-forward with priority ordering and exponential backoff.

Modelled, because the physics is not the point:

* radio propagation - a distance threshold with a loss curve, not a link budget;
* battery - a linear drain per transmission plus an idle drain;
* the DARES uplink - high latency, high reliability, no protocol.

Every modelled part is one function, named, so it can be replaced by a better
model without touching the rest.
"""

from __future__ import annotations

import dataclasses
import heapq
import logging
import math
import random
from collections.abc import Iterator

from remp import (
    BROADCAST_ID,
    Category,
    EmergencyPayload,
    Flags,
    Frame,
    Location,
    MessageType,
    Priority,
    clamp_timestamp,
    derive_message_id,
    short_id,
)
from remp.constants import MESHCORE_GRP_DATA_MTU, REMP_EPOCH
from remp_crypto import DeduplicationCache, DeviceIdentity
from routing_engine.policy import (
    CARRY_FORWARD_ATTEMPTS,
    CARRY_FORWARD_INTERVAL_SECONDS,
    DEFAULT_POLICIES,
    backoff_delay,
)

from .metrics import MessageRecord, RunMetrics
from .scenario import Impairments, NodeKind, Scenario

logger = logging.getLogger("remp.simulator")

#: Which bearer a node kind can use.  ``airlink`` is the phone mesh, ``lora``
#: is MeshCore, ``uplink`` is IP/DARES out of the local area.
BEARERS: dict[NodeKind, frozenset[str]] = {
    NodeKind.PHONE: frozenset({"airlink"}),
    NodeKind.AIRLINK_NODE: frozenset({"airlink"}),
    NodeKind.SUPPORT_POST: frozenset({"airlink", "lora"}),
    NodeKind.MESHCORE_GATEWAY: frozenset({"lora", "uplink"}),
    NodeKind.LORA_REPEATER: frozenset({"lora"}),
    NodeKind.DARES_GATEWAY: frozenset({"uplink"}),
}

#: Nodes that count as "the message got out of the neighbourhood".
GATEWAY_KINDS = frozenset({NodeKind.MESHCORE_GATEWAY, NodeKind.DARES_GATEWAY})


@dataclasses.dataclass(slots=True)
class QueuedFrame:
    """A frame waiting in a node's outbox."""

    frame: Frame
    due_at: float
    attempts: int = 0
    origin_id: str = ""
    carry: bool = False
    """True when this node is relaying on someone else's behalf."""

    def sort_key(self) -> tuple[int, float]:
        return (int(self.frame.priority), self.due_at)


@dataclasses.dataclass(slots=True)
class SimNode:
    """One node in the simulated network."""

    name: str
    kind: NodeKind
    identity: DeviceIdentity
    x: float
    y: float
    battery: float = 100.0
    alive: bool = True
    partition: str = ""
    clock_offset: float = 0.0
    """Per-node clock error, in seconds.  Exercises requirement 20's clock drift."""
    sequence: int = 0
    outbox: list[QueuedFrame] = dataclasses.field(default_factory=list)
    dedup: DeduplicationCache = dataclasses.field(
        default_factory=lambda: DeduplicationCache(capacity=2048, ttl_seconds=3600)
    )
    delivered_here: set[str] = dataclasses.field(default_factory=set)
    units_sent: int = 0
    units_received: int = 0
    airtime: dict[str, float] = dataclasses.field(default_factory=dict)
    """Token bucket of remaining airtime per bearer, in datagrams."""
    units_deferred: int = 0
    """Transmissions the airtime budget refused, i.e. congestion."""

    @property
    def bearers(self) -> frozenset[str]:
        return BEARERS[self.kind]

    @property
    def is_gateway(self) -> bool:
        return self.kind in GATEWAY_KINDS

    @property
    def mobile(self) -> bool:
        return self.kind is NodeKind.PHONE

    def distance_to(self, other: SimNode) -> float:
        return math.hypot(self.x - other.x, self.y - other.y)


class Simulation:
    """A complete simulation run."""

    def __init__(self, scenario: Scenario) -> None:
        self.scenario = scenario
        self.impairments = scenario.impairments
        self.rng = random.Random(scenario.seed)
        self.now = 0.0
        self.metrics = RunMetrics(scenario=scenario.name)
        self.nodes: list[SimNode] = []
        self._by_name: dict[str, SimNode] = {}
        #: In-flight transmissions: (arrival_time, sequence, receiver, frame_bytes, hops)
        self._in_flight: list[tuple[float, int, str, bytes, str]] = []
        self._flight_counter = 0
        self._build_nodes()

    # ---- construction -------------------------------------------------------

    def _build_nodes(self) -> None:
        counts = [
            (NodeKind.PHONE, self.scenario.phones),
            (NodeKind.AIRLINK_NODE, self.scenario.airlink_nodes),
            (NodeKind.SUPPORT_POST, self.scenario.support_posts),
            (NodeKind.MESHCORE_GATEWAY, self.scenario.meshcore_gateways),
            (NodeKind.LORA_REPEATER, self.scenario.lora_repeaters),
            (NodeKind.DARES_GATEWAY, self.scenario.dares_gateways),
        ]
        for kind, count in counts:
            for index in range(count):
                node = SimNode(
                    name=f"{kind}-{index:03d}",
                    kind=kind,
                    identity=DeviceIdentity.generate(),
                    x=self.rng.uniform(0, self.scenario.area_m),
                    y=self.rng.uniform(0, self.scenario.area_m),
                    clock_offset=self.rng.uniform(
                        -self.impairments.clock_drift_seconds,
                        self.impairments.clock_drift_seconds,
                    ),
                )
                self.nodes.append(node)
                self._by_name[node.name] = node

        # Fixed infrastructure is placed on a grid rather than at random, which
        # is how it is actually sited: a support post covers an area, it does
        # not land where a die falls.  The same applies to AirLink relay nodes -
        # a spare handset left on a windowsill is placed to fill a gap.
        for kind in (
            NodeKind.SUPPORT_POST,
            NodeKind.AIRLINK_NODE,
            NodeKind.LORA_REPEATER,
            NodeKind.MESHCORE_GATEWAY,
        ):
            self._place_on_grid([n for n in self.nodes if n.kind is kind])

    def _place_on_grid(self, nodes: list[SimNode]) -> None:
        if not nodes:
            return
        per_side = max(1, math.ceil(math.sqrt(len(nodes))))
        step = self.scenario.area_m / per_side
        for index, node in enumerate(nodes):
            node.x = (index % per_side + 0.5) * step
            node.y = (index // per_side + 0.5) * step

    # ---- radio model --------------------------------------------------------

    def _range_for(self, bearer: str) -> float:
        return (
            self.scenario.airlink_range_m if bearer == "airlink" else self.scenario.lora_range_m
        )

    def _loss_for(self, bearer: str, distance: float) -> float:
        """Base loss plus a term that rises as the link approaches its limit."""
        base = (
            self.impairments.airlink_packet_loss
            if bearer == "airlink"
            else self.impairments.lora_packet_loss
        )
        reach = self._range_for(bearer)
        margin = 1.0 - min(1.0, distance / reach) if reach else 0.0
        return min(0.95, base + (1.0 - margin) * 0.25)

    def _latency_for(self, bearer: str) -> float:
        base = (
            self.impairments.airlink_latency_ms
            if bearer == "airlink"
            else self.impairments.lora_latency_ms
        )
        jitter = self.rng.uniform(-1.0, 1.0) * self.impairments.latency_jitter * base
        return max(0.01, (base + jitter) / 1000.0)

    def _neighbours(self, node: SimNode, bearer: str) -> Iterator[SimNode]:
        reach = self._range_for(bearer)
        for other in self.nodes:
            if other is node or not other.alive:
                continue
            if bearer not in other.bearers:
                continue
            if other.partition != node.partition:
                continue
            if node.distance_to(other) <= reach:
                yield other

    # ---- transmission -------------------------------------------------------

    def _refill_airtime(self) -> None:
        """Top up every node's token bucket for this tick.

        Buckets are capped at one minute's worth so that a node which has been
        quiet cannot burst an unbounded backlog onto a shared channel the moment
        it has something to say.
        """
        fraction = self.scenario.tick_seconds / 60.0
        for node in self.nodes:
            for bearer in node.bearers:
                budget = self._budget_for(bearer)
                node.airtime[bearer] = min(
                    budget, node.airtime.get(bearer, budget) + budget * fraction
                )

    def _budget_for(self, bearer: str) -> float:
        if bearer == "lora":
            return self.impairments.lora_units_per_minute
        if bearer == "airlink":
            return self.impairments.airlink_units_per_minute
        return float("inf")  # an IP or professional uplink is not duty limited

    def _transmit(self, sender: SimNode, frame: Frame, hops: int) -> bool:
        """Broadcast ``frame`` on the bearers the sender has airtime for.

        Returns whether the transmission physically happened on at least one
        bearer - not whether anyone heard it, which a transmitter cannot know.
        """
        if not sender.alive:
            return False
        encoded = frame.encode()
        # A frame that will not fit a MeshCore datagram would be fragmented by
        # the real transport.  The simulator models that cost as extra units
        # rather than reimplementing reassembly.
        units = max(1, math.ceil(len(encoded) / MESHCORE_GRP_DATA_MTU))
        transmitted = False

        for bearer in sorted(sender.bearers):
            if bearer == "uplink":
                # An uplink hands the frame straight to every other uplink node:
                # once a message is on IP or professional backhaul, geography
                # stops mattering.
                for other in self.nodes:
                    if other is sender or not other.alive or "uplink" not in other.bearers:
                        continue
                    self._schedule(other, encoded, 0.4, sender.name)
                transmitted = True
                continue

            if sender.airtime.get(bearer, 0.0) < units:
                # Out of airtime on this bearer this tick.  The frame stays
                # queued; because the outbox is drained in priority order, the
                # airtime that does exist goes to the most urgent traffic.
                sender.units_deferred += units
                continue
            sender.airtime[bearer] -= units

            heard_by = list(self._neighbours(sender, bearer))
            self.metrics.units_transmitted += units
            sender.units_sent += units
            self._drain(sender, self.impairments.battery_drain_per_send * units)
            transmitted = True

            for receiver in heard_by:
                distance = sender.distance_to(receiver)
                if self.rng.random() < self._loss_for(bearer, distance):
                    self.metrics.units_lost += units
                    continue
                copies = (
                    2 if self.rng.random() < self.impairments.duplicate_probability else 1
                )
                for _ in range(copies):
                    self.metrics.units_delivered += units
                    self._schedule(receiver, encoded, self._latency_for(bearer), sender.name)
        del hops
        return transmitted

    def _schedule(self, receiver: SimNode, encoded: bytes, delay: float, via: str) -> None:
        self._flight_counter += 1
        heapq.heappush(
            self._in_flight,
            (self.now + delay, self._flight_counter, receiver.name, encoded, via),
        )

    def _drain(self, node: SimNode, amount: float) -> None:
        if node.kind not in (NodeKind.PHONE, NodeKind.AIRLINK_NODE):
            return  # posts, gateways and repeaters are mains or solar powered
        node.battery -= amount
        self.metrics.battery_consumed_percent += amount
        if node.battery <= 0 and node.alive:
            node.battery = 0.0
            node.alive = False
            self.metrics.nodes_dead += 1
            logger.debug("%s went flat at t=%.0fs", node.name, self.now)

    # ---- reception ----------------------------------------------------------

    def _deliver_due(self) -> None:
        while self._in_flight and self._in_flight[0][0] <= self.now:
            _, _, receiver_name, encoded, via = heapq.heappop(self._in_flight)
            receiver = self._by_name[receiver_name]
            if not receiver.alive:
                continue
            receiver.units_received += 1
            try:
                frame = Frame.decode(encoded)
            except Exception:
                continue

            message_id = short_id(frame.message_id)
            if not receiver.dedup.add(frame.message_id):
                record = self.metrics.messages.get(message_id)
                if record is not None:
                    record.duplicates_suppressed += 1
                continue

            receiver.delivered_here.add(message_id)
            record = self.metrics.messages.get(message_id)
            if record is not None:
                if receiver.is_gateway and not record.reached_gateway:
                    record.reached_gateway = True
                    self.metrics.record_delivered(
                        message_id, self.now, frame.hop_count, receiver.name
                    )
                elif not record.delivered and frame.destination_id != BROADCAST_ID:
                    if frame.destination_id == receiver.identity.node_id:
                        self.metrics.record_delivered(
                            message_id, self.now, frame.hop_count, receiver.name
                        )

            # Relay onward if the frame still has budget and we are not the
            # final destination.  This is the real Frame.relay_allowed rule.
            if frame.relay_allowed and frame.source_id != receiver.identity.node_id:
                if receiver.is_gateway and record is not None and record.reached_gateway:
                    continue  # the gateway consumes it; no need to re-flood
                receiver.outbox.append(
                    QueuedFrame(
                        frame=frame.with_hop(),
                        due_at=self.now + self.rng.uniform(0.0, 1.5),
                        origin_id=message_id,
                        carry=True,
                    )
                )
            del via

    # ---- generation ---------------------------------------------------------

    def _generate_traffic(self) -> None:
        expected = self.scenario.messages_per_minute * (self.scenario.tick_seconds / 60.0)
        count = int(expected) + (1 if self.rng.random() < (expected % 1) else 0)
        senders = [n for n in self.nodes if n.alive and n.kind is NodeKind.PHONE]
        if not senders:
            return
        for _ in range(count):
            self._create_emergency(self.rng.choice(senders))

    def _create_emergency(self, sender: SimNode) -> Frame:
        sender.sequence += 1
        # Clock drift is applied to the *sender's* view of time, which is what a
        # phone with no NTP actually has.  clamp_timestamp is what stops a badly
        # wrong clock from making the device unable to transmit at all.
        timestamp = clamp_timestamp(int(REMP_EPOCH + self.now + sender.clock_offset))
        priority = (
            Priority.P1
            if self.rng.random() < self.scenario.p1_fraction
            else self.rng.choice([Priority.P2, Priority.P3, Priority.P4])
        )
        category = self.rng.choice(list(Category))
        frame = sender.identity.sign_frame(
            Frame(
                message_type=MessageType.EMERGENCY,
                message_id=derive_message_id(
                    sender.identity.node_id, sender.sequence, timestamp
                ),
                source_id=sender.identity.node_id,
                timestamp=timestamp,
                priority=priority,
                category=category,
                sequence=sender.sequence,
                location=Location(
                    52.0 + sender.y / 111_000.0, 4.8 + sender.x / 70_000.0, 12.0
                ),
                payload=EmergencyPayload(
                    description=f"melding {sender.name}",
                    people_affected=self.rng.randint(0, 4),
                ).encode(),
                flags=Flags.RELAY_OK | Flags.REQUEST_ACK,
            )
        )
        message_id = short_id(frame.message_id)
        self.metrics.record_created(
            MessageRecord(
                message_id=message_id,
                priority=priority.name,
                origin=sender.name,
                created_at=self.now,
            )
        )
        sender.dedup.add(frame.message_id)
        sender.outbox.append(
            QueuedFrame(frame=frame, due_at=self.now, origin_id=message_id)
        )
        return frame

    # ---- store and forward --------------------------------------------------

    def _pump_outboxes(self) -> None:
        self._refill_airtime()
        total_depth = 0
        for node in self.nodes:
            if not node.alive:
                total_depth += len(node.outbox)
                continue
            node.outbox.sort(key=QueuedFrame.sort_key)
            remaining: list[QueuedFrame] = []
            for queued in node.outbox:
                if queued.due_at > self.now:
                    remaining.append(queued)
                    continue
                policy = DEFAULT_POLICIES[queued.frame.priority]
                queued.attempts += 1
                record = self.metrics.messages.get(queued.origin_id)
                if record is not None and queued.frame.source_id == node.identity.node_id:
                    record.attempts = queued.attempts

                sent = self._transmit(node, queued.frame, queued.frame.hop_count)
                delivered = (
                    record is not None and record.delivered and record.reached_gateway
                )
                if delivered or not sent:
                    continue

                if queued.carry:
                    # Carry-forward: hold a relayed frame and re-offer it a few
                    # times, so a node that later moves within range of a peer
                    # it could not reach still passes the message on.  This is
                    # what heals a partition, and mirrors Outbox.enqueue_relay.
                    if queued.attempts < CARRY_FORWARD_ATTEMPTS:
                        queued.due_at = self.now + CARRY_FORWARD_INTERVAL_SECONDS
                        remaining.append(queued)
                elif queued.attempts < policy.retry_limit:
                    queued.due_at = self.now + backoff_delay(
                        policy, queued.attempts, self.rng.uniform(0.0, 0.3)
                    )
                    remaining.append(queued)
            node.outbox = remaining
            total_depth += len(node.outbox)
        self.metrics.sample_queue(total_depth)

    # ---- impairments over time ----------------------------------------------

    def _apply_dynamics(self) -> None:
        minute = self.now / 60.0
        impairments = self.impairments

        if impairments.partition_at_minute is not None and minute >= impairments.partition_at_minute:
            healed = (
                impairments.partition_heals_at_minute is not None
                and minute >= impairments.partition_heals_at_minute
            )
            midpoint = self.scenario.area_m / 2
            for node in self.nodes:
                node.partition = "" if healed else ("north" if node.y < midpoint else "south")

        for node in self.nodes:
            if node.mobile and node.alive:
                step = impairments.node_movement_m_per_minute * (
                    self.scenario.tick_seconds / 60.0
                )
                node.x = min(
                    self.scenario.area_m, max(0.0, node.x + self.rng.uniform(-step, step))
                )
                node.y = min(
                    self.scenario.area_m, max(0.0, node.y + self.rng.uniform(-step, step))
                )
            if node.alive:
                self._drain(
                    node,
                    impairments.battery_drain_per_minute * (self.scenario.tick_seconds / 60.0),
                )
            if (
                node.is_gateway
                and node.alive
                and impairments.gateway_failure_probability > 0
                and self.rng.random() < impairments.gateway_failure_probability
            ):
                node.alive = False
                logger.info("gateway %s failed at t=%.0fs", node.name, self.now)

    # ---- run ----------------------------------------------------------------

    def run(self) -> RunMetrics:
        for _ in range(self.scenario.ticks):
            self._apply_dynamics()
            self._generate_traffic()
            self._pump_outboxes()
            self.now += self.scenario.tick_seconds
            self._deliver_due()
        # Let anything still in flight land before measuring.
        self.now += 60.0
        self._deliver_due()
        self.metrics.duration_seconds = self.now
        return self.metrics


def run_scenario(scenario: Scenario) -> RunMetrics:
    """Convenience wrapper: build and run one scenario."""
    return Simulation(scenario).run()
