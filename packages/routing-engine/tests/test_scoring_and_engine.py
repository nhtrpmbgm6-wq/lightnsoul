"""Routing decisions: what gets chosen, what gets rejected, and why."""

from __future__ import annotations

import itertools

import pytest
from remp import Priority
from remp_crypto import DeviceIdentity
from routing_engine import RejectionReason, RoutingEngine
from routing_engine.policy import DEFAULT_POLICIES
from routing_helpers import frame_for, make_transport, registry_with
from transport_core import (
    EnergyCost,
    Reachability,
    TransportKind,
    TransportStatus,
    TransportUnavailable,
    VirtualMedium,
)


async def test_p1_fans_out_across_three_transports(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    """Requirement 5: parallel sending where it raises delivery probability."""
    registry = await registry_with(
        make_transport(TransportKind.AIRLINK, medium),
        make_transport(TransportKind.MESHCORE_BLE, medium, reachability=Reachability.REGIONAL),
        make_transport(TransportKind.IP, medium, reachability=Reachability.GLOBAL),
        make_transport(TransportKind.LOCAL_BLUETOOTH, medium, reachability=Reachability.LINK_LOCAL),
    )
    try:
        plan = RoutingEngine(registry).plan(frame_for(identity, priority=Priority.P1))
        assert len(plan.chosen) == 3
        assert plan.parallel
    finally:
        await registry.stop()


async def test_p4_uses_exactly_one_transport(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    registry = await registry_with(
        make_transport(TransportKind.AIRLINK, medium),
        make_transport(TransportKind.MESHCORE_BLE, medium, reachability=Reachability.REGIONAL),
    )
    try:
        plan = RoutingEngine(registry).plan(frame_for(identity, priority=Priority.P4))
        assert len(plan.chosen) == 1
    finally:
        await registry.stop()


async def test_p1_prefers_the_furthest_reaching_transport(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    registry = await registry_with(
        make_transport(TransportKind.LOCAL_BLUETOOTH, medium, reachability=Reachability.LINK_LOCAL),
        make_transport(TransportKind.MESHCORE_BLE, medium, reachability=Reachability.REGIONAL),
    )
    try:
        plan = RoutingEngine(registry).plan(frame_for(identity, priority=Priority.P1))
        assert plan.chosen[0] is TransportKind.MESHCORE_BLE
    finally:
        await registry.stop()


async def test_p4_will_not_wake_an_expensive_radio(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    """Informational traffic must not flatten batteries."""
    registry = await registry_with(
        make_transport(TransportKind.SATELLITE, medium, energy=EnergyCost.VERY_HIGH),
    )
    try:
        plan = RoutingEngine(registry).plan(frame_for(identity, priority=Priority.P4))
        assert not plan.deliverable
        assert plan.candidates[0].rejected is RejectionReason.ENERGY_BUDGET
    finally:
        await registry.stop()


async def test_p1_will_wake_an_expensive_radio(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    registry = await registry_with(
        make_transport(TransportKind.SATELLITE, medium, energy=EnergyCost.VERY_HIGH),
    )
    try:
        plan = RoutingEngine(registry).plan(frame_for(identity, priority=Priority.P1))
        assert plan.chosen == (TransportKind.SATELLITE,)
    finally:
        await registry.stop()


async def test_metered_transport_is_refused_for_free_priorities(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    registry = await registry_with(
        make_transport(TransportKind.SATELLITE, medium, energy=EnergyCost.HIGH, cost=0.50),
    )
    try:
        engine = RoutingEngine(registry)
        assert engine.plan(frame_for(identity, priority=Priority.P3)).candidates[0].rejected is (
            RejectionReason.MONETARY_BUDGET
        )
        assert engine.plan(frame_for(identity, priority=Priority.P1)).deliverable
    finally:
        await registry.stop()


async def test_transport_with_no_peers_is_rejected(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    transport = make_transport(TransportKind.AIRLINK, medium)
    registry = await registry_with(transport)
    try:
        transport.metrics.reachability = Reachability.NONE
        plan = RoutingEngine(registry).plan(frame_for(identity))
        assert plan.candidates[0].rejected is RejectionReason.NO_REACHABILITY
    finally:
        await registry.stop()


async def test_oversized_frame_rejects_a_non_fragmenting_transport(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    registry = await registry_with(
        make_transport(TransportKind.MESHCORE_BLE, medium, mtu=163, fragments=False),
    )
    try:
        plan = RoutingEngine(registry).plan(frame_for(identity, payload=b"x" * 400))
        assert plan.candidates[0].rejected is RejectionReason.FRAME_TOO_LARGE
    finally:
        await registry.stop()


async def test_a_transport_that_must_fragment_scores_below_one_that_need_not(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    small = make_transport(TransportKind.MESHCORE_BLE, medium, mtu=163)
    large = make_transport(TransportKind.AIRLINK, medium, mtu=1024)
    registry = await registry_with(small, large)
    try:
        plan = RoutingEngine(registry).plan(frame_for(identity, payload=b"x" * 600))
        scores = {c.kind: c.score for c in plan.candidates if c.eligible}
        assert scores[TransportKind.AIRLINK] > scores[TransportKind.MESHCORE_BLE]
    finally:
        await registry.stop()


async def test_unreliable_transport_scores_below_a_reliable_one(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    flaky = make_transport(TransportKind.AIRLINK, medium)
    solid = make_transport(TransportKind.MESHCORE_BLE, medium)
    for _ in range(9):
        flaky.metrics.record_failure()
    flaky.metrics.record_success()
    for _ in range(10):
        solid.metrics.record_success()
    registry = await registry_with(flaky, solid)
    try:
        plan = RoutingEngine(registry).plan(frame_for(identity, priority=Priority.P2))
        assert plan.chosen[0] is TransportKind.MESHCORE_BLE
    finally:
        await registry.stop()


async def test_unavailable_transport_is_listed_but_rejected(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    """An operator must be able to see that DARES exists and is not connected."""
    registry = await registry_with(make_transport(TransportKind.AIRLINK, medium))
    registry.register(TransportUnavailable(TransportKind.DARES, "no gateway configured"))
    try:
        plan = RoutingEngine(registry).plan(frame_for(identity))
        kinds = {c.kind: c for c in plan.candidates}
        assert kinds[TransportKind.DARES].rejected is RejectionReason.NOT_CONNECTED
        assert TransportKind.DARES not in plan.chosen
    finally:
        await registry.stop()


async def test_plan_is_empty_when_everything_is_down(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    transport = make_transport(TransportKind.AIRLINK, medium)
    registry = await registry_with(transport)
    try:
        transport.fail("battery flat")
        engine = RoutingEngine(registry)
        plan = engine.plan(frame_for(identity))
        assert not plan.deliverable
        assert engine.decisions_without_route == 1
    finally:
        await registry.stop()


async def test_quarantined_transport_is_never_chosen(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    class Exploding(type(make_transport(TransportKind.AIRLINK, medium))):  # type: ignore[misc]
        async def _send_unit(self, unit: bytes, peer: object) -> bool:
            raise RuntimeError("driver panic")

    bad = Exploding("bad", medium, kind=TransportKind.AIRLINK)
    registry = await registry_with(bad)
    try:
        for _ in range(3):
            await registry.send(TransportKind.AIRLINK, b"x")
        plan = RoutingEngine(registry).plan(frame_for(identity))
        assert plan.candidates[0].rejected is RejectionReason.QUARANTINED
    finally:
        await registry.stop()


async def test_dispatch_reports_which_transports_accepted(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    good = make_transport(TransportKind.AIRLINK, medium, address="good")
    listener = make_transport(TransportKind.MOCK, medium, address="listener")
    await listener.connect()
    registry = await registry_with(good)
    try:
        plan, succeeded = await RoutingEngine(registry).dispatch(frame_for(identity))
        assert succeeded == [TransportKind.AIRLINK]
        assert plan.chosen == (TransportKind.AIRLINK,)
    finally:
        await registry.stop()


async def test_plan_explanation_names_every_candidate(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    registry = await registry_with(
        make_transport(TransportKind.AIRLINK, medium),
        make_transport(TransportKind.SATELLITE, medium, energy=EnergyCost.VERY_HIGH),
    )
    try:
        plan = RoutingEngine(registry).plan(frame_for(identity, priority=Priority.P4))
        text = plan.explain()
        assert "airlink" in text
        assert "satellite" in text
        assert "energy cost exceeds" in text
        assert plan.to_dict()["priority"] == "P4"
    finally:
        await registry.stop()


@pytest.mark.parametrize("priority", list(Priority))
def test_every_priority_has_a_policy(priority: Priority) -> None:
    policy = DEFAULT_POLICIES[priority]
    assert policy.retry_limit >= 1
    assert policy.ttl_seconds >= 3600


def test_policies_are_monotonic_in_urgency() -> None:
    """A more urgent class may never be allowed less than a less urgent one."""
    order = [Priority.P1, Priority.P2, Priority.P3, Priority.P4]
    for higher, lower in itertools.pairwise(order):
        assert DEFAULT_POLICIES[higher].max_parallel_transports >= (
            DEFAULT_POLICIES[lower].max_parallel_transports
        )
        assert DEFAULT_POLICIES[higher].ttl_seconds >= DEFAULT_POLICIES[lower].ttl_seconds
        assert DEFAULT_POLICIES[higher].retry_limit >= DEFAULT_POLICIES[lower].retry_limit
        assert DEFAULT_POLICIES[higher].max_energy_cost >= DEFAULT_POLICIES[lower].max_energy_cost


async def test_degraded_transport_is_still_usable(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    """DEGRADED means 'bad but alive'; a P1 must still be allowed down it."""
    transport = make_transport(TransportKind.MESHCORE_BLE, medium)
    registry = await registry_with(transport)
    try:
        transport.degrade()
        assert transport.get_status() is TransportStatus.DEGRADED
        assert RoutingEngine(registry).plan(frame_for(identity)).deliverable
    finally:
        await registry.stop()


async def test_an_addressed_frame_may_ride_a_broadcast_only_bearer(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    """Found by the demonstration run: without this, no ACK ever gets home.

    Every bearer in the emergency stack - a LoRa channel, a phone mesh - is a
    broadcast medium. REMP carries its own destination and receivers filter on
    it, so an addressed frame is delivered by broadcasting it. Rejecting such a
    bearer meant a gateway could acknowledge a citizen's P1 and have the
    acknowledgement sit in its outbox forever.
    """
    import dataclasses as dc

    broadcast_only = make_transport(TransportKind.MESHCORE_BLE, medium)
    broadcast_only.capabilities = dc.replace(
        broadcast_only.capabilities, supports_unicast=False, supports_broadcast=True
    )
    registry = await registry_with(broadcast_only)
    try:
        addressed = frame_for(identity, destination=DeviceIdentity.generate().node_id)
        assert not addressed.is_broadcast
        plan = RoutingEngine(registry).plan(addressed)
        assert plan.chosen == (TransportKind.MESHCORE_BLE,), plan.explain()
    finally:
        await registry.stop()


async def test_a_bearer_that_can_do_neither_is_still_rejected(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    import dataclasses as dc

    useless = make_transport(TransportKind.MESHCORE_BLE, medium)
    useless.capabilities = dc.replace(
        useless.capabilities, supports_unicast=False, supports_broadcast=False
    )
    registry = await registry_with(useless)
    try:
        addressed = frame_for(identity, destination=DeviceIdentity.generate().node_id)
        plan = RoutingEngine(registry).plan(addressed)
        assert plan.candidates[0].rejected is RejectionReason.NO_UNICAST
    finally:
        await registry.stop()
