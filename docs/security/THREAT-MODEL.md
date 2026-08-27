# Threat model

**Scope:** REMP v1, the mobile application, the gateway service and the local
dashboard. **Method:** STRIDE per component, with an explicit statement of what
is *not* defended and why.

---

## 1. What this system is for, and what follows from that

A citizen with a smartphone must be able to call for help when internet,
cellular and Wi-Fi are gone. Everything below follows from three consequences of
that sentence:

1. **There is no online authority.** No certificate authority, no identity
   provider, no revocation service, no trusted time source. Any control that
   needs one is unavailable exactly when it is needed.
2. **Anyone can join.** A network that only helps people enrolled in advance is
   not an emergency network. Unverified strangers must be able to be heard.
3. **Availability outranks confidentiality.** A message nobody can read is
   worse than a message everybody can read, when the person who could act on it
   is a passing volunteer rather than the intended recipient.

**The primary security goal is therefore authenticity and integrity, not
secrecy.** A forged P1 that sends a rescue team to an empty building costs
lives; an intercepted P1 usually does not.

---

## 2. Assets

| Asset | Why an attacker wants it |
|---|---|
| A citizen's private signing key | Impersonate them; issue reports in their name |
| A support post's or gateway's private key | Impersonate authority; issue false status and bulletins |
| Group keys | Read operational traffic containing names and medical details |
| The message store on a handset or gateway | A list of who is where, injured how |
| The mesh itself | Deny it to everyone: flood, jam, exhaust batteries |
| Operator API token | Acknowledge, forward and close incidents falsely |

## 3. Trust boundaries

```
citizen handset ──BLE──▶ other handsets ──BLE──▶ AirLink bridge
                                                       │
                                                     LoRa
                                                       ▼
                                             gateway ──▶ dashboard ──▶ operator
                                                       │
                                                  [future] DARES / IP
```

Every arrow crosses an untrusted medium. **No bearer is ever trusted**; the
`trust_level` a transport reports influences routing choices, never whether a
signature is checked.

---

## 4. Threats

### T-01 — Forged emergency report (Spoofing, Tampering)
*An attacker sends a P1 medical report from a location where nothing is happening.*

**Controls.** Ed25519 signature over content, source, priority, category,
position, timestamp and sequence (C-01). The gateway records and the dashboard
displays, per message, whether it was verified and whether the key was enrolled.

**Residual risk, stated plainly.** An unenrolled citizen's first report cannot
be verified — nobody holds their key yet. That is not a defect: refusing it
would mean an unenrolled citizen cannot call for help. Such reports arrive
labelled **unverified**, and the operational rule is that an unverified P1 is
worth investigating and worth corroborating, not worth acting on as if it were
signed by a known post.

### T-02 — Replaying yesterday's emergency (Spoofing)
*An attacker captures a genuine signed P1 and re-injects it hours later.*

**Controls.** Per-source sliding-window replay guard on the `sequence` field
(C-03), IPsec-style with a 64-wide window so mesh reordering does not cause
false rejections. Deduplication on `message_id` catches the benign case.

**Residual risk.** A node that has never heard from that source accepts it — as
far as that node is concerned this is a first delivery, and the signature still
proves the content is authentic. What is prevented is the damaging case:
re-injecting into a network that has moved on.

### T-03 — Escalating someone else's message
*Take a signed P4 and change it to a P1 to consume rescue capacity.*

**Controls.** Priority and category are inside the signed image. Any change
invalidates the signature. Directly tested.

### T-04 — Node id collision / identity takeover (Spoofing, Elevation)
*Grind a key whose SHA-256 prefix matches a support post's node id (~2²⁴ work,
seconds on a laptop), then get an IDENTITY frame in first.*

**Controls.**
* Verification uses the full 32-byte key held for that id, so a collision alone
  forges nothing.
* Trust-on-first-use **never replaces** a key already held; the attempt is
  counted and logged.
* **Privilege is granted only to enrolled keys** — verified out of band by QR
  code, NFC or a printed roster handed over before the incident.
  `POST /identities/enroll` is the only path, and it needs the operator token.

**Residual risk.** A node that first hears the *attacker's* IDENTITY frame will
treat the attacker as that id until re-enrolled. This is why support posts,
gateways, DARES operators and crisis terminals must be enrolled during
preparation, not discovered during an incident. **This is an operational
requirement, and it is in the deployment guide as a mandatory step.**

### T-05 — Malicious relay (Tampering, Denial of service)
*A node in the middle drops, delays or alters what it carries.*

**Controls.** Alteration is prevented by the signature. Dropping is not
preventable and is not treated as an attack: it is indistinguishable from a flat
battery. The answers are structural — flooding rather than routing, parallel
transports for P1, and carry-forward re-offering — so no single node is on the
only path.

**Accepted:** a relay can lower a frame's ttl. It could equally drop the frame,
so protecting ttl buys nothing (see protocol P-013).

### T-06 — Battery exhaustion (Denial of service)
*Flood the mesh so every handset transmits until flat.*

**Controls.** Per-priority energy budgets — P4 may not wake an expensive radio,
P1 may. Bounded carry-forward (three offers). Bounded deduplication and
reassembly caches. Bounded transport inboxes with oldest-drop.

**Residual risk.** A determined local attacker with mains power *can* drain
nearby handsets. This is inherent to an open radio medium; the mitigation is
that priority ordering means the last airtime a dying phone spends goes to P1
traffic.

### T-07 — Eavesdropping (Information disclosure)
*Anyone in radio range hears everything.*

