# Test plan

## 1. What is tested, and with what

| Layer | Tests | Tool | Runs where |
|---|---|---|---|
| REMP codec (Python) | 46 | pytest + Hypothesis | CI, local |
| REMP codec (Dart) | 62 | `dart test` | CI, local |
| Cross-implementation conformance | 29 of the Dart tests | shared golden vectors | CI |
| Crypto and replay | 44 | pytest + Hypothesis | CI, local |
| Transport core | 35 | pytest | CI, local |
| Routing, outbox, pipeline | 80 | pytest | CI, local |
| MeshCore adapter | 42 | pytest, against a simulated radio | CI, local |
| AirLink adapter | 17 | pytest | CI, local |
| Gateway, RBAC, API | 49 | pytest + FastAPI TestClient | CI, local |
| Simulator | 27 | pytest | CI, local |
| End-to-end scenario | 1 runnable script | `tools/demo_scenario.py` | CI, local |

**338 Python tests and 62 Dart tests.** Run them:

```bash
pip install -r requirements-dev.txt && pytest -q
cd apps/mobile/packages/remp && dart test
python tools/demo_scenario.py
```

## 2. Cross-implementation conformance — the tests that matter most

The handset and the gateway are independent codecs for one wire format. A
handset that encodes a P1 report the gateway cannot decode is a defect **neither
suite would find on its own**.

`tools/generate_vectors.py` emits `docs/protocol/vectors/remp-v1-vectors.json`:
six encoded frames with every field, signing images, signatures under a
published test key, node-id and message-id derivation, accuracy encoding and
every payload type. Both suites load it.

The Dart suite asserts each vector **re-encodes byte-for-byte** and that a
vector relayed twice still verifies — the property that proves `hop_count` and
`ttl` are excluded from the signed image.

A CI job regenerates the vectors and fails on a diff, because without it a
protocol change could land with both suites green and the two implementations
silently drifting apart.

## 3. Property-based tests

Hypothesis is used where an example-based test would only cover what the author
thought of:

| Property | What it protects |
|---|---|
| Any frame round-trips through encode/decode | The core codec invariant |
| Arbitrary bytes never crash the decoder | Junk on a shared radio channel |
| Any payload fragments and reassembles at any MTU | The fragmentation codec |
| The replay guard never accepts a sequence twice | Anti-replay correctness |
| Sign/verify round-trips for any payload and sequence | Signature correctness |

**Three real defects were found this way**, not by inspection:

1. A payload whose first byte collides with the fragment magic was
   unrecoverable. The codec is now total rather than relying on the invariant
   that REMP frames start with `0x1n`.
2. The replay window let a frame through at exactly one window's distance:
   `[435, 499, 435]` at a 64-wide window was accepted twice.
3. A node with a badly wrong clock could not encode a frame at all — a dead RTC
   would have silenced a call for help.

## 4. Degraded-environment testing (requirement 20)

Each hazard the brief names, and where it is covered:

| Hazard | Test |
|---|---|
| Bluetooth links dropping | `test_a_failed_node_stops_transmitting`, registry quarantine |
| Nodes disappearing | `test_a_phone_that_walks_away_stops_being_reachable` |
| Phones asleep | `test_a_sleeping_phone_misses_more_but_is_not_dead` |
| Flat batteries | `test_flat_batteries_kill_nodes`, `flat-batteries` scenario |
| Duplicate messages | `test_duplicate_delivery_is_suppressed`, `duplicates` scenario |
| Out-of-order delivery | `test_reassembly_is_order_independent`, replay-window reordering |
| Unreachable gateways | `test_gateway_failure_is_survivable`, `gateway-failure` scenario |
| Network partitioning | `test_a_partition_reduces_delivery_and_healing_restores_it` |
| Clock drift | `test_clock_drift_does_not_break_message_identity`, `clock-drift` scenario |
| Long offline periods | `test_a_p1_keeps_retrying_for_a_full_day`, `test_the_outbox_survives_a_restart` |
| A transport that misbehaves | `test_registry_quarantines_a_provider_that_keeps_raising` |
| A consumer that raises | `test_a_raising_handler_does_not_stop_the_pipeline` |

**The rule these enforce:** the platform never crashes because a transport
disappeared. It is enforced once, in `TransportRegistry`, rather than at every
call site.

## 5. Security testing

