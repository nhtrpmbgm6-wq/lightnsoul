"""Cryptographic services for REMP: identity, signing, replay and group keys."""

from __future__ import annotations

from .groups import (
    ENCRYPTION_OVERHEAD,
    MESHCORE_PUBLIC_CHANNEL_KEY,
    GroupKey,
    GroupKeyError,
    decrypt_payload,
    derive_hashtag_secret,
    encrypt_payload,
)
from .identity import (
    DeviceIdentity,
    PublicIdentity,
    SignatureVerificationError,
    verify_frame,
)
from .keystore import FileKeyStore, KeyStore, KeyStoreError, MemoryKeyStore
from .replay import DeduplicationCache, ReplayGuard, SequenceCounter

__all__ = [
    "DeduplicationCache",
    "DeviceIdentity",
    "ENCRYPTION_OVERHEAD",
    "FileKeyStore",
    "GroupKey",
    "GroupKeyError",
    "KeyStore",
    "KeyStoreError",
    "MESHCORE_PUBLIC_CHANNEL_KEY",
    "MemoryKeyStore",
    "PublicIdentity",
    "ReplayGuard",
    "SequenceCounter",
    "SignatureVerificationError",
    "decrypt_payload",
    "derive_hashtag_secret",
    "encrypt_payload",
    "verify_frame",
]
