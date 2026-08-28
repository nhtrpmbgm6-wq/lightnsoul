# Phase 0 — Research and technical decisions

**Status:** complete · **Date of research:** 2026-08-27 · **Applies to:** REMP v1.0.0

This document records what was actually verified before any code was written,
what turned out not to exist, and every decision that followed. Where a claim
is about someone else's software, the source is named. Where something could
not be verified, it is marked as such rather than assumed.

---

## 1. What was checked, and what was found

### 1.1 MeshCore Companion Protocol — **available and fully documented**

Sources consulted:

| Source | What it gave us |
|---|---|
| `meshcore-dev/MeshCore`, `docs/companion_protocol.md` (document dated 2026-03-08, "Companion Firmware v1.12.0+") | BLE service and characteristic UUIDs, frame format, command codes, response codes, error codes, serial framing, channel key derivation |
| `meshcore-dev/MeshCore`, `docs/number_allocations.md` | The `data_type` registry for `PAYLOAD_TYPE_GRP_DATA` and the ranges third parties may use |
| `meshcore-dev/MeshCore`, `README.md` | Licensing: MIT |
| `meshcore-dev/meshcore.js`, `meshcore-dev/meshcore_py` | Reference implementations, used to cross-check the document |

Everything in `packages/meshcore-adapter/src/meshcore_adapter/protocol.py` is
transcribed from these. No command code, UUID or behaviour is guessed.

The facts that shaped the architecture:

* **The service is Nordic UART.** `6E400001-…` with RX `…0002` and TX `…0003`.
* **One BLE write or notification is exactly one protocol frame.** There is no
  additional framing over BLE; the link layer provides boundaries and integrity.
  Serial and Wi-Fi add a `>`/`<` delimiter and a little-endian length.
* **`CMD_SEND_CHANNEL_DATA` (0x3E) is the sanctioned path for a third-party
  application.** It carries an opaque payload under a 16-bit `data_type`
  identifying the owning application, delivered back as
  `RESP_CODE_CHANNEL_DATA_RECV` (0x1B).
* **`MAX_CHANNEL_DATA_LENGTH` is 163 bytes.** This is the single most
  consequential number in the whole platform. See D-002.
* **`path_len = 0xFF` means the opposite thing in each direction** — flood on
  send, "arrived by a direct route" on receive — and on receive the path bytes
  are not forwarded to the host at all. This is an easy and expensive mistake;
  it is called out in the codec's docstring and pinned by a test.
* **Commands are one-at-a-time.** The document is explicit that a client must
  wait for a response before sending the next command, with a timeout.

### 1.2 MeshOS AirLink — **NOT YET PUBLICLY IMPLEMENTABLE**

> **Name collision — read this first.** "AirLink" is a name several unrelated
> projects use. Everywhere in this repository it means **MeshOS AirLink**, the
> phone-mesh feature of the official MeshCore companion application. It does
> *not* mean `harshpal-coder/Airlink-App`, an unrelated MIT-licensed Flutter
> messenger built on Google Nearby Connections, which is assessed separately in
> §1.6. The two share nothing but a name.

AirLink is a feature of MeshOS, the official MeshCore companion application. It
lets nearby phones exchange messages over Bluetooth with no internet, cellular
or Wi-Fi, and AirLink Bridging (announced with MeshCore v1.16) relays that local
Bluetooth mesh both ways to a LoRa MeshCore network through a supported
companion device.

What is public: that the feature exists and what it does, from the MeshCore
project's own release notes and site.

What is **not** public, and therefore not implemented against:

| Needed to implement AirLink | Published? |
|---|---|
| An SDK or library for third-party apps | No |
| The BLE service and characteristic UUIDs used between phones | No |
| The on-air packet format, addressing and mesh routing rules | No |
| The AirLink Bridge control interface | No |
| MeshOS source (it ships as a binary APK) | No |

Attempts to verify further were limited by network policy in the build
environment: `meshcore.co.uk` and `docs.meshcore.io` are blocked by the egress
proxy, so the AirLink release notes were read through search result summaries
rather than fetched directly. The GitHub-hosted material — the protocol
document, the allocations table, the reference libraries — was fetched in full.
**Before a field deployment this assessment should be re-checked directly
against those two sites**, because a published AirLink interface is exactly the
kind of thing that appears without much announcement.

