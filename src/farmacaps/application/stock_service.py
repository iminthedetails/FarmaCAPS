"""Transactional stock ledger service for FarmaCAPS.

Conventions and provisional rules (pending institutional homologation):
- Expiry evaluation uses the unit's local civil date (injectable for tests),
  not the server UTC date. A lot is considered valid through the end of its
  recorded ``expiry_date`` (``expiry_date < today`` means expired;
  ``expiry_date == today`` is still valid).
- Consumption movements conservatively require a non-empty ``lot_code`` until
  an explicit institutional policy defines products exempt from lot tracking.
- A single UTC instant is sampled per new ledger movement under the write lock;
  it determines the default civil date and both movement and audit timestamps.
- New ledger events cannot precede the greatest existing movement timestamp.
  Equal instants are accepted; successful idempotent replays do not read the clock.
- The optional civil-date override is a synthetic-test seam, not a production clock.
- Authentication, role-based authorization, foreign key enforcement for
  ``actor_id``, and database-level immutability triggers are out of scope for
  this phase.
"""

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import TypeGuard
from zoneinfo import ZoneInfo

from sqlalchemy import Engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, selectinload

from farmacaps.infrastructure.database import SQLITE_BEGIN_IMMEDIATE_OPTION
from farmacaps.infrastructure.models import (
    AuditEvent,
    AuditEventType,
    ExpiryStatus,
    Lot,
    MovementType,
    StockMovement,
    StockMovementItem,
)

UNIT_TIMEZONE = ZoneInfo("America/Sao_Paulo")
SQLITE_INT64_MIN = -(2**63)
SQLITE_INT64_MAX = 2**63 - 1

POSITIVE_MOVEMENT_TYPES: frozenset[MovementType] = frozenset(
    {
        MovementType.INITIAL_INVENTORY,
        MovementType.RECEIPT,
        MovementType.TRANSFER_IN,
        MovementType.RETURN_IN,
        MovementType.ADJUSTMENT_IN,
    }
)

NEGATIVE_MOVEMENT_TYPES: frozenset[MovementType] = frozenset(
    {
        MovementType.INTERNAL_CONSUMPTION,
        MovementType.CONSOLIDATED_DISPENSING,
        MovementType.TRANSFER_OUT,
        MovementType.RETURN_OUT,
        MovementType.LOSS,
        MovementType.DAMAGE,
        MovementType.EXPIRY_DISPOSAL,
        MovementType.ADJUSTMENT_OUT,
    }
)

CONSUMPTION_MOVEMENT_TYPES: frozenset[MovementType] = frozenset(
    {
        MovementType.INTERNAL_CONSUMPTION,
        MovementType.CONSOLIDATED_DISPENSING,
    }
)

REASON_REQUIRED_TYPES: frozenset[MovementType] = frozenset(
    {
        MovementType.ADJUSTMENT_IN,
        MovementType.ADJUSTMENT_OUT,
        MovementType.LOSS,
        MovementType.DAMAGE,
        MovementType.EXPIRY_DISPOSAL,
        MovementType.REVERSAL,
    }
)


class StockServiceError(Exception):
    """Base exception for stock service business and operational errors."""


class InvalidMovementError(StockServiceError):
    """Raised when a movement request violates structural or semantic rules."""


class LotNotFoundError(StockServiceError):
    """Raised when a referenced lot does not exist."""


class InsufficientStockError(StockServiceError):
    """Raised when an operation would result in a negative lot balance."""


class IneligibleLotError(StockServiceError):
    """Raised when a lot is ineligible for the requested movement type."""


class IdempotencyConflictError(StockServiceError):
    """Raised when an operation_key is reused with different semantic content."""


class InvalidReversalError(StockServiceError):
    """Raised when a reversal request violates reversal rules."""


class DatabaseLockedError(StockServiceError):
    """Raised when SQLite cannot acquire a lock within the configured busy timeout."""


