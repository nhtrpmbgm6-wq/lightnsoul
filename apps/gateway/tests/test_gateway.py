"""Gateway tests: database, RBAC, service wiring and the HTTP/WebSocket API."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from remp import (
    AckKind,
    Category,
    EmergencyPayload,
    Flags,
    Frame,
    Location,
    MessageType,
    Priority,
    derive_message_id,
    short_id,
)
from remp_crypto import DeviceIdentity
from transport_core import InboundFrame, TransportKind

from gateway.api import create_app
from gateway.config import GatewayConfig
from gateway.db import Database, SealedStore
from gateway.rbac import (
    Permission,
    PermissionDenied,
    Role,
    has_permission,
    permissions_of,
    require,
)
from gateway.service import GatewayService

API_TOKEN = "test-token"


@pytest.fixture
def config(tmp_path: Path) -> GatewayConfig:
    return GatewayConfig(
        node_name="Teststeunpunt",
        data_dir=tmp_path,
        keystore_passphrase="test-passphrase",
        api_token=API_TOKEN,
        enable_meshcore=True,
        meshcore_link="sim",
        enable_ip=False,
        enable_airlink=False,
        outbox_tick_seconds=0.1,
    )


@pytest.fixture
async def service(config: GatewayConfig) -> AsyncIterator[GatewayService]:
    svc = GatewayService(config)
    await svc.start()
    try:
        yield svc
    finally:
        await svc.stop()


@pytest.fixture
def client(service: GatewayService) -> Iterator[TestClient]:
    with TestClient(create_app(service)) as test_client:
        yield test_client


def auth(role: Role = Role.OPERATOR) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {API_TOKEN}",
        "X-REMP-Role": role.value,
        "X-REMP-Actor": "tester",
    }


# ---------------------------------------------------------------- database ---


def test_sealed_store_round_trips(tmp_path: Path) -> None:
    sealed = SealedStore(b"\x01" * 32)
    blob = sealed.seal("patiënt met diabetes", "ROW1")
    assert blob is not None
    assert b"diabetes" not in blob
    assert sealed.open_text(blob, "ROW1") == "patiënt met diabetes"


def test_sealed_value_cannot_be_moved_to_another_row(tmp_path: Path) -> None:
    """Row binding stops an attacker swapping ciphertexts between records."""
    sealed = SealedStore(b"\x01" * 32)
    blob = sealed.seal("geheim", "ROW1")
    with pytest.raises(ValueError, match="failed authentication"):
        sealed.open(blob, "ROW2")


def test_sealed_value_cannot_be_opened_with_another_key() -> None:
    blob = SealedStore(b"\x01" * 32).seal("geheim", "ROW1")
    with pytest.raises(ValueError):
        SealedStore(b"\x02" * 32).open(blob, "ROW1")


def test_database_creates_every_required_table(tmp_path: Path) -> None:
    """Requirement 15 lists the tables; assert they all exist."""
    db = Database(tmp_path / "t.sqlite3", SealedStore(b"\x03" * 32))
    try:
        names = {
            row["name"]
            for row in db.query("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert {
            "devices",
            "identities",
            "messages",
            "message_status",
            "contacts",
            "routes",
            "gateways",
            "incidents",
            "locations",
            "audit_events",
            "settings",
            "keys",
        } <= names
    finally:
        db.close()


def test_retention_keeps_undelivered_messages(tmp_path: Path) -> None:
    """An old message still being retried is a live call for help, not litter."""
    db = Database(tmp_path / "t.sqlite3", SealedStore(b"\x04" * 32))
    try:
        old = time.time() - 100 * 86400
        for message_id, status in (("AAAA", "ACKNOWLEDGED"), ("BBBB", "QUEUED")):
            db.execute(
                "INSERT INTO messages (message_id, message_type, source_id, destination_id,"
                " priority, category, timestamp, received_at, frame) VALUES (?,0,'a','b',0,0,?,?,x'00')",
                (message_id, old, old),
            )
            db.execute(
                "INSERT INTO message_status (message_id, status, updated_at) VALUES (?,?,?)",
                (message_id, status, old),
            )
        removed = db.apply_retention(message_days=30, audit_days=90)
        assert removed["messages"] == 1
        remaining = {row["message_id"] for row in db.query("SELECT message_id FROM messages")}
        assert remaining == {"BBBB"}
    finally:
        db.close()


def test_transaction_rolls_back_on_failure(tmp_path: Path) -> None:
    db = Database(tmp_path / "t.sqlite3", SealedStore(b"\x05" * 32))
    try:
        with pytest.raises(RuntimeError):
            with db.transaction() as connection:
                connection.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES ('k','1',0)"
                )
                raise RuntimeError("boom")
        assert db.query("SELECT * FROM settings") == []
    finally:
        db.close()


# -------------------------------------------------------------------- rbac ---


def test_citizen_can_report_but_not_triage() -> None:
    assert has_permission(Role.CITIZEN, Permission.CREATE_MESSAGE)
    assert has_permission(Role.CITIZEN, Permission.READ_MESSAGES)
    assert not has_permission(Role.CITIZEN, Permission.CHANGE_PRIORITY)
    assert not has_permission(Role.CITIZEN, Permission.FORWARD_MESSAGE)


def test_volunteer_can_triage_and_forward() -> None:
    for permission in (
        Permission.ACK_MESSAGE,
        Permission.FORWARD_MESSAGE,
        Permission.ENRICH_MESSAGE,
        Permission.MERGE_INCIDENT,
        Permission.CHANGE_PRIORITY,
        Permission.CHANGE_STATUS,
    ):
        assert has_permission(Role.VOLUNTEER, permission)
    assert not has_permission(Role.VOLUNTEER, Permission.MANAGE_TRANSPORTS)


def test_operator_manages_transports_and_exports() -> None:
    for permission in (
        Permission.MANAGE_TRANSPORTS,
        Permission.EXPORT_DATA,
        Permission.ENROLL_IDENTITY,
        Permission.READ_AUDIT,
    ):
        assert has_permission(Role.OPERATOR, permission)
    assert not has_permission(Role.OPERATOR, Permission.CLOSE_INCIDENT)


def test_crisis_organisation_closes_incidents() -> None:
    for permission in (
        Permission.CLOSE_INCIDENT,
        Permission.ASSIGN_INCIDENT,
        Permission.CHANGE_STATUS,
        Permission.CHANGE_PRIORITY,
    ):
        assert has_permission(Role.CRISIS, permission)
    assert not has_permission(Role.CRISIS, Permission.MANAGE_TRANSPORTS)


def test_require_raises_with_a_useful_message() -> None:
    with pytest.raises(PermissionDenied, match="citizen.*messages:forward"):
        require(Role.CITIZEN, Permission.FORWARD_MESSAGE)


def test_every_role_can_read_and_report() -> None:
    """Nobody is ever locked out of asking for help."""
    for role in Role:
        assert has_permission(role, Permission.CREATE_MESSAGE)
        assert has_permission(role, Permission.READ_MESSAGES)


def test_wire_role_values_round_trip() -> None:
    for role in Role:
        assert Role.from_wire(role.wire_value) is role
    assert Role.from_wire(99) is Role.CITIZEN


def test_permissions_of_is_sorted_and_stringy() -> None:
    listed = permissions_of(Role.VOLUNTEER)
    assert listed == sorted(listed)
    assert all(isinstance(item, str) for item in listed)


# ----------------------------------------------------------------- service ---


async def test_service_has_a_stable_identity_across_restarts(config: GatewayConfig) -> None:
    first = GatewayService(config)
    node_id = first.identity.node_id
    await first.stop()
    second = GatewayService(config)
    try:
        assert second.identity.node_id == node_id
    finally:
        await second.stop()


async def test_service_registers_every_planned_transport(service: GatewayService) -> None:
    """An operator must see DARES and satellite listed as unavailable, not absent."""
    kinds = {p.capabilities.kind for p in service.registry.all_providers()}
    assert TransportKind.DARES in kinds
    assert TransportKind.SATELLITE in kinds
    assert TransportKind.MESHCORE_BLE in kinds
    assert TransportKind.AIRLINK in kinds


async def test_service_reports_airlink_as_unimplementable(service: GatewayService) -> None:
    status = service.network_status()
    airlink = status["airlink"]
    assert isinstance(airlink, dict)
    assert "NOT YET PUBLICLY IMPLEMENTABLE" in str(airlink["summary"])


def make_emergency(
    identity: DeviceIdentity, *, sequence: int = 1, request_ack: bool = True
) -> Frame:
    now = int(time.time())
    return identity.sign_frame(
        Frame(
            message_type=MessageType.EMERGENCY,
            message_id=derive_message_id(identity.node_id, sequence, now),
            source_id=identity.node_id,
            timestamp=now,
            priority=Priority.P1,
            category=Category.MEDICAL,
            sequence=sequence,
            location=Location(52.37021, 4.89516, 8.0),
            payload=EmergencyPayload(
                description="Beknelling onder puin", people_affected=2
            ).encode(),
            flags=Flags.RELAY_OK | (Flags.REQUEST_ACK if request_ack else Flags.NONE),
        )
    )


async def test_an_inbound_emergency_creates_an_incident(service: GatewayService) -> None:
    citizen = DeviceIdentity.generate()
    frame = make_emergency(citizen)
    await service.pipeline.process(
        InboundFrame(payload=frame.encode(), transport=TransportKind.MESHCORE_BLE)
    )

    incidents = service.repository.list_incidents()
    assert len(incidents) == 1
    incident = incidents[0]
    assert incident.priority == "P1"
    assert incident.category == "MEDICAL"
    assert incident.summary == "Beknelling onder puin"
    assert incident.latitude == pytest.approx(52.37021, abs=1e-4)
    assert incident.reporter_id == short_id(citizen.node_id)


async def test_a_p1_requesting_ack_is_acknowledged_immediately(
    service: GatewayService,
) -> None:
    """Step 9-10 of the demonstration: the gateway confirms receipt at once."""
    citizen = DeviceIdentity.generate()
    frame = make_emergency(citizen, request_ack=True)
    await service.pipeline.process(
        InboundFrame(payload=frame.encode(), transport=TransportKind.MESHCORE_BLE)
    )
    queued = [entry.frame for entry in service.message_store.all_entries()]
    acks = [f for f in queued if f.message_type is MessageType.ACK]
    assert acks, "the gateway did not queue an ACK for a P1 that asked for one"
    assert acks[0].destination_id == citizen.node_id
    assert acks[0].priority is Priority.P1  # an ACK inherits its subject's urgency


async def test_message_payloads_are_not_stored_in_the_clear(
    service: GatewayService, config: GatewayConfig
) -> None:
    citizen = DeviceIdentity.generate()
    await service.pipeline.process(
        InboundFrame(
            payload=make_emergency(citizen).encode(), transport=TransportKind.MESHCORE_BLE
        )
    )
    service.db.connection.commit()
    raw = config.database_path.read_bytes()
    assert b"Beknelling onder puin" not in raw


async def test_an_unverified_report_is_stored_and_flagged(service: GatewayService) -> None:
    """A stranger's call for help is kept; the dashboard shows it is unverified."""
    stranger = DeviceIdentity.generate()
    await service.pipeline.process(
        InboundFrame(
            payload=make_emergency(stranger).encode(), transport=TransportKind.MESHCORE_BLE
        )
    )
    messages = service.repository.list_messages(direction="IN")
    assert messages
    assert messages[0]["verified"] is False
    assert messages[0]["enrolled"] is False


