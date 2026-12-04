"""Read-only stock queries against the actual Alembic head, with history guards."""

import sqlite3
from argparse import Namespace
from contextlib import closing
from dataclasses import FrozenInstanceError
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, event

from farmacaps.application.catalog_service import (
    CatalogService,
    CreateLotRequest,
    CreateProductRequest,
    UpdateProductOperationalParamsRequest,
)
from farmacaps.application.stock_query_service import (
    InvalidStockQueryError,
    StockQueryIntegrityError,
    StockQueryNotFoundError,
    StockQueryService,
)
from farmacaps.application.stock_service import (
    SQLITE_INT64_MAX,
    ConsumptionBlocker,
    IneligibleLotError,
    MovementItemInput,
    MovementRequest,
    ReversalRequest,
    StockService,
)
from farmacaps.infrastructure.database import create_database_engine
from farmacaps.infrastructure.models import ExpiryStatus, MovementType

TODAY = date(2026, 12, 4)
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def engine(tmp_path: Path):
    path = tmp_path / "query.sqlite3"
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.cmd_opts = Namespace(x=[f"db_path={path}"])
    command.upgrade(cfg, "head")
    db = create_database_engine(path)
    try:
        yield db
    finally:
        db.dispose()


def _product(catalog, name="Synthetic", required=True, **kwargs):
    return catalog.create_product(
        CreateProductRequest(name, "test", "unit", required, False, **kwargs)
    )


def _lot(catalog, product, status=ExpiryStatus.CONFIRMED, expiry=TODAY, code="A", **kwargs):
    return catalog.create_lot(
        CreateLotRequest(product.id, status, lot_code=code, expiry_date=expiry, **kwargs)
    )


def _move(stock, lot, quantity, key, movement_type=MovementType.RECEIPT):
    return stock.register_movement(MovementRequest(
        key, movement_type, 1,
        (MovementItemInput(lot.id, quantity, lot.product_id, lot.product_base_unit,
                           lot.product_identity_revision, lot.identity_revision),),
    ))


def _services(engine):
    return (CatalogService(engine), StockService(engine, today_provider=lambda: TODAY),
            StockQueryService(engine, today_provider=lambda: TODAY))


def test_empty_and_zero_stock_products_and_lots_are_visible(engine):
    catalog, _, query = _services(engine)
    assert query.list_product_stock() == ()
    empty = _product(catalog, "No lots", min_stock=None, target_stock=None)
    product = _product(catalog, "Zero lots", min_stock=0, target_stock=0)
    lot = _lot(catalog, product)
    a, b = query.list_product_stock()
    assert a.product_id == empty.id and a.lots == () and a.physical_quantity == 0
    assert a.min_stock is None and a.target_stock is None
    assert b.product_id == product.id and b.min_stock == 0 and b.target_stock == 0
    assert b.lots[0].lot_id == lot.id
    assert b.physical_quantity == b.eligible_quantity == b.blocked_quantity == 0
    assert b.lots[0].blockers == ()
    assert b.lots[0] == query.get_lot_stock(lot.id)
    assert b == query.get_product_stock(product.id)
    with pytest.raises(FrozenInstanceError):
        b.active = False


@pytest.mark.parametrize(
    ("required", "active", "status", "expiry", "code", "expected"),
    [
        (True, True, ExpiryStatus.CONFIRMED, TODAY, "A", ()),
        (True, True, ExpiryStatus.CONFIRMED, TODAY + timedelta(days=1), "A", ()),
        (True, True, ExpiryStatus.CONFIRMED, TODAY - timedelta(days=1), "A",
         (ConsumptionBlocker.EXPIRED,)),
        (True, True, ExpiryStatus.UNKNOWN, None, "A",
         (ConsumptionBlocker.UNKNOWN_EXPIRY, ConsumptionBlocker.REQUIRED_EXPIRY_UNCONFIRMED)),
        (False, True, ExpiryStatus.UNKNOWN, None, "A", (ConsumptionBlocker.UNKNOWN_EXPIRY,)),
        (False, True, ExpiryStatus.NOT_APPLICABLE, None, "A", ()),
        (True, True, ExpiryStatus.CONFIRMED, TODAY, None, (ConsumptionBlocker.MISSING_LOT_CODE,)),
        (True, False, ExpiryStatus.CONFIRMED, TODAY, "A", (ConsumptionBlocker.INACTIVE_PRODUCT,)),
    ],
)
def test_eligibility_matches_stock_service(engine, required, active, status, expiry, code, expected):
    catalog, stock, query = _services(engine)
    # Receive while active; test inactivation separately from receipt policy.
    product = _product(catalog, required=required)
    lot = _lot(catalog, product, status, expiry, code)
    _move(stock, lot, 10, "entry")
    if not active:
        catalog.update_product_operational_params(
            UpdateProductOperationalParamsRequest(product.id, active=False)
        )
    result = query.get_lot_stock(lot.id)
    assert result.physical_quantity == 10
    assert result.blockers == expected
    assert result.eligible_quantity == (0 if expected else 10)
    assert result.blocked_quantity == (10 if expected else 0)
    if expected:
        with pytest.raises(IneligibleLotError):
            _move(stock, lot, -1, "consume", MovementType.INTERNAL_CONSUMPTION)
        assert stock.get_lot_balance(lot.id) == 10
    else:
        _move(stock, lot, -1, "consume", MovementType.INTERNAL_CONSUMPTION)
        assert query.get_lot_stock(lot.id).physical_quantity == 9


