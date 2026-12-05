"""FC-020 and FC-021 against the migrated SQLite database."""

from argparse import Namespace
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from farmacaps.application.catalog_service import (
    CatalogService,
    CreateLotRequest,
    CreateProductRequest,
)
from farmacaps.application.stock_service import (
    IneligibleLotError,
    MovementItemInput,
    MovementRequest,
    ReversalRequest,
    StockClockError,
    StockService,
)
from farmacaps.infrastructure.database import create_database_engine
from farmacaps.infrastructure.models import AuditEvent, ExpiryStatus, MovementType, StockMovement

ROOT = Path(__file__).resolve().parents[2]
BEFORE = datetime(2026, 12, 6, 2, 59, 59, tzinfo=UTC)
AFTER = BEFORE + timedelta(seconds=1)


@pytest.fixture
def ledger(tmp_path):
    path = tmp_path / "temporal.sqlite3"
    config = Config(str(ROOT / "alembic.ini"))
    config.cmd_opts = Namespace(x=[f"db_path={path}"])
    command.upgrade(config, "head")
    engine = create_database_engine(path)
    catalog = CatalogService(engine)
    product = catalog.create_product(CreateProductRequest("Synthetic", "test", "unit", True, False))
    lot = catalog.create_lot(CreateLotRequest(
        product.id, ExpiryStatus.CONFIRMED, lot_code="test", expiry_date=date(2026, 12, 5),
    ))
    try:
        yield engine, path, lot
    finally:
        engine.dispose()


def _request(lot, key, kind, quantity):
    return MovementRequest(key, kind, 1, (MovementItemInput(
        lot.id, quantity, lot.product_id, lot.product_base_unit,
        lot.product_identity_revision, lot.identity_revision,
    ),), reason="synthetic")


def _seed(engine, lot):
    return StockService(engine, utc_now_provider=lambda: BEFORE).register_movement(
        _request(lot, "seed", MovementType.RECEIPT, 10)
    )


def _counts(engine):
    with Session(engine) as session:
        return (session.scalar(select(func.count(StockMovement.id))),
                session.scalar(select(func.count(AuditEvent.id))))


def test_single_clock_read_across_midnight(ledger):
    engine, _, lot = ledger
    _seed(engine, lot)
    times = iter((BEFORE, AFTER))
    stock = StockService(engine, utc_now_provider=lambda: next(times))
    movement_id = stock.register_movement(
        _request(lot, "consume", MovementType.INTERNAL_CONSUMPTION, -1)
    )
    assert next(times) == AFTER
    with Session(engine) as session:
        movement = session.get(StockMovement, movement_id)
        audit = session.scalar(select(AuditEvent).where(AuditEvent.movement_id == movement_id))
        assert movement.created_at.replace(tzinfo=UTC) == BEFORE
        assert audit.occurred_at == movement.created_at
    assert stock.get_lot_balance(lot.id) == 9


def test_after_midnight_rejects_consumption(ledger):
    engine, _, lot = ledger
    _seed(engine, lot)
    stock = StockService(engine, utc_now_provider=lambda: AFTER)
    with pytest.raises(IneligibleLotError):
        stock.register_movement(_request(lot, "consume", MovementType.INTERNAL_CONSUMPTION, -1))
    assert _counts(engine) == (1, 1)


def test_disposal_uses_same_instant(ledger):
    engine, _, lot = ledger
    _seed(engine, lot)
    times = iter((AFTER, BEFORE))
    stock = StockService(engine, utc_now_provider=lambda: next(times))
    mid = stock.register_movement(_request(lot, "discard", MovementType.EXPIRY_DISPOSAL, -10))
    assert next(times) == BEFORE
    with Session(engine) as session:
        assert session.get(StockMovement, mid).created_at.replace(tzinfo=UTC) == AFTER


def test_clock_regression_detected_across_engine_restart(ledger):
    engine, path, lot = ledger
    _seed(engine, lot)
    independent = create_database_engine(path)
    try:
        stock = StockService(
            independent, utc_now_provider=lambda: BEFORE - timedelta(microseconds=1)
        )
        with pytest.raises(StockClockError):
            stock.register_movement(_request(lot, "late", MovementType.RECEIPT, 1))
        assert stock.get_lot_balance(lot.id) == 10
        assert _counts(independent) == (1, 1)
    finally:
        independent.dispose()


def test_reversal_cannot_precede_original(ledger):
    engine, _, lot = ledger
    original = _seed(engine, lot)
    stock = StockService(engine, utc_now_provider=lambda: BEFORE - timedelta(days=1))
    with pytest.raises(StockClockError, match="Estorno"):
        stock.reverse_movement(ReversalRequest("undo", original, 1, "synthetic"))
    assert _counts(engine) == (1, 1)
    assert stock.get_lot_balance(lot.id) == 10


def test_reversal_cannot_precede_newer_ledger_event(ledger):
    engine, _, lot = ledger
    original = _seed(engine, lot)
    StockService(engine, utc_now_provider=lambda: AFTER).register_movement(
        _request(lot, "later", MovementType.RECEIPT, 5)
    )
    stock = StockService(engine, utc_now_provider=lambda: BEFORE)
    with pytest.raises(StockClockError):
        stock.reverse_movement(ReversalRequest("undo", original, 1, "synthetic"))
    assert _counts(engine) == (2, 2)
    assert stock.get_lot_balance(lot.id) == 15


def test_retry_does_not_read_clock_or_create_events(ledger):
    engine, _, lot = ledger
    original = _seed(engine, lot)
    reversal = StockService(engine, utc_now_provider=lambda: AFTER).reverse_movement(
        ReversalRequest("undo", original, 1, "synthetic")
    )

    def unavailable():
        raise AssertionError("Clock read on replay")

    stock = StockService(engine, utc_now_provider=unavailable)
    assert stock.register_movement(_request(lot, "seed", MovementType.RECEIPT, 10)) == original
    assert stock.reverse_movement(ReversalRequest("undo", original, 1, "synthetic")) == reversal
    assert _counts(engine) == (2, 2)


def test_equal_instant_and_offset_normalization_allowed(ledger):
    engine, _, lot = ledger
    original = _seed(engine, lot)
    offset_time = BEFORE.astimezone(timezone(timedelta(hours=-3)))
    stock = StockService(engine, utc_now_provider=lambda: offset_time)
    stock.reverse_movement(ReversalRequest("undo", original, 1, "synthetic"))
    assert _counts(engine) == (2, 2)
    assert stock.get_lot_balance(lot.id) == 0


def test_naive_clock_rejected_atomically(ledger):
    engine, _, lot = ledger
    stock = StockService(engine, utc_now_provider=lambda: BEFORE.replace(tzinfo=None))
    with pytest.raises(StockClockError):
        stock.register_movement(_request(lot, "seed", MovementType.RECEIPT, 10))
    assert _counts(engine) == (0, 0)