| Attack | Test |
|---|---|
| Forged content | `test_tampered_payload_fails_verification` |
| Priority escalation | `test_tampered_priority_fails_verification` |
| Signature replay under a new source | `test_replaying_a_signed_frame_under_a_new_source_id_is_rejected` |
| Stale-frame replay | `test_replay_of_an_old_signed_frame_is_rejected` |
| Replay at the window boundary | `test_replay_guard_boundary_shift_still_remembers_the_previous_highest` |
| Node id collision / identity takeover | `test_directory_refuses_to_replace_a_known_key`, `test_enrolment_outranks_trust_on_first_use` |
| Self-certifying IDENTITY abuse | `test_identity_frame_with_a_mismatched_key_is_not_learned` |
| Ciphertext relocation | `test_ciphertext_cannot_be_moved_into_another_frame` |
| Key-store theft | `test_file_key_store_ciphertext_does_not_contain_the_seed`, `test_file_key_store_is_not_world_readable` |
| Database theft | `test_message_payloads_are_not_stored_in_the_clear` |
| Row-swap in the database | `test_sealed_value_cannot_be_moved_to_another_row` |
| Privilege escalation over the API | `test_a_citizen_may_not_forward`, `test_an_operator_may_not_close_an_incident` |
| Unauthenticated writes | `test_write_endpoints_are_disabled_without_a_token` |
| Malicious lengths | `test_declared_payload_length_must_match_body`, `test_parse_channel_data_rejects_a_lying_length` |

## 6. Protocol conformance to MeshCore

Every documented example in MeshCore's `companion_protocol.md` is asserted:

| Example | Test |
|---|---|
| `CMD_APP_START` → `01 00…00 6d 63 63 6c 69` | `test_app_start_matches_the_documented_example` |
| `CMD_DEVICE_QUERY` → `16 03` | `test_device_query_matches_the_documented_example` |
| `CMD_GET_CHANNEL 1` → `1f 01` | `test_get_channel_matches_the_documented_example` |
| Send "Hello" to channel 1 at ts 1234567890 | `test_send_channel_message_matches_the_documented_example` |
| `CMD_SEND_CHANNEL_DATA` flood example | `test_send_channel_data_flood_matches_the_documented_example` |
| Hashtag key `#test` → `9cd8fcf2…` | `test_meshcore_hashtag_derivation_matches_the_published_example` |
| 32-byte channel secret is rejected | `test_set_channel_rejects_a_thirty_two_byte_secret` |
| `MAX_CHANNEL_DATA_LENGTH` = 163 | `test_transport_declares_the_meshcore_datagram_mtu` |
| Service and characteristic UUIDs | `test_service_uuids_match_the_specification` |

### Firmware cross-check

The MeshCore adapter's constants are verified against the firmware source, not
only against the protocol document — whose own "Last Updated" line proved to be
four months stale (`docs/research/PHASE0-DECISIONS.md` §1.7):

```bash
git clone --depth 1 https://github.com/meshcore-dev/meshcore /tmp/meshcore
python tools/verify_meshcore_constants.py /tmp/meshcore
```

All 43 mapped constants agree. Re-run this after any MeshCore release: it exits
non-zero on a disagreement, which turns a firmware change that moves a code out
from under us into a build failure rather than a field failure.

## 7. Simulation

`python -m remp_simulator --scenario reference` runs the brief's scale: 100
phones, 20 AirLink nodes, 5 support posts, 3 MeshCore gateways, 10 LoRa
repeaters, 1 DARES gateway.

Deterministic by seed, so a failure can be re-run and debugged rather than
guessed at.

### Measurements (requirement 21)

Delivery ratio, average and p95 latency, hop count, battery consumption,
retries and queue depth — all broken down **per priority**, because an aggregate
delivery ratio of 94% is meaningless if the missing 6% are the P1s.

### Reference results

30 simulated minutes, default impairments (5% AirLink loss, 12% LoRa loss, 5%
duplicates, node movement):

| Metric | Value |
|---|---|
| Messages | 360 |
| Delivery ratio | ~71% |
| Average latency | ~59 s |
| p95 latency | ~125 s |
| Average hop count | 3.3 |
| Retries | ~1000 over ~1370 attempts |

### What these figures assume — read this before quoting them

**The reference run assumes the phone-to-phone mesh works between every
handset.** The simulator's AirLink bearer lets any handset hear any other within
80 m, regardless of platform. That is what MeshOS AirLink does, and it is what
the brief describes. It is *not* what this platform can currently deliver on
every platform combination.

