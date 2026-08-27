"""Metrics collected during a simulation run.

The brief asks for delivery ratio, average latency, hop count, battery use,
retries and queue depth.  All six are here, plus the breakdowns that make them
actionable: delivery and latency *per priority*, because an aggregate delivery
ratio of 94% is meaningless if the missing 6% are the P1s.
"""

from __future__ import annotations

import dataclasses
import statistics
from collections import defaultdict


@dataclasses.dataclass(slots=True)
class MessageRecord:
    """The lifecycle of one simulated message."""

    message_id: str
    priority: str
    origin: str
    created_at: float
    delivered_at: float | None = None
    hops: int = 0
    attempts: int = 0
    duplicates_suppressed: int = 0
    path: list[str] = dataclasses.field(default_factory=list)
    reached_gateway: bool = False
    acknowledged_at: float | None = None

    @property
    def delivered(self) -> bool:
        return self.delivered_at is not None

    @property
    def latency_seconds(self) -> float | None:
        return None if self.delivered_at is None else self.delivered_at - self.created_at

    @property
    def ack_latency_seconds(self) -> float | None:
        return None if self.acknowledged_at is None else self.acknowledged_at - self.created_at


@dataclasses.dataclass(slots=True)
class RunMetrics:
    """Aggregated results of one run."""

    scenario: str
    messages: dict[str, MessageRecord] = dataclasses.field(default_factory=dict)
    units_transmitted: int = 0
    units_delivered: int = 0
    units_lost: int = 0
    battery_consumed_percent: float = 0.0
    peak_queue_depth: int = 0
    queue_depth_samples: list[int] = dataclasses.field(default_factory=list)
    nodes_dead: int = 0
    duration_seconds: float = 0.0

    # ---- registration -------------------------------------------------------

    def record_created(self, record: MessageRecord) -> None:
        self.messages[record.message_id] = record

    def record_delivered(self, message_id: str, at: float, hops: int, via: str) -> None:
        record = self.messages.get(message_id)
        if record is None or record.delivered:
            return
        record.delivered_at = at
        record.hops = hops
        record.path.append(via)

    def sample_queue(self, depth: int) -> None:
        self.queue_depth_samples.append(depth)
        self.peak_queue_depth = max(self.peak_queue_depth, depth)

    # ---- aggregates ---------------------------------------------------------

    def delivery_ratio(self, priority: str | None = None) -> float:
        selected = self._select(priority)
        if not selected:
            return 0.0
        return sum(1 for r in selected if r.delivered) / len(selected)

    def average_latency(self, priority: str | None = None) -> float:
        latencies = [
            r.latency_seconds for r in self._select(priority) if r.latency_seconds is not None
        ]
        return statistics.fmean(latencies) if latencies else 0.0

    def median_latency(self, priority: str | None = None) -> float:
        latencies = [
            r.latency_seconds for r in self._select(priority) if r.latency_seconds is not None
        ]
        return statistics.median(latencies) if latencies else 0.0

    def p95_latency(self, priority: str | None = None) -> float:
        """The number that matters operationally: the slow tail, not the mean."""
        latencies = sorted(
            r.latency_seconds for r in self._select(priority) if r.latency_seconds is not None
        )
        if not latencies:
            return 0.0
        index = min(len(latencies) - 1, int(round(0.95 * (len(latencies) - 1))))
        return latencies[index]

    def average_hops(self, priority: str | None = None) -> float:
        hops = [r.hops for r in self._select(priority) if r.delivered]
        return statistics.fmean(hops) if hops else 0.0

    def total_attempts(self) -> int:
        return sum(r.attempts for r in self.messages.values())

    def retries(self) -> int:
        """Attempts beyond the first, i.e. the cost of an unreliable network."""
        return sum(max(0, r.attempts - 1) for r in self.messages.values())

    def average_queue_depth(self) -> float:
        return statistics.fmean(self.queue_depth_samples) if self.queue_depth_samples else 0.0

    def gateway_arrival_ratio(self) -> float:
        if not self.messages:
            return 0.0
        return sum(1 for r in self.messages.values() if r.reached_gateway) / len(self.messages)

    def _select(self, priority: str | None) -> list[MessageRecord]:
        if priority is None:
            return list(self.messages.values())
        return [r for r in self.messages.values() if r.priority == priority]

    # ---- reporting ----------------------------------------------------------

    def summary(self) -> dict[str, object]:
        by_priority: dict[str, dict[str, float]] = {}
        counts: dict[str, int] = defaultdict(int)
        for record in self.messages.values():
            counts[record.priority] += 1
        for priority in sorted(counts):
            by_priority[priority] = {
                "count": counts[priority],
                "delivery_ratio": round(self.delivery_ratio(priority), 4),
                "avg_latency_s": round(self.average_latency(priority), 2),
                "median_latency_s": round(self.median_latency(priority), 2),
                "p95_latency_s": round(self.p95_latency(priority), 2),
                "avg_hops": round(self.average_hops(priority), 2),
            }
        return {
            "scenario": self.scenario,
            "duration_s": round(self.duration_seconds, 1),
            "messages": len(self.messages),
            "delivered": sum(1 for r in self.messages.values() if r.delivered),
            "delivery_ratio": round(self.delivery_ratio(), 4),
            "avg_latency_s": round(self.average_latency(), 2),
            "p95_latency_s": round(self.p95_latency(), 2),
            "avg_hops": round(self.average_hops(), 2),
            "retries": self.retries(),
            "total_attempts": self.total_attempts(),
            "units_transmitted": self.units_transmitted,
            "units_delivered": self.units_delivered,
            "units_lost": self.units_lost,
            "battery_consumed_percent": round(self.battery_consumed_percent, 1),
            "nodes_dead": self.nodes_dead,
            "peak_queue_depth": self.peak_queue_depth,
            "avg_queue_depth": round(self.average_queue_depth(), 2),
            "gateway_arrival_ratio": round(self.gateway_arrival_ratio(), 4),
            "by_priority": by_priority,
        }

    def render(self) -> str:
        """A fixed-width report, readable on a terminal with no tooling."""
        summary = self.summary()
        lines = [
            f"scenario                {summary['scenario']}",
            f"simulated duration      {summary['duration_s']} s",
            f"messages generated      {summary['messages']}",
            f"delivered               {summary['delivered']} "
            f"({summary['delivery_ratio'] * 100:.1f}%)",
            f"reached a gateway       {summary['gateway_arrival_ratio'] * 100:.1f}%",
            f"average latency         {summary['avg_latency_s']} s",
            f"p95 latency             {summary['p95_latency_s']} s",
            f"average hop count       {summary['avg_hops']}",
            f"retries                 {summary['retries']} "
            f"(of {summary['total_attempts']} attempts)",
            f"radio units tx/rx/lost  {summary['units_transmitted']}/"
            f"{summary['units_delivered']}/{summary['units_lost']}",
            f"battery consumed        {summary['battery_consumed_percent']} %-points",
            f"nodes that went flat    {summary['nodes_dead']}",
            f"queue depth peak/avg    {summary['peak_queue_depth']}/{summary['avg_queue_depth']}",
            "",
            f"{'priority':<10}{'count':>7}{'delivered':>11}{'avg s':>9}{'p95 s':>9}{'hops':>7}",
        ]
        for priority, stats in summary["by_priority"].items():  # type: ignore[union-attr]
            lines.append(
                f"{priority:<10}{stats['count']:>7}"
                f"{stats['delivery_ratio'] * 100:>10.1f}%"
                f"{stats['avg_latency_s']:>9.1f}"
                f"{stats['p95_latency_s']:>9.1f}"
                f"{stats['avg_hops']:>7.1f}"
            )
        return "\n".join(lines)
