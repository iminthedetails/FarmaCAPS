from argparse import Namespace
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine

from farmacaps.application.account_administration import AccountAdministration
from farmacaps.application.account_bootstrap import AccountBootstrap
from farmacaps.application.authorization import (
    AuthorizationError,
    OperationalAuthorization,
    Permission,
    _allows,
    _direct_movement_permission,
)
from farmacaps.application.sessions import SessionError, SessionManager
from farmacaps.infrastructure.database import create_database_engine
from farmacaps.infrastructure.models import MovementType, UserRole

C = UserRole.NURSING_COORDINATOR
T = UserRole.NURSING_TECHNICIAN
L = UserRole.READ_ONLY
A = UserRole.TECHNICAL_ADMIN
P = Permission
NOW = datetime(2026, 12, 5, 12, tzinfo=UTC)
PASSWORD = "synthetic admin password"
TEMP = "synthetic temporary password"
NEW = "synthetic operator password"
NS = 10**9

# Independent expected table: C/T/L/A, in policy document order.
EXPECTED = {
    P.READ_CATALOG: (True, True, True, False),
    P.READ_STOCK: (True, True, True, False),
    P.READ_INVENTORY: (True, True, True, False),
    P.READ_REPLENISHMENT: (True, True, True, False),
    P.READ_INDICATORS: (True, True, True, False),
    P.WRITE_CATALOG: (True, False, False, False),
    P.CREATE_LOT: (True, True, False, False),
    P.STOCK_RECEIPT: (True, True, False, False),
    P.STOCK_CONSUMPTION: (True, True, False, False),
    P.STOCK_DISPENSING: (True, True, False, False),
    P.STOCK_TRANSFER: (True, False, False, False),
    P.STOCK_RETURN: (True, False, False, False),
    P.STOCK_LOSS: (True, False, False, False),
    P.STOCK_DAMAGE: (True, False, False, False),
    P.STOCK_EXPIRY_DISPOSAL: (True, False, False, False),
    P.STOCK_REVERSE: (True, False, False, False),
    P.OPEN_INVENTORY: (True, True, False, False),
    P.RECORD_COUNT: (True, True, False, False),
    P.APPROVE_INVENTORY: (True, False, False, False),
    P.CANCEL_INVENTORY: (True, False, False, False),
    P.CREATE_REPLENISHMENT: (True, False, False, False),
    P.FORWARD_REPLENISHMENT: (True, False, False, False),
    P.CANCEL_REPLENISHMENT: (True, False, False, False),
    P.RECEIVE_REPLENISHMENT: (True, True, False, False),
}


def test_permission_table_is_complete():
    assert set(EXPECTED) == set(Permission)
    assert set(UserRole) == {C, T, L, A}


@pytest.mark.parametrize("permission,expected", EXPECTED.items())
def test_all_roles_against_policy(permission, expected):
    assert tuple(_allows(role, permission) for role in (C, T, L, A)) == expected


MOVEMENTS = {
    MovementType.INITIAL_INVENTORY: None,
    MovementType.RECEIPT: P.STOCK_RECEIPT,
    MovementType.INTERNAL_CONSUMPTION: P.STOCK_CONSUMPTION,
    MovementType.CONSOLIDATED_DISPENSING: P.STOCK_DISPENSING,
    MovementType.TRANSFER_IN: P.STOCK_TRANSFER,
    MovementType.TRANSFER_OUT: P.STOCK_TRANSFER,
    MovementType.RETURN_IN: P.STOCK_RETURN,
    MovementType.RETURN_OUT: P.STOCK_RETURN,
    MovementType.LOSS: P.STOCK_LOSS,
    MovementType.DAMAGE: P.STOCK_DAMAGE,
    MovementType.EXPIRY_DISPOSAL: P.STOCK_EXPIRY_DISPOSAL,
    MovementType.ADJUSTMENT_IN: None,
    MovementType.ADJUSTMENT_OUT: None,
    MovementType.REVERSAL: None,
}


