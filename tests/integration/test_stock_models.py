from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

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


@pytest.fixture
def db_engine(tmp_path: Path) -> Iterator[Engine]:
    engine = create_database_engine(tmp_path / "stock_models_test.sqlite3")
    Base.metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def _create_product_and_lots(session: Session, count: int = 1) -> tuple[Product, list[Lot]]:
    product = Product(
        name="Clonazepam",
        strength="2 mg",
        presentation="Comprimido",
        category="Medicamentos",
        base_unit="comprimido",
        expiry_required=True,
        controlled_flag=True,
    )
    session.add(product)
    session.flush()

    lots: list[Lot] = []
    for idx in range(1, count + 1):
        lot = Lot(
            product_id=product.id,
            lot_code=f"L-{idx:03d}",
            manufacturer="Lab Fictício",
            expiry_date=date(2027, 1, idx),
            expiry_status=ExpiryStatus.CONFIRMED,
        )
        session.add(lot)
        lots.append(lot)
    session.flush()
    return product, lots


def _create_movement(session: Session, **overrides: object) -> StockMovement:
    data: dict[str, object] = {
        "operation_key": "op-001",
        "movement_type": MovementType.RECEIPT,
        "actor_id": 1,
        "created_at": datetime(2026, 12, 3, 14, 0, tzinfo=UTC),
        "reason": None,
        "document_reference": "NF-1234",
        "reversal_of_id": None,
    }
    data.update(overrides)
    movement = StockMovement(**data)  # type: ignore[arg-type]
    session.add(movement)
    session.flush()
    return movement


def test_creates_ledger_tables(db_engine: Engine) -> None:
    tables = set(inspect(db_engine).get_table_names())
    assert {"stock_movements", "stock_movement_items"}.issubset(tables)


def test_valid_movement_registration(db_engine: Engine) -> None:
    with Session(db_engine) as session:
        movement = _create_movement(session)
        session.commit()
        movement_id = movement.id

    with Session(db_engine) as session:
        loaded = session.get(StockMovement, movement_id)
        assert loaded is not None
        assert loaded.operation_key == "op-001"
        assert loaded.movement_type == MovementType.RECEIPT
        assert loaded.actor_id == 1


@pytest.mark.parametrize(
    ("movement_type", "delta"),
    [
        (MovementType.RECEIPT, 50),
        (MovementType.INTERNAL_CONSUMPTION, -10),
    ],
)
def test_inflow_and_outflow_items(
    db_engine: Engine, movement_type: MovementType, delta: int
) -> None:
    with Session(db_engine) as session:
        _, lots = _create_product_and_lots(session, count=1)
        movement = _create_movement(
            session,
            operation_key=f"op-{movement_type.value}",
            movement_type=movement_type,
        )
        item = StockMovementItem(
            movement_id=movement.id,
            lot_id=lots[0].id,
            quantity_delta=delta,
        )
        session.add(item)
        session.commit()
        assert item.id is not None
        assert item.quantity_delta == delta


def test_movement_with_multiple_lots(db_engine: Engine) -> None:
    with Session(db_engine) as session:
        _, lots = _create_product_and_lots(session, count=2)
        movement = _create_movement(session, operation_key="op-multi-lot")
        session.add_all(
            [
                StockMovementItem(movement_id=movement.id, lot_id=lots[0].id, quantity_delta=30),
                StockMovementItem(movement_id=movement.id, lot_id=lots[1].id, quantity_delta=20),
            ]
        )
        session.commit()
        assert len(movement.items) == 2


def test_rejects_duplicate_operation_key(db_engine: Engine) -> None:
    with Session(db_engine) as session:
        _create_movement(session, operation_key="op-dup")
        session.commit()

    with pytest.raises(IntegrityError), Session(db_engine) as session:
        _create_movement(session, operation_key="op-dup")
        session.commit()


@pytest.mark.parametrize("invalid_delta", [0, 1.5, -2.5])
def test_rejects_zero_or_fractional_quantity_delta(
    db_engine: Engine, invalid_delta: float
) -> None:
    with Session(db_engine) as session:
        _, lots = _create_product_and_lots(session, count=1)
        movement = _create_movement(session, operation_key="op-invalid-delta")
        session.commit()
        movement_id = movement.id
        lot_id = lots[0].id

    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO stock_movement_items (movement_id, lot_id, quantity_delta) "
                "VALUES (:movement_id, :lot_id, :delta)"
            ),
            {"movement_id": movement_id, "lot_id": lot_id, "delta": invalid_delta},
        )


def test_rejects_nonexistent_lot(db_engine: Engine) -> None:
    with Session(db_engine) as session:
        movement = _create_movement(session, operation_key="op-missing-lot")
        session.commit()
        movement_id = movement.id

    with pytest.raises(IntegrityError), Session(db_engine) as session:
        session.add(StockMovementItem(movement_id=movement_id, lot_id=99999, quantity_delta=5))
        session.commit()


def test_rejects_nonexistent_movement(db_engine: Engine) -> None:
    with Session(db_engine) as session:
        _, lots = _create_product_and_lots(session, count=1)
        session.commit()
        lot_id = lots[0].id

    with pytest.raises(IntegrityError), Session(db_engine) as session:
        session.add(StockMovementItem(movement_id=99999, lot_id=lot_id, quantity_delta=5))
        session.commit()


