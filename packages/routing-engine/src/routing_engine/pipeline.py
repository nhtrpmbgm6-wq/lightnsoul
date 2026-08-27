"""The receive pipeline: everything that happens to an inbound frame.

Order matters and is deliberate.  Cheap checks that discard hostile or useless
input come first, so that a flood of garbage on an open radio channel costs a
handset almost nothing:

1. **Decode** - malformed bytes are dropped without allocation.
2. **Deduplicate** - the mesh delivers the same frame many times; this is the
   single hottest path in the system.
3. **Replay-guard** - reject an old signed frame being re-injected.
4. **Verify** - Ed25519 signature against a known public key.
5. **Decrypt** - only after we know who sent it.
6. **Dispatch** - hand to the application.
7. **Relay** - if the frame is not for us and may still travel.

Steps 3-5 need a key directory; a node that has never heard the sender's
IDENTITY frame cannot verify it.  What happens then is a *policy* decision, not
a technical one, and it is made explicit in :class:`UnknownSenderPolicy` rather
than buried in an if-statement.
"""

from __future__ import annotations

import dataclasses
import enum
import logging
import time
from collections.abc import Awaitable, Callable

from remp import (
    AckKind,
    AckPayload,
    DecodeError,
    Flags,
    Frame,
    IdentityPayload,
    MessageType,
    Priority,
    derive_message_id,
    node_id_matches,
)
from remp_crypto import (
    DeduplicationCache,
    DeviceIdentity,
    GroupKey,
    GroupKeyError,
    PublicIdentity,
    ReplayGuard,
    SequenceCounter,
    decrypt_payload,
)
from transport_core import InboundFrame, TransportKind

from .engine import RoutingEngine
from .policy import PriorityPolicy

logger = logging.getLogger("remp.pipeline")


class DropReason(enum.StrEnum):
    """Why an inbound frame was not delivered to the application."""

    MALFORMED = "frame could not be decoded"
    DUPLICATE = "already seen this message id"
    OWN_ECHO = "this node sent this frame"
    REPLAY = "sequence number is stale for this source"
    UNSIGNED = "policy requires a signature and there is none"
    UNKNOWN_SENDER = "no public key held for this source"
    BAD_SIGNATURE = "signature does not verify"
    ID_MISMATCH = "source_id does not match the offered public key"
    UNDECRYPTABLE = "no group key opens this payload"
    EXPIRED_TTL = "ttl exhausted"
    NOT_FOR_US = "addressed elsewhere and not relayable"


class UnknownSenderPolicy(enum.StrEnum):
    """What to do with a signed frame from a sender whose key we do not hold.

    This is the central trust decision of the whole platform and there is no
    universally right answer, so it is configured per role:

    ``ACCEPT_UNVERIFIED``
        Deliver it, flagged as unverified.  Correct for a citizen handset: a
        stranger's cry for help is still worth showing, and the alternative is
        a network where nobody can ask for help until they have been enrolled.

    ``RELAY_ONLY``
        Do not show it, but pass it on.  Correct for a plain relay node: it
        does not need to read what it carries.

    ``REJECT``
        Drop it.  Correct for a crisis-organisation terminal, where acting on
        an unauthenticated report has real consequences.
    """

    ACCEPT_UNVERIFIED = "accept-unverified"
    RELAY_ONLY = "relay-only"
    REJECT = "reject"


@dataclasses.dataclass(frozen=True, slots=True)
class ReceivedMessage:
    """A frame that survived the pipeline, with its trust status attached."""

    frame: Frame
    transport: TransportKind
    verified: bool
    """True only if a signature was checked against a held public key."""
    enrolled: bool = False
    """True only if that key was enrolled out of band rather than learned on
    first use.  Privileged actions must gate on this, not on ``verified``."""
    sender_name: str = ""
    received_at: float = 0.0
    rssi_dbm: int | None = None
    snr_db: float | None = None

    @property
    def trustworthy_for_action(self) -> bool:
        """Whether an operator may act on this without further confirmation."""
        return self.verified


@dataclasses.dataclass(frozen=True, slots=True)
class PipelineResult:
    """Outcome of processing one inbound unit."""

    message: ReceivedMessage | None = None
    dropped: DropReason | None = None
    relayed: bool = False

    @property
    def accepted(self) -> bool:
        return self.message is not None


