import threading
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, event, func, select, text
from sqlalchemy.orm import Session

from farmacaps.application.stock_service import (
    SQLITE_INT64_MAX,
    SQLITE_INT64_MIN,
    DatabaseLockedError,
    IdempotencyConflictError,
    IneligibleLotError,
    InsufficientStockError,
    InvalidMovementError,
    InvalidReversalError,
    LotNotFoundError,
    MovementItemInput,
    MovementRequest,
    ReversalRequest,
    StockService,
)
from farmacaps.infrastructure.database import create_database_engine
from farmacaps.infrastructure.models import (
    Base,
    ExpiryStatus,
    Lot,
    MovementType,
    Product,
    StockMovement,
    StockMovementItem,
)

FIXED_TODAY = date(2026, 12, 3)
FIXED_UTC_NOW = datetime(2026, 12, 3, 15, 30, tzinfo=UTC)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "stock_service_test.sqlite3"


@pytest.fixture
def db_engine(db_path: Path) -> Iterator[Engine]:
    engine = create_database_engine(db_path)
    Base.metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def _make_service(
    engine: Engine,
    *,
    today: date = FIXED_TODAY,
    now_utc: datetime = FIXED_UTC_NOW,
) -> StockService:
    return StockService(
        engine,
        today_provider=lambda: today,
        utc_now_provider=lambda: now_utc,
    )


def _seed_product_and_lot(
    engine: Engine,
    *,
    name: str = "Dipirona",
    active: bool = True,
    expiry_required: bool = True,
    lot_code: str | None = "L-001",
    manufacturer: str | None = "Lab Fictício",
    expiry_date: date | None = date(2027, 6, 30),
    expiry_status: ExpiryStatus = ExpiryStatus.CONFIRMED,
) -> tuple[int, int]:
    with Session(engine) as session, session.begin():
        product = Product(
            name=name,
            strength="500 mg",
            presentation="Comprimido",
            category="Medicamentos",
            base_unit="comprimido",
            expiry_required=expiry_required,
            controlled_flag=False,
            active=active,
        )
        session.add(product)
        session.flush()

        lot = Lot(
            product_id=product.id,
            lot_code=lot_code,
            manufacturer=manufacturer,
            expiry_date=expiry_date,
            expiry_status=expiry_status.value,
        )
        session.add(lot)
        session.flush()
        return product.id, lot.id


def _seed_lot_for_product(
    engine: Engine,
    product_id: int,
    *,
    lot_code: str | None = "L-002",
    manufacturer: str | None = "Lab Fictício",
    expiry_date: date | None = date(2027, 12, 31),
    expiry_status: ExpiryStatus = ExpiryStatus.CONFIRMED,
) -> int:
    with Session(engine) as session, session.begin():
        lot = Lot(
            product_id=product_id,
            lot_code=lot_code,
            manufacturer=manufacturer,
            expiry_date=expiry_date,
            expiry_status=expiry_status.value,
        )
        session.add(lot)
        session.flush()
        return lot.id


# ---------------------------------------------------------------------------
# Transactional infrastructure
# ---------------------------------------------------------------------------


