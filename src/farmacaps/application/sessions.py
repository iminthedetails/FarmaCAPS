"""One process-local session, issued only after internal credential verification."""

import re
import secrets
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from threading import RLock

from sqlalchemy import Engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from farmacaps.application.authentication import AuthenticationError, AuthenticationService
from farmacaps.infrastructure.database import SQLITE_BEGIN_IMMEDIATE_OPTION
from farmacaps.infrastructure.models import User, UserRole, UserSecurityState

_SECOND = 1_000_000_000
_IDLE = 5 * 60 * _SECOND
_ABSOLUTE = 8 * 60 * 60 * _SECOND
_RECENT = 5 * 60 * _SECOND
_DENIED = "Sessão indisponível ou não autorizada."
_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")


class SessionError(RuntimeError):
    """Generic refusal; never includes a session token or credentials."""


@dataclass(frozen=True, slots=True)
class SessionIdentity:
    """Read-only informational snapshot, never an authorization credential."""

    user_id: int
    role: UserRole
    credential_revision: int
    must_change_password: bool


@dataclass(slots=True)
class _SessionState:
    token: str = field(repr=False)
    identity: SessionIdentity
    issued_at: int
    last_activity: int


def _identity(session: Session, user_id: int) -> SessionIdentity:
    user = session.get(User, user_id)
    state = session.get(UserSecurityState, user_id)
    if (
        user is None or user.active is not True or state is None
        or type(state.credential_revision) is not int or state.credential_revision < 0
        or type(state.must_change_password) is not bool
    ):
        raise SessionError(_DENIED)
    return SessionIdentity(user_id, UserRole(user.role), state.credential_revision,
                           state.must_change_password)


