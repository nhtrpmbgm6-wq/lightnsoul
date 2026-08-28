# Bringing up a MeshCore radio

The first hour with real hardware, in order. Each stage answers one question
and leaves the next stage with one unknown instead of several.

```bash
python tools/meshcore_bringup.py <link>
```

Exit code 0 means the radio is usable for a REMP test. Anything else means the
tool found something specific, and says what.

Everything here was checked against the MeshCore firmware source rather than
the companion-protocol document. Where the two disagree, this page follows the
source and says so — the document describes a baseline, and the radio in front
of you may be built differently.

---

## Stage 0 — Prove the tool before blaming the radio

Ten seconds, no hardware:

```bash
python tools/meshcore_bringup.py sim
```

```
1. Connecting to sim:bench
  ok    connected and the radio answered APP_START and DEVICE_QUERY

2. What the radio says it is
        model              Simulated MeshCore
        firmware           v1.16.0
        protocol version   10
        channel slots      8
        contact slots      100
        BLE pin            123456
  ok    protocol version 10 is recent enough

3. Battery and storage
        4050 mV  (~83%)
        storage 128 / 4096 kB

4. Channel table
        0: public
  ok    slot 1 is free for the REMP channel

Summary
        commands_sent        20
        command_timeouts     0
        device_errors        0
        frames_received      20
        unparsable_frames    0

Bring-up passed. This radio is usable for a REMP test.
```

That is the shape of a good run. If a real radio does not produce something
that looks like this, the difference is the finding.

---

## Stage 1 — Know which firmware is on the radio

A MeshCore radio can be flashed as a repeater, a room server or a **companion
radio**. Only the companion builds speak the protocol this platform uses. A
repeater will connect to nothing and give you no clear reason why.

The companion firmware comes in two builds, and **they are mutually
exclusive**. From `variants/t1000-e/platformio.ini` in the firmware source:

| Build | Transport | Relevant flags |
|---|---|---|
| `t1000e_companion_radio_usb` | USB serial only | `ENABLE_USB_INTERFACE` |
| `t1000e_companion_radio_ble` | Bluetooth only | `BLE_PIN_CODE=123456`, `ADVERT_NAME="@@MAC"` |

The BLE build does **not** define `ENABLE_USB_INTERFACE`, and the base
`[t1000-e]` section does not define it either. So a radio flashed for BLE
offers no serial companion interface: `serial:/dev/ttyACM0` will not work
against it, no matter which cable you use. Pick the build that matches how you
intend to attach it.

If the radio is already paired with the MeshCore phone app and working, it is a
companion build — start at stage 2.

### SenseCAP T1000-E specifics

Both companion builds set:

* `MAX_GROUP_CHANNELS=40` — **not the 8 the companion document describes.** Our
  adapter reads the real figure from `DEVICE_INFO` rather than assuming; an
  implementation that hard-codes 0–7 silently refuses 32 usable slots.
* `MAX_CONTACTS=350`, `OFFLINE_QUEUE_SIZE=256`
* `LORA_TX_POWER=22` (22 dBm) and `ENV_INCLUDE_GPS=1` — the T1000-E has a GPS
  receiver, so it can supply the position field a P1 report carries.

The BLE build's `BLE_PIN_CODE=123456` is the pairing PIN. It is a compile-time
constant in a public repository, so treat it as a convenience, not a control:
anyone within Bluetooth range knows it. The confidentiality of REMP traffic
rests on the payload encryption, never on the BLE pairing.

### Flashing

Two routes are documented upstream. Both start at the MeshCore flasher,
<https://flasher.meshcore.io> (also linked as `meshcore.io/flasher`), which
lists the T1000-E and offers the companion, repeater and room-server builds.

**From a browser**, over USB: pick the device, choose the companion build, and
flash. The same page has `Enter DFU mode` and `Erase Flash` for a device that
has stopped responding.

**From a shell**, which is the route to use on a Pi. The T1000-E is an nRF
device, so it takes the **ZIP** package and `adafruit-nrfutil`, not a `.bin`:

```bash
pip install adafruit-nrfutil --break-system-packages
adafruit-nrfutil --verbose dfu serial \
  --package <device>_companion_radio_usb-<version>.zip \
  -p /dev/ttyACM0 -b 115200 --singlebank --touch 1200
```

After reflashing the BLE build, remove the old pairing in the operating
system's Bluetooth settings before pairing again — the pairing database does
not survive a merged flash.

If you build from source instead, `create-uf2.py` in the firmware repository
converts the PlatformIO output to UF2.

---

## Stage 2 — Connect and identify

**Start over USB if you have the USB build.** Serial is one unknown; BLE is
two, because a pairing problem and a protocol problem look identical from here.

```bash
ls -l /dev/ttyACM*                  # the T1000-E enumerates as ttyACM
sudo usermod -aG dialout "$USER"    # then log out and back in
python tools/meshcore_bringup.py serial:/dev/ttyACM0
```

Over Bluetooth instead — **close the MeshCore phone app first**, a companion
radio serves one client at a time:

```bash
python tools/meshcore_bringup.py ble:FE:01:81:F4:0E:12
```

The address is on the device label, and the BLE build advertises with the MAC
in its name (`ADVERT_NAME="@@MAC"`), so it is also visible from any scanner.

