"""Gateway configuration.

Everything is settable from the environment so the Docker image needs no
bind-mounted config file, and every default is chosen to work on an isolated
machine with no internet.
"""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    return default if value is None else value.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    try:
        return default if value is None else int(value)
    except ValueError:
        return default


@dataclasses.dataclass(slots=True)
class GatewayConfig:
    """Runtime configuration for one gateway instance."""

    node_name: str = "noodsteunpunt"
    data_dir: Path = Path("/var/lib/remp")
    """Everything persistent lives here: database, key store, tile packs."""

    host: str = "0.0.0.0"
    port: int = 8080

    keystore_passphrase: str = ""
    """Unlocks the key store.  Read from REMP_KEYSTORE_PASSPHRASE or a systemd
    credential; an empty value makes the gateway generate an ephemeral identity
    and warn loudly, because an identity that changes on every restart makes
    every peer treat this gateway as a new, unknown node."""

    api_token: str = ""
    """Bearer token for write operations.  Empty means the API is read-only for
    unauthenticated callers and write endpoints are refused entirely, rather
    than silently open - a dashboard on an open field network is not a place to
    default to trust."""

    # --- transports ---
    enable_meshcore: bool = True
    meshcore_link: str = ""
    """``ble:<address>``, ``serial:/dev/ttyUSB0``, ``tcp:host:port`` or
    ``sim`` for the in-process simulated radio."""
    meshcore_channel: str = "REMP"

    enable_ip: bool = True
    ip_udp_port: int = 47653

    enable_airlink: bool = False
    """AirLink has no public interface; enabling this yields the simulated
    backend, which is for demonstrations only."""

    # --- behaviour ---
    relay_enabled: bool = True
    retention_days: int = 30
    """How long delivered and closed messages are kept before deletion."""
    audit_retention_days: int = 90
    outbox_tick_seconds: float = 5.0
    require_signatures: bool = True

    @classmethod
    def from_env(cls) -> GatewayConfig:
        return cls(
            node_name=os.environ.get("REMP_NODE_NAME", "noodsteunpunt"),
            data_dir=Path(os.environ.get("REMP_DATA_DIR", "/var/lib/remp")),
            host=os.environ.get("REMP_HOST", "0.0.0.0"),
            port=_env_int("REMP_PORT", 8080),
            keystore_passphrase=os.environ.get("REMP_KEYSTORE_PASSPHRASE", ""),
            api_token=os.environ.get("REMP_API_TOKEN", ""),
            enable_meshcore=_env_bool("REMP_ENABLE_MESHCORE", True),
            meshcore_link=os.environ.get("REMP_MESHCORE_LINK", ""),
            meshcore_channel=os.environ.get("REMP_MESHCORE_CHANNEL", "REMP"),
            enable_ip=_env_bool("REMP_ENABLE_IP", True),
            ip_udp_port=_env_int("REMP_IP_UDP_PORT", 47653),
            enable_airlink=_env_bool("REMP_ENABLE_AIRLINK", False),
            relay_enabled=_env_bool("REMP_RELAY", True),
            retention_days=_env_int("REMP_RETENTION_DAYS", 30),
            audit_retention_days=_env_int("REMP_AUDIT_RETENTION_DAYS", 90),
            require_signatures=_env_bool("REMP_REQUIRE_SIGNATURES", True),
        )

    @property
    def database_path(self) -> Path:
        return self.data_dir / "remp.sqlite3"

    @property
    def keystore_path(self) -> Path:
        return self.data_dir / "keystore.remp"

    def warnings(self) -> list[str]:
        """Operational warnings surfaced at start-up and on the dashboard."""
        issues = []
        if not self.keystore_passphrase:
            issues.append(
                "REMP_KEYSTORE_PASSPHRASE is not set: this gateway will generate a new "
                "identity on every restart and peers will not recognise it. Set a "
                "passphrase before any real deployment."
            )
        if not self.api_token:
            issues.append(
                "REMP_API_TOKEN is not set: write endpoints are disabled. Set a token "
                "to let operators acknowledge and forward messages."
            )
        if self.meshcore_link == "sim":
            issues.append(
                "MeshCore transport is running against the in-process simulator; no "
                "LoRa traffic is being sent or received."
            )
        if self.enable_airlink:
            issues.append(
                "AirLink is enabled with the simulated backend. AirLink has no public "
                "third-party interface; this is for demonstration only."
            )
        return issues
