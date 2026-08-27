"""Device identity: an Ed25519 key pair and the node id derived from it.

Design notes
------------
* **Ed25519, not ECDSA.**  Deterministic signatures (no per-signature entropy to
  get wrong on a cheap handset), 64-byte signatures, 32-byte keys, and constant
  time verification.  See docs/security/THREAT-MODEL.md, control C-01.
* **The node id is derived, never chosen.**  ``node_id = SHA-256(pubkey)[:6]``
  means a node cannot claim someone else's identifier without also possessing
  the matching private key, so identity spoofing collapses into key theft.
* **Private key material never leaves this object in the mobile app.**  On
  iOS/Android the key lives in the Secure Enclave / StrongBox and the platform
  performs the signature; this class is the reference implementation used by
  the gateway, simulator and tests.  See :mod:`remp_crypto.keystore`.
"""

from __future__ import annotations

import dataclasses

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from remp import Frame, derive_node_id


class SignatureVerificationError(Exception):
    """A frame's signature did not verify against the offered public key."""


@dataclasses.dataclass(frozen=True, slots=True)
class PublicIdentity:
    """The part of an identity that is safe to broadcast."""

    public_key: bytes
    node_id: bytes

    @classmethod
    def from_public_key(cls, public_key: bytes) -> PublicIdentity:
        return cls(public_key=public_key, node_id=derive_node_id(public_key))

    def verify(self, message: bytes, signature: bytes) -> bool:
        """Return True iff ``signature`` is a valid Ed25519 signature."""
        try:
            Ed25519PublicKey.from_public_bytes(self.public_key).verify(signature, message)
        except (InvalidSignature, ValueError):
            return False
        return True

    def verify_frame(self, frame: Frame) -> bool:
        """Return True iff the frame is signed by this identity *and* claims it.

        Both halves matter.  Checking only the signature would let a node replay
        someone else's signed frame under its own ``source_id``; checking only
        the id would let anyone claim any id.
        """
        if frame.signature is None:
            return False
        if frame.source_id != self.node_id:
            return False
        return self.verify(frame.signing_image(), frame.signature)


class DeviceIdentity:
    """A private Ed25519 identity held in process memory.

    The private key is deliberately not exposed as a property; use
    :meth:`export_private_bytes` at the one place that needs it (persisting to a
    :class:`~remp_crypto.keystore.KeyStore`) so that accidental leaks into logs
    or API responses are hard to write.
    """

    __slots__ = ("_private", "_public")

    def __init__(self, private_key: Ed25519PrivateKey) -> None:
        self._private = private_key
        self._public = PublicIdentity.from_public_key(
            private_key.public_key().public_bytes(
                encoding=serialization.Encoding.Raw,
                format=serialization.PublicFormat.Raw,
            )
        )

    @classmethod
    def generate(cls) -> DeviceIdentity:
        """Create a fresh identity from the OS CSPRNG."""
        return cls(Ed25519PrivateKey.generate())

    @classmethod
    def from_private_bytes(cls, seed: bytes) -> DeviceIdentity:
        """Restore an identity from its 32-byte Ed25519 seed."""
        if len(seed) != 32:
            raise ValueError(f"ed25519 seed must be 32 bytes, got {len(seed)}")
        return cls(Ed25519PrivateKey.from_private_bytes(seed))

    @property
    def public(self) -> PublicIdentity:
        return self._public

    @property
    def node_id(self) -> bytes:
        return self._public.node_id

    @property
    def public_key(self) -> bytes:
        return self._public.public_key

    def export_private_bytes(self) -> bytes:
        """Return the 32-byte seed.  Only for persistence into a KeyStore."""
        return self._private.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        )

    def sign(self, message: bytes) -> bytes:
        return self._private.sign(message)

    def sign_frame(self, frame: Frame) -> Frame:
        """Return a copy of ``frame`` carrying this identity's signature.

        Refuses to sign a frame that claims a different source, because a signed
        frame with someone else's ``source_id`` is exactly the artefact an
        attacker wants and there is no legitimate reason to produce one.
        """
        if frame.source_id != self.node_id:
            raise ValueError(
                f"refusing to sign a frame whose source_id ({frame.source_id.hex()}) "
                f"is not this identity ({self.node_id.hex()})"
            )
        return frame.with_signature(self.sign(frame.signing_image()))

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"<DeviceIdentity node_id={self.node_id.hex()}>"


def verify_frame(frame: Frame, public_key: bytes) -> None:
    """Verify ``frame`` against ``public_key``, raising on failure.

    Raises :class:`SignatureVerificationError` rather than returning a bool so
    that a caller cannot forget to check the result.
    """
    identity = PublicIdentity.from_public_key(public_key)
    if not identity.verify_frame(frame):
        raise SignatureVerificationError(
            f"signature check failed for message {frame.message_id.hex()}"
        )
