"""Explicit operational authorization policy and trusted transaction boundaries.

Internal application infrastructure, not an API for the presentation layer.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from enum import StrEnum
from types import MappingProxyType

from sqlalchemy.orm import Session

from farmacaps.application.sessions import SessionIdentity, SessionManager
from farmacaps.infrastructure.models import MovementType, UserRole


class AuthorizationError(RuntimeError):
    """Generic refusal of an operation, without credential or resource details."""


class Permission(StrEnum):
    READ_CATALOG = "READ_CATALOG"
    READ_STOCK = "READ_STOCK"
    READ_INVENTORY = "READ_INVENTORY"
    READ_REPLENISHMENT = "READ_REPLENISHMENT"
    READ_INDICATORS = "READ_INDICATORS"
    WRITE_CATALOG = "WRITE_CATALOG"
    CREATE_LOT = "CREATE_LOT"
    STOCK_RECEIPT = "STOCK_RECEIPT"
    STOCK_CONSUMPTION = "STOCK_CONSUMPTION"
    STOCK_DISPENSING = "STOCK_DISPENSING"
    STOCK_TRANSFER = "STOCK_TRANSFER"
    STOCK_RETURN = "STOCK_RETURN"
    STOCK_LOSS = "STOCK_LOSS"
    STOCK_DAMAGE = "STOCK_DAMAGE"
    STOCK_EXPIRY_DISPOSAL = "STOCK_EXPIRY_DISPOSAL"
    STOCK_REVERSE = "STOCK_REVERSE"
    OPEN_INVENTORY = "OPEN_INVENTORY"
    RECORD_COUNT = "RECORD_COUNT"
    APPROVE_INVENTORY = "APPROVE_INVENTORY"
    CANCEL_INVENTORY = "CANCEL_INVENTORY"
    CREATE_REPLENISHMENT = "CREATE_REPLENISHMENT"
    FORWARD_REPLENISHMENT = "FORWARD_REPLENISHMENT"
    CANCEL_REPLENISHMENT = "CANCEL_REPLENISHMENT"
    RECEIVE_REPLENISHMENT = "RECEIVE_REPLENISHMENT"


_READ = frozenset({
    Permission.READ_CATALOG, Permission.READ_STOCK, Permission.READ_INVENTORY,
    Permission.READ_REPLENISHMENT, Permission.READ_INDICATORS,
})
_TECHNICIAN = _READ | frozenset({
    Permission.CREATE_LOT, Permission.STOCK_RECEIPT, Permission.STOCK_CONSUMPTION,
    Permission.STOCK_DISPENSING, Permission.OPEN_INVENTORY, Permission.RECORD_COUNT,
    Permission.RECEIVE_REPLENISHMENT,
})
# Explicit grants: adding a new Permission does not grant it to any role.
_COORDINATOR = _TECHNICIAN | frozenset({
    Permission.WRITE_CATALOG, Permission.STOCK_TRANSFER, Permission.STOCK_RETURN,
    Permission.STOCK_LOSS, Permission.STOCK_DAMAGE, Permission.STOCK_EXPIRY_DISPOSAL,
    Permission.STOCK_REVERSE, Permission.APPROVE_INVENTORY, Permission.CANCEL_INVENTORY,
    Permission.CREATE_REPLENISHMENT, Permission.FORWARD_REPLENISHMENT,
    Permission.CANCEL_REPLENISHMENT,
})
_GRANTS = MappingProxyType({
    UserRole.NURSING_COORDINATOR: _COORDINATOR,
    UserRole.NURSING_TECHNICIAN: _TECHNICIAN,
    UserRole.READ_ONLY: _READ,
    UserRole.TECHNICAL_ADMIN: frozenset(),
})
_RECENT = frozenset({Permission.STOCK_REVERSE, Permission.APPROVE_INVENTORY})
_DIRECT_MOVEMENTS = MappingProxyType({
    MovementType.RECEIPT: Permission.STOCK_RECEIPT,
    MovementType.INTERNAL_CONSUMPTION: Permission.STOCK_CONSUMPTION,
    MovementType.CONSOLIDATED_DISPENSING: Permission.STOCK_DISPENSING,
    MovementType.TRANSFER_IN: Permission.STOCK_TRANSFER,
    MovementType.TRANSFER_OUT: Permission.STOCK_TRANSFER,
    MovementType.RETURN_IN: Permission.STOCK_RETURN,
    MovementType.RETURN_OUT: Permission.STOCK_RETURN,
    MovementType.LOSS: Permission.STOCK_LOSS,
    MovementType.DAMAGE: Permission.STOCK_DAMAGE,
    MovementType.EXPIRY_DISPOSAL: Permission.STOCK_EXPIRY_DISPOSAL,
})
_DENIED = "Operação não autorizada."


def _allows(role: UserRole, permission: Permission) -> bool:
    """Pure policy predicate; a role value is not an authentication credential."""
    return (
        type(role) is UserRole
        and type(permission) is Permission
        and permission in _GRANTS.get(role, frozenset())
    )


def _direct_movement_permission(movement_type: MovementType) -> Permission:
    """Resolve only ordinary direct registrations, never adjustments or reversals."""
    if type(movement_type) is not MovementType:
        raise AuthorizationError(_DENIED)
    permission = _DIRECT_MOVEMENTS.get(movement_type)
    if permission is None:
        raise AuthorizationError(_DENIED)
    return permission


class OperationalAuthorization:
    """Internal boundary for future operational use cases.

    No generic public executor. Only trusted code may choose the permission,
    use the yielded session or derive an actor from its verified identity.
    """

    def __init__(self, sessions: SessionManager) -> None:
        self._sessions = sessions

    @contextmanager
    def _read(self, token: str, permission: Permission) -> Iterator[Session]:
        if type(permission) is not Permission or permission not in _READ:
            raise AuthorizationError(_DENIED)
        with self._sessions._authorized_read(token) as (session, identity):
            if not _allows(identity.role, permission):
                raise AuthorizationError(_DENIED)
            yield session

    @contextmanager
    def _write(
        self, token: str, permission: Permission,
    ) -> Iterator[tuple[Session, SessionIdentity]]:
        if type(permission) is not Permission or permission in _READ:
            raise AuthorizationError(_DENIED)
        with self._sessions._authorized_write(token, recent=permission in _RECENT) as (
            session, identity,
        ):
            if not _allows(identity.role, permission):
                raise AuthorizationError(_DENIED)
            yield session, identity