**Controls.** Optional group encryption (C-05) for traffic with personal data.
Privacy-by-design in what is *sent*: case id, location, type, priority, status
rather than names.

**Not defended, and this is a deliberate choice.** Frame headers are always
plaintext: who is talking to whom, when, at what priority, from where. Hiding
that would need per-hop re-encryption, which means every relay must hold a key,
which means an unenrolled volunteer's phone cannot relay. **Metadata privacy was
traded for the ability of any passing handset to carry a stranger's call for
help.** Anyone deploying this must understand that a network observer learns the
shape of an incident even without reading a single payload.

### T-08 — Stolen handset or gateway (Information disclosure)
*Physical capture of a device holding an incident's message history.*

**Controls.** Signing seed in Keychain / Android Keystore, hardware-backed where
available, never synced to a backup or another device. Handset database under
SQLCipher; gateway payloads and notes sealed per row with ChaCha20-Poly1305,
bound to the row id so ciphertexts cannot be swapped. Configurable retention,
default 30 days, applied automatically.

**Residual risk, stated plainly.** Column-level sealing on the gateway does not
hide metadata: a stolen `remp.sqlite3` yields who talked to whom, when, at what
priority and from where. A deployment that needs that hidden must put the data
directory on an encrypted volume. This is in the deployment guide, and it is
called out here because a system claiming "encrypted at rest" while leaking a
social graph would be worse than one that is honest about the boundary.

### T-09 — Rogue operator (Elevation of privilege)
*Someone with the API token acknowledges and closes real incidents.*

**Controls.** RBAC with four roles and a per-permission table; an audit log of
every operator action with actor, role, subject and outcome; a gateway operator
cannot close an incident (that is a crisis-organisation decision) and a
crisis terminal cannot manage transports.

**Residual risk.** A shared per-role token cannot distinguish two people holding
the same role. Per-person tokens are the obvious upgrade and are deliberately
out of scope for a proof of concept, because doing them properly means key
distribution, which means the online authority §1 says we do not have.

### T-10 — Malicious input to a decoder (Tampering, DoS)
*Malformed frames crafted to crash or exhaust a handset.*

**Controls.** Length fields never trusted; declared payload length must match
the frame exactly; frame and reassembly caps; both codecs fuzzed against random
bytes with only a decode error permitted; a raising message handler cannot stop
the radio; a provider that raises repeatedly is quarantined by the registry.

### T-11 — Group key compromise (Information disclosure)
*A device holding a group key is captured.*

**Controls.** HKDF-derived per-epoch keys from a root secret. Rotation is a
forward step, so a device that missed the announcement catches up while an
attacker holding epoch N cannot derive epoch N−1. Old epochs are held briefly so
rotation does not strand messages already in flight.

**Residual risk.** Compromise of the *root* secret compromises all future
epochs. Root rotation requires redistribution out of band.

### T-12 — Dashboard on an open field network (Elevation)
*Someone joins the site LAN and reaches the gateway API.*

**Controls.** Write endpoints require a bearer token and return **503** when no
token is configured, rather than running unauthenticated — an open write API on
a field network is worse than a disabled one. Reads are open by default so the
dashboard works with no setup, and are still permission-checked per role.

**Residual risk.** Read access on the LAN exposes incident data. Deployments
that care must put the gateway on its own segment; the deployment guide says so.

---

## 5. Controls

| ID | Control | Where |
|---|---|---|
| C-01 | Ed25519 signature over the immutable frame image | `remp_crypto.identity`, `remp/src/identity.dart` |
| C-02 | Node id derived from the public key, never chosen | `remp.ids.derive_node_id` |
| C-03 | Sliding-window replay protection on `sequence` | `remp_crypto.replay.ReplayGuard` |
| C-04 | Bounded, time-windowed deduplication | `remp_crypto.replay.DeduplicationCache` |
| C-05 | ChaCha20-Poly1305 group encryption with header binding | `remp_crypto.groups` |
| C-06 | HKDF per-epoch key rotation | `remp_crypto.groups.GroupKey.rotate` |
| C-07 | Hardware-backed key storage | `IdentityService`, `FileKeyStore` |
| C-08 | Encryption at rest | SQLCipher on device; sealed columns on gateway |
| C-09 | Out-of-band enrolment separated from TOFU | `KeyDirectory.enroll` vs `.learn` |
| C-10 | RBAC with a per-permission table | `gateway.rbac` |
| C-11 | Append-only audit log | `audit_events` table |
| C-12 | Configurable retention, terminal messages only | `Database.apply_retention` |
| C-13 | Bounded queues and caches everywhere | transport, reassembly, event bus |
| C-14 | Transport quarantine after repeated hard failures | `TransportRegistry` |
| C-15 | Fuzzed, total decoders | property tests in both suites |

---

## 6. Explicitly not defended

Stating these is the point of the section. A reader who deploys this must know
what it does not do.

1. **RF jamming.** Nothing in software answers a transmitter sitting on the
   band. The mitigation is bearer diversity.
2. **Traffic analysis.** See T-07.
3. **A compromised endpoint.** A phone with malware on it is that phone's
   attacker's phone.
4. **Global identity revocation.** There is no online authority to revoke
   through. A compromised key is handled by re-enrolling the device out of band
   at each post that holds it — which does not scale, and is honest about a
   problem that offline systems have not solved.
5. **Byzantine consensus.** Nodes do not vote on truth. Two conflicting signed
   reports are both shown to the operator, who decides.
6. **Rate limiting by identity.** Anyone can generate identities for free. The
   defence is priority and energy budgets, not per-identity quotas.
