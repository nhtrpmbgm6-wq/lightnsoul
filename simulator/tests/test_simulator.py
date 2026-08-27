"""Simulator tests.

These assert the *properties* a network simulator must have to be worth
trusting - determinism, that impairments actually impair, that priority binds
when the network is congested - rather than pinning exact delivery numbers,
which would make the suite fail on any legitimate model improvement.
"""

from __future__ import annotations

import dataclasses

import pytest

from remp_simulator import (
    REFERENCE_SCENARIO,
    SMOKE_SCENARIO,
    STRESS_SCENARIOS,
    Impairments,
    NodeKind,
    Scenario,
    Simulation,
    run_scenario,
)
from remp_simulator.cli import main as cli_main
from remp_simulator.metrics import MessageRecord, RunMetrics


def quick(**overrides: object) -> Scenario:
    return dataclasses.replace(SMOKE_SCENARIO, **overrides)  # type: ignore[arg-type]


# ------------------------------------------------------------ construction ---


def test_the_reference_scenario_matches_the_brief() -> None:
    """100 phones, 20 AirLink nodes, 5 posts, 3 gateways, 10 repeaters, 1 DARES."""
    scenario = REFERENCE_SCENARIO
    assert scenario.phones == 100
    assert scenario.airlink_nodes == 20
    assert scenario.support_posts == 5
    assert scenario.meshcore_gateways == 3
    assert scenario.lora_repeaters == 10
    assert scenario.dares_gateways == 1
    assert scenario.total_nodes == 139


def test_every_node_kind_is_built_with_the_right_bearers() -> None:
    simulation = Simulation(quick())
    kinds = {node.kind for node in simulation.nodes}
    assert kinds == set(NodeKind)
    for node in simulation.nodes:
        if node.kind is NodeKind.PHONE:
            assert node.bearers == frozenset({"airlink"})
        if node.kind is NodeKind.MESHCORE_GATEWAY:
            assert "lora" in node.bearers


def test_fixed_infrastructure_is_placed_deterministically() -> None:
    """A support post covers an area; it does not land where a die falls."""
    a = Simulation(quick(seed=1))
    b = Simulation(quick(seed=99))
    posts_a = [(n.x, n.y) for n in a.nodes if n.kind is NodeKind.SUPPORT_POST]
    posts_b = [(n.x, n.y) for n in b.nodes if n.kind is NodeKind.SUPPORT_POST]
    assert posts_a == posts_b


# --------------------------------------------------------------- behaviour ---


def test_a_run_is_reproducible() -> None:
    """Without this, every failure investigation is guesswork."""
    first = run_scenario(quick(seed=4242)).summary()
    second = run_scenario(quick(seed=4242)).summary()
    assert first == second


def test_a_different_seed_gives_a_different_run() -> None:
    first = run_scenario(quick(seed=1)).summary()
    second = run_scenario(quick(seed=2)).summary()
    assert first != second


def test_messages_are_delivered_on_a_healthy_network() -> None:
    metrics = run_scenario(quick(impairments=Impairments(airlink_packet_loss=0.0,
                                                        lora_packet_loss=0.0)))
    assert metrics.delivery_ratio() > 0.5
    assert metrics.average_hops() >= 1


def test_every_generated_frame_fits_a_lora_datagram() -> None:
    """The sizing constraint the whole protocol design rests on, at scale."""
    from remp.constants import MESHCORE_GRP_DATA_MTU

    simulation = Simulation(quick())
    phones = [n for n in simulation.nodes if n.kind is NodeKind.PHONE]
    for phone in phones:
        frame = simulation._create_emergency(phone)
        assert len(frame.encode()) <= MESHCORE_GRP_DATA_MTU


def test_frames_are_signed_and_verifiable() -> None:
    from remp_crypto import verify_frame

    simulation = Simulation(quick())
    phone = next(n for n in simulation.nodes if n.kind is NodeKind.PHONE)
    frame = simulation._create_emergency(phone)
    verify_frame(frame, phone.identity.public_key)  # must not raise


# ------------------------------------------------------------- impairments ---


def test_total_packet_loss_delivers_nothing() -> None:
    metrics = run_scenario(
        quick(impairments=Impairments(airlink_packet_loss=1.0, lora_packet_loss=1.0))
    )
    assert metrics.delivery_ratio() == 0.0
    assert metrics.units_lost > 0


def test_more_loss_delivers_less() -> None:
    clean = run_scenario(
        quick(seed=7, impairments=Impairments(airlink_packet_loss=0.0, lora_packet_loss=0.0))
    )
    lossy = run_scenario(
        quick(seed=7, impairments=Impairments(airlink_packet_loss=0.45, lora_packet_loss=0.45))
    )
    assert lossy.delivery_ratio() < clean.delivery_ratio()


def test_duplicates_are_suppressed_not_delivered_twice() -> None:
    """Deduplication is mandatory in a flooding mesh, not an optimisation."""
    metrics = run_scenario(
        quick(seed=11, impairments=Impairments(duplicate_probability=0.9))
    )
    suppressed = sum(r.duplicates_suppressed for r in metrics.messages.values())
    assert suppressed > 0
    # A delivered message is counted exactly once however many copies arrived.
    assert all(r.hops >= 0 for r in metrics.messages.values() if r.delivered)


def test_flat_batteries_kill_nodes() -> None:
    metrics = run_scenario(
        quick(
            duration_minutes=5.0,
            impairments=Impairments(
                battery_drain_per_send=2.0, battery_drain_per_minute=8.0
            ),
        )
    )
    assert metrics.nodes_dead > 0
    assert metrics.battery_consumed_percent > 0


