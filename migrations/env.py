"""Run explicit, local SQLite migrations with the application engine."""
from pathlib import Path

from alembic import context
from sqlalchemy import inspect, text

from farmacaps.infrastructure.database import (
    SQLITE_BEGIN_IMMEDIATE_OPTION,
    create_database_engine,
)
from farmacaps.infrastructure.models import Base


def run_migrations_online() -> None:
    raw_path = context.get_x_argument(as_dictionary=True).get("db_path")
    if not raw_path or not raw_path.strip() or raw_path == ":memory:":
        raise RuntimeError("Informe -x db_path=<caminho do arquivo SQLite> explicitamente.")
    path = Path(raw_path).expanduser().resolve()
    if not path.parent.is_dir() or (path.exists() and not path.is_file()):
        raise RuntimeError("O destino deve ser um arquivo em um diretório existente.")

    engine = create_database_engine(path)
    try:
        with engine.connect().execution_options(
            **{SQLITE_BEGIN_IMMEDIATE_OPTION: True}
        ) as connection:
            # Explicit BEGIN IMMEDIATE from the application engine makes SQLite DDL
            # and Alembic's version update part of a single transaction.
            context.configure(
                connection=connection,
                target_metadata=Base.metadata,
                transactional_ddl=True,
                render_as_batch=True,
                compare_type=True,
                compare_server_default=True,
            )
            with context.begin_transaction():
                tables = set(inspect(connection).get_table_names())
                objects = connection.execute(text(
                    "SELECT name FROM sqlite_master "
                    "WHERE substr(name, 1, 7) != 'sqlite_' "
                    "AND name != 'alembic_version'"
                )).scalars().all()
                has_version = (
                    "alembic_version" in tables
                    and connection.execute(text(
                        "SELECT version_num FROM alembic_version LIMIT 1"
                    )).first() is not None
                )
                if objects and not has_version:
                    raise RuntimeError(
                        "Banco não vazio sem revisão Alembic; migração automática recusada. "
                        "Preserve o arquivo e defina uma política de migração explícita."
                    )
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    raise RuntimeError("Migração offline (--sql) não é suportada nesta fase.")
run_migrations_online()
