from argparse import Namespace
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine

from farmacaps.application.account_bootstrap import AccountBootstrap
from farmacaps.application.authentication import AuthenticationService
from farmacaps.application.sessions import SessionError, SessionManager
from farmacaps.infrastructure.database import create_database_engine
from farmacaps.infrastructure.models import UserRole

PASSWORD = "synthetic password for sessions"
NOW = datetime(2026, 12, 5, 12, tzinfo=UTC)
NS = 1_000_000_000


class Clock:
    value = 0
    wall = NOW

    def monotonic(self) -> int:
        return self.value

    def utc(self) -> datetime:
        return self.wall


@pytest.fixture
def setup(tmp_path: Path) -> Iterator[tuple[Engine, SessionManager, Clock, int]]:
    path = tmp_path / "sessions.sqlite3"
    config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    config.cmd_opts = Namespace(x=[f"db_path={path}"])
    command.upgrade(config, "head")
    engine = create_database_engine(path)
    try:
        user = AccountBootstrap(engine, utc_now=lambda: NOW).provision("admin", "Admin", PASSWORD)
        clock = Clock()
        manager = SessionManager(engine, monotonic_ns=clock.monotonic, utc_now=clock.utc)
        yield engine, manager, clock, user.id
    finally:
        engine.dispose()


def test_login_and_snapshot(setup):
    _, manager, _, user_id = setup
    token = manager.login("admin", PASSWORD)
    identity = manager.require_session(token, recent=True)
    assert len(token) == 43
    assert identity.user_id == user_id
    assert identity.role is UserRole.TECHNICAL_ADMIN
    assert identity.credential_revision == 0
    assert not identity.must_change_password
    assert token not in repr(identity)
    assert token not in repr(manager._current)
    assert not hasattr(identity, "password_hash")
    assert not hasattr(identity, "token")


@pytest.mark.parametrize("token", ["", "x" * 43, "é" * 43, "a" * 44, None, 1])
def test_forged_token_does_not_revoke_current(setup, token):
    _, manager, _, user_id = setup
    valid = manager.login("admin", PASSWORD)
    with pytest.raises(SessionError):
        manager.require_session(token)
    manager.logout(token)
    assert manager.require_session(valid).user_id == user_id


def test_idle_boundary_and_polling(setup):
    _, manager, clock, _ = setup
    token = manager.login("admin", PASSWORD)
    clock.value = 299 * NS
    manager.require_session(token)
    clock.value = 300 * NS
    with pytest.raises(SessionError):
        manager.require_session(token)
    assert manager._current is None


def test_activity_does_not_refresh_recent_authentication(setup):
    _, manager, clock, _ = setup
    token = manager.login("admin", PASSWORD)
    clock.value = 299 * NS
    manager.record_activity(token)
    clock.value = 300 * NS
    with pytest.raises(SessionError):
        manager.require_session(token, recent=True)
    manager.require_session(token)
    clock.value = 599 * NS
    with pytest.raises(SessionError):
        manager.require_session(token)


def test_absolute_boundary_despite_activity(setup):
    _, manager, clock, _ = setup
    token = manager.login("admin", PASSWORD)
    for seconds in range(240, 8 * 3600, 240):
        clock.value = seconds * NS
        manager.record_activity(token)
    clock.value = (8 * 3600 - 1) * NS
    manager.record_activity(token)
    clock.value += NS
    with pytest.raises(SessionError):
        manager.require_session(token)


def test_civil_clock_changes_do_not_extend_session(setup):
    _, manager, clock, _ = setup
    token = manager.login("admin", PASSWORD)
    clock.wall = NOW - timedelta(days=3)
    clock.value = 299 * NS
    manager.require_session(token)
    clock.wall = NOW + timedelta(days=10)
    clock.value = 300 * NS
    with pytest.raises(SessionError):
        manager.require_session(token)


def test_monotonic_regression_revokes(setup):
    _, manager, clock, _ = setup
    clock.value = NS
    token = manager.login("admin", PASSWORD)
    clock.value = 0
    with pytest.raises(SessionError):
        manager.require_session(token)
    clock.value = 2 * NS
    with pytest.raises(SessionError):
        manager.require_session(token)


