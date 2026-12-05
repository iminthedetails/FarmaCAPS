from argparse import Namespace
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine
from sqlalchemy.exc import IntegrityError

from farmacaps.application.account_administration import AccountAdministration, AccountError
from farmacaps.application.account_bootstrap import AccountBootstrap
from farmacaps.application.authentication import AuthenticationError
from farmacaps.application.sessions import SessionError, SessionManager
from farmacaps.infrastructure.database import create_database_engine
from farmacaps.infrastructure.models import UserRole
from farmacaps.infrastructure.passwords import PasswordPolicyError

NOW = datetime(2026, 12, 5, 12, tzinfo=UTC)
PASSWORD = "synthetic admin password"
TEMPORARY = "synthetic temporary password"
NEW = "synthetic replacement password"


class Clock:
    value = 0
    wall = NOW

    def monotonic(self) -> int:
        return self.value

    def utc(self) -> datetime:
        return self.wall


@pytest.fixture
def setup(tmp_path: Path) -> Iterator[tuple[Engine, SessionManager, AccountAdministration, Clock, str]]:
    path = tmp_path / "administration.sqlite3"
    config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    config.cmd_opts = Namespace(x=[f"db_path={path}"])
    command.upgrade(config, "head")
    engine = create_database_engine(path)
    try:
        AccountBootstrap(engine, utc_now=lambda: NOW).provision("admin", "Admin", PASSWORD)
        clock = Clock()
        manager = SessionManager(engine, monotonic_ns=clock.monotonic, utc_now=clock.utc)
        service = AccountAdministration(manager, utc_now=clock.utc)
        yield engine, manager, service, clock, manager.login("admin", PASSWORD)
    finally:
        engine.dispose()


def _events(engine):
    with engine.connect() as conn:
        return conn.exec_driver_sql(
            "SELECT event_type,actor_id,target_user_id,role_after,active_after,revision_after "
            "FROM account_events ORDER BY id"
        ).all()


def _create(service, token, role=UserRole.NURSING_TECHNICIAN, name="operator"):
    return service.create_account(token, name, "Synthetic operator", role, TEMPORARY)


def test_create_restricted_then_change_password(setup):
    engine, manager, service, _, admin = setup
    account = _create(service, admin)
    assert account.created_at == NOW
    assert account.must_change_password and account.active
    assert account.credential_revision == 0
    assert not hasattr(account, "password_hash")
    assert _events(engine) == [("ACCOUNT_CREATED", 1, account.id, account.role.value, 1, 0)]
    token = manager.login("operator", TEMPORARY)
    with pytest.raises(SessionError):
        manager.require_session(token)
    service.change_own_password(token, TEMPORARY, NEW)
    with pytest.raises(SessionError):
        manager.require_session(token)
    with pytest.raises(SessionError):
        manager.login("operator", TEMPORARY)
    new_token = manager.login("operator", NEW)
    identity = manager.require_session(new_token)
    assert not identity.must_change_password and identity.credential_revision == 1
    assert _events(engine)[1] == ("PASSWORD_CHANGED", account.id, account.id, account.role.value, 1, 1)


@pytest.mark.parametrize("role", [UserRole.NURSING_COORDINATOR, UserRole.NURSING_TECHNICIAN,
                                  UserRole.READ_ONLY])
def test_non_admin_denied_every_admin_write(setup, role):
    engine, manager, service, _, admin = setup
    _create(service, admin, role)
    other = _create(service, admin, name="other")
    token = manager.login("operator", TEMPORARY)
    service.change_own_password(token, TEMPORARY, NEW)
    token = manager.login("operator", NEW)
    before = _events(engine)
    for action in (
        lambda: _create(service, token, name="forbidden"),
        lambda: service.set_active(token, other.id, False),
        lambda: service.change_role(token, other.id, UserRole.TECHNICAL_ADMIN),
        lambda: service.reset_password(token, other.id, NEW),
    ):
        with pytest.raises(AccountError):
            action()
    assert _events(engine) == before


def test_admin_cannot_change_own_role_active_or_reset(setup):
    engine, _, service, _, token = setup
    for action in (
        lambda: service.change_role(token, 1, UserRole.NURSING_COORDINATOR),
        lambda: service.set_active(token, 1, False),
        lambda: service.reset_password(token, 1, NEW),
    ):
        with pytest.raises(AccountError):
            action()
    assert _events(engine) == []


