from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import Engine, func, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from farmacaps.infrastructure.database import create_database_engine
from farmacaps.infrastructure.models import Base, User, UserRole

SYNTHETIC_HASH_PLACEHOLDER = "synthetic-non-usable-hash-fixture"
FIXED_UTC_NOW = datetime(2026, 12, 3, 18, 0, 0, tzinfo=UTC)


@pytest.fixture
def db_engine(tmp_path: Path) -> Iterator[Engine]:
    engine = create_database_engine(tmp_path / "user_models_test.sqlite3")
    Base.metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def test_users_table_exists_and_existing_tables_preserved(db_engine: Engine) -> None:
    tables = set(inspect(db_engine).get_table_names())
    assert {
        "users",
        "products",
        "conversions",
        "lots",
        "stock_movements",
        "stock_movement_items",
    }.issubset(tables)


def test_no_automatically_provisioned_users(db_engine: Engine) -> None:
    with Session(db_engine) as session:
        count = session.scalar(select(func.count(User.id)))
        assert count == 0


@pytest.mark.parametrize(
    ("role", "username"),
    [
        (UserRole.TECHNICAL_ADMIN, "admin.tecnico_01"),
        (UserRole.NURSING_COORDINATOR, "coord.enfermagem-1"),
        (UserRole.NURSING_TECHNICIAN, "tec.enfermagem_2"),
        (UserRole.READ_ONLY, "consulta_psiquiatria"),
    ],
)
def test_persists_all_four_user_roles_and_utc_created_at(
    db_engine: Engine, role: UserRole, username: str
) -> None:
    with Session(db_engine) as session:
        user = User(
            username=username,
            display_name=f"Profissional {role.value}",
            password_hash=SYNTHETIC_HASH_PLACEHOLDER,
            role=role.value,
            active=True,
            created_at=FIXED_UTC_NOW,
        )
        session.add(user)
        session.commit()
        user_id = user.id

    with Session(db_engine) as session:
        loaded = session.get(User, user_id)
        assert loaded is not None
        assert loaded.username == username
        assert loaded.role == role.value
        assert loaded.active is True
        assert loaded.created_at.replace(tzinfo=UTC) == FIXED_UTC_NOW


@pytest.mark.parametrize("active_flag", [True, False])
def test_persists_active_and_inactive_users(db_engine: Engine, active_flag: bool) -> None:
    with Session(db_engine) as session:
        user = User(
            username=f"usuario_{int(active_flag)}",
            display_name="Profissional Teste",
            password_hash=SYNTHETIC_HASH_PLACEHOLDER,
            role=UserRole.NURSING_TECHNICIAN.value,
            active=active_flag,
            created_at=FIXED_UTC_NOW,
        )
        session.add(user)
        session.commit()
        user_id = user.id

    with Session(db_engine) as session:
        loaded = session.get(User, user_id)
        assert loaded is not None
        assert loaded.active is active_flag


def test_rejects_duplicate_username(db_engine: Engine) -> None:
    with Session(db_engine) as session:
        session.add(
            User(
                username="usuario.unico",
                display_name="Primeiro Usuário",
                password_hash=SYNTHETIC_HASH_PLACEHOLDER,
                role=UserRole.NURSING_TECHNICIAN.value,
                active=True,
                created_at=FIXED_UTC_NOW,
            )
        )
        session.commit()

    with pytest.raises(IntegrityError), Session(db_engine) as session:
        session.add(
            User(
                username="usuario.unico",
                display_name="Segundo Usuário",
                password_hash=SYNTHETIC_HASH_PLACEHOLDER,
                role=UserRole.READ_ONLY.value,
                active=True,
                created_at=FIXED_UTC_NOW,
            )
        )
        session.commit()


@pytest.mark.parametrize(
    "bad_username",
    [
        None,
        "",
        "ab",
        "a" * 65,
        "user name",
        "User.name",
        "usuário",
        "user@caps",
        "user/1",
    ],
    ids=[
        "null",
        "empty",
        "too_short",
        "too_long",
        "with_space",
        "uppercase",
        "non_ascii",
        "at_symbol",
        "slash",
    ],
)
def test_rejects_invalid_username_at_db_level(
    db_engine: Engine, bad_username: str | None
) -> None:
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users "
                "(username, display_name, password_hash, role, active, created_at) "
                "VALUES (:username, 'Nome Válido', :hash, 'READ_ONLY', 1, '2026-12-03 18:00:00')"
            ),
            {"username": bad_username, "hash": SYNTHETIC_HASH_PLACEHOLDER},
        )


@pytest.mark.parametrize(
    "bad_display_name",
    [None, "", "   ", "x" * 151],
    ids=["null", "empty", "spaces_only", "too_long"],
)
def test_rejects_invalid_display_name_at_db_level(
    db_engine: Engine, bad_display_name: str | None
) -> None:
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users "
                "(username, display_name, password_hash, role, active, created_at) "
                "VALUES ('valid_user', :display_name, :hash, 'READ_ONLY', 1, '2026-12-03 18:00:00')"
            ),
            {"display_name": bad_display_name, "hash": SYNTHETIC_HASH_PLACEHOLDER},
        )


@pytest.mark.parametrize("bad_hash", [None, "", "   "])
def test_rejects_empty_or_null_password_hash_at_db_level(
    db_engine: Engine, bad_hash: str | None
) -> None:
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users "
                "(username, display_name, password_hash, role, active, created_at) "
                "VALUES ('valid_user', 'Nome Válido', :hash, 'READ_ONLY', 1, '2026-12-03 18:00:00')"
            ),
            {"hash": bad_hash},
        )


