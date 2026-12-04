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
    CatalogService,
    ChangeProductBaseUnitRequest,
    CreateLotRequest,
    CreateProductRequest,
    UpdateProductOperationalParamsRequest,
)
from farmacaps.application.inventory_service import (
    ApproveInventoryRequest,
    InventoryService,
    OpenInventoryRequest,
    RecordCountRequest,
)
from farmacaps.application.replenishment_service import (
    SQLITE_INT64_MAX,
    CancelReplenishmentRequest,
    CreateReplenishmentRequest,
    ForwardReplenishmentRequest,
    InvalidReplenishmentError,
    ReceiveLotInput,
    ReceiveReplenishmentItemsRequest,
    ReplenishmentConflictError,
    ReplenishmentDatabaseLockedError,
    ReplenishmentIntegrityError,
    ReplenishmentLineInput,
    ReplenishmentProductNotFoundError,
    ReplenishmentService,
    ReplenishmentStateError,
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
    MovementType,
    ReplenishmentReceipt,
    ReplenishmentStatus,
    StockMovement,
)

FIXED_TODAY = date(2026, 12, 3)
FIXED_UTC_NOW = datetime(2026, 12, 3, 21, 0, 0, tzinfo=UTC)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "replenishment_service_test.sqlite3"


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
) -> tuple[CatalogService, StockService, ReplenishmentService]:
    catalog = CatalogService(engine)
    stock = StockService(
        engine,
        today_provider=lambda: FIXED_TODAY,
        utc_now_provider=lambda: now,
    )
    repl = ReplenishmentService(engine, stock, utc_now_provider=lambda: now)
    return catalog, stock, repl


