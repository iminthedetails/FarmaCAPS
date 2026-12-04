import threading
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, event, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from farmacaps.application.catalog_service import (
    SQLITE_INT64_MAX,
    CatalogService,
    ChangeProductBaseUnitRequest,
    CreateLotRequest,
    CreateProductRequest,
    InvalidCatalogDataError,
    LotSnapshot,
    ReassignLotProductRequest,
    UpdateProductOperationalParamsRequest,
)
from farmacaps.application.inventory_service import (
    ApproveInventoryRequest,
    CancelInventoryRequest,
    InventoryService,
    OpenInventoryRequest,
    RecordCountRequest,
    StaleInventoryError,
)
from farmacaps.application.replenishment_service import (
    CancelReplenishmentRequest,
    CreateReplenishmentRequest,
    ForwardReplenishmentRequest,
    ReceiveLotInput,
    ReceiveReplenishmentItemsRequest,
    ReplenishmentConflictError,
    ReplenishmentLineInput,
    ReplenishmentService,
    StaleReplenishmentCatalogError,
)
from farmacaps.application.stock_service import (
    IdempotencyConflictError,
    InvalidMovementError,
    MovementItemInput,
    MovementRequest,
    ReversalRequest,
    StaleCatalogError,
    StockService,
)
from farmacaps.infrastructure.database import create_database_engine
from farmacaps.infrastructure.models import (
    AuditEvent,
    Base,
    ExpiryStatus,
    InventoryStatus,
    MovementType,
    ReplenishmentReceipt,
    ReplenishmentStatus,
    StockMovement,
)

FIXED_TODAY = date(2026, 12, 3)
FIXED_UTC_NOW = datetime(2026, 12, 3, 22, 0, 0, tzinfo=UTC)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "catalog_revision_integration.sqlite3"


@pytest.fixture
def db_engine(db_path: Path) -> Iterator[Engine]:
    engine = create_database_engine(db_path)
    Base.metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def _make_services(
    engine: Engine,
) -> tuple[CatalogService, StockService, InventoryService, ReplenishmentService]:
    catalog = CatalogService(engine)
    stock = StockService(
        engine,
        today_provider=lambda: FIXED_TODAY,
        utc_now_provider=lambda: FIXED_UTC_NOW,
    )
    inv = InventoryService(engine, stock, utc_now_provider=lambda: FIXED_UTC_NOW)
    repl = ReplenishmentService(engine, stock, utc_now_provider=lambda: FIXED_UTC_NOW)
    return catalog, stock, inv, repl


def _item_from_lot(lot: LotSnapshot, delta: int) -> MovementItemInput:
    return MovementItemInput(
        lot_id=lot.id,
        quantity_delta=delta,
        expected_product_id=lot.product_id,
        expected_base_unit=lot.product_base_unit,
        expected_product_revision=lot.product_identity_revision,
        expected_lot_revision=lot.identity_revision,
    )


# ---------------------------------------------------------------------------
# 1 - 8. Catalog identity revisions, ABA, overflow rollback, SQLite checks
# ---------------------------------------------------------------------------


