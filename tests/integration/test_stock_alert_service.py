"""Current stock alerts against Alembic head, using synthetic stock only."""

from argparse import Namespace
from dataclasses import FrozenInstanceError
from datetime import date, timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import event

from farmacaps.application.catalog_service import (
    CatalogService,
    CreateLotRequest,
    CreateProductRequest,
    UpdateProductOperationalParamsRequest,
)
from farmacaps.application.stock_alert_service import StockAlertKind, StockAlertService
from farmacaps.application.stock_query_service import StockQueryService
from farmacaps.application.stock_service import (
    MovementItemInput,
    MovementRequest,
    ReversalRequest,
    StockService,
)
from farmacaps.infrastructure.database import create_database_engine
from farmacaps.infrastructure.models import ExpiryStatus, MovementType

TODAY = date(2026, 12, 5)
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def services(tmp_path):
    path = tmp_path / "alerts.sqlite3"
    config = Config(str(ROOT / "alembic.ini"))
    config.cmd_opts = Namespace(x=[f"db_path={path}"])
    command.upgrade(config, "head")
    engine = create_database_engine(path)
    try:
        yield (engine, CatalogService(engine), StockService(engine, today_provider=lambda: TODAY),
               StockQueryService(engine, today_provider=lambda: TODAY))
    finally:
        engine.dispose()


def _product(catalog, name="Synthetic", minimum=0, required=True):
    return catalog.create_product(CreateProductRequest(
        name, "test", "unit", required, False, min_stock=minimum,
    ))


def _lot(catalog, stock, product, code, quantity, days=0, status=ExpiryStatus.CONFIRMED):
    lot = catalog.create_lot(CreateLotRequest(
        product.id, status, lot_code=code,
        expiry_date=TODAY + timedelta(days=days) if status == ExpiryStatus.CONFIRMED else None,
    ))
    if quantity:
        _move(stock, lot, quantity, f"receipt-{lot.id}")
    return lot


def _move(stock, lot, delta, key, kind=MovementType.RECEIPT):
    return stock.register_movement(MovementRequest(
        key, kind, 1,
        (MovementItemInput(lot.id, delta, lot.product_id, lot.product_base_unit,
                           lot.product_identity_revision, lot.identity_revision),),
    ))


@pytest.mark.parametrize(("days", "kind", "band"), [
    (-1, StockAlertKind.EXPIRED, None), (0, StockAlertKind.EXPIRING, 7),
    (7, StockAlertKind.EXPIRING, 7), (8, StockAlertKind.EXPIRING, 30),
    (30, StockAlertKind.EXPIRING, 30), (31, StockAlertKind.EXPIRING, 60),
    (60, StockAlertKind.EXPIRING, 60), (61, StockAlertKind.EXPIRING, 90),
    (90, StockAlertKind.EXPIRING, 90), (91, None, None),
])
def test_expiry_boundaries_and_one_condition_per_lot(services, days, kind, band):
    _, catalog, stock, query = services
    product = _product(catalog)
    lot = _lot(catalog, stock, product, "A", 5, days)
    alerts = [a for a in StockAlertService(query).list_alerts() if a.lot_id is not None]
    if kind is None:
        assert alerts == []
    else:
        assert len(alerts) == 1
        a = alerts[0]
        assert (a.kind, a.days_to_expiry, a.expiry_threshold_days) == (kind, days, band)
        assert a.condition_key == (kind, product.id, lot.id)
        assert a.as_of_date == TODAY


def test_empty_lots_unknown_expiry_and_non_expiring(services):
    _, catalog, stock, query = services
    product = _product(catalog, required=False)
    _lot(catalog, stock, product, "empty", 0, -1)
    _lot(catalog, stock, product, "empty-unknown", 0, status=ExpiryStatus.UNKNOWN)
    unknown = _lot(catalog, stock, product, "unknown", 5, status=ExpiryStatus.UNKNOWN)
    _lot(catalog, stock, product, "not-applicable", 5, status=ExpiryStatus.NOT_APPLICABLE)
    assert [(a.kind, a.lot_id) for a in StockAlertService(query).list_alerts()] == [
        (StockAlertKind.UNKNOWN_EXPIRY, unknown.id),
    ]


