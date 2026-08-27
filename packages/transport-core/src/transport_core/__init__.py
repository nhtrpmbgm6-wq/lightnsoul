"""Transport abstraction layer for REMP."""

from __future__ import annotations

from .fragmentation import (
    FRAGMENT_HEADER_SIZE,
    MAX_FRAGMENTS,
    Reassembler,
    fragment,
    group_id_for,
    is_fragment,
)
from .ip import DEFAULT_TCP_PORT, DEFAULT_UDP_PORT, IPMode, IPTransport
from .mock import LoopbackTransport, MediumConditions, MockTransport, VirtualMedium
from .provider import TransportProvider, TransportUnavailable
from .registry import TransportRegistry
from .types import (
    EnergyCost,
    FrameTooLargeForTransport,
    InboundFrame,
    NotConnectedError,
    PeerRef,
    Reachability,
    TransportCapabilities,
    TransportError,
    TransportKind,
    TransportMetrics,
    TransportStatus,
)

__all__ = [
    "DEFAULT_TCP_PORT",
    "DEFAULT_UDP_PORT",
    "EnergyCost",
    "FRAGMENT_HEADER_SIZE",
    "FrameTooLargeForTransport",
    "IPMode",
    "IPTransport",
    "InboundFrame",
    "LoopbackTransport",
    "MAX_FRAGMENTS",
    "MediumConditions",
    "MockTransport",
    "NotConnectedError",
    "PeerRef",
    "Reachability",
    "Reassembler",
    "TransportCapabilities",
    "TransportError",
    "TransportKind",
    "TransportMetrics",
    "TransportProvider",
    "TransportRegistry",
    "TransportStatus",
    "TransportUnavailable",
    "VirtualMedium",
    "fragment",
    "group_id_for",
    "is_fragment",
]