async def test_an_enrolled_sender_is_recorded_as_verified(service: GatewayService) -> None:
    post = DeviceIdentity.generate()
    service.directory.enroll(post.public_key, "Steunpunt Noord")
    await service.pipeline.process(
        InboundFrame(
            payload=make_emergency(post).encode(), transport=TransportKind.MESHCORE_BLE
        )
    )
    # The gateway also queues its own ACK at the same P1 priority, so filter to
    # what actually came in off the radio.
    messages = service.repository.list_messages(direction="IN")
    assert messages[0]["verified"] is True
    assert messages[0]["enrolled"] is True


async def test_the_outbox_survives_a_restart(config: GatewayConfig) -> None:
    """Queued messages must still be there after a power cut."""
    first = GatewayService(config)
    frame = first.send_message(
        message_type=MessageType.TEXT,
        payload=b"nog niet verzonden",
        priority=Priority.P2,
        category=Category.OTHER,
    )
    await first.stop()

    second = GatewayService(config)
    try:
        restored = second.message_store.get(frame.message_id)
        assert restored is not None
        assert restored.frame == frame  # byte-identical, signature intact
    finally:
        await second.stop()


async def test_the_sequence_counter_does_not_rewind_after_a_restart(
    config: GatewayConfig,
) -> None:
    first = GatewayService(config)
    for _ in range(3):
        first.send_message(
            message_type=MessageType.TEXT,
            payload=b"x",
            priority=Priority.P4,
            category=Category.OTHER,
        )
    highest = first.sequence.value
    await first.stop()

    second = GatewayService(config)
    try:
        assert second.sequence.next() > highest
    finally:
        await second.stop()


