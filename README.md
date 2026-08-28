# REMP — Resilient Emergency Communication Platform

A proof of concept for emergency communication when internet, cellular and Wi-Fi
are gone. A citizen with nothing but a smartphone can report an emergency, have
it carried across a Bluetooth mesh of nearby handsets, bridged onto a MeshCore
LoRa network, delivered to a noodsteunpunt, and get an acknowledgement back.

**Offline first, network optional.** Internet is never a dependency of any core
function. The Android manifest does not even request the `INTERNET` permission.

```
BURGERS ──Bluetooth mesh──▶ LOKAAL NETWERK ──bridge──▶ MESHCORE / LoRa
                                                             │
                                                     store-and-forward
                                                             ▼
                                            NOODSTEUNPUNT / GATEWAY
                                                             │
                                                             ▼
                                                    CRISISORGANISATIE
```

---

## Try it in one command

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python tools/demo_scenario.py
```

This runs requirement 27 end to end over the real protocol code: a signed
147-byte P1 medical report goes from a handset, over the phone mesh, through an
AirLink bridge onto MeshCore as a `GRP_DATA` datagram, over LoRa to the gateway,
into the database and onto the dashboard — and the operator's acknowledgement
comes back to the citizen as **MELDING ONTVANGEN**.

---

## Status: what is real, what is not

Being precise about this is the point.

| Component | Status |
|---|---|
| **REMP protocol** | Implemented twice — Python and Dart — and verified byte-identical against shared golden vectors |
| **MeshCore Companion Protocol** | Implemented from the published specification, then cross-checked against the firmware source — all 43 constants agree ([tool](tools/verify_meshcore_constants.py)). Every documented example is asserted by a test |
| **Routing, store-and-forward, ACKs** | Implemented and tested, including partition healing |
| **Cryptography** | Ed25519 identities, group keys with HKDF rotation, sliding-window replay protection |
| **Gateway, API, dashboard** | Implemented; the dashboard makes no external requests at all, asserted by a test |
| **Mobile app** | Flutter, built on a fully tested pure-Dart protocol package. Native BLE peripheral modules for both platforms |
| **Simulator** | The brief's reference scale: 100 phones, 20 AirLink nodes, 5 posts, 3 gateways, 10 repeaters, 1 DARES gateway. Its figures assume a working phone-to-phone mesh — an upper bound, not a coverage prediction ([why](docs/testing/TESTPLAN.md#what-these-figures-assume--read-this-before-quoting-them)) |
| **AirLink** | **NOT YET PUBLICLY IMPLEMENTABLE.** No SDK, BLE profile or packet format is published for third parties. Abstracted behind a five-method backend, simulated for development, and reported as unavailable *with the reason* everywhere it appears |
| **Real hardware** | **Not tested.** The MeshCore adapter is validated against the specification, not against firmware. Handset-to-handset BLE does not work between a backgrounded iOS device and an Android one — an OS limitation, and the largest unknown here. Phase 5 |
| **DARES, satellite, Winlink** | Planned. Registered as unavailable with reasons, so they are visible rather than absent |

---

## Repository

```
apps/
  mobile/            Flutter app, the pure-Dart remp package, native BLE modules
  gateway/           FastAPI service, SQLite, Docker image
  dashboard/         Local dashboard — no build step, no external requests
packages/
  remp-protocol/     REMP v1 codec
  crypto/            Identity, group keys, replay protection, key storage
  transport-core/    TransportProvider, fragmentation, registry
  routing-engine/    Scoring, store-and-forward outbox, receive pipeline
  meshcore-adapter/  Companion Protocol codec, BLE/serial/TCP links, transport
  airlink-adapter/   Abstraction, capability matrix, behavioural simulator
