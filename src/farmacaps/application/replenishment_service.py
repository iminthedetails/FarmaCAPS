"""Transactional replenishment request and receipt service for FarmaCAPS.

Implements auxiliary replenishment tracking (RN17/RN18):
- Persists only fundamental states (``DRAFT``, ``FORWARDED``, ``CANCELLED``) and
  derives ``PARTIALLY_RECEIVED`` / ``FULLY_RECEIVED`` from net receipts
  (excluding verified full reversals).
- Integrates receipts atomically with ``StockService._register_movement_in_session``
  inside a single ``BEGIN IMMEDIATE`` transaction, ensuring ``StockMovement``,
  ``StockMovementItem``, ``AuditEvent``, and ``ReplenishmentReceipt`` commit or
  roll back together.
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
    StaleCatalogError,
    StockService,
)
from farmacaps.infrastructure.database import SQLITE_BEGIN_IMMEDIATE_OPTION
from farmacaps.infrastructure.models import (
    AuditEventType,
    Lot,
    MovementType,
    Product,
    ReplenishmentLine,
    ReplenishmentReceipt,
    ReplenishmentRequest,
    ReplenishmentStatus,
    StockMovement,
)

SQLITE_INT64_MAX: Final[int] = 2**63 - 1


class ReplenishmentServiceError(Exception):
    """Base exception for replenishment service errors."""


class InvalidReplenishmentError(ReplenishmentServiceError):
    """Raised when a replenishment request violates structural or business rules."""


class ReplenishmentNotFoundError(ReplenishmentServiceError):
    """Raised when a referenced replenishment request or line does not exist."""


class ReplenishmentProductNotFoundError(ReplenishmentServiceError):
    """Raised when a referenced product does not exist."""


class ReplenishmentLotNotFoundError(ReplenishmentServiceError):
    """Raised when a referenced lot does not exist."""


class ReplenishmentStateError(ReplenishmentServiceError):
    """Raised when an operation is not permitted in the request's current state."""


class ReplenishmentConflictError(ReplenishmentServiceError):
    """Raised on idempotency conflicts or collisions with external movement keys."""


class ReplenishmentIntegrityError(ReplenishmentServiceError):
    """Raised when linked ledger movements, reversals, units, or audit events are inconsistent."""


class StaleReplenishmentCatalogError(ReplenishmentIntegrityError):
    """Raised when product or lot catalog identity changed relative to replenishment expectations."""


class ReplenishmentDatabaseLockedError(ReplenishmentServiceError):
    """Raised when SQLite cannot acquire a lock within the configured busy timeout."""


@dataclass(frozen=True, slots=True)
class ReplenishmentLineInput:
    """Product, requested quantity, and mandatory catalog preconditions for a line."""

    product_id: int
    requested_quantity: int
    expected_base_unit: str
    expected_product_revision: int


@dataclass(frozen=True, slots=True)
class CreateReplenishmentRequest:
    """Input contract for creating a DRAFT replenishment request."""

    operation_key: str
    actor_id: int
    lines: Sequence[ReplenishmentLineInput]
    document_reference: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.lines, Sequence) and not isinstance(self.lines, (str, bytes)):
            object.__setattr__(self, "lines", tuple(self.lines))


@dataclass(frozen=True, slots=True)
class ForwardReplenishmentRequest:
    """Input contract for forwarding a DRAFT replenishment request."""

    request_id: int
    actor_id: int


@dataclass(frozen=True, slots=True)
class ReceiveLotInput:
    """Single lot quantity received against a replenishment line with lot revision."""

    lot_id: int
    quantity: int
    expected_lot_revision: int


@dataclass(frozen=True, slots=True)
class ReceiveReplenishmentItemsRequest:
    """Input contract for atomically receiving items against a forwarded line."""

    request_line_id: int
    operation_key: str
    actor_id: int
    items: Sequence[ReceiveLotInput]
    document_reference: str | None = None

    def __post_init__(self) -> None:
        if isinstance(self.items, Sequence) and not isinstance(self.items, (str, bytes)):
            object.__setattr__(self, "items", tuple(self.items))


@dataclass(frozen=True, slots=True)
class CancelReplenishmentRequest:
    """Input contract for cancelling pending quantities of a replenishment request."""

    request_id: int
    actor_id: int
    reason: str


@dataclass(frozen=True, slots=True)
class ReplenishmentReceiptSnapshot:
    """Immutable view of a linked receipt movement and its reversal state."""

    id: int
    request_line_id: int
    movement_id: int
    operation_key: str
    actor_id: int
    occurred_at: datetime
    document_reference: str | None
    total_quantity: int
    reversed: bool
    reversal_movement_id: int | None