class AuditIntegrityError(StockServiceError):
    """Raised when the audit event for an existing movement is missing or inconsistent."""


class StockClockError(InvalidMovementError):
    """Raised when a new ledger event would violate UTC chronology."""


class StaleCatalogError(StockServiceError):
    """Raised when lot or product catalog identity changed since the request was prepared."""


@dataclass(frozen=True, slots=True)
class MovementItemInput:
    """Single lot quantity delta with mandatory catalog identity preconditions."""

    lot_id: int
    quantity_delta: int
    expected_product_id: int
    expected_base_unit: str
    expected_product_revision: int
    expected_lot_revision: int


@dataclass(frozen=True, slots=True)
class MovementRequest:
    """Input payload for registering a standard stock movement."""

    operation_key: str
    movement_type: MovementType
    actor_id: int
    items: Sequence[MovementItemInput]
    reason: str | None = None
    document_reference: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.items, Sequence) and not isinstance(self.items, (str, bytes)):
            object.__setattr__(self, "items", tuple(self.items))


@dataclass(frozen=True, slots=True)
class ReversalRequest:
    """Input payload for executing a full reversal of an existing movement."""

    operation_key: str
    original_movement_id: int
    actor_id: int
    reason: str


def _default_utc_now() -> datetime:
    return datetime.now(UTC)


def local_civil_date_from_utc(utc_now: datetime) -> date:
    """Convert a timezone-aware UTC datetime to the unit's civil date (America/Sao_Paulo)."""
    if utc_now.tzinfo is None or utc_now.utcoffset() is None:
        raise InvalidMovementError("Fonte de relógio UTC deve fornecer datetime com tzinfo.")
    return utc_now.astimezone(UNIT_TIMEZONE).date()


def _is_strict_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_valid_sqlite_positive_int(value: object) -> TypeGuard[int]:
    return _is_strict_int(value) and 1 <= value <= SQLITE_INT64_MAX


def _is_valid_sqlite_non_negative_int(value: object) -> TypeGuard[int]:
    return _is_strict_int(value) and 0 <= value <= SQLITE_INT64_MAX


def _is_valid_reversible_delta(value: object) -> TypeGuard[int]:
    return _is_strict_int(value) and value != 0 and -SQLITE_INT64_MAX <= value <= SQLITE_INT64_MAX


def _is_database_locked_error(exc: OperationalError) -> bool:
    message = str(exc.orig).lower() if exc.orig is not None else str(exc).lower()
    return "locked" in message or "busy" in message


class ConsumptionBlocker(StrEnum):
    """Reasons a lot cannot be used for consumption under the current rules."""

    INACTIVE_PRODUCT = "INACTIVE_PRODUCT"
    MISSING_LOT_CODE = "MISSING_LOT_CODE"
    UNKNOWN_EXPIRY = "UNKNOWN_EXPIRY"
    REQUIRED_EXPIRY_UNCONFIRMED = "REQUIRED_EXPIRY_UNCONFIRMED"
    EXPIRED = "EXPIRED"


def consumption_blockers(lot: Lot, today: date) -> tuple[ConsumptionBlocker, ...]:
    """Shared catalog/expiry rules; quantity and authorization are separate checks."""
    blockers: list[ConsumptionBlocker] = []
    if not lot.product.active:
        blockers.append(ConsumptionBlocker.INACTIVE_PRODUCT)
    if lot.lot_code is None or not lot.lot_code.strip():
        blockers.append(ConsumptionBlocker.MISSING_LOT_CODE)
    if lot.expiry_status == ExpiryStatus.UNKNOWN.value:
        blockers.append(ConsumptionBlocker.UNKNOWN_EXPIRY)
    if lot.product.expiry_required and (
        lot.expiry_status != ExpiryStatus.CONFIRMED.value or lot.expiry_date is None
    ):
        blockers.append(ConsumptionBlocker.REQUIRED_EXPIRY_UNCONFIRMED)
    if lot.expiry_status == ExpiryStatus.CONFIRMED.value and (
        lot.expiry_date is None or lot.expiry_date < today
    ):
        blockers.append(ConsumptionBlocker.EXPIRED)
    return tuple(blockers)


