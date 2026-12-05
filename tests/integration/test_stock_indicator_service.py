"""RN19 reporting on migrated SQLite, using only synthetic movements."""

import sqlite3
from argparse import Namespace
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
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
from farmacaps.application.stock_indicator_service import (
    IndicatorLimitation,
    InvalidIndicatorPeriodError,
    StockIndicatorService,
)
from farmacaps.application.stock_service import (
    SQLITE_INT64_MAX,
    MovementItemInput,
    MovementRequest,
    ReversalRequest,
    StockService,
)
from farmacaps.infrastructure.database import create_database_engine
from farmacaps.infrastructure.models import ExpiryStatus, MovementType

ROOT = Path(__file__).resolve().parents[2]
START = date(2026, 11, 1)
END = date(2026, 11, 10)
NOW = datetime(2026, 11, 15, 12, tzinfo=UTC)


@pytest.fixture
def services(tmp_path):
    path = tmp_path / "indicators.sqlite3"
    config = Config(str(ROOT / "alembic.ini"))
    config.cmd_opts = Namespace(x=[f"db_path={path}"])
    command.upgrade(config, "head")
    engine = create_database_engine(path)
    try:
        yield (
            engine, CatalogService(engine),
            StockIndicatorService(engine, utc_now_provider=lambda: NOW),
        )
    finally:
        engine.dispose()


def _lot(catalog, name="Synthetic", product=None):
    if product is None:
        product = catalog.create_product(CreateProductRequest(name, "test", "unit", True, False))
    lot = catalog.create_lot(CreateLotRequest(
        product.id, ExpiryStatus.CONFIRMED, lot_code=f"lot-{name}",
        expiry_date=date(2027, 12, 31),
    ))
    return product, lot


def _when(day):
    return datetime.combine(day, datetime.min.time(), tzinfo=UTC) + timedelta(hours=12)


def _movement(engine, lot, day, kind, quantity, key, *, timestamp=None):
    instant = timestamp if timestamp is not None else _when(day)
    return StockService(engine, utc_now_provider=lambda: instant).register_movement(MovementRequest(
        key, kind, 1,
        (MovementItemInput(lot.id, quantity, lot.product_id, lot.product_base_unit,
                           lot.product_identity_revision, lot.identity_revision),),
        reason="synthetic",
    ))


def _receipt(engine, lot, day=START, quantity=100, key="receipt"):
    return _movement(engine, lot, day, MovementType.RECEIPT, quantity, key)


def _reverse(engine, movement, day, key="undo"):
    return StockService(engine, utc_now_provider=lambda: _when(day)).reverse_movement(
        ReversalRequest(key, movement, 1, "synthetic")
    )


def test_empty_catalog(services):
    _, _, indicators = services
    report = indicators.get_report(START, END)
    assert report.products == ()
    assert report.period_days == 10 and report.as_of_utc == NOW


def test_no_recorded_history_is_not_zero_demand(services):
    _, catalog, indicators = services
    _lot(catalog)
    row, = indicators.get_report(START, END).products
    assert row.consumption == row.total_losses == 0
    assert row.mean_recorded_consumption_per_day is None
    assert row.recorded_history_days == row.zero_physical_balance_days == 0
    assert IndicatorLimitation.PARTIAL_RECORDED_HISTORY in row.limitations
    assert IndicatorLimitation.NO_RECORDED_CONSUMPTION in row.limitations


@pytest.mark.parametrize(("start", "end"), [
    (END, START), (START, NOW.date()), (START, NOW.date() + timedelta(days=1)),
    (datetime(2026, 11, 1, tzinfo=UTC), END), ("2026-11-01", END),
])
def test_invalid_period(services, start, end):
    _, _, indicators = services
    with pytest.raises(InvalidIndicatorPeriodError):
        indicators.get_report(start, end)


def test_naive_clock_rejected(services):
    engine, _, _ = services
    service = StockIndicatorService(engine, utc_now_provider=lambda: NOW.replace(tzinfo=None))
    with pytest.raises(InvalidIndicatorPeriodError):
        service.get_report(START, END)


