"""Role-based access control.

Four roles, as required, plus the permissions each holds.  The model is
deliberately a plain capability set rather than a hierarchy: a DARES operator is
not "a volunteer with more rights", they have a different job, and encoding that
as inheritance produces the wrong answer the first time the jobs diverge.
"""

from __future__ import annotations

import enum


class Role(enum.StrEnum):
    """Roles recognised by the platform."""

    CITIZEN = "citizen"
    """Burger: reports, receives, reads local bulletins."""
    VOLUNTEER = "volunteer"
    """Vrijwilliger/noodsteunpunt: triages, enriches, merges, forwards."""
    OPERATOR = "operator"
    """DARES/operator: validates, routes, exports, manages gateway transports."""
    CRISIS = "crisis"
    """Crisisorganisatie: views, filters, prioritises, changes status, replies."""

    @property
    def wire_value(self) -> int:
        """The integer carried in IDENTITY and PRESENCE payloads."""
        return _WIRE_VALUES[self]

    @classmethod
    def from_wire(cls, value: int) -> Role:
        for role, wire in _WIRE_VALUES.items():
            if wire == value:
                return role
        return cls.CITIZEN


_WIRE_VALUES: dict[Role, int] = {
    Role.CITIZEN: 0,
    Role.VOLUNTEER: 1,
    Role.OPERATOR: 2,
    Role.CRISIS: 3,
}


class Permission(enum.StrEnum):
    """Individual capabilities checked at the API boundary."""

    READ_MESSAGES = "messages:read"
    CREATE_MESSAGE = "messages:create"
    ACK_MESSAGE = "messages:ack"
    FORWARD_MESSAGE = "messages:forward"
    ENRICH_MESSAGE = "messages:enrich"
    MERGE_INCIDENT = "incidents:merge"
    CHANGE_PRIORITY = "incidents:priority"
    CHANGE_STATUS = "incidents:status"
    CLOSE_INCIDENT = "incidents:close"
    ASSIGN_INCIDENT = "incidents:assign"
    READ_NETWORK = "network:read"
    MANAGE_TRANSPORTS = "network:manage"
    ENROLL_IDENTITY = "identities:enroll"
    EXPORT_DATA = "data:export"
    READ_AUDIT = "audit:read"


#: Who may do what.  This table is the authoritative statement of requirement 10
#: and is asserted directly by the RBAC tests.
ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.CITIZEN: frozenset(
        {
            Permission.READ_MESSAGES,
            Permission.CREATE_MESSAGE,
        }
    ),
    Role.VOLUNTEER: frozenset(
        {
            Permission.READ_MESSAGES,
            Permission.CREATE_MESSAGE,
            Permission.ACK_MESSAGE,
            Permission.FORWARD_MESSAGE,
            Permission.ENRICH_MESSAGE,
            Permission.MERGE_INCIDENT,
            Permission.CHANGE_PRIORITY,
            Permission.CHANGE_STATUS,
            Permission.READ_NETWORK,
        }
    ),
    Role.OPERATOR: frozenset(
        {
            Permission.READ_MESSAGES,
            Permission.CREATE_MESSAGE,
            Permission.ACK_MESSAGE,
            Permission.FORWARD_MESSAGE,
            Permission.READ_NETWORK,
            Permission.MANAGE_TRANSPORTS,
            Permission.ENROLL_IDENTITY,
            Permission.EXPORT_DATA,
            Permission.READ_AUDIT,
        }
    ),
    Role.CRISIS: frozenset(
        {
            Permission.READ_MESSAGES,
            Permission.CREATE_MESSAGE,
            Permission.ACK_MESSAGE,
            Permission.CHANGE_PRIORITY,
            Permission.CHANGE_STATUS,
            Permission.CLOSE_INCIDENT,
            Permission.ASSIGN_INCIDENT,
            Permission.READ_NETWORK,
            Permission.EXPORT_DATA,
        }
    ),
}


class PermissionDenied(Exception):
    """The caller's role does not hold the required permission."""

    def __init__(self, role: Role, permission: Permission) -> None:
        super().__init__(f"role '{role}' may not perform '{permission}'")
        self.role = role
        self.permission = permission


def has_permission(role: Role, permission: Permission) -> bool:
    return permission in ROLE_PERMISSIONS[role]


def require(role: Role, permission: Permission) -> None:
    """Raise :class:`PermissionDenied` unless ``role`` holds ``permission``."""
    if not has_permission(role, permission):
        raise PermissionDenied(role, permission)


def permissions_of(role: Role) -> list[str]:
    return sorted(str(p) for p in ROLE_PERMISSIONS[role])