class StockService:
    """Transactional application service for the stock movement ledger."""

    def __init__(
        self,
        engine: Engine,
        *,
        today_provider: Callable[[], date] | None = None,
        utc_now_provider: Callable[[], datetime] = _default_utc_now,
    ) -> None:
        self._engine = engine
        self._utc_now_provider = utc_now_provider
        # Explicit civil-date overrides are retained for existing synthetic tests.
        self._today_provider = today_provider

    @contextmanager
    def _immediate_write_session(self) -> Iterator[Session]:
        """Acquire a BEGIN IMMEDIATE write transaction on a single SQLite connection."""
        try:
            with self._engine.connect() as base_conn:
                conn = base_conn.execution_options(**{SQLITE_BEGIN_IMMEDIATE_OPTION: True})
                with Session(bind=conn, autoflush=False) as session, session.begin():
                    # Acquire SQLite RESERVED write lock immediately before any read or write.
                    session.connection()
                    yield session
        except OperationalError as exc:
            if _is_database_locked_error(exc):
                raise DatabaseLockedError(
                    "Banco temporariamente indisponível por bloqueio."
                ) from exc
            raise

    def _current_utc_timestamp(self) -> datetime:
        now = self._utc_now_provider()
        if now.tzinfo is None or now.utcoffset() is None:
            raise StockClockError("Fonte de relógio UTC deve fornecer datetime com tzinfo.")
        return now.astimezone(UTC)

    def _assert_ledger_chronology(self, session: Session, recorded_at: datetime) -> None:
        # SQLite stores our canonical UTC timestamps as sortable ISO datetime text.
        # Check the maximum, not the last inserted ID: legacy rows may be out of order.
        try:
            latest = session.scalar(
                select(StockMovement.created_at)
                .order_by(StockMovement.created_at.desc())
                .limit(1)
            )
            if latest is not None and recorded_at < self._normalize_utc(latest):
                raise StockClockError(
                    "Relógio anterior à última data registrada no estoque. "
                    "Verifique a data e hora do computador antes de tentar novamente."
                )
        except (ValueError, TypeError, OverflowError) as exc:
            raise StockClockError("Timestamp histórico inválido no estoque.") from exc

    def get_lot_balance(self, lot_id: int) -> int:
        """Return the physical balance of an existing lot from the movement ledger."""
        if not _is_valid_sqlite_positive_int(lot_id):
            raise InvalidMovementError("Identificador de lote inválido.")

        try:
            with Session(self._engine) as session, session.begin():
                lot_exists = session.scalar(select(Lot.id).where(Lot.id == lot_id))
                if lot_exists is None:
                    raise LotNotFoundError(f"Lote {lot_id} não encontrado.")

                deltas = session.scalars(
                    select(StockMovementItem.quantity_delta).where(
                        StockMovementItem.lot_id == lot_id
                    )
                ).all()
                return sum(int(delta) for delta in deltas)
        except OperationalError as exc:
            if _is_database_locked_error(exc):
                raise DatabaseLockedError(
                    "Banco temporariamente indisponível por bloqueio."
                ) from exc
            raise

    def register_movement(self, request: MovementRequest) -> int:
        """Atomically validate and record a stock movement, returning its ID."""
        items_snapshot = self._snapshot_items(request.items)
        movement_type = self._validate_movement_request(request, items_snapshot)

        with self._immediate_write_session() as session:
            movement_id = self._register_movement_in_session(
                session=session,
                request=request,
                items_snapshot=items_snapshot,
                movement_type=movement_type,
                allow_existing_key=True,
            )

        return movement_id

    def _register_movement_in_session(
        self,
        *,
        session: Session,
        request: MovementRequest,
        items_snapshot: tuple[MovementItemInput, ...] | None = None,
        movement_type: MovementType | None = None,
        allow_existing_key: bool = True,
    ) -> int:
        """Validate and persist a movement inside an already-open BEGIN IMMEDIATE session."""
        if items_snapshot is None:
            items_snapshot = self._snapshot_items(request.items)
        if movement_type is None:
            movement_type = self._validate_movement_request(request, items_snapshot)

        requested_items = frozenset(
            (item.lot_id, item.quantity_delta) for item in items_snapshot
        )

        existing = self._load_movement_by_key(session, request.operation_key)
        if existing is not None:
            if not allow_existing_key:
                raise IdempotencyConflictError(
                    f"Chave de operação '{request.operation_key}' já utilizada por outra "
                    "movimentação."
                )
            if self._matches_movement_semantics(
                existing=existing,
                movement_type=movement_type,
                actor_id=request.actor_id,
                reason=request.reason,
                document_reference=request.document_reference,
                reversal_of_id=None,
                expected_items=requested_items,
            ):
                lot_ids = [item.lot_id for item in items_snapshot]
                lots_by_id = self._load_lots_with_products(session, lot_ids)
                if not self._matches_catalog_preconditions(
                    items_snapshot=items_snapshot,
                    lots_by_id=lots_by_id,
                ):
                    raise IdempotencyConflictError(
                        f"Chave de operação '{request.operation_key}' já utilizada com "
                        "precondições cadastrais diferentes."
                    )
                self._verify_movement_audit_event(
                    session=session,
                    movement=existing,
                    expected_event_type=AuditEventType.STOCK_MOVEMENT_REGISTERED,
                )
                return existing.id
            raise IdempotencyConflictError(
                f"Chave de operação '{request.operation_key}' já utilizada com conteúdo diferente."
            )

        lot_ids = [item.lot_id for item in items_snapshot]
        lots_by_id = self._load_lots_with_products(session, lot_ids)
        balances_by_lot = self._load_lot_balances(session, lot_ids)
        recorded_at = self._current_utc_timestamp()
        self._assert_ledger_chronology(session, recorded_at)
        today = (
            self._today_provider()
            if self._today_provider is not None
            else local_civil_date_from_utc(recorded_at)
        )

        for item in items_snapshot:
            lot = lots_by_id[item.lot_id]
            if not self._item_matches_catalog(item=item, lot=lot):
                raise StaleCatalogError(
                    f"Cadastro desatualizado para o lote {item.lot_id}: "
                    f"esperado=(produto={item.expected_product_id}, "
                    f"unidade='{item.expected_base_unit}', "
                    f"rev_produto={item.expected_product_revision}, "
                    f"rev_lote={item.expected_lot_revision}), "
                    f"atual=(produto={lot.product_id}, "
                    f"unidade='{lot.product.base_unit}', "
                    f"rev_produto={lot.product.identity_revision}, "
                    f"rev_lote={lot.identity_revision})."
                )
            self._validate_lot_eligibility(lot=lot, movement_type=movement_type, today=today)
            projected_balance = balances_by_lot[item.lot_id] + item.quantity_delta
            if projected_balance < 0:
                raise InsufficientStockError(
                    f"Saldo insuficiente no lote {item.lot_id}: "
                    f"disponível físico={balances_by_lot[item.lot_id]}, "
                    f"delta={item.quantity_delta}."
                )
            if projected_balance > SQLITE_INT64_MAX:
                raise InvalidMovementError(
                    f"Saldo projetado excede o limite inteiro do SQLite no lote {item.lot_id}."
                )

        movement = StockMovement(
            operation_key=request.operation_key,
            movement_type=movement_type.value,
            actor_id=request.actor_id,
            created_at=recorded_at,
            reason=request.reason,
            document_reference=request.document_reference,
            reversal_of_id=None,
        )
        session.add(movement)
        session.flush()

        for item in items_snapshot:
            session.add(
                StockMovementItem(
                    movement_id=movement.id,
                    lot_id=item.lot_id,
                    quantity_delta=item.quantity_delta,
                )
            )
        session.flush()

        session.add(
            AuditEvent(
                event_type=AuditEventType.STOCK_MOVEMENT_REGISTERED.value,
                actor_id=movement.actor_id,
                occurred_at=recorded_at,
                movement_id=movement.id,
            )
        )
        session.flush()
        return movement.id

    def reverse_movement(self, request: ReversalRequest) -> int:
        """Atomically execute a full compensatory reversal of a confirmed movement."""
        self._validate_reversal_request(request)

        with self._immediate_write_session() as session:
            existing = self._load_movement_by_key(session, request.operation_key)
            if existing is not None:
                if (
                    existing.movement_type == MovementType.REVERSAL.value
                    and existing.reversal_of_id == request.original_movement_id
                    and existing.actor_id == request.actor_id
                    and existing.reason == request.reason
                    and existing.document_reference is None
                ):
                    self._verify_movement_audit_event(
                        session=session,
                        movement=existing,
                        expected_event_type=AuditEventType.STOCK_MOVEMENT_REVERSED,
                    )
                    return existing.id
                raise IdempotencyConflictError(
                    f"Chave de operação '{request.operation_key}' já utilizada com conteúdo "
                    "diferente."
                )

            original = session.scalar(
                select(StockMovement)
                .options(selectinload(StockMovement.items))
                .where(StockMovement.id == request.original_movement_id)
            )
            if original is None:
                raise InvalidReversalError(
                    f"Movimentação original {request.original_movement_id} não encontrada."
                )
            if original.movement_type == MovementType.REVERSAL.value:
                raise InvalidReversalError("Não é permitido estornar um estorno.")
            if not original.items:
                raise InvalidReversalError(
                    f"Movimentação original {original.id} não possui itens para estorno."
                )

            existing_reversal_id = session.scalar(
                select(StockMovement.id).where(StockMovement.reversal_of_id == original.id)
            )
            if existing_reversal_id is not None:
                raise InvalidReversalError(
                    f"Movimentação {original.id} já foi estornada integralmente "
                    f"(estorno {existing_reversal_id})."
                )

            inverse_items: list[tuple[int, int]] = []
            for item in original.items:
                inverse_delta = -int(item.quantity_delta)
                if not _is_valid_reversible_delta(inverse_delta):
                    raise InvalidReversalError(
                        f"Quantidade invertida fora dos limites inteiros do SQLite no lote "
                        f"{item.lot_id}."
                    )
                inverse_items.append((item.lot_id, inverse_delta))

            lot_ids = [lot_id for lot_id, _ in inverse_items]
            balances_by_lot = self._load_lot_balances(session, lot_ids)

            for lot_id, inverse_delta in inverse_items:
                projected_balance = balances_by_lot[lot_id] + inverse_delta
                if projected_balance < 0:
                    raise InsufficientStockError(
                        f"Estorno provocaria saldo negativo no lote {lot_id}: "
                        f"saldo atual={balances_by_lot[lot_id]}, delta={inverse_delta}."
                    )
                if projected_balance > SQLITE_INT64_MAX:
                    raise InvalidReversalError(
                        f"Estorno excederia o limite inteiro do SQLite no lote {lot_id}."
                    )

            recorded_at = self._current_utc_timestamp()
            if recorded_at < self._normalize_utc(original.created_at):
                raise StockClockError("Estorno não pode anteceder a movimentação original.")
            self._assert_ledger_chronology(session, recorded_at)
            reversal = StockMovement(
                operation_key=request.operation_key,
                movement_type=MovementType.REVERSAL.value,
                actor_id=request.actor_id,
                created_at=recorded_at,
                reason=request.reason,
                document_reference=None,
                reversal_of_id=original.id,
            )
            session.add(reversal)
            session.flush()

            for lot_id, inverse_delta in inverse_items:
                session.add(
                    StockMovementItem(
                        movement_id=reversal.id,
                        lot_id=lot_id,
                        quantity_delta=inverse_delta,
                    )
                )
            session.flush()

            session.add(
                AuditEvent(
                    event_type=AuditEventType.STOCK_MOVEMENT_REVERSED.value,
                    actor_id=reversal.actor_id,
                    occurred_at=recorded_at,
                    movement_id=reversal.id,
                )
            )
            session.flush()
            reversal_id = reversal.id

        return reversal_id

    @staticmethod
    def _normalize_utc(value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    @classmethod
    def _verify_movement_audit_event(
        cls,
        *,
        session: Session,
        movement: StockMovement,
        expected_event_type: AuditEventType,
    ) -> None:
        try:
            audit_event = session.scalar(
                select(AuditEvent).where(AuditEvent.movement_id == movement.id)
            )
        except (ValueError, TypeError) as exc:
            raise AuditIntegrityError(
                f"Evento de auditoria com dados inválidos para a movimentação {movement.id}."
            ) from exc

        if audit_event is None:
            raise AuditIntegrityError(
                f"Evento de auditoria ausente para a movimentação {movement.id}."
            )

        try:
            audit_occurred_at = cls._normalize_utc(audit_event.occurred_at)
            movement_created_at = cls._normalize_utc(movement.created_at)
        except (ValueError, TypeError) as exc:
            raise AuditIntegrityError(
                f"Timestamp de auditoria inválido para a movimentação {movement.id}."
            ) from exc

        if (
            audit_event.event_type != expected_event_type.value
            or audit_event.actor_id != movement.actor_id
            or audit_occurred_at != movement_created_at
        ):
            raise AuditIntegrityError(
                f"Evento de auditoria inconsistente para a movimentação {movement.id}."
            )

    @staticmethod
    def _item_matches_catalog(*, item: MovementItemInput, lot: Lot) -> bool:
        return (
            lot.product_id == item.expected_product_id
            and lot.product.base_unit == item.expected_base_unit
            and lot.product.identity_revision == item.expected_product_revision
            and lot.identity_revision == item.expected_lot_revision
        )

    @classmethod
    def _matches_catalog_preconditions(
        cls,
        *,
        items_snapshot: tuple[MovementItemInput, ...],
        lots_by_id: dict[int, Lot],
    ) -> bool:
        return all(
            cls._item_matches_catalog(item=item, lot=lots_by_id[item.lot_id])
            for item in items_snapshot
        )

    @staticmethod
    def _snapshot_items(items: Sequence[MovementItemInput]) -> tuple[MovementItemInput, ...]:
        if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
            raise InvalidMovementError("items deve ser uma sequência de MovementItemInput.")
        snapshot: list[MovementItemInput] = []
        for item in items:
            if not isinstance(item, MovementItemInput):
                raise InvalidMovementError("Todos os itens devem ser MovementItemInput.")
            snapshot.append(
                MovementItemInput(
                    lot_id=item.lot_id,
                    quantity_delta=item.quantity_delta,
                    expected_product_id=item.expected_product_id,
                    expected_base_unit=item.expected_base_unit,
                    expected_product_revision=item.expected_product_revision,
                    expected_lot_revision=item.expected_lot_revision,
                )
            )
        return tuple(snapshot)

    @staticmethod
    def _validate_movement_request(
        request: MovementRequest,
        items: tuple[MovementItemInput, ...],
    ) -> MovementType:
        if not isinstance(request.operation_key, str) or not request.operation_key.strip():
            raise InvalidMovementError("operation_key deve ser uma string não vazia.")

        if not isinstance(request.movement_type, MovementType):
            try:
                movement_type = MovementType(request.movement_type)
            except ValueError as exc:
                raise InvalidMovementError(
                    f"Tipo de movimentação desconhecido: {request.movement_type!r}."
                ) from exc
        else:
            movement_type = request.movement_type

        if movement_type == MovementType.REVERSAL:
            raise InvalidMovementError(
                "Estornos devem ser registrados exclusivamente pela operação reverse_movement."
            )

        if not _is_valid_sqlite_positive_int(request.actor_id):
            raise InvalidMovementError(
                "actor_id deve ser um inteiro positivo dentro dos limites do SQLite."
            )

        if request.reason is not None and (
            not isinstance(request.reason, str) or not request.reason.strip()
        ):
            raise InvalidMovementError("reason não pode ser vazio quando informado.")

        if movement_type in REASON_REQUIRED_TYPES and (
            request.reason is None or not request.reason.strip()
        ):
            raise InvalidMovementError(
                f"Justificativa obrigatória para movimentação do tipo {movement_type.value}."
            )

        if request.document_reference is not None and (
            not isinstance(request.document_reference, str)
            or not request.document_reference.strip()
        ):
            raise InvalidMovementError("document_reference não pode ser vazio quando informado.")

        if not items:
            raise InvalidMovementError("A movimentação deve conter pelo menos um item.")

        seen_lots: set[int] = set()
        for item in items:
            if not _is_valid_sqlite_positive_int(item.lot_id):
                raise InvalidMovementError(
                    "lot_id deve ser um inteiro positivo dentro dos limites do SQLite."
                )
            if item.lot_id in seen_lots:
                raise InvalidMovementError(
                    f"Lote {item.lot_id} duplicado na mesma movimentação."
                )
            seen_lots.add(item.lot_id)

            if not _is_valid_reversible_delta(item.quantity_delta):
                raise InvalidMovementError(
                    "quantity_delta deve ser um inteiro estrito diferente de zero e dentro dos "
                    "limites representáveis e reversíveis do SQLite."
                )

            if not _is_valid_sqlite_positive_int(item.expected_product_id):
                raise InvalidMovementError(
                    "expected_product_id deve ser um inteiro positivo dentro dos limites do SQLite."
                )
            if (
                not isinstance(item.expected_base_unit, str)
                or not item.expected_base_unit.strip()
            ):
                raise InvalidMovementError("expected_base_unit deve ser uma string não vazia.")
            if not _is_valid_sqlite_non_negative_int(item.expected_product_revision):
                raise InvalidMovementError(
                    "expected_product_revision deve ser um inteiro não negativo dentro dos "
                    "limites do SQLite."
                )
            if not _is_valid_sqlite_non_negative_int(item.expected_lot_revision):
                raise InvalidMovementError(
                    "expected_lot_revision deve ser um inteiro não negativo dentro dos "
                    "limites do SQLite."
                )

            if movement_type in POSITIVE_MOVEMENT_TYPES and item.quantity_delta <= 0:
                raise InvalidMovementError(
                    f"Movimentação {movement_type.value} exige quantidades positivas."
                )
            if movement_type in NEGATIVE_MOVEMENT_TYPES and item.quantity_delta >= 0:
                raise InvalidMovementError(
                    f"Movimentação {movement_type.value} exige quantidades negativas."
                )

        return movement_type

    @staticmethod
    def _validate_reversal_request(request: ReversalRequest) -> None:
        if not isinstance(request.operation_key, str) or not request.operation_key.strip():
            raise InvalidReversalError("operation_key deve ser uma string não vazia.")
        if not _is_valid_sqlite_positive_int(request.original_movement_id):
            raise InvalidReversalError(
                "original_movement_id deve ser um inteiro positivo dentro dos limites do SQLite."
            )
        if not _is_valid_sqlite_positive_int(request.actor_id):
            raise InvalidReversalError(
                "actor_id deve ser um inteiro positivo dentro dos limites do SQLite."
            )
        if not isinstance(request.reason, str) or not request.reason.strip():
            raise InvalidReversalError("Justificativa obrigatória para estorno.")

    @staticmethod
    def _load_movement_by_key(session: Session, operation_key: str) -> StockMovement | None:
        return session.scalar(
            select(StockMovement)
            .options(selectinload(StockMovement.items))
            .where(StockMovement.operation_key == operation_key)
        )

    @staticmethod
    def _matches_movement_semantics(
        *,
        existing: StockMovement,
        movement_type: MovementType,
        actor_id: int,
        reason: str | None,
        document_reference: str | None,
        reversal_of_id: int | None,
        expected_items: frozenset[tuple[int, int]],
    ) -> bool:
        existing_items = frozenset(
            (item.lot_id, item.quantity_delta) for item in existing.items
        )
        return (
            existing.movement_type == movement_type.value
            and existing.actor_id == actor_id
            and existing.reason == reason
            and existing.document_reference == document_reference
            and existing.reversal_of_id == reversal_of_id
            and existing_items == expected_items
        )

    @staticmethod
    def _load_lots_with_products(session: Session, lot_ids: Sequence[int]) -> dict[int, Lot]:
        lots = session.scalars(
            select(Lot)
            .options(selectinload(Lot.product))
            .where(Lot.id.in_(lot_ids))
        ).all()
        lots_by_id = {lot.id: lot for lot in lots}
        for lot_id in lot_ids:
            if lot_id not in lots_by_id:
                raise LotNotFoundError(f"Lote {lot_id} não encontrado.")
        return lots_by_id

    @staticmethod
    def _load_lot_balances(session: Session, lot_ids: Sequence[int]) -> dict[int, int]:
        rows = session.execute(
            select(StockMovementItem.lot_id, StockMovementItem.quantity_delta).where(
                StockMovementItem.lot_id.in_(lot_ids)
            )
        ).all()
        balances = {lot_id: 0 for lot_id in lot_ids}
        for lot_id, delta in rows:
            balances[int(lot_id)] += int(delta)
        return balances

    @staticmethod
    def _validate_lot_eligibility(
        *, lot: Lot, movement_type: MovementType, today: date
    ) -> None:
        if movement_type in CONSUMPTION_MOVEMENT_TYPES:
            blockers = consumption_blockers(lot, today)
            if ConsumptionBlocker.INACTIVE_PRODUCT in blockers:
                raise IneligibleLotError(
                    f"Produto '{lot.product.name}' está inativo e não pode ser consumido."
                )
            if ConsumptionBlocker.MISSING_LOT_CODE in blockers:
                raise IneligibleLotError(
                    f"Lote {lot.id} sem identificação de lote não pode ser consumido "
                    "(restrição conservadora provisória)."
                )
            if ConsumptionBlocker.UNKNOWN_EXPIRY in blockers:
                raise IneligibleLotError(
                    f"Lote {lot.id} com validade desconhecida não pode ser consumido."
                )
            if ConsumptionBlocker.REQUIRED_EXPIRY_UNCONFIRMED in blockers:
                raise IneligibleLotError(
                    f"Produto '{lot.product.name}' exige validade confirmada para consumo."
                )
            if ConsumptionBlocker.EXPIRED in blockers:
                raise IneligibleLotError(
                    f"Lote {lot.id} está vencido (validade={lot.expiry_date}, data={today})."
                )
        elif movement_type == MovementType.EXPIRY_DISPOSAL and (
            lot.expiry_status != ExpiryStatus.CONFIRMED.value
            or lot.expiry_date is None
            or lot.expiry_date >= today
        ):
            raise IneligibleLotError(
                f"Descarte por vencimento exige lote com validade confirmada e vencida "
                f"(lote={lot.id}, status={lot.expiry_status}, validade={lot.expiry_date})."
            )
