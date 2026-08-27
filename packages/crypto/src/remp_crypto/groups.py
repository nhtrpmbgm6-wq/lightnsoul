"""Group keys, payload encryption and key rotation.

REMP's default posture is **signed but not encrypted**.  An emergency broadcast
that only the intended recipient can read is worthless when the intended
recipient's radio is dead and a passing volunteer could have relayed it.
Authenticity and integrity are mandatory; confidentiality is opt-in per group.
(See docs/security/THREAT-MODEL.md, section "Why not encrypt everything".)

When confidentiality *is* wanted - operational traffic between a support post
and a crisis organisation, casualty details, anything with a name in it - a
group key is used:

* 32-byte root secret, distributed out of band (QR code, NFC, printed sheet).
* Per-epoch keys derived with HKDF-SHA256 so a rotation does not require
  redistributing the root.
* ChaCha20-Poly1305 over the payload, with the frame's immutable header bound in
  as associated data so a ciphertext cannot be lifted into a different frame.
"""

from __future__ import annotations

import dataclasses
import hmac
import os
import struct
from hashlib import sha256

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from remp import Flags, Frame

#: ChaCha20-Poly1305 overhead: 8-byte nonce prefix stored in the payload plus a
#: 16-byte tag.  Budget this when checking a frame against a transport MTU.
ENCRYPTION_OVERHEAD = 8 + 16

_HKDF_INFO_PREFIX = b"REMP-v1 group-epoch "


class GroupKeyError(Exception):
    """Raised on decryption failure or an unknown group/epoch."""


@dataclasses.dataclass(frozen=True, slots=True)
class GroupKey:
    """A shared secret for a named group, at a specific rotation epoch."""

    group_id: str
    root_secret: bytes
    epoch: int = 0

    def __post_init__(self) -> None:
        if len(self.root_secret) != 32:
            raise GroupKeyError("group root secret must be 32 bytes")
        if not 0 <= self.epoch <= 0xFFFF:
            raise GroupKeyError("epoch must fit in 16 bits")

    @classmethod
    def generate(cls, group_id: str) -> GroupKey:
        return cls(group_id=group_id, root_secret=os.urandom(32), epoch=0)

    @property
    def key_id(self) -> bytes:
        """4-byte public identifier: which group and epoch a ciphertext needs.

        Derived from the root secret rather than from the group name so that
        observing traffic does not reveal which named group is talking.
        """
        digest = hmac.new(self.root_secret, b"REMP-v1 key-id", sha256).digest()
        return digest[:2] + struct.pack("<H", self.epoch)

    def derived_key(self) -> bytes:
        """The 32-byte AEAD key for this epoch."""
        return HKDF(
            algorithm=SHA256(),
            length=32,
            salt=None,
            info=_HKDF_INFO_PREFIX + self.group_id.encode("utf-8") + struct.pack("<H", self.epoch),
        ).derive(self.root_secret)

    def rotate(self) -> GroupKey:
        """Return the next epoch of this group key.

        Rotation is a pure forward step from the same root, so a device that
        missed the rotation announcement can still catch up by deriving forward,
        while an attacker who compromises epoch N cannot derive epoch N-1.
        """
        return dataclasses.replace(self, epoch=self.epoch + 1)


def _associated_data(frame: Frame) -> bytes:
    """The immutable header fields bound into the AEAD.

    Binding source, destination, message id, timestamp, priority and category
    means a ciphertext cannot be cut out of a P4 informational message and
    pasted into a forged P1, nor re-attributed to another sender.  Mutable
    routing fields (hop_count, ttl, flags) are excluded for the same reason they
    are excluded from the signature.
    """
    return b"".join(
        [
            bytes([int(frame.message_type)]),
            frame.message_id,
            frame.source_id,
            frame.destination_id,
            struct.pack("<I", frame.timestamp),
            bytes([int(frame.priority), int(frame.category)]),
        ]
    )


def encrypt_payload(frame: Frame, key: GroupKey) -> Frame:
    """Return a copy of ``frame`` with its payload encrypted under ``key``.

    Layout of the resulting payload::

        [key_id (4)] [nonce_suffix (8)] [ciphertext+tag (n+16)]

    The 12-byte AEAD nonce is ``message_id[:4] || nonce_suffix``.  Mixing the
    message id in means that even if a device's RNG is poor, two different
    messages cannot collide on a nonce unless they also collide on message id,
    which deduplication would already have caught.
    """
    if frame.flags & Flags.ENCRYPTED:
        raise GroupKeyError("frame payload is already encrypted")
    nonce_suffix = os.urandom(8)
    nonce = frame.message_id[:4] + nonce_suffix
    ciphertext = ChaCha20Poly1305(key.derived_key()).encrypt(
        nonce, frame.payload, _associated_data(frame)
    )
    return dataclasses.replace(
        frame,
        payload=key.key_id + nonce_suffix + ciphertext,
        flags=frame.flags | Flags.ENCRYPTED,
        signature=None,  # the signature must be recomputed over the ciphertext
    )


def decrypt_payload(frame: Frame, candidates: list[GroupKey]) -> Frame:
    """Return a copy of ``frame`` with its payload decrypted.

    ``candidates`` is every group key this node holds; the 4-byte key id selects
    which one to try, so this is O(1) in practice rather than trial decryption.
    """
    if not frame.flags & Flags.ENCRYPTED:
        return frame
    if len(frame.payload) < 4 + 8 + 16:
        raise GroupKeyError("encrypted payload is too short to be valid")
    key_id, nonce_suffix, ciphertext = (
        frame.payload[:4],
        frame.payload[4:12],
        frame.payload[12:],
    )
    for key in candidates:
        if hmac.compare_digest(key.key_id, key_id):
            nonce = frame.message_id[:4] + nonce_suffix
            try:
                plaintext = ChaCha20Poly1305(key.derived_key()).decrypt(
                    nonce, ciphertext, _associated_data(frame)
                )
            except InvalidTag as exc:
                raise GroupKeyError(
                    f"authentication failed for group key {key.group_id} "
                    f"epoch {key.epoch} - tampered frame or wrong key"
                ) from exc
            return dataclasses.replace(
                frame,
                payload=plaintext,
                flags=frame.flags & ~Flags.ENCRYPTED,
                signature=None,
            )
    raise GroupKeyError(f"no held group key matches key id {key_id.hex()}")


def derive_hashtag_secret(name: str) -> bytes:
    """MeshCore hashtag-channel key derivation: ``sha256(name)[:16]``.

    Reproduced here so a REMP node can join the same public/hashtag channels a
    MeshCore user would, without depending on the firmware.  Documented in
    MeshCore/docs/companion_protocol.md, "Channel Types".  These keys are *not*
    secret - anyone who can guess the channel name derives them - and REMP
    treats such channels as public.
    """
    return sha256(name.encode("utf-8")).digest()[:16]


#: The publicly known MeshCore default channel key, from the same document.
#: Present so the app can read the public channel; never used for anything that
#: needs confidentiality.
MESHCORE_PUBLIC_CHANNEL_KEY = bytes.fromhex("8b3387e9c5cdea6ac9e5edbaa115cd72")