def test_last_coordinator_and_noop(setup):
    engine, _, service, _, token = setup
    first = _create(service, token, UserRole.NURSING_COORDINATOR)
    assert service.set_active(token, first.id, True).credential_revision == 0
    assert service.change_role(token, first.id, first.role).credential_revision == 0
    with pytest.raises(AccountError):
        service.set_active(token, first.id, False)
    with pytest.raises(AccountError):
        service.change_role(token, first.id, UserRole.READ_ONLY)
    second = _create(service, token, first.role, "second")
    assert not service.set_active(token, first.id, False).active
    with pytest.raises(AccountError):
        service.change_role(token, second.id, UserRole.READ_ONLY)
    assert service.set_active(token, first.id, True).credential_revision == 2
    assert service.change_role(token, second.id, UserRole.READ_ONLY).credential_revision == 1
    assert [row[0] for row in _events(engine)] == [
        "ACCOUNT_CREATED", "ACCOUNT_CREATED", "ACCOUNT_DEACTIVATED", "ACCOUNT_ACTIVATED",
        "ROLE_CHANGED",
    ]


def test_reset_and_role_changes_revoke_other_manager(setup):
    engine, manager, service, clock, admin = setup
    account = _create(service, admin)
    other = SessionManager(engine, monotonic_ns=clock.monotonic, utc_now=clock.utc)
    other_service = AccountAdministration(other, utc_now=clock.utc)
    token = other.login("operator", TEMPORARY)
    other_service.change_own_password(token, TEMPORARY, NEW)
    token = other.login("operator", NEW)
    result = service.change_role(admin, account.id, UserRole.READ_ONLY)
    assert result.credential_revision == 2
    with pytest.raises(SessionError):
        other.require_session(token)
    token = other.login("operator", NEW)
    reset = service.reset_password(admin, account.id, TEMPORARY)
    assert reset.must_change_password and reset.credential_revision == 3
    with pytest.raises(SessionError):
        other.require_session(token)
    with pytest.raises(SessionError):
        other.login("operator", NEW)
    token = other.login("operator", TEMPORARY)
    with pytest.raises(SessionError):
        other.require_session(token)
    manager.require_session(admin)


def test_duplicate_and_invalid_inputs(setup):
    engine, _, service, _, token = setup
    account = _create(service, token)
    with pytest.raises(AccountError):
        _create(service, token)
    with pytest.raises(PasswordPolicyError):
        service.reset_password(token, account.id, "short")
    with pytest.raises(AccountError):
        service.set_active(token, account.id, 1)
    with pytest.raises(AccountError):
        service.change_role(token, account.id, "TECHNICAL_ADMIN")
    with pytest.raises(AccountError):
        service.set_active(token, True, False)
    assert len(_events(engine)) == 1


def test_recent_authentication_required(setup):
    engine, manager, service, clock, token = setup
    clock.value = 299 * 10**9
    manager.record_activity(token)
    clock.value += 10**9
    with pytest.raises(SessionError):
        _create(service, token)
    assert _events(engine) == []
    manager.require_session(token)


def test_expiry_during_hashing_denies_create(setup, monkeypatch):
    engine, _, service, clock, token = setup
    original = service._credentials.hash_password

    def expire(password):
        result = original(password)
        clock.value = 300 * 10**9
        return result

    monkeypatch.setattr(service._credentials, "hash_password", expire)
    with pytest.raises(SessionError):
        _create(service, token)
    assert _events(engine) == []


def test_account_changed_during_hashing(setup, monkeypatch):
    engine, _, service, _, token = setup
    original = service._credentials.hash_password

    def demote(password):
        result = original(password)
        with engine.begin() as conn:
            conn.exec_driver_sql("UPDATE users SET role='READ_ONLY'")
        return result

    monkeypatch.setattr(service._credentials, "hash_password", demote)
    with pytest.raises(SessionError):
        _create(service, token)
    assert _events(engine) == []


def test_audit_failure_rolls_back_create_and_updates(setup):
    engine, manager, service, _, token = setup
    account = _create(service, token)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER fail_account BEFORE INSERT ON account_events "
                             "BEGIN SELECT RAISE(ABORT, 'injected'); END")
    with pytest.raises(SessionError):
        service.reset_password(token, account.id, NEW)
    token = manager.login("admin", PASSWORD)
    with pytest.raises(SessionError):
        _create(service, token, name="notcreated")
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM users").scalar_one() == 2
        assert conn.exec_driver_sql("SELECT credential_revision FROM user_security_state "
                                    "WHERE user_id=?", (account.id,)).scalar_one() == 0
    assert len(_events(engine)) == 1


@pytest.mark.parametrize("sql", ["DELETE FROM account_events", "UPDATE account_events SET revision_after=1",
                                 "INSERT OR REPLACE INTO account_events SELECT * FROM account_events"])