def test_movement_table_is_complete():
    assert set(MOVEMENTS) == set(MovementType)


@pytest.mark.parametrize("movement,permission", MOVEMENTS.items())
def test_all_movement_types(movement, permission):
    if permission is None:
        with pytest.raises(AuthorizationError):
            _direct_movement_permission(movement)
    else:
        assert _direct_movement_permission(movement) is permission


def test_invalid_enum_values_fail_closed():
    assert not _allows(C.value, P.READ_STOCK)
    assert not _allows(C, P.READ_STOCK.value)
    assert not _allows(None, P.READ_STOCK)
    assert not _allows(C, None)
    with pytest.raises(AuthorizationError):
        _direct_movement_permission(MovementType.RECEIPT.value)


class Clock:
    value = 0

    def monotonic(self) -> int:
        return self.value


@pytest.fixture
def setup(tmp_path: Path) -> Iterator[tuple[Engine, SessionManager, Clock, str]]:
    path = tmp_path / "authorization.sqlite3"
    config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    config.cmd_opts = Namespace(x=[f"db_path={path}"])
    command.upgrade(config, "head")
    engine = create_database_engine(path)
    try:
        AccountBootstrap(engine, utc_now=lambda: NOW).provision("admin", "Admin", PASSWORD)
        clock = Clock()
        manager = SessionManager(engine, monotonic_ns=clock.monotonic, utc_now=lambda: NOW)
        yield engine, manager, clock, manager.login("admin", PASSWORD)
    finally:
        engine.dispose()


def _operator(setup, role=C, *, restricted=False):
    _, manager, _, admin = setup
    accounts = AccountAdministration(manager, utc_now=lambda: NOW)
    account = accounts.create_account(admin, "operator", "Operator", role, TEMP)
    token = manager.login("operator", TEMP)
    if not restricted:
        accounts.change_own_password(token, TEMP, NEW)
        token = manager.login("operator", NEW)
    return token, account.id


def test_technical_admin_has_no_operational_permission(setup):
    _, manager, _, token = setup
    authorization = OperationalAuthorization(manager)
    for permission in EXPECTED:
        boundary = (
            authorization._read if permission.name.startswith("READ_") else authorization._write
        )
        with pytest.raises(AuthorizationError), boundary(token, permission):
            pytest.fail("unauthorized body entered")
    manager.require_session(token)


@pytest.mark.parametrize("role", [C, T, L])
def test_authenticated_role_matrix(setup, role):
    _, manager, _, _ = setup
    token, user_id = _operator(setup, role)
    authorization = OperationalAuthorization(manager)
    for permission, expected in EXPECTED.items():
        is_read = permission.name.startswith("READ_")
        boundary = authorization._read if is_read else authorization._write
        if expected[(C, T, L, A).index(role)]:
            with boundary(token, permission) as value:
                if is_read:
                    assert value.in_transaction()
                else:
                    session, identity = value
                    assert session.in_transaction()
                    assert identity.user_id == user_id and identity.role is role
        else:
            with pytest.raises(AuthorizationError), boundary(token, permission):
                pytest.fail("unauthorized body entered")


def test_wrong_boundary_and_forged_token(setup):
    _, manager, _, _ = setup
    token, _ = _operator(setup)
    authorization = OperationalAuthorization(manager)
    with pytest.raises(AuthorizationError), authorization._read(token, P.STOCK_RECEIPT):
        pytest.fail("write permission used in read boundary")
    with pytest.raises(AuthorizationError), authorization._write(token, P.READ_STOCK):
        pytest.fail("read permission used in write boundary")
    with pytest.raises(SessionError), authorization._read("x" * 43, P.READ_STOCK):
        pytest.fail("forged token accepted")
    with pytest.raises(SessionError), authorization._write("x" * 43, P.STOCK_RECEIPT):
        pytest.fail("forged token accepted")
    manager.require_session(token)


