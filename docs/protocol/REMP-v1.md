# REMP v1 — Resilient Emergency Messaging Protocol

**Version:** 1 · **Status:** stable for this proof of concept · **Licence:** Apache-2.0

A compact, signed, transport-agnostic message format for emergency
communication when internet, cellular and Wi-Fi are unavailable.

Two independent implementations exist and are held byte-identical by the golden
vectors in `vectors/remp-v1-vectors.json`:

| Implementation | Location | Tests |
|---|---|---|
| Python | `packages/remp-protocol/` | `pytest` |
| Dart | `apps/mobile/packages/remp/` | `dart test` |

---

## 1. Design constraints

REMP is shaped almost entirely by one number. MeshCore's `MAX_CHANNEL_DATA_LENGTH`
is **163 bytes**, and a REMP frame that exceeds it must be fragmented, which
multiplies the probability of losing the whole message. So a signed P1 report
with a position fix has to fit in one datagram, and every field size below
follows from that.

```
 32  fixed header
+ 9  location block
+ 2  payload length
+64  Ed25519 signature
+ 2  CRC-16
───
109 bytes of overhead, leaving 54 for the description
```

The demonstration frame — signed, located, "Beknelling onder puin, twee
personen" — is **147 bytes**. A test asserts the limit.

---

## 2. Frame format

All multi-byte integers are little-endian. All strings are UTF-8.

```
offset size field
────── ──── ──────────────────────────────────────────────────────────
0      1    version (high nibble) | message_type (low nibble)
1      1    flags
2      8    message_id
10     6    source_id
16     6    destination_id            all zero = broadcast
22     4    timestamp                 seconds since 2020-01-01T00:00:00Z
26     1    priority (bits 7-6) | category (bits 5-2) | reserved (1-0)
27     1    hop_count (bits 7-4) | ttl (bits 3-0)
28     4    sequence
────── ──── fixed header ends at offset 32 ────────────────────────────
32     9    location block            only when Flags.HAS_LOCATION
              +0 4  latitude   int32, degrees × 1e5
              +4 4  longitude  int32, degrees × 1e5
              +8 1  accuracy code
…      2    payload_length            uint16
…      n    payload
…     64    signature                 only when Flags.SIGNED
…      2    crc16 over everything before it
```

### 2.1 Field notes

**`version`** — 1. A decoder rejects a version it does not know rather than
guessing: a mis-parsed emergency call is worse than a dropped one.

**`message_id`** — `SHA-256(source_id ‖ uint32le(sequence) ‖ uint32le(epoch_offset))[:8]`.
Deterministic, so a node retrying the same message after a reboot produces the
same id and downstream deduplication still works, yet unique across sources.

**`source_id` / `destination_id`** — `SHA-256(ed25519_public_key)[:6]`, matching
MeshCore's contact public-key prefix length. **48 bits: a routing identifier,
never an authorisation credential.** See §5.3.

**`timestamp`** — seconds since the REMP epoch (Unix 1577836800). Four bytes
with ~50 years of headroom. A value outside the representable window is clamped
rather than rejected; see §4.

**`priority`** — 2 bits, lower is more urgent:

| Value | Name | Meaning |
|---|---|---|
| 0 | P1 | Life-threatening |
| 1 | P2 | Urgent |
| 2 | P3 | Operationally important |
| 3 | P4 | Informational |

**`category`** — 4 bits:

| 0 | MEDICAL | 1 | FIRE | 2 | SECURITY | 3 | ENERGY |
|---|---|---|---|---|---|---|---|
| 4 | WATER | 5 | FOOD | 6 | SHELTER | 7 | INFRASTRUCTURE |
| 8 | COMMUNICATION | 9 | TRANSPORT | 10 | OTHER | | |

**`hop_count` / `ttl`** — 4 bits each. A relay increments one and decrements the
other. Both are excluded from the signed image; see §5.2.

**`sequence`** — per-source monotonic counter, the basis of replay protection.
On restore a device jumps its counter forward by a gap, because reusing a number
makes its own traffic look like a replay to every peer that already saw it.

**Location** — degrees × 1e5 is ~1.1 m of resolution, finer than a civilian GPS
fix and two bytes cheaper per coordinate than 1e-7. Accuracy is
`metres = 2^((code − 16) / 8)`, code 255 meaning unknown: 0.25 m to ~900 km in
one byte with under 4.5% relative error.

### 2.2 Message types (low nibble of byte 0)

| Value | Name | Payload |
|---|---|---|
| 0x0 | EMERGENCY | `EmergencyPayload` |
| 0x1 | TEXT | UTF-8 text |
| 0x2 | ACK | `AckPayload` |
| 0x3 | STATUS | `StatusPayload` |
| 0x4 | BULLETIN | UTF-8 text |
| 0x5 | PRESENCE | `PresencePayload` |
| 0x6 | IDENTITY | `IdentityPayload` |
| 0x7 | SYNC_REQUEST | `SyncRequestPayload` |

### 2.3 Flags (byte 1)