def test_catalog_identity_revisions_lifecycle_aba_and_operational_stability(
    db_engine: Engine,
) -> None:
    catalog, _, _, _ = _make_services(db_engine)
    p1 = catalog.create_product(
        CreateProductRequest(
            name="Med A",
            category="Medicamentos",
            base_unit="comprimido",
            expiry_required=True,
            controlled_flag=False,
        )
    )
    p2 = catalog.create_product(
        CreateProductRequest(
            name="Med B",
            category="Medicamentos",
            base_unit="comprimido",
            expiry_required=True,
            controlled_flag=False,
        )
    )
    lot = catalog.create_lot(
        CreateLotRequest(
            product_id=p1.id,
            lot_code="L-REV-1",
            manufacturer="Lab A",
            expiry_date=date(2027, 6, 30),
            expiry_status=ExpiryStatus.CONFIRMED,
        )
    )

    assert p1.identity_revision == 0
    assert lot.identity_revision == 0
    assert lot.product_identity_revision == 0
    assert lot.product_base_unit == "comprimido"

    # Operational updates must NOT increment identity_revision.
    p1_op = catalog.update_product_operational_params(
        UpdateProductOperationalParamsRequest(
            product_id=p1.id, min_stock=5, target_stock=20, location="Armário B", active=False
        )
    )
    assert p1_op.identity_revision == 0
    catalog.update_product_operational_params(
        UpdateProductOperationalParamsRequest(product_id=p1.id, active=True)
    )

    # No-op base_unit change and no-op reassignment must NOT increment revisions.
    assert (
        catalog.change_product_base_unit(
            ChangeProductBaseUnitRequest(product_id=p1.id, new_base_unit="comprimido")
        ).identity_revision
        == 0
    )
    assert (
        catalog.reassign_lot_product(
            ReassignLotProductRequest(lot_id=lot.id, target_product_id=p1.id)
        ).identity_revision
        == 0
    )

    # Effective A -> B -> A change on base_unit produces two increments (0 -> 1 -> 2).
    p1_b = catalog.change_product_base_unit(
        ChangeProductBaseUnitRequest(product_id=p1.id, new_base_unit="cápsula")
    )
    assert p1_b.identity_revision == 1
    p1_a_again = catalog.change_product_base_unit(
        ChangeProductBaseUnitRequest(product_id=p1.id, new_base_unit="comprimido")
    )
    assert p1_a_again.base_unit == "comprimido"
    assert p1_a_again.identity_revision == 2

    # Effective P1 -> P2 -> P1 reassignment produces two increments on lot (0 -> 1 -> 2).
    lot_p2 = catalog.reassign_lot_product(
        ReassignLotProductRequest(lot_id=lot.id, target_product_id=p2.id)
    )
    assert lot_p2.identity_revision == 1
    assert lot_p2.product_identity_revision == 0

    lot_p1_again = catalog.reassign_lot_product(
        ReassignLotProductRequest(lot_id=lot.id, target_product_id=p1.id)
    )
    assert lot_p1_again.product_id == p1.id
    assert lot_p1_again.identity_revision == 2
    assert lot_p1_again.product_identity_revision == 2


def test_catalog_identity_revision_overflow_rolls_back(db_engine: Engine) -> None:
    catalog, _, _, _ = _make_services(db_engine)
    p1 = catalog.create_product(
        CreateProductRequest(
            name="Med Ovf 1",
            category="Medicamentos",
            base_unit="comprimido",
            expiry_required=True,
            controlled_flag=False,
        )
    )
    p2 = catalog.create_product(
        CreateProductRequest(
            name="Med Ovf 2",
            category="Medicamentos",
            base_unit="comprimido",
            expiry_required=True,
            controlled_flag=False,
        )
    )
    lot = catalog.create_lot(
        CreateLotRequest(
            product_id=p1.id,
            lot_code="L-OVF",
            manufacturer="Lab A",
            expiry_date=date(2027, 6, 30),
            expiry_status=ExpiryStatus.CONFIRMED,
        )
    )

    with db_engine.begin() as conn:
        conn.execute(
            text("UPDATE products SET identity_revision = :max_rev WHERE id = :pid"),
            {"max_rev": SQLITE_INT64_MAX, "pid": p1.id},
        )
        conn.execute(
            text("UPDATE lots SET identity_revision = :max_rev WHERE id = :lid"),
            {"max_rev": SQLITE_INT64_MAX, "lid": lot.id},
        )

    with pytest.raises(InvalidCatalogDataError):
        catalog.change_product_base_unit(
            ChangeProductBaseUnitRequest(product_id=p1.id, new_base_unit="frasco")
        )
    assert catalog.get_product(p1.id).base_unit == "comprimido"
    assert catalog.get_product(p1.id).identity_revision == SQLITE_INT64_MAX

    with pytest.raises(InvalidCatalogDataError):
        catalog.reassign_lot_product(
            ReassignLotProductRequest(lot_id=lot.id, target_product_id=p2.id)
        )
    assert catalog.get_lot(lot.id).product_id == p1.id
    assert catalog.get_lot(lot.id).identity_revision == SQLITE_INT64_MAX