def test_rejects_unknown_movement_type(db_engine: Engine) -> None:
    with pytest.raises(IntegrityError), Session(db_engine) as session:
        _create_movement(session, operation_key="op-unknown", movement_type="UNKNOWN_TYPE")
        session.commit()


@pytest.mark.parametrize("invalid_actor_id", [None, 0, -1, 1.5])
def test_rejects_invalid_actor_id(
    db_engine: Engine, invalid_actor_id: float | None
) -> None:
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO stock_movements "
                "(operation_key, movement_type, actor_id, created_at) "
                "VALUES ('op-bad-actor', 'RECEIPT', :actor_id, '2026-12-03 14:00:00')"
            ),
            {"actor_id": invalid_actor_id},
        )


@pytest.mark.parametrize(
    "movement_type",
    [
        MovementType.ADJUSTMENT_IN,
        MovementType.ADJUSTMENT_OUT,
        MovementType.LOSS,
        MovementType.DAMAGE,
        MovementType.EXPIRY_DISPOSAL,
    ],
)
@pytest.mark.parametrize("reason", [None, "", "   "])
def test_rejects_mandatory_reason_types_without_reason(
    db_engine: Engine, movement_type: MovementType, reason: str | None
) -> None:
    with pytest.raises(IntegrityError), Session(db_engine) as session:
        _create_movement(
            session,
            operation_key=f"op-no-reason-{movement_type.value}",
            movement_type=movement_type,
            reason=reason,
        )
        session.commit()


def test_rejects_duplicate_lot_within_same_movement(db_engine: Engine) -> None:
    with Session(db_engine) as session:
        _, lots = _create_product_and_lots(session, count=1)
        movement = _create_movement(session, operation_key="op-dup-lot")
        session.add(StockMovementItem(movement_id=movement.id, lot_id=lots[0].id, quantity_delta=5))
        session.commit()
        movement_id = movement.id
        lot_id = lots[0].id

    with pytest.raises(IntegrityError), Session(db_engine) as session:
        session.add(StockMovementItem(movement_id=movement_id, lot_id=lot_id, quantity_delta=10))
        session.commit()


def test_rejects_reversal_without_reference(db_engine: Engine) -> None:
    with pytest.raises(IntegrityError), Session(db_engine) as session:
        _create_movement(
            session,
            operation_key="op-rev-no-ref",
            movement_type=MovementType.REVERSAL,
            reason="Estorno de teste",
            reversal_of_id=None,
        )
        session.commit()


def test_rejects_duplicate_reversal_of_same_movement(db_engine: Engine) -> None:
    with Session(db_engine) as session:
        original = _create_movement(session, operation_key="op-orig")
        _create_movement(
            session,
            operation_key="op-rev-1",
            movement_type=MovementType.REVERSAL,
            reason="Erro de lançamento",
            reversal_of_id=original.id,
        )
        session.commit()
        original_id = original.id

    with pytest.raises(IntegrityError), Session(db_engine) as session:
        _create_movement(
            session,
            operation_key="op-rev-2",
            movement_type=MovementType.REVERSAL,
            reason="Tentativa duplicada",
            reversal_of_id=original_id,
        )
        session.commit()


def test_rejects_self_reversal(db_engine: Engine) -> None:
    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO stock_movements "
                "(id, operation_key, movement_type, actor_id, created_at, reason, reversal_of_id) "
                "VALUES (10, 'op-self', 'REVERSAL', 1, '2026-12-03 14:00:00', 'Autoestorno', 10)"
            )
        )


def test_rejects_reversal_reference_on_non_reversal_movement(db_engine: Engine) -> None:
    with Session(db_engine) as session:
        original = _create_movement(session, operation_key="op-base")
        session.commit()
        original_id = original.id

    with pytest.raises(IntegrityError), Session(db_engine) as session:
        _create_movement(
            session,
            operation_key="op-bad-ref",
            movement_type=MovementType.RECEIPT,
            reversal_of_id=original_id,
        )
        session.commit()


@pytest.mark.parametrize("target", ["movement_with_item", "lot_with_item", "reversed_movement"])
def test_prevents_deleting_referenced_records(db_engine: Engine, target: str) -> None:
    with Session(db_engine) as session:
        _, lots = _create_product_and_lots(session, count=1)
        movement = _create_movement(session, operation_key="op-ref")
        session.add(
            StockMovementItem(movement_id=movement.id, lot_id=lots[0].id, quantity_delta=10)
        )
        if target == "reversed_movement":
            _create_movement(
                session,
                operation_key="op-rev",
                movement_type=MovementType.REVERSAL,
                reason="Estorno",
                reversal_of_id=movement.id,
            )
        session.commit()
        movement_id = movement.id
        lot_id = lots[0].id

    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        if target == "lot_with_item":
            conn.execute(text("DELETE FROM lots WHERE id = :id"), {"id": lot_id})
        else:
            conn.execute(text("DELETE FROM stock_movements WHERE id = :id"), {"id": movement_id})
