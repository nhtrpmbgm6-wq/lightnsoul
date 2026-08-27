"""Inbound processing: decode, dedup, replay, verify, decrypt, dispatch, relay."""

from __future__ import annotations

import dataclasses
import time

from remp import (
    AckKind,
    AckPayload,
    Flags,
    Frame,
    IdentityPayload,
    MessageType,
    Priority,
    derive_message_id,
)
from remp_crypto import (
    DeviceIdentity,
    GroupKey,
    PublicIdentity,
    SequenceCounter,
    encrypt_payload,
)
from routing_engine import (
    DropReason,
    KeyDirectory,
    ReceivedMessage,
    ReceivePipeline,
    RoutingEngine,
    UnknownSenderPolicy,
)
from routing_helpers import frame_for, make_transport, registry_with
from transport_core import InboundFrame, TransportKind, VirtualMedium


async def build_pipeline(
    medium: VirtualMedium,
    identity: DeviceIdentity,
    *,
    unknown_sender_policy: UnknownSenderPolicy = UnknownSenderPolicy.ACCEPT_UNVERIFIED,
    group_keys: list[GroupKey] | None = None,
    relay_enabled: bool = True,
) -> tuple[ReceivePipeline, list[ReceivedMessage], object]:
    registry = await registry_with(make_transport(TransportKind.AIRLINK, medium))
    pipeline = ReceivePipeline(
        identity,
        RoutingEngine(registry),
        unknown_sender_policy=unknown_sender_policy,
        group_keys=group_keys,
        relay_enabled=relay_enabled,
    )
    delivered: list[ReceivedMessage] = []

    async def collect(message: ReceivedMessage) -> None:
        delivered.append(message)

    pipeline.on_message(collect)
    return pipeline, delivered, registry


def inbound(frame: Frame) -> InboundFrame:
    return InboundFrame(
        payload=frame.encode(),
        transport=TransportKind.AIRLINK,
        received_at=time.time(),
        rssi_dbm=-62,
    )


# ------------------------------------------------------------------ decode ---


