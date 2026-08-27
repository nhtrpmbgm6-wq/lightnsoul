# AirLink readiness checklist

What to do on the day MeshCore publishes a third-party AirLink interface.

## Current state

`AirLinkTransport` is a real `TransportProvider` already wired into the mobile
app, the gateway and the simulator. What it delegates to is an `AirLinkBackend`:

```python
class AirLinkBackend(abc.ABC):
    async def start(self, on_inbound: InboundCallback) -> bool: ...
    async def stop(self) -> None: ...
    async def broadcast(self, unit: bytes) -> bool: ...
    async def peers(self) -> list[PeerRef]: ...
    def health(self) -> dict[str, object]: ...
```

Five methods. Today there are two implementations: `NullAirLinkBackend`, which
reports unavailable with a reason, and `SimulatedAirLinkBackend`, which models
the properties of a phone mesh for development.

## The work

1. **Re-verify the assessment.** Check `meshcore.co.uk`, `docs.meshcore.io` and
   the `meshcore-dev` repositories for a published AirLink SDK, BLE profile or
   packet format. Update `airlink_adapter/availability.py`, whose capability
   matrix carries the evidence for each line and is served by the gateway's
   `/network/status` and shown in the app.
2. **Check the licence** of whatever is published. MeshCore firmware is MIT;
   MeshOS is not open source, and an SDK might carry different terms.
3. **Write one `AirLinkBackend`.** Nothing else changes.
4. **Update the MTU** if AirLink's is not the conservative 200 bytes assumed.
   `DEFAULT_AIRLINK_MTU` is the single place.
5. **Set `trust_level` honestly.** It is 1 today (an open medium anyone can
   join). Raise it only if AirLink authenticates its peers, and even then a REMP
   signature is still verified — no bearer is ever trusted.
6. **Delete nothing.** Keep `SimulatedAirLinkBackend`: the tests and the
   simulator depend on it, and it stays the way to exercise the mesh without
   hardware.

## What will not need to change

* The REMP wire format, both codecs, and the golden vectors.
* The routing engine, outbox, receive pipeline and every policy.
* The gateway, its database, its API and the dashboard.
* The mobile UI.
* Every test except the AirLink adapter's own.

## What to watch for

* **A different addressing model.** If AirLink exposes peer identifiers that are
  not REMP node ids, they belong in `PeerRef.address` with the node id learned
  from IDENTITY frames as it is today. Do not conflate the two.
* **A smaller MTU than 200 bytes.** Fragmentation already handles it, but check
  that a signed P1 with a position still fits one unit; if not, the sizing
  argument in `docs/protocol/REMP-v1.md` §1 needs revisiting.
* **Background limits.** If AirLink relaying requires the MeshOS app to be
  running, that is a dependency worth stating plainly rather than absorbing
  silently.