@dataclass(frozen=True, slots=True)
class ReplenishmentLineSnapshot:
    """Immutable view of a replenishment line with net received and pending quantities."""

    id: int
    request_id: int
    product_id: int
    expected_base_unit: str
    expected_product_revision: int
    requested_quantity: int
    received_quantity: int
    unfulfilled_quantity: int
    pending_quantity: int
    receipts: tuple[ReplenishmentReceiptSnapshot, ...]


@dataclass(frozen=True, slots=True)
class ReplenishmentRequestSnapshot:
    """Immutable view of a replenishment request with derived lifecycle status."""

    id: int
    operation_key: str
    persisted_status: ReplenishmentStatus
    status: ReplenishmentStatus
    created_by_id: int
    created_at: datetime
    forwarded_by_id: int | None
    forwarded_at: datetime | None
    document_reference: str | None
    cancelled_by_id: int | None
    cancelled_at: datetime | None
    cancellation_reason: str | None
    lines: tuple[ReplenishmentLineSnapshot, ...]


def _default_utc_now() -> datetime:
    return datetime.now(UTC)


def _is_strict_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_valid_positive_int(value: object) -> TypeGuard[int]:
    return _is_strict_int(value) and 1 <= value <= SQLITE_INT64_MAX


def _is_valid_non_negative_int(value: object) -> TypeGuard[int]:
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
        raise InvalidReplenishmentError(f"{field_name} deve ser um texto obrigatório não vazio.")
    return value


