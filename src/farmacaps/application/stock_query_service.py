"""Read-only physical stock and provisional consumption eligibility (RN03–05).

No physical-state, opened-package or quarantine model exists yet. Eligibility
here is a catalog/expiry estimate, not clinical availability or authorization.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime

from sqlalchemy import Engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, joinedload, selectinload

from farmacaps.application.stock_service import (
    SQLITE_INT64_MAX,
    ConsumptionBlocker,
    DatabaseLockedError,
    consumption_blockers,
    local_civil_date_from_utc,
)
from farmacaps.infrastructure.models import ExpiryStatus, Lot, Product, StockMovementItem


class StockQueryError(Exception):
    """Base exception for invalid or inconsistent stock queries."""


class InvalidStockQueryError(StockQueryError):
    pass


class StockQueryNotFoundError(StockQueryError):
    pass


class StockQueryIntegrityError(StockQueryError):
    pass


@dataclass(frozen=True, slots=True)
class LotStockSnapshot:
    lot_id: int
    product_id: int
    base_unit: str
    product_identity_revision: int
    lot_identity_revision: int
    lot_code: str | None
    manufacturer: str | None
    expiry_status: ExpiryStatus
    expiry_date: date | None
    received_at: datetime | None
    as_of_date: date
    physical_quantity: int
    eligible_quantity: int
    blockers: tuple[ConsumptionBlocker, ...]

    @property
    def blocked_quantity(self) -> int:
        return self.physical_quantity - self.eligible_quantity


@dataclass(frozen=True, slots=True)
class ProductStockSnapshot:
    product_id: int
    name: str
    strength: str | None
    presentation: str | None
    category: str
    base_unit: str
    identity_revision: int
    active: bool
    expiry_required: bool
    controlled_flag: bool
    min_stock: int | None
    target_stock: int | None
    location: str | None
    as_of_date: date
    lots: tuple[LotStockSnapshot, ...]

    @property
    def physical_quantity(self) -> int:
        return sum(lot.physical_quantity for lot in self.lots)

    @property
    def eligible_quantity(self) -> int:
        return sum(lot.eligible_quantity for lot in self.lots)

    @property
    def blocked_quantity(self) -> int:
        return self.physical_quantity - self.eligible_quantity


def _unit_today() -> date:
    return local_civil_date_from_utc(datetime.now(UTC))


def _validate_id(value: int) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= SQLITE_INT64_MAX:
        raise InvalidStockQueryError("Identificador inválido.")


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


class StockQueryService:
    """Consistent read snapshots; all quantities are derived from the ledger.

    One read transaction and one civil date per public call. An eligible quantity
    is provisional: physical-state restrictions are not yet modeled. Never use
    these snapshots to bypass transactional revalidation in StockService.
    """

    def __init__(
        self, engine: Engine, *, today_provider: Callable[[], date] = _unit_today
    ) -> None:
        self._engine = engine
        self._today_provider = today_provider

    def _today(self) -> date:
        today = self._today_provider()
        if not isinstance(today, date) or isinstance(today, datetime):
            raise InvalidStockQueryError("Data civil inválida.")
        return today

    @contextmanager
    def _read(self) -> Iterator[Session]:
        try:
            with Session(self._engine, autoflush=False) as session, session.begin():
                yield session
        except OperationalError as exc:
            message = str(exc.orig).lower()
            if "locked" in message or "busy" in message:
                raise DatabaseLockedError(
                    "Banco temporariamente indisponível por bloqueio."
                ) from exc
            raise
        except (ValueError, TypeError) as exc:
            raise StockQueryIntegrityError("Dados de estoque inválidos no banco.") from exc

    @staticmethod
    def _balances(
        session: Session, *, product_id: int | None = None, lot_id: int | None = None
    ) -> dict[int, int]:
        query = select(StockMovementItem.lot_id, StockMovementItem.quantity_delta)
        if product_id is not None:
            query = query.join(Lot, Lot.id == StockMovementItem.lot_id).where(
                Lot.product_id == product_id
            )
        if lot_id is not None:
            query = query.where(StockMovementItem.lot_id == lot_id)
        balances: dict[int, int] = {}
        # Stream rows, never SQL SUM/TOTAL (overflow/rounding).
        for identifier, delta in session.execute(query.execution_options(yield_per=1000)):
            if not isinstance(delta, int) or isinstance(delta, bool):
                raise StockQueryIntegrityError(f"Delta inválido no lote {identifier}.")
            balances[identifier] = balances.get(identifier, 0) + delta
        return balances

    @staticmethod
    def _lot(lot: Lot, quantity: int, today: date) -> LotStockSnapshot:
        if not 0 <= quantity <= SQLITE_INT64_MAX:
            raise StockQueryIntegrityError(f"Saldo físico inválido no lote {lot.id}.")
        blockers = consumption_blockers(lot, today)
        return LotStockSnapshot(
            lot_id=lot.id,
            product_id=lot.product_id,
            base_unit=lot.product.base_unit,
            product_identity_revision=lot.product.identity_revision,
            lot_identity_revision=lot.identity_revision,
            lot_code=lot.lot_code,
            manufacturer=lot.manufacturer,
            expiry_status=ExpiryStatus(lot.expiry_status),
            expiry_date=lot.expiry_date,
            received_at=_utc(lot.received_at),
            as_of_date=today,
            physical_quantity=quantity,
            eligible_quantity=0 if blockers else quantity,
            blockers=blockers,
        )

    @classmethod
    def _product(
        cls, product: Product, balances: dict[int, int], today: date
    ) -> ProductStockSnapshot:
        return ProductStockSnapshot(
            product_id=product.id,
            name=product.name,
            strength=product.strength,
            presentation=product.presentation,
            category=product.category,
            base_unit=product.base_unit,
            identity_revision=product.identity_revision,
            active=product.active,
            expiry_required=product.expiry_required,
            controlled_flag=product.controlled_flag,
            min_stock=product.min_stock,
            target_stock=product.target_stock,
            location=product.location,
            as_of_date=today,
            lots=tuple(
                cls._lot(lot, balances.get(lot.id, 0), today)
                for lot in sorted(product.lots, key=lambda lot: lot.id)
            ),
        )

    def get_lot_stock(self, lot_id: int) -> LotStockSnapshot:
        _validate_id(lot_id)
        with self._read() as session:
            today = self._today()
            lot = session.scalar(
                select(Lot).options(joinedload(Lot.product)).where(Lot.id == lot_id)
            )
            if lot is None:
                raise StockQueryNotFoundError(f"Lote {lot_id} não encontrado.")
            return self._lot(lot, self._balances(session, lot_id=lot_id).get(lot_id, 0), today)

    def get_product_stock(self, product_id: int) -> ProductStockSnapshot:
        _validate_id(product_id)
        with self._read() as session:
            today = self._today()
            product = session.scalar(
                select(Product).options(selectinload(Product.lots)).where(Product.id == product_id)
            )
            if product is None:
                raise StockQueryNotFoundError(f"Produto {product_id} não encontrado.")
            return self._product(product, self._balances(session, product_id=product_id), today)

    def list_product_stock(self) -> tuple[ProductStockSnapshot, ...]:
        """Include inactive products and products/lots with zero or no stock."""
        with self._read() as session:
            return self._list_product_stock_in_session(session)

    def _list_product_stock_in_session(self, session: Session) -> tuple[ProductStockSnapshot, ...]:
        """Compose read services inside the caller-owned transaction."""
        today = self._today()
        products = session.scalars(
            select(Product).options(selectinload(Product.lots)).order_by(Product.id)
        ).all()
        balances = self._balances(session)
        return tuple(self._product(product, balances, today) for product in products)