def test_relogin_logout_and_lock(setup):
    _, manager, _, _ = setup
    first = manager.login("admin", PASSWORD)
    second = manager.login("admin", PASSWORD)
    assert first != second
    with pytest.raises(SessionError):
        manager.require_session(first)
    manager.logout(first)
    manager.require_session(second)
    manager.logout(second)
    with pytest.raises(SessionError):
        manager.require_session(second)
    third = manager.login("admin", PASSWORD)
    manager.lock()
    with pytest.raises(SessionError):
        manager.require_session(third)


def test_failed_relogin_revokes_previous(setup):
    _, manager, _, _ = setup
    token = manager.login("admin", PASSWORD)
    with pytest.raises(SessionError):
        manager.login("admin", "incorrect synthetic password")
    with pytest.raises(SessionError):
        manager.require_session(token)


def test_restart_does_not_restore_token(setup):
    engine, manager, clock, _ = setup
    token = manager.login("admin", PASSWORD)
    other = SessionManager(engine, monotonic_ns=clock.monotonic, utc_now=clock.utc)
    with pytest.raises(SessionError):
        other.require_session(token)
    assert other.login("admin", PASSWORD) != token


@pytest.mark.parametrize("sql", [
    "UPDATE users SET active=0",
    "UPDATE users SET role='READ_ONLY'",
    "UPDATE user_security_state SET credential_revision=credential_revision+1",
    "UPDATE user_security_state SET must_change_password=1",
])
def test_changed_account_revoked(setup, sql):
    engine, manager, _, _ = setup
    token = manager.login("admin", PASSWORD)
    with engine.begin() as conn:
        conn.exec_driver_sql(sql)
    with pytest.raises(SessionError):
        manager.require_session(token)
    assert manager._current is None


def test_required_change_has_only_restricted_identity(setup):
    engine, manager, _, user_id = setup
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE user_security_state SET must_change_password=1")
    token = manager.login("admin", PASSWORD)
    with pytest.raises(SessionError):
        manager.require_session(token)
    with pytest.raises(SessionError):
        manager.record_activity(token)
    identity = manager.password_change_session(token)
    assert identity.user_id == user_id and identity.must_change_password


def test_changed_between_verification_and_issue(setup, monkeypatch):
    engine, manager, _, _ = setup
    original = AuthenticationService.verify

    def verify(self, username, password):
        verified = original(self, username, password)
        with engine.begin() as conn:
            conn.exec_driver_sql("UPDATE users SET role='READ_ONLY'")
        return verified

    monkeypatch.setattr(AuthenticationService, "verify", verify)
    with pytest.raises(SessionError):
        manager.login("admin", PASSWORD)
    assert manager._current is None


def test_database_failure_revokes_but_logout_never_needs_db(setup):
    engine, manager, _, _ = setup
    token = manager.login("admin", PASSWORD)
    with engine.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE user_security_state RENAME TO broken_state")
    with pytest.raises(SessionError):
        manager.require_session(token)
    assert manager._current is None
    manager.logout(token)
    manager.lock()


def test_expiry_while_revalidating_account(setup, monkeypatch):
    from farmacaps.application import sessions

    _, manager, clock, _ = setup
    token = manager.login("admin", PASSWORD)
    original = sessions._identity

    def identity(session, user_id):
        result = original(session, user_id)
        clock.value = 300 * NS
        return result

    monkeypatch.setattr(sessions, "_identity", identity)
    clock.value = 299 * NS
    with pytest.raises(SessionError):
        manager.require_session(token)
    assert manager._current is None


def test_login_audit_failure_never_issues_token(setup):
    engine, manager, _, _ = setup
    previous = manager.login("admin", PASSWORD)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER fail_login BEFORE INSERT ON login_events "
                             "BEGIN SELECT RAISE(ABORT, 'injected'); END")
    with pytest.raises(SessionError):
        manager.login("admin", PASSWORD)
    with pytest.raises(SessionError):
        manager.require_session(previous)
    assert manager._current is None