def _seed_product_with_lots(
    catalog: CatalogService,
    *,
    name: str = "Dipirona",
    base_unit: str = "comprimido",
    lot_count: int = 2,
    lot_prefix: str = "L-REP",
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
    lots: list[int] = []
    for idx in range(1, lot_count + 1):
        lot = catalog.create_lot(
            CreateLotRequest(
                product_id=product.id,
                lot_code=f"{lot_prefix}-{idx:03d}",
                manufacturer="Lab Fictício",
                expiry_date=date(2027, 8, idx),
                expiry_status=ExpiryStatus.CONFIRMED,
            )
        )
        lots.append(lot.id)
    return product.id, lots


# ---------------------------------------------------------------------------
# 1 - 7, 33. Creation, validation, idempotency, forwarding, drafts excluded
# ---------------------------------------------------------------------------


def test_create_forward_idempotency_utc_and_drafts_excluded_from_pending(
    db_engine: Engine,
) -> None:
    catalog, _, repl = _make_services(db_engine)
    p1, _ = _seed_product_with_lots(catalog, name="Med A", lot_prefix="LA")
    p2, _ = _seed_product_with_lots(catalog, name="Med B", lot_prefix="LB")

    req = CreateReplenishmentRequest(
        operation_key="rep-create-1",
        actor_id=1,
        document_reference="OF-2026-01",
        lines=[
            ReplenishmentLineInput(
                product_id=p1,
                requested_quantity=100,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            ),
            ReplenishmentLineInput(
                product_id=p2,
                requested_quantity=50,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            ),
        ],
    )
    created = repl.create_request(req)
    assert created == repl.get_request(created.id)
    assert created.status == ReplenishmentStatus.DRAFT
    assert created.persisted_status == ReplenishmentStatus.DRAFT
    assert created.created_at == FIXED_UTC_NOW
    assert created.created_at.tzinfo == UTC
    assert len(created.lines) == 2

    # Drafts must NOT count in pending quantity.
    assert repl.get_pending_quantity(p1) == 0
    assert repl.get_pending_quantity(p2) == 0

    # Idempotent replay with reordered lines returns original snapshot.
    replayed = repl.create_request(
        CreateReplenishmentRequest(
            operation_key="rep-create-1",
            actor_id=1,
            document_reference="OF-2026-01",
            lines=[
                ReplenishmentLineInput(
                product_id=p2,
                requested_quantity=50,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            ),
                ReplenishmentLineInput(
                product_id=p1,
                requested_quantity=100,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            ),
            ],
        )
    )
    assert replayed == created

    # Conflicting content with same operation_key -> conflict.
    with pytest.raises(ReplenishmentConflictError):
        repl.create_request(
            CreateReplenishmentRequest(
                operation_key="rep-create-1",
                actor_id=1,
                document_reference="OF-2026-01",
                lines=[ReplenishmentLineInput(
                product_id=p1,
                requested_quantity=120,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            )],
            )
        )

    # Forward request and verify idempotent forward replay.
    fwd = repl.forward_request(ForwardReplenishmentRequest(request_id=created.id, actor_id=2))
    assert fwd.status == ReplenishmentStatus.FORWARDED
    assert fwd.forwarded_by_id == 2
    assert fwd.forwarded_at == FIXED_UTC_NOW
    assert (
        repl.forward_request(ForwardReplenishmentRequest(request_id=created.id, actor_id=2)) == fwd
    )
    assert repl.get_pending_quantity(p1) == 100
    assert repl.get_pending_quantity(p2) == 50

    # Forwarding again with a different actor -> conflict.
    with pytest.raises(ReplenishmentConflictError):
        repl.forward_request(ForwardReplenishmentRequest(request_id=created.id, actor_id=3))


def test_create_and_forward_reject_invalid_inputs_inactive_and_unit_mismatch(
    db_engine: Engine,
) -> None:
    catalog, _, repl = _make_services(db_engine)
    p1, _ = _seed_product_with_lots(catalog, name="Med Ativo", base_unit="comprimido")
    p_inactive, _ = _seed_product_with_lots(catalog, name="Med Inativo", lot_prefix="LIN")
    catalog.update_product_operational_params(
        UpdateProductOperationalParamsRequest(product_id=p_inactive, active=False)
    )

    with pytest.raises(InvalidReplenishmentError):
        repl.create_request(
            CreateReplenishmentRequest(operation_key="r-empty", actor_id=1, lines=[])
        )

    with pytest.raises(InvalidReplenishmentError):
        repl.create_request(
            CreateReplenishmentRequest(
                operation_key="r-dup",
                actor_id=1,
                lines=[
                    ReplenishmentLineInput(
                product_id=p1,
                requested_quantity=10,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            ),
                    ReplenishmentLineInput(
                product_id=p1,
                requested_quantity=20,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            ),
                ],
            )
        )

    for bad_qty in (0, -5, True, False, 1.5, SQLITE_INT64_MAX + 1):
        with pytest.raises(InvalidReplenishmentError):
            repl.create_request(
                CreateReplenishmentRequest(
                    operation_key=f"r-bad-{bad_qty}",
                    actor_id=1,
                    lines=[
                        ReplenishmentLineInput(
                            product_id=p1,
                            requested_quantity=bad_qty,  # type: ignore[arg-type]
                            expected_base_unit="comprimido",
                            expected_product_revision=0,
                        )
                    ],
                )
            )

    with pytest.raises(ReplenishmentProductNotFoundError):
        repl.create_request(
            CreateReplenishmentRequest(
                operation_key="r-missing-prod",
                actor_id=1,
                lines=[ReplenishmentLineInput(
                product_id=99999,
                requested_quantity=10,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            )],
            )
        )

    with pytest.raises(InvalidReplenishmentError):
        repl.create_request(
            CreateReplenishmentRequest(
                operation_key="r-inactive",
                actor_id=1,
                lines=[ReplenishmentLineInput(
                product_id=p_inactive,
                requested_quantity=10,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            )],
            )
        )

    # Draft whose product base_unit changes before forwarding must be rejected.
    draft = repl.create_request(
        CreateReplenishmentRequest(
            operation_key="r-unit-chg",
            actor_id=1,
            lines=[ReplenishmentLineInput(
                product_id=p1,
                requested_quantity=10,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            )],
        )
    )
    catalog.change_product_base_unit(
        ChangeProductBaseUnitRequest(product_id=p1, new_base_unit="cápsula")
    )
    with pytest.raises(ReplenishmentIntegrityError):
        repl.forward_request(ForwardReplenishmentRequest(request_id=draft.id, actor_id=1))


# ---------------------------------------------------------------------------
# 8 - 16, 23, 25. Partial/full receipts, multi-lot, validations, consumption
# ---------------------------------------------------------------------------


def test_partial_and_full_receipts_multi_lot_audit_and_consumption_independence(
    db_engine: Engine,
) -> None:
    catalog, stock, repl = _make_services(db_engine)
    p1, (lot1a, lot1b) = _seed_product_with_lots(catalog, name="Med A", lot_count=2)
    p2, (lot2a,) = _seed_product_with_lots(
        catalog, name="Med B", lot_count=1, lot_prefix="L-OTHER"
    )

    draft = repl.create_request(
        CreateReplenishmentRequest(
            operation_key="rep-flow-1",
            actor_id=1,
            lines=[ReplenishmentLineInput(
                product_id=p1,
                requested_quantity=100,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            )],
        )
    )
    line_id = draft.lines[0].id

    # Receipt on DRAFT rejected.
    with pytest.raises(ReplenishmentStateError):
        repl.receive_items(
            ReceiveReplenishmentItemsRequest(
                request_line_id=line_id,
                operation_key="rec-draft",
                actor_id=2,
                items=[ReceiveLotInput(
                lot_id=lot1a,
                quantity=10,
                expected_lot_revision=0,
            )],
            )
        )

    repl.forward_request(ForwardReplenishmentRequest(request_id=draft.id, actor_id=1))

    # Lot belonging to another product rejected.
    with pytest.raises(InvalidReplenishmentError):
        repl.receive_items(
            ReceiveReplenishmentItemsRequest(
                request_line_id=line_id,
                operation_key="rec-wrong-prod",
                actor_id=2,
                items=[ReceiveLotInput(
                lot_id=lot2a,
                quantity=10,
                expected_lot_revision=0,
            )],
            )
        )

    # Partial receipt distributed across two lots of p1 (30 + 25 = 55).
    partial = repl.receive_items(
        ReceiveReplenishmentItemsRequest(
            request_line_id=line_id,
            operation_key="rec-part-1",
            actor_id=2,
            document_reference="NF-501",
            items=[
                ReceiveLotInput(
                lot_id=lot1a,
                quantity=30,
                expected_lot_revision=0,
            ),
                ReceiveLotInput(
                lot_id=lot1b,
                quantity=25,
                expected_lot_revision=0,
            ),
            ],
        )
    )
    assert partial.status == ReplenishmentStatus.PARTIALLY_RECEIVED
    assert partial.persisted_status == ReplenishmentStatus.FORWARDED
    assert partial.lines[0].received_quantity == 55
    assert partial.lines[0].pending_quantity == 45
    assert repl.get_pending_quantity(p1) == 45
    assert stock.get_lot_balance(lot1a) == 30
    assert stock.get_lot_balance(lot1b) == 25

    # Verify ledger movement, audit event, and replenishment receipt link.
    receipt_snap = partial.lines[0].receipts[0]
    with Session(db_engine) as session:
        ev = session.scalar(
            select(AuditEvent).where(AuditEvent.movement_id == receipt_snap.movement_id)
        )
        assert ev is not None
        assert ev.event_type == AuditEventType.STOCK_MOVEMENT_REGISTERED.value
        assert ev.actor_id == 2

    # Excess receipt (46 > 45 pending) rejected.
    with pytest.raises(InvalidReplenishmentError):
        repl.receive_items(
            ReceiveReplenishmentItemsRequest(
                request_line_id=line_id,
                operation_key="rec-excess",
                actor_id=2,
                items=[ReceiveLotInput(
                lot_id=lot1a,
                quantity=46,
                expected_lot_revision=0,
            )],
            )
        )

    # Subsequent consumption does NOT reduce historically received quantity.
    stock.register_movement(
        MovementRequest(
            operation_key="op-consume-after-rec",
            movement_type=MovementType.INTERNAL_CONSUMPTION,
            actor_id=3,
            items=[MovementItemInput(
                lot_id=lot1a,
                quantity_delta=-20,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )
    assert stock.get_lot_balance(lot1a) == 10
    assert repl.get_request(draft.id).lines[0].received_quantity == 55
    assert repl.get_pending_quantity(p1) == 45

    # Unlinked external RECEIPT does NOT reduce pending quantity either.
    stock.register_movement(
        MovementRequest(
            operation_key="op-extra-unlinked",
            movement_type=MovementType.RECEIPT,
            actor_id=2,
            items=[MovementItemInput(
                lot_id=lot1a,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )
    assert repl.get_pending_quantity(p1) == 45

    # Complete remaining 45 units -> FULLY_RECEIVED.
    full = repl.receive_items(
        ReceiveReplenishmentItemsRequest(
            request_line_id=line_id,
            operation_key="rec-part-2",
            actor_id=2,
            items=[ReceiveLotInput(
                lot_id=lot1b,
                quantity=45,
                expected_lot_revision=0,
            )],
        )
    )
    assert full.status == ReplenishmentStatus.FULLY_RECEIVED
    assert full.lines[0].received_quantity == 100
    assert full.lines[0].pending_quantity == 0
    assert repl.get_pending_quantity(p1) == 0

    # Multiple forwarded requests sum pending quantities cleanly.
    r2 = repl.create_request(
        CreateReplenishmentRequest(
            operation_key="rep-multi-2",
            actor_id=1,
            lines=[ReplenishmentLineInput(
                product_id=p1,
                requested_quantity=30,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            )],
        )
    )
    r3 = repl.create_request(
        CreateReplenishmentRequest(
            operation_key="rep-multi-3",
            actor_id=1,
            lines=[ReplenishmentLineInput(
                product_id=p1,
                requested_quantity=20,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            )],
        )
    )
    repl.forward_request(ForwardReplenishmentRequest(request_id=r2.id, actor_id=1))
    repl.forward_request(ForwardReplenishmentRequest(request_id=r3.id, actor_id=1))
    assert repl.get_pending_quantity(p1) == 50
    assert p2 != p1


def test_receive_rejects_incompatible_base_unit(db_engine: Engine) -> None:
    catalog, _, repl = _make_services(db_engine)
    p1, (lot1,) = _seed_product_with_lots(catalog, base_unit="comprimido", lot_count=1)
    req = repl.create_request(
        CreateReplenishmentRequest(
            operation_key="rep-unit-rec",
            actor_id=1,
            lines=[ReplenishmentLineInput(
                product_id=p1,
                requested_quantity=20,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            )],
        )
    )
    repl.forward_request(ForwardReplenishmentRequest(request_id=req.id, actor_id=1))
    catalog.change_product_base_unit(
        ChangeProductBaseUnitRequest(product_id=p1, new_base_unit="cápsula")
    )

    with pytest.raises(ReplenishmentIntegrityError):
        repl.receive_items(
            ReceiveReplenishmentItemsRequest(
                request_line_id=req.lines[0].id,
                operation_key="rec-unit-bad",
                actor_id=2,
                items=[ReceiveLotInput(
                lot_id=lot1,
                quantity=5,
                expected_lot_revision=0,
            )],
            )
        )
    with pytest.raises(ReplenishmentIntegrityError):
        repl.get_pending_quantity(p1)


# ---------------------------------------------------------------------------
# 14, 17 - 22, 24, 31. Idempotency, reversals, cancellation, integrity errors
# ---------------------------------------------------------------------------


def test_idempotent_receipt_replays_reversals_cancellation_and_integrity_checks(
    db_engine: Engine,
) -> None:
    catalog, stock, repl = _make_services(db_engine)
    p1, (lot1,) = _seed_product_with_lots(catalog, lot_count=1)

    req = repl.create_request(
        CreateReplenishmentRequest(
            operation_key="rep-rev-1",
            actor_id=1,
            lines=[ReplenishmentLineInput(
                product_id=p1,
                requested_quantity=40,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            )],
        )
    )
    repl.forward_request(ForwardReplenishmentRequest(request_id=req.id, actor_id=1))
    line_id = req.lines[0].id

    # External movement key collision rejected.
    stock.register_movement(
        MovementRequest(
            operation_key="ext-key-1",
            movement_type=MovementType.RECEIPT,
            actor_id=2,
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
    with pytest.raises(ReplenishmentConflictError):
        repl.receive_items(
            ReceiveReplenishmentItemsRequest(
                request_line_id=line_id,
                operation_key="ext-key-1",
                actor_id=2,
                items=[ReceiveLotInput(
                lot_id=lot1,
                quantity=5,
                expected_lot_revision=0,
            )],
            )
        )

    # Full receipt (40 units) + idempotent replay after full receipt.
    rec_req = ReceiveReplenishmentItemsRequest(
        request_line_id=line_id,
        operation_key="rec-full-40",
        actor_id=2,
        items=[ReceiveLotInput(
                lot_id=lot1,
                quantity=40,
                expected_lot_revision=0,
            )],
    )
    full = repl.receive_items(rec_req)
    assert full.status == ReplenishmentStatus.FULLY_RECEIVED
    assert repl.receive_items(rec_req) == full
    assert stock.get_lot_balance(lot1) == 45

    # Cannot cancel FULLY_RECEIVED request.
    with pytest.raises(ReplenishmentStateError):
        repl.cancel_request(
            CancelReplenishmentRequest(request_id=req.id, actor_id=1, reason="Já recebida")
        )

    # Reversing the receipt reopens pending quantity and transitions back to FORWARDED.
    rec_mov_id = full.lines[0].receipts[0].movement_id
    stock.reverse_movement(
        ReversalRequest(
            operation_key="rev-rec-40",
            original_movement_id=rec_mov_id,
            actor_id=1,
            reason="Lote recebido incorretamente",
        )
    )
    reopened = repl.get_request(req.id)
    assert reopened.status == ReplenishmentStatus.FORWARDED
    assert reopened.lines[0].received_quantity == 0
    assert reopened.lines[0].pending_quantity == 40
    assert reopened.lines[0].receipts[0].reversed is True
    assert repl.get_pending_quantity(p1) == 40

    # Replay of reversed receipt must NOT create a new inflow!
    assert repl.receive_items(rec_req) == reopened
    assert stock.get_lot_balance(lot1) == 5

    # Receive 15 units, then cancel remaining 25.
    part_req = ReceiveReplenishmentItemsRequest(
        request_line_id=line_id,
        operation_key="rec-part-15",
        actor_id=2,
        items=[ReceiveLotInput(
                lot_id=lot1,
                quantity=15,
                expected_lot_revision=0,
            )],
    )
    part = repl.receive_items(part_req)
    assert part.status == ReplenishmentStatus.PARTIALLY_RECEIVED

    cancelled = repl.cancel_request(
        CancelReplenishmentRequest(
            request_id=req.id, actor_id=1, reason="Restante não será fornecido"
        )
    )
    assert cancelled.status == ReplenishmentStatus.CANCELLED
    assert cancelled.lines[0].requested_quantity == 40
    assert cancelled.lines[0].received_quantity == 15
    assert cancelled.lines[0].unfulfilled_quantity == 25
    assert cancelled.lines[0].pending_quantity == 0
    assert repl.get_pending_quantity(p1) == 0

    # New receipt after cancellation is rejected.
    with pytest.raises(ReplenishmentStateError):
        repl.receive_items(
            ReceiveReplenishmentItemsRequest(
                request_line_id=line_id,
                operation_key="rec-after-cancel",
                actor_id=2,
                items=[ReceiveLotInput(
                lot_id=lot1,
                quantity=5,
                expected_lot_revision=0,
            )],
            )
        )

    # Idempotent replay of prior receipt still succeeds after cancellation.
    assert repl.receive_items(part_req) == cancelled

    # Reversing receipt on a CANCELLED request does NOT reopen it.
    part_mov_id = part.lines[0].receipts[1].movement_id
    stock.reverse_movement(
        ReversalRequest(
            operation_key="rev-part-15",
            original_movement_id=part_mov_id,
            actor_id=1,
            reason="Estorno após cancelamento",
        )
    )
    after_cancel_rev = repl.get_request(req.id)
    assert after_cancel_rev.status == ReplenishmentStatus.CANCELLED
    assert after_cancel_rev.lines[0].received_quantity == 0
    assert after_cancel_rev.lines[0].pending_quantity == 0
    assert repl.get_pending_quantity(p1) == 0

    # Tampering audit event causes replay to fail with ReplenishmentIntegrityError.
    with db_engine.begin() as conn:
        conn.execute(
            text("DELETE FROM audit_events WHERE movement_id = :mid"),
            {"mid": part_mov_id},
        )
    with pytest.raises(ReplenishmentIntegrityError):
        repl.receive_items(part_req)


# ---------------------------------------------------------------------------
# 26, 27, 28. Rollback on receipt link failure, audit failure, commit lock
# ---------------------------------------------------------------------------


def test_rollback_on_receipt_link_failure_and_audit_failure(db_engine: Engine) -> None:
    catalog, stock, repl = _make_services(db_engine)
    p1, (lot1,) = _seed_product_with_lots(catalog, lot_count=1)
    req = repl.create_request(
        CreateReplenishmentRequest(
            operation_key="rep-rb",
            actor_id=1,
            lines=[ReplenishmentLineInput(
                product_id=p1,
                requested_quantity=20,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            )],
        )
    )
    repl.forward_request(ForwardReplenishmentRequest(request_id=req.id, actor_id=1))
    line_id = req.lines[0].id

    # Fail on ReplenishmentReceipt insert (AFTER StockMovement + AuditEvent flushed).
    def _fail_receipt_link(
        _c: Any, _cur: Any, stmt: str, _p: Any, _ctx: Any, _em: bool
    ) -> None:
        if "INSERT INTO replenishment_receipts" in stmt:
            raise RuntimeError("simulated link failure")

    event.listen(db_engine, "before_cursor_execute", _fail_receipt_link)
    try:
        with pytest.raises(RuntimeError, match="simulated link failure"):
            repl.receive_items(
                ReceiveReplenishmentItemsRequest(
                    request_line_id=line_id,
                    operation_key="rec-rb-link",
                    actor_id=2,
                    items=[ReceiveLotInput(
                lot_id=lot1,
                quantity=10,
                expected_lot_revision=0,
            )],
                )
            )
    finally:
        event.remove(db_engine, "before_cursor_execute", _fail_receipt_link)

    assert stock.get_lot_balance(lot1) == 0
    with Session(db_engine) as session:
        assert session.scalar(select(func.count(StockMovement.id))) == 0
        assert session.scalar(select(func.count(AuditEvent.id))) == 0
        assert session.scalar(select(func.count(ReplenishmentReceipt.id))) == 0

    # Fail on AuditEvent insert.
    def _fail_audit(_c: Any, _cur: Any, stmt: str, _p: Any, _ctx: Any, _em: bool) -> None:
        if "INSERT INTO audit_events" in stmt:
            raise RuntimeError("simulated audit failure")

    event.listen(db_engine, "before_cursor_execute", _fail_audit)
    try:
        with pytest.raises(RuntimeError, match="simulated audit failure"):
            repl.receive_items(
                ReceiveReplenishmentItemsRequest(
                    request_line_id=line_id,
                    operation_key="rec-rb-audit",
                    actor_id=2,
                    items=[ReceiveLotInput(
                lot_id=lot1,
                quantity=10,
                expected_lot_revision=0,
            )],
                )
            )
    finally:
        event.remove(db_engine, "before_cursor_execute", _fail_audit)

    assert stock.get_lot_balance(lot1) == 0
    with Session(db_engine) as session:
        assert session.scalar(select(func.count(StockMovement.id))) == 0
        assert session.scalar(select(func.count(AuditEvent.id))) == 0
        assert session.scalar(select(func.count(ReplenishmentReceipt.id))) == 0


def test_rollback_on_commit_lock_failure_during_receipt(db_path: Path) -> None:
    reader_engine = create_database_engine(db_path)
    writer_engine = create_database_engine(db_path)
    Base.metadata.create_all(reader_engine)
    try:
        catalog, stock, repl_r = _make_services(reader_engine)
        p1, (lot1,) = _seed_product_with_lots(catalog, lot_count=1)
        req = repl_r.create_request(
            CreateReplenishmentRequest(
                operation_key="rep-cm-lock",
                actor_id=1,
                lines=[ReplenishmentLineInput(
                product_id=p1,
                requested_quantity=10,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            )],
            )
        )
        repl_r.forward_request(ForwardReplenishmentRequest(request_id=req.id, actor_id=1))

        @event.listens_for(writer_engine, "connect")
        def _short_timeout(dbapi_connection: Any, _record: Any) -> None:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA busy_timeout = 50")
            finally:
                cursor.close()

        writer_engine.dispose()
        _, _, repl_w = _make_services(writer_engine)

        with reader_engine.connect() as reader_conn, reader_conn.begin():
            reader_conn.execute(text("SELECT COUNT(*) FROM replenishment_receipts")).scalar_one()
            with pytest.raises(ReplenishmentDatabaseLockedError):
                repl_w.receive_items(
                    ReceiveReplenishmentItemsRequest(
                        request_line_id=req.lines[0].id,
                        operation_key="rec-cm-lock",
                        actor_id=2,
                        items=[ReceiveLotInput(
                lot_id=lot1,
                quantity=5,
                expected_lot_revision=0,
            )],
                    )
                )

        assert stock.get_lot_balance(lot1) == 0
        assert repl_r.get_pending_quantity(p1) == 10
    finally:
        reader_engine.dispose()
        writer_engine.dispose()


# ---------------------------------------------------------------------------
# 29 & 30. Deterministic concurrency: over-receipt & receipt vs cancellation
# ---------------------------------------------------------------------------


def test_concurrent_receipts_cannot_exceed_requested_quantity(db_path: Path) -> None:
    engine1 = create_database_engine(db_path)
    engine2 = create_database_engine(db_path)
    Base.metadata.create_all(engine1)
    try:
        catalog1, stock1, repl1 = _make_services(engine1)
        _, _, repl2 = _make_services(engine2)
        p1, (lot1,) = _seed_product_with_lots(catalog1, lot_count=1)
        req = repl1.create_request(
            CreateReplenishmentRequest(
                operation_key="rep-conc-over",
                actor_id=1,
                lines=[ReplenishmentLineInput(
                product_id=p1,
                requested_quantity=10,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            )],
            )
        )
        repl1.forward_request(ForwardReplenishmentRequest(request_id=req.id, actor_id=1))
        line_id = req.lines[0].id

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

        res1: list[object] = []
        res2: list[object] = []

        def _w1() -> None:
            try:
                res1.append(
                    repl1.receive_items(
                        ReceiveReplenishmentItemsRequest(
                            request_line_id=line_id,
                            operation_key="rec-conc-1",
                            actor_id=2,
                            items=[ReceiveLotInput(
                lot_id=lot1,
                quantity=8,
                expected_lot_revision=0,
            )],
                        )
                    )
                )
            except Exception as exc:  # noqa: BLE001
                res1.append(exc)

        def _w2() -> None:
            assert tx1_acquired.wait(timeout=3.0)
            try:
                res2.append(
                    repl2.receive_items(
                        ReceiveReplenishmentItemsRequest(
                            request_line_id=line_id,
                            operation_key="rec-conc-2",
                            actor_id=3,
                            items=[ReceiveLotInput(
                lot_id=lot1,
                quantity=8,
                expected_lot_revision=0,
            )],
                        )
                    )
                )
            except Exception as exc:  # noqa: BLE001
                res2.append(exc)

        t1 = threading.Thread(target=_w1)
        t2 = threading.Thread(target=_w2)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        assert not isinstance(res1[0], Exception)
        assert isinstance(res2[0], InvalidReplenishmentError)
        assert stock1.get_lot_balance(lot1) == 8
        assert repl1.get_pending_quantity(p1) == 2
    finally:
        engine1.dispose()
        engine2.dispose()


def test_concurrent_cancellation_blocks_stale_receipt(db_path: Path) -> None:
    engine1 = create_database_engine(db_path)
    engine2 = create_database_engine(db_path)
    Base.metadata.create_all(engine1)
    try:
        catalog1, stock1, repl1 = _make_services(engine1)
        _, _, repl2 = _make_services(engine2)
        p1, (lot1,) = _seed_product_with_lots(catalog1, lot_count=1)
        req = repl1.create_request(
            CreateReplenishmentRequest(
                operation_key="rep-conc-can",
                actor_id=1,
                lines=[ReplenishmentLineInput(
                product_id=p1,
                requested_quantity=10,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            )],
            )
        )
        repl1.forward_request(ForwardReplenishmentRequest(request_id=req.id, actor_id=1))
        line_id = req.lines[0].id

        cancel_acquired = threading.Event()
        rec_attempting = threading.Event()
        hooks = {"c": True, "r": True}

        def _e1_after(_c: Any, _cur: Any, stmt: str, _p: Any, _ctx: Any, _em: bool) -> None:
            if hooks["c"] and stmt.strip().upper() == "BEGIN IMMEDIATE":
                hooks["c"] = False
                cancel_acquired.set()
                assert rec_attempting.wait(timeout=3.0)

        def _e2_before(_c: Any, _cur: Any, stmt: str, _p: Any, _ctx: Any, _em: bool) -> None:
            if hooks["r"] and stmt.strip().upper() == "BEGIN IMMEDIATE":
                hooks["r"] = False
                rec_attempting.set()

        event.listen(engine1, "after_cursor_execute", _e1_after)
        event.listen(engine2, "before_cursor_execute", _e2_before)

        c_res: list[object] = []
        r_res: list[object] = []

        def _cancel_w() -> None:
            try:
                c_res.append(
                    repl1.cancel_request(
                        CancelReplenishmentRequest(
                            request_id=req.id, actor_id=1, reason="Cancelamento concorrente"
                        )
                    )
                )
            except Exception as exc:  # noqa: BLE001
                c_res.append(exc)

        def _rec_w() -> None:
            assert cancel_acquired.wait(timeout=3.0)
            try:
                r_res.append(
                    repl2.receive_items(
                        ReceiveReplenishmentItemsRequest(
                            request_line_id=line_id,
                            operation_key="rec-after-conc-cancel",
                            actor_id=2,
                            items=[ReceiveLotInput(
                lot_id=lot1,
                quantity=5,
                expected_lot_revision=0,
            )],
                        )
                    )
                )
            except Exception as exc:  # noqa: BLE001
                r_res.append(exc)

        t1 = threading.Thread(target=_cancel_w)
        t2 = threading.Thread(target=_rec_w)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        assert not isinstance(c_res[0], Exception)
        assert isinstance(r_res[0], ReplenishmentStateError)
        assert stock1.get_lot_balance(lot1) == 0
        assert repl1.get_request(req.id).status == ReplenishmentStatus.CANCELLED
    finally:
        engine1.dispose()
        engine2.dispose()


# ---------------------------------------------------------------------------
# 32 & 34. Isolated relational constraints & non-interference with inventory
# ---------------------------------------------------------------------------


def test_relational_constraints_and_non_interference_with_inventory(db_engine: Engine) -> None:
    catalog, stock, repl = _make_services(db_engine)
    inv_service = InventoryService(db_engine, stock, utc_now_provider=lambda: FIXED_UTC_NOW)
    p1, (lot1,) = _seed_product_with_lots(catalog, lot_count=1)

    req = repl.create_request(
        CreateReplenishmentRequest(
            operation_key="rep-sql-1",
            actor_id=1,
            lines=[ReplenishmentLineInput(
                product_id=p1,
                requested_quantity=10,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            )],
        )
    )

    # Persisting derived status directly in SQLite must fail CHECK.
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO replenishment_requests "
                "(operation_key, status, created_by_id, created_at) "
                "VALUES ('bad-derived', 'FULLY_RECEIVED', 1, :ts)"
            ),
            {"ts": FIXED_UTC_NOW.isoformat()},
        )

    # Duplicate product on same request must fail UNIQUE.
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO replenishment_lines "
                "(request_id, product_id, expected_base_unit, expected_product_revision, "
                "requested_quantity) "
                "VALUES (:rid, :pid, 'comprimido', 0, 5)"
            ),
            {"rid": req.id, "pid": p1},
        )

    # Non-positive requested_quantity must fail CHECK.
    p2, _ = _seed_product_with_lots(catalog, name="Med Zero", lot_count=1, lot_prefix="LZ")
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO replenishment_lines "
                "(request_id, product_id, expected_base_unit, expected_product_revision, "
                "requested_quantity) "
                "VALUES (:rid, :pid, 'comprimido', 0, 0)"
            ),
            {"rid": req.id, "pid": p2},
        )

    # ON DELETE RESTRICT on replenishment_requests referenced by lines.
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text("DELETE FROM replenishment_requests WHERE id = :rid"),
            {"rid": req.id},
        )

    # Normal inventory flow works seamlessly alongside replenishment receipts.
    repl.forward_request(ForwardReplenishmentRequest(request_id=req.id, actor_id=1))
    repl.receive_items(
        ReceiveReplenishmentItemsRequest(
            request_line_id=req.lines[0].id,
            operation_key="rec-inv-ok",
            actor_id=2,
            items=[ReceiveLotInput(
                lot_id=lot1,
                quantity=10,
                expected_lot_revision=0,
            )],
        )
    )
    inv = inv_service.open_inventory(
        OpenInventoryRequest(operation_key="inv-after-rep", actor_id=1, lot_ids=[lot1])
    )
    counted = inv_service.record_count(
        RecordCountRequest(inventory_id=inv.id, lot_id=lot1, counted_quantity=10, actor_id=2)
    )
    approved = inv_service.approve_inventory(
        ApproveInventoryRequest(
            inventory_id=inv.id,
            actor_id=1,
            reason="Conferência após reposição",
            expected_count_revision=counted.count_revision,
        )
    )
    assert approved.lines[0].expected_quantity == 10
    assert repl.get_request(req.id).status == ReplenishmentStatus.FULLY_RECEIVED


# ---------------------------------------------------------------------------
# FC-017 & FC-018 regression tests
# ---------------------------------------------------------------------------


def test_fc017_rejects_receipt_linked_to_wrong_product_active_and_reversed(
    db_engine: Engine,
) -> None:
    catalog, stock, repl = _make_services(db_engine)
    p_a, _ = _seed_product_with_lots(catalog, name="Produto A", lot_count=1, lot_prefix="LA")
    p_b, (lot_b,) = _seed_product_with_lots(
        catalog, name="Produto B", lot_count=1, lot_prefix="LB"
    )

    req_a = repl.create_request(
        CreateReplenishmentRequest(
            operation_key="rep-fc017-a",
            actor_id=1,
            lines=[ReplenishmentLineInput(
                product_id=p_a,
                requested_quantity=10,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            )],
        )
    )
    repl.forward_request(ForwardReplenishmentRequest(request_id=req_a.id, actor_id=1))
    line_a_id = req_a.lines[0].id

    # Register normal RECEIPT for product B, then link it directly to product A's line via SQL.
    mov_b_id = stock.register_movement(
        MovementRequest(
            operation_key="op-fc017-b",
            movement_type=MovementType.RECEIPT,
            actor_id=2,
            items=[MovementItemInput(
                lot_id=lot_b,
                quantity_delta=10,
                expected_product_id=p_b,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )
    with db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO replenishment_receipts (request_line_id, movement_id) "
                "VALUES (:lid, :mid)"
            ),
            {"lid": line_a_id, "mid": mov_b_id},
        )

    with pytest.raises(ReplenishmentIntegrityError):
        repl.get_request(req_a.id)

    with pytest.raises(ReplenishmentIntegrityError):
        repl.get_pending_quantity(p_a)

    # Replay of the mismatched receipt must fail with ReplenishmentIntegrityError.
    with pytest.raises(ReplenishmentIntegrityError):
        repl.receive_items(
            ReceiveReplenishmentItemsRequest(
                request_line_id=line_a_id,
                operation_key="op-fc017-b",
                actor_id=2,
                items=[ReceiveLotInput(
                lot_id=lot_b,
                quantity=10,
                expected_lot_revision=0,
            )],
            )
        )

    # Even after full reversal of mov_b_id, the mismatched link must still be rejected.
    stock.reverse_movement(
        ReversalRequest(
            operation_key="rev-fc017-b",
            original_movement_id=mov_b_id,
            actor_id=1,
            reason="Estorno do recebimento incorreto",
        )
    )
    with pytest.raises(ReplenishmentIntegrityError):
        repl.get_request(req_a.id)
    with pytest.raises(ReplenishmentIntegrityError):
        repl.get_pending_quantity(p_a)

    # Stock balance, movements, and audit events remain intact.
    assert stock.get_lot_balance(lot_b) == 0
    with Session(db_engine) as session:
        assert session.scalar(select(func.count(StockMovement.id))) == 2
        assert session.scalar(select(func.count(AuditEvent.id))) == 2


def test_fc018_rejects_forwarded_request_without_lines_and_forward_replay(
    db_engine: Engine,
) -> None:
    catalog, _, repl = _make_services(db_engine)
    p1, _ = _seed_product_with_lots(catalog, lot_count=1)

    req = repl.create_request(
        CreateReplenishmentRequest(
            operation_key="rep-fc018-nolines",
            actor_id=1,
            lines=[ReplenishmentLineInput(
                product_id=p1,
                requested_quantity=10,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            )],
        )
    )
    repl.forward_request(ForwardReplenishmentRequest(request_id=req.id, actor_id=2))

    with db_engine.begin() as conn:
        conn.execute(
            text("DELETE FROM replenishment_lines WHERE request_id = :rid"),
            {"rid": req.id},
        )

    with pytest.raises(ReplenishmentIntegrityError):
        repl.get_request(req.id)

    with pytest.raises(ReplenishmentIntegrityError):
        repl.forward_request(ForwardReplenishmentRequest(request_id=req.id, actor_id=2))


def test_fc018_rejects_draft_or_unforwarded_cancelled_with_linked_receipts(
    db_engine: Engine,
) -> None:
    catalog, stock, repl = _make_services(db_engine)
    p1, (lot1,) = _seed_product_with_lots(catalog, lot_count=1)

    # Case 1: DRAFT with linked receipt (active and reversed)
    draft = repl.create_request(
        CreateReplenishmentRequest(
            operation_key="rep-fc018-draft",
            actor_id=1,
            lines=[ReplenishmentLineInput(
                product_id=p1,
                requested_quantity=10,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            )],
        )
    )
    mov_id = stock.register_movement(
        MovementRequest(
            operation_key="op-fc018-mov",
            movement_type=MovementType.RECEIPT,
            actor_id=2,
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
    with db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO replenishment_receipts (request_line_id, movement_id) "
                "VALUES (:lid, :mid)"
            ),
            {"lid": draft.lines[0].id, "mid": mov_id},
        )

    with pytest.raises(ReplenishmentIntegrityError):
        repl.get_request(draft.id)
    with pytest.raises(ReplenishmentIntegrityError):
        repl.forward_request(ForwardReplenishmentRequest(request_id=draft.id, actor_id=1))

    # Even if reversed, a DRAFT with a linked receipt remains inconsistent.
    stock.reverse_movement(
        ReversalRequest(
            operation_key="rev-fc018-mov",
            original_movement_id=mov_id,
            actor_id=1,
            reason="Estorno em rascunho inconsistente",
        )
    )
    with pytest.raises(ReplenishmentIntegrityError):
        repl.forward_request(ForwardReplenishmentRequest(request_id=draft.id, actor_id=1))

    # Case 2: CANCELLED without prior forwarding, with linked receipt
    cancelled_draft = repl.create_request(
        CreateReplenishmentRequest(
            operation_key="rep-fc018-can",
            actor_id=1,
            lines=[ReplenishmentLineInput(
                product_id=p1,
                requested_quantity=10,
                expected_base_unit="comprimido",
                expected_product_revision=0,
            )],
        )
    )
    repl.cancel_request(
        CancelReplenishmentRequest(
            request_id=cancelled_draft.id, actor_id=1, reason="Cancelamento de rascunho"
        )
    )
    mov2_id = stock.register_movement(
        MovementRequest(
            operation_key="op-fc018-mov2",
            movement_type=MovementType.RECEIPT,
            actor_id=2,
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
    with db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO replenishment_receipts (request_line_id, movement_id) "
                "VALUES (:lid, :mid)"
            ),
            {"lid": cancelled_draft.lines[0].id, "mid": mov2_id},
        )

    with pytest.raises(ReplenishmentIntegrityError):
        repl.get_request(cancelled_draft.id)

    # Stock balance, movements, and audit events are preserved untouched.
    assert stock.get_lot_balance(lot1) == 3
    with Session(db_engine) as session:
        assert session.scalar(select(func.count(StockMovement.id))) == 3
        assert session.scalar(select(func.count(AuditEvent.id))) == 3