class SessionManager:
    """Trusted application component; one instance per application process.

    No caller-supplied VerifiedCredentials or identity can issue a session.
    Session validation here is not yet authorization of operational services.
    """

    def __init__(
        self, engine: Engine, *, monotonic_ns: Callable[[], int] | None = None,
        utc_now: Callable[[], datetime] | None = None,
    ) -> None:
        self._engine = engine
        self._auth = AuthenticationService(engine, utc_now=utc_now)
        self._clock = monotonic_ns or time.monotonic_ns
        self._lock = RLock()
        self._current: _SessionState | None = None
        self._last_clock: int | None = None

    def _now(self) -> int:
        value = self._clock()
        if (type(value) is not int or value < 0
                or (self._last_clock is not None and value < self._last_clock)):
            self._current = None
            raise SessionError(_DENIED)
        self._last_clock = value
        return value

    def login(self, username: str, password: str) -> str:
        """Replace the previous session, even if the new login fails."""
        with self._lock:
            self._current = None
            try:
                self._now()
                verified = self._auth.verify(username, password)
                issued = self._now()
                expected = SessionIdentity(verified.user_id, verified.role,
                                           verified.credential_revision,
                                           verified.must_change_password)
                with Session(self._engine) as session, session.begin():
                    current = _identity(session, verified.user_id)
                    if current != expected:
                        raise SessionError(_DENIED)
                now = self._now()
                if now - issued >= _IDLE:
                    raise SessionError(_DENIED)
                token = secrets.token_urlsafe(32)
                self._current = _SessionState(token, current, issued, issued)
                return token
            except (AuthenticationError, SQLAlchemyError, ValueError, OverflowError):
                raise SessionError(_DENIED) from None

    def _matching(self, token: str) -> _SessionState:
        current = self._current
        if (current is None or type(token) is not str or len(token) != 43
                or _TOKEN_PATTERN.fullmatch(token) is None
                or not secrets.compare_digest(token, current.token)):
            raise SessionError(_DENIED)
        return current

    def _check_expiry(self, state: _SessionState, now: int) -> None:
        if now - state.last_activity >= _IDLE or now - state.issued_at >= _ABSOLUTE:
            self._current = None
            raise SessionError(_DENIED)

    def _resolve(self, token: str, *, allow_password_change: bool, recent: bool,
                 activity: bool) -> SessionIdentity:
        with self._lock:
            state = self._matching(token)
            try:
                self._check_expiry(state, self._now())
                with Session(self._engine) as session, session.begin():
                    current = _identity(session, state.identity.user_id)
                    if current != state.identity:
                        raise SessionError(_DENIED)
                now = self._now()
                self._check_expiry(state, now)
            except (SessionError, SQLAlchemyError, ValueError, OverflowError):
                self._current = None
                raise SessionError(_DENIED) from None
            if current.must_change_password and not allow_password_change:
                raise SessionError(_DENIED)
            if recent and now - state.issued_at >= _RECENT:
                raise SessionError(_DENIED)
            if activity:
                state.last_activity = now
            return current

    def require_session(self, token: str, *, recent: bool = False) -> SessionIdentity:
        """Validate normal session without extending inactivity (e.g. polling)."""
        return self._resolve(token, allow_password_change=False, recent=recent, activity=False)

    def password_change_session(self, token: str) -> SessionIdentity:
        """Restricted identity for future password-change use case; not general access."""
        return self._resolve(token, allow_password_change=True, recent=True, activity=False)

    def record_activity(self, token: str) -> None:
        """Trusted UI event adapter only; do not call from background refresh."""
        self._resolve(token, allow_password_change=False, recent=False, activity=True)

    def logout(self, token: str) -> None:
        """Idempotent; stale tokens cannot revoke a replacement session."""
        with self._lock:
            try:
                self._matching(token)
            except SessionError:
                return
            self._current = None

    def lock(self) -> None:
        """Trusted lifecycle hook (including Windows lock/suspend, to be wired later)."""
        with self._lock:
            self._current = None

    @contextmanager
    def _authorized_write(self, token: str, *, recent: bool = True,
                          allow_password_change: bool = False
                          ) -> Iterator[tuple[Session, SessionIdentity]]:
        """Trusted use-case boundary: session lock, then SQLite write lock.

        The caller must check the specific permission before any effects.
        Do not perform KDFs or open another database transaction inside it.
        """
        with self._lock:
            state = self._matching(token)
            self._check_expiry(state, self._now())
            try:
                with self._engine.connect().execution_options(
                    **{SQLITE_BEGIN_IMMEDIATE_OPTION: True}
                ) as connection, Session(connection, autoflush=False) as session, session.begin():
                    session.connection()
                    current = _identity(session, state.identity.user_id)
                    if current != state.identity:
                        self._current = None
                        raise SessionError(_DENIED)
                    now = self._now()
                    self._check_expiry(state, now)
                    if current.must_change_password and not allow_password_change:
                        raise SessionError(_DENIED)
                    if recent and now - state.issued_at >= _RECENT:
                        raise SessionError(_DENIED)
                    yield session, current
                    session.flush()
                    self._check_expiry(state, self._now())
                    if recent and self._last_clock is not None and (
                        self._last_clock - state.issued_at >= _RECENT
                    ):
                        raise SessionError(_DENIED)
            except (SQLAlchemyError, ValueError, OverflowError):
                self._current = None
                raise SessionError(_DENIED) from None

    @contextmanager
    def _authorized_read(self, token: str) -> Iterator[tuple[Session, SessionIdentity]]:
        """Trusted read boundary: identity and data share one read transaction.

        No activity renewal. Close rolls back the read transaction; callers must
        not commit, write, or start a second database transaction inside it.
        """
        with self._lock:
            state = self._matching(token)
            self._check_expiry(state, self._now())
            try:
                with Session(self._engine, autoflush=False) as session:
                    session.connection()
                    current = _identity(session, state.identity.user_id)
                    if current != state.identity:
                        self._current = None
                        raise SessionError(_DENIED)
                    self._check_expiry(state, self._now())
                    if current.must_change_password:
                        raise SessionError(_DENIED)
                    yield session, current
                    self._check_expiry(state, self._now())
            except (SQLAlchemyError, ValueError, OverflowError):
                self._current = None
                raise SessionError(_DENIED) from None
