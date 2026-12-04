"""Transactional physical inventory and reconciliation service for FarmaCAPS.

Implements partial physical inventory by selected lots:
- Opens an inventory capturing each lot's expected physical balance, product,
  base unit, and latest ``StockMovementItem.id`` watermark.
- Records physical counts (distinguishing ``0`` from ``None``) while OPEN.
- Approves atomically inside a single ``BEGIN IMMEDIATE`` transaction, reusing
  ``StockService._register_movement_in_session`` for ``ADJUSTMENT_IN`` and/or
  ``ADJUSTMENT_OUT`` (and their ``AuditEvent`` rows) after verifying that no
  lot balance, movement watermark, product association, or base unit changed.
- Supports justified cancellation while OPEN and idempotent approval replay.
"""

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, TypeGuard

from sqlalchemy import Engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, selectinload

from farmacaps.application.stock_service import (
    AuditIntegrityError,
    IdempotencyConflictError,
    MovementItemInput,
    MovementRequest,
    StockService,
)
from farmacaps.infrastructure.database import SQLITE_BEGIN_IMMEDIATE_OPTION
from farmacaps.infrastructure.models import (
    AuditEventType,
    InventoryLine,
    InventorySession,
    InventoryStatus,
    Lot,
    MovementType,
    StockMovement,
    StockMovementItem,
)

SQLITE_INT64_MAX: Final[int] = 2**63 - 1


class InventoryServiceError(Exception):
    """Base exception for inventory service errors."""


class InvalidInventoryError(InventoryServiceError):
    """Raised when an inventory request contains invalid fields or values."""


class InventoryNotFoundError(InventoryServiceError):
    """Raised when a referenced inventory session does not exist."""


class InventoryLotNotFoundError(InventoryServiceError):
    """Raised when a referenced lot does not exist."""


class InventoryStateError(InventoryServiceError):
    """Raised when an operation is not permitted in the inventory's current state."""


class StaleInventoryError(InventoryServiceError):
    """Raised when lot stock, history watermark, or catalog changed since opening."""


class InventoryConflictError(InventoryServiceError):
    """Raised on idempotency conflicts or collisions with external movement keys."""


class InventoryIntegrityError(InventoryServiceError):
    """Raised when linked adjustments or audit events are missing or inconsistent."""


class InventoryDatabaseLockedError(InventoryServiceError):
    """Raised when SQLite cannot acquire a lock within the configured busy timeout."""


@dataclass(frozen=True, slots=True)
class InventoryLineSnapshot:
    """Immutable read-only view of a single lot line in an inventory session."""

    id: int
    inventory_id: int
    lot_id: int
    expected_product_id: int
    expected_base_unit: str
    expected_product_revision: int
    expected_lot_revision: int
    expected_quantity: int
    expected_last_movement_item_id: int | None
    counted_quantity: int | None
    counted_by_id: int | None
    counted_at: datetime | None
    discrepancy_reason: str | None


@dataclass(frozen=True, slots=True)
class InventorySnapshot:
    """Immutable read-only view of an inventory session and its lines."""

    id: int
    operation_key: str
    status: InventoryStatus
    count_revision: int
    opened_by_id: int
    opened_at: datetime
    approved_by_id: int | None
    approved_at: datetime | None
    approval_reason: str | None
    cancelled_by_id: int | None
    cancelled_at: datetime | None
    cancellation_reason: str | None
    adjustment_in_movement_id: int | None
    adjustment_out_movement_id: int | None
    lines: tuple[InventoryLineSnapshot, ...]


@dataclass(frozen=True, slots=True)
class OpenInventoryRequest:
    """Input contract for opening a partial physical inventory session."""

    operation_key: str
    actor_id: int
    lot_ids: Sequence[int]

    def __post_init__(self) -> None:
        if isinstance(self.lot_ids, Sequence) and not isinstance(self.lot_ids, (str, bytes)):
            object.__setattr__(self, "lot_ids", tuple(self.lot_ids))