def test_sqlite_revision_constraints_directly(db_engine: Engine) -> None:
    catalog, _, inv, repl = _make_services(db_engine)
    p1 = catalog.create_product(
        CreateProductRequest(
            name="Med SQL",
            category="Medicamentos",
            base_unit="comprimido",
            expiry_required=True,
            controlled_flag=False,
        )
    )
    lot = catalog.create_lot(
        CreateLotRequest(
            product_id=p1.id,
            lot_code="L-SQL",
            manufacturer="Lab A",
            expiry_date=date(2027, 6, 30),
            expiry_status=ExpiryStatus.CONFIRMED,
        )
    )
    inv_snap = inv.open_inventory(
        OpenInventoryRequest(operation_key="inv-rev-sql", actor_id=1, lot_ids=[lot.id])
    )
    rep_snap = repl.create_request(
        CreateReplenishmentRequest(
            operation_key="rep-rev-sql",
            actor_id=1,
            lines=[
                ReplenishmentLineInput(
                    product_id=p1.id,
                    requested_quantity=10,
                    expected_base_unit="comprimido",
                    expected_product_revision=0,
                )
            ],
        )
    )

    for bad_rev in (-1, 1.5, "abc"):
        with pytest.raises(IntegrityError), db_engine.begin() as conn:
            conn.execute(
                text("UPDATE products SET identity_revision = :rev WHERE id = :pid"),
                {"rev": bad_rev, "pid": p1.id},
            )
        with pytest.raises(IntegrityError), db_engine.begin() as conn:
            conn.execute(
                text("UPDATE lots SET identity_revision = :rev WHERE id = :lid"),
                {"rev": bad_rev, "lid": lot.id},
            )
        with pytest.raises(IntegrityError), db_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE inventory_lines SET expected_product_revision = :rev "
                    "WHERE inventory_id = :iid"
                ),
                {"rev": bad_rev, "iid": inv_snap.id},
            )
        with pytest.raises(IntegrityError), db_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE inventory_lines SET expected_lot_revision = :rev "
                    "WHERE inventory_id = :iid"
                ),
                {"rev": bad_rev, "iid": inv_snap.id},
            )
        with pytest.raises(IntegrityError), db_engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE replenishment_lines SET expected_product_revision = :rev "
                    "WHERE request_id = :rid"
                ),
                {"rev": bad_rev, "rid": rep_snap.id},
            )


# ---------------------------------------------------------------------------
# 9 - 18. StockService FC-008: stale unit/reassignment/ABA, replays, concurrency
# ---------------------------------------------------------------------------


def test_stock_rejects_stale_unit_reassignment_and_aba_without_side_effects(
    db_engine: Engine,
) -> None:
    catalog, stock, _, _ = _make_services(db_engine)
    p1 = catalog.create_product(
        CreateProductRequest(
            name="Med A",
            category="Medicamentos",
            base_unit="comprimido",
            expiry_required=True,
            controlled_flag=False,
        )
    )
    p2 = catalog.create_product(
        CreateProductRequest(
            name="Med B",
            category="Medicamentos",
            base_unit="comprimido",
            expiry_required=True,
            controlled_flag=False,
        )
    )
    lot_initial = catalog.create_lot(
        CreateLotRequest(
            product_id=p1.id,
            lot_code="L-STALE",
            manufacturer="Lab A",
            expiry_date=date(2027, 6, 30),
            expiry_status=ExpiryStatus.CONFIRMED,
        )
    )
    stale_req = MovementRequest(
        operation_key="op-stale-check",
        movement_type=MovementType.RECEIPT,
        actor_id=1,
        items=[_item_from_lot(lot_initial, 10)],
    )

    # 1. Base unit changed A -> B: rejected with StaleCatalogError.
    catalog.change_product_base_unit(
        ChangeProductBaseUnitRequest(product_id=p1.id, new_base_unit="cápsula")
    )
    with pytest.raises(StaleCatalogError):
        stock.register_movement(stale_req)

    # 2. Base unit changed back B -> A (ABA): still rejected with StaleCatalogError!
    catalog.change_product_base_unit(
        ChangeProductBaseUnitRequest(product_id=p1.id, new_base_unit="comprimido")
    )
    with pytest.raises(StaleCatalogError):
        stock.register_movement(stale_req)

    # 3. Capture fresh snapshot (prod_rev=2, lot_rev=0), then reassign P1 -> P2 -> P1 (lot ABA).
    lot_after_unit_aba = catalog.get_lot(lot_initial.id)
    assert lot_after_unit_aba.product_identity_revision == 2
    lot_aba_req = MovementRequest(
        operation_key="op-lot-aba",
        movement_type=MovementType.RECEIPT,
        actor_id=1,
        items=[_item_from_lot(lot_after_unit_aba, 10)],
    )

    catalog.reassign_lot_product(
        ReassignLotProductRequest(lot_id=lot_initial.id, target_product_id=p2.id)
    )
    with pytest.raises(StaleCatalogError):
        stock.register_movement(lot_aba_req)

    catalog.reassign_lot_product(
        ReassignLotProductRequest(lot_id=lot_initial.id, target_product_id=p1.id)
    )
    with pytest.raises(StaleCatalogError):
        stock.register_movement(lot_aba_req)

    # No movements or audit events were persisted after all rejections.
    assert stock.get_lot_balance(lot_initial.id) == 0
    with Session(db_engine) as session:
        assert session.scalar(select(func.count(StockMovement.id))) == 0
        assert session.scalar(select(func.count(AuditEvent.id))) == 0

    # Refreshing snapshot succeeds cleanly.
    fresh_lot = catalog.get_lot(lot_initial.id)
    assert fresh_lot.product_identity_revision == 2
    assert fresh_lot.identity_revision == 2
    mov_id = stock.register_movement(
        MovementRequest(
            operation_key="op-fresh-ok",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[_item_from_lot(fresh_lot, 10)],
        )
    )
    assert mov_id > 0
    assert stock.get_lot_balance(lot_initial.id) == 10


