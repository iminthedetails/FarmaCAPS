"""Internal credential verification. No session or authorization is granted here."""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import Engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from farmacaps.infrastructure.database import SQLITE_BEGIN_IMMEDIATE_OPTION
from farmacaps.infrastructure.models import (
    LoginEvent,
    LoginLimit,
    User,
    UserRole,
    UserSecurityState,
)
from farmacaps.infrastructure.passwords import (
    PasswordCredentials,
    PasswordHashError,
    _is_supported_hash,
)

# Public dummy credential, random input discarded. Its result is never accepted.
_DUMMY = ("$argon2id$v=19$m=65536,t=3,p=1$oaSdegs9ukvOCOjXdWVUhA$"
          "NEb/4G2ZJIubHLas7N8s3+yGnXhyhITKe78WcDmslds")
_WINDOW = timedelta(minutes=5)
_GENERIC = "Não foi possível autenticar."


class AuthenticationError(RuntimeError):
    """Generic denial, including temporary throttling or infrastructure failure."""


@dataclass(frozen=True, slots=True)
class VerifiedCredentials:
    """Internal handoff only, not a session or authority to perform any operation."""

    user_id: int
    credential_revision: int
    must_change_password: bool
    verified_at: datetime
    role: UserRole


@dataclass(frozen=True, slots=True)
class _Account:
    id: int
    password_hash: str = field(repr=False)
    role: str
    active: bool
    created_at: datetime
    revision: int | None
    must_change: bool | None


def _stored_utc(value: datetime) -> datetime:
    if not isinstance(value, datetime):
        raise AuthenticationError(_GENERIC)
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _account(session: Session, username: str) -> _Account | None:
    if not isinstance(username, str) or re.fullmatch(r"[a-z0-9._-]{3,64}", username) is None:
        return None
    user = session.scalar(select(User).where(User.username == username))
    if user is None:
        return None
    state = session.get(UserSecurityState, user.id)
    return _Account(user.id, user.password_hash, user.role, user.active,
                    _stored_utc(user.created_at),
                    state.credential_revision if state else None,
                    state.must_change_password if state else None)


def _usable(account: _Account | None, now: datetime) -> bool:
    return (account is not None and account.active is True and account.id > 0
            and account.created_at <= now and account.role in {role.value for role in UserRole}
            and account.revision is not None and type(account.revision) is int
            and account.revision >= 0
            and type(account.must_change) is bool)


def _limits(session: Session, account: _Account | None, now: datetime) -> None:
    for scope in (0,) if account is None else (0, account.id):
        row = session.get(LoginLimit, scope)
        if row is not None and (
            now < _stored_utc(row.last_seen_at) or now < _stored_utc(row.blocked_until)
        ):
            raise AuthenticationError(_GENERIC)


def _record_limit(session: Session, scope: int, now: datetime, success: bool) -> None:
    row = session.get(LoginLimit, scope)
    if row is None:
        row = LoginLimit(scope_id=scope, user_id=scope or None, failures=0,
                         window_started_at=now, last_seen_at=now, blocked_until=now)
        session.add(row)
    if now - _stored_utc(row.window_started_at) >= _WINDOW or (success and scope != 0):
        row.failures = 0
        row.window_started_at = now
    row.last_seen_at = now
    if not success:
        row.failures = min(10, row.failures + 1)
        if row.failures >= 5:
            row.blocked_until = now + timedelta(seconds=min(60, 2 ** (row.failures - 4)))


class AuthenticationService:
    """Trusted internal service; callers must not treat its DTO as a session token."""

    def __init__(self, engine: Engine, *, utc_now: Callable[[], datetime] | None = None) -> None:
        self._engine = engine
        self._clock = utc_now or (lambda: datetime.now(UTC))
        self._credentials = PasswordCredentials()

    def _now(self) -> datetime:
        value = self._clock()
        if not isinstance(value, datetime) or value.utcoffset() is None:
            raise AuthenticationError(_GENERIC)
        return value.astimezone(UTC)

    def verify(self, username: str, password: str) -> VerifiedCredentials:
        """Verify outside write lock, then recheck identity and persist outcome atomically."""
        try:
            with Session(self._engine) as session, session.begin():
                now = self._now()
                # No authentication or audit writes before explicit installation.
                if session.scalar(select(User.id).limit(1)) is None:
                    raise AuthenticationError(_GENERIC)
                account = _account(session, username)
                _limits(session, account, now)
            usable = _usable(account, now)
            encoded = account.password_hash if usable and account is not None else _DUMMY
            checked = self._credentials.verify_password(password, encoded)
            # Malformed stored hashes may fail before KDF; dummy work on this path too.
            if usable and not checked.matches and not _is_supported_hash(encoded):
                self._credentials.verify_password(password, _DUMMY)
            replacement = (self._credentials.hash_password(password)
                           if usable and checked.matches and checked.needs_rehash else None)
            result: VerifiedCredentials | None = None
            with self._engine.connect().execution_options(
                **{SQLITE_BEGIN_IMMEDIATE_OPTION: True}
            ) as connection, Session(connection, autoflush=False) as session, session.begin():
                session.connection()
                final_now = self._now()
                if final_now < now:
                    raise AuthenticationError(_GENERIC)
                current = _account(session, username)
                _limits(session, current, final_now)
                success = (usable and checked.matches and current == account
                           and _usable(current, final_now))
                if success and current is not None and current.revision is not None:
                    if replacement is not None:
                        user = session.get(User, current.id)
                        if user is None:
                            raise AuthenticationError(_GENERIC)
                        user.password_hash = replacement
                    result = VerifiedCredentials(current.id, current.revision,
                                                 bool(current.must_change), final_now,
                                                 UserRole(current.role))
                _record_limit(session, 0, final_now, success)
                if current is not None:
                    _record_limit(session, current.id, final_now, success)
                session.add(LoginEvent(target_user_id=current.id if current else None,
                                       result="SUCCESS" if success else "DENIED",
                                       occurred_at=final_now))
                session.flush()
            if result is None:
                raise AuthenticationError(_GENERIC)
            return result
        except (SQLAlchemyError, ValueError, OverflowError, PasswordHashError):
            raise AuthenticationError(_GENERIC) from None
