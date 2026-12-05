"""Read-only recorded consumption and loss indicators (RN19)."""

from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import StrEnum
from fractions import Fraction

from sqlalchemy import Engine, select
from sqlalchemy.orm import aliased

from farmacaps.application.stock_query_service import StockQueryIntegrityError, StockQueryService
from farmacaps.application.stock_service import (
    NEGATIVE_MOVEMENT_TYPES,
    POSITIVE_MOVEMENT_TYPES,
    local_civil_date_from_utc,
)
from farmacaps.infrastructure.models import (
    Lot,
    MovementType,
    Product,
    StockMovement,
    StockMovementItem,
)


class InvalidIndicatorPeriodError(ValueError):
    """Invalid report interval or clock."""


class IndicatorLimitation(StrEnum):
    COVERAGE_UNVERIFIED = "COVERAGE_UNVERIFIED"
    ELIGIBILITY_HISTORY_UNAVAILABLE = "ELIGIBILITY_HISTORY_UNAVAILABLE"
    PARTIAL_RECORDED_HISTORY = "PARTIAL_RECORDED_HISTORY"
    ZERO_PHYSICAL_BALANCE_DAYS = "ZERO_PHYSICAL_BALANCE_DAYS"
    NO_RECORDED_CONSUMPTION = "NO_RECORDED_CONSUMPTION"


@dataclass(frozen=True, slots=True)
class ProductIndicators:
    product_id: int
    name: str
    strength: str | None
    presentation: str | None
    base_unit: str
    active: bool
    internal_consumption: int
    consolidated_dispensing: int
    loss: int
    damage: int
    expiry_disposal: int
    transfer_out: int
    return_out: int
    adjustment_out: int
    recorded_history_days: int
    zero_physical_balance_days: int
    mean_recorded_consumption_per_day: Fraction | None
    limitations: tuple[IndicatorLimitation, ...]

    @property
    def consumption(self) -> int:
        return self.internal_consumption + self.consolidated_dispensing

    @property
    def total_losses(self) -> int:
        return self.loss + self.damage + self.expiry_disposal


@dataclass(frozen=True, slots=True)
class StockIndicatorReport:
    start_date: date
    end_date: date
    as_of_utc: datetime
    products: tuple[ProductIndicators, ...]

    @property
    def period_days(self) -> int:
        return (self.end_date - self.start_date).days + 1


@dataclass(slots=True)
class _Totals:
    daily_delta: dict[date, int] = field(default_factory=lambda: defaultdict(int))
    outflows: Counter[MovementType] = field(default_factory=Counter)


def _now() -> datetime:
    return datetime.now(UTC)


def _stored_utc(value: datetime) -> datetime:
    # SQLite DateTime stores UTC without its offset, by project convention.
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _history_days(
    daily_delta: dict[date, int], start: date, end: date,
) -> tuple[int, int]:
    """Count calendar days with recorded history and zero end-of-day physical stock.

    Only dates from the first recorded movement onward are counted. This does
    not establish real inventory coverage or historical consumption eligibility.
    Process event dates and gaps rather than iterating every calendar day.
    """
    if not daily_delta:
        return 0, 0
    first = min(daily_delta)
    cursor = max(start, first).toordinal()
    end_ordinal = end.toordinal()
    balance = 0
    zero_days = 0
    for day, delta in sorted(daily_delta.items()):
        ordinal = day.toordinal()
        if ordinal >= cursor:
            if balance == 0:
                zero_days += ordinal - cursor
            cursor = ordinal
        balance += delta
        if balance < 0:
            raise StockQueryIntegrityError(
                "Saldo físico diário negativo no histórico registrado."
            )
    if balance == 0:
        zero_days += end_ordinal - cursor + 1
    history_days = end_ordinal - max(start, first).toordinal() + 1
    return history_days, zero_days


