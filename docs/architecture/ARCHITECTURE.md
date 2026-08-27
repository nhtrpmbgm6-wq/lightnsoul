# Architecture

**REMP — Resilient Emergency Communication Platform**
Offline first, network optional. Internet is never a dependency of any core
function.

---

## 1. C4 level 1 — System context

```mermaid
graph TB
    citizen["Burger<br/><i>smartphone, no network</i>"]
    volunteer["Vrijwilliger<br/>noodsteunpunt"]
    operator["DARES / operator"]
    crisis["Crisisorganisatie<br/>veiligheidsregio, gemeente"]

    remp["<b>REMP platform</b><br/>Offline emergency messaging over<br/>Bluetooth mesh and MeshCore LoRa"]

    meshcore["MeshCore LoRa network<br/><i>external, MIT licensed</i>"]
    airlink["MeshOS AirLink<br/><i>external, no public interface</i>"]
    dares["DARES / Winlink / VARA<br/><i>external, planned</i>"]
    meldkamer["Meldkamer / LCMS<br/><i>external, planned</i>"]

    citizen -->|"reports an emergency,<br/>sees MELDING ONTVANGEN"| remp
    volunteer -->|"triages, enriches,<br/>forwards"| remp
    operator -->|"validates, routes,<br/>manages transports"| remp
    crisis -->|"filters, prioritises,<br/>changes status"| remp

    remp <-->|"GRP_DATA datagrams over<br/>the documented Companion Protocol"| meshcore
    remp -.->|"NOT YET PUBLICLY<br/>IMPLEMENTABLE"| airlink
    remp -.->|"planned adapter"| dares
    remp -.->|"planned adapter"| meldkamer

    style remp fill:#1e3a5f,stroke:#4da3ff,color:#fff
    style airlink stroke-dasharray: 5 5
    style dares stroke-dasharray: 5 5
    style meldkamer stroke-dasharray: 5 5
```

Dashed borders mean *not implemented against a public interface*. AirLink has
none; DARES and meldkamer integration are planned adapters. Nothing in the solid
path depends on them.

---

## 2. C4 level 2 — Containers

```mermaid
graph TB
    subgraph handset["Handset — iOS / Android"]
        ui["Flutter UI<br/><i>Dart</i><br/>6 buttons, 4-step report flow"]
        msvc["MessagingService<br/><i>Dart</i><br/>compose, queue, relay, verify"]
        store["Encrypted store<br/><i>SQLCipher</i>"]
        dartremp["remp package<br/><i>pure Dart</i><br/>codec, crypto, transports"]
        native["Native BLE<br/><i>Swift / Kotlin</i><br/>peripheral role"]
    end

    subgraph gw["Gateway — Raspberry Pi 5 / mini-PC"]
        api["REST + WebSocket API<br/><i>FastAPI</i>"]
        dash["Local dashboard<br/><i>static HTML/CSS/JS</i><br/>no external requests"]
        svc["GatewayService<br/><i>Python</i>"]
        db["SQLite<br/><i>sealed payload columns</i>"]
    end

    subgraph shared["Shared packages — Python"]
        proto["remp-protocol"]
        crypto["remp-crypto"]
        tcore["transport-core"]
        routing["routing-engine"]
        mcadapter["meshcore-adapter"]
        alkadapter["airlink-adapter"]
    end

    radio["MeshCore companion radio<br/><i>LoRa</i>"]

    ui --> msvc --> dartremp
    msvc --> store
    dartremp -.->|"platform channel"| native
    native -->|"BLE GATT"| handset2["Another handset"]
    dartremp -->|"Companion Protocol over BLE"| radio

    api --> svc
    dash -->|"HTTP + WS, same host"| api
    svc --> db
    svc --> routing --> tcore
    routing --> proto
    svc --> crypto
    tcore --> mcadapter --> radio
    tcore --> alkadapter

    radio <-->|"LoRa mesh"| radio2["Other MeshCore nodes"]

    style handset fill:#152030,stroke:#4da3ff
    style gw fill:#152030,stroke:#4da3ff
    style shared fill:#1a1a24,stroke:#666
```

**Why the protocol is implemented twice.** The handset speaks Dart and the
gateway speaks Python. Rather than pretend one can be generated from the other,
both are written and both are pinned to the same golden vectors — a handset that
encodes a P1 report the gateway cannot decode is a defect neither test suite
would catch alone. See `docs/protocol/vectors/`.