def test_restricted_session_cannot_enter_either_boundary(setup):
    _, manager, _, _ = setup
    token, _ = _operator(setup, restricted=True)
    authorization = OperationalAuthorization(manager)
    with pytest.raises(SessionError), authorization._read(token, P.READ_STOCK):
        pytest.fail("restricted read")
    with pytest.raises(SessionError), authorization._write(token, P.STOCK_RECEIPT):
        pytest.fail("restricted write")
    manager.password_change_session(token)


def test_read_does_not_renew_and_expiry_at_exit(setup):
    _, manager, clock, _ = setup
    token, _ = _operator(setup)
    authorization = OperationalAuthorization(manager)
    clock.value = 299 * NS
    with authorization._read(token, P.READ_STOCK) as session:
        assert session.in_transaction()
    with pytest.raises(SessionError), authorization._read(token, P.READ_STOCK):
        clock.value = 300 * NS
    with pytest.raises(SessionError):
        manager.require_session(token)


def test_sensitive_operations_require_recent_login(setup):
    _, manager, clock, _ = setup
    token, _ = _operator(setup)
    authorization = OperationalAuthorization(manager)
    clock.value = 299 * NS
    manager.record_activity(token)
    clock.value = 300 * NS
    with authorization._write(token, P.STOCK_RECEIPT):
        pass
    for permission in (P.STOCK_REVERSE, P.APPROVE_INVENTORY):
        with pytest.raises(SessionError), authorization._write(token, permission):
            pytest.fail("recent authentication not enforced")


@pytest.mark.parametrize("change", ["role", "active", "revision"])
@pytest.mark.parametrize("first", ["read", "write"])
def test_account_change_revokes_before_operational_access(setup, change, first):
    engine, manager, _, _ = setup
    token, user_id = _operator(setup, T)
    authorization = OperationalAuthorization(manager)
    with engine.begin() as connection:
        if change == "role":
            connection.exec_driver_sql("UPDATE users SET role=? WHERE id=?", (L.value, user_id))
        elif change == "active":
            connection.exec_driver_sql("UPDATE users SET active=0 WHERE id=?", (user_id,))
        else:
            connection.exec_driver_sql(
                "UPDATE user_security_state SET credential_revision=credential_revision+1 "
                "WHERE user_id=?", (user_id,),
            )
    boundaries = [(authorization._read, P.READ_STOCK), (authorization._write, P.STOCK_RECEIPT)]
    if first == "write":
        boundaries.reverse()
    for boundary, permission in boundaries:
        with pytest.raises(SessionError), boundary(token, permission):
            pytest.fail("revoked session accepted")


def test_read_and_write_rollback_on_failure_or_expiry(setup):
    engine, manager, clock, _ = setup
    token, user_id = _operator(setup)
    authorization = OperationalAuthorization(manager)
    # Synthetic sentinel only: verify transactional behavior using a scratch table.
    with engine.begin() as connection:
        connection.exec_driver_sql("CREATE TABLE sentinel (value INTEGER)")
    with authorization._read(token, P.READ_STOCK) as session:
        session.connection().exec_driver_sql("INSERT INTO sentinel VALUES (1)")
    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT COUNT(*) FROM sentinel").scalar_one() == 0
    with pytest.raises(RuntimeError, match="synthetic failure"), authorization._write(
        token, P.STOCK_RECEIPT,
    ) as (session, identity):
        assert identity.user_id == user_id
        session.connection().exec_driver_sql("INSERT INTO sentinel VALUES (2)")
        raise RuntimeError("synthetic failure")
    with pytest.raises(SessionError), authorization._write(token, P.STOCK_RECEIPT) as (session, _):
        session.connection().exec_driver_sql("INSERT INTO sentinel VALUES (3)")
        clock.value = 300 * NS
    with engine.connect() as connection:
        assert connection.exec_driver_sql("SELECT COUNT(*) FROM sentinel").scalar_one() == 0
