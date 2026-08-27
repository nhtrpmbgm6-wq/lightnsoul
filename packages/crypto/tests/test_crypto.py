"""Tests for identity, signing, replay protection, group keys and the key store."""

from __future__ import annotations

import dataclasses

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from remp import Category, Flags, Frame, MessageType, Priority, derive_message_id
from remp.constants import REMP_EPOCH

from remp_crypto import (
    DeduplicationCache,
    DeviceIdentity,
    FileKeyStore,
    GroupKey,
    GroupKeyError,
    KeyStoreError,
    MemoryKeyStore,
    PublicIdentity,
    ReplayGuard,
    SequenceCounter,
    SignatureVerificationError,
    decrypt_payload,
    derive_hashtag_secret,
    encrypt_payload,
    verify_frame,
)


def build_frame(identity: DeviceIdentity, *, sequence: int = 1, payload: bytes = b"hulp") -> Frame:
    timestamp = REMP_EPOCH + 500_000
    return Frame(
        message_type=MessageType.EMERGENCY,
        message_id=derive_message_id(identity.node_id, sequence, timestamp),
        source_id=identity.node_id,
        timestamp=timestamp,
        priority=Priority.P1,
        category=Category.MEDICAL,
        sequence=sequence,
        payload=payload,
    )


# ---------------------------------------------------------------- identity ---


def test_node_id_is_derived_from_public_key() -> None:
    identity = DeviceIdentity.generate()
    assert PublicIdentity.from_public_key(identity.public_key).node_id == identity.node_id


def test_sign_and_verify_round_trip() -> None:
    identity = DeviceIdentity.generate()
    signed = identity.sign_frame(build_frame(identity))
    verify_frame(signed, identity.public_key)  # must not raise


def test_signature_survives_relaying() -> None:
    """The property the whole store-and-forward design rests on."""
    identity = DeviceIdentity.generate()
    signed = identity.sign_frame(build_frame(identity))
    relayed = signed.with_hop().with_hop().with_hop()
    verify_frame(relayed, identity.public_key)


def test_signature_survives_encode_decode() -> None:
    identity = DeviceIdentity.generate()
    signed = identity.sign_frame(build_frame(identity))
    verify_frame(Frame.decode(signed.encode()), identity.public_key)


def test_tampered_payload_fails_verification() -> None:
    identity = DeviceIdentity.generate()
    signed = identity.sign_frame(build_frame(identity))
    tampered = dataclasses.replace(signed, payload=b"geen hulp nodig")
    with pytest.raises(SignatureVerificationError):
        verify_frame(tampered, identity.public_key)


def test_tampered_priority_fails_verification() -> None:
    """Escalating someone else's P4 into a P1 must be detectable."""
    identity = DeviceIdentity.generate()
    signed = identity.sign_frame(dataclasses.replace(build_frame(identity), priority=Priority.P4))
    escalated = dataclasses.replace(signed, priority=Priority.P1)
    with pytest.raises(SignatureVerificationError):
        verify_frame(escalated, identity.public_key)


def test_frame_signed_by_another_identity_is_rejected() -> None:
    alice, mallory = DeviceIdentity.generate(), DeviceIdentity.generate()
    signed = alice.sign_frame(build_frame(alice))
    with pytest.raises(SignatureVerificationError):
        verify_frame(signed, mallory.public_key)


def test_replaying_a_signed_frame_under_a_new_source_id_is_rejected() -> None:
    """Mallory takes Alice's signed frame and relabels it as her own."""
    alice, mallory = DeviceIdentity.generate(), DeviceIdentity.generate()
    signed = alice.sign_frame(build_frame(alice))
    stolen = dataclasses.replace(signed, source_id=mallory.node_id)
    assert not PublicIdentity.from_public_key(mallory.public_key).verify_frame(stolen)
    assert not PublicIdentity.from_public_key(alice.public_key).verify_frame(stolen)


def test_identity_refuses_to_sign_for_another_source() -> None:
    alice, bob = DeviceIdentity.generate(), DeviceIdentity.generate()
    with pytest.raises(ValueError, match="refusing to sign"):
        alice.sign_frame(build_frame(bob))


def test_unsigned_frame_never_verifies() -> None:
    identity = DeviceIdentity.generate()
    assert not PublicIdentity.from_public_key(identity.public_key).verify_frame(
        build_frame(identity)
    )


def test_identity_restores_from_seed() -> None:
    original = DeviceIdentity.generate()
    restored = DeviceIdentity.from_private_bytes(original.export_private_bytes())
    assert restored.node_id == original.node_id
    verify_frame(restored.sign_frame(build_frame(restored)), original.public_key)


def test_repr_does_not_leak_private_key() -> None:
    identity = DeviceIdentity.generate()
    assert identity.export_private_bytes().hex() not in repr(identity)


# ------------------------------------------------------------------ replay ---


def test_dedup_reports_first_sight_then_duplicates() -> None:
    cache = DeduplicationCache()
    assert cache.add(b"\x01" * 8) is True
    assert cache.add(b"\x01" * 8) is False


