"""Integration checks against the real migrated schema, not create_all."""
from argparse import Namespace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, event
from sqlalchemy.exc import IntegrityError

from farmacaps.application.catalog_service import (
    CatalogService,
    ChangeProductBaseUnitRequest,
    CreateLotRequest,
    CreateProductRequest,
    ReassignLotProductRequest,
    UpdateProductOperationalParamsRequest,
)
from farmacaps.application.inventory_service import (
    ApproveInventoryRequest,
    InventoryService,
    OpenInventoryRequest,
    RecordCountRequest,
)
from farmacaps.application.replenishment_service import (
    CreateReplenishmentRequest,
    ForwardReplenishmentRequest,
    ReceiveLotInput,
    ReceiveReplenishmentItemsRequest,
    ReplenishmentLineInput,
    ReplenishmentService,
)
from farmacaps.application.stock_service import (
    MovementItemInput,
    MovementRequest,
    ReversalRequest,
    StockService,
)
from farmacaps.infrastructure.database import create_database_engine
from farmacaps.infrastructure.models import ExpiryStatus, MovementType

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 3, 21, tzinfo=UTC)
INITIAL = "0001_initial_schema"
HEAD = "0005_account_administration"


def _config(path: Path) -> Config:
    config = Config(str(ROOT / "alembic.ini"))
    config.cmd_opts = Namespace(x=[f"db_path={path}"])
    return config


def _seed(engine: Engine):
    catalog = CatalogService(engine)
    product = catalog.create_product(CreateProductRequest("Synthetic", "test", "unit", False, False))
    other = catalog.create_product(CreateProductRequest("Other", "test", "unit", False, False))
    lot = catalog.create_lot(CreateLotRequest(product.id, ExpiryStatus.NOT_APPLICABLE))
    lot2 = catalog.create_lot(CreateLotRequest(product.id, ExpiryStatus.NOT_APPLICABLE))
    return catalog, product, other, lot, lot2


def _stock(engine: Engine) -> StockService:
    return StockService(engine, today_provider=lambda: date(2026, 12, 3), utc_now_provider=lambda: NOW)


def _entry(stock, lot, key="entry", quantity=10):
    return stock.register_movement(MovementRequest(
        operation_key=key, movement_type=MovementType.RECEIPT, actor_id=1,
        items=(MovementItemInput(lot.id, quantity, lot.product_id, lot.product_base_unit,
                                 lot.product_identity_revision, lot.identity_revision),),
    ))


@pytest.fixture
def engine(tmp_path):
    path = tmp_path / "head.sqlite3"
    command.upgrade(_config(path), "head")
    db = create_database_engine(path)
    try:
        yield db
    finally:
        db.dispose()


def _reject(engine, statement, params=(), match="trg_"):
    with pytest.raises(IntegrityError, match=match), engine.begin() as conn:
        conn.exec_driver_sql(statement, params)


def test_upgrade_existing_initial_database_and_head_check(tmp_path):
    path = tmp_path / "existing.sqlite3"
    config = _config(path)
    command.upgrade(config, INITIAL)
    engine = create_database_engine(path)
    try:
        _, _, _, lot, _ = _seed(engine)
        stock = _stock(engine)
        _entry(stock, lot)
        command.upgrade(config, "head")
        command.upgrade(config, "head")
        command.check(config)
        assert stock.get_lot_balance(lot.id) == 10
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == HEAD
            assert conn.exec_driver_sql("PRAGMA foreign_key_check").all() == []
            assert conn.exec_driver_sql("PRAGMA integrity_check").scalar_one() == "ok"
        with pytest.raises(RuntimeError, match="Downgrade"):
            command.downgrade(config, INITIAL)
        _reject(engine, "DELETE FROM audit_events")
    finally:
        engine.dispose()