def test_today_uses_unit_civil_date(services):
    engine, _, _ = services
    service = StockIndicatorService(
        engine, utc_now_provider=lambda: datetime(2026, 11, 11, 2, 59, tzinfo=UTC),
    )
    with pytest.raises(InvalidIndicatorPeriodError):
        service.get_report(START, END)


def test_separate_outflows_and_exact_average(services):
    engine, catalog, indicators = services
    product, lot = _lot(catalog)
    expired = catalog.create_lot(CreateLotRequest(
        product.id, ExpiryStatus.CONFIRMED, lot_code="expired", expiry_date=START,
    ))
    _receipt(engine, lot)
    _receipt(engine, expired, quantity=5, key="expired-receipt")
    for kind, amount in [
        (MovementType.INTERNAL_CONSUMPTION, 9), (MovementType.CONSOLIDATED_DISPENSING, 4),
        (MovementType.LOSS, 2), (MovementType.DAMAGE, 3), (MovementType.EXPIRY_DISPOSAL, 5),
        (MovementType.TRANSFER_OUT, 6), (MovementType.RETURN_OUT, 7),
        (MovementType.ADJUSTMENT_OUT, 8),
    ]:
        selected = expired if kind == MovementType.EXPIRY_DISPOSAL else lot
        _movement(engine, selected, END, kind, -amount, kind.value)
    row, = indicators.get_report(START, END).products
    assert (row.internal_consumption, row.consolidated_dispensing, row.consumption) == (9, 4, 13)
    assert (row.loss, row.damage, row.expiry_disposal, row.total_losses) == (2, 3, 5, 10)
    assert (row.transfer_out, row.return_out, row.adjustment_out) == (6, 7, 8)
    assert row.mean_recorded_consumption_per_day == Fraction(13, 10)
    assert row.recorded_history_days == 10 and row.zero_physical_balance_days == 0
    assert set(row.limitations) == {
        IndicatorLimitation.COVERAGE_UNVERIFIED,
        IndicatorLimitation.ELIGIBILITY_HISTORY_UNAVAILABLE,
    }


def test_local_midnight_and_inclusive_days(services):
    engine, catalog, indicators = services
    _, lot = _lot(catalog)
    _receipt(engine, lot, START - timedelta(days=1))
    for stamp, key in [
        (datetime(2026, 11, 1, 2, 59, 59, 999999, tzinfo=UTC), "before"),
        (datetime(2026, 11, 1, 3, tzinfo=UTC), "start"),
        (datetime(2026, 11, 11, 2, 59, 59, 999999, tzinfo=UTC), "end"),
        (datetime(2026, 11, 11, 3, tzinfo=UTC), "after"),
    ]:
        _movement(engine, lot, START, MovementType.INTERNAL_CONSUMPTION, -1, key, timestamp=stamp)
    row, = indicators.get_report(START, END).products
    assert row.consumption == 2
    assert row.mean_recorded_consumption_per_day == Fraction(1, 5)


@pytest.mark.parametrize("kind", [MovementType.INTERNAL_CONSUMPTION, MovementType.LOSS])
def test_later_reversal_changes_original_period_not_reversal_period(services, kind):
    engine, catalog, indicators = services
    _, lot = _lot(catalog)
    _receipt(engine, lot)
    movement = _movement(engine, lot, END, kind, -100, "out")
    _reverse(engine, movement, date(2026, 11, 12))
    row, = indicators.get_report(START, END).products
    assert row.consumption == row.total_losses == 0
    # The physical history is not retrospectively rewritten.
    assert row.zero_physical_balance_days == 1
    later, = indicators.get_report(date(2026, 11, 11), date(2026, 11, 14)).products
    assert later.consumption == later.total_losses == 0
    assert later.zero_physical_balance_days == 1


def test_reversal_after_as_of_not_counted_yet(services):
    engine, catalog, indicators = services
    _, lot = _lot(catalog)
    _receipt(engine, lot)
    movement = _movement(engine, lot, END, MovementType.INTERNAL_CONSUMPTION, -3, "out")
    _reverse(engine, movement, date(2026, 11, 16))
    row, = indicators.get_report(START, END).products
    assert row.consumption == 3