class KeyDirectory:
    """Public keys, learned on first use or enrolled out of band.

    Two tiers, and the distinction is load-bearing:

    ``learn()`` - **trust on first use.**  How a citizen handset comes to know
        its neighbours.  A key is accepted for a node id nobody has claimed yet,
        and never replaces one that is already known.

    ``enroll()`` - **out-of-band enrolment.**  How a support post, gateway,
        DARES operator or crisis terminal gets into the directory: by QR code,
        NFC tap or a signed roster file handed over before the incident.  An
        enrolled key outranks a learned one and can only be replaced by another
        enrolment.

    Why the two tiers exist
    -----------------------
    A REMP node id is the first 6 bytes of SHA-256 over the public key - 48
    bits.  Finding a second key that collides with a *chosen* node id costs
    about 2**24 hashes, which is seconds of laptop time.  A node id is
    therefore a **routing identifier, not an authorisation credential**, and the
    platform never grants privilege on the strength of one:

    * Signature verification always uses the full 32-byte public key held for
      that id, so a collision alone forges nothing.
    * A privileged role is only ever recognised for an *enrolled* key, so an
      attacker who grinds a collision against a support post's id and gets
      their IDENTITY frame in first still does not become that support post on
      any node that was enrolled properly.
    * TOFU is used only where the alternative is worse - a citizen unable to be
      heard until somebody enrols them - and those messages are surfaced as
      unverified.

    See docs/security/THREAT-MODEL.md, threat T-04.
    """

    def __init__(self) -> None:
        self._keys: dict[bytes, PublicIdentity] = {}
        self._names: dict[bytes, str] = {}
        self._enrolled: set[bytes] = set()
        self.rejected_key_changes = 0

    def learn(self, public_key: bytes, display_name: str = "") -> bool:
        """Trust-on-first-use.  Returns False if the id is already claimed."""
        try:
            identity = PublicIdentity.from_public_key(public_key)
        except Exception:
            return False
        existing = self._keys.get(identity.node_id)
        if existing is not None and existing.public_key != public_key:
            self.rejected_key_changes += 1
            logger.warning(
                "refusing to replace the public key for node %s (enrolled=%s); this is "
                "either a node id collision or an impersonation attempt. Re-enrol the "
                "device explicitly if the key really did change.",
                identity.node_id.hex(),
                identity.node_id in self._enrolled,
            )
            return False
        self._keys[identity.node_id] = identity
        if display_name:
            self._names[identity.node_id] = display_name
        return True

    def enroll(self, public_key: bytes, display_name: str = "") -> bytes:
        """Record an out-of-band verified key, overriding any learned one.

        Returns the node id.  This is the only path that may replace an existing
        entry, and it is only ever reached from an operator action.
        """
        identity = PublicIdentity.from_public_key(public_key)
        previous = self._keys.get(identity.node_id)
        if previous is not None and previous.public_key != public_key:
            logger.warning(
                "enrolment replaces the key previously held for node %s",
                identity.node_id.hex(),
            )
        self._keys[identity.node_id] = identity
        self._enrolled.add(identity.node_id)
        if display_name:
            self._names[identity.node_id] = display_name
        return identity.node_id

    def get(self, node_id: bytes) -> PublicIdentity | None:
        return self._keys.get(node_id)

    def is_enrolled(self, node_id: bytes) -> bool:
        """True only for keys verified out of band.  Gate privilege on this."""
        return node_id in self._enrolled

    def name_of(self, node_id: bytes) -> str:
        return self._names.get(node_id, "")

    def known_ids(self) -> list[bytes]:
        return list(self._keys)

    def __len__(self) -> int:
        return len(self._keys)


MessageHandler = Callable[[ReceivedMessage], Awaitable[None]]