The limitation is structural and belongs to the operating systems, not to this
code (see `docs/research/PHASE0-DECISIONS.md` §1.3). A backgrounded iOS app
moves its service UUIDs into the advertisement overflow area, where only another
iOS device explicitly scanning for that UUID can see them:

| Link | Background | Foreground |
|---|:---:|:---:|
| Android ↔ Android | works | works |
| iOS ↔ iOS | works | works |
| **iOS ↔ Android** | **does not work** | works |
| Handset → MeshCore companion radio | works | works |

The last row is the one that saves the design: a handset talking to a companion
radio is the BLE *central* role, which behaves normally on both platforms. It is
the handset-to-handset mesh where the asymmetry bites.

**What that does to the numbers.** In a mixed-platform neighbourhood with phones
in pockets, the effective topology is sparser than the reference scenario models
— how much sparser depends entirely on the local platform mix, which no
simulation can tell you. The two runs bracket it:

| | Delivery |
|---|---|
| `reference` — the phone mesh works between all handsets | ~71% |
| `sparse` — handsets effectively cannot reach each other | ~5% |

The truth for a real deployment sits between those, and **it is a measurement,
not a modelling exercise**. Step 2 of the phase 5 field test plan (§9) is what
produces it: four handsets, both platforms, foreground and background,
recording who discovers whom.

Until that measurement exists, quote the 71% as *"what the platform achieves
when the mesh layer works"* and never as a coverage prediction. The realistic
deployment model in the meantime is a support post with a companion radio as the
anchor, with handset-to-handset relaying as reinforcement where the platform
combination allows it — see `docs/operations/DEPLOYMENT.md` §6.

**Read this honestly.** At the reference density, delivery is limited by
*topology and loss*, not by congestion — which is why all four priority classes
land within a few points of each other. That is the correct result for an
uncongested network: priority is a queueing discipline, and a queue that never
backs up does not discriminate.

Squeeze the LoRa duty cycle to 4 datagrams per minute per node and priority
binds clearly:

| | Delivery |
|---|---|
| P1/P2 | ~0.58 |
| P3/P4 | ~0.43 |

That is what `test_priority_binds_when_airtime_is_scarce` asserts.

### Stress scenarios

```bash
python -m remp_simulator --all-stress --json results.json
```

Measured, 12 simulated minutes, seed 20260827:

| Scenario | Delivery | P1 | P4 | Avg latency | Hops | Nodes lost |
|---|---:|---:|---:|---:|---:|---:|
| `clock-drift` | 0.688 | 0.727 | 0.615 | 68 s | 3.6 | 0 |
| `duplicates` | 0.688 | 0.667 | 0.688 | 50 s | 3.5 | 0 |
| `flat-batteries` | 0.451 | 0.583 | 0.469 | 44 s | 2.8 | **120** |
| `gateway-failure` | 0.667 | 0.562 | 0.619 | 44 s | 3.3 | 0 |
| `lossy` | 0.514 | 0.611 | 0.526 | 71 s | 3.5 | 0 |
| `partitioned` | 0.632 | 0.583 | 0.674 | 55 s | 3.2 | 0 |
| `sparse` | **0.049** | 0.286 | 0.000 | 161 s | 1.3 | 0 |

What to read out of this:

* **`lossy` and `flat-batteries` show priority working.** When the network is
  under real pressure, P1 pulls ahead of P4 (0.611 vs 0.526; 0.583 vs 0.469).
  Priority is a queueing discipline, and a queue that never backs up does not
  discriminate — which is why the uncongested `duplicates` run shows P1 and P4
  level.
* **`flat-batteries` loses 120 of 120 handsets and still delivers 45%.** The
  network degrades rather than collapsing: fixed AirLink relays, support posts,
  repeaters and gateways are mains powered and keep carrying traffic after every
  phone has died.
* **`sparse` delivers almost nothing, and that is the correct answer.** Spread
  the same 100 handsets over ten times the area and a phone mesh stops being a
  mesh. A model that reported otherwise would be lying, and this row is here so
  that nobody reads the reference figures as a claim about arbitrary density.
* **`clock-drift` is unaffected.** Fifteen minutes of clock error per node
  changes nothing, because nothing load-bearing depends on a sender's clock.