def test_dedup_evicts_by_capacity() -> None:
    cache = DeduplicationCache(capacity=4)
    for i in range(10):
        cache.add(bytes([i]) * 8)
    assert len(cache) == 4
    assert not cache.seen(b"\x00" * 8)
    assert cache.seen(b"\x09" * 8)


def test_dedup_expires_by_age() -> None:
    now = [1000.0]
    cache = DeduplicationCache(ttl_seconds=60, clock=lambda: now[0])
    cache.add(b"\xaa" * 8)
    now[0] += 61
    assert not cache.seen(b"\xaa" * 8)


def test_replay_guard_accepts_increasing_sequences() -> None:
    guard = ReplayGuard()
    for seq in range(1, 200):
        assert guard.accept(b"src123", seq)


def test_replay_guard_rejects_exact_replay() -> None:
    guard = ReplayGuard()
    assert guard.accept(b"src123", 10)
    assert not guard.accept(b"src123", 10)


def test_replay_guard_tolerates_reordering_inside_the_window() -> None:
    guard = ReplayGuard(window_size=64)
    assert guard.accept(b"src123", 100)
    assert guard.accept(b"src123", 98)
    assert guard.accept(b"src123", 99)
    assert not guard.accept(b"src123", 98)


def test_replay_guard_rejects_frames_older_than_the_window() -> None:
    guard = ReplayGuard(window_size=8)
    guard.accept(b"src123", 100)
    assert not guard.accept(b"src123", 50)


def test_replay_guard_slides_correctly_on_a_large_jump() -> None:
    guard = ReplayGuard(window_size=8)
    guard.accept(b"src123", 10)
    assert guard.accept(b"src123", 1000)
    assert not guard.accept(b"src123", 1000)
    assert guard.accept(b"src123", 999)


def test_replay_guard_isolates_sources() -> None:
    guard = ReplayGuard()
    assert guard.accept(b"aaaaaa", 5)
    assert guard.accept(b"bbbbbb", 5)


def test_replay_guard_state_survives_a_reboot() -> None:
    guard = ReplayGuard()
    guard.accept(b"src123", 42)
    restored = ReplayGuard.from_state(guard.export_state())
    assert not restored.accept(b"src123", 42)
    assert restored.highest_seen(b"src123") == 42


def test_sequence_counter_jumps_forward_after_restore() -> None:
    """Reusing a sequence number would make our own traffic look like a replay."""
    counter = SequenceCounter()
    for _ in range(5):
        counter.next()
    restored = SequenceCounter.restore(counter.value, reboot_gap=16)
    assert restored.next() > counter.value


# -------------------------------------------------------------- group keys ---


def test_group_encrypt_decrypt_round_trip() -> None:
    identity = DeviceIdentity.generate()
    key = GroupKey.generate("steunpunt-noord")
    frame = build_frame(identity, payload=b"patient J. de V., diabetes, insuline nodig")
    sealed = encrypt_payload(frame, key)
    assert sealed.flags & Flags.ENCRYPTED
    assert b"diabetes" not in sealed.payload
    assert decrypt_payload(sealed, [key]).payload == frame.payload


def test_group_decrypt_with_wrong_key_is_rejected() -> None:
    identity = DeviceIdentity.generate()
    sealed = encrypt_payload(build_frame(identity), GroupKey.generate("a"))
    with pytest.raises(GroupKeyError, match="no held group key"):
        decrypt_payload(sealed, [GroupKey.generate("b")])


def test_ciphertext_cannot_be_moved_into_another_frame() -> None:
    """Associated data binds the ciphertext to its header."""
    identity = DeviceIdentity.generate()
    key = GroupKey.generate("g")
    sealed = encrypt_payload(build_frame(identity), key)
    relabelled = dataclasses.replace(sealed, priority=Priority.P1, category=Category.FIRE)
    with pytest.raises(GroupKeyError, match="authentication failed"):
        decrypt_payload(relabelled, [key])


def test_encrypt_then_sign_verifies() -> None:
    """The mandated order: encrypt the payload, then sign the finished frame."""
    identity = DeviceIdentity.generate()
    key = GroupKey.generate("g")
    signed = identity.sign_frame(encrypt_payload(build_frame(identity), key))
    on_the_wire = Frame.decode(signed.encode())
    verify_frame(on_the_wire, identity.public_key)
    assert decrypt_payload(on_the_wire, [key]).payload == b"hulp"


def test_rotation_changes_the_key_and_the_key_id() -> None:
    key = GroupKey.generate("g")
    rotated = key.rotate()
    assert rotated.epoch == 1
    assert rotated.derived_key() != key.derived_key()
    assert rotated.key_id != key.key_id


def test_old_epoch_ciphertext_still_opens_while_the_old_key_is_held() -> None:
    """Rotation must not strand messages already in flight in the mesh."""
    identity = DeviceIdentity.generate()
    key = GroupKey.generate("g")
    sealed = encrypt_payload(build_frame(identity), key)
    rotated = key.rotate()
    assert decrypt_payload(sealed, [rotated, key]).payload == b"hulp"
    with pytest.raises(GroupKeyError):
        decrypt_payload(sealed, [rotated])


