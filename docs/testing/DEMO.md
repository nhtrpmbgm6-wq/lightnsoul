# Demonstration scenario

Requirement 27, end to end, runnable:

```bash
python tools/demo_scenario.py
```

Exit code 0 means the citizen's handset showed **MELDING ONTVANGEN**.

## What is real and what is simulated

Real, exercising the production code paths:

* REMP frames — encoded, signed and decoded by the same code the gateway uses
* Ed25519 signatures, verified at each hop that holds the key
* The MeshCore Companion Protocol — genuine `CMD_SEND_CHANNEL_DATA` (0x3E)
  datagrams and `RESP_CODE_CHANNEL_DATA_RECV` (0x1B) responses
* The routing engine, outbox, receive pipeline, deduplication and carry-forward
* The gateway with its real database, incident handling and audit log

Simulated, because there is no alternative:

* **The AirLink phone mesh** — no public interface exists, so the behavioural
  simulator stands in
* **The LoRa radios** — two in-process MeshCore companion radios speaking the
  documented protocol to each other

## The eleven steps

| # | Step | What actually happens |
|---|---|---|
| 1 | Mobile internet off | No transport in the scenario uses IP; the gateway's IP transport is disabled outright |
| 2 | Wi-Fi off | Same — nothing below depends on an IP network existing |
| 3 | Citizen A makes a P1 medical report | Signed frame, GPS fix, **147 bytes**, asserted to fit one 163-byte datagram |
| 4 | It travels over Bluetooth | Citizen B and the bridge both receive it; B shows it unverified because B does not hold A's key yet |
| 5 | The bridge hands it to MeshCore | `CMD_SEND_CHANNEL_DATA`, channel 1, `data_type 0xFF10` |
| 6 | LoRa carries it to the support post | Second simulated radio receives `0x1B` |
| 7 | The gateway receives it | Verified, stored with a sealed payload, incident opened |
| 8 | The dashboard shows it | Incident listed; WebSocket events published |
| 9 | The operator acknowledges | Signed ACK addressed back to A, **inheriting P1 priority** |
| 10 | The ACK returns | Back over LoRa, through the bridge, over Bluetooth |
| 11 | Citizen A sees the result | Outbox entry becomes ACKNOWLEDGED → **MELDING ONTVANGEN** |

## Running it found a real bug

The first run got to step 8 and stopped: the ACK never left the gateway.

Addressed frames were being rejected from bearers that declare
`supports_unicast = False`. **Every bearer in this stack is a broadcast medium**
— a LoRa channel, a phone mesh — and REMP carries its own destination inside the
frame, so an addressed message is delivered perfectly well by broadcasting it
and letting receivers filter. The rule as written meant a gateway could
acknowledge a citizen's P1 and have the acknowledgement sit in its outbox
forever.

Fixed in `routing_engine/scoring.py`, with two tests pinning the corrected rule.
This is the sort of defect that unit tests do not find, because every layer was
individually correct.

## Seeing it in the dashboard

The demonstration prints the data directory it used:

```bash
REMP_DATA_DIR=/tmp/remp-demo-xxxx \
REMP_KEYSTORE_PASSPHRASE=demo-passphrase \
REMP_API_TOKEN=demo-token \
python -m gateway.main
```

Then open `http://localhost:8080/`. The incident, its position, its verification
status and the transport it arrived on are all there.

## A live two-machine demonstration

For a demonstration to an audience, with two Raspberry Pis and two MeshCore
radios:

1. On each Pi: `REMP_MESHCORE_LINK=serial:/dev/ttyUSB0 docker compose up -d`
2. Put the radios on the same MeshCore channel with the same key.
3. Enrol each gateway's public key at the other
   (`GET /health` gives the node id; `/network/status` gives the public key).
4. Disconnect both machines from every network.
5. Post a P1 to one gateway and watch it appear on the other's dashboard.

Step 4 is the whole point. Do it visibly — unplug the cable in front of the
audience — because the claim being demonstrated is not that the software works,
it is that it works with nothing plugged in.