Each stress scenario is also asserted by a test, not just measured — see
`simulator/tests/test_simulator.py`. A scenario whose impairment never fires
would report the same numbers as the baseline and look like it passed, so the
partition timing and the battery drain are tuned to bite inside a short CI run.

## 8. What is *not* tested here, and why

Stating this is the point of the section.

1. **Real MeshCore hardware.** The adapter is written from the specification and
   exercised against a simulator built from the same specification. That
   validates the codec against the *document*, not against the firmware. Nothing
   replaces a Heltec or RAK board — phase 5.
2. **Real BLE between two phones.** The native peripheral modules cannot be
   exercised in CI, and the simulator assumes a mesh layer that the operating
   systems do not deliver in every platform combination. This is the largest
   single unknown in the whole platform, and every delivery figure above rests
   on it — see "What these figures assume" in §7.
3. **Flutter UI tests.** The pure-Dart logic is fully tested; widget tests are
   not written for this proof of concept.
4. **AirLink itself.** No public interface exists.
5. **Real LoRa airtime.** The simulator assumes 12 datagrams per minute per
   node. The real figure depends on spreading factor, bandwidth and regional
   duty-cycle regulation, and it is the parameter delivery is most sensitive to.
6. **Long-duration battery behaviour.** Modelled linearly, which is wrong in
   detail and adequate for ordering.

## 9. Phase 5 field test plan

Two of these steps are not "does the feature work" checks — they are
**measurements that replace an assumption in this document**. They are marked,
and they should be done first, because every delivery figure above depends on
them.

| Step | Method | Pass criterion |
|---|---|---|
| 1 | Flash two MeshCore radios; verify the app pairs and reads device info | Model and firmware version appear in the app |
| **2** | **Discovery matrix (measurement).** Four handsets — two iOS, two Android — every pairing, foreground and background, with a stopwatch | A filled table of who discovers whom and how fast. See below |
| 3 | Send a P1 between two handsets with all radios off except Bluetooth | Received within 30 s, shown as unverified |
| 4 | Enrol both handsets at a support post; repeat | Received and shown as **verified** |
| 5 | Bridge to LoRa; send from 1 km away | Received at the gateway within 60 s |
| 6 | Acknowledge from the dashboard | Handset shows MELDING ONTVANGEN |
| 7 | Walk out of range, send, walk back | Delivered on return, without user action |
| 8 | Background both handsets for 2 hours | Relay still functioning; measure battery |
| 9 | Fragment test: 400-byte bulletin over LoRa | Reassembled correctly |
| 10 | Partition test: separate the two halves for 10 minutes | Carry-forward delivers on reunion |
| **11** | **Duty-cycle measurement.** Record actual datagrams/minute achieved per node | A number to replace the assumed 12/minute |

### Step 2 — the discovery matrix

This is the measurement that decides the deployment model. Fill it in:

| From \ To | iOS fg | iOS bg | Android fg | Android bg | Radio |
|---|---|---|---|---|---|
| iOS foreground | | | | | |
| iOS background | | | | | |
| Android foreground | | | | | |
| Android background | | | | | |

Record time-to-discovery, not just yes/no: a link that takes four minutes to
form is a different thing operationally from one that takes four seconds, and
both count as "works" in a naive test.

This matrix also settles an open architecture decision, not just a coverage
question: **D-013** in `docs/research/PHASE0-DECISIONS.md` records Google Nearby
Connections as a documented Android-only replacement for our own Bluetooth
bearer, deliberately not adopted until this measurement exists. Attach the
result to that decision.

**The expected result, from the platform constraints in
`docs/research/PHASE0-DECISIONS.md` §1.3, is that the iOS-background /
Android row fails.** If it does, the coverage model is "around a post with a
radio" rather than "across a neighbourhood", and
`docs/operations/DEPLOYMENT.md` §6 already says so. If it unexpectedly
succeeds, the reference simulation becomes a realistic prediction rather than
an upper bound — so a positive result is as valuable as a negative one, and
either way it must be written back into §7 of this document.

### Step 11 — the duty-cycle measurement

The simulator assumes 12 datagrams per minute per node. The real figure depends
on spreading factor, bandwidth and regional regulation, and delivery is more
sensitive to it than to any other parameter. Measure it, then re-run:

```bash
python -m remp_simulator --scenario reference   # with lora_units_per_minute updated
```

and replace the reference table in §7 with the result.