simulator/           Network simulator with the brief's impairments
tools/               Vector generation, demonstration scenario
docs/                Architecture, protocol, security, operations, testing
```

---

## Documentation

| | |
|---|---|
| [Phase 0 research and decisions](docs/research/PHASE0-DECISIONS.md) | What was verified, what does not exist, and every decision that followed |
| [Architecture](docs/architecture/ARCHITECTURE.md) | C4 diagrams, data model, message flows, lifecycle |
| [AirLink readiness](docs/architecture/AIRLINK-READINESS.md) | What to do the day a public interface appears |
| [REMP v1 specification](docs/protocol/REMP-v1.md) | The normative wire format |
| [Protocol decision log](docs/protocol/DECISIONS.md) | Every format decision, its reason and its cost |
| [Threat model](docs/security/THREAT-MODEL.md) | Twelve threats, the controls, and what is *not* defended |
| [Key management](docs/security/KEY-MANAGEMENT.md) | Platform key storage, enrolment, rotation, loss |
| [API specification](docs/api/API.md) | REST, WebSocket, RBAC matrix |
| [Test plan](docs/testing/TESTPLAN.md) | Coverage, property tests, simulation results, what is untested |
| [Demonstration](docs/testing/DEMO.md) | The eleven-step scenario |
| [Installation](docs/operations/INSTALL.md) | Gateway, mobile app, offline maps, development |
| [Radio bring-up](docs/operations/BRINGUP.md) | The first hour with a real MeshCore radio, stage by stage |
| [Deployment](docs/operations/DEPLOYMENT.md) | Preparation that cannot be done during an incident |

---

## Development

```bash
.venv/bin/pytest -q                                   # 338 Python tests
cd apps/mobile/packages/remp && dart test             # 62 Dart tests
python -m remp_simulator --scenario reference         # the reference network
python -m remp_simulator --all-stress                 # every failure mode
```

After any protocol change:

```bash
python tools/generate_vectors.py
```

Expect **both** test suites to fail until **both** codecs agree. That is exactly
what the vectors are for, and CI fails on a stale vectors file.

---

## Design decisions worth knowing before reading the code

**The whole format is sized by one number.** MeshCore's
`MAX_CHANNEL_DATA_LENGTH` is 163 bytes. A signed P1 with a GPS fix has to fit in
one datagram, or every emergency call fragments and delivery probability drops
with the square of the loss rate. Every field size follows from that; a test
asserts it.

**Signatures cover content, not routing.** `hop_count` and `ttl` change at every
relay, so they are excluded from the signed image. Otherwise a signature would
verify only at hop 0 — which defeats an end-to-end signature in a
store-and-forward mesh.

**A node id is a routing identifier, never an authorisation credential.** Six
bytes is 48 bits and a collision costs about 2²⁴ hashes. Verification always
uses the full public key, and privilege is granted only to out-of-band enrolled
keys.

**Authenticity outranks confidentiality.** Frames are signed by default and
encrypted only for a configured group. A broadcast only its recipient can read
is worthless when that recipient's radio is dead and a passing volunteer could
have relayed it. The cost — public metadata — is stated in the threat model
rather than glossed over.

**A transport that cannot work is registered anyway.** AirLink, DARES and
satellite all appear on the dashboard as unavailable *with a reason*. A
transport that silently vanishes from the list is how an operator comes to
believe a route exists.

**A dead clock never silences a call for help.** A handset whose RTC is dead
reports 1970, which the wire format cannot encode. The timestamp is clamped
instead of the send being refused, which is safe because nothing load-bearing
depends on a sender's clock.

---

## What was found by testing rather than by inspection

Recorded because it is the honest measure of what the tests are worth:

* The signed image originally covered `ttl`, so signatures could only ever
  verify at the first hop.
* An in-flight MeshCore command silently swallowed concurrent pushes, losing a
  fragment of any frame larger than one datagram.
* `asyncio.wait_for` around an already-resolved future absorbed outer
  cancellations, making the companion drain loop uncancellable.
* `KeyDirectory` defines `__len__`, so `directory or KeyDirectory()` silently
  replaced an injected empty directory and every enrolled key became invisible.
* Postponed annotations made FastAPI degrade `Annotated[..., Depends(closure)]`
  into a query parameter, turning "missing bearer token" into a 422.
* A payload whose first byte collided with the fragment magic was
  unrecoverable — found by a property test.
* The replay window let a frame through at exactly one window's distance —
  found by a property test.
* Addressed frames were rejected from broadcast-only bearers, so no
  acknowledgement could ever reach a citizen — found by running the
  demonstration scenario.

---

## Licence

Apache-2.0. The patent grant matters for public-sector adoption.

MeshCore, whose Companion Protocol this implements, is MIT licensed. MeshOS and
AirLink are proprietary and are not used, linked or reverse engineered.