def _validate_optional_text(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise InvalidReplenishmentError(f"{field_name} não pode ser vazio quando informado.")
    return value


class ReplenishmentService:
    """Transactional service for auxiliary replenishment requests and receipts."""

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
            raise InvalidReplenishmentError(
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
                raise ReplenishmentDatabaseLockedError(
                    "Banco temporariamente indisponível por bloqueio."
                ) from exc
            raise

    def get_request(self, request_id: int) -> ReplenishmentRequestSnapshot:
        """Return an immutable snapshot of a replenishment request and its net receipts."""
        if not _is_valid_positive_int(request_id):
            raise InvalidReplenishmentError("request_id deve ser um inteiro positivo válido.")
        try:
            with Session(self._engine) as session, session.begin():
                req = self._load_request(session, request_id)
                if req is None:
                    raise ReplenishmentNotFoundError(
                        f"Solicitação de reposição {request_id} não encontrada."
                    )
                return self._build_request_snapshot(session, req)
        except OperationalError as exc:
            if _is_database_locked_error(exc):
                raise ReplenishmentDatabaseLockedError(
                    "Banco temporariamente indisponível por bloqueio."
                ) from exc
            raise

    def get_pending_quantity(self, product_id: int) -> int:
        """Return total effective pending quantity across forwarded requests for a product."""
        if not _is_valid_positive_int(product_id):
            raise InvalidReplenishmentError("product_id deve ser um inteiro positivo válido.")
        try:
            with Session(self._engine) as session, session.begin():
                product = session.get(Product, product_id)
                if product is None:
                    raise ReplenishmentProductNotFoundError(f"Produto {product_id} não encontrado.")

                lines = session.scalars(
                    select(ReplenishmentLine)
                    .join(
                        ReplenishmentRequest,
                        ReplenishmentLine.request_id == ReplenishmentRequest.id,
                    )
                    .options(selectinload(ReplenishmentLine.receipts))
                    .where(
                        ReplenishmentLine.product_id == product_id,
                        ReplenishmentRequest.status == ReplenishmentStatus.FORWARDED.value,
                    )
                ).all()

                total_pending = 0
                for line in lines:
                    if (
                        line.expected_base_unit != product.base_unit
                        or line.expected_product_revision != product.identity_revision
                    ):
                        raise StaleReplenishmentCatalogError(
                            f"Cadastro do produto {product_id} incompatível com a linha "
                            f"{line.id}: esperado=(unidade='{line.expected_base_unit}', "
                            f"rev={line.expected_product_revision}), "
                            f"atual=(unidade='{product.base_unit}', "
                            f"rev={product.identity_revision})."
                        )
                    line_snap = self._build_line_snapshot(
                        session=session,
                        line=line,
                        persisted_status=ReplenishmentStatus.FORWARDED,
                    )
                    total_pending += line_snap.pending_quantity

                return total_pending
        except OperationalError as exc:
            if _is_database_locked_error(exc):
                raise ReplenishmentDatabaseLockedError(
                    "Banco temporariamente indisponível por bloqueio."
                ) from exc
            raise

    def create_request(
        self, request: CreateReplenishmentRequest
    ) -> ReplenishmentRequestSnapshot:
        """Create a DRAFT replenishment request, idempotently by operation_key."""
        operation_key = _require_non_empty_text(request.operation_key, "operation_key")
        if not _is_valid_positive_int(request.actor_id):
            raise InvalidReplenishmentError("actor_id deve ser um inteiro positivo válido.")
        document_reference = _validate_optional_text(
            request.document_reference, "document_reference"
        )
        lines_snapshot = self._snapshot_request_lines(request.lines)
        expected_lines_set = frozenset(
            (
                ln.product_id,
                ln.requested_quantity,
                ln.expected_base_unit,
                ln.expected_product_revision,
            )
            for ln in lines_snapshot
        )

        with self._immediate_write_session() as session:
            existing = session.scalar(
                select(ReplenishmentRequest)
                .options(
                    selectinload(ReplenishmentRequest.lines).selectinload(
                        ReplenishmentLine.receipts
                    )
                )
                .where(ReplenishmentRequest.operation_key == operation_key)
            )
            if existing is not None:
                existing_lines_set = frozenset(
                    (
                        ln.product_id,
                        ln.requested_quantity,
                        ln.expected_base_unit,
                        ln.expected_product_revision,
                    )
                    for ln in existing.lines
                )
                if (
                    existing.created_by_id == request.actor_id
                    and existing.document_reference == document_reference
                    and existing_lines_set == expected_lines_set
                ):
                    return self._build_request_snapshot(session, existing)
                raise ReplenishmentConflictError(
                    f"Chave de operação '{operation_key}' já utilizada com conteúdo diferente."
                )

            product_ids = [ln.product_id for ln in lines_snapshot]
            products_by_id = self._load_active_products(session, product_ids)
            for ln in lines_snapshot:
                product = products_by_id[ln.product_id]
                if (
                    product.base_unit != ln.expected_base_unit
                    or product.identity_revision != ln.expected_product_revision
                ):
                    raise StaleReplenishmentCatalogError(
                        f"Cadastro desatualizado para o produto {product.id}: "
                        f"esperado=(unidade='{ln.expected_base_unit}', "
                        f"rev={ln.expected_product_revision}), "
                        f"atual=(unidade='{product.base_unit}', "
                        f"rev={product.identity_revision})."
                    )

            req_row = ReplenishmentRequest(
                operation_key=operation_key,
                status=ReplenishmentStatus.DRAFT.value,
                created_by_id=request.actor_id,
                created_at=self._current_utc_timestamp(),
                document_reference=document_reference,
            )
            session.add(req_row)
            session.flush()

            for ln in lines_snapshot:
                session.add(
                    ReplenishmentLine(
                        request_id=req_row.id,
                        product_id=ln.product_id,
                        expected_base_unit=ln.expected_base_unit,
                        expected_product_revision=ln.expected_product_revision,
                        requested_quantity=ln.requested_quantity,
                    )
                )
            session.flush()

            loaded = self._load_request(session, req_row.id)
            assert loaded is not None
            snapshot = self._build_request_snapshot(session, loaded)

        return snapshot

    def forward_request(
        self, request: ForwardReplenishmentRequest
    ) -> ReplenishmentRequestSnapshot:
        """Transition a DRAFT replenishment request to FORWARDED."""
        if not _is_valid_positive_int(request.request_id):
            raise InvalidReplenishmentError("request_id deve ser um inteiro positivo válido.")
        if not _is_valid_positive_int(request.actor_id):
            raise InvalidReplenishmentError("actor_id deve ser um inteiro positivo válido.")

        with self._immediate_write_session() as session:
            req_row = self._load_request(session, request.request_id)
            if req_row is None:
                raise ReplenishmentNotFoundError(
                    f"Solicitação de reposição {request.request_id} não encontrada."
                )

            if req_row.status == ReplenishmentStatus.FORWARDED.value:
                if req_row.forwarded_by_id == request.actor_id:
                    return self._build_request_snapshot(session, req_row)
                raise ReplenishmentConflictError(
                    f"Solicitação {req_row.id} já foi encaminhada por outro operador."
                )

            if req_row.status != ReplenishmentStatus.DRAFT.value:
                raise ReplenishmentStateError(
                    f"Solicitação {req_row.id} está em estado {req_row.status} e não pode ser "
                    "encaminhada."
                )

            self._validate_request_historical_consistency(req_row)

            # Revalidate product existence, active status, base_unit, and identity_revision.
            product_ids = [ln.product_id for ln in req_row.lines]
            products_by_id = self._load_active_products(session, product_ids)
            for ln in req_row.lines:
                product = products_by_id[ln.product_id]
                if (
                    product.base_unit != ln.expected_base_unit
                    or product.identity_revision != ln.expected_product_revision
                ):
                    raise StaleReplenishmentCatalogError(
                        f"Cadastro do produto {product.id} divergiu desde o rascunho: "
                        f"esperado=(unidade='{ln.expected_base_unit}', "
                        f"rev={ln.expected_product_revision}), "
                        f"atual=(unidade='{product.base_unit}', "
                        f"rev={product.identity_revision})."
                    )

            req_row.status = ReplenishmentStatus.FORWARDED.value
            req_row.forwarded_by_id = request.actor_id
            req_row.forwarded_at = self._current_utc_timestamp()
            session.flush()
            snapshot = self._build_request_snapshot(session, req_row)

        return snapshot

    def receive_items(
        self, request: ReceiveReplenishmentItemsRequest
    ) -> ReplenishmentRequestSnapshot:
        """Atomically record a RECEIPT movement, audit event, and replenishment link."""
        if not _is_valid_positive_int(request.request_line_id):
            raise InvalidReplenishmentError("request_line_id deve ser um inteiro positivo válido.")
        operation_key = _require_non_empty_text(request.operation_key, "operation_key")
        if not _is_valid_positive_int(request.actor_id):
            raise InvalidReplenishmentError("actor_id deve ser um inteiro positivo válido.")
        document_reference = _validate_optional_text(
            request.document_reference, "document_reference"
        )
        items_snapshot = self._snapshot_receive_items(request.items)
        expected_items_set = frozenset((i.lot_id, i.quantity) for i in items_snapshot)

        with self._immediate_write_session() as session:
            # 1. Idempotency check BEFORE new-receipt state/pending rules.
            existing_mov = session.scalar(
                select(StockMovement)
                .options(selectinload(StockMovement.items))
                .where(StockMovement.operation_key == operation_key)
            )
            if existing_mov is not None:
                existing_receipt = session.scalar(
                    select(ReplenishmentReceipt).where(
                        ReplenishmentReceipt.movement_id == existing_mov.id
                    )
                )
                if (
                    existing_receipt is None
                    or existing_receipt.request_line_id != request.request_line_id
                ):
                    raise ReplenishmentConflictError(
                        f"Chave de operação '{operation_key}' já utilizada por movimentação "
                        "externa ou vinculada a outra linha."
                    )

                existing_items_set = frozenset(
                    (i.lot_id, i.quantity_delta) for i in existing_mov.items
                )
                if (
                    existing_mov.movement_type != MovementType.RECEIPT.value
                    or existing_mov.actor_id != request.actor_id
                    or existing_mov.document_reference != document_reference
                    or existing_items_set != expected_items_set
                ):
                    raise ReplenishmentConflictError(
                        f"Chave de operação '{operation_key}' já utilizada com conteúdo diferente."
                    )

                replay_lot_ids = [i.lot_id for i in items_snapshot]
                replay_lots = session.scalars(select(Lot).where(Lot.id.in_(replay_lot_ids))).all()
                replay_lots_by_id = {lot.id: lot for lot in replay_lots}
                for item in items_snapshot:
                    lot = replay_lots_by_id.get(item.lot_id)
                    if lot is None or lot.identity_revision != item.expected_lot_revision:
                        raise ReplenishmentConflictError(
                            f"Chave de operação '{operation_key}' já utilizada com revisão de "
                            "lote diferente."
                        )

                try:
                    self._stock_service._verify_movement_audit_event(
                        session=session,
                        movement=existing_mov,
                        expected_event_type=AuditEventType.STOCK_MOVEMENT_REGISTERED,
                    )
                except AuditIntegrityError as exc:
                    raise ReplenishmentIntegrityError(
                        f"Auditoria inconsistente para o recebimento {existing_mov.id}."
                    ) from exc

                linked_line = session.get(ReplenishmentLine, existing_receipt.request_line_id)
                if linked_line is None:
                    raise ReplenishmentIntegrityError(
                        f"Linha {existing_receipt.request_line_id} ausente para o recebimento."
                    )
                parent_req = self._load_request(session, linked_line.request_id)
                assert parent_req is not None
                return self._build_request_snapshot(session, parent_req)

            # 2. Load line, parent request, and product for a new receipt.
            line = session.scalar(
                select(ReplenishmentLine)
                .options(
                    selectinload(ReplenishmentLine.product),
                    selectinload(ReplenishmentLine.receipts),
                )
                .where(ReplenishmentLine.id == request.request_line_id)
            )
            if line is None:
                raise ReplenishmentNotFoundError(
                    f"Linha de solicitação {request.request_line_id} não encontrada."
                )

            req_row = self._load_request(session, line.request_id)
            assert req_row is not None

            if req_row.status != ReplenishmentStatus.FORWARDED.value:
                raise ReplenishmentStateError(
                    f"Solicitação {req_row.id} está em estado {req_row.status} e não aceita "
                    "recebimentos."
                )

            if (
                line.product.base_unit != line.expected_base_unit
                or line.product.identity_revision != line.expected_product_revision
            ):
                raise StaleReplenishmentCatalogError(
                    f"Cadastro do produto {line.product_id} incompatível com a solicitação: "
                    f"esperado=(unidade='{line.expected_base_unit}', "
                    f"rev={line.expected_product_revision}), "
                    f"atual=(unidade='{line.product.base_unit}', "
                    f"rev={line.product.identity_revision})."
                )

            # 3. Compute net pending quantity and validate no excess receipt.
            line_snap = self._build_line_snapshot(
                session=session,
                line=line,
                persisted_status=ReplenishmentStatus.FORWARDED,
            )
            incoming_total = sum(i.quantity for i in items_snapshot)
            if incoming_total > line_snap.pending_quantity:
                raise InvalidReplenishmentError(
                    f"Recebimento ({incoming_total}) excede a quantidade pendente "
                    f"({line_snap.pending_quantity}) na linha {line.id}."
                )

            # 4. Validate all lots exist, belong to the requested product, and match revision.
            lot_ids = [i.lot_id for i in items_snapshot]
            lots = session.scalars(select(Lot).where(Lot.id.in_(lot_ids))).all()
            lots_by_id = {lot.id: lot for lot in lots}
            for item in items_snapshot:
                lot = lots_by_id.get(item.lot_id)
                if lot is None:
                    raise ReplenishmentLotNotFoundError(f"Lote {item.lot_id} não encontrado.")
                if lot.product_id != line.product_id:
                    raise InvalidReplenishmentError(
                        f"Lote {item.lot_id} pertence ao produto {lot.product_id}, mas a linha "
                        f"{line.id} solicita o produto {line.product_id}."
                    )
                if lot.identity_revision != item.expected_lot_revision:
                    raise StaleReplenishmentCatalogError(
                        f"Revisão de lote desatualizada para o lote {item.lot_id}: "
                        f"esperada={item.expected_lot_revision}, atual={lot.identity_revision}."
                    )

            # 5. Register RECEIPT + AuditEvent + ReplenishmentReceipt atomically.
            try:
                movement_id = self._stock_service._register_movement_in_session(
                    session=session,
                    request=MovementRequest(
                        operation_key=operation_key,
                        movement_type=MovementType.RECEIPT,
                        actor_id=request.actor_id,
                        document_reference=document_reference,
                        items=tuple(
                            MovementItemInput(
                                lot_id=i.lot_id,
                                quantity_delta=i.quantity,
                                expected_product_id=line.product_id,
                                expected_base_unit=line.expected_base_unit,
                                expected_product_revision=line.expected_product_revision,
                                expected_lot_revision=i.expected_lot_revision,
                            )
                            for i in items_snapshot
                        ),
                    ),
                    allow_existing_key=False,
                )
            except IdempotencyConflictError as exc:
                raise ReplenishmentConflictError(
                    f"Colisão de chave de operação '{operation_key}' ao registrar recebimento."
                ) from exc
            except StaleCatalogError as exc:
                raise StaleReplenishmentCatalogError(
                    f"Cadastro desatualizado ao registrar recebimento '{operation_key}'."
                ) from exc

            session.add(
                ReplenishmentReceipt(
                    request_line_id=line.id,
                    movement_id=movement_id,
                )
            )
            session.flush()
            session.expire(line, ["receipts"])

            reloaded = self._load_request(session, req_row.id)
            assert reloaded is not None
            snapshot = self._build_request_snapshot(session, reloaded)

        return snapshot

    def cancel_request(
        self, request: CancelReplenishmentRequest
    ) -> ReplenishmentRequestSnapshot:
        """Cancel a DRAFT or non-fully-received FORWARDED replenishment request."""
        if not _is_valid_positive_int(request.request_id):
            raise InvalidReplenishmentError("request_id deve ser um inteiro positivo válido.")
        if not _is_valid_positive_int(request.actor_id):
            raise InvalidReplenishmentError("actor_id deve ser um inteiro positivo válido.")
        reason = _require_non_empty_text(request.reason, "reason")

        with self._immediate_write_session() as session:
            req_row = self._load_request(session, request.request_id)
            if req_row is None:
                raise ReplenishmentNotFoundError(
                    f"Solicitação de reposição {request.request_id} não encontrada."
                )

            if req_row.status == ReplenishmentStatus.CANCELLED.value:
                raise ReplenishmentStateError(f"Solicitação {req_row.id} já está cancelada.")

            self._validate_request_historical_consistency(req_row)

            if req_row.status == ReplenishmentStatus.FORWARDED.value:
                current_snap = self._build_request_snapshot(session, req_row)
                if current_snap.status == ReplenishmentStatus.FULLY_RECEIVED:
                    raise ReplenishmentStateError(
                        f"Solicitação {req_row.id} já foi integralmente recebida e não pode ser "
                        "cancelada."
                    )

            req_row.status = ReplenishmentStatus.CANCELLED.value
            req_row.cancelled_by_id = request.actor_id
            req_row.cancelled_at = self._current_utc_timestamp()
            req_row.cancellation_reason = reason
            session.flush()
            snapshot = self._build_request_snapshot(session, req_row)

        return snapshot

    @staticmethod
    def _snapshot_request_lines(
        lines: Sequence[ReplenishmentLineInput],
    ) -> tuple[ReplenishmentLineInput, ...]:
        if isinstance(lines, (str, bytes)) or not isinstance(lines, Sequence):
            raise InvalidReplenishmentError("lines deve ser uma sequência de linhas.")
        if not lines:
            raise InvalidReplenishmentError("A solicitação deve conter pelo menos um produto.")

        snapshot: list[ReplenishmentLineInput] = []
        seen_products: set[int] = set()
        for ln in lines:
            if not isinstance(ln, ReplenishmentLineInput):
                raise InvalidReplenishmentError("Cada linha deve ser ReplenishmentLineInput.")
            if not _is_valid_positive_int(ln.product_id):
                raise InvalidReplenishmentError("product_id deve ser um inteiro positivo válido.")
            if ln.product_id in seen_products:
                raise InvalidReplenishmentError(
                    f"Produto {ln.product_id} duplicado na solicitação."
                )
            seen_products.add(ln.product_id)
            if not _is_valid_positive_int(ln.requested_quantity):
                raise InvalidReplenishmentError(
                    "requested_quantity deve ser um inteiro positivo dentro dos limites do SQLite."
                )
            expected_base_unit = _require_non_empty_text(
                ln.expected_base_unit, "expected_base_unit"
            )
            if not _is_valid_non_negative_int(ln.expected_product_revision):
                raise InvalidReplenishmentError(
                    "expected_product_revision deve ser um inteiro não negativo dentro dos "
                    "limites do SQLite."
                )
            snapshot.append(
                ReplenishmentLineInput(
                    product_id=ln.product_id,
                    requested_quantity=ln.requested_quantity,
                    expected_base_unit=expected_base_unit,
                    expected_product_revision=ln.expected_product_revision,
                )
            )
        return tuple(snapshot)

    @staticmethod
    def _snapshot_receive_items(
        items: Sequence[ReceiveLotInput],
    ) -> tuple[ReceiveLotInput, ...]:
        if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
            raise InvalidReplenishmentError("items deve ser uma sequência de lotes.")
        if not items:
            raise InvalidReplenishmentError("O recebimento deve conter pelo menos um lote.")

        snapshot: list[ReceiveLotInput] = []
        seen_lots: set[int] = set()
        for item in items:
            if not isinstance(item, ReceiveLotInput):
                raise InvalidReplenishmentError("Cada item deve ser ReceiveLotInput.")
            if not _is_valid_positive_int(item.lot_id):
                raise InvalidReplenishmentError("lot_id deve ser um inteiro positivo válido.")
            if item.lot_id in seen_lots:
                raise InvalidReplenishmentError(f"Lote {item.lot_id} duplicado no recebimento.")
            seen_lots.add(item.lot_id)
            if not _is_valid_positive_int(item.quantity):
                raise InvalidReplenishmentError(
                    "quantity deve ser um inteiro positivo dentro dos limites do SQLite."
                )
            if not _is_valid_non_negative_int(item.expected_lot_revision):
                raise InvalidReplenishmentError(
                    "expected_lot_revision deve ser um inteiro não negativo dentro dos limites "
                    "do SQLite."
                )
            snapshot.append(
                ReceiveLotInput(
                    lot_id=item.lot_id,
                    quantity=item.quantity,
                    expected_lot_revision=item.expected_lot_revision,
                )
            )
        return tuple(snapshot)

    @staticmethod
    def _load_request(session: Session, request_id: int) -> ReplenishmentRequest | None:
        return session.scalar(
            select(ReplenishmentRequest)
            .options(
                selectinload(ReplenishmentRequest.lines).selectinload(ReplenishmentLine.receipts)
            )
            .where(ReplenishmentRequest.id == request_id)
        )

    @staticmethod
    def _load_active_products(
        session: Session, product_ids: Sequence[int]
    ) -> dict[int, Product]:
        products = session.scalars(select(Product).where(Product.id.in_(product_ids))).all()
        products_by_id = {p.id: p for p in products}
        for pid in product_ids:
            product = products_by_id.get(pid)
            if product is None:
                raise ReplenishmentProductNotFoundError(f"Produto {pid} não encontrado.")
            if not product.active:
                raise InvalidReplenishmentError(
                    f"Produto '{product.name}' (id={pid}) está inativo."
                )
        return products_by_id

    @staticmethod
    def _validate_request_historical_consistency(req_row: ReplenishmentRequest) -> None:
        if not req_row.lines:
            raise ReplenishmentIntegrityError(
                f"Solicitação de reposição {req_row.id} não possui linhas."
            )
        has_any_receipts = any(bool(ln.receipts) for ln in req_row.lines)
        if req_row.status == ReplenishmentStatus.DRAFT.value and has_any_receipts:
            raise ReplenishmentIntegrityError(
                f"Solicitação {req_row.id} em estado DRAFT possui recebimentos vinculados."
            )
        if (
            req_row.status == ReplenishmentStatus.CANCELLED.value
            and req_row.forwarded_by_id is None
            and has_any_receipts
        ):
            raise ReplenishmentIntegrityError(
                f"Solicitação {req_row.id} cancelada sem encaminhamento prévio possui "
                "recebimentos vinculados."
            )

    def _build_request_snapshot(
        self,
        session: Session,
        req_row: ReplenishmentRequest,
    ) -> ReplenishmentRequestSnapshot:
        self._validate_request_historical_consistency(req_row)
        persisted_status = ReplenishmentStatus(req_row.status)
        sorted_lines = sorted(req_row.lines, key=lambda ln: ln.id)
        line_snapshots = tuple(
            self._build_line_snapshot(
                session=session,
                line=ln,
                persisted_status=persisted_status,
            )
            for ln in sorted_lines
        )

        derived_status = persisted_status
        if persisted_status == ReplenishmentStatus.FORWARDED:
            total_requested = sum(ln.requested_quantity for ln in line_snapshots)
            total_received = sum(ln.received_quantity for ln in line_snapshots)
            if total_received == 0:
                derived_status = ReplenishmentStatus.FORWARDED
            elif total_received < total_requested:
                derived_status = ReplenishmentStatus.PARTIALLY_RECEIVED
            else:
                derived_status = ReplenishmentStatus.FULLY_RECEIVED

        return ReplenishmentRequestSnapshot(
            id=req_row.id,
            operation_key=req_row.operation_key,
            persisted_status=persisted_status,
            status=derived_status,
            created_by_id=req_row.created_by_id,
            created_at=_normalize_required_utc(req_row.created_at),
            forwarded_by_id=req_row.forwarded_by_id,
            forwarded_at=_normalize_optional_utc(req_row.forwarded_at),
            document_reference=req_row.document_reference,
            cancelled_by_id=req_row.cancelled_by_id,
            cancelled_at=_normalize_optional_utc(req_row.cancelled_at),
            cancellation_reason=req_row.cancellation_reason,
            lines=line_snapshots,
        )

    def _build_line_snapshot(
        self,
        *,
        session: Session,
        line: ReplenishmentLine,
        persisted_status: ReplenishmentStatus,
    ) -> ReplenishmentLineSnapshot:
        sorted_receipts = sorted(line.receipts, key=lambda r: r.id)
        receipt_snapshots: list[ReplenishmentReceiptSnapshot] = []
        net_received = 0

        for receipt in sorted_receipts:
            movement = session.scalar(
                select(StockMovement)
                .options(selectinload(StockMovement.items))
                .where(StockMovement.id == receipt.movement_id)
            )
            if movement is None:
                raise ReplenishmentIntegrityError(
                    f"Movimentação {receipt.movement_id} ausente para o recebimento {receipt.id}."
                )
            if movement.movement_type != MovementType.RECEIPT.value or not movement.items:
                raise ReplenishmentIntegrityError(
                    f"Movimentação {movement.id} vinculada ao recebimento {receipt.id} é inválida."
                )

            try:
                self._stock_service._verify_movement_audit_event(
                    session=session,
                    movement=movement,
                    expected_event_type=AuditEventType.STOCK_MOVEMENT_REGISTERED,
                )
            except AuditIntegrityError as exc:
                raise ReplenishmentIntegrityError(
                    f"Auditoria inconsistente para o recebimento {movement.id}."
                ) from exc

            item_lot_ids = [item.lot_id for item in movement.items]
            lots = session.scalars(
                select(Lot).options(selectinload(Lot.product)).where(Lot.id.in_(item_lot_ids))
            ).all()
            lots_by_id = {lot.id: lot for lot in lots}

            receipt_qty = 0
            for item in movement.items:
                if item.quantity_delta <= 0:
                    raise ReplenishmentIntegrityError(
                        f"Item inválido na movimentação de recebimento {movement.id}."
                    )
                lot = lots_by_id.get(item.lot_id)
                if lot is None:
                    raise ReplenishmentIntegrityError(
                        f"Lote {item.lot_id} ausente no recebimento {movement.id}."
                    )
                if lot.product_id != line.product_id:
                    raise ReplenishmentIntegrityError(
                        f"Recebimento {movement.id} contém lote {lot.id} do produto "
                        f"{lot.product_id}, incompatível com a linha {line.id} (produto "
                        f"{line.product_id})."
                    )
                if (
                    lot.product.base_unit != line.expected_base_unit
                    or lot.product.identity_revision != line.expected_product_revision
                ):
                    raise ReplenishmentIntegrityError(
                        f"Recebimento {movement.id} possui cadastro "
                        f"(unidade='{lot.product.base_unit}', rev={lot.product.identity_revision}) "
                        f"incompatível com a linha {line.id} "
                        f"(unidade='{line.expected_base_unit}', "
                        f"rev={line.expected_product_revision})."
                    )
                receipt_qty += int(item.quantity_delta)

            reversal = session.scalar(
                select(StockMovement)
                .options(selectinload(StockMovement.items))
                .where(StockMovement.reversal_of_id == movement.id)
            )

            is_reversed = False
            reversal_id: int | None = None
            if reversal is not None:
                if reversal.movement_type != MovementType.REVERSAL.value or not reversal.items:
                    raise ReplenishmentIntegrityError(
                        f"Estorno {reversal.id} inconsistente para o recebimento {movement.id}."
                    )
                expected_inverse = frozenset(
                    (i.lot_id, -int(i.quantity_delta)) for i in movement.items
                )
                actual_inverse = frozenset(
                    (i.lot_id, int(i.quantity_delta)) for i in reversal.items
                )
                if actual_inverse != expected_inverse:
                    raise ReplenishmentIntegrityError(
                        f"Itens do estorno {reversal.id} não invertem integralmente o "
                        f"recebimento {movement.id}."
                    )
                try:
                    self._stock_service._verify_movement_audit_event(
                        session=session,
                        movement=reversal,
                        expected_event_type=AuditEventType.STOCK_MOVEMENT_REVERSED,
                    )
                except AuditIntegrityError as exc:
                    raise ReplenishmentIntegrityError(
                        f"Auditoria inconsistente para o estorno {reversal.id}."
                    ) from exc
                is_reversed = True
                reversal_id = reversal.id
            else:
                net_received += receipt_qty

            receipt_snapshots.append(
                ReplenishmentReceiptSnapshot(
                    id=receipt.id,
                    request_line_id=receipt.request_line_id,
                    movement_id=movement.id,
                    operation_key=movement.operation_key,
                    actor_id=movement.actor_id,
                    occurred_at=_normalize_required_utc(movement.created_at),
                    document_reference=movement.document_reference,
                    total_quantity=receipt_qty,
                    reversed=is_reversed,
                    reversal_movement_id=reversal_id,
                )
            )

        if net_received > line.requested_quantity:
            raise ReplenishmentIntegrityError(
                f"Quantidade recebida líquida ({net_received}) excede a solicitada "
                f"({line.requested_quantity}) na linha {line.id}."
            )

        unfulfilled = line.requested_quantity - net_received
        pending = unfulfilled if persisted_status == ReplenishmentStatus.FORWARDED else 0

        return ReplenishmentLineSnapshot(
            id=line.id,
            request_id=line.request_id,
            product_id=line.product_id,
            expected_base_unit=line.expected_base_unit,
            expected_product_revision=line.expected_product_revision,
            requested_quantity=line.requested_quantity,
            received_quantity=net_received,
            unfulfilled_quantity=unfulfilled,
            pending_quantity=pending,
            receipts=tuple(receipt_snapshots),
        )
