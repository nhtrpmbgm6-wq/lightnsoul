# Deployment guide

For a veiligheidsregio, gemeente or emergency-communication organisation putting
this into service. This is about the decisions that have to be made *before* an
incident, because most of them cannot be made during one.

---

## 1. What must be done in preparation

These are not optional. Each one, skipped, produces a failure that only shows up
when the system is needed.

### 1.1 Enrol every privileged identity, out of band

A REMP node id is 48 bits. An attacker can grind a colliding key in seconds
(threat T-04). Verification therefore uses the full public key, and **privilege
is granted only to keys enrolled out of band**.

Every support post, gateway, DARES operator and crisis terminal must be enrolled
at every gateway that will trust it, **before** an incident, by QR code, NFC or
a printed roster:

```bash
curl -X POST http://gateway.local:8080/identities/enroll \
  -H "Authorization: Bearer $REMP_API_TOKEN" -H "X-REMP-Role: operator" \
  -H "Content-Type: application/json" \
  -d '{"public_key":"<64 hex>","display_name":"Steunpunt Noord","role":"volunteer"}'
```

**Enrolling during an incident, from a key that arrived over the mesh, defeats
the control entirely.** If it must be done, do it from a key read off the
device's own screen, in person.

Citizens are *not* enrolled. Their first report cannot be verified, and that is
correct — an emergency network that only helps pre-registered people is not an
emergency network. Such reports are shown as **unverified**, and the operational
rule is that an unverified P1 is worth investigating and corroborating.

### 1.2 Register a MeshCore `data_type`

The build ships with `0xFF10`, in MeshCore's development range. Before public
use, request an allocation in `0x0100–0xFEFF` via a PR to
`meshcore-dev/MeshCore`, `docs/number_allocations.md`. Two projects both using
the development range on the same mesh will hand each other garbage.

Change `MESHCORE_DATA_TYPE_REMP` in `packages/remp-protocol/src/remp/constants.py`
and `apps/mobile/packages/remp/lib/src/constants.dart` — one line each — then
regenerate the vectors.

### 1.3 Decide the retention period, and be able to defend it

Default 30 days for messages, 90 for audit events. Emergency reports contain
personal data under the GDPR: locations, health information, sometimes names.
Set `REMP_RETENTION_DAYS` to what your legal basis actually supports, and
document that basis. The platform will not decide this for you and does not
delete anything implicitly.

Terminal messages only are deleted. Anything still being retried stays, however
old — an old undelivered message is a live call for help, not litter.

### 1.4 Encrypt the data directory

Column-level sealing protects message *content*. It does not hide metadata: a
stolen `remp.sqlite3` still yields who talked to whom, when, at what priority
and from where.

```bash
sudo cryptsetup luksFormat /dev/nvme0n1p2
sudo cryptsetup open /dev/nvme0n1p2 remp-data
sudo mkfs.ext4 /dev/mapper/remp-data
sudo mount /dev/mapper/remp-data /var/lib/remp
```

The unlock passphrase has to be available at boot without a person present, or
the gateway will not come back after a power cut — which in an incident is the
whole point of it. A TPM-sealed key or a keyfile on a separate removable device
are the usual answers; pick one deliberately.

### 1.5 Set both secrets

`REMP_KEYSTORE_PASSPHRASE` and `REMP_API_TOKEN`. Without the first, the gateway
generates a new identity on every restart and no peer recognises it. Without the
second, every write endpoint returns 503. Both conditions are reported as
warnings on the dashboard and in `/network/status`.

### 1.6 Plan for power

A gateway with a flat battery is a gateway. Size the UPS for the outage you are
planning for, not for a reboot. A Raspberry Pi 5 with an NVMe drive draws
roughly 5–8 W; a 20 000 mAh bank runs it for about 8–12 hours.

---

## 2. Topologies

### A single support post

```
citizens ──BLE──▶ [Pi 5 + MeshCore radio + dashboard]
```

The simplest useful deployment. Citizens within Bluetooth range of the post, or
within a few phone-hops of it, can be heard.

### A region with several posts

```
citizens ──BLE──▶ post A ──┐
citizens ──BLE──▶ post B ──┼── MeshCore LoRa ──▶ crisis gateway ──▶ crisis org
citizens ──BLE──▶ post C ──┘
```