@pytest.mark.parametrize("bad_role", [None, "", "ADMIN", "PATIENT"])
def test_rejects_invalid_or_null_role_at_db_level(
    db_engine: Engine, bad_role: str | None
) -> None:
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users "
                "(username, display_name, password_hash, role, active, created_at) "
                "VALUES ('valid_user', 'Nome Válido', :hash, :role, 1, '2026-12-03 18:00:00')"
            ),
            {"hash": SYNTHETIC_HASH_PLACEHOLDER, "role": bad_role},
        )


@pytest.mark.parametrize("bad_active", [None, -1, 2, "true", 1.5])
def test_rejects_invalid_active_values_via_direct_sql(
    db_engine: Engine, bad_active: object
) -> None:
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users "
                "(username, display_name, password_hash, role, active, created_at) "
                "VALUES ('valid_user', 'Nome Válido', :hash, 'READ_ONLY', :active, "
                "'2026-12-03 18:00:00')"
            ),
            {"hash": SYNTHETIC_HASH_PLACEHOLDER, "active": bad_active},
        )


def test_rejects_missing_required_created_at_and_rolls_back(db_engine: Engine) -> None:
    with Session(db_engine) as session:
        session.add(
            User(
                username="user_ok",
                display_name="Usuário Ok",
                password_hash=SYNTHETIC_HASH_PLACEHOLDER,
                role=UserRole.READ_ONLY.value,
                active=True,
                created_at=FIXED_UTC_NOW,
            )
        )
        session.commit()

    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users "
                "(username, display_name, password_hash, role, active) "
                "VALUES ('user_no_ts', 'Sem Timestamp', :hash, 'READ_ONLY', 1)"
            ),
            {"hash": SYNTHETIC_HASH_PLACEHOLDER},
        )

    with Session(db_engine) as session:
        assert session.scalar(select(func.count(User.id))) == 1


# ---------------------------------------------------------------------------
# FC-009 & FC-010 regression tests: NUL characters & ASCII whitespace-only
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "nul_username",
    [
        "abc\x00UPPER",
        "abc\x00" + ("x" * 100),
    ],
    ids=["nul_followed_by_uppercase", "nul_followed_by_overlong_tail"],
)
def test_fc009_rejects_username_with_nul_character_via_direct_sql(
    db_engine: Engine, nul_username: str
) -> None:
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users "
                "(username, display_name, password_hash, role, active, created_at) "
                "VALUES (:username, 'Nome Válido', :hash, 'READ_ONLY', 1, '2026-12-03 18:00:00')"
            ),
            {"username": nul_username, "hash": SYNTHETIC_HASH_PLACEHOLDER},
        )


def test_fc009_rejects_display_name_with_nul_character_via_direct_sql(
    db_engine: Engine,
) -> None:
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users "
                "(username, display_name, password_hash, role, active, created_at) "
                "VALUES ('valid_user', :display_name, :hash, 'READ_ONLY', 1, "
                "'2026-12-03 18:00:00')"
            ),
            {"display_name": "Maria\x00Silva", "hash": SYNTHETIC_HASH_PLACEHOLDER},
        )


def test_fc009_rejects_password_hash_with_nul_character_via_direct_sql(
    db_engine: Engine,
) -> None:
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users "
                "(username, display_name, password_hash, role, active, created_at) "
                "VALUES ('valid_user', 'Nome Válido', :hash, 'READ_ONLY', 1, "
                "'2026-12-03 18:00:00')"
            ),
            {"hash": "hash\x00tail"},
        )


@pytest.mark.parametrize(
    "blank_value",
    [
        "\t\n",
        "\r\n\t ",
        "\x0b\x0c",
        " \t\n\x0b\x0c\r ",
    ],
    ids=["tabs_and_lf", "crlf_tab_space", "vtab_and_ff", "all_ascii_whitespace"],
)
def test_fc010_rejects_ascii_whitespace_only_display_name_and_password_hash(
    db_engine: Engine, blank_value: str
) -> None:
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users "
                "(username, display_name, password_hash, role, active, created_at) "
                "VALUES ('valid_user_1', :display_name, :hash, 'READ_ONLY', 1, "
                "'2026-12-03 18:00:00')"
            ),
            {"display_name": blank_value, "hash": SYNTHETIC_HASH_PLACEHOLDER},
        )

    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users "
                "(username, display_name, password_hash, role, active, created_at) "
                "VALUES ('valid_user_2', 'Nome Válido', :hash, 'READ_ONLY', 1, "
                "'2026-12-03 18:00:00')"
            ),
            {"hash": blank_value},
        )


def test_fc010_accepts_valid_display_name_with_accents_and_internal_spaces(
    db_engine: Engine,
) -> None:
    with db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO users "
                "(username, display_name, password_hash, role, active, created_at) "
                "VALUES ('enf.joao', :display_name, :hash, 'NURSING_COORDINATOR', 1, "
                "'2026-12-03 18:00:00')"
            ),
            {
                "display_name": "João da Conceição Ávila",
                "hash": SYNTHETIC_HASH_PLACEHOLDER,
            },
        )

    with Session(db_engine) as session:
        user = session.scalar(select(User).where(User.username == "enf.joao"))
        assert user is not None
        assert user.display_name == "João da Conceição Ávila"
