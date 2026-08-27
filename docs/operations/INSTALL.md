# Installation guide

Three things can be installed independently: the gateway, the mobile app, and
the development environment.

---

## 1. Gateway on a Raspberry Pi 5

### What you need

* Raspberry Pi 5 (4 GB is plenty) with Raspberry Pi OS Bookworm 64-bit
* A microSD card or, preferably, an NVMe drive — SD cards fail under sustained
  writes and a gateway writes to a database continuously
* A MeshCore companion radio (Heltec V3, RAK4631 or similar) over USB
* A power supply that will survive the incident: a UPS hat or a battery bank

### Install

```bash
sudo apt update && sudo apt install -y docker.io docker-compose-plugin git
sudo usermod -aG docker "$USER"   # log out and back in

git clone https://github.com/<your-org>/remp.git
cd remp/apps/gateway

cp .env.example .env
```

Fill in `.env`. **Both of the first two are mandatory** — the gateway refuses to
be useful without them rather than running in a state that only looks
configured:

```bash
# Generate real values, do not invent them:
openssl rand -base64 32   # REMP_KEYSTORE_PASSPHRASE
openssl rand -hex 32      # REMP_API_TOKEN
```

```bash
docker compose up -d
docker compose logs -f
```

Open `http://<pi-address>:8080/`.

### Check the radio is attached

```bash
ls -l /dev/ttyUSB*                  # or /dev/ttyACM*
sudo usermod -aG dialout "$USER"    # if permission is denied
```

Set `REMP_MESHCORE_LINK` to match:

| Attachment | Value |
|---|---|
| USB radio | `serial:/dev/ttyUSB0` |
| Radio paired over Bluetooth | `ble:AA:BB:CC:DD:EE:FF` |
| Wi-Fi Unified Companion | `tcp:192.168.4.1:5000` |
| No radio — rehearsal only | `sim` |

With `sim`, the dashboard warns that no LoRa traffic is being sent or received.
That warning is deliberate: a rehearsal that looks like a live system is how a
post ends up believing it has coverage it does not have.

### Without Docker

```bash
sudo apt install -y python3-pip python3-venv
python3 -m venv /opt/remp-venv
/opt/remp-venv/bin/pip install -r requirements-dev.txt
sudo cp docs/operations/remp-gateway.service /etc/systemd/system/
sudo systemctl enable --now remp-gateway
```

---

## 2. Mobile application

### Building from source

```bash
# Flutter 3.24 or later
flutter --version

cd apps/mobile
flutter pub get

# Verify the protocol port before building anything
cd packages/remp && dart test && cd ..

flutter build apk --release             # Android
flutter build ios --release             # iOS, needs Xcode and a signing identity
```

Artifacts:
* `build/app/outputs/flutter-apk/app-release.apk`
* `build/ios/iphoneos/Runner.app`

### Android install

```bash
adb install -r build/app/outputs/flutter-apk/app-release.apk
```

For a pilot, distribute the APK directly or through an MDM. Play Store
distribution needs a privacy policy covering Bluetooth and location — both are
used, and the app is explicit about why in its permission strings.

### iOS install

TestFlight for a pilot; ad-hoc provisioning for a small deployment. Note that
**iOS background BLE has a caveat** worth telling users about: a backgrounded
iOS app moves its service UUIDs into the advertisement overflow area, where an
Android device cannot see them. Two backgrounded iPhones still find each other.
See `docs/research/PHASE0-DECISIONS.md` §1.3.

### Permissions the app will ask for

| Permission | When | Why |
|---|---|---|
| Bluetooth | First launch | The only way messages travel |
| Location | When a report is started, not at launch | Attached to the report so responders know where to go |
| Notifications (Android) | First launch | The persistent relay notification |

The app deliberately does **not** request internet access on Android — there is
no `INTERNET` permission in the manifest. That is the strongest available
statement that nothing here reaches a cloud service.

---

## 3. Offline maps

The app and dashboard render from a locally stored MBTiles pack. Without one
they still plot positions on a plain background rather than showing an error,
because a map with no tiles is more useful than a failure message when someone
is working out which way the support post is.

```bash
# Build a pack for your region from OpenStreetMap data, e.g. with tilemaker
# or by downloading a regional extract. Then:
adb push nederland-z10-z16.mbtiles /sdcard/Android/data/nl.remp.app/files/maps/
```

Gateway: put the `.mbtiles` file in the data directory and restart.

Zoom 10–16 for a province is typically 200–800 MB. Zoom 17+ triples it for
detail that rarely matters at incident scale.

---

## 4. Development environment

```bash
git clone https://github.com/<your-org>/remp.git && cd remp

python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -q                       # 338 tests

cd apps/mobile/packages/remp
dart pub get && dart test                 # 62 tests
cd ../../../..

python tools/demo_scenario.py             # the full scenario
python -m remp_simulator --scenario smoke # the simulator
```

Before committing a protocol change:

```bash
python tools/generate_vectors.py
# Expect BOTH suites to fail until BOTH codecs agree. That is the point.
```

---

## 5. Verifying an installation

```bash
curl http://localhost:8080/health
```

```json
{"status": "ok", "online": true, "transports": {"meshcore-ble": "CONNECTED"}}
```

`"online": false` means no transport can carry a frame. Check, in order:

1. Is the radio attached? `ls /dev/ttyUSB*`
2. Is `REMP_MESHCORE_LINK` right? `docker compose logs | grep -i meshcore`
3. Does the radio have a free channel slot? The gateway needs one for the REMP
   channel and logs "no MeshCore channel slot available" if all eight are taken.
4. Is the radio's firmware recent enough? `/network/status` reports the
   negotiated protocol version; `CMD_SEND_CHANNEL_DATA` needs a firmware that
   supports `GRP_DATA` datagrams.

Then send a test message:

```bash
curl -X POST http://localhost:8080/messages \
  -H "Authorization: Bearer $REMP_API_TOKEN" \
  -H "X-REMP-Role: operator" -H "Content-Type: application/json" \
  -d '{"text":"installatietest","priority":"P4","category":"COMMUNICATION"}'
```

The response includes the routing plan, which shows which transports were
considered and why each was chosen or rejected.