@dataclass(frozen=True, slots=True)
class RecordCountRequest:
    """Input contract for recording or updating a physical count on an OPEN inventory."""

    inventory_id: int
    lot_id: int
    counted_quantity: int
    actor_id: int
    discrepancy_reason: str | None = None


@dataclass(frozen=True, slots=True)
class ApproveInventoryRequest:
    """Input contract for approving an OPEN inventory and posting adjustments."""

    inventory_id: int
    actor_id: int
    reason: str
    expected_count_revision: int


@dataclass(frozen=True, slots=True)
class CancelInventoryRequest:
    """Input contract for cancelling an OPEN inventory with justification."""

    inventory_id: int
    actor_id: int
    reason: str


def _default_utc_now() -> datetime:
    return datetime.now(UTC)


def _is_strict_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_valid_positive_id(value: object) -> TypeGuard[int]:
    return _is_strict_int(value) and 1 <= value <= SQLITE_INT64_MAX


def _is_valid_non_negative_quantity(value: object) -> TypeGuard[int]:
    return _is_strict_int(value) and 0 <= value <= SQLITE_INT64_MAX


def _is_database_locked_error(exc: OperationalError) -> bool:
    message = str(exc.orig).lower() if exc.orig is not None else str(exc).lower()
    return "locked" in message or "busy" in message