Each post is a gateway with its own dashboard, so a post that loses LoRa still
works locally. Enrol every post at every other post and at the crisis gateway.

### With LoRa repeaters

Add MeshCore repeaters between posts where terrain blocks line of sight. They
carry REMP traffic without understanding it, which is exactly what `GRP_DATA`
datagrams are for.

---

## 3. Verifying a deployment before you rely on it

Do this on installation and after any change. A deployment nobody has tested
offline is a deployment that has not been tested.

| # | Check | Pass |
|---|---|---|
| 1 | `curl /health` | `"online": true` |
| 2 | `/network/status` shows the MeshCore transport CONNECTED | Yes |
| 3 | `warnings` is empty | Yes — a non-empty list names something unconfigured |
| 4 | Every privileged identity is enrolled | `/nodes` shows `enrolled: true` |
| 5 | **Unplug every network cable and disable Wi-Fi** | The dashboard still works |
| 6 | Send a P1 from a handset with airplane mode on and Bluetooth on | Arrives at the gateway |
| 7 | Acknowledge it | Handset shows MELDING ONTVANGEN |
| 8 | Reboot the gateway | Same node id; queued messages still queued |
| 9 | Pull the radio out mid-run | Dashboard shows DEGRADED/FAILED; the service does not crash |
| 10 | Plug it back in | Reconnects without a restart |

Step 5 is the one people skip and the one that matters. Do it visibly.

---

## 4. Operating

### Daily

* Check `/health` and the dashboard warning bar.
* Check battery status of any battery-powered post.

### During an incident

* Watch the queue depth in `/network/status`. A rising P1 count with a falling
  delivery rate means the LoRa link is saturated — that is the moment to add a
  repeater or move traffic to a second bearer.
* Watch the **verified/unverified** column. A sudden flood of unverified P1s from
  unknown ids in one area is what a denial-of-service attempt looks like.

### Afterwards

* Export incidents: `GET /export/incidents.csv`.
* Export the audit log: `GET /audit`.
* Apply retention deliberately if the incident's data should not be kept for the
  default period.

---

## 5. Upgrading

The protocol version nibble changes only for a breaking change. Within version
1, a gateway and a handset at different releases interoperate.

For a breaking change: upgrade gateways first — they are fewer and they are the
ones that talk to everything. A version-2 handset talking to a version-1 gateway
gets its frames rejected cleanly rather than mis-parsed, which is the intended
failure mode.

---

## 6. What this platform is not, yet

Say this to whoever is deciding to deploy it.

1. **The coverage model is "around a support post", not "across a
   neighbourhood".** A handset talking to a companion radio works on both
   platforms. Handset-to-handset relaying does *not* work between a
   backgrounded iOS device and an Android one — the operating systems prevent
   it, not this code (`docs/research/PHASE0-DECISIONS.md` §1.3). So plan
   coverage as the radius around each post that has a radio, with phone-to-phone
   relaying as reinforcement where the platform mix allows it. The simulator's
   71% delivery figure assumes a working phone mesh and is therefore an upper
   bound; measure the real discovery matrix before promising coverage to
   anyone. See `docs/testing/TESTPLAN.md` §7.

2. **It has not been tested against real MeshCore hardware.** The adapter is
   written from the published specification and tested against a simulator built
   from the same specification. That validates the codec against the *document*.
   Phase 5 is the field test, and it is not optional before operational use.
3. **AirLink is not integrated.** No public interface exists. Phone-to-phone uses
   this project's own Bluetooth link; the MeshCore side is real and documented.
4. **It is not a replacement for 112.** It is what exists when 112 cannot be
   reached. Any deployment must say so, loudly, in the app and in the material
   given to citizens.
5. **Per-person accountability is limited.** API tokens are per role, not per
   person. The audit log records the actor a client claims. Per-person tokens
   need key distribution, which needs the online authority an offline system
   does not have.
6. **Metadata is not private.** Anyone with a radio in range learns the shape of
   an incident even without reading a payload. This was traded deliberately for
   the ability of any passing handset to carry a stranger's call for help.
   Whoever signs off on deployment needs to know that.