async def test_forwarding_a_dead_frame_is_refused(service: GatewayService) -> None:
    citizen = DeviceIdentity.generate()
    now = int(time.time())
    frame = citizen.sign_frame(
        Frame(
            message_type=MessageType.TEXT,
            message_id=derive_message_id(citizen.node_id, 1, now),
            source_id=citizen.node_id,
            timestamp=now,
            priority=Priority.P3,
            sequence=1,
            ttl=0,
            payload=b"op",
        )
    )
    await service.pipeline.process(
        InboundFrame(payload=frame.encode(), transport=TransportKind.MESHCORE_BLE)
    )
    assert await service.forward(short_id(frame.message_id)) is None
    outcomes = [event["outcome"] for event in service.repository.list_audit()]
    assert "refused" in outcomes


# --------------------------------------------------------------------- api ---


def test_health_needs_no_authentication(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["node_name"] == "Teststeunpunt"


def test_network_status_lists_transports(client: TestClient) -> None:
    body = client.get("/network/status", headers={"X-REMP-Role": "operator"}).json()
    kinds = {t["kind"] for t in body["transports"]}
    assert "meshcore-ble" in kinds
    assert "dares" in kinds
    assert body["airlink"]["capabilities"]


def test_writes_require_a_token(client: TestClient) -> None:
    response = client.post("/messages", json={"text": "hallo"})
    assert response.status_code == 401


def test_writes_require_a_known_role(client: TestClient) -> None:
    response = client.post(
        "/messages",
        json={"text": "hallo"},
        headers={"Authorization": f"Bearer {API_TOKEN}", "X-REMP-Role": "wizard"},
    )
    assert response.status_code == 422


def test_a_citizen_may_not_forward(client: TestClient, service: GatewayService) -> None:
    response = client.post("/messages/AAAA/forward", headers=auth(Role.CITIZEN))
    assert response.status_code == 403
    body = response.json()
    assert body["required_permission"] == "messages:forward"
    assert "messages:read" in body["granted"]


def test_posting_a_message_returns_its_route_plan(client: TestClient) -> None:
    response = client.post(
        "/messages",
        json={
            "text": "Beknelling, twee personen",
            "priority": "P1",
            "category": "MEDICAL",
            "message_type": "EMERGENCY",
            "request_ack": True,
            "latitude": 52.37,
            "longitude": 4.89,
            "people_affected": 2,
        },
        headers=auth(Role.VOLUNTEER),
    )
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "QUEUED"
    assert body["route_plan"]["priority"] == "P1"
    assert body["route_plan"]["candidates"]


def test_posting_rejects_an_unknown_priority(client: TestClient) -> None:
    response = client.post(
        "/messages", json={"text": "x", "priority": "P9"}, headers=auth(Role.VOLUNTEER)
    )
    assert response.status_code == 422
    assert "expected one of" in response.json()["detail"]


def test_posting_rejects_a_malformed_destination(client: TestClient) -> None:
    response = client.post(
        "/messages",
        json={"text": "x", "destination": "not-hex"},
        headers=auth(Role.VOLUNTEER),
    )
    assert response.status_code == 422


def test_message_listing_filters_by_priority(
    client: TestClient, service: GatewayService
) -> None:
    citizen = DeviceIdentity.generate()
    asyncio.get_event_loop()
    for seq, priority in ((1, Priority.P1), (2, Priority.P4)):
        now = int(time.time())
        frame = citizen.sign_frame(
            Frame(
                message_type=MessageType.TEXT,
                message_id=derive_message_id(citizen.node_id, seq, now),
                source_id=citizen.node_id,
                timestamp=now,
                priority=priority,
                sequence=seq,
                payload=b"x",
            )
        )
        service.repository.record_inbound(
            frame, transport="mock", verified=False, enrolled=False
        )
    p1 = client.get(
        "/messages?priority=P1&direction=IN", headers={"X-REMP-Role": "operator"}
    ).json()
    assert len(p1["messages"]) == 1
    assert p1["messages"][0]["priority"] == "P1"


def test_unknown_message_returns_404(client: TestClient) -> None:
    assert client.get("/messages/DEADBEEF", headers={"X-REMP-Role": "operator"}).status_code == 404


def test_enrolling_an_identity_requires_a_valid_key(client: TestClient) -> None:
    response = client.post(
        "/identities/enroll",
        json={"public_key": "zz" * 32, "display_name": "x"},
        headers=auth(Role.OPERATOR),
    )
    assert response.status_code == 422


def test_enrolling_an_identity_grants_enrolled_status(
    client: TestClient, service: GatewayService
) -> None:
    post = DeviceIdentity.generate()
    response = client.post(
        "/identities/enroll",
        json={
            "public_key": post.public_key.hex(),
            "display_name": "Steunpunt Noord",
            "role": "volunteer",
        },
        headers=auth(Role.OPERATOR),
    )
    assert response.status_code == 200
    assert response.json()["node_id"] == short_id(post.node_id)
    assert service.directory.is_enrolled(post.node_id)


def test_a_volunteer_may_not_enroll_identities(client: TestClient) -> None:
    response = client.post(
        "/identities/enroll",
        json={"public_key": "aa" * 32},
        headers=auth(Role.VOLUNTEER),
    )
    assert response.status_code == 403


def test_incident_lifecycle_over_the_api(client: TestClient, service: GatewayService) -> None:
    citizen = DeviceIdentity.generate()
    frame = make_emergency(citizen)
    asyncio.run_coroutine_threadsafe  # noqa: B018 - documents the sync boundary
    service.repository.record_inbound(
        frame, transport="mock", verified=True, enrolled=True
    )
    incident = service.repository.create_incident(
        short_id(frame.message_id),
        category=Category.MEDICAL,
        priority=Priority.P1,
        summary="Beknelling",
        latitude=52.37,
        longitude=4.89,
        reporter_id=short_id(citizen.node_id),
    )

    listed = client.get("/incidents", headers={"X-REMP-Role": "crisis"}).json()
    assert listed["incidents"][0]["incident_id"] == incident.incident_id

    updated = client.patch(
        f"/incidents/{incident.incident_id}",
        json={"status": "DISPATCHED", "assigned_to": "ambu-17"},
        headers=auth(Role.CRISIS),
    )
    assert updated.status_code == 200
    assert updated.json()["status"] == "DISPATCHED"
    assert updated.json()["assigned_to"] == "ambu-17"

    closed = client.patch(
        f"/incidents/{incident.incident_id}",
        json={"status": "CLOSED"},
        headers=auth(Role.CRISIS),
    )
    assert closed.json()["closed_at"] is not None


def test_an_operator_may_not_close_an_incident(
    client: TestClient, service: GatewayService
) -> None:
    """Closing is a crisis-organisation decision, not a gateway operator's."""
    incident = service.repository.create_incident(
        "ABCD",
        category=Category.FIRE,
        priority=Priority.P2,
        summary="brand",
        latitude=None,
        longitude=None,
        reporter_id="x",
    )
    response = client.patch(
        f"/incidents/{incident.incident_id}",
        json={"status": "CLOSED"},
        headers=auth(Role.OPERATOR),
    )
    assert response.status_code == 403


def test_csv_export_contains_the_incidents(
    client: TestClient, service: GatewayService
) -> None:
    service.repository.create_incident(
        "EEEE",
        category=Category.WATER,
        priority=Priority.P3,
        summary="geen drinkwater",
        latitude=52.1,
        longitude=4.3,
        reporter_id="abc",
    )
    response = client.get("/export/incidents.csv", headers={"X-REMP-Role": "operator"})
    assert response.status_code == 200
    assert "geen drinkwater" in response.text
    assert response.text.startswith("incident_id,")


def test_a_citizen_may_not_export(client: TestClient) -> None:
    assert client.get("/export/incidents.csv", headers={"X-REMP-Role": "citizen"}).status_code == 403


def test_audit_log_records_operator_actions(
    client: TestClient, service: GatewayService
) -> None:
    client.post(
        "/messages",
        json={"text": "test", "priority": "P3"},
        headers=auth(Role.OPERATOR),
    )
    events = client.get("/audit", headers={"X-REMP-Role": "operator"}).json()["events"]
    actions = {event["action"] for event in events}
    assert "message.created" in actions
    assert any(event["actor"] == "tester" for event in events)


def test_websocket_opens_with_a_snapshot(client: TestClient) -> None:
    with client.websocket_connect("/ws") as websocket:
        first = websocket.receive_json()
        assert first["type"] == "snapshot"
        assert "status" in first["data"]
        assert "incidents" in first["data"]


def test_websocket_streams_new_events(client: TestClient, service: GatewayService) -> None:
    with client.websocket_connect("/ws") as websocket:
        websocket.receive_json()  # snapshot
        service.events.publish("test.event", {"hello": "world"})
        event = websocket.receive_json()
        assert event["type"] == "test.event"
        assert event["data"] == {"hello": "world"}


def test_write_endpoints_are_disabled_without_a_token(
    service: GatewayService, config: GatewayConfig
) -> None:
    """An open write API on a field network is worse than a disabled one."""
    config.api_token = ""
    with TestClient(create_app(service, config)) as unlocked:
        response = unlocked.post(
            "/messages", json={"text": "x"}, headers={"X-REMP-Role": "operator"}
        )
        assert response.status_code == 503
        assert "REMP_API_TOKEN" in response.json()["detail"]
        # Reads still work, so the dashboard keeps showing incidents.
        assert unlocked.get("/health").status_code == 200


def test_config_warnings_surface_missing_setup(tmp_path: Path) -> None:
    warnings = GatewayConfig(data_dir=tmp_path, meshcore_link="sim").warnings()
    assert any("REMP_KEYSTORE_PASSPHRASE" in w for w in warnings)
    assert any("REMP_API_TOKEN" in w for w in warnings)
    assert any("simulator" in w for w in warnings)


# ----------------------------------------------------------------- dashboard --


def test_dashboard_is_served_locally(client: TestClient) -> None:
    """The dashboard must run with no internet; assert it is served from here."""
    page = client.get("/")
    assert page.status_code == 200
    assert "REMP" in page.text
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/style.css").status_code == 200


def test_dashboard_makes_no_external_requests() -> None:
    """A single third-party URL would break the whole offline-first premise.

    Checks the attributes and calls that actually cause a fetch, rather than
    grepping for "http" - the SVG favicon legitimately contains the XML
    namespace URI ``http://www.w3.org/2000/svg``, which is an identifier and
    never retrieved.
    """
    import re

    from gateway.api import DASHBOARD_DIR

    # xmlns declarations are identifiers, never fetched; drop them before scanning.
    xml_namespace = re.compile(r"""xmlns(?::\w+)?\s*=\s*['"][^'"]*['"]""")
    fetching_attribute = re.compile(r"""\b(?:src|href)\s*=\s*["']([^"']+)["']""")
    absolute_url = re.compile(r"""["'`](?:https?:)?//[^"'`\s]+""")

    for name in ("index.html", "app.js", "style.css"):
        text = xml_namespace.sub("", (DASHBOARD_DIR / name).read_text(encoding="utf-8"))
        for target in fetching_attribute.findall(text):
            assert target.startswith(("/", "./", "#", "data:")), (
                f"{name} fetches an external resource: {target}"
            )
        for match in absolute_url.findall(text):
            raise AssertionError(f"{name} contains an absolute URL: {match}")
        assert "cdn." not in text.lower()
        assert "fonts.googleapis" not in text
        assert "@import url(" not in text
        assert "fetch(\"http" not in text and "fetch('http" not in text
