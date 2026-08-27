"""Fixtures shared by the routing-engine test modules."""

from __future__ import annotations

import pytest
from remp_crypto import DeviceIdentity
from transport_core import VirtualMedium


@pytest.fixture
def medium() -> VirtualMedium:
    return VirtualMedium(seed=1234)


@pytest.fixture
def identity() -> DeviceIdentity:
    return DeviceIdentity.generate()