def test_double_encryption_is_refused() -> None:
    identity = DeviceIdentity.generate()
    key = GroupKey.generate("g")
    with pytest.raises(GroupKeyError, match="already encrypted"):
        encrypt_payload(encrypt_payload(build_frame(identity), key), key)


def test_decrypt_is_a_noop_on_a_plaintext_frame() -> None:
    identity = DeviceIdentity.generate()
    frame = build_frame(identity)
    assert decrypt_payload(frame, []) is frame


def test_meshcore_hashtag_derivation_matches_the_published_example() -> None:
    """From MeshCore/docs/companion_protocol.md: '#test' -> 9cd8fcf2..."""
    assert derive_hashtag_secret("#test").hex() == "9cd8fcf22a47333b591d96a2b848b73f"


def test_group_key_rejects_a_short_root_secret() -> None:
    with pytest.raises(GroupKeyError):
        GroupKey(group_id="g", root_secret=b"short")


# --------------------------------------------------------------- key store ---


def test_memory_key_store_round_trip() -> None:
    store = MemoryKeyStore()
    assert store.load_identity() is None
    identity = store.get_or_create_identity()
    assert store.get_or_create_identity().node_id == identity.node_id


def test_file_key_store_round_trip(tmp_path: object) -> None:
    path = tmp_path / "keys.remp"  # type: ignore[operator]
    store = FileKeyStore(path, "correct horse battery staple")
    identity = store.get_or_create_identity()
    key = GroupKey.generate("regio")
    store.store_group_key("regio", key.root_secret)

    reopened = FileKeyStore(path, "correct horse battery staple")
    loaded = reopened.load_identity()
    assert loaded is not None
    assert loaded.node_id == identity.node_id
    assert reopened.load_group_key("regio") == key.root_secret
    assert reopened.list_group_ids() == ["regio"]


def test_file_key_store_rejects_a_wrong_passphrase(tmp_path: object) -> None:
    path = tmp_path / "keys.remp"  # type: ignore[operator]
    FileKeyStore(path, "right").get_or_create_identity()
    with pytest.raises(KeyStoreError, match="wrong passphrase"):
        FileKeyStore(path, "wrong").load_identity()


def test_file_key_store_is_not_world_readable(tmp_path: object) -> None:
    path = tmp_path / "keys.remp"  # type: ignore[operator]
    FileKeyStore(path, "pw").get_or_create_identity()
    assert path.stat().st_mode & 0o077 == 0  # type: ignore[attr-defined]


def test_file_key_store_ciphertext_does_not_contain_the_seed(tmp_path: object) -> None:
    path = tmp_path / "keys.remp"  # type: ignore[operator]
    store = FileKeyStore(path, "pw")
    identity = store.get_or_create_identity()
    assert identity.export_private_bytes() not in path.read_bytes()  # type: ignore[attr-defined]


def test_file_key_store_delete(tmp_path: object) -> None:
    path = tmp_path / "keys.remp"  # type: ignore[operator]
    store = FileKeyStore(path, "pw")
    store.store_group_key("g", b"\x01" * 32)
    store.delete_group_key("g")
    assert FileKeyStore(path, "pw").load_group_key("g") is None


# ---------------------------------------------------------------- property ---


@settings(max_examples=50, deadline=None)
@given(payload=st.binary(max_size=200), sequence=st.integers(min_value=0, max_value=0xFFFFFFFF))
def test_sign_verify_property(payload: bytes, sequence: int) -> None:
    identity = DeviceIdentity.generate()
    signed = identity.sign_frame(build_frame(identity, sequence=sequence, payload=payload))
    verify_frame(Frame.decode(signed.encode()), identity.public_key)


@settings(max_examples=100, deadline=None)
@given(st.lists(st.integers(min_value=0, max_value=500), min_size=1, max_size=120))
def test_replay_guard_never_accepts_the_same_sequence_twice(sequences: list[int]) -> None:
    guard = ReplayGuard(window_size=64)
    accepted: set[int] = set()
    for seq in sequences:
        if guard.accept(b"src123", seq):
            assert seq not in accepted
            accepted.add(seq)


def test_replay_guard_boundary_shift_still_remembers_the_previous_highest() -> None:
    """Regression: a jump of exactly one window used to wipe the old highest.

    Found by the property test above with sequences [435, 499, 435] at the
    default 64-wide window: 499 - 435 == 64, and clearing the bitmap let the
    replay of 435 through even though 435 was still inside the window.
    """
    guard = ReplayGuard(window_size=64)
    assert guard.accept(b"src123", 435)
    assert guard.accept(b"src123", 499)
    assert not guard.accept(b"src123", 435)


def test_replay_guard_forgets_only_what_is_truly_out_of_window() -> None:
    guard = ReplayGuard(window_size=8)
    assert guard.accept(b"src123", 100)
    assert guard.accept(b"src123", 108)  # shift == window_size
    assert not guard.accept(b"src123", 100)
    assert guard.accept(b"src123", 117)  # shift > window_size
    assert not guard.accept(b"src123", 108)  # still inside the new window
