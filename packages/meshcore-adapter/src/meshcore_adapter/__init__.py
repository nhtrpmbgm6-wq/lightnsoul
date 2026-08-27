"""MeshCore Companion Protocol adapter for REMP.

Implemented strictly against the published specification; see
:mod:`meshcore_adapter.protocol` for the provenance of every constant.
"""

from __future__ import annotations

from .companion import CompanionClient
from .link import (
    BleCompanionLink,
    CompanionLink,
    CompanionLinkError,
    SerialCompanionLink,
    SimulatedCompanionLink,
    TcpCompanionLink,
)
from .protocol import (
    MAX_CHANNEL_DATA_LENGTH,
    RX_CHARACTERISTIC_UUID,
    SERVICE_UUID,
    TX_CHARACTERISTIC_UUID,
    BatteryInfo,
    ChannelData,
    ChannelInfo,
    ChannelMessage,
    Command,
    ContactMessage,
    DeviceInfo,
    ErrorCode,
    MeshCoreDeviceError,
    MeshCoreProtocolError,
    RawResponse,
    Response,
    SerialFrameDecoder,
    encode_serial_frame,
    parse_response,
)
from .transport import MeshCoreBLETransport

__all__ = [
    "BatteryInfo",
    "BleCompanionLink",
    "ChannelData",
    "ChannelInfo",
    "ChannelMessage",
    "Command",
    "CompanionClient",
    "CompanionLink",
    "CompanionLinkError",
    "ContactMessage",
    "DeviceInfo",
    "ErrorCode",
    "MAX_CHANNEL_DATA_LENGTH",
    "MeshCoreBLETransport",
    "MeshCoreDeviceError",
    "MeshCoreProtocolError",
    "RX_CHARACTERISTIC_UUID",
    "RawResponse",
    "Response",
    "SERVICE_UUID",
    "SerialCompanionLink",
    "SerialFrameDecoder",
    "SimulatedCompanionLink",
    "TX_CHARACTERISTIC_UUID",
    "TcpCompanionLink",
    "encode_serial_frame",
    "parse_response",
]
