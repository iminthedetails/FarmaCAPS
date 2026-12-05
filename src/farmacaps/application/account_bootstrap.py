"""Explicit trusted local installation step; not an authenticated account-management API."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from farmacaps.infrastructure.database import SQLITE_BEGIN_IMMEDIATE_OPTION
from farmacaps.infrastructure.models import SecurityEvent, User, UserRole, UserSecurityState
from farmacaps.infrastructure.passwords import PasswordCredentials

_REVISION = "0005_account_administration"
# Deliberately require a clean installation, not just an empty users table.
_INSTALLATION_TABLES = (
    "users", "user_security_state", "security_events", "login_events", "login_limits",
    "account_events",
    "products", "conversions", "lots",
    "stock_movements", "stock_movement_items", "audit_events", "inventory_sessions",
    "inventory_lines", "replenishment_requests", "replenishment_lines", "replenishment_receipts",
)


class BootstrapError(RuntimeError):
    """Provisioning failed without exposing credential material."""


@dataclass(frozen=True, slots=True)
class BootstrapAccount:
    id: int
    username: str
    display_name: str
    role: UserRole
    created_at: datetime


def _validate_identity(username: str, display_name: str) -> None:
    if not isinstance(username, str) or re.fullmatch(r"[a-z0-9._-]{3,64}", username) is None:
        raise BootstrapError("Nome de usuário inválido.")
    if (not isinstance(display_name, str) or not display_name.strip()
            or len(display_name) > 150 or "\x00" in display_name):
        raise BootstrapError("Nome de exibição inválido.")
    try:
        display_name.encode("utf-8")
    except UnicodeError:
        raise BootstrapError("Nome de exibição inválido.") from None


class AccountBootstrap:
    """Called only by the future explicit, institution-authorized setup workflow."""

    def __init__(self, engine: Engine, *, utc_now: Callable[[], datetime] | None = None) -> None:
        self._engine = engine
        self._utc_now = utc_now or (lambda: datetime.now(UTC))
        self._credentials = PasswordCredentials()

    def provision(self, username: str, display_name: str, password: str) -> BootstrapAccount:
        """Create exactly the first technical administrator and audit it atomically."""
        _validate_identity(username, display_name)
        # Do not hold the SQLite write lock while performing the expensive KDF.
        password_hash = self._credentials.hash_password(password)
        try:
            with self._engine.connect().execution_options(
                **{SQLITE_BEGIN_IMMEDIATE_OPTION: True}
            ) as connection, Session(connection, autoflush=False) as session, session.begin():
                session.connection()
                revisions = session.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalars().all()
                if revisions != [_REVISION]:
                    raise BootstrapError("Revisão de banco incompatível com provisionamento.")
                for table in _INSTALLATION_TABLES:
                    if session.execute(text(f"SELECT 1 FROM {table} LIMIT 1")).first() is not None:
                        raise BootstrapError(
                            "Provisionamento permitido somente em banco novo e vazio."
                        )
                now = self._utc_now()
                if not isinstance(now, datetime) or now.utcoffset() is None:
                    raise BootstrapError("Relógio sem referência UTC válida.")
                now = now.astimezone(UTC)
                user = User(
                    username=username, display_name=display_name, password_hash=password_hash,
                    role=UserRole.TECHNICAL_ADMIN.value, active=True, created_at=now,
                )
                session.add(user)
                session.flush()
                session.add(UserSecurityState(user_id=user.id, credential_revision=0,
                                              must_change_password=False))
                session.add(SecurityEvent(
                    event_type="ADMIN_BOOTSTRAPPED", actor_id=None, target_user_id=user.id,
                    result="SUCCESS", occurred_at=now,
                ))
                session.flush()
                result = BootstrapAccount(
                    user.id, username, display_name, UserRole.TECHNICAL_ADMIN, now
                )
            return result
        except SQLAlchemyError:
            # SQLAlchemy exceptions can contain bound SQL parameters, including hashes.
            raise BootstrapError("Falha de persistência no provisionamento.") from None