def test_trigger_ddl_failure_rolls_back_revision(tmp_path):
    path = tmp_path / "failure.sqlite3"
    config = _config(path)
    command.upgrade(config, INITIAL)

    def fail(conn, cursor, statement, parameters, ctx, executemany):
        if "CREATE TRIGGER trg_audit_events_no_replace" in statement:
            raise RuntimeError("injected trigger failure")

    event.listen(Engine, "before_cursor_execute", fail)
    try:
        with pytest.raises(RuntimeError, match="injected trigger failure"):
            command.upgrade(config, "head")
    finally:
        event.remove(Engine, "before_cursor_execute", fail)
    engine = create_database_engine(path)
    try:
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == INITIAL
            assert conn.exec_driver_sql("SELECT name FROM sqlite_master WHERE type='trigger'").all() == []
        command.upgrade(config, "head")
    finally:
        engine.dispose()


def test_catalog_revision_and_history_guards(engine):
    catalog, product, other, lot, _ = _seed(engine)
    _reject(engine, "UPDATE products SET base_unit='box' WHERE id=?", (product.id,))
    _reject(engine, "UPDATE products SET identity_revision=1 WHERE id=?", (product.id,))
    catalog.change_product_base_unit(ChangeProductBaseUnitRequest(product.id, "box"))
    catalog.change_product_base_unit(ChangeProductBaseUnitRequest(product.id, "unit"))
    assert catalog.get_product(product.id).identity_revision == 2
    _reject(engine, "UPDATE lots SET product_id=? WHERE id=?", (other.id, lot.id))
    catalog.reassign_lot_product(ReassignLotProductRequest(lot.id, other.id))
    catalog.reassign_lot_product(ReassignLotProductRequest(lot.id, product.id))
    lot = catalog.get_lot(lot.id)
    assert lot.identity_revision == 2
    stock = _stock(engine)
    mid = _entry(stock, lot)
    stock.reverse_movement(ReversalRequest("reverse", mid, 1, "synthetic"))
    assert stock.get_lot_balance(lot.id) == 0
    _reject(engine, "UPDATE products SET base_unit='box', identity_revision=3 WHERE id=?", (product.id,))
    _reject(engine, "UPDATE lots SET product_id=?, identity_revision=3 WHERE id=?", (other.id, lot.id))
    _reject(engine, "DELETE FROM lots WHERE id=?", (lot.id,))
    catalog.update_product_operational_params(UpdateProductOperationalParamsRequest(product.id, location="A"))
    assert catalog.get_product(product.id).identity_revision == 2


@pytest.mark.parametrize("table", ["stock_movements", "stock_movement_items", "audit_events"])
@pytest.mark.parametrize("operation", ["UPDATE", "DELETE", "REPLACE"])
def test_ledger_and_audit_are_append_only(engine, table, operation):
    _, _, _, lot, _ = _seed(engine)
    stock = _stock(engine)
    mid = _entry(stock, lot)
    sql = {
        "UPDATE": f"UPDATE {table} SET id=id",
        "DELETE": f"DELETE FROM {table}",
        "REPLACE": f"INSERT OR REPLACE INTO {table} SELECT * FROM {table}",
    }[operation]
    # Default recursive_triggers=OFF; no_replace guards do not rely on it.
    _reject(engine, sql)
    assert stock.get_lot_balance(lot.id) == 10
    assert _entry(stock, lot) == mid


def test_sealed_movement_and_audit_consistency(engine):
    _, _, _, lot, lot2 = _seed(engine)
    stock = _stock(engine)
    mid = _entry(stock, lot)
    _reject(engine, "INSERT INTO stock_movement_items (movement_id,lot_id,quantity_delta) VALUES (?,?,1)",
            (mid, lot2.id), "sealed_movement")
    with engine.begin() as conn:
        unsealed = conn.exec_driver_sql(
            "INSERT INTO stock_movements(operation_key,movement_type,actor_id,created_at) "
            "VALUES ('raw','RECEIPT',1,'2026-12-03 21:00:00.000000')"
        ).lastrowid
        conn.exec_driver_sql("INSERT INTO stock_movement_items(movement_id,lot_id,quantity_delta) VALUES (?,?,1)",
                             (unsealed, lot2.id))
    _reject(engine, "INSERT INTO audit_events(event_type,actor_id,occurred_at,movement_id) "
            "VALUES ('STOCK_MOVEMENT_REGISTERED',2,'2026-12-03 21:00:00.000000',?)",
            (unsealed,), "consistent_movement")


