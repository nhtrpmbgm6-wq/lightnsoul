"""Scenario definition for the REMP network simulator.

The brief's reference scenario is 100 smartphones, 20 AirLink mesh nodes, 5
noodsteunpunten, 3 MeshCore gateways, 10 LoRa repeaters and 1 DARES gateway.
:data:`REFERENCE_SCENARIO` is exactly that; everything else is a variation on
it, so a run can be compared against the reference rather than against a
scenario that quietly changed.
"""

from __future__ import annotations

import dataclasses
import enum


class NodeKind(enum.StrEnum):
    PHONE = "phone"
    """A citizen's handset: AirLink only, battery-limited, mobile."""
    AIRLINK_NODE = "airlink-node"
    """A fixed AirLink relay - a phone left on a windowsill, a spare handset."""
    SUPPORT_POST = "support-post"
    """Noodsteunpunt: AirLink plus a MeshCore radio, mains or generator powered."""
    MESHCORE_GATEWAY = "meshcore-gateway"
    """A gateway service with a companion radio and possibly an IP uplink."""
    LORA_REPEATER = "lora-repeater"
    """A MeshCore repeater: extends LoRa range, carries nothing else."""
    DARES_GATEWAY = "dares-gateway"
    """The professional backhaul.  Modelled as a high-latency, high-reliability
    link; the transport itself is not implemented (see docs/research)."""


@dataclasses.dataclass(frozen=True, slots=True)
class Impairments:
    """Every impairment the brief requires the simulator to support."""

    airlink_packet_loss: float = 0.05
    lora_packet_loss: float = 0.12
    """LoRa loses more: longer range, lower SNR, duty-cycle contention."""
    airlink_latency_ms: float = 150.0
    lora_latency_ms: float = 3500.0
    latency_jitter: float = 0.4
    """Fraction of the base latency applied as +/- jitter."""
    duplicate_probability: float = 0.05
    battery_drain_per_send: float = 0.04
    """Percent of battery per transmitted unit on a phone."""
    battery_drain_per_minute: float = 0.35
    gateway_failure_probability: float = 0.0
    """Chance per tick that a gateway goes down."""
    partition_at_minute: float | None = None
    """When set, the network splits in two at this point in the run."""
    partition_heals_at_minute: float | None = None
    node_movement_m_per_minute: float = 25.0
    """How far a mobile phone wanders per minute."""
    clock_drift_seconds: float = 0.0
    """Maximum absolute clock offset applied per node."""

    lora_units_per_minute: float = 12.0
    """LoRa airtime budget per node, in 163-byte datagrams per minute.

    This is the single most important constraint in the whole model and it is
    easy to leave out.  LoRa in EU868 is duty-cycle limited by regulation, and a
    MeshCore datagram at typical spreading factors occupies a few hundred
    milliseconds of airtime.  A node therefore cannot simply transmit whenever
    it has something to say.

    Without this budget every message gets sent immediately, priority never
    binds, and the simulator reports that a P4 informational broadcast is
    delivered as reliably as a P1 call for help - which is exactly the answer a
    model with infinite airtime is bound to give, and exactly the wrong one."""

    airlink_units_per_minute: float = 240.0
    """Bluetooth has no duty-cycle regulation; the limit here is contention and
    the handset's own radio scheduling, so it is far more generous."""


@dataclasses.dataclass(frozen=True, slots=True)
class Scenario:
    """A complete simulation setup."""

    name: str
    phones: int = 100
    airlink_nodes: int = 20
    support_posts: int = 5
    meshcore_gateways: int = 3
    lora_repeaters: int = 10
    dares_gateways: int = 1

    area_m: float = 800.0
    """Side of the square the nodes are scattered over.

    800 m with 100 handsets is roughly the density of an affected residential
    neighbourhood - about one phone per 6400 m2 - which is the geometry this
    platform is for.  It is *not* a claim that a phone mesh works at arbitrary
    density; the ``sparse`` stress scenario below models the case where it does
    not, and the expected result there is a partitioned network.
    """
    airlink_range_m: float = 80.0
    """Conservative outdoor phone-to-phone BLE range.

    Bluetooth 5 coded PHY reaches considerably further in the open; 80 m is a
    deliberately pessimistic figure for an urban setting with walls, bodies and
    interference between the handsets.
    """
    lora_range_m: float = 3000.0

    duration_minutes: float = 30.0
    tick_seconds: float = 5.0
    messages_per_minute: float = 12.0
    p1_fraction: float = 0.12
    """Share of generated traffic that is life-threatening."""

    impairments: Impairments = dataclasses.field(default_factory=Impairments)
    seed: int = 20260827

    @property
    def total_nodes(self) -> int:
        return (
            self.phones
            + self.airlink_nodes
            + self.support_posts
            + self.meshcore_gateways
            + self.lora_repeaters
            + self.dares_gateways
        )

    @property
    def ticks(self) -> int:
        return int(self.duration_minutes * 60 / self.tick_seconds)


#: The scenario the brief specifies, used as the baseline for every comparison.
REFERENCE_SCENARIO = Scenario(name="reference")

#: A small scenario for fast tests and CI.
SMOKE_SCENARIO = Scenario(
    name="smoke",
    phones=10,
    airlink_nodes=3,
    support_posts=2,
    meshcore_gateways=1,
    lora_repeaters=2,
    dares_gateways=1,
    area_m=220.0,
    duration_minutes=3.0,
    messages_per_minute=20.0,
)

#: The failure scenarios the platform is required to survive.
STRESS_SCENARIOS: dict[str, Scenario] = {
    "lossy": dataclasses.replace(
        REFERENCE_SCENARIO,
        name="lossy",
        impairments=Impairments(airlink_packet_loss=0.30, lora_packet_loss=0.35),
    ),
    "partitioned": dataclasses.replace(
        REFERENCE_SCENARIO,
        name="partitioned",
        # Early enough that a short CI run still exercises it: a scenario whose
        # impairment never fires reports the same numbers as the baseline and
        # looks like it passed.
        impairments=Impairments(partition_at_minute=3.0, partition_heals_at_minute=9.0),
    ),
    "gateway-failure": dataclasses.replace(
        REFERENCE_SCENARIO,
        name="gateway-failure",
        impairments=Impairments(gateway_failure_probability=0.004),
    ),
    "flat-batteries": dataclasses.replace(
        REFERENCE_SCENARIO,
        name="flat-batteries",
        # Aggressive enough that handsets actually go flat inside a short run.
        # A stress scenario whose impairment never fires reports the same
        # numbers as the baseline and looks like it passed.
        impairments=Impairments(battery_drain_per_send=1.2, battery_drain_per_minute=9.0),
    ),
    "duplicates": dataclasses.replace(
        REFERENCE_SCENARIO,
        name="duplicates",
        impairments=Impairments(duplicate_probability=0.45),
    ),
    "sparse": dataclasses.replace(
        REFERENCE_SCENARIO,
        name="sparse",
        area_m=2500.0,
        # The honest counter-case: spread the same 100 handsets over ten times
        # the area and the phone mesh stops being a mesh.  The expected result
        # is a low delivery ratio, and a run that reported otherwise would mean
        # the model was lying.
    ),
    "clock-drift": dataclasses.replace(
        REFERENCE_SCENARIO,
        name="clock-drift",
        impairments=Impairments(clock_drift_seconds=900.0, lora_units_per_minute=6.0),
    ),
}
