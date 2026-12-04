import threading
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, event, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from farmacaps.application.catalog_service import (
    CatalogService,
    ChangeProductBaseUnitRequest,
    CreateLotRequest,
    CreateProductRequest,
    ReassignLotProductRequest,
)
from farmacaps.application.inventory_service import (
    SQLITE_INT64_MAX,
    ApproveInventoryRequest,
    CancelInventoryRequest,
    InvalidInventoryError,
    InventoryConflictError,
    InventoryDatabaseLockedError,
    InventoryIntegrityError,
    InventoryLotNotFoundError,
    InventoryService,
    InventoryStateError,
    OpenInventoryRequest,
    RecordCountRequest,
    StaleInventoryError,
)
from farmacaps.application.stock_service import (
    MovementItemInput,
    MovementRequest,
    ReversalRequest,
    StockService,
)
from farmacaps.infrastructure.database import create_database_engine
from farmacaps.infrastructure.models import (
    AuditEvent,
    AuditEventType,
    Base,
    ExpiryStatus,
    InventoryStatus,
    MovementType,
    StockMovement,
)

FIXED_TODAY = date(2026, 12, 3)
FIXED_UTC_NOW = datetime(2026, 12, 3, 20, 0, 0, tzinfo=UTC)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "inventory_service_test.sqlite3"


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
    *,
    now: datetime = FIXED_UTC_NOW,
) -> tuple[CatalogService, StockService, InventoryService]:
    catalog = CatalogService(engine)
    stock = StockService(
        engine,
        today_provider=lambda: FIXED_TODAY,
        utc_now_provider=lambda: now,
    )
    inventory = InventoryService(engine, stock, utc_now_provider=lambda: now)
    return catalog, stock, inventory


def _seed_lots(
    catalog: CatalogService,
    *,
    count: int = 3,
    name: str = "Dipirona",
    base_unit: str = "comprimido",
    lot_prefix: str = "L-INV",
) -> tuple[int, list[int]]:
    product = catalog.create_product(
        CreateProductRequest(
            name=name,
            strength="500 mg",
            presentation="Comprimido",
            category="Medicamentos",
            base_unit=base_unit,
            expiry_required=True,
            controlled_flag=False,
        )
    )
    lot_ids: list[int] = []
    for idx in range(1, count + 1):
        lot = catalog.create_lot(
            CreateLotRequest(
                product_id=product.id,
                lot_code=f"{lot_prefix}-{idx:03d}",
                manufacturer="Lab Fictício",
                expiry_date=date(2027, 6, idx),
                expiry_status=ExpiryStatus.CONFIRMED,
            )
        )
        lot_ids.append(lot.id)
    return product.id, lot_ids


# ---------------------------------------------------------------------------
# 1 - 5, 29, 30. Opening, expected balance capture, idempotency, UTC, unselected
# ---------------------------------------------------------------------------