class ReceivePipeline:
    """Processes inbound transport units into application messages."""

    def __init__(
        self,
        identity: DeviceIdentity,
        engine: RoutingEngine,
        *,
        directory: KeyDirectory | None = None,
        unknown_sender_policy: UnknownSenderPolicy = UnknownSenderPolicy.ACCEPT_UNVERIFIED,
        group_keys: list[GroupKey] | None = None,
        relay_enabled: bool = True,
        relay_sink: Callable[[Frame], object] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.identity = identity
        self.engine = engine
        # Not ``directory or KeyDirectory()``: KeyDirectory defines __len__, so a
        # freshly-created empty one is falsy and would be silently replaced by a
        # second, private instance - leaving every enrolled key invisible to the
        # pipeline while every call site still looked correct.
        self.directory = KeyDirectory() if directory is None else directory
        self.unknown_sender_policy = unknown_sender_policy
        self.group_keys = [] if group_keys is None else group_keys
        self.relay_enabled = relay_enabled
        self.relay_sink = relay_sink
        """Optional hook that stores a relayed frame for opportunistic re-offer.

        Wire this to :meth:`~routing_engine.outbox.Outbox.enqueue_relay` on a
        node that should carry traffic across a partition.  Without it, a relay
        transmits once and forgets, which is fine on a connected mesh and
        useless on a broken one."""
        self._clock = clock
        self._dedup = DeduplicationCache()
        self._replay = ReplayGuard()
        self._handlers: list[MessageHandler] = []
        self.counters: dict[str, int] = {
            "received": 0,
            "accepted": 0,
            "relayed": 0,
            **{str(reason): 0 for reason in DropReason},
        }

    def on_message(self, handler: MessageHandler) -> None:
        self._handlers.append(handler)

    def _drop(self, reason: DropReason, detail: str = "") -> PipelineResult:
        self.counters[str(reason)] += 1
        if detail:
            logger.debug("dropped: %s (%s)", reason, detail)
        return PipelineResult(dropped=reason)

    async def process(self, inbound: InboundFrame) -> PipelineResult:
        """Run one inbound unit through the whole pipeline."""
        self.counters["received"] += 1

        # 1. Decode
        try:
            frame = Frame.decode(inbound.payload)
        except DecodeError as exc:
            return self._drop(DropReason.MALFORMED, str(exc))

        # 2. Deduplicate
        if not self._dedup.add(frame.message_id):
            return self._drop(DropReason.DUPLICATE, frame.message_id.hex())

        # 2b. Discard our own transmissions coming back at us.
        #
        # Several bearers echo: a UDP broadcast returns on the same socket, a
        # BLE mesh reflects through a neighbour, a MeshCore channel can hear
        # itself.  Without this check a gateway processes its own outbound
        # emergency report as an inbound one - opening an incident against
        # itself and acknowledging itself, which is exactly what a live run of
        # the service did before this was added.  The relay path already
        # guarded against this; the delivery path did not.
        if frame.source_id == self.identity.node_id:
            return self._drop(DropReason.OWN_ECHO, frame.message_id.hex())

        # An IDENTITY frame is self-certifying: it carries the key that signs
        # it, so it is learned before verification rather than after.  The node
        # id check below is what stops that from being a hole.
        if frame.message_type is MessageType.IDENTITY and frame.signature is not None:
            self._learn_identity(frame)

        # 3-5. Authenticate
        verified, drop = self._authenticate(frame)
        if drop is not None:
            if drop is DropReason.UNKNOWN_SENDER and (
                self.unknown_sender_policy is UnknownSenderPolicy.RELAY_ONLY
            ):
                relayed = await self._maybe_relay(frame)
                self.counters[str(drop)] += 1
                return PipelineResult(dropped=drop, relayed=relayed)
            return self._drop(drop, frame.source_id.hex())

        if frame.flags & Flags.ENCRYPTED:
            try:
                frame = decrypt_payload(frame, self.group_keys)
            except GroupKeyError as exc:
                # We cannot read it, but we can still carry it for someone who can.
                relayed = await self._maybe_relay(frame)
                self.counters[str(DropReason.UNDECRYPTABLE)] += 1
                logger.debug("undecryptable frame %s: %s", frame.message_id.hex(), exc)
                return PipelineResult(dropped=DropReason.UNDECRYPTABLE, relayed=relayed)

        # 6. Dispatch, if it is for us
        for_us = frame.destination_id == self.identity.node_id or frame.is_broadcast
        message: ReceivedMessage | None = None
        if for_us:
            message = ReceivedMessage(
                frame=frame,
                transport=inbound.transport,
                verified=verified,
                enrolled=self.directory.is_enrolled(frame.source_id),
                sender_name=self.directory.name_of(frame.source_id),
                received_at=inbound.received_at or self._clock(),
                rssi_dbm=inbound.rssi_dbm,
                snr_db=inbound.snr_db,
            )
            self.counters["accepted"] += 1
            for handler in self._handlers:
                try:
                    await handler(message)
                except Exception:
                    # A bug in one consumer must not stop the radio.
                    logger.exception("message handler raised for %s", frame.message_id.hex())

        # 7. Relay
        relayed = await self._maybe_relay(frame, skip_if_terminal=for_us and not frame.is_broadcast)
        if message is None and not relayed:
            return self._drop(DropReason.NOT_FOR_US, frame.destination_id.hex())
        return PipelineResult(message=message, relayed=relayed)

    # ---- steps --------------------------------------------------------------

    def _learn_identity(self, frame: Frame) -> None:
        try:
            payload = IdentityPayload.decode(frame.payload)
        except Exception:
            return
        if not node_id_matches(frame.source_id, payload.public_key):
            logger.warning(
                "IDENTITY frame from %s carries a key that hashes to a different node id",
                frame.source_id.hex(),
            )
            return
        if PublicIdentity.from_public_key(payload.public_key).verify_frame(frame):
            self.directory.learn(payload.public_key, payload.display_name)

    def _authenticate(self, frame: Frame) -> tuple[bool, DropReason | None]:
        policy: PriorityPolicy = self.engine.policy(frame.priority)

        if frame.signature is None:
            if policy.require_signature:
                return False, DropReason.UNSIGNED
            return False, None

        if not self._replay.accept(frame.source_id, frame.sequence):
            return False, DropReason.REPLAY

        sender = self.directory.get(frame.source_id)
        if sender is None:
            if self.unknown_sender_policy is UnknownSenderPolicy.REJECT:
                return False, DropReason.UNKNOWN_SENDER
            if self.unknown_sender_policy is UnknownSenderPolicy.RELAY_ONLY:
                return False, DropReason.UNKNOWN_SENDER
            return False, None  # ACCEPT_UNVERIFIED: deliver, flagged unverified

        if not sender.verify_frame(frame):
            return False, DropReason.BAD_SIGNATURE
        return True, None

    async def _maybe_relay(self, frame: Frame, *, skip_if_terminal: bool = False) -> bool:
        """Forward ``frame`` onward if policy and ttl allow."""
        if skip_if_terminal or not self.relay_enabled or not frame.relay_allowed:
            return False
        if frame.source_id == self.identity.node_id:
            return False  # never relay our own frame back into the mesh
        hopped = frame.with_hop()

        # Hand it to the carry store first, so that a transmission failing right
        # now does not lose the frame: the node will offer it again when the
        # network around it changes.
        if self.relay_sink is not None:
            try:
                self.relay_sink(hopped)
            except Exception:
                logger.exception("relay sink raised for %s", frame.message_id.hex())

        _, succeeded = await self.engine.dispatch(hopped)
        if succeeded:
            self.counters["relayed"] += 1
            return True
        return self.relay_sink is not None

    # ---- convenience --------------------------------------------------------

    def build_ack(
        self,
        for_message: Frame,
        kind: AckKind,
        sequence: SequenceCounter,
        note: str = "",
    ) -> Frame:
        """Build a signed ACK addressed back to the sender of ``for_message``."""
        now = int(self._clock())
        seq = sequence.next()
        ack = Frame(
            message_type=MessageType.ACK,
            message_id=derive_message_id(self.identity.node_id, seq, now),
            source_id=self.identity.node_id,
            destination_id=for_message.source_id,
            timestamp=now,
            # An ACK inherits its subject's urgency: a P1 that is acknowledged
            # only on a P4 schedule leaves the citizen staring at "sending" while
            # help is already on the way.
            priority=for_message.priority,
            category=for_message.category,
            sequence=seq,
            payload=AckPayload(kind=kind, reference_id=for_message.message_id, note=note).encode(),
            flags=Flags.RELAY_OK,
        )
        return self.identity.sign_frame(ack)

    def build_identity_announcement(
        self, sequence: SequenceCounter, display_name: str, role: int
    ) -> Frame:
        now = int(self._clock())
        seq = sequence.next()
        frame = Frame(
            message_type=MessageType.IDENTITY,
            message_id=derive_message_id(self.identity.node_id, seq, now),
            source_id=self.identity.node_id,
            timestamp=now,
            priority=Priority.P4,
            sequence=seq,
            payload=IdentityPayload(
                public_key=self.identity.public_key, role=role, display_name=display_name
            ).encode(),
            flags=Flags.RELAY_OK,
        )
        return self.identity.sign_frame(frame)