def test_stock_rejects_invalid_catalog_preconditions_and_validates_replay_preconditions(
    db_engine: Engine,
) -> None:
    catalog, stock, _, _ = _make_services(db_engine)
    p1 = catalog.create_product(
        CreateProductRequest(
            name="Med Pre",
            category="Medicamentos",
            base_unit="comprimido",
            expiry_required=True,
            controlled_flag=False,
        )
    )
    lot = catalog.create_lot(
        CreateLotRequest(
            product_id=p1.id,
            lot_code="L-PRE",
            manufacturer="Lab A",
            expiry_date=date(2027, 6, 30),
            expiry_status=ExpiryStatus.CONFIRMED,
        )
    )

    bad_items: list[MovementItemInput] = [
        MovementItemInput(lot.id, 5, 0, "comprimido", 0, 0),
        MovementItemInput(lot.id, 5, True, "comprimido", 0, 0),  # type: ignore[arg-type]
        MovementItemInput(lot.id, 5, p1.id, "   ", 0, 0),
        MovementItemInput(lot.id, 5, p1.id, "comprimido", -1, 0),
        MovementItemInput(lot.id, 5, p1.id, "comprimido", True, 0),  # type: ignore[arg-type]
        MovementItemInput(lot.id, 5, p1.id, "comprimido", 0, False),  # type: ignore[arg-type]
        MovementItemInput(lot.id, 5, p1.id, "comprimido", SQLITE_INT64_MAX + 1, 0),
        MovementItemInput(lot.id, 5, p1.id, "comprimido", 0, SQLITE_INT64_MAX + 1),
    ]
    for idx, bad_item in enumerate(bad_items):
        with pytest.raises(InvalidMovementError):
            stock.register_movement(
                MovementRequest(
                    operation_key=f"op-bad-pre-{idx}",
                    movement_type=MovementType.RECEIPT,
                    actor_id=1,
                    items=[bad_item],
                )
            )

    valid_req = MovementRequest(
        operation_key="op-replay-op",
        movement_type=MovementType.RECEIPT,
        actor_id=1,
        items=[_item_from_lot(lot, 10)],
    )
    mov_id = stock.register_movement(valid_req)

    # Operational changes (inactivation, location, thresholds) must NOT break legitimate replay.
    catalog.update_product_operational_params(
        UpdateProductOperationalParamsRequest(
            product_id=p1.id, min_stock=5, target_stock=50, location="Novo Local", active=False
        )
    )
    assert stock.register_movement(valid_req) == mov_id

    # Replay with different catalog preconditions must be rejected with IdempotencyConflictError.
    with pytest.raises(IdempotencyConflictError):
        stock.register_movement(
            MovementRequest(
                operation_key="op-replay-op",
                movement_type=MovementType.RECEIPT,
                actor_id=1,
                items=[
                    MovementItemInput(
                        lot_id=lot.id,
                        quantity_delta=10,
                        expected_product_id=p1.id,
                        expected_base_unit="comprimido",
                        expected_product_revision=1,
                        expected_lot_revision=0,
                    )
                ],
            )
        )