| Bit | Name | Meaning |
|---|---|---|
| 0 | SIGNED | A 64-byte Ed25519 signature is present |
| 1 | HAS_LOCATION | A 9-byte location block is present |
| 2 | REQUEST_ACK | The sender wants an acknowledgement |
| 3 | ENCRYPTED | The payload is ciphertext under a group key |
| 4 | RELAY_OK | Intermediate nodes may relay this frame |
| 5 | RELAYED | Set by the first forwarder |
| 6 | FRAGMENTED | Informational; the transport layer reassembles |
| 7 | — | Reserved. Encoders leave clear, decoders ignore |

Bits 0 and 1 are **derived, not trusted**: both implementations recompute them
from the presence of the signature and location, so a frame cannot lie about
its own body.

---

## 3. Payload formats

### EMERGENCY
```
0  1  people_affected   0 = not stated, 255 = many/unknown
1  1  has_case_id       0 or 1
2  8  case_id           present only when has_case_id
…  n  description       UTF-8, to end of payload
```
`case_id` is empty for a citizen's first report. A support post fills it in when
merging the report into a case and echoes it back, so the handset can follow the
case without learning who else is on it.

### ACK
```
0  1  kind              0 RECEIVED, 1 DELIVERED, 2 ACKNOWLEDGED, 3 REJECTED
1  8  reference_id      the message_id being acknowledged
…  n  note              UTF-8
```

### STATUS
```
0  8  case_id
8  1  status code       RECEIVED, TRIAGED, DISPATCHED, IN_PROGRESS,
                        RESOLVED, CLOSED, REJECTED, MERGED
9  1  priority          0xFF = unchanged
10 1  category          0xFF = unchanged
…  n  note              UTF-8
```

### PRESENCE
```
0  1  battery_percent   255 = unknown or mains powered
1  2  capabilities      bitmap, see below
3  1  role
…  n  display_name      UTF-8
```
Capabilities: `1 RELAY`, `2 MESHCORE_BRIDGE`, `4 IP_UPLINK`, `8 GATEWAY`,
`16 SUPPORT_POST`, `32 DARES`, `64 SATELLITE`, `128 POWERED`.

### IDENTITY
```
0  32 public_key        Ed25519
32 1  role
…  n  display_name      UTF-8
```

### SYNC_REQUEST
```
0  4  since             REMP-epoch seconds
4  1  count             number of known ids, max 15
5  n  known_ids         8 bytes each
```

---

## 4. Robustness rules

These are normative, and each exists because of a specific failure:

1. **Reject an unknown version.** Do not guess.
2. **Verify the CRC before parsing anything else.**
3. **Never trust a declared length.** The payload length must match the frame
   exactly; a frame whose header implies a different size is malformed.
4. **Any byte string must decode or raise, never crash.** Both implementations
   are fuzzed against random input.
5. **Clamp an unrepresentable timestamp rather than refusing to send.** A
   handset with a dead RTC must still be able to call for help. Safe because
   deduplication keys on the message id, replay protection on the sequence
   counter, and expiry on each node's own clock.
6. **Recompute derived flags.** Never trust SIGNED or HAS_LOCATION from the wire.

---

## 5. Security properties

### 5.1 What a signature proves
That the holder of the private key behind `source_id` produced this exact
content, priority, category, position, timestamp and sequence number.

### 5.2 What it deliberately does not cover
`hop_count`, `ttl` and the RELAYED flag. They change at every relay; covering
them would mean a signature verifies only at the first hop. A hostile relay can
therefore lower a frame's ttl — but it can also just drop the frame, so ttl
integrity buys nothing.

### 5.3 The 48-bit node id
Finding a key colliding with a chosen node id costs ~2²⁴ hashes. Therefore:
verification always uses the full 32-byte key held for that id; TOFU never
replaces a key already held; and privilege is granted only to out-of-band
enrolled keys. See `docs/security/THREAT-MODEL.md`, T-04.

### 5.4 Encryption
Optional, per group. ChaCha20-Poly1305 over the payload with the immutable
header bound in as associated data, so a ciphertext cannot be lifted into a
different frame. Layout: `key_id(4) ‖ nonce_suffix(8) ‖ ciphertext+tag`.
**Order: encrypt, then sign.**

---

## 6. Transport binding: MeshCore

REMP frames ride MeshCore `PAYLOAD_TYPE_GRP_DATA` datagrams.

| | |
|---|---|
| Send | `CMD_SEND_CHANNEL_DATA` (0x3E), `path_len = 0xFF` (flood) |
| Receive | `RESP_CODE_CHANNEL_DATA_RECV` (0x1B) |
| `data_type` | `0xFF10` — development range, **must be registered before deployment** |
| Maximum payload | 163 bytes |

Larger frames are fragmented by the transport layer:

```
0  1  0xF6      magic (a REMP frame's first byte is 0x1n, so no collision)
1  2  group_id  uint16, derived from the message id
3  1  index
4  1  total
5  n  fragment payload
```

Six bytes of overhead. A payload that itself begins with `0xF6` is wrapped as a
single 1-of-1 fragment so the codec is total rather than relying on the REMP
first-byte invariant.

---

## 7. Versioning

The version nibble changes only for a breaking change. Additive changes use the
reserved flag bit and unallocated message types, which existing decoders reject
cleanly rather than mis-parsing.

After any change to this document: run `python tools/generate_vectors.py`,
expect **both** test suites to fail until both codecs agree, and commit the
regenerated vectors. CI fails on a stale vectors file, because without that a
protocol change could land with the two implementations silently drifting apart.
