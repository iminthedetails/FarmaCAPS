from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from farmacaps.infrastructure.database import BUSY_TIMEOUT_MS, create_database_engine


def test_create_and_open_temporary_database(tmp_path: Path) -> None:
    db_path = tmp_path / "test_farmacaps.sqlite3"
    engine = create_database_engine(db_path)
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT 1")).scalar_one()
        assert result == 1
        assert db_path.exists()
    finally:
        engine.dispose()


def test_foreign_keys_enabled_across_distinct_physical_connections(tmp_path: Path) -> None:
    db_path = tmp_path / "fk_test.sqlite3"
    engine = create_database_engine(db_path)
    try:
        with engine.connect() as conn1:
            fk1 = conn1.execute(text("PRAGMA foreign_keys")).scalar_one()
        # Force disposal/new physical connection via a second engine or NullPool-like check
        engine.dispose()
        with engine.connect() as conn2:
            fk2 = conn2.execute(text("PRAGMA foreign_keys")).scalar_one()

        assert fk1 == 1
        assert fk2 == 1
    finally:
        engine.dispose()


def test_busy_timeout_configured(tmp_path: Path) -> None:
    db_path = tmp_path / "busy_timeout.sqlite3"
    engine = create_database_engine(db_path)
    try:
        with engine.connect() as conn:
            timeout = conn.execute(text("PRAGMA busy_timeout")).scalar_one()
        assert timeout == BUSY_TIMEOUT_MS
    finally:
        engine.dispose()


def test_foreign_key_violation_rejected(tmp_path: Path) -> None:
    db_path = tmp_path / "fk_violation.sqlite3"
    engine = create_database_engine(db_path)
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE parent (id INTEGER PRIMARY KEY)"))
            conn.execute(
                text(
                    "CREATE TABLE child ("
                    "id INTEGER PRIMARY KEY, "
                    "parent_id INTEGER NOT NULL REFERENCES parent(id)"
                    ")"
                )
            )

        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(text("INSERT INTO child (id, parent_id) VALUES (1, 999)"))
    finally:
        engine.dispose()


def test_transaction_rollback_on_failure(tmp_path: Path) -> None:
    db_path = tmp_path / "rollback_test.sqlite3"
    engine = create_database_engine(db_path)
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL)"))

        with pytest.raises(RuntimeError, match="forced failure"), engine.begin() as conn:
            conn.execute(text("INSERT INTO items (id, name) VALUES (1, 'Dipirona')"))
            raise RuntimeError("forced failure")

        with engine.connect() as conn:
            count = conn.execute(text("SELECT COUNT(*) FROM items")).scalar_one()
        assert count == 0
    finally:
        engine.dispose()


def test_database_path_with_spaces_and_unicode(tmp_path: Path) -> None:
    unicode_dir = tmp_path / "CAPS AD — Estoque" / "Dados Técnicos"
    unicode_dir.mkdir(parents=True, exist_ok=True)
    db_path = unicode_dir / "medicações & insumos.sqlite3"

    engine = create_database_engine(db_path)
    try:
        with engine.connect() as conn:
            result = conn.execute(text("SELECT 1")).scalar_one()
        assert result == 1
        assert db_path.exists()
    finally:
        engine.dispose()
