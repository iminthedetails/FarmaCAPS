from argparse import Namespace
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest
from alembic import command
from alembic.config import Config
from argon2 import PasswordHasher, Type
from sqlalchemy import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from farmacaps.application.account_bootstrap import AccountBootstrap
from farmacaps.application.authentication import AuthenticationError, AuthenticationService
from farmacaps.infrastructure.database import create_database_engine
from farmacaps.infrastructure.models import User, UserSecurityState
from farmacaps.infrastructure.passwords import PasswordCredentials

PASSWORD = "synthetic credential for tests"
WRONG = "incorrect synthetic password"
NOW = datetime(2026, 12, 5, 12, tzinfo=UTC)


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    path = tmp_path / "auth.sqlite3"
    config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    config.cmd_opts = Namespace(x=[f"db_path={path}"])
    command.upgrade(config, "head")
    db = create_database_engine(path)
    try:
        yield db
    finally:
        db.dispose()


def _setup(engine: Engine) -> int:
    return AccountBootstrap(engine, utc_now=lambda: NOW).provision("admin", "Admin", PASSWORD).id


def _events(engine: Engine) -> list:
    with engine.connect() as conn:
        return conn.exec_driver_sql("SELECT target_user_id,result FROM login_events ORDER BY id").all()


def test_uninstalled_denied_without_preventing_bootstrap(engine):
    with pytest.raises(AuthenticationError):
        AuthenticationService(engine, utc_now=lambda: NOW).verify("admin", PASSWORD)
    assert _events(engine) == []
    _setup(engine)


def test_success_no_hash_or_session(engine):
    user_id = _setup(engine)
    result = AuthenticationService(engine, utc_now=lambda: NOW).verify("admin", PASSWORD)
    assert result.user_id == user_id
    assert result.credential_revision == 0
    assert not result.must_change_password
    assert result.verified_at == NOW
    assert not hasattr(result, "token")
    assert not hasattr(result, "password_hash")
    assert _events(engine) == [(user_id, "SUCCESS")]


@pytest.mark.parametrize("username,password", [("admin", WRONG), ("unknown", PASSWORD),
    ("INVALID", PASSWORD), ("admin", "short"), ("admin", "x" * 129)])
def test_denials_generic(engine, username, password):
    user_id = _setup(engine)
    with pytest.raises(AuthenticationError, match="Não foi possível autenticar") as exc:
        AuthenticationService(engine, utc_now=lambda: NOW).verify(username, password)
    assert password not in str(exc.value)
    assert _events(engine) == [(user_id if username == "admin" else None, "DENIED")]


@pytest.mark.parametrize("change", ["inactive", "missing_state", "bad_hash", "future_created"])
def test_invalid_account_denied(engine, change):
    user_id = _setup(engine)
    with engine.begin() as conn:
        if change == "inactive":
            conn.exec_driver_sql("UPDATE users SET active=0")
        elif change == "missing_state":
            conn.exec_driver_sql("DROP TRIGGER trg_user_security_state_no_delete")
            conn.exec_driver_sql("DELETE FROM user_security_state")
        elif change == "bad_hash":
            conn.exec_driver_sql("UPDATE users SET password_hash='invalid'")
        else:
            conn.exec_driver_sql("DROP TRIGGER trg_users_fixed_identity")
            conn.exec_driver_sql("UPDATE users SET created_at='2027-01-01 00:00:00'")
    with pytest.raises(AuthenticationError):
        AuthenticationService(engine, utc_now=lambda: NOW).verify("admin", PASSWORD)
    assert _events(engine) == [(user_id, "DENIED")]


