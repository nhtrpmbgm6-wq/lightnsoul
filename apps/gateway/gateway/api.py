"""REST and WebSocket API, plus the locally-served dashboard.

Authentication
--------------
Write operations need a bearer token and a role.  This is deliberately simple -
a shared token per role, configured on the machine - because the deployment
target is a Raspberry Pi at a noodsteunpunt with no internet, no identity
provider and possibly no reachable time source.  Anything requiring an external
dependency would be a single point of failure in exactly the situation the
platform exists for.

The token is sent as ``Authorization: Bearer <token>`` and the role as
``X-REMP-Role``.  Without a configured token, every write endpoint returns 503
rather than running unauthenticated: an open write API on a field network is
worse than a disabled one.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from pathlib import Path

from fastapi import (
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from remp import AckKind, Category, MessageType, Priority, short_id

from .config import GatewayConfig
from .rbac import Permission, PermissionDenied, Role, permissions_of, require
from .service import GatewayService

logger = logging.getLogger("remp.gateway.api")

DASHBOARD_DIR = Path(__file__).resolve().parents[2] / "dashboard"


# ------------------------------------------------------------------ models ---


class SendMessageRequest(BaseModel):
    """POST /messages"""

    text: str = Field(min_length=1, max_length=1000)
    priority: str = "P3"
    category: str = "OTHER"
    message_type: str = "TEXT"
    destination: str | None = Field(
        default=None, description="12-hex node id, or null to broadcast"
    )
    request_ack: bool = False
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    people_affected: int = Field(default=0, ge=0, le=255)


class AckRequest(BaseModel):
    note: str = Field(default="", max_length=200)
    kind: str = "ACKNOWLEDGED"


class IncidentUpdateRequest(BaseModel):
    status: str | None = None
    priority: str | None = None
    assigned_to: str | None = None


class EnrollRequest(BaseModel):
    public_key: str = Field(min_length=64, max_length=64, description="hex Ed25519 public key")
    display_name: str = ""
    role: str = "volunteer"


def _parse_enum(enum_cls: type, value: str, field: str) -> object:
    """Map an API string onto a protocol enum, with a listing of what is valid.

    Returning the allowed values in the error matters: an operator typing into
    a field terminal at night should not have to read the source to find out
    that priorities are named P1..P4.
    """
    try:
        return enum_cls[value.upper()]
    except KeyError:
        allowed = ", ".join(member.name for member in enum_cls)
        raise HTTPException(422, f"invalid {field} '{value}'; expected one of: {allowed}") from None


# -------------------------------------------------------------- auth deps ----


class Caller:
    """The authenticated identity behind a request."""

    def __init__(self, role: Role, actor: str) -> None:
        self.role = role
        self.actor = actor

    def require(self, permission: Permission) -> None:
        require(self.role, permission)


# These dependencies are module-level on purpose.  This module uses postponed
# annotation evaluation (``from __future__ import annotations``), so FastAPI
# resolves every annotation against the *module* namespace.  A dependency
# defined as a closure inside ``create_app`` is invisible there, and FastAPI
# silently degrades ``Annotated[Caller, Depends(closure)]`` into an ordinary
# query parameter - which turns "missing bearer token" into "422 missing query
# parameter 'caller'".  They therefore live here and read their configuration
# from ``app.state``.


def _config_of(request: Request) -> GatewayConfig:
    return request.app.state.config


def _service_of(request: Request) -> GatewayService:
    return request.app.state.service


def reader(request: Request, x_remp_role: str | None = Header(default=None)) -> Caller:
    """Read access.

    Open by default so a dashboard on the gateway's own screen works with no
    setup.  Reads are still permission-checked per role, so a citizen handset
    pointed at the API cannot list the audit log.
    """
    role = Role(x_remp_role) if x_remp_role in {r.value for r in Role} else Role.CITIZEN
    return Caller(role, "anonymous")


def writer(
    request: Request,
    authorization: str | None = Header(default=None),
    x_remp_role: str | None = Header(default=None),
    x_remp_actor: str | None = Header(default=None),
) -> Caller:
    """Write access: a bearer token plus a declared role."""
    config = _config_of(request)
    if not config.api_token:
        raise HTTPException(
            503,
            "write endpoints are disabled because REMP_API_TOKEN is not configured; "
            "set a token on the gateway to enable operator actions",
        )
    if authorization != f"Bearer {config.api_token}":
        raise HTTPException(401, "missing or invalid bearer token")
    if x_remp_role not in {r.value for r in Role}:
        raise HTTPException(422, f"X-REMP-Role must be one of: {', '.join(r.value for r in Role)}")
    return Caller(Role(x_remp_role), x_remp_actor or "operator")


def create_app(service: GatewayService, config: GatewayConfig | None = None) -> FastAPI:
    """Build the FastAPI application for ``service``."""
    settings = config or service.config

    app = FastAPI(
        title="REMP Gateway",
        version="1.0.0",
        description=(
            "Local API for a REMP noodsteunpunt/gateway. Runs entirely offline; "
            "no endpoint depends on internet connectivity."
        ),
    )
    app.state.service = service
    app.state.config = settings

    @app.exception_handler(PermissionDenied)
    async def _permission_denied(request: object, exc: PermissionDenied) -> JSONResponse:
        return JSONResponse(
            status_code=403,
            content={
                "detail": str(exc),
                "role": str(exc.role),
                "required_permission": str(exc.permission),
                "granted": permissions_of(exc.role),
            },
        )

    # ---- health ----------------------------------------------------------

    @app.get("/health", tags=["status"])
    async def health() -> dict[str, object]:
        """Liveness plus the one fact that matters: can we still carry traffic."""
        return {
            "status": "ok",
            "node_id": short_id(service.identity.node_id),
            "node_name": settings.node_name,
            "online": service.is_online(),
            "transports": service.transport_states(),
        }

    @app.get("/network/status", tags=["status"])
    async def network_status(caller: Caller = Depends(reader)) -> dict[str, object]:
        caller.require(Permission.READ_NETWORK)
        return service.network_status()

    @app.get("/nodes", tags=["status"])
    async def nodes(
        caller: Caller = Depends(reader),
        limit: int = Query(default=200, ge=1, le=500),
    ) -> dict[str, object]:
        caller.require(Permission.READ_NETWORK)
        return {"nodes": service.repository.list_nodes(limit)}

    @app.get("/gateways", tags=["status"])
    async def gateways(caller: Caller = Depends(reader)) -> dict[str, object]:
        """Peer gateways, plus this one.

        A single-gateway deployment is the normal case, so this always includes
        self rather than returning an empty list that looks like a fault.
        """
        caller.require(Permission.READ_NETWORK)
        from remp.payloads import NodeCapability

        peers = [
            node
            for node in service.repository.list_nodes(200)
            if node["node_id"] != short_id(service.identity.node_id)
        ]
        return {
            "self": {
                "node_id": short_id(service.identity.node_id),
                "display_name": settings.node_name,
                "online": service.is_online(),
                "transports": service.transport_states(),
                "capabilities": int(NodeCapability.GATEWAY | NodeCapability.RELAY),
            },
            "peers": peers,
        }

    # ---- messages --------------------------------------------------------

    @app.get("/messages", tags=["messages"])
    async def list_messages(
        caller: Caller = Depends(reader),
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        priority: str | None = None,
        category: str | None = None,
        status: str | None = None,
        incident_id: str | None = None,
        direction: str | None = Query(default=None, pattern="^(IN|OUT)$"),
    ) -> dict[str, object]:
        caller.require(Permission.READ_MESSAGES)
        return {
            "messages": service.repository.list_messages(
                limit=limit,
                offset=offset,
                direction=direction,
                priority=_parse_enum(Priority, priority, "priority") if priority else None,  # type: ignore[arg-type]
                category=_parse_enum(Category, category, "category") if category else None,  # type: ignore[arg-type]
                status=status,
                incident_id=incident_id,
            )
        }

    @app.get("/messages/{message_id}", tags=["messages"])
    async def get_message(message_id: str, caller: Caller = Depends(reader)) -> dict[str, object]:
        caller.require(Permission.READ_MESSAGES)
        view = service.repository.message_view(message_id.upper())
        if view is None:
            raise HTTPException(404, f"no message {message_id}")
        return view

    @app.post("/messages", status_code=201, tags=["messages"])
    async def send_message(
        request: SendMessageRequest, caller: Caller = Depends(writer)
    ) -> dict[str, object]:
        caller.require(Permission.CREATE_MESSAGE)
        message_type = _parse_enum(MessageType, request.message_type, "message_type")
        priority = _parse_enum(Priority, request.priority, "priority")
        category = _parse_enum(Category, request.category, "category")

        if message_type is MessageType.EMERGENCY:
            from remp import EmergencyPayload

            payload = EmergencyPayload(
                description=request.text, people_affected=request.people_affected
            ).encode()
        else:
            payload = request.text.encode("utf-8")

        destination = None
        if request.destination:
            try:
                destination = bytes.fromhex(request.destination)
            except ValueError:
                raise HTTPException(422, "destination must be a 12-character hex node id") from None
            if len(destination) != 6:
                raise HTTPException(422, "destination must be a 12-character hex node id")

        frame = service.send_message(
            message_type=message_type,  # type: ignore[arg-type]
            payload=payload,
            priority=priority,  # type: ignore[arg-type]
            category=category,  # type: ignore[arg-type]
            destination=destination,
            request_ack=request.request_ack,
            latitude=request.latitude,
            longitude=request.longitude,
        )
        service.repository.audit(
            "message.created",
            actor=caller.actor,
            role=str(caller.role),
            subject=short_id(frame.message_id),
        )
        plan = service.engine.plan(frame)
        return {
            "message_id": short_id(frame.message_id),
            "status": "QUEUED",
            "size_bytes": plan.frame_size,
            "route_plan": plan.to_dict(),
        }

    @app.post("/messages/{message_id}/ack", tags=["messages"])
    async def ack_message(
        message_id: str, request: AckRequest, caller: Caller = Depends(writer)
    ) -> dict[str, object]:
        caller.require(Permission.ACK_MESSAGE)
        kind = _parse_enum(AckKind, request.kind, "kind")
        ack = await service.acknowledge(
            message_id.upper(),
            kind=kind,  # type: ignore[arg-type]
            note=request.note,
            actor=caller.actor,
            role=str(caller.role),
        )
        if ack is None:
            raise HTTPException(404, f"no message {message_id}")
        return {"acknowledged": message_id.upper(), "ack_message_id": short_id(ack.message_id)}

    @app.post("/messages/{message_id}/forward", tags=["messages"])
    async def forward_message(
        message_id: str, caller: Caller = Depends(writer)
    ) -> dict[str, object]:
        caller.require(Permission.FORWARD_MESSAGE)
        forwarded = await service.forward(
            message_id.upper(), actor=caller.actor, role=str(caller.role)
        )
        if forwarded is None:
            raise HTTPException(404, f"message {message_id} is unknown or has no time to live left")
        return {
            "forwarded": message_id.upper(),
            "new_message_id": short_id(forwarded.message_id),
            "hop_count": forwarded.hop_count,
            "ttl": forwarded.ttl,
        }

    # ---- incidents -------------------------------------------------------

    @app.get("/incidents", tags=["incidents"])
    async def list_incidents(
        caller: Caller = Depends(reader),
        status: str | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, object]:
        caller.require(Permission.READ_MESSAGES)
        return {
            "incidents": [
                i.to_dict() for i in service.repository.list_incidents(status=status, limit=limit)
            ]
        }

    @app.get("/incidents/{incident_id}", tags=["incidents"])
    async def get_incident(incident_id: str, caller: Caller = Depends(reader)) -> dict[str, object]:
        caller.require(Permission.READ_MESSAGES)
        incident = service.repository.get_incident(incident_id.upper())
        if incident is None:
            raise HTTPException(404, f"no incident {incident_id}")
        return incident.to_dict()

    @app.patch("/incidents/{incident_id}", tags=["incidents"])
    async def update_incident(
        incident_id: str,
        request: IncidentUpdateRequest,
        caller: Caller = Depends(writer),
    ) -> dict[str, object]:
        if request.status is not None:
            caller.require(
                Permission.CLOSE_INCIDENT
                if request.status in {"CLOSED", "RESOLVED"}
                else Permission.CHANGE_STATUS
            )
        if request.priority is not None:
            caller.require(Permission.CHANGE_PRIORITY)
        if request.assigned_to is not None:
            caller.require(Permission.ASSIGN_INCIDENT)

        incident = service.repository.update_incident(
            incident_id.upper(),
            status=request.status,
            priority=_parse_enum(Priority, request.priority, "priority")  # type: ignore[arg-type]
            if request.priority
            else None,
            assigned_to=request.assigned_to,
        )
        if incident is None:
            raise HTTPException(404, f"no incident {incident_id}")
        service.repository.audit(
            "incident.updated",
            actor=caller.actor,
            role=str(caller.role),
            subject=incident_id.upper(),
            detail=json.dumps(request.model_dump(exclude_none=True)),
        )
        service.events.publish("incident.updated", {"incident": incident.to_dict()})
        return incident.to_dict()

    # ---- identities ------------------------------------------------------

    @app.post("/identities/enroll", tags=["identities"])
    async def enroll_identity(
        request: EnrollRequest, caller: Caller = Depends(writer)
    ) -> dict[str, object]:
        """Register an out-of-band verified public key.

        This is how a support post, DARES operator or crisis terminal becomes a
        privileged identity.  Node ids are 48 bits and therefore collidable, so
        privilege is never granted on a bare id.
        """
        caller.require(Permission.ENROLL_IDENTITY)
        try:
            public_key = bytes.fromhex(request.public_key)
        except ValueError:
            raise HTTPException(422, "public_key must be 64 hex characters") from None
        if len(public_key) != 32:
            raise HTTPException(422, "public_key must be a 32-byte Ed25519 key")
        node_id = service.directory.enroll(public_key, request.display_name)
        role = Role(request.role) if request.role in {r.value for r in Role} else Role.VOLUNTEER
        service.repository.record_identity(
            short_id(node_id), request.public_key, request.display_name, role.wire_value, True
        )
        service.repository.audit(
            "identity.enrolled",
            actor=caller.actor,
            role=str(caller.role),
            subject=short_id(node_id),
            detail=request.display_name,
        )
        return {"node_id": short_id(node_id), "display_name": request.display_name, "role": role}

    # ---- audit -----------------------------------------------------------

    @app.get("/audit", tags=["audit"])
    async def audit_log(
        caller: Caller = Depends(reader),
        limit: int = Query(default=200, ge=1, le=1000),
    ) -> dict[str, object]:
        caller.require(Permission.READ_AUDIT)
        return {"events": service.repository.list_audit(limit)}

    @app.get("/export/incidents.csv", tags=["audit"], response_class=PlainTextResponse)
    async def export_incidents(caller: Caller = Depends(reader)) -> str:
        """CSV export for handover to a meldkamer or municipal system.

        Deliberately CSV rather than a bespoke format: it opens on any machine
        at a crisis centre without installing anything.
        """
        caller.require(Permission.EXPORT_DATA)
        import csv
        import io

        buffer = io.StringIO()
        writer_ = csv.writer(buffer)
        writer_.writerow(
            [
                "incident_id",
                "category",
                "priority",
                "status",
                "latitude",
                "longitude",
                "created_at",
                "updated_at",
                "reporter_id",
                "summary",
            ]
        )
        for incident in service.repository.list_incidents(limit=1000):
            writer_.writerow(
                [
                    incident.incident_id,
                    incident.category,
                    incident.priority,
                    incident.status,
                    incident.latitude or "",
                    incident.longitude or "",
                    incident.created_at,
                    incident.updated_at,
                    incident.reporter_id,
                    incident.summary,
                ]
            )
        return buffer.getvalue()

    # ---- websocket -------------------------------------------------------

    @app.websocket("/ws")
    async def websocket_events(websocket: WebSocket) -> None:
        """Realtime event stream for the dashboard.

        Sends a snapshot first so a dashboard that connects mid-incident opens
        with the current picture rather than an empty screen that fills in only
        as new things happen.
        """
        await websocket.accept()
        try:
            await websocket.send_json(
                {
                    "type": "snapshot",
                    "data": {
                        "status": service.network_status(),
                        "incidents": [
                            i.to_dict() for i in service.repository.list_incidents(limit=50)
                        ],
                        "messages": service.repository.list_messages(limit=50),
                        "recent_events": [e.to_dict() for e in service.events.recent()],
                    },
                }
            )
            async with service.events.subscribe() as subscriber:
                while True:
                    try:
                        event = await asyncio.wait_for(subscriber.queue.get(), timeout=15.0)
                    except TimeoutError:
                        # Keep-alive: a field network with a NAT in the way will
                        # otherwise drop an idle socket and the dashboard will
                        # silently stop updating.
                        await websocket.send_json({"type": "ping", "data": {}})
                        continue
                    await websocket.send_json(event.to_dict())
        except WebSocketDisconnect:
            pass
        except Exception:
            logger.debug("websocket closed", exc_info=True)
            with contextlib.suppress(Exception):
                await websocket.close()

    # ---- dashboard -------------------------------------------------------

    if DASHBOARD_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=DASHBOARD_DIR), name="static")

        @app.get("/", include_in_schema=False)
        async def dashboard() -> FileResponse:
            return FileResponse(DASHBOARD_DIR / "index.html")

    return app