### 1.3 iOS Bluetooth constraints — verified against Apple's platform behaviour

* A backgrounded app may advertise, but its service UUIDs move from the
  advertisement packet into the **overflow area**, visible only to another iOS
  device explicitly scanning for that UUID. An Android central will not find a
  backgrounded iOS peripheral. Two backgrounded iOS devices still find each
  other.
* Background advertising runs at a lower duty cycle; discovery latency of tens
  of seconds is normal and must not be treated as a failure.
* `bluetooth-central` and `bluetooth-peripheral` background modes are both
  required, with a truthful `NSBluetoothAlwaysUsageDescription`.
* **State restoration** (`CBPeripheralManagerOptionRestoreIdentifierKey`) is
  what lets iOS relaunch a terminated app into the background when a peer
  connects. Without it, a phone in a pocket stops relaying the moment iOS
  reclaims the app — the failure mode hardest to notice in the field.

### 1.4 Android Bluetooth constraints

* API 31+ needs `BLUETOOTH_ADVERTISE`, `BLUETOOTH_SCAN` and `BLUETOOTH_CONNECT`
  at runtime. `BLUETOOTH_SCAN` can be declared `neverForLocation`, which avoids
  asking a citizen for location permission in order to send an emergency
  message. This project does exactly that.
* Without a foreground service, Doze and app standby stop the advertiser within
  minutes.
* Several OEMs kill background services aggressively and some devices cap
  concurrent GATT connections at 4–7. The transport treats a dropped link as
  normal.

### 1.5 Licensing

| Component | Licence | Consequence |
|---|---|---|
| MeshCore firmware and libraries | MIT | Free to use, modify and redistribute, including commercially |
| The MeshCore Companion Protocol document | Part of the MIT-licensed repository | Free to implement |
| MeshOS / AirLink | Proprietary binary | Cannot be linked, reverse engineered or depended upon |
| This platform | Apache-2.0 | Patent grant matters for public-sector adoption |

### 1.6 Prior art examined — `harshpal-coder/Airlink-App`

**Assessed 2026-08-28.** MIT licensed. An unrelated project that shares the
AirLink name (see the note in §1.2).

What it is: a Flutter peer-to-peer mesh messenger using **Google Nearby
Connections** for transport and the **Signal Protocol** for end-to-end
encryption. It is substantial work, not a toy — `messaging_service.dart` is
2471 lines and `discovery_service.dart` 949, with a real store-and-forward
relay buffer, a deduplication queue, hop counting, opportunistic buffering with
a 30-minute TTL, and Dijkstra next-hop selection weighted by RSSI, battery and
backbone status.

**What could not be checked from here:** the project's site
(`myairlink.vercel.app`) is blocked by this environment's egress proxy, and the
repository has **no releases**, so there is no APK to inspect. The assessment
below rests on the source, the manifest and `pubspec.yaml`.

#### The finding that decides it

There is **no `ios/` directory** in the repository — `ios/Podfile`,
`ios/Runner/Info.plist` and `ios/Runner.xcodeproj/project.pbxproj` all return
404. And `nearby_connections` is published on pub.dev as *"An **ANDROID**
flutter plugin"* with no iOS platform badge. The project's own README lists
"Android device(s)" under prerequisites.

This is not a cross-platform app awaiting an iOS build. Its transport does not
exist on iOS.

#### Where it is better than this platform

| | |
|---|---|
| Transport | Nearby Connections negotiates BLE, Wi-Fi Direct and hotspot by itself and carries voice and files. Our `LocalBluetoothTransport` is hand-written GATT with a native module per platform to maintain |
| Path selection | Dijkstra over the node graph with a weighted cost model. We flood, and score at *transport* level rather than over a path |
| Reputation | Peer scoring against spam and unreliable nodes. We have none — a genuine gap against threat T-05, where our answers are only structural |
| Feature depth | Voice calls, images, files, QR linking, a network map |

#### Where it does not serve this brief

