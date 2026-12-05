"""Read-only current stock conditions (RN15; RN16 lifecycle not yet implemented)."""

from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from itertools import pairwise

from farmacaps.application.stock_query_service import ProductStockSnapshot, StockQueryService
from farmacaps.infrastructure.models import ExpiryStatus

DEFAULT_EXPIRY_THRESHOLDS = (7, 30, 60, 90)


class StockAlertKind(StrEnum):
    EXPIRED = "EXPIRED"
    EXPIRING = "EXPIRING"
    UNKNOWN_EXPIRY = "UNKNOWN_EXPIRY"
    LOW_STOCK = "LOW_STOCK"
    MIN_STOCK_UNCONFIGURED = "MIN_STOCK_UNCONFIGURED"


@dataclass(frozen=True, slots=True)
class StockAlert:
    kind: StockAlertKind
    product: ProductStockSnapshot
    lot_id: int | None = None
    days_to_expiry: int | None = None
    expiry_threshold_days: int | None = None

    @property
    def condition_key(self) -> tuple[StockAlertKind, int, int | None]:
        # Escalating an expiry band does not create another simultaneous condition.
        return (self.kind, self.product.product_id, self.lot_id)

    @property
    def as_of_date(self) -> date:
        return self.product.as_of_date


class StockAlertService:
    """Compute current conditions from one consistent stock read; never write.

    Eligibility is provisional (no quarantine or opened-package model). Expiry
    conditions include inactive products with physical stock. Product-level low
    stock/configuration conditions apply only to active products.
    """

    def __init__(
        self,
        stock_query: StockQueryService,
        *,
        expiry_thresholds: tuple[int, ...] = DEFAULT_EXPIRY_THRESHOLDS,
    ) -> None:
        if (
            not isinstance(expiry_thresholds, tuple)
            or not expiry_thresholds
            or any(type(n) is not int or n < 0 for n in expiry_thresholds)
            or any(a >= b for a, b in pairwise(expiry_thresholds))
        ):
            raise ValueError("Limiares de validade devem ser inteiros não negativos crescentes.")
        self._stock_query = stock_query
        self._expiry_thresholds = expiry_thresholds

    def list_alerts(self) -> tuple[StockAlert, ...]:
        alerts: list[StockAlert] = []
        for product in self._stock_query.list_product_stock():
            for lot in product.lots:
                if lot.physical_quantity <= 0:
                    continue
                if lot.expiry_status == ExpiryStatus.UNKNOWN or (
                    product.expiry_required and lot.expiry_date is None
                ):
                    alerts.append(StockAlert(StockAlertKind.UNKNOWN_EXPIRY, product, lot.lot_id))
                elif lot.expiry_status == ExpiryStatus.CONFIRMED and lot.expiry_date is not None:
                    days = (lot.expiry_date - product.as_of_date).days
                    if days < 0:
                        alerts.append(StockAlert(StockAlertKind.EXPIRED, product, lot.lot_id, days))
                    else:
                        threshold = next((n for n in self._expiry_thresholds if days <= n), None)
                        if threshold is not None:
                            alerts.append(StockAlert(
                                StockAlertKind.EXPIRING, product, lot.lot_id, days, threshold
                            ))
            if product.active:
                if product.min_stock is None:
                    alerts.append(StockAlert(StockAlertKind.MIN_STOCK_UNCONFIGURED, product))
                elif product.eligible_quantity <= product.min_stock:
                    alerts.append(StockAlert(StockAlertKind.LOW_STOCK, product))
        return tuple(sorted(alerts, key=_order))


def _order(alert: StockAlert) -> tuple[int, int, int, int]:
    priority = {
        StockAlertKind.EXPIRED: 0,
        StockAlertKind.UNKNOWN_EXPIRY: 1,
        StockAlertKind.EXPIRING: 2,
        StockAlertKind.LOW_STOCK: 3,
        StockAlertKind.MIN_STOCK_UNCONFIGURED: 4,
    }
    return (
        priority[alert.kind],
        alert.days_to_expiry if alert.days_to_expiry is not None else 0,
        alert.product.product_id,
        alert.lot_id or 0,
    )