### What to look for

* **`protocol version`** — this is the answer to "is this radio recent enough".
  Below 3, `CMD_SEND_CHANNEL_DATA` (0x3E) is absent and REMP has nothing to
  ride on; the tool fails the run and tells you to reflash.
* **`channel slots`** — 40 on a T1000-E companion build. If you see 8 here on a
  T1000-E, you are talking to something other than the companion firmware.
* **`slot N is free`** — REMP needs one channel slot. If every slot is taken,
  free one in the MeshCore app.

A failure at this stage prints the four things worth checking, in the order
worth checking them. Add `--verbose` to see the adapter's own log as well.

---

## Stage 3 — Transmit

```bash
python tools/meshcore_bringup.py serial:/dev/ttyACM0 --send-test
```

```
5. Transmitting
  ok    created channel 1 'REMP'
  ok    the radio accepted a 64-byte REMP datagram
```

This creates a channel named `REMP` in the first free slot and puts one
REMP-sized datagram through `CMD_SEND_CHANNEL_DATA`. It proves the firmware
accepts our datagrams at our size and data type.

**Accepted is not transmitted.** The radio acknowledging the command tells you
the command was understood, not that the packet reached the air. Stage 4 is
what proves that.

---

## Stage 4 — Two radios, and the first real proof

Everything up to here can pass with the antenna unscrewed. This stage cannot.

With a second MeshCore node in range — a second radio, or a phone running the
MeshCore app with its own radio, joined to the same channel:

```bash
python tools/meshcore_bringup.py serial:/dev/ttyACM0 --listen 120
```

```
6. Listening for 120.0s
  Anything below came off the air from real firmware.
  <- ChannelData
  <- push 0x80
  ok    2 event(s) received
  ok    every frame the radio sent was understood
```

The middle lines vary with what is in range and are not something to match
against. A named type (`ChannelData`) is a frame we parsed into a structure; a
`push 0x..` line is a push code we recognise but do not decode further — an
advertisement, in the case of `0x80`.

The line that matters is the last one. `unparsable_frames` above zero means the
firmware sent something our decoder does not understand — report the bytes,
because that is a gap in the adapter, not a fault on the bench. This is exactly
how the ten missing push codes were found when the firmware source was first
cross-checked against our implementation.

`nothing heard` is a warning, not a failure: it is the expected result with no
other node in range.

---

## Stage 5 — Measure the duty cycle

```bash
python tools/meshcore_bringup.py serial:/dev/ttyACM0 --duty-cycle 30
```

```
        achieved rate: N datagrams/minute
```

**Do this before trusting any simulation result.** The simulator assumes 12
datagrams per minute, and that assumption is what makes priority binding: every
delivery figure in the test plan is downstream of it. Put the measured number
into `Impairments.lora_units_per_minute` and re-run the reference scenario.

Two cautions on the number. It measures what the radio *accepts*, which is an
upper bound on what it puts on air. And it is a bench figure: legal duty-cycle
limits in the 868 MHz band, and the airtime of your actual spreading factor,
will both be stricter than what the radio will let you queue.

---

## Stage 6 — Hand the radio to the gateway

The bring-up tool and the gateway take the same link syntax, so a link string
that passed bring-up can be pasted straight into the gateway configuration:

```bash
REMP_MESHCORE_LINK=serial:/dev/ttyACM0 docker compose up -d
docker compose logs -f | grep -i meshcore
```

Only one process can hold a companion radio, so **stop the bring-up tool
first** — and note that this is also why the gateway and the MeshCore phone app
cannot share one radio. A post that needs both needs two.

See [INSTALL.md](INSTALL.md) for the rest of the gateway configuration.

---

## When it goes wrong

| Symptom | Most likely cause |
|---|---|
| `could not complete the start-up sequence` | Another client holds the radio. Close the phone app. |
| `cannot open /dev/ttyACM0` — no such file | BLE firmware, which offers no serial interface (stage 1) |
| `cannot open /dev/ttyACM0` — permission denied | Not in the `dialout` group; the change needs a re-login |
| Connects, but `protocol version` below 3 | Firmware too old for `CMD_SEND_CHANNEL_DATA`; reflash |
| Connects, but 8 channel slots on a T1000-E | Not the companion build |
| BLE never connects | Pair first at OS level; the companion build's PIN is `123456` |
| `all N channel slots are in use` | Free a slot in the MeshCore app |
| `unparsable frame(s)` | A gap in our decoder. Capture the bytes and report them. |
| `command_timeouts` above zero | Cable, range, or a radio busy transmitting. Retry before concluding. |

---

## What a passed bring-up does and does not prove

**Proved:** the firmware is a companion build recent enough to carry REMP; our
adapter completes the documented start-up sequence against real firmware; the
radio accepts REMP-sized datagrams at our data type; our decoder understands
everything this firmware sends; and there is a free channel slot.

**Not proved:** that packets reach another node (stage 4), that they reach it at
useful range, or that the achieved rate survives legal duty-cycle limits
(stage 5). Bring-up is the gate before a field test, not a substitute for one.

The one thing bring-up can never cover is AirLink. No public interface exists,
so no bench test of it is possible; see
[AIRLINK-READINESS.md](../architecture/AIRLINK-READINESS.md).
