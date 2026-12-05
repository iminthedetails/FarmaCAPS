"""Read-only PVPS/FEFO suggestions using the provisional eligibility snapshot."""

from dataclasses import dataclass
from datetime import UTC, date, datetime

from farmacaps.application.stock_query_service import LotStockSnapshot, StockQueryService
from farmacaps.application.stock_service import SQLITE_INT64_MAX, MovementItemInput


class InvalidFefoQuantityError(ValueError):
    """The requested quantity is not a positive, representable integer."""


class InsufficientEligibleStockError(ValueError):
    """A partial suggestion must not silently become a complete movement."""


@dataclass(frozen=True, slots=True)
class FefoAllocation:
    lot: LotStockSnapshot
    quantity: int


@dataclass(frozen=True, slots=True)
class FefoPlan:
    product_id: int
    base_unit: str
    as_of_date: date
    requested_quantity: int
    physical_quantity: int
    eligible_quantity: int
    allocations: tuple[FefoAllocation, ...]

    @property
    def allocated_quantity(self) -> int:
        return sum(allocation.quantity for allocation in self.allocations)

    @property
    def shortage_quantity(self) -> int:
        return self.requested_quantity - self.allocated_quantity

    @property
    def complete(self) -> bool:
        return self.shortage_quantity == 0

    def movement_items(self) -> tuple[MovementItemInput, ...]:
        """Prepare, not submit, a complete consumption request for operator review.

        StockService must still revalidate eligibility, balance and identity.
        The caller must confirm the physical lots and the intended operation.
        """
        if not self.complete:
            raise InsufficientEligibleStockError("Quantidade elegível insuficiente.")
        return tuple(
            MovementItemInput(
                lot_id=allocation.lot.lot_id,
                quantity_delta=-allocation.quantity,
                expected_product_id=allocation.lot.product_id,
                expected_base_unit=allocation.lot.base_unit,
                expected_product_revision=allocation.lot.product_identity_revision,
                expected_lot_revision=allocation.lot.lot_identity_revision,
            )
            for allocation in self.allocations
        )


def _order(lot: LotStockSnapshot) -> tuple[bool, date, bool, datetime, int]:
    # Dated lots first; non-expiring lots use receipt order. Unknown receipt
    # times go last among otherwise equivalent lots; ID is the stable tie-break.
    return (
        lot.expiry_date is None,
        lot.expiry_date or date.max,
        lot.received_at is None,
        lot.received_at or datetime.max.replace(tzinfo=UTC),
        lot.lot_id,
    )


class FefoService:
    """Generate advisory allocations from one consistent stock read."""

    def __init__(self, stock_query: StockQueryService) -> None:
        self._stock_query = stock_query

    def suggest_consumption(self, product_id: int, requested_quantity: int) -> FefoPlan:
        if (
            not isinstance(requested_quantity, int)
            or isinstance(requested_quantity, bool)
            or not 1 <= requested_quantity <= SQLITE_INT64_MAX
        ):
            raise InvalidFefoQuantityError("Quantidade solicitada inválida.")
        snapshot = self._stock_query.get_product_stock(product_id)
        remaining = requested_quantity
        allocations: list[FefoAllocation] = []
        for lot in sorted(snapshot.lots, key=_order):
            if remaining == 0:
                break
            if lot.eligible_quantity <= 0:
                continue
            quantity = min(remaining, lot.eligible_quantity)
            allocations.append(FefoAllocation(lot, quantity))
            remaining -= quantity
        return FefoPlan(
            product_id=snapshot.product_id,
            base_unit=snapshot.base_unit,
            as_of_date=snapshot.as_of_date,
            requested_quantity=requested_quantity,
            physical_quantity=snapshot.physical_quantity,
            eligible_quantity=snapshot.eligible_quantity,
            allocations=tuple(allocations),
        )
