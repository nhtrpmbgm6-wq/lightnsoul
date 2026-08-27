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
    "MAX_CHANNEL_DATA_LENGTH",
    "RX_CHARACTERISTIC_UUID",
    "SERVICE_UUID",
    "TX_CHARACTERISTIC_UUID",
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
    "MeshCoreBLETransport",
    "MeshCoreDeviceError",
    "MeshCoreProtocolError",
    "RawResponse",
    "Response",
    "SerialCompanionLink",
    "SerialFrameDecoder",
    "SimulatedCompanionLink",
    "TcpCompanionLink",
    "encode_serial_frame",
    "parse_response",
]
