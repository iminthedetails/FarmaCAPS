"""RN17 suggestions over migrated SQLite databases with synthetic data."""

import sqlite3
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
    ChangeProductBaseUnitRequest,
    CreateLotRequest,
    CreateProductRequest,
    UpdateProductOperationalParamsRequest,
)
from farmacaps.application.replenishment_service import (
    CancelReplenishmentRequest,
    CreateReplenishmentRequest,
    ForwardReplenishmentRequest,
    ReceiveLotInput,
    ReceiveReplenishmentItemsRequest,
    ReplenishmentLineInput,
    ReplenishmentService,
)
from farmacaps.application.replenishment_suggestion_service import (
    ReplenishmentSuggestionService,
    ReplenishmentSuggestionStatus,
)
from farmacaps.application.stock_query_service import StockQueryService
from farmacaps.application.stock_service import (
    SQLITE_INT64_MAX,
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
    path = tmp_path / "suggestions.sqlite3"
    config = Config(str(ROOT / "alembic.ini"))
    config.cmd_opts = Namespace(x=[f"db_path={path}"])
    command.upgrade(config, "head")
    engine = create_database_engine(path)
    stock = StockService(engine, today_provider=lambda: TODAY)
    try:
        yield (engine, CatalogService(engine), stock, ReplenishmentService(engine, stock),
               ReplenishmentSuggestionService(engine, today_provider=lambda: TODAY), path)
    finally:
        engine.dispose()


def _product(catalog, name="Synthetic", minimum=20, target=100, active=True):
    return catalog.create_product(CreateProductRequest(
        name, "test", "unit", True, False, min_stock=minimum, target_stock=target, active=active,
    ))


def _lot(catalog, product, code, days=30):
    return catalog.create_lot(CreateLotRequest(
        product.id, ExpiryStatus.CONFIRMED, lot_code=code,
        expiry_date=TODAY + timedelta(days=days),
    ))


def _stock(stock, lot, quantity):
    return stock.register_movement(MovementRequest(
        f"receipt-{lot.id}", MovementType.RECEIPT, 1,
        (MovementItemInput(lot.id, quantity, lot.product_id, lot.product_base_unit,
                           lot.product_identity_revision, lot.identity_revision),),
    ))


def _request(repl, product, quantity, key, forward=True):
    request = repl.create_request(CreateReplenishmentRequest(
        key, 1, (ReplenishmentLineInput(
            product.id, quantity, product.base_unit, product.identity_revision,
        ),),
    ))
    if forward:
        return repl.forward_request(ForwardReplenishmentRequest(request.id, 1))
    return request


def _receive(repl, request, lot, quantity, key="receive"):
    return repl.receive_items(ReceiveReplenishmentItemsRequest(
        request.lines[0].id, key, 1, (ReceiveLotInput(lot.id, quantity, lot.identity_revision),),
    ))


def test_empty_and_inactive(services):
    _, catalog, _, _, suggestions, _ = services
    assert suggestions.list_suggestions() == ()
    _product(catalog, active=False)
    assert suggestions.list_suggestions() == ()


@pytest.mark.parametrize(("eligible", "pending", "expected"), [
    (0, 0, 100), (20, 30, 50), (21, 0, 79), (90, 10, 0), (150, 0, 0), (0, 150, 0),
])
def test_formula_not_gated_by_minimum(services, eligible, pending, expected):
    _, catalog, stock, repl, suggestions, _ = services
    product = _product(catalog)
    if eligible:
        _stock(stock, _lot(catalog, product, "good"), eligible)
    if pending:
        _request(repl, product, pending, "forward")
    result, = suggestions.list_suggestions()
    assert result.product.eligible_quantity == eligible
    assert result.pending_quantity == pending
    assert result.suggested_quantity == expected
    assert result.status == (ReplenishmentSuggestionStatus.SUGGESTED if expected
                             else ReplenishmentSuggestionStatus.NO_NEED)
    assert result.as_of_date == TODAY


@pytest.mark.parametrize(("minimum", "target"), [(None, 100), (10, None), (None, None)])
def test_missing_thresholds_need_review(services, minimum, target):
    _, catalog, _, repl, suggestions, _ = services
    product = _product(catalog, minimum=minimum, target=target)
    _request(repl, product, 10, "forward")
    result, = suggestions.list_suggestions()
    assert result.status == ReplenishmentSuggestionStatus.REVIEW_THRESHOLDS
    assert result.pending_quantity == 10 and result.suggested_quantity is None


def test_zero_thresholds_not_missing(services):
    _, catalog, _, _, suggestions, _ = services
    _product(catalog, minimum=0, target=0)
    result, = suggestions.list_suggestions()
    assert result.status == ReplenishmentSuggestionStatus.NO_NEED
    assert result.suggested_quantity == 0


def test_expired_stock_excluded(services):
    _, catalog, stock, _, suggestions, _ = services
    product = _product(catalog)
    _stock(stock, _lot(catalog, product, "expired", -1), 100)
    _stock(stock, _lot(catalog, product, "good"), 15)
    result, = suggestions.list_suggestions()
    assert result.product.physical_quantity == 115
    assert result.product.eligible_quantity == 15 and result.suggested_quantity == 85


def test_multiple_requests_draft_cancelled_and_product_isolation(services):
    _, catalog, _, repl, suggestions, _ = services
    first = _product(catalog, "first")
    second = _product(catalog, "second")
    _request(repl, first, 90, "draft", forward=False)
    cancelled = _request(repl, first, 90, "cancelled")
    repl.cancel_request(CancelReplenishmentRequest(cancelled.id, 1, "synthetic"))
    _request(repl, first, 10, "a")
    _request(repl, first, 20, "b")
    _request(repl, second, 40, "c")
    a, b = suggestions.list_suggestions()
    assert (a.product.product_id, a.pending_quantity, a.suggested_quantity) == (first.id, 30, 70)
    assert (b.product.product_id, b.pending_quantity, b.suggested_quantity) == (second.id, 40, 60)


def test_partial_full_receipt_reversal_and_cancel(services):
    _, catalog, stock, repl, suggestions, _ = services
    product = _product(catalog)
    lot = _lot(catalog, product, "good")
    request = _request(repl, product, 50, "forward")
    _receive(repl, request, lot, 20, "first")
    first, = suggestions.list_suggestions()
    assert (first.product.eligible_quantity, first.pending_quantity, first.suggested_quantity) == (
        20, 30, 50,
    )
    _receive(repl, request, lot, 30, "second")
    full, = suggestions.list_suggestions()
    assert (full.product.eligible_quantity, full.pending_quantity, full.suggested_quantity) == (
        50, 0, 50,
    )
    movement = repl.get_request(request.id).lines[0].receipts[-1].movement_id
    stock.reverse_movement(ReversalRequest("undo", movement, 1, "synthetic"))
    assert suggestions.list_suggestions() == (first,)
    repl.cancel_request(CancelReplenishmentRequest(request.id, 1, "synthetic"))
    cancelled, = suggestions.list_suggestions()
    assert (cancelled.product.eligible_quantity, cancelled.pending_quantity,
            cancelled.suggested_quantity) == (20, 0, 80)


def test_expired_receipt_reduces_pending_but_not_eligible(services):
    _, catalog, _, repl, suggestions, _ = services
    product = _product(catalog)
    lot = _lot(catalog, product, "expired", -1)
    request = _request(repl, product, 50, "forward")
    _receive(repl, request, lot, 20)
    result, = suggestions.list_suggestions()
    assert (result.product.physical_quantity, result.product.eligible_quantity,
            result.pending_quantity, result.suggested_quantity) == (20, 0, 30, 70)


def test_stale_forwarded_request_requires_review_until_cancelled(services):
    _, catalog, _, repl, suggestions, _ = services
    product = _product(catalog)
    other = _product(catalog, "other")
    request = _request(repl, product, 50, "forward")
    catalog.change_product_base_unit(ChangeProductBaseUnitRequest(product.id, "new-unit"))
    stale, valid = suggestions.list_suggestions()
    assert stale.status == ReplenishmentSuggestionStatus.REVIEW_STALE_REQUEST
    assert stale.pending_quantity is None and stale.suggested_quantity is None
    assert valid.product.product_id == other.id and valid.suggested_quantity == 100
    repl.cancel_request(CancelReplenishmentRequest(request.id, 1, "synthetic"))
    assert suggestions.list_suggestions()[0].suggested_quantity == 100


def test_large_pending_exact_arithmetic(services):
    _, catalog, _, repl, suggestions, _ = services
    product = _product(catalog, target=SQLITE_INT64_MAX)
    _request(repl, product, SQLITE_INT64_MAX, "a")
    _request(repl, product, SQLITE_INT64_MAX, "b")
    result, = suggestions.list_suggestions()
    assert result.pending_quantity == 2 * SQLITE_INT64_MAX
    assert result.suggested_quantity == 0


def test_read_only_immutable_and_one_date(services):
    engine, catalog, _, _, _, _ = services
    _product(catalog, "a")
    _product(catalog, "b")
    dates = iter((TODAY, TODAY + timedelta(days=1)))
    suggestions = ReplenishmentSuggestionService(engine, today_provider=lambda: next(dates))
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.strip().split()[0].upper())

    event.listen(engine, "before_cursor_execute", capture)
    try:
        results = suggestions.list_suggestions()
        assert all(r.as_of_date == TODAY for r in results)
        assert all(r.as_of_date == TODAY + timedelta(days=1) for r in suggestions.list_suggestions())
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert statements and set(statements) <= {"BEGIN", "SELECT"}
    assert statements.count("BEGIN") == 2
    with pytest.raises(FrozenInstanceError):
        results[0].suggested_quantity = 1