async def test_garbage_is_dropped_without_raising(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    pipeline, delivered, registry = await build_pipeline(medium, identity)
    try:
        result = await pipeline.process(
            InboundFrame(payload=b"\xde\xad\xbe\xef", transport=TransportKind.AIRLINK)
        )
        assert result.dropped is DropReason.MALFORMED
        assert delivered == []
    finally:
        await registry.stop()  # type: ignore[attr-defined]


# --------------------------------------------------------------- dedup ------


async def test_duplicate_delivery_is_suppressed(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    """The mesh floods; the same frame arrives many times.  Deliver once."""
    sender = DeviceIdentity.generate()
    pipeline, delivered, registry = await build_pipeline(medium, identity)
    try:
        pipeline.directory.learn(sender.public_key, "Burger A")
        frame = frame_for(sender)
        assert (await pipeline.process(inbound(frame))).accepted
        second = await pipeline.process(inbound(frame))
        assert second.dropped is DropReason.DUPLICATE
        assert len(delivered) == 1
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_a_relayed_copy_of_a_frame_is_also_deduplicated(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    sender = DeviceIdentity.generate()
    pipeline, delivered, registry = await build_pipeline(medium, identity)
    try:
        pipeline.directory.learn(sender.public_key)
        frame = frame_for(sender)
        await pipeline.process(inbound(frame))
        relayed = frame.with_hop().with_hop()
        assert (await pipeline.process(inbound(relayed))).dropped is DropReason.DUPLICATE
        assert len(delivered) == 1
    finally:
        await registry.stop()  # type: ignore[attr-defined]


# --------------------------------------------------------------- security ---


async def test_a_verified_frame_is_marked_trustworthy(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    sender = DeviceIdentity.generate()
    pipeline, delivered, registry = await build_pipeline(medium, identity)
    try:
        pipeline.directory.learn(sender.public_key, "Steunpunt Noord")
        assert (await pipeline.process(inbound(frame_for(sender)))).accepted
        assert delivered[0].verified
        assert delivered[0].trustworthy_for_action
        assert delivered[0].sender_name == "Steunpunt Noord"
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_a_tampered_frame_from_a_known_sender_is_rejected(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    sender = DeviceIdentity.generate()
    pipeline, delivered, registry = await build_pipeline(medium, identity)
    try:
        pipeline.directory.learn(sender.public_key)
        tampered = dataclasses.replace(frame_for(sender), payload=b"vals bericht")
        assert (await pipeline.process(inbound(tampered))).dropped is DropReason.BAD_SIGNATURE
        assert delivered == []
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_an_unknown_sender_is_delivered_unverified_on_a_citizen_handset(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    """A stranger's cry for help is still worth showing - clearly labelled."""
    pipeline, delivered, registry = await build_pipeline(
        medium, identity, unknown_sender_policy=UnknownSenderPolicy.ACCEPT_UNVERIFIED
    )
    try:
        assert (await pipeline.process(inbound(frame_for(DeviceIdentity.generate())))).accepted
        assert delivered[0].verified is False
        assert delivered[0].trustworthy_for_action is False
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_an_unknown_sender_is_rejected_on_a_crisis_terminal(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    pipeline, delivered, registry = await build_pipeline(
        medium, identity, unknown_sender_policy=UnknownSenderPolicy.REJECT
    )
    try:
        result = await pipeline.process(inbound(frame_for(DeviceIdentity.generate())))
        assert result.dropped is DropReason.UNKNOWN_SENDER
        assert delivered == []
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_a_relay_only_node_carries_what_it_cannot_read(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    listener = make_transport(TransportKind.MOCK, medium, address="listener")
    await listener.connect()
    pipeline, delivered, registry = await build_pipeline(
        medium, identity, unknown_sender_policy=UnknownSenderPolicy.RELAY_ONLY
    )
    try:
        result = await pipeline.process(inbound(frame_for(DeviceIdentity.generate())))
        assert result.dropped is DropReason.UNKNOWN_SENDER
        assert result.relayed
        assert delivered == []
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_replay_of_an_old_signed_frame_is_rejected(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    """Re-injecting yesterday's P1 to fake a fresh emergency must fail."""
    sender = DeviceIdentity.generate()
    pipeline, delivered, registry = await build_pipeline(medium, identity)
    try:
        pipeline.directory.learn(sender.public_key)
        await pipeline.process(inbound(frame_for(sender, sequence=500)))
        old = frame_for(sender, sequence=5, payload=b"oud alarm")
        assert (await pipeline.process(inbound(old))).dropped is DropReason.REPLAY
        assert len(delivered) == 1
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_unsigned_frames_are_dropped_for_priorities_that_require_signing(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    pipeline, _delivered, registry = await build_pipeline(medium, identity)
    try:
        unsigned = frame_for(DeviceIdentity.generate(), priority=Priority.P1, sign=False)
        assert (await pipeline.process(inbound(unsigned))).dropped is DropReason.UNSIGNED
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_unsigned_p4_is_allowed_through_unverified(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    pipeline, delivered, registry = await build_pipeline(medium, identity)
    try:
        unsigned = frame_for(DeviceIdentity.generate(), priority=Priority.P4, sign=False)
        assert (await pipeline.process(inbound(unsigned))).accepted
        assert delivered[0].verified is False
    finally:
        await registry.stop()  # type: ignore[attr-defined]


# --------------------------------------------------------- key directory ----


async def test_identity_frames_teach_the_directory(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    sender = DeviceIdentity.generate()
    pipeline, _, registry = await build_pipeline(medium, identity)
    try:
        counter = SequenceCounter()
        announcement = ReceivePipeline(sender, pipeline.engine).build_identity_announcement(
            counter, "Burger B", role=0
        )
        await pipeline.process(inbound(announcement))
        assert pipeline.directory.get(sender.node_id) is not None
        assert pipeline.directory.name_of(sender.node_id) == "Burger B"

        # And a subsequent frame from that sender now verifies.
        assert (await pipeline.process(inbound(frame_for(sender, sequence=9)))).accepted
    finally:
        await registry.stop()  # type: ignore[attr-defined]


def test_directory_refuses_to_replace_a_known_key() -> None:
    """Silently accepting a new key for a known id is identity takeover.

    A node id is 48 bits, so an attacker can grind a colliding key in about
    2**24 hashes - seconds of laptop time.  Rather than spend that CPU here,
    the test seeds the directory's internal map so that the attacker's key
    arrives for an id that is already claimed, which is exactly the state such
    a collision produces.
    """
    directory = KeyDirectory()
    victim = DeviceIdentity.generate()
    attacker = DeviceIdentity.generate()
    directory.learn(victim.public_key, "Steunpunt Noord")

    # The attacker's key now claims the victim's node id.
    directory._keys[attacker.node_id] = PublicIdentity.from_public_key(victim.public_key)
    assert not directory.learn(attacker.public_key, "Steunpunt Noord")
    assert directory.rejected_key_changes == 1
    held = directory.get(attacker.node_id)
    assert held is not None and held.public_key == victim.public_key


def test_enrolment_outranks_trust_on_first_use() -> None:
    """A privileged identity must never depend on who spoke first."""
    directory = KeyDirectory()
    impostor = DeviceIdentity.generate()
    real_post = DeviceIdentity.generate()

    directory.learn(impostor.public_key, "Steunpunt Noord")
    assert not directory.is_enrolled(impostor.node_id)

    node_id = directory.enroll(real_post.public_key, "Steunpunt Noord")
    assert directory.is_enrolled(node_id)
    assert not directory.is_enrolled(impostor.node_id)


def test_enrolment_replaces_a_learned_key_for_the_same_id() -> None:
    directory = KeyDirectory()
    device = DeviceIdentity.generate()
    directory.learn(device.public_key, "device")
    assert directory.enroll(device.public_key, "device") == device.node_id
    assert directory.is_enrolled(device.node_id)


async def test_a_message_reports_whether_its_sender_was_enrolled(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    sender = DeviceIdentity.generate()
    pipeline, delivered, registry = await build_pipeline(medium, identity)
    try:
        pipeline.directory.enroll(sender.public_key, "DARES PA0XYZ")
        assert (await pipeline.process(inbound(frame_for(sender)))).accepted
        assert delivered[0].verified
        assert delivered[0].enrolled
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_a_learned_sender_is_verified_but_not_enrolled(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    sender = DeviceIdentity.generate()
    pipeline, delivered, registry = await build_pipeline(medium, identity)
    try:
        pipeline.directory.learn(sender.public_key, "Burger A")
        assert (await pipeline.process(inbound(frame_for(sender)))).accepted
        assert delivered[0].verified
        assert not delivered[0].enrolled
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_identity_frame_with_a_mismatched_key_is_not_learned(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    """The self-certifying shortcut must not become a hole."""
    sender = DeviceIdentity.generate()
    impostor = DeviceIdentity.generate()
    pipeline, _, registry = await build_pipeline(medium, identity)
    try:
        now = 1_700_000_000
        frame = Frame(
            message_type=MessageType.IDENTITY,
            message_id=derive_message_id(sender.node_id, 1, now),
            source_id=sender.node_id,
            timestamp=now,
            priority=Priority.P4,
            sequence=1,
            payload=IdentityPayload(
                public_key=impostor.public_key, role=0, display_name="fake"
            ).encode(),
        )
        await pipeline.process(inbound(sender.sign_frame(frame)))
        assert pipeline.directory.get(sender.node_id) is None
    finally:
        await registry.stop()  # type: ignore[attr-defined]


# ------------------------------------------------------------- encryption ---


async def test_encrypted_payload_is_opened_with_a_held_group_key(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    sender = DeviceIdentity.generate()
    key = GroupKey.generate("regio-15")
    pipeline, delivered, registry = await build_pipeline(medium, identity, group_keys=[key])
    try:
        pipeline.directory.learn(sender.public_key)
        sealed = sender.sign_frame(encrypt_payload(frame_for(sender, sign=False), key))
        assert (await pipeline.process(inbound(sealed))).accepted
        assert delivered[0].frame.payload == b"hulp"
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_an_unreadable_encrypted_frame_is_still_relayed(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    """A node that cannot read a message can still carry it for someone who can."""
    listener = make_transport(TransportKind.MOCK, medium, address="listener")
    await listener.connect()
    sender = DeviceIdentity.generate()
    pipeline, delivered, registry = await build_pipeline(medium, identity, group_keys=[])
    try:
        pipeline.directory.learn(sender.public_key)
        sealed = sender.sign_frame(
            encrypt_payload(frame_for(sender, sign=False), GroupKey.generate("other"))
        )
        result = await pipeline.process(inbound(sealed))
        assert result.dropped is DropReason.UNDECRYPTABLE
        assert result.relayed
        assert delivered == []
    finally:
        await registry.stop()  # type: ignore[attr-defined]


# ------------------------------------------------------------------ relay ---


async def test_a_frame_for_someone_else_is_relayed_not_delivered(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    listener = make_transport(TransportKind.MOCK, medium, address="listener")
    await listener.connect()
    sender = DeviceIdentity.generate()
    elsewhere = DeviceIdentity.generate()
    pipeline, delivered, registry = await build_pipeline(medium, identity)
    try:
        pipeline.directory.learn(sender.public_key)
        frame = frame_for(sender, destination=elsewhere.node_id)
        result = await pipeline.process(inbound(frame))
        assert result.relayed
        assert delivered == []
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_a_frame_addressed_to_us_is_not_relayed_onward(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    sender = DeviceIdentity.generate()
    pipeline, _delivered, registry = await build_pipeline(medium, identity)
    try:
        pipeline.directory.learn(sender.public_key)
        frame = frame_for(sender, destination=identity.node_id)
        result = await pipeline.process(inbound(frame))
        assert result.accepted
        assert not result.relayed
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_a_frame_with_no_ttl_left_is_not_relayed(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    sender = DeviceIdentity.generate()
    elsewhere = DeviceIdentity.generate()
    pipeline, _, registry = await build_pipeline(medium, identity)
    try:
        pipeline.directory.learn(sender.public_key)
        frame = frame_for(sender, destination=elsewhere.node_id, ttl=0)
        result = await pipeline.process(inbound(frame))
        assert not result.relayed
        assert result.dropped is DropReason.NOT_FOR_US
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_relaying_can_be_switched_off(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    sender = DeviceIdentity.generate()
    elsewhere = DeviceIdentity.generate()
    pipeline, _, registry = await build_pipeline(medium, identity, relay_enabled=False)
    try:
        pipeline.directory.learn(sender.public_key)
        result = await pipeline.process(inbound(frame_for(sender, destination=elsewhere.node_id)))
        assert not result.relayed
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_we_never_relay_our_own_frame_back(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    """Otherwise two nodes ping-pong a frame until its ttl runs out."""
    pipeline, _, registry = await build_pipeline(medium, identity)
    try:
        own = frame_for(identity, destination=DeviceIdentity.generate().node_id)
        result = await pipeline.process(inbound(own))
        assert not result.relayed
    finally:
        await registry.stop()  # type: ignore[attr-defined]


# -------------------------------------------------------------------- ack ---


async def test_build_ack_is_addressed_back_and_inherits_priority(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    sender = DeviceIdentity.generate()
    pipeline, _, registry = await build_pipeline(medium, identity)
    try:
        original = frame_for(sender, priority=Priority.P1, request_ack=True)
        ack = pipeline.build_ack(
            original, AckKind.ACKNOWLEDGED, SequenceCounter(), "eenheid onderweg"
        )
        assert ack.message_type is MessageType.ACK
        assert ack.destination_id == sender.node_id
        assert ack.priority is Priority.P1
        payload = AckPayload.decode(ack.payload)
        assert payload.reference_id == original.message_id
        assert payload.kind is AckKind.ACKNOWLEDGED
        assert ack.flags & Flags.SIGNED
    finally:
        await registry.stop()  # type: ignore[attr-defined]


# --------------------------------------------------------------- counters ---


async def test_a_raising_handler_does_not_stop_the_pipeline(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    pipeline, delivered, registry = await build_pipeline(medium, identity)
    try:

        async def explode(message: ReceivedMessage) -> None:
            raise RuntimeError("consumer bug")

        pipeline.on_message(explode)
        assert (await pipeline.process(inbound(frame_for(DeviceIdentity.generate())))).accepted
        assert len(delivered) == 1
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_counters_track_every_outcome(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    sender = DeviceIdentity.generate()
    pipeline, _, registry = await build_pipeline(medium, identity)
    try:
        pipeline.directory.learn(sender.public_key)
        frame = frame_for(sender)
        await pipeline.process(inbound(frame))
        await pipeline.process(inbound(frame))
        await pipeline.process(InboundFrame(payload=b"junk", transport=TransportKind.AIRLINK))
        assert pipeline.counters["received"] == 3
        assert pipeline.counters["accepted"] == 1
        assert pipeline.counters[str(DropReason.DUPLICATE)] == 1
        assert pipeline.counters[str(DropReason.MALFORMED)] == 1
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_our_own_frame_echoed_back_is_discarded(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    """Found by running the gateway for real.

    A UDP broadcast returns on the same socket, a BLE mesh reflects through a
    neighbour, a MeshCore channel can hear itself. Without this guard the
    gateway processed its own outbound emergency report as an inbound one:
    it opened an incident against itself and acknowledged itself.
    """
    pipeline, delivered, registry = await build_pipeline(medium, identity)
    try:
        own = frame_for(identity)
        result = await pipeline.process(inbound(own))
        assert result.dropped is DropReason.OWN_ECHO
        assert delivered == []
        assert not result.relayed
    finally:
        await registry.stop()  # type: ignore[attr-defined]


async def test_an_echo_of_someone_elses_frame_is_still_delivered(
    medium: VirtualMedium, identity: DeviceIdentity
) -> None:
    """The guard must key on our own node id, not on the transport echoing."""
    sender = DeviceIdentity.generate()
    pipeline, delivered, registry = await build_pipeline(medium, identity)
    try:
        pipeline.directory.learn(sender.public_key)
        assert (await pipeline.process(inbound(frame_for(sender)))).accepted
        assert len(delivered) == 1
    finally:
        await registry.stop()  # type: ignore[attr-defined]