| | Evidence |
|---|---|
| Android only | No `ios/`; `nearby_connections` has no iOS support |
| Needs Google Play Services | Nearby Connections runs on it. A resilience platform resting on an unauditable Google runtime, absent on de-Googled devices |
| No long-range backhaul | Nothing for LoRa, MeshCore, a gateway or a support post. It is a peer messenger; the chain burger → steunpunt → crisisorganisatie is absent, and that is most of this brief |
| No priority model | Its README describes SOS flooding — one bit, not P1–P4 with per-class energy, retry and TTL budgets |
| No incident model, RBAC, audit log, dashboard or export | Not present |
| Private keys in a plaintext database | `signal_prekeys`, `signal_signed_prekeys`, `signal_sessions` and `signal_identities` live in plain `sqflite`. No SQLCipher, and `flutter_secure_storage` is absent from `pubspec.yaml` — so no Keychain and no Android Keystore |
| Requests `INTERNET`, `ACCESS_BACKGROUND_LOCATION`, `SYSTEM_ALERT_WINDOW` | Our Android manifest deliberately requests no internet access at all |
| No transport abstraction | Adding LoRa or DARES means re-architecting; here it is one `TransportProvider` |
| No tests, no CI | Only the generated `test/widget_test.dart`; no workflows |

#### What the shipped build adds — APK examined 2026-08-28

A release build was supplied for inspection
(`app-arm64-v8a-release.apk`, 30.8 MB,
sha256 `28fd3c83abded50aabcbf0e6e0fcbb6cc6c9eaa2f3e7803c3e5f1c85db8be5a9`).
It is the same project — `com.harshpal.airlink`, version 1.0.0, a Flutter AOT
build bundling Google Play Services Nearby 19.2.0. Three things are only
visible from a build:

**It is signed with the Android debug key.**

```
subject   = CN = Android Debug, O = Android, C = US
notBefore = Dec  2 15:48:02 2025 GMT
```

Despite `release` in the filename, this is `flutter build apk --release` with no
signing config, falling back to the debug keystore. The Play Store rejects such
builds; more importantly the debug keystore is a well-known shared key, so the
APK carries no meaningful authenticity — anyone can sign a modified build that
installs over it as an update.

**Only `arm64-v8a`.** One ABI directory in the archive. It will not install on
armeabi-v7a devices — the older, cheaper Android phones, which for an emergency
application is the wrong part of the market to exclude.

**The plaintext key storage is confirmed in the compiled binary**, not merely
inferred from `pubspec.yaml`. Scanning `lib/arm64-v8a/libapp.so`:

| symbol | hits |
|---|---|
| `libsignal` | 45 |
| `signal_prekeys`, `signal_identities` | 2, 2 |
| `sqlcipher` / `SQLCipher` / `PRAGMA key` | **0** |
| `flutter_secure_storage` | **0** |
| `EncryptedSharedPreferences` | **0** |

The bundled native library is `libsqlite3.so` — plain SQLite. The Signal private
key material really does ship in an unencrypted database with no platform
keystore.

The mesh logic is genuinely present in the shipped binary too — `Dijkstra`,
`reputation`, `relayBuffer`, `hopCount` and `P2P_CLUSTER` all appear. The
34 requested permissions include `INTERNET`, `ACCESS_BACKGROUND_LOCATION`,
`SYSTEM_ALERT_WINDOW` and `REQUEST_IGNORE_BATTERY_OPTIMIZATIONS`.

#### Conclusion

Not an alternative to this platform: it does not solve the problem this one
solves, and it does not run on iOS. But its transport choice is a real option
for one layer of ours, and that is recorded as D-013.

### 1.7 Cross-checked against the firmware source — 2026-08-28

The MeshCore adapter was originally written from `docs/companion_protocol.md`.
The repository has since been added as a working source and the adapter
verified against the firmware itself.

#### The document's own "Last Updated" line is not maintained

`companion_protocol.md` states:

> **Last Updated**: 2026-03-08