def test_concurrent_catalog_change_and_stock_movement_rejects_stale_movement(
    db_path: Path,
) -> None:
    engine1 = create_database_engine(db_path)
    engine2 = create_database_engine(db_path)
    Base.metadata.create_all(engine1)
    try:
        catalog1, stock1, _, _ = _make_services(engine1)
        _, stock2, _, _ = _make_services(engine2)

        p1 = catalog1.create_product(
            CreateProductRequest(
                name="Med Conc",
                category="Medicamentos",
                base_unit="comprimido",
                expiry_required=True,
                controlled_flag=False,
            )
        )
        lot = catalog1.create_lot(
            CreateLotRequest(
                product_id=p1.id,
                lot_code="L-CONC",
                manufacturer="Lab A",
                expiry_date=date(2027, 6, 30),
                expiry_status=ExpiryStatus.CONFIRMED,
            )
        )

        cat_acquired = threading.Event()
        stock_attempting = threading.Event()
        hooks = {"c": True, "s": True}

        def _e1_after(_c: Any, _cur: Any, stmt: str, _p: Any, _ctx: Any, _em: bool) -> None:
            if hooks["c"] and stmt.strip().upper() == "BEGIN IMMEDIATE":
                hooks["c"] = False
                cat_acquired.set()
                assert stock_attempting.wait(timeout=3.0)

        def _e2_before(_c: Any, _cur: Any, stmt: str, _p: Any, _ctx: Any, _em: bool) -> None:
            if hooks["s"] and stmt.strip().upper() == "BEGIN IMMEDIATE":
                hooks["s"] = False
                stock_attempting.set()

        event.listen(engine1, "after_cursor_execute", _e1_after)
        event.listen(engine2, "before_cursor_execute", _e2_before)

        cat_res: list[object] = []
        stock_res: list[object] = []

        def _cat_worker() -> None:
            try:
                cat_res.append(
                    catalog1.change_product_base_unit(
                        ChangeProductBaseUnitRequest(product_id=p1.id, new_base_unit="frasco")
                    )
                )
            except Exception as exc:  # noqa: BLE001
                cat_res.append(exc)

        def _stock_worker() -> None:
            assert cat_acquired.wait(timeout=3.0)
            try:
                stock_res.append(
                    stock2.register_movement(
                        MovementRequest(
                            operation_key="op-conc-stale",
                            movement_type=MovementType.RECEIPT,
                            actor_id=1,
                            items=[_item_from_lot(lot, 10)],
                        )
                    )
                )
            except Exception as exc:  # noqa: BLE001
                stock_res.append(exc)

        t1 = threading.Thread(target=_cat_worker)
        t2 = threading.Thread(target=_stock_worker)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        assert not isinstance(cat_res[0], Exception)
        assert isinstance(stock_res[0], StaleCatalogError)
        assert catalog1.get_product(p1.id).base_unit == "frasco"
        assert catalog1.get_product(p1.id).identity_revision == 1
        assert stock1.get_lot_balance(lot.id) == 0
    finally:
        engine1.dispose()
        engine2.dispose()


# ---------------------------------------------------------------------------
# 19 - 24. InventoryService FC-016: capture, count/approve ABA, cancel, composite
# ---------------------------------------------------------------------------


