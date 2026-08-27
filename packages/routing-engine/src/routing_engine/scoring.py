"""Scoring a transport for a specific frame, with an explanation attached.

Every routing decision the platform makes is recoverable after the fact.  When
an operator asks "why did this P1 go out over satellite instead of the LoRa
gateway", the answer is in the audit log as a list of scored candidates with the
reason each was chosen or rejected.  A routing engine that cannot explain itself
is untestable in a crisis and unauditable afterwards.
"""

from __future__ import annotations

import dataclasses
import enum

from remp import Frame, Priority
from transport_core import EnergyCost, Reachability, TransportKind, TransportProvider

from .policy import MIN_USEFUL_REACHABILITY, PriorityPolicy


class RejectionReason(enum.StrEnum):
    """Why a transport was not considered for this frame."""

    NOT_CONNECTED = "transport is not in a sendable state"
    NO_REACHABILITY = "transport currently reaches no peers"
    FRAME_TOO_LARGE = "frame exceeds the MTU and the transport cannot fragment"
    ENERGY_BUDGET = "energy cost exceeds what this priority may spend"
    MONETARY_BUDGET = "monetary cost exceeds what this priority may spend"
    TRUST_TOO_LOW = "transport trust level is below the policy minimum"
    NO_UNICAST = "frame is addressed but the transport can neither unicast nor broadcast"
    NO_BROADCAST = "frame is a broadcast but the transport cannot broadcast"
    QUARANTINED = "transport has been quarantined after repeated hard failures"


@dataclasses.dataclass(frozen=True, slots=True)
class Candidate:
    """One transport considered for one frame."""

    kind: TransportKind
    score: float
    rejected: RejectionReason | None = None
    components: dict[str, float] = dataclasses.field(default_factory=dict)
    """Per-factor contributions, for the audit log and the dashboard."""

    @property
    def eligible(self) -> bool:
        return self.rejected is None

    def explain(self) -> str:
        if self.rejected is not None:
            return f"{self.kind}: rejected - {self.rejected}"
        breakdown = ", ".join(f"{k}={v:+.2f}" for k, v in sorted(self.components.items()))
        return f"{self.kind}: score {self.score:.2f} ({breakdown})"


#: Weights for the scoring factors.  These are *relative* and only their
#: ordering is load-bearing; they were chosen so that reachability dominates
#: (a bearer that reaches the destination beats a fast one that does not),
#: reliability comes second (an unreliable link wastes a retry cycle), and
#: latency and energy break ties.
WEIGHT_REACHABILITY = 30.0
WEIGHT_RELIABILITY = 25.0
WEIGHT_LATENCY = 12.0
WEIGHT_ENERGY = 10.0
WEIGHT_TRUST = 8.0
WEIGHT_HEADROOM = 6.0
WEIGHT_PEERS = 5.0
WEIGHT_COST = 15.0

#: Latency above this is treated as equally bad; a 40 s HF path and a 400 s one
#: are both "slow" and the difference should not outweigh reachability.
LATENCY_SATURATION_MS = 30_000.0