def test_totals_include_reversals_and_do_not_mix_products(engine):
    catalog, stock, query = _services(engine)
    product = _product(catalog)
    other = _product(catalog, "Other")
    good = _lot(catalog, product)
    bad = _lot(catalog, product, expiry=TODAY - timedelta(days=1), code="B")
    unrelated = _lot(catalog, other)
    _move(stock, good, 10, "good")
    _move(stock, bad, 7, "bad")
    _move(stock, unrelated, 100, "other")
    outgoing = _move(stock, good, -3, "consume", MovementType.INTERNAL_CONSUMPTION)
    stock.reverse_movement(ReversalRequest("reverse", outgoing, 1, "test"))
    snapshot = query.get_product_stock(product.id)
    assert (snapshot.physical_quantity, snapshot.eligible_quantity, snapshot.blocked_quantity) == (
        17, 10, 7
    )
    assert query.get_product_stock(other.id).physical_quantity == 100
    assert snapshot == query.list_product_stock()[0]


def test_aggregation_uses_exact_python_integers(engine):
    catalog, stock, query = _services(engine)
    product = _product(catalog)
    first = _lot(catalog, product)
    second = _lot(catalog, product, code="B")
    _move(stock, first, SQLITE_INT64_MAX, "first")
    _move(stock, first, -SQLITE_INT64_MAX, "out", MovementType.INTERNAL_CONSUMPTION)
    _move(stock, first, SQLITE_INT64_MAX, "again")
    _move(stock, second, SQLITE_INT64_MAX, "second")
    snapshot = query.get_product_stock(product.id)
    assert snapshot.physical_quantity == 2 * SQLITE_INT64_MAX
    assert snapshot.eligible_quantity == 2 * SQLITE_INT64_MAX
    assert query.get_lot_stock(first.id).physical_quantity == SQLITE_INT64_MAX


@pytest.mark.parametrize("value", [True, False, 0, -1, 1.0, 2**63, "1"])
def test_invalid_ids(engine, value):
    query = StockQueryService(engine)
    with pytest.raises(InvalidStockQueryError):
        query.get_lot_stock(value)
    with pytest.raises(InvalidStockQueryError):
        query.get_product_stock(value)


def test_missing_entities_and_invalid_date(engine):
    query = StockQueryService(engine)
    with pytest.raises(StockQueryNotFoundError):
        query.get_lot_stock(123)
    with pytest.raises(StockQueryNotFoundError):
        query.get_product_stock(123)
    with pytest.raises(InvalidStockQueryError):
        StockQueryService(engine, today_provider=lambda: datetime.now(UTC)).list_product_stock()


def test_one_date_per_query_utc_received_at_and_revisions(engine):
    catalog, stock, _ = _services(engine)
    product = _product(catalog)
    received = datetime(2026, 12, 3, 12, tzinfo=timezone(timedelta(hours=-3)))
    first = _lot(catalog, product, received_at=received)
    second = _lot(catalog, product, code="B")
    _move(stock, first, 1, "one")
    _move(stock, second, 1, "two")
    dates = iter([TODAY, TODAY + timedelta(days=1)])
    query = StockQueryService(engine, today_provider=lambda: next(dates))
    snapshot = query.get_product_stock(product.id)
    assert snapshot.as_of_date == TODAY
    assert all(lot.as_of_date == TODAY for lot in snapshot.lots)
    assert snapshot.eligible_quantity == 2
    assert snapshot.lots[0].received_at == received.astimezone(UTC)
    assert snapshot.lots[1].received_at is None
    assert snapshot.identity_revision == product.identity_revision
    assert snapshot.lots[0].lot_identity_revision == first.identity_revision
    assert snapshot.lots[0].product_identity_revision == first.product_identity_revision
    assert query.get_product_stock(product.id).eligible_quantity == 0