def test_inventory_captures_revisions_rejects_aba_allows_cancel_and_preserves_count_revision(
    db_engine: Engine,
) -> None:
    catalog, stock, inv, _ = _make_services(db_engine)
    p1 = catalog.create_product(
        CreateProductRequest(
            name="Med Inv 1",
            category="Medicamentos",
            base_unit="comprimido",
            expiry_required=True,
            controlled_flag=False,
        )
    )
    p2 = catalog.create_product(
        CreateProductRequest(
            name="Med Inv 2",
            category="Medicamentos",
            base_unit="comprimido",
            expiry_required=True,
            controlled_flag=False,
        )
    )
    lot1 = catalog.create_lot(
        CreateLotRequest(
            product_id=p1.id,
            lot_code="L-I1",
            manufacturer="Lab A",
            expiry_date=date(2027, 6, 30),
            expiry_status=ExpiryStatus.CONFIRMED,
        )
    )
    lot2 = catalog.create_lot(
        CreateLotRequest(
            product_id=p1.id,
            lot_code="L-I2",
            manufacturer="Lab A",
            expiry_date=date(2027, 7, 30),
            expiry_status=ExpiryStatus.CONFIRMED,
        )
    )

    # Open inventory before any movements, then change p1 unit A -> B -> A.
    inv_aba = inv.open_inventory(
        OpenInventoryRequest(operation_key="inv-aba", actor_id=1, lot_ids=[lot1.id])
    )
    assert inv_aba.lines[0].expected_product_revision == 0
    assert inv_aba.lines[0].expected_lot_revision == 0

    # Record count while still valid (count_revision 0 -> 1).
    counted = inv.record_count(
        RecordCountRequest(inventory_id=inv_aba.id, lot_id=lot1.id, counted_quantity=0, actor_id=2)
    )
    assert counted.count_revision == 1

    # Product ABA: comprimido -> cápsula -> comprimido (product identity_revision 0 -> 2).
    catalog.change_product_base_unit(
        ChangeProductBaseUnitRequest(product_id=p1.id, new_base_unit="cápsula")
    )
    catalog.change_product_base_unit(
        ChangeProductBaseUnitRequest(product_id=p1.id, new_base_unit="comprimido")
    )

    # Both new count AND approval must fail with StaleInventoryError!
    with pytest.raises(StaleInventoryError):
        inv.record_count(
            RecordCountRequest(
                inventory_id=inv_aba.id, lot_id=lot1.id, counted_quantity=0, actor_id=2
            )
        )
    with pytest.raises(StaleInventoryError):
        inv.approve_inventory(
            ApproveInventoryRequest(
                inventory_id=inv_aba.id,
                actor_id=3,
                reason="Aprovar após ABA",
                expected_count_revision=counted.count_revision,
            )
        )
    assert inv.get_inventory(inv_aba.id).status == InventoryStatus.OPEN
    assert inv.get_inventory(inv_aba.id).count_revision == 1

    # Stale inventory can be cancelled cleanly.
    cancelled = inv.cancel_inventory(
        CancelInventoryRequest(
            inventory_id=inv_aba.id, actor_id=1, reason="Cadastro alterado durante conferência"
        )
    )
    assert cancelled.status == InventoryStatus.CANCELLED

    # Lot ABA also invalidates a new inventory.
    inv_lot_aba = inv.open_inventory(
        OpenInventoryRequest(operation_key="inv-lot-aba", actor_id=1, lot_ids=[lot1.id])
    )
    assert inv_lot_aba.lines[0].expected_product_revision == 2
    assert inv_lot_aba.lines[0].expected_lot_revision == 0
    counted2 = inv.record_count(
        RecordCountRequest(
            inventory_id=inv_lot_aba.id, lot_id=lot1.id, counted_quantity=0, actor_id=2
        )
    )
    catalog.reassign_lot_product(
        ReassignLotProductRequest(lot_id=lot1.id, target_product_id=p2.id)
    )
    catalog.reassign_lot_product(
        ReassignLotProductRequest(lot_id=lot1.id, target_product_id=p1.id)
    )
    with pytest.raises(StaleInventoryError):
        inv.approve_inventory(
            ApproveInventoryRequest(
                inventory_id=inv_lot_aba.id,
                actor_id=3,
                reason="Aprovar após ABA de lote",
                expected_count_revision=counted2.count_revision,
            )
        )

    # Composite positive + negative adjustments succeed with current non-zero revisions.
    lot1_now = catalog.get_lot(lot1.id)
    lot2_now = catalog.get_lot(lot2.id)
    stock.register_movement(
        MovementRequest(
            operation_key="op-inv-seed",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[_item_from_lot(lot1_now, 10), _item_from_lot(lot2_now, 10)],
        )
    )
    inv_comp = inv.open_inventory(
        OpenInventoryRequest(
            operation_key="inv-comp", actor_id=1, lot_ids=[lot1.id, lot2.id]
        )
    )
    inv.record_count(
        RecordCountRequest(
            inventory_id=inv_comp.id,
            lot_id=lot1.id,
            counted_quantity=15,
            actor_id=2,
            discrepancy_reason="Mais 5",
        )
    )
    c_final = inv.record_count(
        RecordCountRequest(
            inventory_id=inv_comp.id,
            lot_id=lot2.id,
            counted_quantity=6,
            actor_id=2,
            discrepancy_reason="Menos 4",
        )
    )
    approved = inv.approve_inventory(
        ApproveInventoryRequest(
            inventory_id=inv_comp.id,
            actor_id=3,
            reason="Conciliação mista com revisões > 0",
            expected_count_revision=c_final.count_revision,
        )
    )
    assert approved.adjustment_in_movement_id is not None
    assert approved.adjustment_out_movement_id is not None
    assert stock.get_lot_balance(lot1.id) == 15
    assert stock.get_lot_balance(lot2.id) == 6