def score_transport(
    provider: TransportProvider,
    frame: Frame,
    frame_size: int,
    policy: PriorityPolicy,
    *,
    quarantined: bool = False,
) -> Candidate:
    """Score one transport for one frame.

    Returns a :class:`Candidate` that is either eligible with a score, or
    rejected with the specific reason.  Rejection is always a hard constraint;
    scoring only ranks the survivors.
    """
    caps = provider.capabilities
    kind = caps.kind

    if quarantined:
        return Candidate(kind, 0.0, RejectionReason.QUARANTINED)
    if not provider.get_status().can_send:
        return Candidate(kind, 0.0, RejectionReason.NOT_CONNECTED)
    if provider.get_reachability() < MIN_USEFUL_REACHABILITY:
        return Candidate(kind, 0.0, RejectionReason.NO_REACHABILITY)
    if frame_size > caps.max_frame_bytes and not caps.supports_fragmentation:
        return Candidate(kind, 0.0, RejectionReason.FRAME_TOO_LARGE)
    if provider.get_estimated_energy_cost() > policy.max_energy_cost:
        return Candidate(kind, 0.0, RejectionReason.ENERGY_BUDGET)
    if caps.monetary_cost_per_frame > policy.max_monetary_cost_per_frame:
        return Candidate(kind, 0.0, RejectionReason.MONETARY_BUDGET)
    if caps.trust_level < policy.min_trust_level:
        return Candidate(kind, 0.0, RejectionReason.TRUST_TOO_LOW)
    if frame.is_broadcast and not caps.supports_broadcast:
        return Candidate(kind, 0.0, RejectionReason.NO_BROADCAST)
    if not frame.is_broadcast and not (caps.supports_unicast or caps.supports_broadcast):
        return Candidate(kind, 0.0, RejectionReason.NO_UNICAST)

    components: dict[str, float] = {}

    # An addressed frame may ride a broadcast-only bearer.  REMP carries its
    # own destination and every receiver filters on it, so a LoRa channel or a
    # phone mesh delivers an addressed message perfectly well by broadcasting
    # it.  Requiring unicast here was a real defect: it meant an acknowledgement
    # addressed back to a citizen could never leave a gateway, because every
    # bearer in the emergency stack is a broadcast medium.
    #
    # The cost is metadata: everyone in range sees who is talking to whom.  That
    # is already true of the mesh, and REMP's answer is to encrypt the payload
    # for a group when the content is sensitive - not to pretend the bearer is
    # point to point.

    # Reachability: how far this bearer carries.  A P1 heading for a crisis
    # organisation wants the furthest reach; a link-local text to the person
    # next to you does not, but preferring reach never *hurts* correctness
    # because the destination filter has already been applied by the caller.
    components["reachability"] = (
        WEIGHT_REACHABILITY * provider.get_reachability() / Reachability.GLOBAL
    )

    # Reliability: measured success ratio on this bearer so far.
    components["reliability"] = WEIGHT_RELIABILITY * provider.metrics.recent_success_ratio

    # Latency: normalised and inverted, saturating so slow links are merely bad
    # rather than infinitely bad.
    latency = min(provider.get_estimated_latency_ms(), LATENCY_SATURATION_MS)
    components["latency"] = WEIGHT_LATENCY * (1.0 - latency / LATENCY_SATURATION_MS)

    # Energy: cheaper is better, but the weight is small enough that it never
    # overrides reachability for an urgent frame.
    components["energy"] = WEIGHT_ENERGY * (
        1.0 - provider.get_estimated_energy_cost() / EnergyCost.VERY_HIGH
    )

    components["trust"] = WEIGHT_TRUST * caps.trust_level / 3.0

    # MTU headroom: fragmenting multiplies the loss probability, so a bearer
    # that takes the frame whole is preferred over one that must split it.
    if frame_size <= caps.max_frame_bytes:
        components["headroom"] = WEIGHT_HEADROOM
    else:
        fragments = -(-frame_size // max(1, caps.max_frame_bytes))
        components["headroom"] = -WEIGHT_HEADROOM * min(1.0, (fragments - 1) / 4.0)

    # Peers: a mesh with nobody on it is technically connected and practically
    # useless.  Saturates quickly - the difference between 5 and 50 neighbours
    # does not matter to a routing decision.
    components["peers"] = WEIGHT_PEERS * min(1.0, provider.metrics.peer_count / 3.0)

    # Cost: free bearers preferred, scaled against what this priority may spend.
    if policy.max_monetary_cost_per_frame > 0:
        spent = caps.monetary_cost_per_frame / policy.max_monetary_cost_per_frame
        components["cost"] = -WEIGHT_COST * spent
    elif caps.monetary_cost_per_frame == 0:
        components["cost"] = 0.0

    # Urgency override: for a life-threatening frame, reachability and
    # reliability are re-weighted upward and energy is discounted entirely.
    if frame.priority is Priority.P1:
        components["reachability"] *= 1.5
        components["reliability"] *= 1.3
        components["energy"] *= 0.2

    return Candidate(kind, sum(components.values()), None, components)