def test_queries_do_not_write(engine):
    catalog, stock, query = _services(engine)
    product = _product(catalog)
    lot = _lot(catalog, product)
    _move(stock, lot, 5, "entry")
    statements = []

    @event.listens_for(engine, "before_cursor_execute")
    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.strip().split()[0].upper())

    try:
        query.list_product_stock()
        query.get_product_stock(product.id)
        query.get_lot_stock(lot.id)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert statements and set(statements) <= {"BEGIN", "SELECT"}


def test_read_snapshot_consistent_during_concurrent_commit(engine: Engine):
    catalog, stock, query = _services(engine)
    product = _product(catalog)
    lot = _lot(catalog, product)
    _move(stock, lot, 5, "initial")
    # WAL is used only here to permit a writer to commit while a reader is active.
    # The application default remains unchanged.
    engine.dispose()
    path = Path(str(engine.url.database))
    with closing(sqlite3.connect(path)) as raw:
        assert raw.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    writer_engine = create_database_engine(path)
    writer = StockService(writer_engine, today_provider=lambda: TODAY)
    fired = False

    @event.listens_for(engine, "after_cursor_execute")
    def concurrent_write(conn, cursor, statement, parameters, context, executemany):
        nonlocal fired
        if not fired and statement.lstrip().upper().startswith("SELECT"):
            fired = True
            _move(writer, lot, 3, "concurrent")

    try:
        assert query.get_product_stock(product.id).physical_quantity == 5
        assert fired
        assert query.get_product_stock(product.id).physical_quantity == 8
    finally:
        event.remove(engine, "after_cursor_execute", concurrent_write)
        writer_engine.dispose()


def test_corrupt_negative_balance_is_not_presented_as_zero(engine):
    catalog, _, query = _services(engine)
    product = _product(catalog)
    lot = _lot(catalog, product)
    # Direct SQL simulates a fabricated historical entry, not a legitimate operation.
    with engine.begin() as conn:
        result = conn.exec_driver_sql(
            "INSERT INTO stock_movements (operation_key, movement_type, actor_id, created_at) "
            "VALUES ('corrupt', 'INTERNAL_CONSUMPTION', 1, '2026-12-04 00:00:00')"
        )
        conn.exec_driver_sql(
            "INSERT INTO stock_movement_items (movement_id, lot_id, quantity_delta) "
            "VALUES (?, ?, -1)", (result.lastrowid, lot.id)
        )
    with pytest.raises(StockQueryIntegrityError):
        query.get_lot_stock(lot.id)
    with pytest.raises(StockQueryIntegrityError):
        query.get_product_stock(product.id)


def test_default_date_uses_unit_timezone(engine, monkeypatch):
    from farmacaps.application import stock_query_service

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 4, 1, 30, tzinfo=UTC)

    catalog, stock, _ = _services(engine)
    product = _product(catalog)
    lot = _lot(catalog, product, expiry=date(2026, 12, 3))
    _move(stock, lot, 1, "entry")
    monkeypatch.setattr(stock_query_service, "datetime", FrozenDateTime)
    snapshot = StockQueryService(engine).get_lot_stock(lot.id)
    assert snapshot.as_of_date == date(2026, 12, 3)
    assert snapshot.eligible_quantity == 1


def test_inactive_product_with_multiple_blockers(engine):
    catalog, stock, query = _services(engine)
    product = _product(catalog)
    lot = _lot(catalog, product, ExpiryStatus.UNKNOWN, None, None)
    _move(stock, lot, 2, "entry")
    catalog.update_product_operational_params(
        UpdateProductOperationalParamsRequest(product.id, active=False)
    )
    snapshot = query.list_product_stock()[0]
    assert not snapshot.active
    assert snapshot.physical_quantity == snapshot.blocked_quantity == 2
    assert snapshot.eligible_quantity == 0
    assert snapshot.lots[0].blockers == (
        ConsumptionBlocker.INACTIVE_PRODUCT,
        ConsumptionBlocker.MISSING_LOT_CODE,
        ConsumptionBlocker.UNKNOWN_EXPIRY,
        ConsumptionBlocker.REQUIRED_EXPIRY_UNCONFIRMED,
    )