def test_inventory_and_replenishment_workflows_on_head(engine):
    _, product, _, lot, lot2 = _seed(engine)
    stock = _stock(engine)
    _entry(stock, lot)
    _entry(stock, lot2, "entry2")
    inventory = InventoryService(engine, stock, utc_now_provider=lambda: NOW)
    inv = inventory.open_inventory(OpenInventoryRequest("inventory", 1, (lot.id, lot2.id)))
    inventory.record_count(RecordCountRequest(inv.id, lot.id, 8, 1, "synthetic"))
    inventory.record_count(RecordCountRequest(inv.id, lot2.id, 12, 1, "synthetic"))
    approved = inventory.approve_inventory(ApproveInventoryRequest(inv.id, 1, "synthetic", 2))
    assert approved.adjustment_in_movement_id and approved.adjustment_out_movement_id
    assert stock.get_lot_balance(lot.id) == 8
    assert stock.get_lot_balance(lot2.id) == 12
    _reject(engine, "UPDATE inventory_sessions SET count_revision=3 WHERE id=?", (inv.id,))
    _reject(engine, "UPDATE inventory_lines SET counted_quantity=0 WHERE inventory_id=?", (inv.id,))
    _reject(engine, "DELETE FROM inventory_lines WHERE inventory_id=?", (inv.id,))
    _reject(engine, "INSERT OR REPLACE INTO inventory_sessions SELECT * FROM inventory_sessions")
    repl = ReplenishmentService(engine, stock, utc_now_provider=lambda: NOW)
    req = repl.create_request(CreateReplenishmentRequest("request", 1, (
        ReplenishmentLineInput(product.id, 5, "unit", 0),
    )))
    repl.forward_request(ForwardReplenishmentRequest(req.id, 1))
    receipt = repl.receive_items(ReceiveReplenishmentItemsRequest(
        req.lines[0].id, "receipt", 1, (ReceiveLotInput(lot.id, 5, 0),)
    ))
    assert repl.get_pending_quantity(product.id) == 0
    _reject(engine, "DELETE FROM replenishment_receipts")
    _reject(engine, "UPDATE replenishment_lines SET requested_quantity=1")
    _reject(engine, "UPDATE replenishment_requests SET status='DRAFT'")
    with engine.connect() as conn:
        mid = conn.exec_driver_sql("SELECT movement_id FROM replenishment_receipts").scalar_one()
    stock.reverse_movement(ReversalRequest("reverse-receipt", mid, 1, "synthetic"))
    assert repl.get_pending_quantity(product.id) == 5
    assert receipt is not None


def test_replace_by_non_primary_unique_key_is_rejected(engine):
    _, _, _, lot, _ = _seed(engine)
    stock = _stock(engine)
    mid = _entry(stock, lot)
    _reject(engine, "INSERT OR REPLACE INTO stock_movements "
            "(operation_key,movement_type,actor_id,created_at) "
            "VALUES ('entry','RECEIPT',2,'2026-12-03 21:00:00.000000')", match="no_replace")
    assert stock.get_lot_balance(lot.id) == 10
    assert _entry(stock, lot) == mid


def test_wrong_product_receipt_rejected_on_head(engine):
    catalog, product, other, _, _ = _seed(engine)
    wrong = catalog.create_lot(CreateLotRequest(other.id, ExpiryStatus.NOT_APPLICABLE))
    stock = _stock(engine)
    repl = ReplenishmentService(engine, stock, utc_now_provider=lambda: NOW)
    req = repl.create_request(CreateReplenishmentRequest("request", 1, (
        ReplenishmentLineInput(product.id, 10, "unit", 0),
    )))
    repl.forward_request(ForwardReplenishmentRequest(req.id, 1))
    mid = _entry(stock, wrong)
    _reject(engine, "INSERT INTO replenishment_receipts(request_line_id,movement_id) VALUES (?,?)",
            (req.lines[0].id, mid), "consistent_receipt")
    assert repl.get_pending_quantity(product.id) == 10
    assert stock.get_lot_balance(wrong.id) == 10
