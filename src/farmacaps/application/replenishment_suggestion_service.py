"""Read-only replenishment suggestions (RN17), not automatic orders."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from sqlalchemy import Engine

from farmacaps.application.replenishment_service import (
    ReplenishmentService,
    StaleReplenishmentCatalogError,
)
from farmacaps.application.stock_query_service import ProductStockSnapshot, StockQueryService
from farmacaps.application.stock_service import StockService


class ReplenishmentSuggestionStatus(StrEnum):
    SUGGESTED = "SUGGESTED"
    NO_NEED = "NO_NEED"
    REVIEW_THRESHOLDS = "REVIEW_THRESHOLDS"
    REVIEW_STALE_REQUEST = "REVIEW_STALE_REQUEST"


@dataclass(frozen=True, slots=True)
class ReplenishmentSuggestion:
    product: ProductStockSnapshot
    pending_quantity: int | None
    suggested_quantity: int | None
    status: ReplenishmentSuggestionStatus

    @property
    def as_of_date(self) -> date:
        return self.product.as_of_date


class ReplenishmentSuggestionService:
    """One database, read transaction and civil date for stock and pending receipts."""

    def __init__(self, engine: Engine, *, today_provider: Callable[[], date] | None = None) -> None:
        self._query = (
            StockQueryService(engine) if today_provider is None
            else StockQueryService(engine, today_provider=today_provider)
        )
        self._replenishment = ReplenishmentService(engine, StockService(engine))

    def list_suggestions(self) -> tuple[ReplenishmentSuggestion, ...]:
        """Include all active products; omit quantities that require manual review."""
        results: list[ReplenishmentSuggestion] = []
        with self._query._read() as session:
            for product in self._query._list_product_stock_in_session(session):
                if not product.active:
                    continue
                try:
                    pending = self._replenishment._get_pending_quantity_in_session(
                        session, product.product_id,
                    )
                except StaleReplenishmentCatalogError:
                    results.append(ReplenishmentSuggestion(
                        product, None, None, ReplenishmentSuggestionStatus.REVIEW_STALE_REQUEST,
                    ))
                    continue
                if product.min_stock is None or product.target_stock is None:
                    results.append(ReplenishmentSuggestion(
                        product, pending, None, ReplenishmentSuggestionStatus.REVIEW_THRESHOLDS,
                    ))
                    continue
                quantity = max(0, product.target_stock - product.eligible_quantity - pending)
                status = (
                    ReplenishmentSuggestionStatus.SUGGESTED if quantity
                    else ReplenishmentSuggestionStatus.NO_NEED
                )
                results.append(ReplenishmentSuggestion(product, pending, quantity, status))
        return tuple(results)
