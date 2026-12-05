"""Authenticated account writes; no caller-supplied actor or permission claims."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from farmacaps.application.account_bootstrap import _validate_identity
from farmacaps.application.authentication import AuthenticationService, _stored_utc
from farmacaps.application.sessions import SessionIdentity, SessionManager
from farmacaps.infrastructure.models import (
    AccountEvent,
    User,
    UserRole,
    UserSecurityState,
)
from farmacaps.infrastructure.passwords import PasswordCredentials

_MAX_INT = 2**63 - 1


class AccountError(RuntimeError):
    """Account operation refused; never contains credential material."""


@dataclass(frozen=True, slots=True)
class AccountSnapshot:
    id: int
    username: str
    display_name: str
    role: UserRole
    active: bool
    created_at: datetime
    credential_revision: int
    must_change_password: bool


def _snapshot(user: User, state: UserSecurityState) -> AccountSnapshot:
    return AccountSnapshot(user.id, user.username, user.display_name, UserRole(user.role),
                           user.active, _stored_utc(user.created_at), state.credential_revision,
                           state.must_change_password)


def _admin(identity: SessionIdentity) -> None:
    if identity.role is not UserRole.TECHNICAL_ADMIN:
        raise AccountError("Operação administrativa não autorizada.")


def _target(session: Session, identity: SessionIdentity, user_id: int,
            *, own: bool = False) -> tuple[User, UserSecurityState]:
    if type(user_id) is not int or not 0 < user_id <= _MAX_INT:
        raise AccountError("Conta inválida.")
    if (user_id == identity.user_id) != own:
        raise AccountError("Operação sobre a própria conta não autorizada neste fluxo.")
    user = session.get(User, user_id)
    state = session.get(UserSecurityState, user_id)
    if user is None or state is None:
        raise AccountError("Conta indisponível.")
    return user, state


def _role(role: UserRole) -> None:
    if not isinstance(role, UserRole):
        raise AccountError("Perfil inválido.")


def _increment(state: UserSecurityState) -> None:
    if type(state.credential_revision) is not int or not 0 <= state.credential_revision < _MAX_INT:
        raise AccountError("Revisão de credencial inválida ou esgotada.")
    state.credential_revision += 1


def _preserve_last(session: Session, user: User) -> None:
    if not user.active or user.role not in (UserRole.TECHNICAL_ADMIN, UserRole.NURSING_COORDINATOR):
        return
    count = session.scalar(select(func.count()).select_from(User).join(
        UserSecurityState, User.id == UserSecurityState.user_id
    ).where(User.active.is_(True), User.role == user.role, User.id != user.id))
    if not count:
        raise AccountError("Não é permitido remover o último perfil responsável ativo.")


class AccountAdministration:
    """Use the same trusted SessionManager as the UI; all writes require recent login."""

    def __init__(self, sessions: SessionManager, *, utc_now: Callable[[], datetime] | None = None
                 ) -> None:
        self._sessions = sessions
        self._utc_now = utc_now or (lambda: datetime.now(UTC))
        self._credentials = PasswordCredentials()
        self._auth = AuthenticationService(sessions._engine, utc_now=utc_now)

    def _audit(self, session: Session, identity: SessionIdentity, user: User,
               state: UserSecurityState, event_type: str) -> None:
        now = self._utc_now()
        if not isinstance(now, datetime) or now.utcoffset() is None:
            raise AccountError("Relógio inválido.")
        now = now.astimezone(UTC)
        actor = session.get(User, identity.user_id)
        latest = session.scalar(select(func.max(AccountEvent.occurred_at)))
        # SQLite returns naive datetimes for typed timestamp columns; use UTC convention.
        if (actor is None or now < _stored_utc(actor.created_at)
                or now < _stored_utc(user.created_at)
                or (latest is not None and now < _stored_utc(latest))):
            raise AccountError("Cronologia administrativa inválida.")
        session.add(AccountEvent(event_type=event_type, actor_id=identity.user_id,
                                 target_user_id=user.id, role_after=user.role,
                                 active_after=user.active, revision_after=state.credential_revision,
                                 occurred_at=now))

    def create_account(self, token: str, username: str, display_name: str,
                       role: UserRole, temporary_password: str) -> AccountSnapshot:
        _admin(self._sessions.require_session(token, recent=True))
        _validate_identity(username, display_name)
        _role(role)
        encoded = self._credentials.hash_password(temporary_password)
        with self._sessions._authorized_write(token) as (session, identity):
            _admin(identity)
            if session.scalar(select(User.id).where(User.username == username)) is not None:
                raise AccountError("Nome de usuário indisponível.")
            now = self._utc_now()
            if not isinstance(now, datetime) or now.utcoffset() is None:
                raise AccountError("Relógio inválido.")
            user = User(username=username, display_name=display_name, role=role.value,
                        password_hash=encoded, active=True, created_at=now.astimezone(UTC))
            session.add(user)
            session.flush()
            state = UserSecurityState(user_id=user.id, credential_revision=0,
                                      must_change_password=True)
            session.add(state)
            self._audit(session, identity, user, state, "ACCOUNT_CREATED")
            return _snapshot(user, state)

    def change_role(self, token: str, user_id: int, role: UserRole) -> AccountSnapshot:
        _role(role)
        with self._sessions._authorized_write(token) as (session, identity):
            _admin(identity)
            user, state = _target(session, identity, user_id)
            if user.role != role.value:
                _preserve_last(session, user)
                _increment(state)
                user.role = role.value
                self._audit(session, identity, user, state, "ROLE_CHANGED")
            return _snapshot(user, state)

    def set_active(self, token: str, user_id: int, active: bool) -> AccountSnapshot:
        if type(active) is not bool:
            raise AccountError("Situação inválida.")
        with self._sessions._authorized_write(token) as (session, identity):
            _admin(identity)
            user, state = _target(session, identity, user_id)
            if user.active != active:
                if not active:
                    _preserve_last(session, user)
                _increment(state)
                user.active = active
                self._audit(session, identity, user, state,
                            "ACCOUNT_ACTIVATED" if active else "ACCOUNT_DEACTIVATED")
            return _snapshot(user, state)

    def reset_password(self, token: str, user_id: int,
                       temporary_password: str) -> AccountSnapshot:
        _admin(self._sessions.require_session(token, recent=True))
        encoded = self._credentials.hash_password(temporary_password)
        with self._sessions._authorized_write(token) as (session, identity):
            _admin(identity)
            user, state = _target(session, identity, user_id)
            _increment(state)
            user.password_hash = encoded
            state.must_change_password = True
            self._audit(session, identity, user, state, "PASSWORD_RESET")
            return _snapshot(user, state)

    def change_own_password(self, token: str, current_password: str,
                            new_password: str) -> None:
        identity = self._sessions.password_change_session(token)
        with Session(self._sessions._engine) as session, session.begin():
            user, _ = _target(session, identity, identity.user_id, own=True)
            username = user.username
        if current_password == new_password:
            raise AccountError("A nova senha deve ser diferente da atual.")
        encoded = self._credentials.hash_password(new_password)
        # Re-use persistent rate limits and login auditing; no unthrottled verification path.
        verified = self._auth.verify(username, current_password)
        if (verified.user_id != identity.user_id or verified.role != identity.role
                or verified.credential_revision != identity.credential_revision
                or verified.must_change_password != identity.must_change_password):
            raise AccountError("Credencial alterada durante a operação.")
        with self._sessions._authorized_write(token, allow_password_change=True) as (session, current):
            if current != identity:
                raise AccountError("Sessão alterada durante a operação.")
            user, state = _target(session, current, current.user_id, own=True)
            _increment(state)
            user.password_hash = encoded
            state.must_change_password = False
            self._audit(session, current, user, state, "PASSWORD_CHANGED")
        # Revision invalidates all existing sessions, including this one. No implicit login.
        self._sessions.logout(token)