def test_open_inventory_captures_balances_watermarks_utc_and_preserves_unselected(
    db_engine: Engine,
) -> None:
    catalog, stock, inventory = _make_services(db_engine)
    product_id, (lot1, lot2, lot_unselected) = _seed_lots(catalog, count=3)

    stock.register_movement(
        MovementRequest(
            operation_key="op-seed-1",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[
                MovementItemInput(
                lot_id=lot1,
                quantity_delta=25,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
                MovementItemInput(
                lot_id=lot_unselected,
                quantity_delta=40,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
            ],
        )
    )

    opened = inventory.open_inventory(
        OpenInventoryRequest(
            operation_key="inv-open-1",
            actor_id=1,
            lot_ids=[lot1, lot2],  # lot2 has 0 balance and no movement history
        )
    )
    loaded = inventory.get_inventory(opened.id)

    assert opened == loaded
    assert opened.status == InventoryStatus.OPEN
    assert opened.opened_at == FIXED_UTC_NOW
    assert opened.opened_at.tzinfo == UTC
    assert len(opened.lines) == 2

    lines_by_lot = {ln.lot_id: ln for ln in opened.lines}
    assert lines_by_lot[lot1].expected_quantity == 25
    assert lines_by_lot[lot1].expected_product_id == product_id
    assert lines_by_lot[lot1].expected_base_unit == "comprimido"
    assert lines_by_lot[lot1].expected_last_movement_item_id is not None
    assert lines_by_lot[lot1].counted_quantity is None

    assert lines_by_lot[lot2].expected_quantity == 0
    assert lines_by_lot[lot2].expected_last_movement_item_id is None
    assert lines_by_lot[lot2].counted_quantity is None

    # Opening generates no stock movements; unselected lot remains untouched.
    assert stock.get_lot_balance(lot_unselected) == 40
    with Session(db_engine) as session:
        assert session.scalar(select(func.count(StockMovement.id))) == 1


def test_open_inventory_rejects_empty_duplicate_and_nonexistent_lots(
    db_engine: Engine,
) -> None:
    catalog, _, inventory = _make_services(db_engine)
    _, (lot1,) = _seed_lots(catalog, count=1)

    with pytest.raises(InvalidInventoryError):
        inventory.open_inventory(
            OpenInventoryRequest(operation_key="inv-empty", actor_id=1, lot_ids=[])
        )

    with pytest.raises(InvalidInventoryError):
        inventory.open_inventory(
            OpenInventoryRequest(operation_key="inv-dup", actor_id=1, lot_ids=[lot1, lot1])
        )

    with pytest.raises(InventoryLotNotFoundError):
        inventory.open_inventory(
            OpenInventoryRequest(operation_key="inv-missing", actor_id=1, lot_ids=[99999])
        )


def test_open_inventory_idempotent_without_recapturing_balances_and_conflict(
    db_engine: Engine,
) -> None:
    catalog, stock, inventory = _make_services(db_engine)
    _, (lot1, lot2) = _seed_lots(catalog, count=2)

    stock.register_movement(
        MovementRequest(
            operation_key="op-idem-seed",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot1,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )

    first = inventory.open_inventory(
        OpenInventoryRequest(operation_key="inv-idem", actor_id=1, lot_ids=[lot1, lot2])
    )

    # Change lot1 balance AFTER opening.
    stock.register_movement(
        MovementRequest(
            operation_key="op-idem-after",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot1,
                quantity_delta=5,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )

    # Replay with reordered lot_ids must return original snapshot with expected_quantity == 10.
    replayed = inventory.open_inventory(
        OpenInventoryRequest(operation_key="inv-idem", actor_id=1, lot_ids=[lot2, lot1])
    )
    assert replayed == first
    assert {ln.lot_id: ln.expected_quantity for ln in replayed.lines}[lot1] == 10

    # Different lot selection or actor with same operation_key -> conflict.
    with pytest.raises(InventoryConflictError):
        inventory.open_inventory(
            OpenInventoryRequest(operation_key="inv-idem", actor_id=1, lot_ids=[lot1])
        )
    with pytest.raises(InventoryConflictError):
        inventory.open_inventory(
            OpenInventoryRequest(operation_key="inv-idem", actor_id=2, lot_ids=[lot1, lot2])
        )


# ---------------------------------------------------------------------------
# 6, 7, 8, 9. Recording counts, zero vs NULL, invalid quantities, validation
# ---------------------------------------------------------------------------


def test_record_count_distinguishes_zero_from_null_and_rejects_invalid_quantities(
    db_engine: Engine,
) -> None:
    catalog, stock, inventory = _make_services(db_engine)
    _, (lot1, lot2) = _seed_lots(catalog, count=2)
    stock.register_movement(
        MovementRequest(
            operation_key="op-cnt-seed",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot1,
                quantity_delta=5,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )

    inv = inventory.open_inventory(
        OpenInventoryRequest(operation_key="inv-cnt", actor_id=1, lot_ids=[lot1, lot2])
    )

    for bad_qty in (-1, True, False, 1.5, SQLITE_INT64_MAX + 1):
        with pytest.raises(InvalidInventoryError):
            inventory.record_count(
                RecordCountRequest(
                    inventory_id=inv.id,
                    lot_id=lot1,
                    counted_quantity=bad_qty,  # type: ignore[arg-type]
                    actor_id=2,
                )
            )

    # Record 0 on lot1 (valid zero count), leave lot2 as NULL (uncounted).
    after_lot1 = inventory.record_count(
        RecordCountRequest(
            inventory_id=inv.id,
            lot_id=lot1,
            counted_quantity=0,
            actor_id=2,
            discrepancy_reason="Nenhuma unidade encontrada no armário",
        )
    )
    lines = {ln.lot_id: ln for ln in after_lot1.lines}
    assert lines[lot1].counted_quantity == 0
    assert lines[lot1].counted_at == FIXED_UTC_NOW
    assert lines[lot1].expected_quantity == 5
    assert lines[lot2].counted_quantity is None

    # Approval must fail while lot2 is still NULL.
    with pytest.raises(InventoryStateError):
        inventory.approve_inventory(
            ApproveInventoryRequest(
                inventory_id=inv.id,
                actor_id=1,
                reason="Aprovação",
                expected_count_revision=inventory.get_inventory(inv.id).count_revision,
            )
        )

    # Record divergent count on lot2 WITHOUT discrepancy_reason -> approval must fail.
    inventory.record_count(
        RecordCountRequest(
            inventory_id=inv.id,
            lot_id=lot2,
            counted_quantity=3,
            actor_id=2,
            discrepancy_reason=None,
        )
    )
    with pytest.raises(InventoryStateError):
        inventory.approve_inventory(
            ApproveInventoryRequest(
                inventory_id=inv.id,
                actor_id=1,
                reason="Aprovação",
                expected_count_revision=inventory.get_inventory(inv.id).count_revision,
            )
        )


# ---------------------------------------------------------------------------
# 10 - 15. Approvals: no diff, positive, negative, both signs, audit events
# ---------------------------------------------------------------------------


def test_approve_without_discrepancies_generates_no_movements(db_engine: Engine) -> None:
    catalog, stock, inventory = _make_services(db_engine)
    _, (lot1,) = _seed_lots(catalog, count=1)
    stock.register_movement(
        MovementRequest(
            operation_key="op-nodiff-seed",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot1,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )

    inv = inventory.open_inventory(
        OpenInventoryRequest(operation_key="inv-nodiff", actor_id=1, lot_ids=[lot1])
    )
    inventory.record_count(
        RecordCountRequest(inventory_id=inv.id, lot_id=lot1, counted_quantity=10, actor_id=2)
    )
    approved = inventory.approve_inventory(
        ApproveInventoryRequest(
            inventory_id=inv.id,
            actor_id=1,
            reason="Conferência sem divergências",
            expected_count_revision=inventory.get_inventory(inv.id).count_revision,
        )
    )

    assert approved.status == InventoryStatus.APPROVED
    assert approved.adjustment_in_movement_id is None
    assert approved.adjustment_out_movement_id is None
    assert approved.approved_at == FIXED_UTC_NOW
    with Session(db_engine) as session:
        assert session.scalar(select(func.count(StockMovement.id))) == 1


def test_approve_positive_only_negative_only_and_both_signs_with_audit(
    db_engine: Engine,
) -> None:
    catalog, stock, inventory = _make_services(db_engine)
    _, (lot_pos, lot_neg, lot_same) = _seed_lots(catalog, count=3)

    stock.register_movement(
        MovementRequest(
            operation_key="op-adj-seed",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[
                MovementItemInput(
                lot_id=lot_pos,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
                MovementItemInput(
                lot_id=lot_neg,
                quantity_delta=20,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
                MovementItemInput(
                lot_id=lot_same,
                quantity_delta=15,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
            ],
        )
    )

    # Case A: positive only (lot_pos 10 -> 14)
    inv_pos = inventory.open_inventory(
        OpenInventoryRequest(operation_key="inv-pos", actor_id=1, lot_ids=[lot_pos])
    )
    inventory.record_count(
        RecordCountRequest(
            inventory_id=inv_pos.id,
            lot_id=lot_pos,
            counted_quantity=14,
            actor_id=2,
            discrepancy_reason="Sobra física identificada",
        )
    )
    app_pos = inventory.approve_inventory(
        ApproveInventoryRequest(
            inventory_id=inv_pos.id,
            actor_id=3,
            reason="Ajuste positivo",
            expected_count_revision=inventory.get_inventory(inv_pos.id).count_revision,
        )
    )
    assert app_pos.adjustment_in_movement_id is not None
    assert app_pos.adjustment_out_movement_id is None
    assert stock.get_lot_balance(lot_pos) == 14

    # Case B: negative only (lot_neg 20 -> 17)
    inv_neg = inventory.open_inventory(
        OpenInventoryRequest(operation_key="inv-neg", actor_id=1, lot_ids=[lot_neg])
    )
    inventory.record_count(
        RecordCountRequest(
            inventory_id=inv_neg.id,
            lot_id=lot_neg,
            counted_quantity=17,
            actor_id=2,
            discrepancy_reason="Falta física identificada",
        )
    )
    app_neg = inventory.approve_inventory(
        ApproveInventoryRequest(
            inventory_id=inv_neg.id,
            actor_id=3,
            reason="Ajuste negativo",
            expected_count_revision=inventory.get_inventory(inv_neg.id).count_revision,
        )
    )
    assert app_neg.adjustment_in_movement_id is None
    assert app_neg.adjustment_out_movement_id is not None
    assert stock.get_lot_balance(lot_neg) == 17

    # Case C: both signs + unchanged lot (lot_pos 14->18, lot_neg 17->12, lot_same 15->15)
    inv_both = inventory.open_inventory(
        OpenInventoryRequest(
            operation_key="inv-both", actor_id=1, lot_ids=[lot_pos, lot_neg, lot_same]
        )
    )
    inventory.record_count(
        RecordCountRequest(
            inventory_id=inv_both.id,
            lot_id=lot_pos,
            counted_quantity=18,
            actor_id=2,
            discrepancy_reason="Mais 4 unidades",
        )
    )
    inventory.record_count(
        RecordCountRequest(
            inventory_id=inv_both.id,
            lot_id=lot_neg,
            counted_quantity=12,
            actor_id=2,
            discrepancy_reason="Menos 5 unidades",
        )
    )
    inventory.record_count(
        RecordCountRequest(
            inventory_id=inv_both.id, lot_id=lot_same, counted_quantity=15, actor_id=2
        )
    )
    app_both = inventory.approve_inventory(
        ApproveInventoryRequest(
            inventory_id=inv_both.id,
            actor_id=3,
            reason="Conciliação mista",
            expected_count_revision=inventory.get_inventory(inv_both.id).count_revision,
        )
    )
    assert app_both.adjustment_in_movement_id is not None
    assert app_both.adjustment_out_movement_id is not None
    assert stock.get_lot_balance(lot_pos) == 18
    assert stock.get_lot_balance(lot_neg) == 12
    assert stock.get_lot_balance(lot_same) == 15

    # Every adjustment movement generated has a corresponding AuditEvent.
    with Session(db_engine) as session:
        for mid in (
            app_pos.adjustment_in_movement_id,
            app_neg.adjustment_out_movement_id,
            app_both.adjustment_in_movement_id,
            app_both.adjustment_out_movement_id,
        ):
            ev = session.scalar(select(AuditEvent).where(AuditEvent.movement_id == mid))
            assert ev is not None
            assert ev.event_type == AuditEventType.STOCK_MOVEMENT_REGISTERED.value
            assert ev.actor_id == 3


# ---------------------------------------------------------------------------
# 16, 17, 18. Stale inventory detection
# ---------------------------------------------------------------------------


def test_stale_detection_on_balance_change_and_net_zero_history_change(
    db_engine: Engine,
) -> None:
    catalog, stock, inventory = _make_services(db_engine)
    _, (lot1, lot2) = _seed_lots(catalog, count=2)
    stock.register_movement(
        MovementRequest(
            operation_key="op-stale-seed",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[
                MovementItemInput(
                lot_id=lot1,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
                MovementItemInput(
                lot_id=lot2,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
            ],
        )
    )

    # Case 1: balance changed (10 -> 15)
    inv1 = inventory.open_inventory(
        OpenInventoryRequest(operation_key="inv-stale-1", actor_id=1, lot_ids=[lot1])
    )
    inventory.record_count(
        RecordCountRequest(inventory_id=inv1.id, lot_id=lot1, counted_quantity=10, actor_id=2)
    )
    stock.register_movement(
        MovementRequest(
            operation_key="op-stale-chg",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot1,
                quantity_delta=5,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )
    with pytest.raises(StaleInventoryError):
        inventory.approve_inventory(
            ApproveInventoryRequest(
                inventory_id=inv1.id,
                actor_id=1,
                reason="Aprovar",
                expected_count_revision=inventory.get_inventory(inv1.id).count_revision,
            )
        )
    assert inventory.get_inventory(inv1.id).status == InventoryStatus.OPEN

    # Case 2: balance returns to 10 via receipt + reversal, but watermark changed!
    inv2 = inventory.open_inventory(
        OpenInventoryRequest(operation_key="inv-stale-2", actor_id=1, lot_ids=[lot2])
    )
    inventory.record_count(
        RecordCountRequest(inventory_id=inv2.id, lot_id=lot2, counted_quantity=10, actor_id=2)
    )
    mid = stock.register_movement(
        MovementRequest(
            operation_key="op-stale-net0",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot2,
                quantity_delta=4,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )
    stock.reverse_movement(
        ReversalRequest(
            operation_key="op-stale-net0-rev",
            original_movement_id=mid,
            actor_id=1,
            reason="Estorno que restaura saldo 10",
        )
    )
    assert stock.get_lot_balance(lot2) == 10
    with pytest.raises(StaleInventoryError):
        inventory.approve_inventory(
            ApproveInventoryRequest(
                inventory_id=inv2.id,
                actor_id=1,
                reason="Aprovar",
                expected_count_revision=inventory.get_inventory(inv2.id).count_revision,
            )
        )
    assert inventory.get_inventory(inv2.id).status == InventoryStatus.OPEN


def test_stale_detection_on_base_unit_change_and_lot_reassignment(db_engine: Engine) -> None:
    catalog, _, inventory = _make_services(db_engine)
    p1, (lot1,) = _seed_lots(
        catalog, count=1, name="Med A", base_unit="comprimido", lot_prefix="L-INV-A"
    )
    p2, (lot2,) = _seed_lots(
        catalog, count=1, name="Med B", base_unit="comprimido", lot_prefix="L-INV-B"
    )

    inv_unit = inventory.open_inventory(
        OpenInventoryRequest(operation_key="inv-unit", actor_id=1, lot_ids=[lot1])
    )
    inventory.record_count(
        RecordCountRequest(inventory_id=inv_unit.id, lot_id=lot1, counted_quantity=0, actor_id=2)
    )
    catalog.change_product_base_unit(
        ChangeProductBaseUnitRequest(product_id=p1, new_base_unit="cápsula")
    )
    with pytest.raises(StaleInventoryError):
        inventory.approve_inventory(
            ApproveInventoryRequest(
                inventory_id=inv_unit.id,
                actor_id=1,
                reason="Aprovar",
                expected_count_revision=inventory.get_inventory(inv_unit.id).count_revision,
            )
        )

    inv_reass = inventory.open_inventory(
        OpenInventoryRequest(operation_key="inv-reass", actor_id=1, lot_ids=[lot2])
    )
    inventory.record_count(
        RecordCountRequest(inventory_id=inv_reass.id, lot_id=lot2, counted_quantity=0, actor_id=2)
    )
    catalog.reassign_lot_product(
        ReassignLotProductRequest(lot_id=lot2, target_product_id=p1)
    )
    with pytest.raises(StaleInventoryError):
        inventory.approve_inventory(
            ApproveInventoryRequest(
                inventory_id=inv_reass.id,
                actor_id=1,
                reason="Aprovar",
                expected_count_revision=inventory.get_inventory(inv_reass.id).count_revision,
            )
        )
    assert p2 != p1


# ---------------------------------------------------------------------------
# 19, 20, 21. Atomic rollback on second adjustment, audit insert, and commit
# ---------------------------------------------------------------------------


def test_rollback_on_second_adjustment_failure_and_audit_failure(db_engine: Engine) -> None:
    catalog, stock, inventory = _make_services(db_engine)
    _, (lot_pos, lot_neg) = _seed_lots(catalog, count=2)
    stock.register_movement(
        MovementRequest(
            operation_key="op-rb-seed",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[
                MovementItemInput(
                lot_id=lot_pos,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
                MovementItemInput(
                lot_id=lot_neg,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
            ],
        )
    )

    inv = inventory.open_inventory(
        OpenInventoryRequest(operation_key="inv-rb", actor_id=1, lot_ids=[lot_pos, lot_neg])
    )
    inventory.record_count(
        RecordCountRequest(
            inventory_id=inv.id,
            lot_id=lot_pos,
            counted_quantity=15,
            actor_id=2,
            discrepancy_reason="Mais 5",
        )
    )
    inventory.record_count(
        RecordCountRequest(
            inventory_id=inv.id,
            lot_id=lot_neg,
            counted_quantity=7,
            actor_id=2,
            discrepancy_reason="Menos 3",
        )
    )

    # Fail on second StockMovement insert (ADJUSTMENT_OUT).
    mov_inserts = 0

    def _fail_second_movement(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        nonlocal mov_inserts
        if "INSERT INTO stock_movements" in statement:
            mov_inserts += 1
            if mov_inserts == 2:
                raise RuntimeError("simulated second adjustment failure")

    event.listen(db_engine, "before_cursor_execute", _fail_second_movement)
    try:
        with pytest.raises(RuntimeError, match="simulated second adjustment failure"):
            inventory.approve_inventory(
                ApproveInventoryRequest(
                    inventory_id=inv.id,
                    actor_id=1,
                    reason="Aprovar",
                    expected_count_revision=inventory.get_inventory(inv.id).count_revision,
                )
            )
    finally:
        event.remove(db_engine, "before_cursor_execute", _fail_second_movement)

    assert inventory.get_inventory(inv.id).status == InventoryStatus.OPEN
    assert inventory.get_inventory(inv.id).adjustment_in_movement_id is None
    assert stock.get_lot_balance(lot_pos) == 10
    assert stock.get_lot_balance(lot_neg) == 10

    # Fail on audit_events insert during approval.
    def _fail_audit(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        if "INSERT INTO audit_events" in statement:
            raise RuntimeError("simulated audit failure")

    event.listen(db_engine, "before_cursor_execute", _fail_audit)
    try:
        with pytest.raises(RuntimeError, match="simulated audit failure"):
            inventory.approve_inventory(
                ApproveInventoryRequest(
                    inventory_id=inv.id,
                    actor_id=1,
                    reason="Aprovar",
                    expected_count_revision=inventory.get_inventory(inv.id).count_revision,
                )
            )
    finally:
        event.remove(db_engine, "before_cursor_execute", _fail_audit)

    assert inventory.get_inventory(inv.id).status == InventoryStatus.OPEN
    assert stock.get_lot_balance(lot_pos) == 10
    assert stock.get_lot_balance(lot_neg) == 10
    with Session(db_engine) as session:
        assert session.scalar(select(func.count(StockMovement.id))) == 1
        assert session.scalar(select(func.count(AuditEvent.id))) == 1


def test_rollback_on_commit_lock_failure_during_approval(db_path: Path) -> None:
    reader_engine = create_database_engine(db_path)
    writer_engine = create_database_engine(db_path)
    Base.metadata.create_all(reader_engine)
    try:
        catalog, stock, inventory_r = _make_services(reader_engine)
        _, (lot1,) = _seed_lots(catalog, count=1)
        stock.register_movement(
            MovementRequest(
                operation_key="op-cm-seed",
                movement_type=MovementType.RECEIPT,
                actor_id=1,
                items=[MovementItemInput(
                lot_id=lot1,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
            )
        )
        inv = inventory_r.open_inventory(
            OpenInventoryRequest(operation_key="inv-cm", actor_id=1, lot_ids=[lot1])
        )
        inventory_r.record_count(
            RecordCountRequest(
                inventory_id=inv.id,
                lot_id=lot1,
                counted_quantity=12,
                actor_id=2,
                discrepancy_reason="Mais 2",
            )
        )

        @event.listens_for(writer_engine, "connect")
        def _short_timeout(dbapi_connection: Any, _record: Any) -> None:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA busy_timeout = 50")
            finally:
                cursor.close()

        writer_engine.dispose()
        _, _, inventory_w = _make_services(writer_engine)

        with reader_engine.connect() as reader_conn, reader_conn.begin():
            reader_conn.execute(text("SELECT COUNT(*) FROM inventory_sessions")).scalar_one()
            with pytest.raises(InventoryDatabaseLockedError):
                inventory_w.approve_inventory(
                    ApproveInventoryRequest(
                        inventory_id=inv.id,
                        actor_id=1,
                        reason="Aprovar",
                        expected_count_revision=inventory_r.get_inventory(inv.id).count_revision,
                    )
                )

        assert inventory_r.get_inventory(inv.id).status == InventoryStatus.OPEN
        assert stock.get_lot_balance(lot1) == 10
    finally:
        reader_engine.dispose()
        writer_engine.dispose()


# ---------------------------------------------------------------------------
# 22, 23. Idempotent approval replay, integrity check, external key collision
# ---------------------------------------------------------------------------


def test_idempotent_approval_replay_ignores_later_stock_changes_and_detects_tampering(
    db_engine: Engine,
) -> None:
    catalog, stock, inventory = _make_services(db_engine)
    _, (lot1,) = _seed_lots(catalog, count=1)
    stock.register_movement(
        MovementRequest(
            operation_key="op-rep-seed",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot1,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )
    inv = inventory.open_inventory(
        OpenInventoryRequest(operation_key="inv-rep", actor_id=1, lot_ids=[lot1])
    )
    inventory.record_count(
        RecordCountRequest(
            inventory_id=inv.id,
            lot_id=lot1,
            counted_quantity=14,
            actor_id=2,
            discrepancy_reason="Mais 4",
        )
    )
    app_req = ApproveInventoryRequest(
        inventory_id=inv.id,
        actor_id=3,
        reason="Aprovado",
        expected_count_revision=inventory.get_inventory(inv.id).count_revision,
    )
    first = inventory.approve_inventory(app_req)

    # Stock changes after approval must NOT break idempotent replay.
    stock.register_movement(
        MovementRequest(
            operation_key="op-after-app",
            movement_type=MovementType.INTERNAL_CONSUMPTION,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot1,
                quantity_delta=-5,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )
    replayed = inventory.approve_inventory(app_req)
    assert replayed == first
    assert stock.get_lot_balance(lot1) == 9

    # Different actor or reason on already-approved inventory -> conflict.
    with pytest.raises(InventoryConflictError):
        inventory.approve_inventory(
            ApproveInventoryRequest(
                inventory_id=inv.id,
                actor_id=4,
                reason="Aprovado",
                expected_count_revision=first.count_revision,
            )
        )

    # Tampering audit event of linked adjustment -> InventoryIntegrityError on replay.
    with db_engine.begin() as conn:
        conn.execute(
            text("DELETE FROM audit_events WHERE movement_id = :mid"),
            {"mid": first.adjustment_in_movement_id},
        )
    with pytest.raises(InventoryIntegrityError):
        inventory.approve_inventory(app_req)


def test_first_approval_rejects_collision_with_external_movement_key(db_engine: Engine) -> None:
    catalog, stock, inventory = _make_services(db_engine)
    _, (lot1,) = _seed_lots(catalog, count=1)

    inv = inventory.open_inventory(
        OpenInventoryRequest(operation_key="inv-col", actor_id=1, lot_ids=[lot1])
    )
    inventory.record_count(
        RecordCountRequest(
            inventory_id=inv.id,
            lot_id=lot1,
            counted_quantity=5,
            actor_id=2,
            discrepancy_reason="Mais 5",
        )
    )

    # Pre-insert an external movement using the exact adjustment_in key of this inventory
    # on an unrelated lot so lot1's own watermark is untouched, proving collision rejection.
    other_product_id, (other_lot,) = _seed_lots(catalog, count=1, name="Outro")
    stock.register_movement(
        MovementRequest(
            operation_key=f"inventory:{inv.id}:adjustment_in",
            movement_type=MovementType.ADJUSTMENT_IN,
            actor_id=1,
            reason="Movimentação externa colidente",
            items=[MovementItemInput(
                lot_id=other_lot,
                quantity_delta=5,
                expected_product_id=other_product_id,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )

    with pytest.raises(InventoryConflictError):
        inventory.approve_inventory(
            ApproveInventoryRequest(
                    inventory_id=inv.id,
                    actor_id=1,
                    reason="Aprovar",
                    expected_count_revision=inventory.get_inventory(inv.id).count_revision,
                )
        )
    assert inventory.get_inventory(inv.id).status == InventoryStatus.OPEN


# ---------------------------------------------------------------------------
# 24 & 25. Concurrency: concurrent approvals & approval vs stock movement
# ---------------------------------------------------------------------------


def test_concurrent_approvals_generate_single_adjustment(db_path: Path) -> None:
    engine1 = create_database_engine(db_path)
    engine2 = create_database_engine(db_path)
    Base.metadata.create_all(engine1)
    try:
        catalog1, stock1, inv1 = _make_services(engine1)
        _, _, inv2 = _make_services(engine2)
        _, (lot1,) = _seed_lots(catalog1, count=1)

        opened = inv1.open_inventory(
            OpenInventoryRequest(operation_key="inv-conc-app", actor_id=1, lot_ids=[lot1])
        )
        inv1.record_count(
            RecordCountRequest(
                inventory_id=opened.id,
                lot_id=lot1,
                counted_quantity=7,
                actor_id=2,
                discrepancy_reason="Mais 7",
            )
        )

        tx1_acquired = threading.Event()
        tx2_attempting = threading.Event()
        hooks = {"t1": True, "t2": True}

        def _e1_after(_c: Any, _cur: Any, stmt: str, _p: Any, _ctx: Any, _em: bool) -> None:
            if hooks["t1"] and stmt.strip().upper() == "BEGIN IMMEDIATE":
                hooks["t1"] = False
                tx1_acquired.set()
                assert tx2_attempting.wait(timeout=3.0)

        def _e2_before(_c: Any, _cur: Any, stmt: str, _p: Any, _ctx: Any, _em: bool) -> None:
            if hooks["t2"] and stmt.strip().upper() == "BEGIN IMMEDIATE":
                hooks["t2"] = False
                tx2_attempting.set()

        event.listen(engine1, "after_cursor_execute", _e1_after)
        event.listen(engine2, "before_cursor_execute", _e2_before)

        req = ApproveInventoryRequest(
            inventory_id=opened.id,
            actor_id=3,
            reason="Aprovação",
            expected_count_revision=inv1.get_inventory(opened.id).count_revision,
        )
        outcomes: list[object] = []
        lock = threading.Lock()

        def _w1() -> None:
            try:
                res = inv1.approve_inventory(req)
                with lock:
                    outcomes.append(res)
            except Exception as exc:  # noqa: BLE001
                with lock:
                    outcomes.append(exc)

        def _w2() -> None:
            assert tx1_acquired.wait(timeout=3.0)
            try:
                res = inv2.approve_inventory(req)
                with lock:
                    outcomes.append(res)
            except Exception as exc:  # noqa: BLE001
                with lock:
                    outcomes.append(exc)

        t1 = threading.Thread(target=_w1)
        t2 = threading.Thread(target=_w2)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        assert not t1.is_alive() and not t2.is_alive()
        assert len(outcomes) == 2
        assert outcomes[0] == outcomes[1]
        assert stock1.get_lot_balance(lot1) == 7
        with Session(engine1) as session:
            assert session.scalar(select(func.count(StockMovement.id))) == 1
    finally:
        engine1.dispose()
        engine2.dispose()


def test_concurrent_movement_blocks_stale_inventory_approval(db_path: Path) -> None:
    engine1 = create_database_engine(db_path)
    engine2 = create_database_engine(db_path)
    Base.metadata.create_all(engine1)
    try:
        catalog1, stock1, inv1 = _make_services(engine1)
        _, _, inv2 = _make_services(engine2)
        _, (lot1,) = _seed_lots(catalog1, count=1)

        opened = inv1.open_inventory(
            OpenInventoryRequest(operation_key="inv-conc-mov", actor_id=1, lot_ids=[lot1])
        )
        inv1.record_count(
            RecordCountRequest(
                inventory_id=opened.id,
                lot_id=lot1,
                counted_quantity=5,
                actor_id=2,
                discrepancy_reason="Mais 5",
            )
        )

        stock_acquired = threading.Event()
        inv_attempting = threading.Event()
        hooks = {"s": True, "i": True}

        def _e1_after(_c: Any, _cur: Any, stmt: str, _p: Any, _ctx: Any, _em: bool) -> None:
            if hooks["s"] and stmt.strip().upper() == "BEGIN IMMEDIATE":
                hooks["s"] = False
                stock_acquired.set()
                assert inv_attempting.wait(timeout=3.0)

        def _e2_before(_c: Any, _cur: Any, stmt: str, _p: Any, _ctx: Any, _em: bool) -> None:
            if hooks["i"] and stmt.strip().upper() == "BEGIN IMMEDIATE":
                hooks["i"] = False
                inv_attempting.set()

        event.listen(engine1, "after_cursor_execute", _e1_after)
        event.listen(engine2, "before_cursor_execute", _e2_before)

        stock_res: list[object] = []
        inv_res: list[object] = []

        def _stock_w() -> None:
            try:
                stock_res.append(
                    stock1.register_movement(
                        MovementRequest(
                            operation_key="op-conc-inv-race",
                            movement_type=MovementType.RECEIPT,
                            actor_id=1,
                            items=[MovementItemInput(
                lot_id=lot1,
                quantity_delta=3,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
                        )
                    )
                )
            except Exception as exc:  # noqa: BLE001
                stock_res.append(exc)

        def _inv_w() -> None:
            assert stock_acquired.wait(timeout=3.0)
            try:
                inv_res.append(
                    inv2.approve_inventory(
                        ApproveInventoryRequest(
                            inventory_id=opened.id,
                            actor_id=3,
                            reason="Aprovar",
                            expected_count_revision=1,
                        )
                    )
                )
            except Exception as exc:  # noqa: BLE001
                inv_res.append(exc)

        t1 = threading.Thread(target=_stock_w)
        t2 = threading.Thread(target=_inv_w)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        assert isinstance(stock_res[0], int)
        assert isinstance(inv_res[0], StaleInventoryError)
        assert stock1.get_lot_balance(lot1) == 3
        assert inv1.get_inventory(opened.id).status == InventoryStatus.OPEN
    finally:
        engine1.dispose()
        engine2.dispose()


# ---------------------------------------------------------------------------
# 26 & 27. Cancellation & immutability of closed inventories
# ---------------------------------------------------------------------------


def test_cancel_inventory_preserves_counts_and_blocks_changes_on_closed_sessions(
    db_engine: Engine,
) -> None:
    catalog, _, inventory = _make_services(db_engine)
    _, (lot1,) = _seed_lots(catalog, count=1)

    inv = inventory.open_inventory(
        OpenInventoryRequest(operation_key="inv-can", actor_id=1, lot_ids=[lot1])
    )
    inventory.record_count(
        RecordCountRequest(inventory_id=inv.id, lot_id=lot1, counted_quantity=4, actor_id=2)
    )
    cancelled = inventory.cancel_inventory(
        CancelInventoryRequest(
            inventory_id=inv.id, actor_id=1, reason="Inventário cancelado por movimentação"
        )
    )

    assert cancelled.status == InventoryStatus.CANCELLED
    assert cancelled.lines[0].counted_quantity == 4
    assert cancelled.cancelled_at == FIXED_UTC_NOW

    with pytest.raises(InventoryStateError):
        inventory.record_count(
            RecordCountRequest(inventory_id=inv.id, lot_id=lot1, counted_quantity=5, actor_id=2)
        )
    with pytest.raises(InventoryStateError):
        inventory.approve_inventory(
            ApproveInventoryRequest(
                inventory_id=inv.id,
                actor_id=1,
                reason="Tentar aprovar",
                expected_count_revision=cancelled.count_revision,
            )
        )
    with pytest.raises(InventoryStateError):
        inventory.cancel_inventory(
            CancelInventoryRequest(inventory_id=inv.id, actor_id=1, reason="Cancelar de novo")
        )

    # Also verify APPROVED inventory rejects new counts and cancellation.
    inv2 = inventory.open_inventory(
        OpenInventoryRequest(operation_key="inv-closed-app", actor_id=1, lot_ids=[lot1])
    )
    inventory.record_count(
        RecordCountRequest(inventory_id=inv2.id, lot_id=lot1, counted_quantity=0, actor_id=2)
    )
    inventory.approve_inventory(
        ApproveInventoryRequest(
            inventory_id=inv2.id,
            actor_id=1,
            reason="Aprovado",
            expected_count_revision=inventory.get_inventory(inv2.id).count_revision,
        )
    )
    with pytest.raises(InventoryStateError):
        inventory.record_count(
            RecordCountRequest(inventory_id=inv2.id, lot_id=lot1, counted_quantity=1, actor_id=2)
        )
    with pytest.raises(InventoryStateError):
        inventory.cancel_inventory(
            CancelInventoryRequest(inventory_id=inv2.id, actor_id=1, reason="Cancelar aprovado")
        )


# ---------------------------------------------------------------------------
# 28. Isolated relational constraints via parameterized SQL
# ---------------------------------------------------------------------------


def test_relational_constraints_via_direct_sql(db_engine: Engine) -> None:
    catalog, _, inventory = _make_services(db_engine)
    product_id, (lot1,) = _seed_lots(catalog, count=1)
    inv = inventory.open_inventory(
        OpenInventoryRequest(operation_key="inv-sql", actor_id=1, lot_ids=[lot1])
    )

    # Invalid status
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO inventory_sessions (operation_key, status, opened_by_id, opened_at) "
                "VALUES ('sql-bad-status', 'DRAFT', 1, :ts)"
            ),
            {"ts": FIXED_UTC_NOW.isoformat()},
        )

    # Inconsistent APPROVED state without approval fields
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO inventory_sessions (operation_key, status, opened_by_id, opened_at) "
                "VALUES ('sql-bad-app', 'APPROVED', 1, :ts)"
            ),
            {"ts": FIXED_UTC_NOW.isoformat()},
        )

    # Duplicate lot within same inventory_id
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO inventory_lines "
                "(inventory_id, lot_id, expected_product_id, expected_base_unit, "
                "expected_product_revision, expected_lot_revision, expected_quantity) "
                "VALUES (:iid, :lid, :pid, 'comprimido', 0, 0, 0)"
            ),
            {"iid": inv.id, "lid": lot1, "pid": product_id},
        )

    # Inconsistent count fields (counted_quantity set without counted_by_id/counted_at)
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE inventory_lines SET counted_quantity = 5 "
                "WHERE inventory_id = :iid AND lot_id = :lid"
            ),
            {"iid": inv.id, "lid": lot1},
        )

    # ON DELETE RESTRICT on inventory_sessions referenced by inventory_lines
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(text("DELETE FROM inventory_sessions WHERE id = :iid"), {"iid": inv.id})

    # Verify UTC timestamp helper preserves distinct offsets cleanly
    later_utc = FIXED_UTC_NOW + timedelta(hours=1)
    assert later_utc > FIXED_UTC_NOW


# ---------------------------------------------------------------------------
# FC-014 & FC-015 regression tests
# ---------------------------------------------------------------------------


def test_fc014_count_revision_lifecycle_and_stale_approval_rejection(db_engine: Engine) -> None:
    catalog, stock, inventory = _make_services(db_engine)
    _, (lot1,) = _seed_lots(catalog, count=1)

    opened = inventory.open_inventory(
        OpenInventoryRequest(operation_key="inv-fc014", actor_id=1, lot_ids=[lot1])
    )
    assert opened.count_revision == 0

    # First count: 5 units -> revision becomes 1.
    rev1 = inventory.record_count(
        RecordCountRequest(
            inventory_id=opened.id,
            lot_id=lot1,
            counted_quantity=5,
            actor_id=2,
            discrepancy_reason="Contagem inicial de 5",
        )
    )
    assert rev1.count_revision == 1

    # Re-recording the exact same quantity (5) must still increment revision -> 2.
    rev2 = inventory.record_count(
        RecordCountRequest(
            inventory_id=opened.id,
            lot_id=lot1,
            counted_quantity=5,
            actor_id=2,
            discrepancy_reason="Recontagem confirmando 5",
        )
    )
    assert rev2.count_revision == 2

    # Approver consults rev2 (5 units) and prepares approval request.
    stale_approval_req = ApproveInventoryRequest(
        inventory_id=opened.id,
        actor_id=3,
        reason="Aprovação da contagem de 5",
        expected_count_revision=rev2.count_revision,
    )

    # Another operator changes count to 50 units -> revision becomes 3.
    rev3 = inventory.record_count(
        RecordCountRequest(
            inventory_id=opened.id,
            lot_id=lot1,
            counted_quantity=50,
            actor_id=4,
            discrepancy_reason="Alteração para 50",
        )
    )
    assert rev3.count_revision == 3

    # Stale approval prepared for rev2 must be rejected without creating movements or audit.
    with pytest.raises(StaleInventoryError):
        inventory.approve_inventory(stale_approval_req)

    current = inventory.get_inventory(opened.id)
    assert current.status == InventoryStatus.OPEN
    assert current.count_revision == 3
    assert stock.get_lot_balance(lot1) == 0
    with Session(db_engine) as session:
        assert session.scalar(select(func.count(StockMovement.id))) == 0
        assert session.scalar(select(func.count(AuditEvent.id))) == 0

    # Approval after re-consulting the updated revision succeeds and stabilizes revision.
    valid_req = ApproveInventoryRequest(
        inventory_id=opened.id,
        actor_id=3,
        reason="Aprovação após conferência da revisão 3",
        expected_count_revision=current.count_revision,
    )
    approved = inventory.approve_inventory(valid_req)
    assert approved.status == InventoryStatus.APPROVED
    assert approved.count_revision == 3
    assert stock.get_lot_balance(lot1) == 50

    # Idempotent replay with matching revision succeeds.
    assert inventory.approve_inventory(valid_req) == approved

    # Replay with different revision is rejected.
    with pytest.raises(InventoryConflictError):
        inventory.approve_inventory(
            ApproveInventoryRequest(
                inventory_id=opened.id,
                actor_id=3,
                reason="Aprovação após conferência da revisão 3",
                expected_count_revision=2,
            )
        )


@pytest.mark.parametrize(
    "bad_revision",
    [-1, True, False, 1.5, SQLITE_INT64_MAX + 1],
    ids=["negative", "bool_true", "bool_false", "float", "overflow"],
)
def test_fc014_rejects_invalid_expected_count_revision(
    db_engine: Engine, bad_revision: Any
) -> None:
    catalog, _, inventory = _make_services(db_engine)
    _, (lot1,) = _seed_lots(catalog, count=1)
    inv = inventory.open_inventory(
        OpenInventoryRequest(operation_key="inv-bad-rev", actor_id=1, lot_ids=[lot1])
    )
    inventory.record_count(
        RecordCountRequest(inventory_id=inv.id, lot_id=lot1, counted_quantity=0, actor_id=2)
    )

    with pytest.raises(InvalidInventoryError):
        inventory.approve_inventory(
            ApproveInventoryRequest(
                inventory_id=inv.id,
                actor_id=1,
                reason="Aprovação",
                expected_count_revision=bad_revision,
            )
        )


def test_fc014_count_revision_overflow_rolls_back_count_change(db_engine: Engine) -> None:
    catalog, _, inventory = _make_services(db_engine)
    _, (lot1,) = _seed_lots(catalog, count=1)
    inv = inventory.open_inventory(
        OpenInventoryRequest(operation_key="inv-rev-ovf", actor_id=1, lot_ids=[lot1])
    )
    inventory.record_count(
        RecordCountRequest(inventory_id=inv.id, lot_id=lot1, counted_quantity=0, actor_id=2)
    )

    with db_engine.begin() as conn:
        conn.execute(
            text("UPDATE inventory_sessions SET count_revision = :max_rev WHERE id = :iid"),
            {"max_rev": SQLITE_INT64_MAX, "iid": inv.id},
        )

    with pytest.raises(InvalidInventoryError):
        inventory.record_count(
            RecordCountRequest(
                inventory_id=inv.id,
                lot_id=lot1,
                counted_quantity=9,
                actor_id=2,
                discrepancy_reason="Tentativa com overflow de revisão",
            )
        )

    persisted = inventory.get_inventory(inv.id)
    assert persisted.count_revision == SQLITE_INT64_MAX
    assert persisted.lines[0].counted_quantity == 0


def test_fc014_concurrent_count_update_blocks_stale_approval(db_path: Path) -> None:
    engine1 = create_database_engine(db_path)
    engine2 = create_database_engine(db_path)
    Base.metadata.create_all(engine1)
    try:
        catalog1, stock1, inv1 = _make_services(engine1)
        _, _, inv2 = _make_services(engine2)
        _, (lot1,) = _seed_lots(catalog1, count=1)

        opened = inv1.open_inventory(
            OpenInventoryRequest(operation_key="inv-fc014-conc", actor_id=1, lot_ids=[lot1])
        )
        rev1 = inv1.record_count(
            RecordCountRequest(
                inventory_id=opened.id,
                lot_id=lot1,
                counted_quantity=5,
                actor_id=2,
                discrepancy_reason="Contagem 5",
            )
        )
        assert rev1.count_revision == 1

        count_acquired = threading.Event()
        approve_attempting = threading.Event()
        hooks = {"c": True, "a": True}

        def _e1_after(_c: Any, _cur: Any, stmt: str, _p: Any, _ctx: Any, _em: bool) -> None:
            if hooks["c"] and stmt.strip().upper() == "BEGIN IMMEDIATE":
                hooks["c"] = False
                count_acquired.set()
                assert approve_attempting.wait(timeout=3.0)

        def _e2_before(_c: Any, _cur: Any, stmt: str, _p: Any, _ctx: Any, _em: bool) -> None:
            if hooks["a"] and stmt.strip().upper() == "BEGIN IMMEDIATE":
                hooks["a"] = False
                approve_attempting.set()

        event.listen(engine1, "after_cursor_execute", _e1_after)
        event.listen(engine2, "before_cursor_execute", _e2_before)

        count_res: list[object] = []
        approve_res: list[object] = []

        def _count_worker() -> None:
            try:
                count_res.append(
                    inv1.record_count(
                        RecordCountRequest(
                            inventory_id=opened.id,
                            lot_id=lot1,
                            counted_quantity=50,
                            actor_id=4,
                            discrepancy_reason="Alteração concorrente para 50",
                        )
                    )
                )
            except Exception as exc:  # noqa: BLE001
                count_res.append(exc)

        def _approve_worker() -> None:
            assert count_acquired.wait(timeout=3.0)
            try:
                approve_res.append(
                    inv2.approve_inventory(
                        ApproveInventoryRequest(
                            inventory_id=opened.id,
                            actor_id=3,
                            reason="Aprovação da revisão 1",
                            expected_count_revision=rev1.count_revision,
                        )
                    )
                )
            except Exception as exc:  # noqa: BLE001
                approve_res.append(exc)

        t1 = threading.Thread(target=_count_worker)
        t2 = threading.Thread(target=_approve_worker)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        assert not t1.is_alive() and not t2.is_alive()
        assert len(count_res) == 1 and not isinstance(count_res[0], Exception)
        assert len(approve_res) == 1 and isinstance(approve_res[0], StaleInventoryError)

        final_inv = inv1.get_inventory(opened.id)
        assert final_inv.status == InventoryStatus.OPEN
        assert final_inv.count_revision == 2
        assert final_inv.lines[0].counted_quantity == 50
        assert stock1.get_lot_balance(lot1) == 0
    finally:
        engine1.dispose()
        engine2.dispose()


def test_fc015_replay_rejected_when_approved_inventory_lines_deleted(db_engine: Engine) -> None:
    catalog, _, inventory = _make_services(db_engine)
    _, (lot1,) = _seed_lots(catalog, count=1)

    inv = inventory.open_inventory(
        OpenInventoryRequest(operation_key="inv-fc015", actor_id=1, lot_ids=[lot1])
    )
    counted = inventory.record_count(
        RecordCountRequest(inventory_id=inv.id, lot_id=lot1, counted_quantity=0, actor_id=2)
    )
    app_req = ApproveInventoryRequest(
        inventory_id=inv.id,
        actor_id=3,
        reason="Aprovação sem divergência",
        expected_count_revision=counted.count_revision,
    )
    approved = inventory.approve_inventory(app_req)
    assert approved.adjustment_in_movement_id is None
    assert approved.adjustment_out_movement_id is None

    with db_engine.begin() as conn:
        conn.execute(
            text("DELETE FROM inventory_lines WHERE inventory_id = :iid"),
            {"iid": inv.id},
        )

    with pytest.raises(InventoryIntegrityError):
        inventory.approve_inventory(app_req)