# ---------------------------------------------------------------------------
# 25 - 32. ReplenishmentService FC-016: create/forward/receive/pending ABA
# ---------------------------------------------------------------------------


def test_replenishment_revision_preconditions_aba_pending_cancel_and_replays(
    db_engine: Engine,
) -> None:
    catalog, stock, _, repl = _make_services(db_engine)
    p1 = catalog.create_product(
        CreateProductRequest(
            name="Med Rep 1",
            category="Medicamentos",
            base_unit="comprimido",
            expiry_required=True,
            controlled_flag=False,
        )
    )
    p2 = catalog.create_product(
        CreateProductRequest(
            name="Med Rep 2",
            category="Medicamentos",
            base_unit="comprimido",
            expiry_required=True,
            controlled_flag=False,
        )
    )
    lot1 = catalog.create_lot(
        CreateLotRequest(
            product_id=p1.id,
            lot_code="L-R1",
            manufacturer="Lab A",
            expiry_date=date(2027, 8, 1),
            expiry_status=ExpiryStatus.CONFIRMED,
        )
    )

    # 1. Create request with stale revision rejected.
    with pytest.raises(StaleReplenishmentCatalogError):
        repl.create_request(
            CreateReplenishmentRequest(
                operation_key="rep-stale-create",
                actor_id=1,
                lines=[
                    ReplenishmentLineInput(
                        product_id=p1.id,
                        requested_quantity=20,
                        expected_base_unit="comprimido",
                        expected_product_revision=1,
                    )
                ],
            )
        )

    # 2. Draft created at rev=0; product undergoes ABA (rev=2); forward must fail.
    draft = repl.create_request(
        CreateReplenishmentRequest(
            operation_key="rep-draft-aba",
            actor_id=1,
            lines=[
                ReplenishmentLineInput(
                    product_id=p1.id,
                    requested_quantity=20,
                    expected_base_unit="comprimido",
                    expected_product_revision=0,
                )
            ],
        )
    )
    catalog.change_product_base_unit(
        ChangeProductBaseUnitRequest(product_id=p1.id, new_base_unit="cápsula")
    )
    catalog.change_product_base_unit(
        ChangeProductBaseUnitRequest(product_id=p1.id, new_base_unit="comprimido")
    )
    with pytest.raises(StaleReplenishmentCatalogError):
        repl.forward_request(ForwardReplenishmentRequest(request_id=draft.id, actor_id=1))
    # Stale draft can be cancelled.
    assert (
        repl.cancel_request(
            CancelReplenishmentRequest(
                request_id=draft.id, actor_id=1, reason="Rascunho desatualizado"
            )
        ).status
        == ReplenishmentStatus.CANCELLED
    )

    # 3. Forwarded request at rev=2; product undergoes ABA (rev=4); receive & pending fail.
    req_fwd = repl.create_request(
        CreateReplenishmentRequest(
            operation_key="rep-fwd-aba",
            actor_id=1,
            lines=[
                ReplenishmentLineInput(
                    product_id=p1.id,
                    requested_quantity=30,
                    expected_base_unit="comprimido",
                    expected_product_revision=2,
                )
            ],
        )
    )
    repl.forward_request(ForwardReplenishmentRequest(request_id=req_fwd.id, actor_id=1))
    catalog.change_product_base_unit(
        ChangeProductBaseUnitRequest(product_id=p1.id, new_base_unit="frasco")
    )
    catalog.change_product_base_unit(
        ChangeProductBaseUnitRequest(product_id=p1.id, new_base_unit="comprimido")
    )
    with pytest.raises(StaleReplenishmentCatalogError):
        repl.get_pending_quantity(p1.id)
    with pytest.raises(StaleReplenishmentCatalogError):
        repl.receive_items(
            ReceiveReplenishmentItemsRequest(
                request_line_id=req_fwd.lines[0].id,
                operation_key="rec-prod-aba",
                actor_id=2,
                items=[ReceiveLotInput(lot_id=lot1.id, quantity=10, expected_lot_revision=0)],
            )
        )
    # Cancelling stale forwarded request restores clean pending queryability.
    repl.cancel_request(
        CancelReplenishmentRequest(
            request_id=req_fwd.id, actor_id=1, reason="Regularização cadastral"
        )
    )
    assert repl.get_pending_quantity(p1.id) == 0

    # 4. Valid request at rev=4; lot undergoes ABA (lot rev 0 -> 2); stale lot receipt rejected.
    req_ok = repl.create_request(
        CreateReplenishmentRequest(
            operation_key="rep-lot-aba",
            actor_id=1,
            lines=[
                ReplenishmentLineInput(
                    product_id=p1.id,
                    requested_quantity=25,
                    expected_base_unit="comprimido",
                    expected_product_revision=4,
                )
            ],
        )
    )
    repl.forward_request(ForwardReplenishmentRequest(request_id=req_ok.id, actor_id=1))
    catalog.reassign_lot_product(
        ReassignLotProductRequest(lot_id=lot1.id, target_product_id=p2.id)
    )
    catalog.reassign_lot_product(
        ReassignLotProductRequest(lot_id=lot1.id, target_product_id=p1.id)
    )
    with pytest.raises(StaleReplenishmentCatalogError):
        repl.receive_items(
            ReceiveReplenishmentItemsRequest(
                request_line_id=req_ok.lines[0].id,
                operation_key="rec-lot-aba-stale",
                actor_id=2,
                items=[ReceiveLotInput(lot_id=lot1.id, quantity=10, expected_lot_revision=0)],
            )
        )

    # Confirm zero partial records persisted after all rejections.
    with Session(db_engine) as session:
        assert session.scalar(select(func.count(StockMovement.id))) == 0
        assert session.scalar(select(func.count(AuditEvent.id))) == 0
        assert session.scalar(select(func.count(ReplenishmentReceipt.id))) == 0

    # 5. Valid receipt at lot_rev=2, idempotent replay, conflict on wrong lot_rev, and reversal.
    rec_req = ReceiveReplenishmentItemsRequest(
        request_line_id=req_ok.lines[0].id,
        operation_key="rec-lot-ok",
        actor_id=2,
        items=[ReceiveLotInput(lot_id=lot1.id, quantity=10, expected_lot_revision=2)],
    )
    rec_snap = repl.receive_items(rec_req)
    assert rec_snap.lines[0].received_quantity == 10
    assert repl.receive_items(rec_req) == rec_snap

    with pytest.raises(ReplenishmentConflictError):
        repl.receive_items(
            ReceiveReplenishmentItemsRequest(
                request_line_id=req_ok.lines[0].id,
                operation_key="rec-lot-ok",
                actor_id=2,
                items=[ReceiveLotInput(lot_id=lot1.id, quantity=10, expected_lot_revision=1)],
            )
        )

    mov_id = rec_snap.lines[0].receipts[0].movement_id
    stock.reverse_movement(
        ReversalRequest(
            operation_key="rev-lot-ok",
            original_movement_id=mov_id,
            actor_id=1,
            reason="Estorno legítimo preservado",
        )
    )
    assert repl.get_pending_quantity(p1.id) == 25
    assert repl.receive_items(rec_req).lines[0].received_quantity == 0
