"""What AirLink is, what is public about it, and what this adapter can do.

Status as of 2026-08-27
-----------------------
**AirLink is NOT YET PUBLICLY IMPLEMENTABLE by third parties.**

AirLink is a feature of MeshOS, the official MeshCore companion application.
It lets nearby phones running MeshOS exchange messages over Bluetooth with no
internet, cellular or Wi-Fi, and - with AirLink Bridging, introduced in the
MeshCore v1.16 release - relays that local Bluetooth mesh both ways to a LoRa
MeshCore network through a supported companion device.

What is public:

* The *existence and behaviour* of the feature, from the MeshCore project's own
  release notes and site.
* The MeshCore Companion Protocol, which is fully specified and is what this
  platform uses for the LoRa side (see ``packages/meshcore-adapter``).
* MeshCore firmware itself, MIT licensed.

What is **not** public, and is therefore not implemented against:

* Any AirLink SDK, library or public API for third-party applications.
* The BLE service and characteristic UUIDs AirLink uses between phones.
* AirLink's on-air packet format, addressing, or mesh routing rules.
* The AirLink Bridge control interface.
* MeshOS itself is distributed as a binary APK; it is not open source.

Consequences for this platform
------------------------------
Guessing at any of the above would produce code that cannot work and that
would silently break the moment the real interface appeared.  So instead:

1. Every citizen-to-citizen bearer sits behind ``TransportProvider``, and
   nothing above that layer knows AirLink exists.
2. :class:`~airlink_adapter.transport.AirLinkTransport` is a real provider that
   reports :data:`~transport_core.TransportStatus.UNAVAILABLE` on any platform
   where no AirLink backend is present, and says why.
3. :class:`~airlink_adapter.simulator.SimulatedAirLinkBackend` provides a
   behavioural stand-in - BLE-range mesh with the impairments a phone mesh
   actually has - so that everything above the transport can be built, tested
   and demonstrated today.
4. :class:`~airlink_adapter.transport.AirLinkBackend` is the single, small
   interface that a future real AirLink integration has to satisfy.  It is
   deliberately narrower than ``TransportProvider``: five methods.

When a public AirLink interface ships, the work is to write one
:class:`AirLinkBackend` implementation.  Nothing else in this repository has to
change.  ``docs/research/PHASE0-DECISIONS.md`` records this in full, and
``docs/architecture/AIRLINK-READINESS.md`` is the checklist for that day.

Interim fallback that *does* work today
---------------------------------------
Phone-to-phone messaging without AirLink is still possible over
:class:`~transport_core.ip.IPTransport` in LAN mode (Wi-Fi Direct or a hotspot
island) and, where the platform allows it, a direct BLE GATT link between two
handsets running this app - a bearer this project controls end to end.  That is
what ``LocalBluetoothTransport`` is for; it is a peer-to-peer link between two
copies of *this* application, not an attempt to join AirLink's mesh.
"""

from __future__ import annotations

import dataclasses
import enum


class AirLinkCapability(enum.StrEnum):
    """Individual AirLink capabilities and whether each can be used today."""

    PHONE_MESH = "phone-to-phone Bluetooth mesh"
    BRIDGE_TO_MESHCORE = "AirLink Bridge to a MeshCore LoRa network"
    PROFILE_EXCHANGE = "profile/identity exchange between nearby phones"
    BACKGROUND_OPERATION = "message relay while the app is backgrounded"


@dataclasses.dataclass(frozen=True, slots=True)
class CapabilityStatus:
    """Whether a capability is implementable, and on what evidence."""

    capability: AirLinkCapability
    publicly_implementable: bool
    substitute: str
    """What this platform does instead, today."""
    evidence: str
    """Where the assessment comes from."""


#: The capability assessment, kept in code so it can be surfaced in the
#: gateway's ``/network/status`` response and on the dashboard.  An operator
#: planning a deployment must be able to see which parts of the stack are real
#: and which are stand-ins, without reading the source.
CAPABILITY_MATRIX: tuple[CapabilityStatus, ...] = (
    CapabilityStatus(
        capability=AirLinkCapability.PHONE_MESH,
        publicly_implementable=False,
        substitute=(
            "SimulatedAirLinkBackend for development and demonstration; "
            "LocalBluetoothTransport (a REMP-native BLE GATT link between two "
            "copies of this app) and IPTransport in LAN mode in the field"
        ),
        evidence=(
            "No AirLink SDK, library, BLE profile or packet format is published "
            "by the MeshCore project; MeshOS ships as a binary APK"
        ),
    ),
    CapabilityStatus(
        capability=AirLinkCapability.BRIDGE_TO_MESHCORE,
        publicly_implementable=False,
        substitute=(
            "MeshCoreBLETransport: this app attaches directly to a MeshCore "
            "companion radio over the published Companion Protocol and sends "
            "GRP_DATA datagrams, which reaches the same LoRa mesh an AirLink "
            "Bridge would have relayed into"
        ),
        evidence=(
            "AirLink Bridging is announced in the MeshCore v1.16 release notes; "
            "no control interface for it is documented"
        ),
    ),
    CapabilityStatus(
        capability=AirLinkCapability.PROFILE_EXCHANGE,
        publicly_implementable=False,
        substitute="REMP IDENTITY frames, which carry the Ed25519 public key and display name",
        evidence="Announced as a MeshOS feature; no interface published",
    ),
    CapabilityStatus(
        capability=AirLinkCapability.BACKGROUND_OPERATION,
        publicly_implementable=False,
        substitute=(
            "Platform-native background BLE in this app: CoreBluetooth state "
            "restoration on iOS and a foreground service on Android"
        ),
        evidence="Not documented for AirLink; the substitute is under this project's control",
    ),
)


def capability_report() -> list[dict[str, object]]:
    """Serialisable capability matrix, for the API and the dashboard."""
    return [
        {
            "capability": str(status.capability),
            "publicly_implementable": status.publicly_implementable,
            "substitute": status.substitute,
            "evidence": status.evidence,
        }
        for status in CAPABILITY_MATRIX
    ]


#: One-line summary shown wherever the platform reports its own readiness.
AIRLINK_STATUS_SUMMARY = (
    "NOT YET PUBLICLY IMPLEMENTABLE - no third-party AirLink interface is "
    "published. REMP reaches the same MeshCore LoRa network directly via the "
    "documented Companion Protocol; phone-to-phone uses REMP-native bearers."
)
