"""Exercise the real Alembic revision on temporary SQLite files."""
from argparse import Namespace
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, event, inspect, text
from sqlalchemy.exc import IntegrityError

from farmacaps.infrastructure.database import create_database_engine
from farmacaps.infrastructure.models import Base

ROOT = Path(__file__).resolve().parents[2]
REVISION = "0001_initial_schema"
LATER_TABLES = {"user_security_state", "security_events", "login_limits", "login_events", "account_events"}


def _config(path: Path | None) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.cmd_opts = Namespace(x=[] if path is None else [f"db_path={path}"])
    return config


def _schema(engine: Engine) -> dict:
    inspector = inspect(engine)
    result = {}
    for table in inspector.get_table_names():
        if table == "alembic_version":
            continue
        # Alembic check does not compare every CHECK constraint on SQLite.
        result[table] = {
            "columns": [
                (c["name"], str(c["type"]), c["nullable"], c["default"])
                for c in inspector.get_columns(table)
            ],
            "pk": inspector.get_pk_constraint(table),
            "checks": {c["name"]: c["sqltext"] for c in inspector.get_check_constraints(table)},
            "unique": {c["name"]: tuple(c["column_names"]) for c in inspector.get_unique_constraints(table)},
            "fks": {c["name"]: c for c in inspector.get_foreign_keys(table)},
            "indexes": {
                i["name"]: (
                    tuple(i["column_names"]), i["unique"],
                    str(i.get("dialect_options", {}).get("sqlite_where", "")),
                )
                for i in inspector.get_indexes(table)
            },
        }
    return result


def test_initial_migration_matches_metadata(tmp_path: Path) -> None:
    migrated = tmp_path / "banco migrado.sqlite3"
    reference = tmp_path / "reference.sqlite3"
    config = _config(migrated)
    command.upgrade(config, REVISION)
    engine = create_database_engine(migrated)
    reference_engine = create_database_engine(reference)
    try:
        Base.metadata.create_all(reference_engine)
        assert set(inspect(engine).get_table_names()) == (set(Base.metadata.tables) - LATER_TABLES) | {"alembic_version"}
        assert _schema(engine) == {
            name: schema for name, schema in _schema(reference_engine).items()
            if name not in LATER_TABLES
        }
        with engine.connect() as conn:
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == REVISION
            assert conn.execute(text("SELECT COUNT(*) FROM users")).scalar_one() == 0
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
            assert conn.exec_driver_sql("PRAGMA integrity_check").scalar_one() == "ok"
            assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
    finally:
        engine.dispose()
        reference_engine.dispose()


def test_upgrade_head_again_preserves_data_and_downgrade_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "stock.sqlite3"
    config = _config(path)
    command.upgrade(config, REVISION)
    engine = create_database_engine(path)
    try:
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO products (name, category, base_unit, expiry_required, controlled_flag) "
                "VALUES ('Synthetic', 'test', 'unit', 0, 0)"
            ))
        command.upgrade(config, REVISION)
        with pytest.raises(RuntimeError, match="Downgrade destrutivo"):
            command.downgrade(config, "base")
        with engine.connect() as conn:
            assert conn.execute(text("SELECT name FROM products")).scalar_one() == "Synthetic"
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == REVISION
    finally:
        engine.dispose()


@pytest.mark.parametrize("empty_version_table", [False, True])
def test_unversioned_nonempty_database_is_not_modified(
    tmp_path: Path, empty_version_table: bool
) -> None:
    path = tmp_path / "legacy.sqlite3"
    engine = create_database_engine(path)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE legacy (value TEXT NOT NULL)")
            conn.exec_driver_sql("INSERT INTO legacy VALUES ('preserve')")
            if empty_version_table:
                conn.exec_driver_sql("CREATE TABLE alembic_version (version_num VARCHAR(32))")
        tables_before = inspect(engine).get_table_names()
        with pytest.raises(RuntimeError, match="Banco não vazio sem revisão"):
            command.upgrade(_config(path), REVISION)
        assert inspect(engine).get_table_names() == tables_before
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT value FROM legacy").scalar_one() == "preserve"
    finally:
        engine.dispose()


def test_explicit_database_path_required() -> None:
    with pytest.raises(RuntimeError, match="db_path"):
        command.upgrade(_config(None), REVISION)


def test_initial_migration_rolls_back_ddl_and_version_on_failure(tmp_path: Path) -> None:
    path = tmp_path / "failure.sqlite3"
    observed = []

    def fail_after_some_ddl(conn, cursor, statement, parameters, ctx, executemany):
        if statement.lstrip().upper().startswith("CREATE TABLE USERS"):
            observed.append(statement)
            raise RuntimeError("injected migration failure")

    event.listen(Engine, "before_cursor_execute", fail_after_some_ddl)
    try:
        with pytest.raises(RuntimeError, match="injected migration failure"):
            command.upgrade(_config(path), REVISION)
    finally:
        event.remove(Engine, "before_cursor_execute", fail_after_some_ddl)
    assert len(observed) == 1
    engine = create_database_engine(path)
    try:
        assert inspect(engine).get_table_names() == []
        command.upgrade(_config(path), REVISION)
        assert set(inspect(engine).get_table_names()) == (set(Base.metadata.tables) - LATER_TABLES) | {"alembic_version"}
    finally:
        engine.dispose()


def test_migrated_database_enforces_foreign_keys_and_checks(tmp_path: Path) -> None:
    path = tmp_path / "constraints.sqlite3"
    command.upgrade(_config(path), REVISION)
    engine = create_database_engine(path)
    try:
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO conversions (product_id, package_label, units_per_package) "
                "VALUES (999, 'box', 10)"
            )
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO products (name, category, base_unit, expiry_required, "
                "controlled_flag, identity_revision) VALUES ('Test','test','unit',0,0,-1)"
            )
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT count(*) FROM products").scalar_one() == 0
            assert conn.exec_driver_sql("SELECT count(*) FROM conversions").scalar_one() == 0
    finally:
        engine.dispose()


def test_account_head_matches_metadata_and_preserves_history_triggers(tmp_path: Path) -> None:
    path = tmp_path / "head.sqlite3"
    config = _config(path)
    command.upgrade(config, "0002_history_guards")
    engine = create_database_engine(path)
    reference = create_database_engine(tmp_path / "reference_head.sqlite3")
    try:
        with engine.connect() as conn:
            before = dict(conn.exec_driver_sql(
                "SELECT name, sql FROM sqlite_master WHERE type='trigger'"
            ).all())
        assert len(before) == 53
        command.upgrade(config, "head")
        command.check(config)
        Base.metadata.create_all(reference)
        assert _schema(engine) == _schema(reference)
        with engine.connect() as conn:
            after = dict(conn.exec_driver_sql(
                "SELECT name, sql FROM sqlite_master WHERE type='trigger'"
            ).all())
            assert len(after) == 68
            assert all(after[name] == sql for name, sql in before.items())
            assert conn.exec_driver_sql("PRAGMA integrity_check").scalar_one() == "ok"
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
    finally:
        engine.dispose()
        reference.dispose()