---

## 3. C4 level 3 — Components of the gateway

```mermaid
graph LR
    subgraph in["Inbound"]
        reg["TransportRegistry<br/>fan-in, quarantine"]
        pipe["ReceivePipeline<br/>decode → dedup → replay →<br/>verify → decrypt → dispatch → relay"]
    end
    subgraph core["Core"]
        engine["RoutingEngine<br/>explainable transport choice"]
        outbox["Outbox<br/>priority, backoff, carry-forward"]
        dir["KeyDirectory<br/>TOFU vs enrolment"]
    end
    subgraph out["Persistence and interface"]
        repo["GatewayRepository<br/>incidents, devices, audit"]
        bus["EventBus<br/>bounded per-subscriber"]
        rest["REST + WS"]
    end

    reg --> pipe --> dir
    pipe --> repo
    pipe --> bus
    pipe -->|"relay"| engine
    outbox --> engine --> reg
    repo --> rest
    bus --> rest
    rest --> outbox

    style in fill:#152030,stroke:#4da3ff
    style core fill:#152030,stroke:#6fd08c
    style out fill:#152030,stroke:#ffd93d
```

### The receive pipeline, and why the order is what it is

```mermaid
flowchart TD
    A["bytes from a transport"] --> B{"decodes?"}
    B -->|no| X1["drop: MALFORMED"]
    B -->|yes| C{"seen before?"}
    C -->|yes| X2["drop: DUPLICATE"]
    C -->|no| D{"IDENTITY frame?"}
    D -->|yes| E["learn the key<br/>if it hashes to the claimed id"]
    D -->|no| F
    E --> F{"signature required<br/>and present?"}
    F -->|missing| X3["drop: UNSIGNED"]
    F -->|present| G{"sequence fresh?"}
    G -->|no| X4["drop: REPLAY"]
    G -->|yes| H{"key held?"}
    H -->|no| I["policy: accept unverified /<br/>relay only / reject"]
    H -->|yes| J{"verifies?"}
    J -->|no| X5["drop: BAD_SIGNATURE"]
    J -->|yes| K{"encrypted?"}
    I --> K
    K -->|yes, no key| L["relay anyway"]
    K -->|no or decrypted| M{"for us?"}
    M -->|yes| N["dispatch to handlers"]
    M -->|no| O["relay + carry-forward"]

    style X1 fill:#3a1a1a,stroke:#f87171
    style X2 fill:#3a1a1a,stroke:#f87171
    style X3 fill:#3a1a1a,stroke:#f87171
    style X4 fill:#3a1a1a,stroke:#f87171
    style X5 fill:#3a1a1a,stroke:#f87171
    style N fill:#1a3a24,stroke:#4ade80
```

Cheap checks that discard hostile or useless input come first, so a flood of
garbage on an open radio channel costs a handset almost nothing. Deduplication
sits second because on a flooding mesh it is the hottest path in the system.

**Note the "relay anyway" branch.** A node that cannot read an encrypted frame
still carries it for someone who can. That is what lets an unenrolled
volunteer's phone be useful to traffic it has no business reading.

---

## 4. Message flow — the demonstration scenario

```mermaid
sequenceDiagram
    autonumber
    participant A as Burger A
    participant B as Burger B
    participant Br as AirLink bridge
    participant MC as MeshCore LoRa
    participant G as Gateway
    participant O as Operator

    Note over A: internet off, Wi-Fi off
    A->>A: sign P1 MEDICAL + position<br/>147 bytes, fits one datagram
    A->>A: store in outbox (survives a reboot)
    A-->>B: Bluetooth broadcast
    A-->>Br: Bluetooth broadcast
    B->>B: dedup, show as unverified,<br/>carry for re-offer
    Br->>MC: CMD_SEND_CHANNEL_DATA 0x3E<br/>data_type 0xFF10
    MC->>G: RESP_CODE_CHANNEL_DATA_RECV 0x1B
    G->>G: verify, store sealed, open incident
    G-->>O: WebSocket incident.updated
    G->>MC: automatic ACK (RECEIVED)<br/>inherits P1 priority
    O->>G: POST /messages/{id}/ack
    G->>MC: operator ACK (ACKNOWLEDGED)
    MC->>Br: 0x1B
    Br-->>A: Bluetooth broadcast
    A->>A: mark ACKNOWLEDGED
    Note over A: MELDING ONTVANGEN
```