def _normalize_optional_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _normalize_required_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _require_non_empty_text(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidInventoryError(f"{field_name} deve ser um texto obrigatório não vazio.")
    return value


def _validate_optional_text(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise InvalidInventoryError(f"{field_name} não pode ser vazio quando informado.")
    return value


def _to_line_snapshot(line: InventoryLine) -> InventoryLineSnapshot:
    return InventoryLineSnapshot(
        id=line.id,
        inventory_id=line.inventory_id,
        lot_id=line.lot_id,
        expected_product_id=line.expected_product_id,
        expected_base_unit=line.expected_base_unit,
        expected_product_revision=line.expected_product_revision,
        expected_lot_revision=line.expected_lot_revision,
        expected_quantity=line.expected_quantity,
        expected_last_movement_item_id=line.expected_last_movement_item_id,
        counted_quantity=line.counted_quantity,
        counted_by_id=line.counted_by_id,
        counted_at=_normalize_optional_utc(line.counted_at),
        discrepancy_reason=line.discrepancy_reason,
    )


def _to_inventory_snapshot(inventory: InventorySession) -> InventorySnapshot:
    sorted_lines = sorted(inventory.lines, key=lambda ln: ln.lot_id)
    return InventorySnapshot(
        id=inventory.id,
        operation_key=inventory.operation_key,
        status=InventoryStatus(inventory.status),
        count_revision=inventory.count_revision,
        opened_by_id=inventory.opened_by_id,
        opened_at=_normalize_required_utc(inventory.opened_at),
        approved_by_id=inventory.approved_by_id,
        approved_at=_normalize_optional_utc(inventory.approved_at),
        approval_reason=inventory.approval_reason,
        cancelled_by_id=inventory.cancelled_by_id,
        cancelled_at=_normalize_optional_utc(inventory.cancelled_at),
        cancellation_reason=inventory.cancellation_reason,
        adjustment_in_movement_id=inventory.adjustment_in_movement_id,
        adjustment_out_movement_id=inventory.adjustment_out_movement_id,
        lines=tuple(_to_line_snapshot(line) for line in sorted_lines),
    )


def _adjustment_in_key(inventory_id: int) -> str:
    return f"inventory:{inventory_id}:adjustment_in"


def _adjustment_out_key(inventory_id: int) -> str:
    return f"inventory:{inventory_id}:adjustment_out"


class InventoryService:
    """Transactional service for partial physical inventory and reconciliation."""

    def __init__(
        self,
        engine: Engine,
        stock_service: StockService,
        *,
        utc_now_provider: Callable[[], datetime] = _default_utc_now,
    ) -> None:
        self._engine = engine
        self._stock_service = stock_service
        self._utc_now_provider = utc_now_provider

    def _current_utc_timestamp(self) -> datetime:
        now = self._utc_now_provider()
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise InvalidInventoryError(
                "Fonte de relógio UTC deve fornecer datetime com deslocamento de fuso válido."
            )
        return now.astimezone(UTC)

    @contextmanager
    def _immediate_write_session(self) -> Iterator[Session]:
        """Acquire a BEGIN IMMEDIATE write transaction on a single SQLite connection."""
        try:
            with self._engine.connect() as base_conn:
                conn = base_conn.execution_options(**{SQLITE_BEGIN_IMMEDIATE_OPTION: True})
                with Session(bind=conn, autoflush=False) as session, session.begin():
                    session.connection()
                    yield session
        except OperationalError as exc:
            if _is_database_locked_error(exc):
                raise InventoryDatabaseLockedError(
                    "Banco temporariamente indisponível por bloqueio."
                ) from exc
            raise

    def get_inventory(self, inventory_id: int) -> InventorySnapshot:
        """Return an immutable snapshot of an existing inventory session."""
        if not _is_valid_positive_id(inventory_id):
            raise InvalidInventoryError("inventory_id deve ser um inteiro positivo válido.")
        try:
            with Session(self._engine) as session, session.begin():
                inventory = self._load_inventory(session, inventory_id)
                if inventory is None:
                    raise InventoryNotFoundError(f"Inventário {inventory_id} não encontrado.")
                return _to_inventory_snapshot(inventory)
        except OperationalError as exc:
            if _is_database_locked_error(exc):
                raise InventoryDatabaseLockedError(
                    "Banco temporariamente indisponível por bloqueio."
                ) from exc
            raise

    def open_inventory(self, request: OpenInventoryRequest) -> InventorySnapshot:
        """Open a partial inventory capturing expected balances and ledger watermarks."""
        operation_key = _require_non_empty_text(request.operation_key, "operation_key")
        if not _is_valid_positive_id(request.actor_id):
            raise InvalidInventoryError("actor_id deve ser um inteiro positivo válido.")
        lot_ids_snapshot = self._snapshot_lot_ids(request.lot_ids)

        with self._immediate_write_session() as session:
            existing = session.scalar(
                select(InventorySession)
                .options(selectinload(InventorySession.lines))
                .where(InventorySession.operation_key == operation_key)
            )
            if existing is not None:
                existing_lot_ids = frozenset(line.lot_id for line in existing.lines)
                if (
                    existing.opened_by_id == request.actor_id
                    and existing_lot_ids == frozenset(lot_ids_snapshot)
                ):
                    return _to_inventory_snapshot(existing)
                raise InventoryConflictError(
                    f"Chave de abertura '{operation_key}' já utilizada com conteúdo diferente."
                )

            lots_by_id = self._load_lots_with_products(session, lot_ids_snapshot)
            balances_by_lot, watermarks_by_lot = self._load_balances_and_watermarks(
                session, lot_ids_snapshot
            )

            opened_at = self._current_utc_timestamp()
            inventory = InventorySession(
                operation_key=operation_key,
                status=InventoryStatus.OPEN.value,
                count_revision=0,
                opened_by_id=request.actor_id,
                opened_at=opened_at,
            )
            session.add(inventory)
            session.flush()

            for lot_id in lot_ids_snapshot:
                lot = lots_by_id[lot_id]
                expected_qty = balances_by_lot[lot_id]
                if expected_qty < 0 or expected_qty > SQLITE_INT64_MAX:
                    raise InventoryIntegrityError(
                        f"Saldo físico fora dos limites representáveis no lote {lot_id}: "
                        f"{expected_qty}."
                    )
                line = InventoryLine(
                    inventory_id=inventory.id,
                    lot_id=lot_id,
                    expected_product_id=lot.product_id,
                    expected_base_unit=lot.product.base_unit,
                    expected_product_revision=lot.product.identity_revision,
                    expected_lot_revision=lot.identity_revision,
                    expected_quantity=expected_qty,
                    expected_last_movement_item_id=watermarks_by_lot[lot_id],
                    counted_quantity=None,
                    counted_by_id=None,
                    counted_at=None,
                    discrepancy_reason=None,
                )
                session.add(line)
            session.flush()

            loaded = self._load_inventory(session, inventory.id)
            assert loaded is not None
            snapshot = _to_inventory_snapshot(loaded)

        return snapshot

    def record_count(self, request: RecordCountRequest) -> InventorySnapshot:
        """Record or update a physical count for a lot in an OPEN inventory."""
        if not _is_valid_positive_id(request.inventory_id):
            raise InvalidInventoryError("inventory_id deve ser um inteiro positivo válido.")
        if not _is_valid_positive_id(request.lot_id):
            raise InvalidInventoryError("lot_id deve ser um inteiro positivo válido.")
        if not _is_valid_non_negative_quantity(request.counted_quantity):
            raise InvalidInventoryError(
                "counted_quantity deve ser um inteiro não negativo dentro dos limites do SQLite."
            )
        if not _is_valid_positive_id(request.actor_id):
            raise InvalidInventoryError("actor_id deve ser um inteiro positivo válido.")
        discrepancy_reason = _validate_optional_text(
            request.discrepancy_reason, "discrepancy_reason"
        )

        with self._immediate_write_session() as session:
            inventory = self._load_inventory(session, request.inventory_id)
            if inventory is None:
                raise InventoryNotFoundError(f"Inventário {request.inventory_id} não encontrado.")
            if inventory.status != InventoryStatus.OPEN.value:
                raise InventoryStateError(
                    f"Inventário {inventory.id} está em estado {inventory.status} e não permite "
                    "registro de contagens."
                )

            target_line = next(
                (line for line in inventory.lines if line.lot_id == request.lot_id),
                None,
            )
            if target_line is None:
                raise InvalidInventoryError(
                    f"Lote {request.lot_id} não pertence ao inventário {inventory.id}."
                )

            lots_by_id = self._load_lots_with_products(session, [target_line.lot_id])
            lot = lots_by_id[target_line.lot_id]
            if (
                lot.product_id != target_line.expected_product_id
                or lot.product.base_unit != target_line.expected_base_unit
                or lot.product.identity_revision != target_line.expected_product_revision
                or lot.identity_revision != target_line.expected_lot_revision
            ):
                raise StaleInventoryError(
                    f"Cadastro desatualizado para o lote {target_line.lot_id} no inventário "
                    f"{inventory.id}; cancele este inventário e abra nova conferência."
                )

            if inventory.count_revision >= SQLITE_INT64_MAX:
                raise InvalidInventoryError(
                    f"Revisão de contagem do inventário {inventory.id} excederia o limite "
                    "inteiro do SQLite."
                )

            target_line.counted_quantity = request.counted_quantity
            target_line.counted_by_id = request.actor_id
            target_line.counted_at = self._current_utc_timestamp()
            target_line.discrepancy_reason = discrepancy_reason
            inventory.count_revision += 1
            session.flush()
            snapshot = _to_inventory_snapshot(inventory)

        return snapshot

    def approve_inventory(self, request: ApproveInventoryRequest) -> InventorySnapshot:
        """Atomically revalidate, post adjustments via StockService, and approve an inventory."""
        if not _is_valid_positive_id(request.inventory_id):
            raise InvalidInventoryError("inventory_id deve ser um inteiro positivo válido.")
        if not _is_valid_positive_id(request.actor_id):
            raise InvalidInventoryError("actor_id deve ser um inteiro positivo válido.")
        reason = _require_non_empty_text(request.reason, "reason")
        if not _is_valid_non_negative_quantity(request.expected_count_revision):
            raise InvalidInventoryError(
                "expected_count_revision deve ser um inteiro não negativo dentro dos limites do "
                "SQLite."
            )

        with self._immediate_write_session() as session:
            inventory = self._load_inventory(session, request.inventory_id)
            if inventory is None:
                raise InventoryNotFoundError(f"Inventário {request.inventory_id} não encontrado.")

            if inventory.status == InventoryStatus.CANCELLED.value:
                raise InventoryStateError(
                    f"Inventário {inventory.id} foi cancelado e não pode ser aprovado."
                )

            if inventory.status == InventoryStatus.APPROVED.value:
                if (
                    inventory.approved_by_id == request.actor_id
                    and inventory.approval_reason == reason
                    and inventory.count_revision == request.expected_count_revision
                ):
                    self._verify_approved_inventory_integrity(session, inventory)
                    return _to_inventory_snapshot(inventory)
                raise InventoryConflictError(
                    f"Inventário {inventory.id} já foi aprovado com responsável, justificativa "
                    "ou revisão diferentes."
                )

            if inventory.count_revision != request.expected_count_revision:
                raise StaleInventoryError(
                    f"Revisão de contagem desatualizada para o inventário {inventory.id}: "
                    f"esperada={request.expected_count_revision}, "
                    f"atual={inventory.count_revision}."
                )

            # Validate completeness and discrepancy justifications.
            if not inventory.lines:
                raise InventoryStateError(f"Inventário {inventory.id} não possui lotes.")

            for line in inventory.lines:
                if line.counted_quantity is None:
                    raise InventoryStateError(
                        f"Lote {line.lot_id} ainda não foi contado no inventário {inventory.id}."
                    )
                if line.counted_quantity != line.expected_quantity and (
                    line.discrepancy_reason is None or not line.discrepancy_reason.strip()
                ):
                    raise InventoryStateError(
                        f"Justificativa obrigatória para divergência no lote {line.lot_id}."
                    )

            # Revalidate all lots against opening snapshot (balance, watermark, catalog identity).
            lot_ids = [line.lot_id for line in inventory.lines]
            lots_by_id = self._load_lots_with_products(session, lot_ids)
            balances_by_lot, watermarks_by_lot = self._load_balances_and_watermarks(
                session, lot_ids
            )

            pos_items: list[MovementItemInput] = []
            neg_items: list[MovementItemInput] = []

            for line in inventory.lines:
                lot = lots_by_id[line.lot_id]
                current_balance = balances_by_lot[line.lot_id]
                current_watermark = watermarks_by_lot[line.lot_id]

                if (
                    current_balance != line.expected_quantity
                    or current_watermark != line.expected_last_movement_item_id
                    or lot.product_id != line.expected_product_id
                    or lot.product.base_unit != line.expected_base_unit
                    or lot.product.identity_revision != line.expected_product_revision
                    or lot.identity_revision != line.expected_lot_revision
                ):
                    raise StaleInventoryError(
                        f"Inventário {inventory.id} está desatualizado para o lote {line.lot_id}; "
                        "cancele este inventário e abra nova conferência."
                    )

                assert line.counted_quantity is not None
                delta = line.counted_quantity - line.expected_quantity
                if delta > 0:
                    pos_items.append(
                        MovementItemInput(
                            lot_id=line.lot_id,
                            quantity_delta=delta,
                            expected_product_id=line.expected_product_id,
                            expected_base_unit=line.expected_base_unit,
                            expected_product_revision=line.expected_product_revision,
                            expected_lot_revision=line.expected_lot_revision,
                        )
                    )
                elif delta < 0:
                    neg_items.append(
                        MovementItemInput(
                            lot_id=line.lot_id,
                            quantity_delta=delta,
                            expected_product_id=line.expected_product_id,
                            expected_base_unit=line.expected_base_unit,
                            expected_product_revision=line.expected_product_revision,
                            expected_lot_revision=line.expected_lot_revision,
                        )
                    )

            adjustment_in_id: int | None = None
            adjustment_out_id: int | None = None

            try:
                if pos_items:
                    adjustment_in_id = self._stock_service._register_movement_in_session(
                        session=session,
                        request=MovementRequest(
                            operation_key=_adjustment_in_key(inventory.id),
                            movement_type=MovementType.ADJUSTMENT_IN,
                            actor_id=request.actor_id,
                            reason=reason,
                            items=tuple(pos_items),
                        ),
                        allow_existing_key=False,
                    )

                if neg_items:
                    adjustment_out_id = self._stock_service._register_movement_in_session(
                        session=session,
                        request=MovementRequest(
                            operation_key=_adjustment_out_key(inventory.id),
                            movement_type=MovementType.ADJUSTMENT_OUT,
                            actor_id=request.actor_id,
                            reason=reason,
                            items=tuple(neg_items),
                        ),
                        allow_existing_key=False,
                    )
            except IdempotencyConflictError as exc:
                raise InventoryConflictError(
                    f"Colisão de chave de ajuste ao aprovar inventário {inventory.id}."
                ) from exc

            inventory.status = InventoryStatus.APPROVED.value
            inventory.approved_by_id = request.actor_id
            inventory.approved_at = self._current_utc_timestamp()
            inventory.approval_reason = reason
            inventory.adjustment_in_movement_id = adjustment_in_id
            inventory.adjustment_out_movement_id = adjustment_out_id
            session.flush()
            snapshot = _to_inventory_snapshot(inventory)

        return snapshot

    def cancel_inventory(self, request: CancelInventoryRequest) -> InventorySnapshot:
        """Cancel an OPEN inventory with justification, preserving recorded counts."""
        if not _is_valid_positive_id(request.inventory_id):
            raise InvalidInventoryError("inventory_id deve ser um inteiro positivo válido.")
        if not _is_valid_positive_id(request.actor_id):
            raise InvalidInventoryError("actor_id deve ser um inteiro positivo válido.")
        reason = _require_non_empty_text(request.reason, "reason")

        with self._immediate_write_session() as session:
            inventory = self._load_inventory(session, request.inventory_id)
            if inventory is None:
                raise InventoryNotFoundError(f"Inventário {request.inventory_id} não encontrado.")
            if inventory.status != InventoryStatus.OPEN.value:
                raise InventoryStateError(
                    f"Inventário {inventory.id} está em estado {inventory.status} e não pode ser "
                    "cancelado."
                )

            inventory.status = InventoryStatus.CANCELLED.value
            inventory.cancelled_by_id = request.actor_id
            inventory.cancelled_at = self._current_utc_timestamp()
            inventory.cancellation_reason = reason
            session.flush()
            snapshot = _to_inventory_snapshot(inventory)

        return snapshot

    @staticmethod
    def _snapshot_lot_ids(lot_ids: Sequence[int]) -> tuple[int, ...]:
        if isinstance(lot_ids, (str, bytes)) or not isinstance(lot_ids, Sequence):
            raise InvalidInventoryError("lot_ids deve ser uma sequência de identificadores.")
        snapshot = tuple(lot_ids)
        if not snapshot:
            raise InvalidInventoryError("A seleção de lotes do inventário não pode estar vazia.")

        seen: set[int] = set()
        for lot_id in snapshot:
            if not _is_valid_positive_id(lot_id):
                raise InvalidInventoryError("lot_id deve ser um inteiro positivo válido.")
            if lot_id in seen:
                raise InvalidInventoryError(f"Lote {lot_id} duplicado na abertura do inventário.")
            seen.add(lot_id)
        return snapshot

    @staticmethod
    def _load_inventory(session: Session, inventory_id: int) -> InventorySession | None:
        return session.scalar(
            select(InventorySession)
            .options(selectinload(InventorySession.lines))
            .where(InventorySession.id == inventory_id)
        )

    @staticmethod
    def _load_lots_with_products(session: Session, lot_ids: Sequence[int]) -> dict[int, Lot]:
        lots = session.scalars(
            select(Lot).options(selectinload(Lot.product)).where(Lot.id.in_(lot_ids))
        ).all()
        lots_by_id = {lot.id: lot for lot in lots}
        for lot_id in lot_ids:
            if lot_id not in lots_by_id:
                raise InventoryLotNotFoundError(f"Lote {lot_id} não encontrado.")
        return lots_by_id

    @staticmethod
    def _load_balances_and_watermarks(
        session: Session,
        lot_ids: Sequence[int],
    ) -> tuple[dict[int, int], dict[int, int | None]]:
        rows = session.execute(
            select(
                StockMovementItem.id,
                StockMovementItem.lot_id,
                StockMovementItem.quantity_delta,
            ).where(StockMovementItem.lot_id.in_(lot_ids))
        ).all()

        balances: dict[int, int] = {lot_id: 0 for lot_id in lot_ids}
        watermarks: dict[int, int | None] = {lot_id: None for lot_id in lot_ids}

        for item_id, lot_id, delta in rows:
            lid = int(lot_id)
            iid = int(item_id)
            balances[lid] += int(delta)
            current_max = watermarks[lid]
            if current_max is None or iid > current_max:
                watermarks[lid] = iid

        return balances, watermarks

    def _verify_approved_inventory_integrity(
        self,
        session: Session,
        inventory: InventorySession,
    ) -> None:
        if not inventory.lines:
            raise InventoryIntegrityError(
                f"Inventário aprovado {inventory.id} não possui linhas."
            )
        expected_pos: set[tuple[int, int]] = set()
        expected_neg: set[tuple[int, int]] = set()
        for line in inventory.lines:
            if line.counted_quantity is None:
                raise InventoryIntegrityError(
                    f"Inventário aprovado {inventory.id} possui linha sem contagem."
                )
            delta = line.counted_quantity - line.expected_quantity
            if delta > 0:
                expected_pos.add((line.lot_id, delta))
            elif delta < 0:
                expected_neg.add((line.lot_id, delta))

        self._verify_linked_adjustment(
            session=session,
            inventory=inventory,
            movement_id=inventory.adjustment_in_movement_id,
            expected_key=_adjustment_in_key(inventory.id),
            expected_type=MovementType.ADJUSTMENT_IN,
            expected_items=frozenset(expected_pos),
        )
        self._verify_linked_adjustment(
            session=session,
            inventory=inventory,
            movement_id=inventory.adjustment_out_movement_id,
            expected_key=_adjustment_out_key(inventory.id),
            expected_type=MovementType.ADJUSTMENT_OUT,
            expected_items=frozenset(expected_neg),
        )

    def _verify_linked_adjustment(
        self,
        *,
        session: Session,
        inventory: InventorySession,
        movement_id: int | None,
        expected_key: str,
        expected_type: MovementType,
        expected_items: frozenset[tuple[int, int]],
    ) -> None:
        if not expected_items:
            if movement_id is not None:
                raise InventoryIntegrityError(
                    f"Inventário aprovado {inventory.id} possui ajuste {expected_type.value} "
                    "inesperado."
                )
            return

        if movement_id is None:
            raise InventoryIntegrityError(
                f"Inventário aprovado {inventory.id} sem vínculo de ajuste {expected_type.value}."
            )

        movement = session.scalar(
            select(StockMovement)
            .options(selectinload(StockMovement.items))
            .where(StockMovement.id == movement_id)
        )
        if movement is None:
            raise InventoryIntegrityError(
                f"Movimentação de ajuste {movement_id} ausente para o inventário {inventory.id}."
            )

        actual_items = frozenset((item.lot_id, item.quantity_delta) for item in movement.items)
        if (
            movement.operation_key != expected_key
            or movement.movement_type != expected_type.value
            or movement.actor_id != inventory.approved_by_id
            or movement.reason != inventory.approval_reason
            or actual_items != expected_items
        ):
            raise InventoryIntegrityError(
                f"Movimentação de ajuste {movement_id} inconsistente com o inventário "
                f"{inventory.id}."
            )

        try:
            self._stock_service._verify_movement_audit_event(
                session=session,
                movement=movement,
                expected_event_type=AuditEventType.STOCK_MOVEMENT_REGISTERED,
            )
        except AuditIntegrityError as exc:
            raise InventoryIntegrityError(
                f"Auditoria inconsistente para o ajuste {movement_id} do inventário "
                f"{inventory.id}."
            ) from exc
