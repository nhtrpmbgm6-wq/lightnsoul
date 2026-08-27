"""Secure storage for private keys and group secrets.

Platform mapping
----------------
============  ==========================================================
Platform      Backing store
============  ==========================================================
iOS           Keychain with ``kSecAttrTokenIDSecureEnclave`` where the key
              type allows; otherwise Keychain with
              ``kSecAttrAccessibleWhenUnlockedThisDeviceOnly``.
Android       Android Keystore, StrongBox-backed when
              ``FEATURE_STRONGBOX_KEYSTORE`` is present.
Gateway       :class:`FileKeyStore` - a passphrase-wrapped file, unlocked at
              service start from an operator-entered passphrase or a systemd
              credential.
Tests/sim     :class:`MemoryKeyStore`.
============  ==========================================================

**Secure Enclave caveat (documented, not hidden):** the Secure Enclave supports
NIST P-256 only - it cannot hold an Ed25519 key.  REMP therefore uses one of two
profiles, selected per device and recorded in the identity record:

``ed25519-software``
    Ed25519 seed sealed in the Keychain/Keystore, decrypted into app memory to
    sign.  Default, interoperable, what the wire format specifies.

``p256-hardware``
    A P-256 key generated *inside* the Secure Enclave/StrongBox that never
    leaves it, used to wrap the Ed25519 seed at rest.  The signing key is still
    Ed25519 (so the wire format is unchanged) but it is only ever in plaintext
    memory while the app is in the foreground and unlocked.

The second profile is what the mobile app uses; see
``docs/security/KEY-MANAGEMENT.md``.
"""

from __future__ import annotations

import abc
import json
import os
import stat
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from .identity import DeviceIdentity

#: scrypt parameters for the gateway's passphrase-wrapped key file.  n=2**15 is
#: ~100 ms on a Raspberry Pi 5, which is an acceptable one-off cost at service
#: start and a painful one for an offline guesser.
_SCRYPT_N = 2**15
_SCRYPT_R = 8
_SCRYPT_P = 1
_KEY_LEN = 32


class KeyStoreError(Exception):
    """Raised when a key cannot be stored or retrieved."""


class KeyStore(abc.ABC):
    """Abstract secure storage for the device identity and shared secrets."""

    @abc.abstractmethod
    def load_identity(self) -> DeviceIdentity | None:
        """Return the stored device identity, or None if this device has none."""

    @abc.abstractmethod
    def store_identity(self, identity: DeviceIdentity) -> None:
        """Persist ``identity``, replacing any previous one."""

    @abc.abstractmethod
    def load_group_key(self, group_id: str) -> bytes | None: ...

    @abc.abstractmethod
    def store_group_key(self, group_id: str, key: bytes) -> None: ...

    @abc.abstractmethod
    def list_group_ids(self) -> list[str]: ...

    @abc.abstractmethod
    def delete_group_key(self, group_id: str) -> None: ...

    def get_or_create_identity(self) -> DeviceIdentity:
        """Return the stored identity, generating and persisting one if absent."""
        identity = self.load_identity()
        if identity is None:
            identity = DeviceIdentity.generate()
            self.store_identity(identity)
        return identity


class MemoryKeyStore(KeyStore):
    """Non-persistent key store for tests, the simulator and ephemeral nodes."""

    def __init__(self) -> None:
        self._identity: DeviceIdentity | None = None
        self._groups: dict[str, bytes] = {}

    def load_identity(self) -> DeviceIdentity | None:
        return self._identity

    def store_identity(self, identity: DeviceIdentity) -> None:
        self._identity = identity

    def load_group_key(self, group_id: str) -> bytes | None:
        return self._groups.get(group_id)

    def store_group_key(self, group_id: str, key: bytes) -> None:
        self._groups[group_id] = key

    def list_group_ids(self) -> list[str]:
        return sorted(self._groups)

    def delete_group_key(self, group_id: str) -> None:
        self._groups.pop(group_id, None)


class FileKeyStore(KeyStore):
    """Passphrase-wrapped key file for the gateway service.

    The file holds a single ChaCha20-Poly1305 ciphertext over a JSON document.
    The whole document is re-encrypted on every write: key material is a few
    hundred bytes, so there is no reason to accept the complexity of
    incremental updates in the component whose failure mode is "the emergency
    gateway can no longer prove who it is".
    """

    _MAGIC = "remp-keystore-v1"

    def __init__(self, path: Path | str, passphrase: str) -> None:
        self._path = Path(path)
        self._passphrase = passphrase.encode("utf-8")
        self._cache: dict[str, str] | None = None

    # ---- crypto plumbing ----------------------------------------------------

    def _derive(self, salt: bytes) -> bytes:
        kdf = Scrypt(salt=salt, length=_KEY_LEN, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P)
        return kdf.derive(self._passphrase)

    def _read(self) -> dict[str, str]:
        if self._cache is not None:
            return self._cache
        if not self._path.exists():
            self._cache = {}
            return self._cache
        blob = self._path.read_bytes()
        if len(blob) < 16 + 12 + 16:
            raise KeyStoreError(f"{self._path} is truncated or not a REMP key store")
        salt, nonce, ciphertext = blob[:16], blob[16:28], blob[28:]
        try:
            plaintext = ChaCha20Poly1305(self._derive(salt)).decrypt(nonce, ciphertext, None)
        except Exception as exc:  # cryptography raises InvalidTag
            raise KeyStoreError(
                "could not decrypt the key store - wrong passphrase or corrupt file"
            ) from exc
        document = json.loads(plaintext)
        if document.get("magic") != self._MAGIC:
            raise KeyStoreError("key store magic mismatch")
        self._cache = dict(document["entries"])
        return self._cache

    def _write(self, entries: dict[str, str]) -> None:
        salt = os.urandom(16)
        nonce = os.urandom(12)
        plaintext = json.dumps({"magic": self._MAGIC, "entries": entries}).encode("utf-8")
        ciphertext = ChaCha20Poly1305(self._derive(salt)).encrypt(nonce, plaintext, None)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(salt + nonce + ciphertext)
        os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
        # Atomic replace: a power cut mid-write must never leave the gateway
        # without a usable identity file.
        os.replace(tmp, self._path)
        self._cache = entries

    # ---- KeyStore -----------------------------------------------------------

    def load_identity(self) -> DeviceIdentity | None:
        seed_hex = self._read().get("identity")
        return (
            None if seed_hex is None else DeviceIdentity.from_private_bytes(bytes.fromhex(seed_hex))
        )

    def store_identity(self, identity: DeviceIdentity) -> None:
        entries = dict(self._read())
        entries["identity"] = identity.export_private_bytes().hex()
        self._write(entries)

    def load_group_key(self, group_id: str) -> bytes | None:
        value = self._read().get(f"group:{group_id}")
        return None if value is None else bytes.fromhex(value)

    def store_group_key(self, group_id: str, key: bytes) -> None:
        entries = dict(self._read())
        entries[f"group:{group_id}"] = key.hex()
        self._write(entries)

    def list_group_ids(self) -> list[str]:
        return sorted(k[len("group:") :] for k in self._read() if k.startswith("group:"))

    def delete_group_key(self, group_id: str) -> None:
        entries = dict(self._read())
        entries.pop(f"group:{group_id}", None)
        self._write(entries)
