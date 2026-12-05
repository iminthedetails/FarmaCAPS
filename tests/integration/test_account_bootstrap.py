from argparse import Namespace
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from farmacaps.application.account_bootstrap import AccountBootstrap, BootstrapError
from farmacaps.infrastructure.database import create_database_engine
from farmacaps.infrastructure.models import User, UserRole, UserSecurityState
from farmacaps.infrastructure.passwords import PasswordCredentials, PasswordPolicyError

ROOT = Path(__file__).resolve().parents[2]
PASSWORD = "synthetic passphrase for tests"
HEAD = "0005_account_administration"
NOW = datetime(2026, 12, 5, 10, tzinfo=timezone(timedelta(hours=-3)))


def _config(path: Path) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.cmd_opts = Namespace(x=[f"db_path={path}"])
    return config


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    path = tmp_path / "accounts.sqlite3"
    command.upgrade(_config(path), "head")
    db = create_database_engine(path)
    try:
        yield db
    finally:
        db.dispose()


def _counts(engine: Engine) -> tuple[int, int, int]:
    with engine.connect() as conn:
        return tuple(conn.exec_driver_sql(f"SELECT count(*) FROM {table}").scalar_one()
                     for table in ("users", "user_security_state", "security_events"))


def test_bootstrap_creates_only_admin_and_atomic_audit(engine):
    assert _counts(engine) == (0, 0, 0)
    result = AccountBootstrap(engine, utc_now=lambda: NOW).provision("admin.local", "Admin", PASSWORD)
    assert result.role is UserRole.TECHNICAL_ADMIN
    assert result.created_at == NOW.astimezone(UTC)
    assert result.created_at.tzinfo is UTC
    assert not hasattr(result, "password_hash")
    assert PASSWORD not in repr(result)
    assert _counts(engine) == (1, 1, 1)
    with Session(engine) as session:
        user = session.get(User, result.id)
        assert user is not None and user.active
        assert user.created_at.replace(tzinfo=UTC) == result.created_at
        assert PasswordCredentials().verify_password(PASSWORD, user.password_hash).matches
        state = session.get(UserSecurityState, result.id)
        assert state is not None and state.credential_revision == 0
        assert state.must_change_password is False
    with engine.connect() as conn:
        row = conn.exec_driver_sql(
            "SELECT event_type, actor_id, target_user_id, result, occurred_at "
            "FROM security_events"
        ).one()
        assert tuple(row[:4]) == ("ADMIN_BOOTSTRAPPED", None, result.id, "SUCCESS")
        assert datetime.fromisoformat(row[4]).replace(tzinfo=UTC) == result.created_at
        assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []


def test_second_bootstrap_is_refused(engine):
    service = AccountBootstrap(engine)
    service.provision("admin.local", "Admin", PASSWORD)
    with pytest.raises(BootstrapError, match="banco novo"):
        service.provision("other.admin", "Other", PASSWORD)
    assert _counts(engine) == (1, 1, 1)


@pytest.mark.parametrize("username,name", [("UPPER", "Admin"), ("ab", "Admin"),
    ("admin", " \t"), ("admin", "a\x00b"), ("admin", "x" * 151), ("admin", "\ud800")])
def test_invalid_identity_has_no_effect(engine, username, name):
    with pytest.raises(BootstrapError):
        AccountBootstrap(engine).provision(username, name, PASSWORD)
    assert _counts(engine) == (0, 0, 0)


def test_invalid_password_has_no_effect(engine):
    with pytest.raises(PasswordPolicyError):
        AccountBootstrap(engine).provision("admin", "Admin", "short")
    assert _counts(engine) == (0, 0, 0)


def test_nonempty_catalog_refuses_provision(engine):
    with engine.begin() as conn:
        conn.exec_driver_sql("INSERT INTO products (name, category, base_unit, expiry_required, "
                             "controlled_flag) VALUES ('Synthetic','test','unit',0,0)")
    with pytest.raises(BootstrapError, match="banco novo"):
        AccountBootstrap(engine).provision("admin", "Admin", PASSWORD)
    assert _counts(engine) == (0, 0, 0)


def test_naive_clock_refused(engine):
    with pytest.raises(BootstrapError, match="Relógio"):
        AccountBootstrap(engine, utc_now=lambda: datetime(2026, 12, 5)).provision(
            "admin", "Admin", PASSWORD)
    assert _counts(engine) == (0, 0, 0)


def test_concurrent_bootstrap_only_one_wins(engine):
    barrier = Barrier(2)

    def attempt(username):
        barrier.wait(timeout=10)
        try:
            return AccountBootstrap(engine).provision(username, "Admin", PASSWORD).id
        except BootstrapError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, ["admin.one", "admin.two"]))
    assert sum(value is not None for value in results) == 1
    assert _counts(engine) == (1, 1, 1)


def test_audit_failure_rolls_back_account_and_state(engine):
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER test_fail_audit BEFORE INSERT ON security_events "
                             "BEGIN SELECT RAISE(ABORT, 'injected'); END")
    with pytest.raises(BootstrapError, match="Falha de persistência") as failure:
        AccountBootstrap(engine).provision("admin", "Admin", PASSWORD)
    assert PASSWORD not in str(failure.value)
    assert "$argon2" not in str(failure.value)
    assert _counts(engine) == (0, 0, 0)


@pytest.mark.parametrize("sql", [
    "DELETE FROM users", "UPDATE users SET username='other'", "UPDATE users SET id=20",
    "UPDATE users SET created_at='2020-01-01'",
    "INSERT OR REPLACE INTO users SELECT * FROM users",
    "DELETE FROM user_security_state", "UPDATE user_security_state SET user_id=20",
    "INSERT OR REPLACE INTO user_security_state SELECT * FROM user_security_state",
    "DELETE FROM security_events", "UPDATE security_events SET result='SUCCESS'",
    "INSERT OR REPLACE INTO security_events SELECT * FROM security_events",
])
def test_identity_and_audit_guards(engine, sql):
    AccountBootstrap(engine).provision("admin", "Admin", PASSWORD)
    with pytest.raises(IntegrityError, match="trg_"), engine.begin() as conn:
        conn.exec_driver_sql(sql)
    assert _counts(engine) == (1, 1, 1)


def test_old_accounts_refuse_migration_without_data_change(tmp_path):
    path = tmp_path / "old.sqlite3"
    config = _config(path)
    command.upgrade(config, "0002_history_guards")
    engine = create_database_engine(path)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("INSERT INTO users (username,display_name,password_hash,role,active,"
                                 "created_at) VALUES ('old','Old','synthetic','TECHNICAL_ADMIN',1,"
                                 "'2026-12-01 00:00:00')")
        with pytest.raises(RuntimeError, match="Contas anteriores"):
            command.upgrade(config, HEAD)
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == "0002_history_guards"
            assert conn.exec_driver_sql("SELECT username FROM users").scalar_one() == "old"
            assert conn.exec_driver_sql("SELECT count(*) FROM sqlite_master WHERE name='security_events'").scalar_one() == 0
    finally:
        engine.dispose()


def test_bootstrap_requires_migrated_database(tmp_path):
    path = tmp_path / "previous.sqlite3"
    command.upgrade(_config(path), "0002_history_guards")
    engine = create_database_engine(path)
    try:
        with pytest.raises(BootstrapError, match="Revisão"):
            AccountBootstrap(engine).provision("admin", "Admin", PASSWORD)
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT count(*) FROM users").scalar_one() == 0
    finally:
        engine.dispose()