def test_inactive_product_expiry_visible_without_low_stock(services):
    _, catalog, stock, query = services
    product = _product(catalog, minimum=10)
    lot = _lot(catalog, stock, product, "expired", 5, -1)
    catalog.update_product_operational_params(UpdateProductOperationalParamsRequest(
        product.id, active=False,
    ))
    alerts = StockAlertService(query).list_alerts()
    assert [(a.kind, a.lot_id) for a in alerts] == [(StockAlertKind.EXPIRED, lot.id)]
    assert alerts[0].product.eligible_quantity == 0


def test_low_stock_uses_eligible_not_physical_and_includes_equal_minimum(services):
    _, catalog, stock, query = services
    product = _product(catalog, minimum=10)
    _lot(catalog, stock, product, "good", 10, 100)
    _lot(catalog, stock, product, "expired", 100, -1)
    alerts = StockAlertService(query).list_alerts()
    low = next(a for a in alerts if a.kind == StockAlertKind.LOW_STOCK)
    assert low.product.eligible_quantity == 10 and low.product.physical_quantity == 110
    assert low.lot_id is None
    catalog.update_product_operational_params(UpdateProductOperationalParamsRequest(
        product.id, min_stock=9,
    ))
    assert all(a.kind != StockAlertKind.LOW_STOCK for a in StockAlertService(query).list_alerts())


def test_zero_no_lots_and_missing_minimum_are_distinct(services):
    _, catalog, _, query = services
    assert StockAlertService(query).list_alerts() == ()
    zero = _product(catalog, "zero", minimum=0)
    missing = _product(catalog, "missing", minimum=None)
    alerts = StockAlertService(query).list_alerts()
    assert [(a.kind, a.product.product_id) for a in alerts] == [
        (StockAlertKind.LOW_STOCK, zero.id),
        (StockAlertKind.MIN_STOCK_UNCONFIGURED, missing.id),
    ]
    assert alerts[0].product.min_stock == 0 and alerts[1].product.min_stock is None
    with pytest.raises(FrozenInstanceError):
        alerts[0].lot_id = 1


def test_recompute_after_consumption_and_reversal_without_writes(services):
    engine, catalog, stock, query = services
    product = _product(catalog, minimum=0)
    lot = _lot(catalog, stock, product, "A", 5)
    service = StockAlertService(query)
    before = service.list_alerts()
    consumed = _move(stock, lot, -5, "consume", MovementType.INTERNAL_CONSUMPTION)
    assert [a.kind for a in service.list_alerts()] == [StockAlertKind.LOW_STOCK]
    stock.reverse_movement(ReversalRequest("undo", consumed, 1, "synthetic"))
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.strip().split()[0].upper())

    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert service.list_alerts() == before
        assert service.list_alerts() == before
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert statements and set(statements) <= {"BEGIN", "SELECT"}


def test_one_date_per_read_and_escalation_preserves_key(services):
    engine, catalog, stock, _ = services
    product = _product(catalog)
    _lot(catalog, stock, product, "A", 5, 8)
    dates = iter((TODAY, TODAY + timedelta(days=1)))
    service = StockAlertService(StockQueryService(engine, today_provider=lambda: next(dates)))
    first, = service.list_alerts()
    second, = service.list_alerts()
    assert first.expiry_threshold_days == 30 and second.expiry_threshold_days == 7
    assert first.condition_key == second.condition_key
    assert second.as_of_date == TODAY + timedelta(days=1)


@pytest.mark.parametrize("thresholds", [(), (7, 7), (30, 7), (-1,), (True,), (1.5,), [7]])
def test_invalid_thresholds(services, thresholds):
    _, _, _, query = services
    with pytest.raises(ValueError):
        StockAlertService(query, expiry_thresholds=thresholds)


def test_custom_threshold_and_stable_order(services):
    _, catalog, stock, query = services
    product = _product(catalog)
    later = _lot(catalog, stock, product, "later", 5, 3)
    earlier = _lot(catalog, stock, product, "earlier", 5, 1)
    _lot(catalog, stock, product, "outside", 5, 4)
    alerts = StockAlertService(query, expiry_thresholds=(0, 3)).list_alerts()
    assert [a.lot_id for a in alerts] == [earlier.id, later.id]
    assert all(a.expiry_threshold_days == 3 for a in alerts)
