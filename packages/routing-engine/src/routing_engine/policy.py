"""Routing policy: what each priority class is allowed to cost.

Policy is data, not code, so that a veiligheidsregio can tune it for their own
deployment (a region with a satellite terminal on every post will spend energy
differently from one with a single shared LoRa gateway) without touching the
scorer.
"""

from __future__ import annotations

import dataclasses

from remp import Priority
from transport_core import EnergyCost, Reachability


@dataclasses.dataclass(frozen=True, slots=True)
class PriorityPolicy:
    """The routing rules for one priority class."""

    max_parallel_transports: int
    """How many bearers may carry the same frame at once.

    Parallel sending trades energy and airtime for delivery probability.  For a
    P1 call that is obviously the right trade; for a P4 bulletin it is a way to
    flatten every battery in the neighbourhood.
    """

    max_energy_cost: EnergyCost
    """The most expensive bearer this class may wake up."""

    max_monetary_cost_per_frame: float
    """Euros.  Guards metered bearers such as satellite."""

    retry_limit: int
    initial_backoff_seconds: float
    max_backoff_seconds: float
    ttl_seconds: int
    """How long the outbox keeps retrying before the message EXPIREs."""

    min_trust_level: int = 0
    """Refuse to send this class over a bearer less trusted than this."""

    require_signature: bool = True
    """Whether an inbound frame of this class must be signed to be acted on."""


#: The default policy set.  Rationale for the shape of these numbers:
#:
#: * P1 fans out to three bearers and will spend the most expensive radio in the
#:   device, because an undelivered P1 is a fatality and a flat battery is not.
#: * P1 keeps retrying for 24 hours: a citizen trapped in a building may be out
#:   of range of everything for a very long time, and the message must still be
#:   in the queue when a volunteer walks past with a handset.
#: * P4 gets one bearer, the cheapest available, and gives up after an hour.
#:   Informational traffic must never compete with rescue traffic for airtime.
DEFAULT_POLICIES: dict[Priority, PriorityPolicy] = {
    Priority.P1: PriorityPolicy(
        max_parallel_transports=3,
        max_energy_cost=EnergyCost.VERY_HIGH,
        max_monetary_cost_per_frame=1.00,
        retry_limit=48,
        initial_backoff_seconds=5.0,
        max_backoff_seconds=900.0,
        ttl_seconds=24 * 3600,
        min_trust_level=0,
    ),
    Priority.P2: PriorityPolicy(
        max_parallel_transports=2,
        max_energy_cost=EnergyCost.HIGH,
        max_monetary_cost_per_frame=0.10,
        retry_limit=24,
        initial_backoff_seconds=10.0,
        max_backoff_seconds=900.0,
        ttl_seconds=12 * 3600,
    ),
    Priority.P3: PriorityPolicy(
        max_parallel_transports=1,
        max_energy_cost=EnergyCost.HIGH,
        max_monetary_cost_per_frame=0.0,
        retry_limit=12,
        initial_backoff_seconds=30.0,
        max_backoff_seconds=1800.0,
        ttl_seconds=6 * 3600,
    ),
    Priority.P4: PriorityPolicy(
        max_parallel_transports=1,
        max_energy_cost=EnergyCost.LOW,
        max_monetary_cost_per_frame=0.0,
        retry_limit=4,
        initial_backoff_seconds=60.0,
        max_backoff_seconds=1800.0,
        ttl_seconds=3600,
        require_signature=False,
    ),
}

#: How many times a node re-offers a frame it is only *carrying* for someone
#: else, and how long it waits between offers.
#:
#: Relaying a frame once and forgetting it is enough on a connected mesh and
#: useless on a partitioned one: the node that could bridge two halves is
#: usually the one that walks between them minutes later.  Carrying the frame
#: and re-offering it is what turns a flood into a disruption-tolerant network,
#: and it is the mechanism that heals a partition.
#:
#: The budget is deliberately small.  Every carried copy is airtime taken from
#: a first-time transmission, so three offers over a few minutes buys most of
#: the benefit; an unbounded carry would turn the mesh into a broadcast storm.
CARRY_FORWARD_ATTEMPTS = 3
CARRY_FORWARD_INTERVAL_SECONDS = 45.0

#: How long a carried frame is held at most, regardless of its own ttl.
CARRY_FORWARD_TTL_SECONDS = 1800.0

#: Minimum reachability a transport must offer before it is considered at all.
#: A transport that reaches nobody is never the answer, whatever else it scores.
MIN_USEFUL_REACHABILITY = Reachability.LINK_LOCAL


def policy_for(
    priority: Priority, policies: dict[Priority, PriorityPolicy] | None = None
) -> PriorityPolicy:
    return (policies or DEFAULT_POLICIES)[priority]


def backoff_delay(policy: PriorityPolicy, attempt: int, jitter: float = 0.0) -> float:
    """Exponential backoff with a cap and optional jitter.

    ``jitter`` is a fraction in [0, 1] applied as a random *reduction*, supplied
    by the caller so this stays a pure function.  Reducing rather than extending
    matters: a hundred handsets that all woke up when a gateway came back must
    not retry in lockstep, and lowering some of them spreads the herd without
    ever making an emergency retry later than the policy allows.
    """
    raw = policy.initial_backoff_seconds * (2 ** max(0, attempt - 1))
    capped = min(raw, policy.max_backoff_seconds)
    return capped * (1.0 - jitter)