The file was in fact last changed on **2026-07-27** ("Clarify hashtag privacy
and group sender identity"), with further changes in June, May and April. The
document also warns of itself that it is "still in development. Some
information may be inaccurate."

We happened to fetch the current version, so nothing was missed. But anyone
relying on that header would have believed they had a current document while
being four months behind, and would not have known. **Treat the firmware as the
authority and the document as a derivative.**

#### What the cross-check found

`tools/verify_meshcore_constants.py` parses the `#define` constants out of
`examples/companion_radio/MyMesh.cpp` and compares them with our enums:

```
python tools/verify_meshcore_constants.py /path/to/meshcore-checkout
```

**All 43 mapped constants agree with the firmware** — eight commands, six error
codes, and every response and push code. Including the ones this platform
depends on most: `CMD_SEND_CHANNEL_DATA 62` (0x3E),
`RESP_CODE_CHANNEL_DATA_RECV 27` (0x1B) and
`MAX_CHANNEL_DATA_LENGTH (MAX_FRAME_SIZE - 9)`.

It also found a real defect. The firmware defines **fourteen** `PUSH_CODE_*`
values; our decoder recognised **four**. The other ten — path updates, new
adverts, telemetry, trace data, login results, contact deletions — would have
arrived on real hardware, raised, and been counted as *unparsable frames*,
making a perfectly healthy radio look as though it were corrupting data. All
fourteen are now recognised, with a test asserting that every code in
0x80–0x90 parses and that a genuinely unknown code is still reported.

#### What this does and does not buy

It moves the adapter from *validated against the document* to *validated against
the implementation*, which partly closes open question 2 below without hardware.

It does **not** replace a hardware test. Reading firmware tells you what the
code intends; it does not tell you what a Heltec or RAK board does with a real
radio, a real duty cycle and real interference. Phase 5 stands.

---

## 2. Decisions

### D-001 — REMP is its own protocol, carried over MeshCore rather than replacing it

**Decision.** Define REMP as a transport-agnostic message format and carry it
inside MeshCore `GRP_DATA` datagrams, rather than extending MeshCore's text
messaging or forking the firmware.

**Why.** MeshCore's text messaging has no room for priority, category,
structured position, signatures or an acknowledgement model, and adding them
would mean forking firmware that a deployment does not control. `GRP_DATA` with
a registered `data_type` is the mechanism MeshCore documents *for exactly this
purpose*. REMP consequently also runs unchanged over Bluetooth, IP and any
future bearer, which is what makes requirement 19's interoperability possible.

**Consequence.** REMP must fit MeshCore's constraints — see D-002.

### D-002 — The frame format is sized to fit one 163-byte MeshCore datagram

**Decision.** Every field in the REMP header is sized so that a signed P1 report
with a GPS fix and a short description fits one datagram.

The budget: 32-byte fixed header + 9-byte location block + 2-byte length + 64
byte Ed25519 signature + 2-byte CRC = 109 bytes of overhead, leaving 54 bytes of
description. The demonstration frame is **147 bytes** and a test asserts the
limit, because if this ever stops holding, every emergency call starts
fragmenting and delivery probability drops with the square of the loss rate.

Specific consequences: a 4-byte timestamp (hence the 2020 epoch, D-004), 6-byte
node ids (hence D-007), 1-byte log-encoded GPS accuracy, and coordinates at 1e-5
degrees rather than the 1e-7 GeoJSON implies.

### D-003 — `data_type` 0xFF10 is temporary and must be replaced before deployment

**Decision.** Use `0xFF10`, inside MeshCore's documented development range
(0xFF00–0xFFFE, no registration required).

**This is a deployment blocker, not a detail.** Before public use, submit a PR
to `docs/number_allocations.md` requesting a value in 0x0100–0xFEFF. Two
projects both using the development range on the same mesh will hand each other
garbage. The constant lives in exactly one place per implementation
(`remp.constants.MESHCORE_DATA_TYPE_REMP` and its Dart mirror).

### D-004 — Timestamps use a 2020 epoch, and a broken clock never blocks a send

**Decision.** Seconds since 2020-01-01T00:00:00Z in a uint32, and
`clamp_timestamp()` forces an unrepresentable value into range.

**Why the clamp.** A handset with a dead RTC reports 1970. Refusing to encode
that means the device cannot call for help, which is the one outcome this
platform exists to prevent. It is safe because nothing load-bearing depends on
a sender's clock: deduplication keys on the message id, replay protection on the
sequence counter, and expiry is measured by each node against its own clock.
This was found by a simulator test, not by inspection.

### D-005 — Signatures cover content, not routing fields

**Decision.** `hop_count`, `ttl` and the `RELAYED` flag are zeroed before
hashing.

**Why.** They change at every relay. Covering them would mean a signature only
verifies at the first hop, which defeats an end-to-end signature in a
store-and-forward mesh. The cost is that a hostile relay can lower a frame's
ttl — but the same relay can simply drop the frame, so ttl integrity buys
nothing, while forging content, source, priority or position stays impossible.
This was found by a failing test during development.

### D-006 — REMP carries its own CRC even though every bearer has one

**Decision.** A CRC-16/CCITT-FALSE trailer on every frame.

**Why.** BLE and LoRa each protect a single hop. A REMP frame is
store-and-forwarded through heterogeneous hops and may sit in flash for hours.
Two bytes catch storage corruption and gateway re-framing bugs before a message
is presented to a human as authentic. It is not a security control.

### D-007 — A node id is a routing identifier, never an authorisation credential

**Decision.** `node_id = SHA-256(pubkey)[:6]`, matching MeshCore's contact
prefix length — but privilege is granted only to keys enrolled out of band.

**Why this matters.** Six bytes is 48 bits. Finding a second key that collides
with a *chosen* node id costs about 2²⁴ hashes: seconds of laptop time. So:
signature verification always uses the full 32-byte key held for that id;
trust-on-first-use never replaces a key already held; and a privileged role is
recognised only for an enrolled key. TOFU is used only where the alternative is
worse — a citizen unable to be heard until somebody enrols them — and those
messages are surfaced as unverified.

### D-008 — Flutter, with native modules for the BLE peripheral role

**Decision.** Flutter for the application, `flutter_blue_plus` for the central
role, and native Swift/Kotlin for the peripheral role.

**Evaluation against the brief's five criteria:**

| Criterion | Flutter | Kotlin Multiplatform | React Native |
|---|---|---|---|
| Reliable BLE background handling | Good via native modules; state restoration and foreground service are written directly | Best — platform APIs are native by construction | Weakest; the bridge complicates background lifecycle |
| Can reach native Bluetooth APIs | Yes, platform channels | Yes, directly | Yes, native modules |
| Cryptography | Good — Ed25519 available in pure Dart, verified byte-identical to the Python gateway | Excellent | Adequate; JS crypto is the weak point |
| Offline databases | SQLCipher via `sqflite_sqlcipher` | SQLDelight | Workable |
| Production iOS and Android builds | Yes | Yes, but UI is written twice | Yes |

**Why Flutter over KMP**, which scores better on BLE: KMP shares logic but not
UI, and this application is *mostly* UI — six buttons and a four-step flow that
must look and behave identically on both platforms, because a volunteer
explaining it over a radio cannot ask which phone someone is holding. Flutter
shares that. The BLE gap is closed by two native files, which had to be written
under KMP too.

**What this decision costs, stated plainly:** peripheral-mode BLE is not in the
shared codebase. `RempPeripheral.swift` and `RempPeripheral.kt` are per-platform
and must be maintained as such. See D-013 for the alternative that would remove
that cost on Android, and why it is not taken yet.

### D-009 — AirLink is abstracted behind a five-method backend and mocked

**Decision.** `AirLinkTransport` is a real `TransportProvider`; what it delegates
to is an `AirLinkBackend` with five methods. `NullAirLinkBackend` reports
unavailable *with a reason*; `SimulatedAirLinkBackend` models the properties of
a phone mesh for development and demonstration.

**Why report rather than omit.** A transport that silently vanishes from the
list is how an operator comes to believe a route exists. The dashboard and the
app both show "AirLink: unavailable" with the sentence explaining that no public
interface is published and what the platform does instead.

**What adoption will take:** one `AirLinkBackend` implementation. Nothing else
in the repository changes. `docs/architecture/AIRLINK-READINESS.md` is the
checklist.

### D-010 — Python and FastAPI for the gateway

**Decision.** Python 3.11 with FastAPI, SQLite and a dependency-free dashboard.

**Why not Rust or Go**, both of which the brief offers: the gateway is not
performance-bound — it handles tens of messages a minute on a Raspberry Pi — and
it *is* maintenance-bound. The people who will run these are volunteers and
municipal IT staff, and the failure mode that matters is nobody being able to
debug it at 3am. Python with plain SQL, no ORM and no build step is the choice
that optimises for that. The parts where correctness is critical — the protocol
codec and the cryptography — are held to strict typing and property-based tests.

### D-011 — Confidentiality is opt-in; authenticity is not

**Decision.** REMP frames are signed by default and encrypted only when a group
key is configured.

**Why.** An emergency broadcast that only its intended recipient can read is
worthless when that recipient's radio is dead and a passing volunteer could have
relayed it. Authenticity and integrity are what stop a forged P1 from wasting a
rescue team; confidentiality matters for operational traffic with names in it,
and that is exactly what group keys are for. See `docs/security/THREAT-MODEL.md`.

### D-012 — Nodes carry what they relay

**Decision.** A relay holds a frame and re-offers it up to three times, rather
than transmitting once and forgetting.

**Why.** Found by the simulator: relaying once cannot heal a partition, because
the node that could bridge two halves is usually the one that walks between them
minutes later. The budget is deliberately small — every carried copy is airtime
taken from a first-time transmission.

### D-013 — Keep our own BLE link for now; Nearby Connections is the documented fallback

**Decision.** The phone-to-phone bearer stays `LocalBluetoothTransport`, our own
GATT service with native peripheral modules. Google Nearby Connections
(§1.6) is recorded as a viable replacement **for the Android side only**, gated
on a measurement rather than adopted now.

**Why not adopt it.** It is Android-only and needs Google Play Services. On its
own it cannot be the bearer for a platform the brief requires on both
platforms, and a resilience system resting on an unauditable Google runtime is
a dependency worth refusing while an alternative exists.

**Why record it rather than dismiss it.** For Android↔Android it is plainly
better than what we wrote: higher bandwidth, automatic BLE/Wi-Fi Direct/hotspot
negotiation, and somebody else maintaining it.

**The trade-off, stated because it is counter-intuitive.** Adopting Nearby
Connections would make Android↔Android much stronger and would do **nothing**
for iOS. It therefore *widens* the platform asymmetry documented in §1.3 rather
than closing it, buying a faster network that is even more lopsided.

**What decides it.** Step 2 of the phase 5 field test plan — the four-handset
discovery matrix (`docs/testing/TESTPLAN.md` §9). If iOS-background to Android
discovery fails there as the platform constraints predict, then
"Android-primary over Nearby Connections, with iOS as a foreground-only client
to a companion radio" becomes a defensible course, and this decision should be
revisited with that measurement attached. Until the measurement exists, changing
bearer would be trading a known limitation for an unmeasured one.

**Where it would plug in.** Behind the existing `TransportProvider` contract, as
an Android-only provider alongside the others — which is what that abstraction
is for. No layer above it changes.

---

## 3. Open questions for phase 5

1. **Does the AirLink situation still hold?** Re-check `meshcore.co.uk` and
   `docs.meshcore.io` directly, which the build environment could not reach.
2. **Real MeshCore hardware.** *Partly addressed* — the adapter is now
   cross-checked against the firmware source as well as the document (§1.7), so
   the constants are known to be right. What remains is behaviour: nothing
   replaces a Heltec or RAK board with a real radio, a real duty cycle and real
   interference.
3. **Actual LoRa airtime.** The simulator models a duty-cycle budget of 12
   datagrams per minute per node. The real figure depends on spreading factor,
   bandwidth and regional regulation, and it is the parameter the delivery ratio
   is most sensitive to.
4. **iOS background relay endurance.** Whether a backgrounded handset still
   relays after hours in a pocket is an empirical question, and the answer
   varies by iOS version.
5. **A registered `data_type`.** See D-003.
6. **Whether to move the Android bearer to Nearby Connections.** See D-013. The
   four-handset discovery matrix decides it, and the answer changes the
   deployment model rather than just an implementation detail.