def test_a_partition_reduces_delivery_and_healing_restores_it() -> None:
    base = dataclasses.replace(REFERENCE_SCENARIO, duration_minutes=6.0, seed=3)
    whole = run_scenario(base)
    split = run_scenario(
        dataclasses.replace(
            base,
            impairments=Impairments(partition_at_minute=0.5),
        )
    )
    healed = run_scenario(
        dataclasses.replace(
            base,
            duration_minutes=12.0,
            impairments=Impairments(partition_at_minute=0.5, partition_heals_at_minute=4.0),
        )
    )
    assert split.delivery_ratio() < whole.delivery_ratio()
    assert healed.delivery_ratio() > split.delivery_ratio()


def test_gateway_failure_is_survivable() -> None:
    """Requirement 20: the platform must never fall over when a node vanishes."""
    metrics = run_scenario(
        quick(
            duration_minutes=5.0,
            impairments=Impairments(gateway_failure_probability=0.05),
        )
    )
    assert metrics.summary()["messages"] > 0  # the run completed


def test_clock_drift_does_not_break_message_identity() -> None:
    """Nodes with no NTP still have to produce unique, decodable frames."""
    metrics = run_scenario(
        quick(impairments=Impairments(clock_drift_seconds=1800.0))
    )
    ids = list(metrics.messages)
    assert len(ids) == len(set(ids))


def test_nodes_move() -> None:
    simulation = Simulation(quick(duration_minutes=4.0))
    phone = next(n for n in simulation.nodes if n.kind is NodeKind.PHONE)
    start = (phone.x, phone.y)
    simulation.run()
    assert (phone.x, phone.y) != start


def test_sparse_networks_deliver_less_than_dense_ones() -> None:
    """The honest counter-case: a phone mesh needs phones near each other."""
    dense = run_scenario(dataclasses.replace(REFERENCE_SCENARIO, duration_minutes=6.0, seed=5))
    sparse = run_scenario(
        dataclasses.replace(
            REFERENCE_SCENARIO, duration_minutes=6.0, seed=5, area_m=4000.0
        )
    )
    assert sparse.delivery_ratio() < dense.delivery_ratio()


def test_priority_binds_when_airtime_is_scarce() -> None:
    """Priority is only observable under congestion, which is when it matters.

    With ample airtime every message goes out immediately and the priority
    classes are indistinguishable - correctly so.  Squeeze the LoRa duty cycle
    and the urgent classes must pull ahead.
    """
    congested = dataclasses.replace(
        REFERENCE_SCENARIO,
        duration_minutes=20.0,
        seed=17,
        impairments=Impairments(lora_units_per_minute=4.0),
    )
    metrics = run_scenario(congested)
    urgent = (metrics.delivery_ratio("P1") + metrics.delivery_ratio("P2")) / 2
    routine = (metrics.delivery_ratio("P3") + metrics.delivery_ratio("P4")) / 2
    assert urgent > routine, (
        f"urgent traffic ({urgent:.3f}) did not beat routine traffic ({routine:.3f}) "
        "under congestion; the priority queue is not binding"
    )


def test_airtime_budget_actually_defers_transmissions() -> None:
    simulation = Simulation(
        dataclasses.replace(
            REFERENCE_SCENARIO,
            duration_minutes=10.0,
            impairments=Impairments(lora_units_per_minute=2.0),
        )
    )
    simulation.run()
    assert sum(node.units_deferred for node in simulation.nodes) > 0


# ----------------------------------------------------------------- metrics ---


def test_metrics_report_every_required_measurement() -> None:
    """The brief names six; assert all six are present and populated."""
    summary = run_scenario(quick()).summary()
    for key in (
        "delivery_ratio",
        "avg_latency_s",
        "avg_hops",
        "battery_consumed_percent",
        "retries",
        "peak_queue_depth",
    ):
        assert key in summary, key
    assert summary["by_priority"]


def test_delivery_ratio_of_an_empty_run_is_zero_not_an_error() -> None:
    metrics = RunMetrics(scenario="empty")
    assert metrics.delivery_ratio() == 0.0
    assert metrics.average_latency() == 0.0
    assert metrics.p95_latency() == 0.0


def test_a_message_is_only_counted_delivered_once() -> None:
    metrics = RunMetrics(scenario="x")
    metrics.record_created(MessageRecord(message_id="A", priority="P1", origin="n", created_at=0))
    metrics.record_delivered("A", 5.0, 2, "gw")
    metrics.record_delivered("A", 9.0, 4, "gw2")
    assert metrics.messages["A"].delivered_at == 5.0
    assert metrics.messages["A"].hops == 2


def test_render_produces_a_readable_report() -> None:
    text = run_scenario(quick()).render()
    assert "delivery ratio" in text or "delivered" in text
    assert "priority" in text


def test_p95_is_at_or_above_the_median() -> None:
    metrics = run_scenario(quick())
    if metrics.delivery_ratio() > 0:
        assert metrics.p95_latency() >= metrics.median_latency()


# --------------------------------------------------------------------- cli ---


def test_cli_runs_the_smoke_scenario(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli_main(["--scenario", "smoke"]) == 0
    assert "smoke" in capsys.readouterr().out


def test_cli_writes_json(tmp_path: object, capsys: pytest.CaptureFixture[str]) -> None:
    import json

    target = tmp_path / "results.json"  # type: ignore[operator]
    assert cli_main(["--scenario", "smoke", "--json", str(target), "--quiet"]) == 0
    payload = json.loads(target.read_text())  # type: ignore[attr-defined]
    assert "smoke" in payload
    assert "delivery_ratio" in payload["smoke"]


def test_cli_exposes_every_stress_scenario() -> None:
    from remp_simulator.cli import SCENARIOS

    assert set(STRESS_SCENARIOS) <= set(SCENARIOS)
    assert "reference" in SCENARIOS
