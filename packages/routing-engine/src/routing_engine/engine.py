"""The routing engine: pick transports for a frame and explain the choice."""

from __future__ import annotations

import dataclasses
import logging

from remp import Frame, Priority
from transport_core import TransportKind, TransportRegistry

from .policy import DEFAULT_POLICIES, PriorityPolicy, policy_for
from .scoring import Candidate, score_transport

logger = logging.getLogger("remp.routing")


@dataclasses.dataclass(frozen=True, slots=True)
class RoutePlan:
    """The decision for one frame: which transports to use, and why."""

    message_id: bytes
    priority: Priority
    chosen: tuple[TransportKind, ...]
    candidates: tuple[Candidate, ...]
    frame_size: int

    @property
    def deliverable(self) -> bool:
        return bool(self.chosen)

    @property
    def parallel(self) -> bool:
        return len(self.chosen) > 1

    def explain(self) -> str:
        """A human-readable account, written verbatim into the audit log."""
        header = (
            f"message {self.message_id.hex()} ({self.priority.name}, {self.frame_size} B): "
            + (f"send via {', '.join(self.chosen)}" if self.chosen else "NO ROUTE AVAILABLE")
        )
        return "\n".join([header, *(f"  {c.explain()}" for c in self.candidates)])

    def to_dict(self) -> dict[str, object]:
        return {
            "message_id": self.message_id.hex(),
            "priority": self.priority.name,
            "frame_size": self.frame_size,
            "chosen": [str(k) for k in self.chosen],
            "candidates": [
                {
                    "kind": str(c.kind),
                    "score": round(c.score, 2),
                    "rejected": str(c.rejected) if c.rejected else None,
                    "components": {k: round(v, 2) for k, v in c.components.items()},
                }
                for c in self.candidates
            ],
        }


class RoutingEngine:
    """Chooses transports for outgoing frames.

    Stateless with respect to individual messages: the outbox owns retry state,
    the engine only answers "given the network as it is *right now*, where
    should this frame go".  That separation is what lets the outbox re-ask the
    question on every retry and get a different, better answer as the network
    changes around it.
    """

    def __init__(
        self,
        registry: TransportRegistry,
        policies: dict[Priority, PriorityPolicy] | None = None,
    ) -> None:
        self._registry = registry
        self._policies = policies or DEFAULT_POLICIES
        self.decisions_made = 0
        self.decisions_without_route = 0

    def policy(self, priority: Priority) -> PriorityPolicy:
        return policy_for(priority, self._policies)

    def plan(self, frame: Frame, frame_bytes: bytes | None = None) -> RoutePlan:
        """Return the :class:`RoutePlan` for ``frame``."""
        encoded = frame_bytes if frame_bytes is not None else frame.encode()
        policy = self.policy(frame.priority)
        quarantined = self._registry.quarantined

        candidates = tuple(
            score_transport(
                provider,
                frame,
                len(encoded),
                policy,
                quarantined=provider.capabilities.kind in quarantined,
            )
            for provider in self._registry.all_providers()
        )
        eligible = sorted(
            (c for c in candidates if c.eligible), key=lambda c: c.score, reverse=True
        )
        chosen = tuple(c.kind for c in eligible[: policy.max_parallel_transports])

        self.decisions_made += 1
        if not chosen:
            self.decisions_without_route += 1

        plan = RoutePlan(
            message_id=frame.message_id,
            priority=frame.priority,
            chosen=chosen,
            candidates=candidates,
            frame_size=len(encoded),
        )
        logger.debug("%s", plan.explain())
        return plan

    async def dispatch(
        self, frame: Frame, frame_bytes: bytes | None = None
    ) -> tuple[RoutePlan, list[TransportKind]]:
        """Plan and send.  Returns the plan and the transports that accepted it.

        Sends are attempted on every chosen transport even if an earlier one
        succeeded: that is the point of parallel delivery.  Duplicate arrivals
        at the far end are absorbed by deduplication.
        """
        encoded = frame_bytes if frame_bytes is not None else frame.encode()
        plan = self.plan(frame, encoded)
        succeeded: list[TransportKind] = []
        for kind in plan.chosen:
            if await self._registry.send(kind, encoded):
                succeeded.append(kind)
            else:
                logger.info(
                    "transport %s refused message %s; %d alternative(s) remain in this plan",
                    kind,
                    frame.message_id.hex(),
                    len(plan.chosen) - plan.chosen.index(kind) - 1,
                )
        return plan, succeeded