def test_partial_history_and_zero_days(services):
    engine, catalog, indicators = services
    _, lot = _lot(catalog)
    _receipt(engine, lot, date(2026, 11, 4), 5)
    _movement(engine, lot, date(2026, 11, 5), MovementType.INTERNAL_CONSUMPTION, -5, "out")
    _receipt(engine, lot, date(2026, 11, 8), 7, "next")
    row, = indicators.get_report(START, END).products
    assert row.recorded_history_days == 7 and row.zero_physical_balance_days == 3
    assert row.consumption == 5 and row.mean_recorded_consumption_per_day is None
    assert IndicatorLimitation.PARTIAL_RECORDED_HISTORY in row.limitations
    assert IndicatorLimitation.ZERO_PHYSICAL_BALANCE_DAYS in row.limitations


def test_opening_zero_balance_counts_period_without_events(services):
    engine, catalog, indicators = services
    _, lot = _lot(catalog)
    earlier = START - timedelta(days=1)
    _receipt(engine, lot, earlier, 1)
    _movement(engine, lot, earlier, MovementType.INTERNAL_CONSUMPTION, -1, "out")
    row, = indicators.get_report(START, END).products
    assert row.recorded_history_days == row.zero_physical_balance_days == 10
    assert row.mean_recorded_consumption_per_day == 0


def test_products_isolated_and_integer_totals_exceed_sqlite_limit(services):
    engine, catalog, indicators = services
    product, first = _lot(catalog, "first")
    _, second = _lot(catalog, "second", product=product)
    _, other = _lot(catalog, "other")
    for i, lot in enumerate((first, second)):
        _receipt(engine, lot, START, SQLITE_INT64_MAX, f"receipt-{i}")
    _receipt(engine, other, START, 4, "other-receipt")
    for i, lot in enumerate((first, second)):
        _movement(engine, lot, END, MovementType.INTERNAL_CONSUMPTION,
                  -SQLITE_INT64_MAX, f"out-{i}")
    a, b = indicators.get_report(START, END).products
    assert a.consumption == 2 * SQLITE_INT64_MAX
    assert a.mean_recorded_consumption_per_day == Fraction(2 * SQLITE_INT64_MAX, 10)
    assert b.consumption == 0 and b.zero_physical_balance_days == 0


def test_report_only_reads(services):
    engine, catalog, indicators = services
    _, lot = _lot(catalog)
    _receipt(engine, lot)
    statements = []

    def observe(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.strip().split()[0].upper())

    event.listen(engine, "before_cursor_execute", observe)
    try:
        assert indicators.get_report(START, END) == indicators.get_report(START, END)
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert "SELECT" in statements
    assert set(statements) <= {"BEGIN", "SELECT"}


def test_read_snapshot_during_concurrent_reversal(services):
    engine, catalog, indicators = services
    _, lot = _lot(catalog)
    _receipt(engine, lot)
    movement = _movement(engine, lot, END, MovementType.INTERNAL_CONSUMPTION, -10, "out")
    path = engine.url.database
    connection = sqlite3.connect(path)
    try:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    finally:
        connection.close()
    writer = create_database_engine(Path(path))
    injected = False

    def commit_after_catalog_read(conn, cursor, statement, parameters, context, executemany):
        nonlocal injected
        if not injected and "FROM products" in statement:
            injected = True
            _reverse(writer, movement, date(2026, 11, 12))

    event.listen(engine, "after_cursor_execute", commit_after_catalog_read)
    try:
        before, = indicators.get_report(START, END).products
        after, = indicators.get_report(START, END).products
    finally:
        event.remove(engine, "after_cursor_execute", commit_after_catalog_read)
        writer.dispose()
    assert injected
    assert before.consumption == 10 and after.consumption == 0


def test_same_period_reversal_and_inactive_product(services):
    engine, catalog, indicators = services
    product, lot = _lot(catalog)
    _receipt(engine, lot)
    movement = _movement(engine, lot, START, MovementType.LOSS, -10, "loss")
    _reverse(engine, movement, END)
    catalog.update_product_operational_params(UpdateProductOperationalParamsRequest(
        product.id, active=False,
    ))
    row, = indicators.get_report(START, END).products
    assert not row.active and row.total_losses == 0 and row.consumption == 0
