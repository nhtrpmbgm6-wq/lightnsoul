# Key management

## 1. Keys in the system

| Key | Type | Where it lives | Lifetime |
|---|---|---|---|
| Device signing key | Ed25519 seed, 32 bytes | Keychain / Android Keystore / gateway key store | Life of the device install |
| Database key (handset) | 32 bytes | Same secure storage, separate entry | Life of the install |
| Database seal key (gateway) | HKDF from the key store root | Derived on start, never stored | Derived |
| Group key root | 32 bytes | Key store, distributed out of band | Until root rotation |
| Group epoch key | HKDF(root, group, epoch) | Derived on use | One epoch |
| API token | Operator-chosen string | Gateway environment | Until changed |

## 2. Why the Secure Enclave does not hold the signing key

The Apple Secure Enclave supports **NIST P-256 only**. It cannot store or use an
Ed25519 key. StrongBox on Android has a similar restriction in practice.

REMP's wire format specifies Ed25519 — deterministic signatures with no
per-signature entropy to get wrong on a cheap handset, 64-byte signatures,
constant-time verification. Switching to P-256 to satisfy the enclave would cost
71-byte DER signatures on a 163-byte budget and reintroduce nonce-generation
risk. So there are two profiles:

**`ed25519-software`** (default, interoperable)
The seed is sealed in the Keychain with
`kSecAttrAccessibleWhenUnlockedThisDeviceOnly` and `synchronizable = false`, or
in the Android Keystore with encrypted shared preferences. It is decrypted into
app memory to sign.

**`p256-hardware`** (recommended where available)
A P-256 key generated inside the enclave, which never leaves it, wraps the
Ed25519 seed at rest. The signing key is still Ed25519 — the wire format is
unchanged — but it is only ever in plaintext memory while the app is in the
foreground and the device is unlocked.

The profile is recorded per device. Neither is a lie about what the hardware is
doing, which is the point of documenting it rather than saying "hardware-backed
keys" and leaving it there.

**Never synced.** `synchronizable = false` and
`…ThisDeviceOnly` mean an emergency identity never follows an iCloud backup onto
someone else's phone. An identity that can be restored elsewhere is an
impersonation waiting to happen.

## 3. Enrolment

Trust-on-first-use is how a citizen handset learns its neighbours. It is **not**
how privilege is granted. See threat T-04.

Every privileged identity — support post, gateway, DARES operator, crisis
terminal — must be enrolled out of band **before an incident**:

```bash
curl -X POST http://gateway.local:8080/identities/enroll \
  -H "Authorization: Bearer $REMP_API_TOKEN" \
  -H "X-REMP-Role: operator" \
  -H "Content-Type: application/json" \
  -d '{"public_key": "<64 hex characters>",
       "display_name": "Steunpunt Noord",
       "role": "volunteer"}'
```

In the field the public key travels as a QR code shown by the device and scanned
by the enrolling operator, or on a printed roster distributed during
preparation. **Doing this during an incident, from a key that arrived over the
mesh, defeats the control entirely.**

## 4. Rotation

**Group keys.** `GroupKey.rotate()` advances the epoch via HKDF from the same
root. Forward-only, so a device that missed the announcement catches up by
deriving forward, while an attacker holding epoch N cannot derive epoch N−1.
Hold the previous epoch for at least the longest message TTL (24 hours for P1)
so rotation does not strand messages already in the mesh.

**Device keys.** Rotation means generating a new identity and re-enrolling
everywhere it was enrolled. There is no online revocation to fall back on — see
threat model §6.4. Rotate on: suspected compromise, device transfer between
people, or decommissioning.

**Gateway key store passphrase.** Changing it re-encrypts the store; the
identity inside is unchanged, so peers still recognise the gateway.

## 5. Loss

| Lost | Consequence | Recovery |
|---|---|---|
| Handset signing key | Past messages unattributable; the device is a new node | Generate a new identity, re-announce |
| Handset database key | Local history unreadable | None. The message store is lost; queued messages are lost with it |
| Gateway key store passphrase | Gateway cannot start | Restore from backup, or start fresh and re-enrol at every peer |
| Group root secret | Group traffic unreadable | Redistribute a new root out of band |

The gateway key store is the one thing worth backing up, and the backup must be
protected as strongly as the original — it contains the identity that every peer
recognises.