def test_write_uses_begin_immediate_and_read_uses_begin(db_engine: Engine) -> None:
    _, lot_id = _seed_product_and_lot(db_engine)
    service = _make_service(db_engine)

    begin_statements: list[str] = []

    def _capture_begin(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        normalized = statement.strip().upper()
        if normalized.startswith("BEGIN"):
            begin_statements.append(normalized)

    event.listen(db_engine, "before_cursor_execute", _capture_begin)
    try:
        assert service.get_lot_balance(lot_id) == 0
        service.register_movement(
            MovementRequest(
                operation_key="op-begin-check",
                movement_type=MovementType.RECEIPT,
                actor_id=1,
                items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
            )
        )
    finally:
        event.remove(db_engine, "before_cursor_execute", _capture_begin)

    assert begin_statements == ["BEGIN", "BEGIN IMMEDIATE"]


# ---------------------------------------------------------------------------
# Movements and balances
# ---------------------------------------------------------------------------


def test_valid_inflow_outflow_and_balance_calculation(db_engine: Engine) -> None:
    _, lot_id = _seed_product_and_lot(db_engine)
    service = _make_service(db_engine)

    in_id = service.register_movement(
        MovementRequest(
            operation_key="op-in-1",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            document_reference="NF-100",
            items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=50,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )
    assert service.get_lot_balance(lot_id) == 50

    out_id = service.register_movement(
        MovementRequest(
            operation_key="op-out-1",
            movement_type=MovementType.INTERNAL_CONSUMPTION,
            actor_id=2,
            items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=-12,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )
    assert in_id != out_id
    assert service.get_lot_balance(lot_id) == 38

    with Session(db_engine) as session:
        movement = session.get(StockMovement, in_id)
        assert movement is not None
        assert movement.created_at.replace(tzinfo=UTC) == FIXED_UTC_NOW


def test_existing_lot_without_movements_has_zero_balance(db_engine: Engine) -> None:
    _, lot_id = _seed_product_and_lot(db_engine)
    service = _make_service(db_engine)
    assert service.get_lot_balance(lot_id) == 0


def test_nonexistent_lot_raises_error_for_balance_and_movement(db_engine: Engine) -> None:
    service = _make_service(db_engine)

    with pytest.raises(LotNotFoundError):
        service.get_lot_balance(99999)

    with pytest.raises(LotNotFoundError):
        service.register_movement(
            MovementRequest(
                operation_key="op-missing-lot",
                movement_type=MovementType.RECEIPT,
                actor_id=1,
                items=[MovementItemInput(
                lot_id=99999,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
            )
        )


def test_rejects_movement_without_items(db_engine: Engine) -> None:
    service = _make_service(db_engine)
    with pytest.raises(InvalidMovementError):
        service.register_movement(
            MovementRequest(
                operation_key="op-empty",
                movement_type=MovementType.RECEIPT,
                actor_id=1,
                items=[],
            )
        )


@pytest.mark.parametrize("bad_delta", [0, 1.5, -2.5, True, False])
def test_rejects_zero_fractional_or_boolean_quantity(
    db_engine: Engine, bad_delta: Any
) -> None:
    _, lot_id = _seed_product_and_lot(db_engine)
    service = _make_service(db_engine)
    with pytest.raises(InvalidMovementError):
        service.register_movement(
            MovementRequest(
                operation_key="op-bad-qty",
                movement_type=MovementType.RECEIPT,
                actor_id=1,
                items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=bad_delta,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
            )
        )


def test_rejects_duplicate_lots_in_same_movement(db_engine: Engine) -> None:
    _, lot_id = _seed_product_and_lot(db_engine)
    service = _make_service(db_engine)
    with pytest.raises(InvalidMovementError):
        service.register_movement(
            MovementRequest(
                operation_key="op-dup-lot",
                movement_type=MovementType.RECEIPT,
                actor_id=1,
                items=[
                    MovementItemInput(
                lot_id=lot_id,
                quantity_delta=5,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
                    MovementItemInput(
                lot_id=lot_id,
                quantity_delta=3,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
                ],
            )
        )


@pytest.mark.parametrize(
    ("movement_type", "delta", "reason"),
    [
        (MovementType.RECEIPT, -5, None),
        (MovementType.INITIAL_INVENTORY, -1, None),
        (MovementType.INTERNAL_CONSUMPTION, 5, None),
        (MovementType.LOSS, 2, "Quebra"),
        (MovementType.REVERSAL, -1, "Tentativa direta"),
        ("UNKNOWN_TYPE", 5, None),
    ],
)
def test_rejects_incompatible_sign_unknown_or_direct_reversal(
    db_engine: Engine, movement_type: Any, delta: int, reason: str | None
) -> None:
    _, lot_id = _seed_product_and_lot(db_engine)
    service = _make_service(db_engine)
    with pytest.raises(InvalidMovementError):
        service.register_movement(
            MovementRequest(
                operation_key="op-bad-sign",
                movement_type=movement_type,
                actor_id=1,
                reason=reason,
                items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=delta,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
            )
        )


def test_rejects_insufficient_stock(db_engine: Engine) -> None:
    _, lot_id = _seed_product_and_lot(db_engine)
    service = _make_service(db_engine)
    service.register_movement(
        MovementRequest(
            operation_key="op-seed-10",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )

    with pytest.raises(InsufficientStockError):
        service.register_movement(
            MovementRequest(
                operation_key="op-overdraw",
                movement_type=MovementType.INTERNAL_CONSUMPTION,
                actor_id=1,
                items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=-11,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
            )
        )

    assert service.get_lot_balance(lot_id) == 10


def test_multi_lot_movement_and_all_or_nothing_validation(db_engine: Engine) -> None:
    product_id, lot1_id = _seed_product_and_lot(db_engine, lot_code="L-001")
    lot2_id = _seed_lot_for_product(db_engine, product_id, lot_code="L-002")
    service = _make_service(db_engine)

    service.register_movement(
        MovementRequest(
            operation_key="op-multi-in",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[
                MovementItemInput(
                lot_id=lot1_id,
                quantity_delta=20,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
                MovementItemInput(
                lot_id=lot2_id,
                quantity_delta=5,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
            ],
        )
    )
    assert service.get_lot_balance(lot1_id) == 20
    assert service.get_lot_balance(lot2_id) == 5

    # Item 1 is valid (-10), item 2 exceeds stock (-6): neither may be persisted.
    with pytest.raises(InsufficientStockError):
        service.register_movement(
            MovementRequest(
                operation_key="op-multi-fail",
                movement_type=MovementType.INTERNAL_CONSUMPTION,
                actor_id=1,
                items=[
                    MovementItemInput(
                lot_id=lot1_id,
                quantity_delta=-10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
                    MovementItemInput(
                lot_id=lot2_id,
                quantity_delta=-6,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
                ],
            )
        )

    assert service.get_lot_balance(lot1_id) == 20
    assert service.get_lot_balance(lot2_id) == 5
    with Session(db_engine) as session:
        count = session.scalar(
            select(func.count(StockMovement.id)).where(
                StockMovement.operation_key == "op-multi-fail"
            )
        )
        assert count == 0


def test_persistence_failure_rolls_back_entire_movement(db_engine: Engine) -> None:
    product_id, lot1_id = _seed_product_and_lot(db_engine, lot_code="L-001")
    lot2_id = _seed_lot_for_product(db_engine, product_id, lot_code="L-002")
    service = _make_service(db_engine)

    insert_item_calls = 0

    def _fail_on_second_item(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        nonlocal insert_item_calls
        if "INSERT INTO stock_movement_items" in statement:
            insert_item_calls += 1
            if insert_item_calls == 2:
                raise RuntimeError("simulated persistence failure")

    event.listen(db_engine, "before_cursor_execute", _fail_on_second_item)
    try:
        with pytest.raises(RuntimeError, match="simulated persistence failure"):
            service.register_movement(
                MovementRequest(
                    operation_key="op-fail-persist",
                    movement_type=MovementType.RECEIPT,
                    actor_id=1,
                    items=[
                        MovementItemInput(
                lot_id=lot1_id,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
                        MovementItemInput(
                lot_id=lot2_id,
                quantity_delta=15,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
                    ],
                )
            )
    finally:
        event.remove(db_engine, "before_cursor_execute", _fail_on_second_item)

    with Session(db_engine) as session:
        assert session.scalar(select(func.count(StockMovement.id))) == 0
        assert session.scalar(select(func.count(StockMovementItem.id))) == 0
    assert service.get_lot_balance(lot1_id) == 0
    assert service.get_lot_balance(lot2_id) == 0


# ---------------------------------------------------------------------------
# Eligibility & expiry rules
# ---------------------------------------------------------------------------


def test_consumption_valid_and_equal_expiry_date(db_engine: Engine) -> None:
    product_id, future_lot_id = _seed_product_and_lot(
        db_engine, lot_code="L-FUT", expiry_date=date(2026, 12, 4)
    )
    today_lot_id = _seed_lot_for_product(
        db_engine, product_id, lot_code="L-TODAY", expiry_date=FIXED_TODAY
    )
    service = _make_service(db_engine, today=FIXED_TODAY)

    service.register_movement(
        MovementRequest(
            operation_key="op-seed-valid",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[
                MovementItemInput(
                lot_id=future_lot_id,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
                MovementItemInput(
                lot_id=today_lot_id,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
            ],
        )
    )

    service.register_movement(
        MovementRequest(
            operation_key="op-consume-future",
            movement_type=MovementType.INTERNAL_CONSUMPTION,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=future_lot_id,
                quantity_delta=-3,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )
    service.register_movement(
        MovementRequest(
            operation_key="op-consume-today",
            movement_type=MovementType.CONSOLIDATED_DISPENSING,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=today_lot_id,
                quantity_delta=-4,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )

    assert service.get_lot_balance(future_lot_id) == 7
    assert service.get_lot_balance(today_lot_id) == 6


@pytest.mark.parametrize(
    "case_kwargs",
    [
        {"expiry_date": date(2026, 12, 2), "expiry_status": ExpiryStatus.CONFIRMED},
        {"expiry_date": None, "expiry_status": ExpiryStatus.UNKNOWN},
        {
            "expiry_required": True,
            "expiry_date": None,
            "expiry_status": ExpiryStatus.NOT_APPLICABLE,
        },
        {"active": False},
        {"lot_code": None},
    ],
    ids=[
        "expired_lot",
        "unknown_expiry",
        "not_applicable_when_required",
        "inactive_product",
        "missing_lot_code",
    ],
)
def test_consumption_rejects_ineligible_lots(
    db_engine: Engine, case_kwargs: dict[str, Any]
) -> None:
    _, lot_id = _seed_product_and_lot(db_engine, **case_kwargs)
    service = _make_service(db_engine, today=FIXED_TODAY)

    service.register_movement(
        MovementRequest(
            operation_key="op-seed-ineligible",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )

    with pytest.raises(IneligibleLotError):
        service.register_movement(
            MovementRequest(
                operation_key="op-consume-ineligible",
                movement_type=MovementType.INTERNAL_CONSUMPTION,
                actor_id=1,
                items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=-1,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
            )
        )
    assert service.get_lot_balance(lot_id) == 10


def test_expiry_disposal_valid_for_expired_and_rejected_for_valid_lot(
    db_engine: Engine,
) -> None:
    product_id, expired_lot_id = _seed_product_and_lot(
        db_engine, lot_code="L-EXP", expiry_date=date(2026, 12, 2)
    )
    valid_today_lot_id = _seed_lot_for_product(
        db_engine, product_id, lot_code="L-OK-TODAY", expiry_date=FIXED_TODAY
    )
    future_lot_id = _seed_lot_for_product(
        db_engine, product_id, lot_code="L-OK-FUT", expiry_date=date(2027, 1, 1)
    )
    service = _make_service(db_engine, today=FIXED_TODAY)

    service.register_movement(
        MovementRequest(
            operation_key="op-seed-disposal",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[
                MovementItemInput(
                lot_id=expired_lot_id,
                quantity_delta=5,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
                MovementItemInput(
                lot_id=valid_today_lot_id,
                quantity_delta=5,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
                MovementItemInput(
                lot_id=future_lot_id,
                quantity_delta=5,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
            ],
        )
    )

    service.register_movement(
        MovementRequest(
            operation_key="op-dispose-expired",
            movement_type=MovementType.EXPIRY_DISPOSAL,
            actor_id=1,
            reason="Lote vencido descartado conforme protocolo",
            items=[MovementItemInput(
                lot_id=expired_lot_id,
                quantity_delta=-5,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )
    assert service.get_lot_balance(expired_lot_id) == 0

    for lot_id, key in [(valid_today_lot_id, "op-disp-today"), (future_lot_id, "op-disp-fut")]:
        with pytest.raises(IneligibleLotError):
            service.register_movement(
                MovementRequest(
                    operation_key=key,
                    movement_type=MovementType.EXPIRY_DISPOSAL,
                    actor_id=1,
                    reason="Tentativa indevida",
                    items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=-1,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
                )
            )


# ---------------------------------------------------------------------------
# Semantic idempotency
# ---------------------------------------------------------------------------


def test_idempotent_replay_for_inflow_outflow_and_reordered_items(
    db_engine: Engine,
) -> None:
    product_id, lot1_id = _seed_product_and_lot(db_engine, lot_code="L-001")
    lot2_id = _seed_lot_for_product(db_engine, product_id, lot_code="L-002")
    service = _make_service(db_engine)

    in_req = MovementRequest(
        operation_key="op-idem-in",
        movement_type=MovementType.RECEIPT,
        actor_id=1,
        items=[
            MovementItemInput(
                lot_id=lot1_id,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
            MovementItemInput(
                lot_id=lot2_id,
                quantity_delta=20,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
        ],
    )
    first_in_id = service.register_movement(in_req)
    second_in_id = service.register_movement(in_req)
    reordered_in_id = service.register_movement(
        MovementRequest(
            operation_key="op-idem-in",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[
                MovementItemInput(
                lot_id=lot2_id,
                quantity_delta=20,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
                MovementItemInput(
                lot_id=lot1_id,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
            ],
        )
    )
    assert first_in_id == second_in_id == reordered_in_id
    assert service.get_lot_balance(lot1_id) == 10
    assert service.get_lot_balance(lot2_id) == 20

    out_req = MovementRequest(
        operation_key="op-idem-out",
        movement_type=MovementType.INTERNAL_CONSUMPTION,
        actor_id=2,
        items=[MovementItemInput(
                lot_id=lot1_id,
                quantity_delta=-6,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
    )
    first_out_id = service.register_movement(out_req)
    second_out_id = service.register_movement(out_req)
    assert first_out_id == second_out_id
    assert service.get_lot_balance(lot1_id) == 4


def test_idempotent_replay_succeeds_after_balance_and_expiry_change(
    db_engine: Engine,
) -> None:
    _, lot_id = _seed_product_and_lot(
        db_engine, lot_code="L-001", expiry_date=date(2026, 12, 5)
    )
    service_day1 = _make_service(db_engine, today=date(2026, 12, 3))
    service_day1.register_movement(
        MovementRequest(
            operation_key="op-seed",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )

    consume_req = MovementRequest(
        operation_key="op-consume-once",
        movement_type=MovementType.INTERNAL_CONSUMPTION,
        actor_id=1,
        items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=-6,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
    )
    original_id = service_day1.register_movement(consume_req)

    # Drain remaining balance to 0 so a fresh -6 would fail balance check.
    service_day1.register_movement(
        MovementRequest(
            operation_key="op-consume-rest",
            movement_type=MovementType.INTERNAL_CONSUMPTION,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=-4,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )
    assert service_day1.get_lot_balance(lot_id) == 0

    # Advance date past lot expiry so a fresh consumption would fail expiry check.
    service_after_expiry = _make_service(db_engine, today=date(2026, 12, 10))
    replayed_id = service_after_expiry.register_movement(consume_req)
    assert replayed_id == original_id
    assert service_after_expiry.get_lot_balance(lot_id) == 0


def test_idempotency_conflict_on_different_quantity_or_actor(db_engine: Engine) -> None:
    _, lot_id = _seed_product_and_lot(db_engine)
    service = _make_service(db_engine)

    service.register_movement(
        MovementRequest(
            operation_key="op-conflict",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )

    with pytest.raises(IdempotencyConflictError):
        service.register_movement(
            MovementRequest(
                operation_key="op-conflict",
                movement_type=MovementType.RECEIPT,
                actor_id=1,
                items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=12,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
            )
        )

    with pytest.raises(IdempotencyConflictError):
        service.register_movement(
            MovementRequest(
                operation_key="op-conflict",
                movement_type=MovementType.RECEIPT,
                actor_id=2,
                items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
            )
        )


# ---------------------------------------------------------------------------
# Full reversals
# ---------------------------------------------------------------------------


def test_full_reversal_of_outflow_inflow_and_multi_lot_preserves_original(
    db_engine: Engine,
) -> None:
    product_id, lot1_id = _seed_product_and_lot(db_engine, lot_code="L-001")
    lot2_id = _seed_lot_for_product(db_engine, product_id, lot_code="L-002")
    service = _make_service(db_engine)

    inflow_id = service.register_movement(
        MovementRequest(
            operation_key="op-in-multi",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[
                MovementItemInput(
                lot_id=lot1_id,
                quantity_delta=30,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
                MovementItemInput(
                lot_id=lot2_id,
                quantity_delta=15,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
            ],
        )
    )
    outflow_id = service.register_movement(
        MovementRequest(
            operation_key="op-out-multi",
            movement_type=MovementType.INTERNAL_CONSUMPTION,
            actor_id=2,
            items=[
                MovementItemInput(
                lot_id=lot1_id,
                quantity_delta=-10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
                MovementItemInput(
                lot_id=lot2_id,
                quantity_delta=-5,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
            ],
        )
    )
    assert service.get_lot_balance(lot1_id) == 20
    assert service.get_lot_balance(lot2_id) == 10

    rev_out_id = service.reverse_movement(
        ReversalRequest(
            operation_key="op-rev-out",
            original_movement_id=outflow_id,
            actor_id=1,
            reason="Lançamento de saída duplicado por engano",
        )
    )
    assert service.get_lot_balance(lot1_id) == 30
    assert service.get_lot_balance(lot2_id) == 15

    # Reversing the original inflow now brings both lots back to 0.
    rev_in_id = service.reverse_movement(
        ReversalRequest(
            operation_key="op-rev-in",
            original_movement_id=inflow_id,
            actor_id=1,
            reason="Recebimento lançado na unidade incorreta",
        )
    )
    assert service.get_lot_balance(lot1_id) == 0
    assert service.get_lot_balance(lot2_id) == 0

    # Original movements remain intact in the ledger.
    with Session(db_engine) as session:
        assert session.get(StockMovement, inflow_id) is not None
        assert session.get(StockMovement, outflow_id) is not None
        rev_out = session.get(StockMovement, rev_out_id)
        rev_in = session.get(StockMovement, rev_in_id)
        assert rev_out is not None and rev_out.reversal_of_id == outflow_id
        assert rev_in is not None and rev_in.reversal_of_id == inflow_id


def test_reversal_restrictions_and_idempotent_replay(db_engine: Engine) -> None:
    _, lot_id = _seed_product_and_lot(db_engine)
    service = _make_service(db_engine)

    in_id = service.register_movement(
        MovementRequest(
            operation_key="op-in",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )
    out_id = service.register_movement(
        MovementRequest(
            operation_key="op-out",
            movement_type=MovementType.INTERNAL_CONSUMPTION,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=-4,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )

    # Reversing the inflow of +10 while balance is 6 would yield -4 -> rejected.
    with pytest.raises(InsufficientStockError):
        service.reverse_movement(
            ReversalRequest(
                operation_key="op-rev-neg",
                original_movement_id=in_id,
                actor_id=1,
                reason="Tentativa de estorno com saldo já consumido",
            )
        )
    assert service.get_lot_balance(lot_id) == 6

    rev_req = ReversalRequest(
        operation_key="op-rev-out-1",
        original_movement_id=out_id,
        actor_id=1,
        reason="Correção operacional",
    )
    rev_id = service.reverse_movement(rev_req)
    assert service.get_lot_balance(lot_id) == 10

    # Idempotent replay returns the same reversal ID without changing balance.
    assert service.reverse_movement(rev_req) == rev_id
    assert service.get_lot_balance(lot_id) == 10

    # Second reversal of the same movement with a new operation_key -> rejected.
    with pytest.raises(InvalidReversalError):
        service.reverse_movement(
            ReversalRequest(
                operation_key="op-rev-out-2",
                original_movement_id=out_id,
                actor_id=1,
                reason="Segunda tentativa de estorno",
            )
        )

    # Reversing a reversal -> rejected.
    with pytest.raises(InvalidReversalError):
        service.reverse_movement(
            ReversalRequest(
                operation_key="op-rev-of-rev",
                original_movement_id=rev_id,
                actor_id=1,
                reason="Tentativa de estornar estorno",
            )
        )


# ---------------------------------------------------------------------------
# Concurrency & lock handling
# ---------------------------------------------------------------------------


def test_concurrent_outflows_serialize_with_begin_immediate(db_path: Path) -> None:
    engine1 = create_database_engine(db_path)
    engine2 = create_database_engine(db_path)
    Base.metadata.create_all(engine1)
    try:
        _, lot_id = _seed_product_and_lot(engine1)
        service1 = _make_service(engine1)
        service2 = _make_service(engine2)

        service1.register_movement(
            MovementRequest(
                operation_key="op-conc-seed",
                movement_type=MovementType.RECEIPT,
                actor_id=1,
                items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
            )
        )

        tx1_acquired = threading.Event()
        tx2_attempting = threading.Event()
        hook_state = {"tx1_armed": True, "tx2_armed": True}

        def _on_engine1_after_execute(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _parameters: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            if hook_state["tx1_armed"] and statement.strip().upper() == "BEGIN IMMEDIATE":
                hook_state["tx1_armed"] = False
                tx1_acquired.set()
                assert tx2_attempting.wait(timeout=3.0)

        def _on_engine2_before_execute(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _parameters: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            if hook_state["tx2_armed"] and statement.strip().upper() == "BEGIN IMMEDIATE":
                hook_state["tx2_armed"] = False
                tx2_attempting.set()

        event.listen(engine1, "after_cursor_execute", _on_engine1_after_execute)
        event.listen(engine2, "before_cursor_execute", _on_engine2_before_execute)

        results: list[tuple[str, int | Exception]] = []
        results_lock = threading.Lock()

        def _worker1() -> None:
            try:
                mov_id = service1.register_movement(
                    MovementRequest(
                        operation_key="op-conc-out-1",
                        movement_type=MovementType.INTERNAL_CONSUMPTION,
                        actor_id=1,
                        items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=-8,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
                    )
                )
                with results_lock:
                    results.append(("ok", mov_id))
            except Exception as exc:  # noqa: BLE001
                with results_lock:
                    results.append(("err", exc))

        def _worker2() -> None:
            assert tx1_acquired.wait(timeout=3.0)
            try:
                mov_id = service2.register_movement(
                    MovementRequest(
                        operation_key="op-conc-out-2",
                        movement_type=MovementType.INTERNAL_CONSUMPTION,
                        actor_id=2,
                        items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=-8,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
                    )
                )
                with results_lock:
                    results.append(("ok", mov_id))
            except Exception as exc:  # noqa: BLE001
                with results_lock:
                    results.append(("err", exc))

        t1 = threading.Thread(target=_worker1)
        t2 = threading.Thread(target=_worker2)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        assert not t1.is_alive()
        assert not t2.is_alive()

        successes = [val for status, val in results if status == "ok"]
        errors = [val for status, val in results if status == "err"]

        assert len(successes) == 1
        assert len(errors) == 1
        assert isinstance(errors[0], InsufficientStockError)
        assert service1.get_lot_balance(lot_id) == 2

        with Session(engine1) as session:
            outflow_count = session.scalar(
                select(func.count(StockMovement.id)).where(
                    StockMovement.movement_type == MovementType.INTERNAL_CONSUMPTION.value
                )
            )
            assert outflow_count == 1
    finally:
        engine1.dispose()
        engine2.dispose()


def test_concurrent_same_operation_key_creates_single_movement(db_path: Path) -> None:
    engine1 = create_database_engine(db_path)
    engine2 = create_database_engine(db_path)
    Base.metadata.create_all(engine1)
    try:
        _, lot_id = _seed_product_and_lot(engine1)
        service1 = _make_service(engine1)
        service2 = _make_service(engine2)

        tx1_acquired = threading.Event()
        tx2_attempting = threading.Event()
        hook_state = {"tx1_armed": True, "tx2_armed": True}

        def _on_engine1_after_execute(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _parameters: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            if hook_state["tx1_armed"] and statement.strip().upper() == "BEGIN IMMEDIATE":
                hook_state["tx1_armed"] = False
                tx1_acquired.set()
                assert tx2_attempting.wait(timeout=3.0)

        def _on_engine2_before_execute(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _parameters: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            if hook_state["tx2_armed"] and statement.strip().upper() == "BEGIN IMMEDIATE":
                hook_state["tx2_armed"] = False
                tx2_attempting.set()

        event.listen(engine1, "after_cursor_execute", _on_engine1_after_execute)
        event.listen(engine2, "before_cursor_execute", _on_engine2_before_execute)

        req = MovementRequest(
            operation_key="op-conc-idem",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=25,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )

        outcomes: list[int | Exception] = []
        outcomes_lock = threading.Lock()

        def _worker1() -> None:
            try:
                mov_id = service1.register_movement(req)
                with outcomes_lock:
                    outcomes.append(mov_id)
            except Exception as exc:  # noqa: BLE001
                with outcomes_lock:
                    outcomes.append(exc)

        def _worker2() -> None:
            assert tx1_acquired.wait(timeout=3.0)
            try:
                mov_id = service2.register_movement(req)
                with outcomes_lock:
                    outcomes.append(mov_id)
            except Exception as exc:  # noqa: BLE001
                with outcomes_lock:
                    outcomes.append(exc)

        t1 = threading.Thread(target=_worker1)
        t2 = threading.Thread(target=_worker2)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        assert not t1.is_alive()
        assert not t2.is_alive()
        assert len(outcomes) == 2
        assert isinstance(outcomes[0], int)
        assert outcomes[0] == outcomes[1]
        assert service1.get_lot_balance(lot_id) == 25

        with Session(engine1) as session:
            count = session.scalar(
                select(func.count(StockMovement.id)).where(
                    StockMovement.operation_key == "op-conc-idem"
                )
            )
            assert count == 1
    finally:
        engine1.dispose()
        engine2.dispose()


def test_raises_database_locked_error_when_lock_times_out(db_path: Path) -> None:
    holder_engine = create_database_engine(db_path)
    contender_engine = create_database_engine(db_path)
    Base.metadata.create_all(holder_engine)
    try:
        _, lot_id = _seed_product_and_lot(holder_engine)

        # Lower busy_timeout on contender_engine only for a fast, deterministic timeout test.
        @event.listens_for(contender_engine, "connect")
        def _short_timeout(dbapi_connection: Any, _record: Any) -> None:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA busy_timeout = 50")
            finally:
                cursor.close()

        contender_engine.dispose()
        service = _make_service(contender_engine)

        with holder_engine.connect() as holder_conn:
            holder_conn = holder_conn.execution_options(sqlite_begin_immediate=True)
            with holder_conn.begin():
                holder_conn.execute(text("SELECT 1"))
                with pytest.raises(DatabaseLockedError):
                    service.register_movement(
                        MovementRequest(
                            operation_key="op-locked",
                            movement_type=MovementType.RECEIPT,
                            actor_id=1,
                            items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=5,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
                        )
                    )
    finally:
        holder_engine.dispose()
        contender_engine.dispose()


# ---------------------------------------------------------------------------
# Post-audit regression tests (FC-001, FC-002, FC-003, commit failure)
# ---------------------------------------------------------------------------


def test_fc001_mutating_caller_items_list_during_persistence_does_not_affect_movement(
    db_engine: Engine,
) -> None:
    _, lot_id = _seed_product_and_lot(db_engine)
    service = _make_service(db_engine)

    service.register_movement(
        MovementRequest(
            operation_key="op-fc001-seed",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )

    mutable_items = [MovementItemInput(
                lot_id=lot_id,
                quantity_delta=-1,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )]
    mutated = False

    def _mutate_items_after_header_insert(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        nonlocal mutated
        if not mutated and "INSERT INTO stock_movements" in statement:
            mutated = True
            mutable_items[0] = MovementItemInput(
                lot_id=lot_id,
                quantity_delta=-20,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )

    event.listen(db_engine, "after_cursor_execute", _mutate_items_after_header_insert)
    try:
        request = MovementRequest(
            operation_key="op-fc001-out",
            movement_type=MovementType.INTERNAL_CONSUMPTION,
            actor_id=1,
            items=mutable_items,
        )
        service.register_movement(request)
    finally:
        event.remove(db_engine, "after_cursor_execute", _mutate_items_after_header_insert)

    assert mutated is True
    assert service.get_lot_balance(lot_id) == 9


def test_fc002_unit_timezone_sao_paulo_date_boundary_without_today_mock(
    db_engine: Engine,
) -> None:
    _, lot_id = _seed_product_and_lot(
        db_engine, lot_code="L-TZ", expiry_date=date(2026, 12, 3)
    )

    # 2026-12-04 01:30 UTC == 2026-12-03 22:30 in America/Sao_Paulo (still valid).
    utc_before_sp_midnight = datetime(2026, 12, 4, 1, 30, tzinfo=UTC)
    service_before_midnight = StockService(
        db_engine,
        utc_now_provider=lambda: utc_before_sp_midnight,
    )

    service_before_midnight.register_movement(
        MovementRequest(
            operation_key="op-fc002-seed",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )

    # Consumption must succeed because in America/Sao_Paulo today is still 2026-12-03.
    service_before_midnight.register_movement(
        MovementRequest(
            operation_key="op-fc002-consume",
            movement_type=MovementType.INTERNAL_CONSUMPTION,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=-2,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )
    assert service_before_midnight.get_lot_balance(lot_id) == 8

    # Expiry disposal must be rejected while still 2026-12-03 in America/Sao_Paulo.
    with pytest.raises(IneligibleLotError):
        service_before_midnight.register_movement(
            MovementRequest(
                operation_key="op-fc002-early-disposal",
                movement_type=MovementType.EXPIRY_DISPOSAL,
                actor_id=1,
                reason="Tentativa antes da meia-noite de São Paulo",
                items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=-1,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
            )
        )

    # 2026-12-04 03:00 UTC == 2026-12-04 00:00 in America/Sao_Paulo (now expired).
    utc_at_sp_midnight = datetime(2026, 12, 4, 3, 0, tzinfo=UTC)
    service_after_midnight = StockService(
        db_engine,
        utc_now_provider=lambda: utc_at_sp_midnight,
    )

    with pytest.raises(IneligibleLotError):
        service_after_midnight.register_movement(
            MovementRequest(
                operation_key="op-fc002-expired-consume",
                movement_type=MovementType.INTERNAL_CONSUMPTION,
                actor_id=1,
                items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=-1,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
            )
        )

    service_after_midnight.register_movement(
        MovementRequest(
            operation_key="op-fc002-disposal",
            movement_type=MovementType.EXPIRY_DISPOSAL,
            actor_id=1,
            reason="Descarte após virada do dia em São Paulo",
            items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=-8,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )
    assert service_after_midnight.get_lot_balance(lot_id) == 0


def test_fc003_rejects_projected_balance_overflow_and_preserves_queryability(
    db_engine: Engine,
) -> None:
    _, lot_id = _seed_product_and_lot(db_engine)
    service = _make_service(db_engine)

    service.register_movement(
        MovementRequest(
            operation_key="op-fc003-max",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=SQLITE_INT64_MAX,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )
    assert service.get_lot_balance(lot_id) == SQLITE_INT64_MAX

    with pytest.raises(InvalidMovementError):
        service.register_movement(
            MovementRequest(
                operation_key="op-fc003-plus-1",
                movement_type=MovementType.RECEIPT,
                actor_id=1,
                items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=1,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
            )
        )

    assert service.get_lot_balance(lot_id) == SQLITE_INT64_MAX
    with Session(db_engine) as session:
        count = session.scalar(
            select(func.count(StockMovement.id)).where(
                StockMovement.operation_key == "op-fc003-plus-1"
            )
        )
        assert count == 0


def test_fc003_rejects_out_of_range_sqlite_integers_and_min_int_delta(
    db_engine: Engine,
) -> None:
    _, lot_id = _seed_product_and_lot(db_engine)
    service = _make_service(db_engine)

    with pytest.raises(InvalidMovementError):
        service.get_lot_balance(SQLITE_INT64_MAX + 1)

    with pytest.raises(InvalidMovementError):
        service.register_movement(
            MovementRequest(
                operation_key="op-fc003-big-delta",
                movement_type=MovementType.RECEIPT,
                actor_id=1,
                items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=SQLITE_INT64_MAX + 1,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
            )
        )

    with pytest.raises(InvalidMovementError):
        service.register_movement(
            MovementRequest(
                operation_key="op-fc003-min-delta",
                movement_type=MovementType.INTERNAL_CONSUMPTION,
                actor_id=1,
                items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=SQLITE_INT64_MIN,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
            )
        )

    with pytest.raises(InvalidMovementError):
        service.register_movement(
            MovementRequest(
                operation_key="op-fc003-big-actor",
                movement_type=MovementType.RECEIPT,
                actor_id=SQLITE_INT64_MAX + 1,
                items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=1,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
            )
        )

    with pytest.raises(InvalidReversalError):
        service.reverse_movement(
            ReversalRequest(
                operation_key="op-fc003-big-orig",
                original_movement_id=SQLITE_INT64_MAX + 1,
                actor_id=1,
                reason="ID fora do limite",
            )
        )


def test_fc003_python_aggregation_avoids_intermediate_overflow_and_blocks_reversal_overflow(
    db_engine: Engine,
) -> None:
    _, lot_id = _seed_product_and_lot(db_engine)
    service = _make_service(db_engine)

    service.register_movement(
        MovementRequest(
            operation_key="op-fc003-hist-1",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=SQLITE_INT64_MAX,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )
    out_id = service.register_movement(
        MovementRequest(
            operation_key="op-fc003-hist-2",
            movement_type=MovementType.INTERNAL_CONSUMPTION,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=-100,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )
    service.register_movement(
        MovementRequest(
            operation_key="op-fc003-hist-3",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=100,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )

    # Net balance is representable (SQLITE_INT64_MAX) even though positive deltas sum > int64 max.
    assert service.get_lot_balance(lot_id) == SQLITE_INT64_MAX

    # Reversing the -100 outflow would add +100 and exceed SQLITE_INT64_MAX.
    with pytest.raises(InvalidReversalError):
        service.reverse_movement(
            ReversalRequest(
                operation_key="op-fc003-rev-overflow",
                original_movement_id=out_id,
                actor_id=1,
                reason="Estorno que causaria overflow",
            )
        )
    assert service.get_lot_balance(lot_id) == SQLITE_INT64_MAX


def test_fc003_reversal_rejects_uninvertible_sqlite_int64_min_row(db_engine: Engine) -> None:
    _, lot_id = _seed_product_and_lot(db_engine)
    service = _make_service(db_engine)

    with db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO stock_movements "
                "(id, operation_key, movement_type, actor_id, created_at) "
                "VALUES (500, 'op-raw-min', 'INTERNAL_CONSUMPTION', 1, '2026-12-03 12:00:00')"
            )
        )
        conn.execute(
            text(
                "INSERT INTO stock_movement_items (movement_id, lot_id, quantity_delta) "
                "VALUES (500, :lot_id, :delta)"
            ),
            {"lot_id": lot_id, "delta": SQLITE_INT64_MIN},
        )

    with pytest.raises(InvalidReversalError):
        service.reverse_movement(
            ReversalRequest(
                operation_key="op-rev-raw-min",
                original_movement_id=500,
                actor_id=1,
                reason="Tentativa de inverter int64 min",
            )
        )


def test_commit_failure_due_to_active_reader_rolls_back_and_allows_idempotent_retry(
    db_path: Path,
) -> None:
    reader_engine = create_database_engine(db_path)
    writer_engine = create_database_engine(db_path)
    Base.metadata.create_all(reader_engine)
    try:
        _, lot_id = _seed_product_and_lot(reader_engine)

        @event.listens_for(writer_engine, "connect")
        def _short_timeout(dbapi_connection: Any, _record: Any) -> None:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA busy_timeout = 50")
            finally:
                cursor.close()

        writer_engine.dispose()
        service = _make_service(writer_engine)

        request = MovementRequest(
            operation_key="op-commit-retry",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=15,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )

        # Hold a SHARED lock in an independent connection: BEGIN IMMEDIATE and INSERT
        # succeed on writer_engine, but COMMIT blocks waiting for EXCLUSIVE and times out.
        with reader_engine.connect() as reader_conn, reader_conn.begin():
            reader_conn.execute(text("SELECT COUNT(*) FROM stock_movements")).scalar_one()
            with pytest.raises(DatabaseLockedError):
                service.register_movement(request)

        # Reader lock released: verify no partial persistence remained.
        assert service.get_lot_balance(lot_id) == 0
        with Session(reader_engine) as session:
            assert session.scalar(select(func.count(StockMovement.id))) == 0
            assert session.scalar(select(func.count(StockMovementItem.id))) == 0

        # Retry with the exact same operation_key must succeed and persist exactly once.
        movement_id = service.register_movement(request)
        assert service.register_movement(request) == movement_id
        assert service.get_lot_balance(lot_id) == 15
        with Session(reader_engine) as session:
            assert session.scalar(select(func.count(StockMovement.id))) == 1
    finally:
        reader_engine.dispose()
        writer_engine.dispose()