Run it: `python tools/demo_scenario.py`.

---

## 5. Data model

```mermaid
erDiagram
    devices ||--o| identities : "same node_id"
    messages ||--|| message_status : has
    messages }o--o| incidents : "belongs to"
    messages }o--|| devices : "sent by"
    incidents ||--o{ locations : "positioned at"

    devices {
        TEXT node_id PK
        TEXT display_name
        INT  role
        REAL first_seen
        REAL last_seen
        INT  battery_percent
        INT  capabilities
        TEXT last_transport
    }
    identities {
        TEXT node_id PK
        TEXT public_key
        INT  enrolled "1 = verified out of band"
        INT  role
    }
    messages {
        TEXT message_id PK
        INT  message_type
        TEXT source_id
        TEXT destination_id
        INT  priority
        INT  category
        REAL timestamp
        REAL latitude
        REAL longitude
        BLOB payload_sealed "ChaCha20-Poly1305"
        BLOB frame "the whole signed frame"
        INT  verified
        INT  enrolled
        TEXT direction "IN | OUT"
    }
    message_status {
        TEXT message_id PK
        TEXT status
        INT  attempts
        REAL next_attempt_at
        REAL expires_at
        REAL acknowledged_at
    }
    incidents {
        TEXT incident_id PK
        INT  category
        INT  priority
        TEXT status
        BLOB summary_sealed
        REAL latitude
        REAL longitude
        TEXT assigned_to
    }
    audit_events {
        INT  event_id PK
        REAL at
        TEXT actor
        TEXT role
        TEXT action
        TEXT subject
        TEXT outcome
    }
```

**The whole signed frame is stored, not reconstructed field by field.** That
guarantees a message surviving a reboot is byte-identical to the one that was
queued — including its signature, which would not survive a lossy round trip
through columns.

---

## 6. Message lifecycle

```mermaid
stateDiagram-v2
    [*] --> DRAFT
    DRAFT --> QUEUED: user sends
    QUEUED --> SENDING: due, transport chosen
    SENDING --> SENT: a transport accepted it
    SENDING --> QUEUED: none accepted, back off
    SENT --> DELIVERED: no ACK was requested
    SENT --> QUEUED: ACK requested, retry
    SENT --> ACKNOWLEDGED: ACK received
    DELIVERED --> ACKNOWLEDGED: ACK received
    QUEUED --> FAILED: retry limit reached
    QUEUED --> EXPIRED: ttl exhausted
    QUEUED --> FORWARDED: carried for someone else
    ACKNOWLEDGED --> CLOSED: operator closes the case
    FAILED --> [*]
    EXPIRED --> [*]
    CLOSED --> [*]
    ACKNOWLEDGED --> [*]
```

**SENT is not the end.** "Handed to a radio" is not "arrived", so a message that
asked for an acknowledgement stays in the outbox and is re-sent until it is
acknowledged or expires. A P1 keeps trying for 24 hours, because a citizen
trapped in a building may be out of range of everything for hours and the
message must still be in the queue when a volunteer walks past.

---

## 7. Layering, and the rule that holds it together

```
     application  ── UI, incident handling, operator actions
          │
    routing-engine ── which bearer, when, how often, why
          │
   transport-core  ── TransportProvider, fragmentation, registry
          │
  ┌───────┴────────┬──────────────┬────────────┐
airlink        meshcore          ip         [dares]
(no public API) (documented)  (optional)   (planned)
```

**Nothing above `transport-core` may know which radio it is using.** That is
what makes AirLink's absence survivable, and what will make its arrival a
one-file change.

---

## 8. Repository layout

```
apps/
  mobile/          Flutter app + the pure-Dart remp package + native BLE modules
  gateway/         FastAPI service, SQLite, Docker image
  dashboard/       Static local dashboard, no external requests
packages/
  remp-protocol/   REMP v1 codec (Python)
  crypto/          Identity, group keys, replay protection
  transport-core/  TransportProvider, fragmentation, registry
  routing-engine/  Scoring, outbox, receive pipeline
  meshcore-adapter/ Companion Protocol codec, links, transport
  airlink-adapter/ Abstraction, capability matrix, simulator
simulator/         Network simulator at the brief's reference scale
tools/             Vector generation, demonstration scenario
docs/              This documentation
```