def test_stock_and_pending_share_snapshot_during_receipt(services, monkeypatch):
    _, catalog, _, repl, suggestions, path = services
    # Allow a writer to commit while the reader is holding its snapshot.
    connection = sqlite3.connect(path)
    try:
        assert connection.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    finally:
        connection.close()
    product = _product(catalog)
    lot = _lot(catalog, product, "good")
    request = _request(repl, product, 50, "forward")
    writer_engine = create_database_engine(path)
    writer = ReplenishmentService(writer_engine, StockService(writer_engine))
    original = StockQueryService._list_product_stock_in_session
    injected = False

    def read_then_receive(self, session):
        nonlocal injected
        result = original(self, session)
        if not injected:
            injected = True
            _receive(writer, request, lot, 20)
        return result

    monkeypatch.setattr(StockQueryService, "_list_product_stock_in_session", read_then_receive)
    try:
        old, = suggestions.list_suggestions()
        new, = suggestions.list_suggestions()
    finally:
        writer_engine.dispose()
    assert injected
    assert (old.product.eligible_quantity, old.pending_quantity) == (0, 50)
    assert (new.product.eligible_quantity, new.pending_quantity) == (20, 30)


def test_config_changes_recomputed(services):
    _, catalog, _, _, suggestions, _ = services
    product = _product(catalog)
    assert suggestions.list_suggestions()[0].suggested_quantity == 100
    catalog.update_product_operational_params(UpdateProductOperationalParamsRequest(
        product.id, target_stock=50,
    ))
    assert suggestions.list_suggestions()[0].suggested_quantity == 50