def test_audit_immutable(setup, sql):
    engine, _, service, _, token = setup
    _create(service, token)
    with pytest.raises(IntegrityError, match="trg_account_events"), engine.begin() as conn:
        conn.exec_driver_sql(sql)


def test_wrong_current_password_and_same_password(setup):
    engine, manager, service, _, token = setup
    with pytest.raises(AuthenticationError):
        service.change_own_password(token, TEMPORARY, NEW)
    with pytest.raises(AccountError):
        service.change_own_password(token, PASSWORD, PASSWORD)
    assert manager.require_session(token).credential_revision == 0
    assert _events(engine) == []
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT result FROM login_events ORDER BY id").all() == [
            ("SUCCESS",), ("DENIED",),
        ]


def test_admin_can_change_own_password(setup):
    engine, manager, service, _, token = setup
    service.change_own_password(token, PASSWORD, NEW)
    with pytest.raises(SessionError):
        manager.require_session(token)
    assert manager.require_session(manager.login("admin", NEW)).credential_revision == 1
    assert _events(engine) == [("PASSWORD_CHANGED", 1, 1, "TECHNICAL_ADMIN", 1, 1)]


def test_clock_regression_rolls_back(setup):
    engine, _, service, clock, token = setup
    account = _create(service, token)
    clock.wall -= timedelta(seconds=1)
    with pytest.raises(AccountError):
        service.set_active(token, account.id, False)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT active FROM users WHERE id=?", (account.id,)).scalar_one() == 1
    assert len(_events(engine)) == 1


def test_revision_overflow_rolls_back(setup):
    engine, _, service, _, token = setup
    account = _create(service, token)
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE user_security_state SET credential_revision=? WHERE user_id=?",
                             (2**63-1, account.id))
    with pytest.raises(AccountError):
        service.reset_password(token, account.id, NEW)
    assert len(_events(engine)) == 1


def test_concurrent_coordinator_removal_preserves_one(setup):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    engine, _, service, clock, token = setup
    admin2 = _create(service, token, UserRole.TECHNICAL_ADMIN, "admin2")
    first = _create(service, token, UserRole.NURSING_COORDINATOR)
    second = _create(service, token, UserRole.NURSING_COORDINATOR, "second")
    other = SessionManager(engine, monotonic_ns=clock.monotonic, utc_now=clock.utc)
    other_service = AccountAdministration(other, utc_now=clock.utc)
    restricted = other.login(admin2.username, TEMPORARY)
    other_service.change_own_password(restricted, TEMPORARY, NEW)
    other_token = other.login(admin2.username, NEW)
    barrier = Barrier(2)

    def deactivate(svc, tok, user_id):
        barrier.wait(timeout=5)
        try:
            svc.set_active(tok, user_id, False)
            return True
        except AccountError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(deactivate, service, token, first.id)
        b = pool.submit(deactivate, other_service, other_token, second.id)
        assert sorted([a.result(timeout=10), b.result(timeout=10)]) == [False, True]
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM users WHERE active=1 AND "
                                    "role='NURSING_COORDINATOR'").scalar_one() == 1
    assert sum(row[0] == "ACCOUNT_DEACTIVATED" for row in _events(engine)) == 1


def test_expiry_before_commit_rolls_back(setup, monkeypatch):
    engine, _, service, clock, token = setup
    account = _create(service, token)
    original = service._audit

    def expire(*args):
        original(*args)
        clock.value = 300 * 10**9

    monkeypatch.setattr(service, "_audit", expire)
    with pytest.raises(SessionError):
        service.change_role(token, account.id, UserRole.READ_ONLY)
    assert len(_events(engine)) == 1
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT role FROM users WHERE id=?", (account.id,)).scalar_one() == account.role.value


def test_concurrent_password_reset_cannot_be_overwritten(setup, monkeypatch):
    engine, _, service, clock, token = setup
    account = _create(service, token)
    other = SessionManager(engine, monotonic_ns=clock.monotonic, utc_now=clock.utc)
    other_service = AccountAdministration(other, utc_now=clock.utc)
    restricted = other.login(account.username, TEMPORARY)
    original = other_service._auth.verify

    def verify(username, password):
        result = original(username, password)
        service.reset_password(token, account.id, "synthetic newer temporary password")
        return result

    monkeypatch.setattr(other_service._auth, "verify", verify)
    with pytest.raises(SessionError):
        other_service.change_own_password(restricted, TEMPORARY, NEW)
    assert [row[0] for row in _events(engine)] == ["ACCOUNT_CREATED", "PASSWORD_RESET"]
    current = other.login(account.username, "synthetic newer temporary password")
    assert other.password_change_session(current).credential_revision == 1
