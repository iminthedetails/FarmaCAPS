"""FEFO suggestions using real ledger data and the migrated SQLite schema."""

from argparse import Namespace
from dataclasses import FrozenInstanceError
from datetime import UTC, date, datetime, timedelta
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
from farmacaps.application.fefo_service import (
    FefoService,
    InsufficientEligibleStockError,
    InvalidFefoQuantityError,
)
from farmacaps.application.stock_query_service import (
    InvalidStockQueryError,
    StockQueryNotFoundError,
    StockQueryService,
)
from farmacaps.application.stock_service import (
    SQLITE_INT64_MAX,
    IneligibleLotError,
    InsufficientStockError,
    MovementItemInput,
    MovementRequest,
    StockService,
)
from farmacaps.infrastructure.database import create_database_engine
from farmacaps.infrastructure.models import ExpiryStatus, MovementType

TODAY = date(2026, 12, 5)
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def services(tmp_path):
    path = tmp_path / "fefo.sqlite3"
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.cmd_opts = Namespace(x=[f"db_path={path}"])
    command.upgrade(cfg, "head")
    engine = create_database_engine(path)
    try:
        yield (
            engine,
            CatalogService(engine),
            StockService(engine, today_provider=lambda: TODAY),
            FefoService(StockQueryService(engine, today_provider=lambda: TODAY)),
        )
    finally:
        engine.dispose()


def _product(catalog, name="Synthetic", required=True):
    return catalog.create_product(CreateProductRequest(name, "test", "unit", required, False))


def _lot(catalog, stock, product, code, quantity, expiry=TODAY,
         status=ExpiryStatus.CONFIRMED, received=None):
    lot = catalog.create_lot(CreateLotRequest(
        product.id, status, lot_code=code, expiry_date=expiry, received_at=received,
    ))
    if quantity:
        stock.register_movement(MovementRequest(
            f"receipt-{lot.id}", MovementType.RECEIPT, 1,
            (MovementItemInput(lot.id, quantity, lot.product_id, lot.product_base_unit,
                               lot.product_identity_revision, lot.identity_revision),),
        ))
    return lot


def _allocations(plan):
    return [(a.lot.lot_id, a.quantity) for a in plan.allocations]


def test_earliest_expiry_then_partial_last_lot(services):
    _, catalog, stock, fefo = services
    product = _product(catalog)
    late = _lot(catalog, stock, product, "late", 20, TODAY + timedelta(days=8))
    early = _lot(catalog, stock, product, "early", 5)
    middle = _lot(catalog, stock, product, "middle", 6, TODAY + timedelta(days=2))
    plan = fefo.suggest_consumption(product.id, 14)
    assert _allocations(plan) == [(early.id, 5), (middle.id, 6), (late.id, 3)]
    assert plan.complete and plan.shortage_quantity == 0 and plan.allocated_quantity == 14
    assert plan.physical_quantity == plan.eligible_quantity == 31
    assert plan.base_unit == "unit" and plan.as_of_date == TODAY
    with pytest.raises(FrozenInstanceError):
        plan.requested_quantity = 1
    with pytest.raises(FrozenInstanceError):
        plan.allocations[0].quantity = 1


def test_receipt_ties_unknown_receipts_last_and_id_tiebreak(services):
    _, catalog, stock, fefo = services
    product = _product(catalog)
    old = datetime(2026, 12, 1, tzinfo=UTC)
    unknown = _lot(catalog, stock, product, "unknown", 1)
    newer = _lot(catalog, stock, product, "newer", 1, received=old + timedelta(days=1))
    first = _lot(catalog, stock, product, "first", 1, received=old)
    second = _lot(catalog, stock, product, "second", 1, received=old)
    assert _allocations(fefo.suggest_consumption(product.id, 4)) == [
        (first.id, 1), (second.id, 1), (newer.id, 1), (unknown.id, 1),
    ]


def test_dated_lots_precede_not_applicable_and_fifo_for_undated(services):
    _, catalog, stock, fefo = services
    product = _product(catalog, required=False)
    old = datetime(2026, 11, 1, tzinfo=UTC)
    a = _lot(catalog, stock, product, "A", 1, None, ExpiryStatus.NOT_APPLICABLE, old)
    b = _lot(catalog, stock, product, "B", 1, None, ExpiryStatus.NOT_APPLICABLE,
             old + timedelta(days=1))
    c = _lot(catalog, stock, product, "C", 1, date.max)
    assert _allocations(fefo.suggest_consumption(product.id, 3)) == [
        (c.id, 1), (a.id, 1), (b.id, 1),
    ]


