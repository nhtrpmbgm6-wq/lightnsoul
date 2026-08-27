"""AirLink abstraction for REMP.

AirLink has no public third-party interface today; see
:mod:`airlink_adapter.availability` for the full assessment and what this
platform does instead.
"""

from __future__ import annotations

from .availability import (
    AIRLINK_STATUS_SUMMARY,
    CAPABILITY_MATRIX,
    AirLinkCapability,
    CapabilityStatus,
    capability_report,
)
from .simulator import AirLinkMeshSimulator, SimulatedAirLinkBackend, SimulatedPhone
from .transport import (
    DEFAULT_AIRLINK_MTU,
    AirLinkBackend,
    AirLinkTransport,
    NullAirLinkBackend,
)

__all__ = [
    "AIRLINK_STATUS_SUMMARY",
    "AirLinkBackend",
    "AirLinkCapability",
    "AirLinkMeshSimulator",
    "AirLinkTransport",
    "CAPABILITY_MATRIX",
    "CapabilityStatus",
    "DEFAULT_AIRLINK_MTU",
    "NullAirLinkBackend",
    "SimulatedAirLinkBackend",
    "SimulatedPhone",
    "capability_report",
]