class StockIndicatorService:
    """Descriptive, per-product reports; not a demand forecast or an audit."""

    def __init__(self, engine: Engine, *, utc_now_provider: Callable[[], datetime] = _now) -> None:
        self._query = StockQueryService(engine)
        self._utc_now_provider = utc_now_provider

    def get_report(self, start_date: date, end_date: date) -> StockIndicatorReport:
        """Inclusive completed civil days, with reversals known at report time.

        Net consumption/loss is attributed to the original movement date. For
        physical history, reversals affect the balance on their own date.
        """
        now = self._utc_now_provider()
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise InvalidIndicatorPeriodError("Relógio deve fornecer datetime com fuso horário.")
        as_of = now.astimezone(UTC)
        if (
            not isinstance(start_date, date) or isinstance(start_date, datetime)
            or not isinstance(end_date, date) or isinstance(end_date, datetime)
            or start_date > end_date or end_date >= local_civil_date_from_utc(as_of)
        ):
            raise InvalidIndicatorPeriodError("Informe um intervalo de dias civis completos.")

        reversal = aliased(StockMovement)
        query = (
            select(
                Lot.product_id, StockMovement.movement_type, StockMovement.created_at,
                StockMovementItem.quantity_delta, reversal.created_at,
            )
            .select_from(StockMovementItem)
            .join(Lot, Lot.id == StockMovementItem.lot_id)
            .join(StockMovement, StockMovement.id == StockMovementItem.movement_id)
            .outerjoin(reversal, reversal.reversal_of_id == StockMovement.id)
        )
        totals: dict[int, _Totals] = defaultdict(_Totals)
        with self._query._read() as session:
            products = session.scalars(select(Product).order_by(Product.id)).all()
            for product_id, kind, created_at, delta, reversed_at in session.execute(
                query.execution_options(yield_per=1000)
            ):
                timestamp = _stored_utc(created_at)
                if timestamp > as_of:
                    continue
                day = local_civil_date_from_utc(timestamp)
                if day > end_date:
                    continue
                movement_type = MovementType(kind)
                if (
                    not isinstance(delta, int) or isinstance(delta, bool) or delta == 0
                    or (movement_type in POSITIVE_MOVEMENT_TYPES and delta < 0)
                    or (movement_type in NEGATIVE_MOVEMENT_TYPES and delta > 0)
                ):
                    raise StockQueryIntegrityError(
                        "Delta incompatível com o tipo de movimentação."
                    )
                entry = totals[product_id]
                entry.daily_delta[day] += delta
                if start_date <= day and movement_type in NEGATIVE_MOVEMENT_TYPES:
                    if reversed_at is not None and _stored_utc(reversed_at) <= as_of:
                        continue
                    entry.outflows[movement_type] += -delta
            days = (end_date - start_date).days + 1
            rows = tuple(
                self._product_indicators(product, totals[product.id], start_date, end_date, days)
                for product in products
            )
        return StockIndicatorReport(start_date, end_date, as_of, rows)

    @staticmethod
    def _product_indicators(
        product: Product, totals: _Totals, start: date, end: date, days: int,
    ) -> ProductIndicators:
        history_days, zero_days = _history_days(totals.daily_delta, start, end)
        quantities = totals.outflows
        internal = quantities[MovementType.INTERNAL_CONSUMPTION]
        dispensing = quantities[MovementType.CONSOLIDATED_DISPENSING]
        consumption = internal + dispensing
        limitations = [
            IndicatorLimitation.COVERAGE_UNVERIFIED,
            IndicatorLimitation.ELIGIBILITY_HISTORY_UNAVAILABLE,
        ]
        if history_days < days:
            limitations.append(IndicatorLimitation.PARTIAL_RECORDED_HISTORY)
        if zero_days:
            limitations.append(IndicatorLimitation.ZERO_PHYSICAL_BALANCE_DAYS)
        if not consumption:
            limitations.append(IndicatorLimitation.NO_RECORDED_CONSUMPTION)
        return ProductIndicators(
            product_id=product.id,
            name=product.name,
            strength=product.strength,
            presentation=product.presentation,
            base_unit=product.base_unit,
            active=product.active,
            internal_consumption=internal,
            consolidated_dispensing=dispensing,
            loss=quantities[MovementType.LOSS],
            damage=quantities[MovementType.DAMAGE],
            expiry_disposal=quantities[MovementType.EXPIRY_DISPOSAL],
            transfer_out=quantities[MovementType.TRANSFER_OUT],
            return_out=quantities[MovementType.RETURN_OUT],
            adjustment_out=quantities[MovementType.ADJUSTMENT_OUT],
            recorded_history_days=history_days,
            zero_physical_balance_days=zero_days,
            mean_recorded_consumption_per_day=(
                Fraction(consumption, days) if history_days == days else None
            ),
            limitations=tuple(limitations),
        )