def test_blocked_zero_and_unrelated_lots_excluded_and_shortage_explicit(services):
    _, catalog, stock, fefo = services
    product = _product(catalog)
    other = _product(catalog, "other")
    _lot(catalog, stock, other, "other", 100)
    _lot(catalog, stock, product, "expired", 20, TODAY - timedelta(days=1))
    _lot(catalog, stock, product, "unknown", 30, None, ExpiryStatus.UNKNOWN)
    _lot(catalog, stock, product, None, 40)
    _lot(catalog, stock, product, "empty", 0)
    good = _lot(catalog, stock, product, "good", 3)
    plan = fefo.suggest_consumption(product.id, 5)
    assert _allocations(plan) == [(good.id, 3)]
    assert plan.physical_quantity == 93 and plan.eligible_quantity == 3
    assert not plan.complete and plan.shortage_quantity == 2
    with pytest.raises(InsufficientEligibleStockError):
        plan.movement_items()


def test_no_lots_and_inactive_product(services):
    _, catalog, stock, fefo = services
    product = _product(catalog)
    empty = fefo.suggest_consumption(product.id, 3)
    assert empty.allocations == () and empty.shortage_quantity == 3
    _lot(catalog, stock, product, "A", 5)
    catalog.update_product_operational_params(
        UpdateProductOperationalParamsRequest(product.id, active=False)
    )
    inactive = fefo.suggest_consumption(product.id, 3)
    assert inactive.allocations == () and inactive.physical_quantity == 5
    assert inactive.eligible_quantity == 0 and inactive.shortage_quantity == 3


@pytest.mark.parametrize("quantity", [True, False, 0, -1, 1.0, "2", None, 2**63])
def test_invalid_quantities(services, quantity):
    *_, fefo = services
    with pytest.raises(InvalidFefoQuantityError):
        fefo.suggest_consumption(1, quantity)


def test_invalid_and_unknown_products(services):
    *_, fefo = services
    with pytest.raises(InvalidStockQueryError):
        fefo.suggest_consumption(True, 1)
    with pytest.raises(StockQueryNotFoundError):
        fefo.suggest_consumption(100, 1)


def test_plan_is_read_only_and_prepares_exact_items(services):
    engine, catalog, stock, fefo = services
    product = _product(catalog)
    lot = _lot(catalog, stock, product, "A", 8)
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.strip().split()[0].upper())

    event.listen(engine, "before_cursor_execute", capture)
    try:
        plan = fefo.suggest_consumption(product.id, 4)
        items = plan.movement_items()
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert "SELECT" in statements
    assert not set(statements) & {"INSERT", "UPDATE", "DELETE", "REPLACE"}
    assert items == (MovementItemInput(lot.id, -4, product.id, product.base_unit,
                                       product.identity_revision, lot.identity_revision),)
    assert stock.get_lot_balance(lot.id) == 8
    stock.register_movement(MovementRequest("confirmed", MovementType.INTERNAL_CONSUMPTION, 1, items))
    assert stock.get_lot_balance(lot.id) == 4


def test_plan_does_not_reserve_and_stock_service_revalidates(services):
    _, catalog, stock, fefo = services
    product = _product(catalog)
    lot = _lot(catalog, stock, product, "A", 5)
    old = fefo.suggest_consumption(product.id, 5)
    newer = fefo.suggest_consumption(product.id, 1)
    stock.register_movement(MovementRequest("other", MovementType.INTERNAL_CONSUMPTION, 1,
                                             newer.movement_items()))
    with pytest.raises(InsufficientStockError):
        stock.register_movement(MovementRequest("old", MovementType.INTERNAL_CONSUMPTION, 1,
                                                 old.movement_items()))
    assert stock.get_lot_balance(lot.id) == 4


def test_expiry_revalidated_at_confirmation(services):
    engine, catalog, stock, fefo = services
    product = _product(catalog)
    lot = _lot(catalog, stock, product, "A", 5)
    plan = fefo.suggest_consumption(product.id, 5)
    later = StockService(engine, today_provider=lambda: TODAY + timedelta(days=1))
    with pytest.raises(IneligibleLotError):
        later.register_movement(MovementRequest("expired", MovementType.INTERNAL_CONSUMPTION, 1,
                                                 plan.movement_items()))
    assert stock.get_lot_balance(lot.id) == 5


def test_integer_boundary_and_large_product_total(services):
    _, catalog, stock, fefo = services
    product = _product(catalog)
    first = _lot(catalog, stock, product, "A", SQLITE_INT64_MAX)
    _lot(catalog, stock, product, "B", SQLITE_INT64_MAX)
    plan = fefo.suggest_consumption(product.id, SQLITE_INT64_MAX)
    assert plan.eligible_quantity == 2 * SQLITE_INT64_MAX
    assert _allocations(plan) == [(first.id, SQLITE_INT64_MAX)]
    assert plan.movement_items()[0].quantity_delta == -SQLITE_INT64_MAX