def test_required_change_flag(engine):
    _setup(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE user_security_state SET must_change_password=1")
    assert AuthenticationService(engine, utc_now=lambda: NOW).verify("admin", PASSWORD).must_change_password


def test_throttle_persists_and_unknown_attempts_count_globally(engine):
    _setup(engine)
    auth = AuthenticationService(engine, utc_now=lambda: NOW)
    for i in range(5):
        with pytest.raises(AuthenticationError):
            auth.verify(f"unknown{i}", WRONG)
    with pytest.raises(AuthenticationError):
        AuthenticationService(engine, utc_now=lambda: NOW).verify("admin", PASSWORD)
    assert len(_events(engine)) == 5
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT scope_id,failures FROM login_limits").all() == [(0, 5)]
    result = AuthenticationService(engine, utc_now=lambda: NOW + timedelta(seconds=2)).verify(
        "admin", PASSWORD)
    assert result.user_id > 0


def test_progressive_delay_and_reset(engine):
    _setup(engine)
    current = NOW
    auth = AuthenticationService(engine, utc_now=lambda: current)
    for _ in range(5):
        with pytest.raises(AuthenticationError):
            auth.verify("admin", WRONG)
    current += timedelta(seconds=2)
    with pytest.raises(AuthenticationError):
        auth.verify("admin", WRONG)
    current += timedelta(seconds=3)
    with pytest.raises(AuthenticationError):
        auth.verify("admin", PASSWORD)
    assert len(_events(engine)) == 6
    current = NOW + timedelta(minutes=6)
    auth.verify("admin", PASSWORD)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT failures FROM login_limits ORDER BY scope_id").all() == [(0,), (0,)]


def test_clock_regression_denied(engine):
    _setup(engine)
    AuthenticationService(engine, utc_now=lambda: NOW + timedelta(minutes=1)).verify("admin", PASSWORD)
    with pytest.raises(AuthenticationError):
        AuthenticationService(engine, utc_now=lambda: NOW).verify("admin", PASSWORD)
    assert len(_events(engine)) == 1


def test_rehash_after_success(engine):
    user_id = _setup(engine)
    old = PasswordHasher(type=Type.ID, memory_cost=19456, time_cost=2, parallelism=1,
                         salt_len=16, hash_len=16).hash(PASSWORD)
    with Session(engine) as session, session.begin():
        session.get(User, user_id).password_hash = old
    AuthenticationService(engine, utc_now=lambda: NOW).verify("admin", PASSWORD)
    with Session(engine) as session:
        updated = session.get(User, user_id).password_hash
        assert updated != old
        assert not PasswordCredentials().verify_password(PASSWORD, updated).needs_rehash
        assert session.get(UserSecurityState, user_id).credential_revision == 0


def test_revalidation_after_concurrent_change(engine, monkeypatch):
    user_id = _setup(engine)
    original = PasswordCredentials.verify_password

    def verify(self, password, encoded):
        result = original(self, password, encoded)
        with engine.begin() as conn:
            conn.exec_driver_sql("UPDATE user_security_state SET credential_revision=1")
        return result

    monkeypatch.setattr(PasswordCredentials, "verify_password", verify)
    with pytest.raises(AuthenticationError):
        AuthenticationService(engine, utc_now=lambda: NOW).verify("admin", PASSWORD)
    assert _events(engine) == [(user_id, "DENIED")]


def test_audit_failure_rolls_back_limits_and_success(engine):
    _setup(engine)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER fail_login BEFORE INSERT ON login_events "
                             "BEGIN SELECT RAISE(ABORT, 'injected'); END")
    with pytest.raises(AuthenticationError):
        AuthenticationService(engine, utc_now=lambda: NOW).verify("admin", PASSWORD)
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM login_limits").scalar_one() == 0
    assert _events(engine) == []


@pytest.mark.parametrize("sql", ["UPDATE login_events SET result='DENIED'", "DELETE FROM login_events",
    "INSERT OR REPLACE INTO login_events SELECT * FROM login_events"])
def test_login_audit_immutable(engine, sql):
    _setup(engine)
    AuthenticationService(engine, utc_now=lambda: NOW).verify("admin", PASSWORD)
    with pytest.raises(IntegrityError, match="trg_login_events"), engine.begin() as conn:
        conn.exec_driver_sql(sql)


def test_concurrent_attempts_at_threshold(engine, monkeypatch):
    _setup(engine)
    auth = AuthenticationService(engine, utc_now=lambda: NOW)
    for _ in range(4):
        with pytest.raises(AuthenticationError):
            auth.verify("admin", WRONG)
    barrier = Barrier(2)
    original = PasswordCredentials.verify_password

    def verify(self, password, encoded):
        result = original(self, password, encoded)
        barrier.wait(timeout=10)
        return result

    monkeypatch.setattr(PasswordCredentials, "verify_password", verify)

    def attempt(_):
        with pytest.raises(AuthenticationError):
            AuthenticationService(engine, utc_now=lambda: NOW).verify("admin", WRONG)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(attempt, range(2)))
    assert len(_events(engine)) == 5
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT failures FROM login_limits").all() == [(5,), (5,)]


def test_upgrade_preserves_existing_bootstrap_and_all_guards(tmp_path):
    path = tmp_path / "existing.sqlite3"
    config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    config.cmd_opts = Namespace(x=[f"db_path={path}"])
    command.upgrade(config, "0003_account_foundation")
    engine = create_database_engine(path)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO users (username,display_name,password_hash,role,active,created_at) "
                "VALUES ('admin','Admin',?,'TECHNICAL_ADMIN',1,'2026-12-05 12:00:00')",
                (PasswordCredentials().hash_password(PASSWORD),),
            )
            conn.exec_driver_sql("INSERT INTO user_security_state VALUES (1,0,0)")
            conn.exec_driver_sql(
                "INSERT INTO security_events (event_type,actor_id,target_user_id,result,occurred_at) "
                "VALUES ('ADMIN_BOOTSTRAPPED',NULL,1,'SUCCESS','2026-12-05 12:00:00')"
            )
            before = dict(conn.exec_driver_sql(
                "SELECT name,sql FROM sqlite_master WHERE type='trigger'"
            ).all())
            assert len(before) == 62
        command.upgrade(config, "head")
        command.check(config)
        with engine.connect() as conn:
            after = dict(conn.exec_driver_sql(
                "SELECT name,sql FROM sqlite_master WHERE type='trigger'"
            ).all())
            assert len(after) == 68
            assert all(after[name] == sql for name, sql in before.items())
            assert conn.exec_driver_sql("SELECT count(*) FROM security_events").scalar_one() == 1
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
        assert AuthenticationService(engine, utc_now=lambda: NOW).verify("admin", PASSWORD).user_id == 1
    finally:
        engine.dispose()
