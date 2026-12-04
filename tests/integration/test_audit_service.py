import threading
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, event, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from farmacaps.application.stock_service import (
    AuditIntegrityError,
    DatabaseLockedError,
    IdempotencyConflictError,
    InsufficientStockError,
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
    Lot,
    MovementType,
    Product,
    StockMovement,
    StockMovementItem,
)

FIXED_TODAY = date(2026, 12, 3)
FIXED_UTC_NOW = datetime(2026, 12, 3, 18, 30, 0, tzinfo=UTC)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "audit_service_test.sqlite3"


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
    now_provider: Any = None,
) -> StockService:
    return StockService(
        engine,
        today_provider=lambda: FIXED_TODAY,
        utc_now_provider=now_provider if now_provider is not None else (lambda: FIXED_UTC_NOW),
    )


def _seed_product_and_lots(engine: Engine, count: int = 1) -> list[int]:
    with Session(engine) as session, session.begin():
        product = Product(
            name="Dipirona Sódica",
            strength="500 mg",
            presentation="Comprimido",
            category="Medicamentos",
            base_unit="comprimido",
            expiry_required=True,
            controlled_flag=False,
        )
        session.add(product)
        session.flush()
        lot_ids: list[int] = []
        for idx in range(1, count + 1):
            lot = Lot(
                product_id=product.id,
                lot_code=f"L-AUD-{idx:03d}",
                manufacturer="Lab Fictício",
                expiry_date=date(2027, 6, idx),
                expiry_status=ExpiryStatus.CONFIRMED.value,
            )
            session.add(lot)
            session.flush()
            lot_ids.append(lot.id)
        return lot_ids


# ---------------------------------------------------------------------------
# 1 - 7. Inflow, outflow, multi-lot, field correspondence, reversals
# ---------------------------------------------------------------------------


def test_inflow_outflow_and_multi_lot_audit_events_match_movement_fields(
    db_engine: Engine,
) -> None:
    lot1_id, lot2_id = _seed_product_and_lots(db_engine, count=2)
    clock_calls = 0

    def _counting_clock() -> datetime:
        nonlocal clock_calls
        clock_calls += 1
        return FIXED_UTC_NOW + timedelta(seconds=clock_calls)

    service = _make_service(db_engine, now_provider=_counting_clock)

    in_id = service.register_movement(
        MovementRequest(
            operation_key="op-aud-in",
            movement_type=MovementType.RECEIPT,
            actor_id=7,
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
                quantity_delta=15,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
            ],
        )
    )
    out_id = service.register_movement(
        MovementRequest(
            operation_key="op-aud-out",
            movement_type=MovementType.INTERNAL_CONSUMPTION,
            actor_id=9,
            items=[MovementItemInput(
                lot_id=lot1_id,
                quantity_delta=-5,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )

    # Clock must be queried once per persisted movement (not re-queried for audit).
    assert clock_calls == 2

    with Session(db_engine) as session:
        events = session.scalars(select(AuditEvent).order_by(AuditEvent.id)).all()
        assert len(events) == 2

        in_mov = session.get(StockMovement, in_id)
        out_mov = session.get(StockMovement, out_id)
        assert in_mov is not None and out_mov is not None

        ev_in, ev_out = events
        assert ev_in.event_type == AuditEventType.STOCK_MOVEMENT_REGISTERED.value
        assert ev_in.movement_id == in_id
        assert ev_in.actor_id == in_mov.actor_id == 7
        assert ev_in.occurred_at.replace(tzinfo=UTC) == in_mov.created_at.replace(tzinfo=UTC)

        assert ev_out.event_type == AuditEventType.STOCK_MOVEMENT_REGISTERED.value
        assert ev_out.movement_id == out_id
        assert ev_out.actor_id == out_mov.actor_id == 9
        assert ev_out.occurred_at.replace(tzinfo=UTC) == out_mov.created_at.replace(tzinfo=UTC)


def test_reversal_creates_own_audit_event_and_preserves_original_event(
    db_engine: Engine,
) -> None:
    (lot_id,) = _seed_product_and_lots(db_engine, count=1)
    service = _make_service(db_engine)

    in_id = service.register_movement(
        MovementRequest(
            operation_key="op-aud-rev-in",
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
    rev_id = service.reverse_movement(
        ReversalRequest(
            operation_key="op-aud-rev",
            original_movement_id=in_id,
            actor_id=2,
            reason="Estorno operacional de teste",
        )
    )

    with Session(db_engine) as session:
        ev_orig = session.scalar(select(AuditEvent).where(AuditEvent.movement_id == in_id))
        ev_rev = session.scalar(select(AuditEvent).where(AuditEvent.movement_id == rev_id))
        assert ev_orig is not None
        assert ev_rev is not None
        assert ev_orig.event_type == AuditEventType.STOCK_MOVEMENT_REGISTERED.value
        assert ev_orig.actor_id == 1
        assert ev_rev.event_type == AuditEventType.STOCK_MOVEMENT_REVERSED.value
        assert ev_rev.actor_id == 2
        assert ev_rev.movement_id == rev_id


# ---------------------------------------------------------------------------
# 8 - 11. Idempotency, conflicts, and rejected operations
# ---------------------------------------------------------------------------


def test_idempotent_replays_conflicts_and_rejected_operations_do_not_duplicate_events(
    db_engine: Engine,
) -> None:
    (lot_id,) = _seed_product_and_lots(db_engine, count=1)
    service = _make_service(db_engine)

    in_req = MovementRequest(
        operation_key="op-aud-idem",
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
    in_id = service.register_movement(in_req)
    assert service.register_movement(in_req) == in_id

    with pytest.raises(IdempotencyConflictError):
        service.register_movement(
            MovementRequest(
                operation_key="op-aud-idem",
                movement_type=MovementType.RECEIPT,
                actor_id=1,
                items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=99,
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
                operation_key="op-aud-overdraw",
                movement_type=MovementType.INTERNAL_CONSUMPTION,
                actor_id=1,
                items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=-50,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
            )
        )

    rev_req = ReversalRequest(
        operation_key="op-aud-idem-rev",
        original_movement_id=in_id,
        actor_id=2,
        reason="Estorno idempotente",
    )
    rev_id = service.reverse_movement(rev_req)
    assert service.reverse_movement(rev_req) == rev_id

    with Session(db_engine) as session:
        assert session.scalar(select(func.count(AuditEvent.id))) == 2


# ---------------------------------------------------------------------------
# 12 - 15. Deterministic failures, atomic rollback, and clean retry
# ---------------------------------------------------------------------------


def test_failure_during_audit_insert_rolls_back_movement_and_items_and_allows_retry(
    db_engine: Engine,
) -> None:
    (lot_id,) = _seed_product_and_lots(db_engine, count=1)
    service = _make_service(db_engine)

    fail_once = {"armed": True}

    def _fail_audit_insert(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        if fail_once["armed"] and "INSERT INTO audit_events" in statement:
            fail_once["armed"] = False
            raise RuntimeError("simulated audit insert failure")

    req = MovementRequest(
        operation_key="op-aud-fail-audit",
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

    event.listen(db_engine, "before_cursor_execute", _fail_audit_insert)
    try:
        with pytest.raises(RuntimeError, match="simulated audit insert failure"):
            service.register_movement(req)
    finally:
        event.remove(db_engine, "before_cursor_execute", _fail_audit_insert)

    with Session(db_engine) as session:
        assert session.scalar(select(func.count(StockMovement.id))) == 0
        assert session.scalar(select(func.count(StockMovementItem.id))) == 0
        assert session.scalar(select(func.count(AuditEvent.id))) == 0
    assert service.get_lot_balance(lot_id) == 0

    # Retry after rollback must persist exactly one movement and one audit event.
    movement_id = service.register_movement(req)
    with Session(db_engine) as session:
        assert session.scalar(select(func.count(StockMovement.id))) == 1
        assert session.scalar(select(func.count(AuditEvent.id))) == 1
        ev = session.scalar(select(AuditEvent))
        assert ev is not None and ev.movement_id == movement_id


def test_failure_during_item_insert_leaves_no_orphan_audit_event(db_engine: Engine) -> None:
    lot1_id, lot2_id = _seed_product_and_lots(db_engine, count=2)
    service = _make_service(db_engine)

    item_inserts = 0

    def _fail_second_item(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        nonlocal item_inserts
        if "INSERT INTO stock_movement_items" in statement:
            item_inserts += 1
            if item_inserts == 2:
                raise RuntimeError("simulated item failure")

    event.listen(db_engine, "before_cursor_execute", _fail_second_item)
    try:
        with pytest.raises(RuntimeError, match="simulated item failure"):
            service.register_movement(
                MovementRequest(
                    operation_key="op-aud-fail-item",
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
                quantity_delta=10,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            ),
                    ],
                )
            )
    finally:
        event.remove(db_engine, "before_cursor_execute", _fail_second_item)

    with Session(db_engine) as session:
        assert session.scalar(select(func.count(StockMovement.id))) == 0
        assert session.scalar(select(func.count(StockMovementItem.id))) == 0
        assert session.scalar(select(func.count(AuditEvent.id))) == 0


def test_commit_failure_leaves_no_partial_movement_items_or_audit_event(
    db_path: Path,
) -> None:
    reader_engine = create_database_engine(db_path)
    writer_engine = create_database_engine(db_path)
    Base.metadata.create_all(reader_engine)
    try:
        (lot_id,) = _seed_product_and_lots(reader_engine, count=1)

        @event.listens_for(writer_engine, "connect")
        def _short_timeout(dbapi_connection: Any, _record: Any) -> None:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA busy_timeout = 50")
            finally:
                cursor.close()

        writer_engine.dispose()
        service = _make_service(writer_engine)
        req = MovementRequest(
            operation_key="op-aud-commit-fail",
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

        with reader_engine.connect() as reader_conn, reader_conn.begin():
            reader_conn.execute(text("SELECT COUNT(*) FROM audit_events")).scalar_one()
            with pytest.raises(DatabaseLockedError):
                service.register_movement(req)

        with Session(reader_engine) as session:
            assert session.scalar(select(func.count(StockMovement.id))) == 0
            assert session.scalar(select(func.count(StockMovementItem.id))) == 0
            assert session.scalar(select(func.count(AuditEvent.id))) == 0

        mov_id = service.register_movement(req)
        with Session(reader_engine) as session:
            assert session.scalar(select(func.count(StockMovement.id))) == 1
            assert session.scalar(select(func.count(AuditEvent.id))) == 1
            ev = session.scalar(select(AuditEvent))
            assert ev is not None and ev.movement_id == mov_id
    finally:
        reader_engine.dispose()
        writer_engine.dispose()


# ---------------------------------------------------------------------------
# 16. Concurrent idempotent requests across independent engines
# ---------------------------------------------------------------------------


def test_concurrent_same_operation_key_creates_single_movement_and_single_audit_event(
    db_path: Path,
) -> None:
    engine1 = create_database_engine(db_path)
    engine2 = create_database_engine(db_path)
    Base.metadata.create_all(engine1)
    try:
        (lot_id,) = _seed_product_and_lots(engine1, count=1)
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
            operation_key="op-aud-conc-idem",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=30,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
        outcomes: list[int | Exception] = []
        lock = threading.Lock()

        def _worker1() -> None:
            try:
                res = service1.register_movement(req)
                with lock:
                    outcomes.append(res)
            except Exception as exc:  # noqa: BLE001
                with lock:
                    outcomes.append(exc)

        def _worker2() -> None:
            assert tx1_acquired.wait(timeout=3.0)
            try:
                res = service2.register_movement(req)
                with lock:
                    outcomes.append(res)
            except Exception as exc:  # noqa: BLE001
                with lock:
                    outcomes.append(exc)

        t1 = threading.Thread(target=_worker1)
        t2 = threading.Thread(target=_worker2)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        assert not t1.is_alive() and not t2.is_alive()
        assert len(outcomes) == 2
        assert isinstance(outcomes[0], int) and outcomes[0] == outcomes[1]

        with Session(engine1) as session:
            assert session.scalar(select(func.count(StockMovement.id))) == 1
            assert session.scalar(select(func.count(AuditEvent.id))) == 1
    finally:
        engine1.dispose()
        engine2.dispose()


# ---------------------------------------------------------------------------
# 17 - 21. Direct SQLite constraints & referential integrity (isolated)
# ---------------------------------------------------------------------------


def _insert_bare_movement(engine: Engine, operation_key: str) -> int:
    with db_insert_id(engine, operation_key) as mid:
        return mid


class db_insert_id:
    def __init__(self, engine: Engine, operation_key: str) -> None:
        self._engine = engine
        self._operation_key = operation_key

    def __enter__(self) -> int:
        with self._engine.begin() as conn:
            result = conn.execute(
                text(
                    "INSERT INTO stock_movements "
                    "(operation_key, movement_type, actor_id, created_at) "
                    "VALUES (:key, 'RECEIPT', 1, '2026-12-03 18:30:00')"
                ),
                {"key": self._operation_key},
            )
            assert result.lastrowid is not None
            return int(result.lastrowid)

    def __exit__(self, *_args: object) -> None:
        return None


def test_sqlite_rejects_duplicate_audit_event_for_same_movement(db_engine: Engine) -> None:
    (lot_id,) = _seed_product_and_lots(db_engine, count=1)
    service = _make_service(db_engine)
    mov_id = service.register_movement(
        MovementRequest(
            operation_key="op-aud-dup",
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

    with pytest.raises(IntegrityError, match="UNIQUE") as exc_info, db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO audit_events (event_type, actor_id, occurred_at, movement_id) "
                "VALUES ('STOCK_MOVEMENT_REGISTERED', 1, '2026-12-03 18:30:00', :mid)"
            ),
            {"mid": mov_id},
        )
    assert "audit_events.movement_id" in str(exc_info.value)


def test_sqlite_rejects_nonexistent_movement_fk_on_audit_event(db_engine: Engine) -> None:
    with pytest.raises(IntegrityError, match="FOREIGN KEY"), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO audit_events (event_type, actor_id, occurred_at, movement_id) "
                "VALUES ('STOCK_MOVEMENT_REGISTERED', 1, '2026-12-03 18:30:00', 99999)"
            )
        )


def test_sqlite_rejects_invalid_audit_event_type_without_unique_interference(
    db_engine: Engine,
) -> None:
    bare_mov_id = _insert_bare_movement(db_engine, "op-bare-type")

    with pytest.raises(IntegrityError, match="CHECK") as exc_info, db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO audit_events (event_type, actor_id, occurred_at, movement_id) "
                "VALUES ('INVALID_EVENT', 1, '2026-12-03 18:30:00', :mid)"
            ),
            {"mid": bare_mov_id},
        )
    assert "audit_events_event_type_valid" in str(exc_info.value)


@pytest.mark.parametrize("bad_actor", [None, 0, -1, 1.5])
def test_sqlite_rejects_invalid_actor_id_without_unique_interference(
    db_engine: Engine, bad_actor: object
) -> None:
    bare_mov_id = _insert_bare_movement(db_engine, f"op-bare-actor-{bad_actor}")

    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO audit_events (event_type, actor_id, occurred_at, movement_id) "
                "VALUES ('STOCK_MOVEMENT_REGISTERED', :actor, '2026-12-03 18:30:00', :mid)"
            ),
            {"actor": bad_actor, "mid": bare_mov_id},
        )


def test_sqlite_on_delete_restrict_for_audit_event_fk_only(db_engine: Engine) -> None:
    # Create a bare movement with NO items and NO reversals; only audit_events references it.
    bare_mov_id = _insert_bare_movement(db_engine, "op-bare-restrict")
    with db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO audit_events (event_type, actor_id, occurred_at, movement_id) "
                "VALUES ('STOCK_MOVEMENT_REGISTERED', 1, '2026-12-03 18:30:00', :mid)"
            ),
            {"mid": bare_mov_id},
        )

    with pytest.raises(IntegrityError, match="FOREIGN KEY"), db_engine.begin() as conn:
        conn.execute(text("DELETE FROM stock_movements WHERE id = :mid"), {"mid": bare_mov_id})


# ---------------------------------------------------------------------------
# 22 & FC-012 + additional audit scenarios
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "tamper_sql",
    [
        "DELETE FROM audit_events WHERE movement_id = :mid",
        "UPDATE audit_events SET event_type = 'STOCK_MOVEMENT_REVERSED' WHERE movement_id = :mid",
        "UPDATE audit_events SET actor_id = 999 WHERE movement_id = :mid",
        "UPDATE audit_events SET occurred_at = '2026-12-03 19:00:00' WHERE movement_id = :mid",
    ],
    ids=["missing_event", "wrong_event_type", "wrong_actor_id", "wrong_occurred_at"],
)
def test_replay_rejected_with_audit_integrity_error_when_audit_missing_or_inconsistent(
    db_engine: Engine, tamper_sql: str
) -> None:
    (lot_id,) = _seed_product_and_lots(db_engine, count=1)
    service = _make_service(db_engine)
    req = MovementRequest(
        operation_key="op-aud-tamper",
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
    mov_id = service.register_movement(req)

    with db_engine.begin() as conn:
        conn.execute(text(tamper_sql), {"mid": mov_id})

    # Balance consultation remains functional even if an audit event is missing.
    assert service.get_lot_balance(lot_id) == 10

    # Idempotent replay must reject with AuditIntegrityError without creating a backfill event.
    with pytest.raises(AuditIntegrityError):
        service.register_movement(req)

    if tamper_sql.startswith("DELETE"):
        with Session(db_engine) as session:
            assert session.scalar(select(func.count(AuditEvent.id))) == 0


def test_fc012_replay_rejected_when_audit_occurred_at_is_invalid_string(
    db_engine: Engine,
) -> None:
    (lot_id,) = _seed_product_and_lots(db_engine, count=1)
    service = _make_service(db_engine)
    req = MovementRequest(
        operation_key="op-fc012",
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
    mov_id = service.register_movement(req)

    with db_engine.begin() as conn:
        conn.execute(
            text("UPDATE audit_events SET occurred_at = 'not-a-date' WHERE movement_id = :mid"),
            {"mid": mov_id},
        )

    with pytest.raises(AuditIntegrityError) as exc_info:
        service.register_movement(req)
    assert isinstance(exc_info.value.__cause__, ValueError)

    assert service.get_lot_balance(lot_id) == 10
    with Session(db_engine) as session:
        assert session.scalar(select(func.count(StockMovement.id))) == 1
        assert session.scalar(select(func.count(AuditEvent.id))) == 1


def test_idempotent_outflow_replay_does_not_duplicate_events(db_engine: Engine) -> None:
    (lot_id,) = _seed_product_and_lots(db_engine, count=1)
    service = _make_service(db_engine)
    service.register_movement(
        MovementRequest(
            operation_key="op-out-seed",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=20,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
        )
    )
    out_req = MovementRequest(
        operation_key="op-out-replay",
        movement_type=MovementType.INTERNAL_CONSUMPTION,
        actor_id=2,
        items=[MovementItemInput(
                lot_id=lot_id,
                quantity_delta=-6,
                expected_product_id=1,
                expected_base_unit="comprimido",
                expected_product_revision=0,
                expected_lot_revision=0,
            )],
    )
    out_id = service.register_movement(out_req)
    assert service.register_movement(out_req) == out_id
    assert service.get_lot_balance(lot_id) == 14

    with Session(db_engine) as session:
        assert session.scalar(select(func.count(AuditEvent.id))) == 2


def test_failure_during_audit_insert_on_reversal_rolls_back_and_allows_retry(
    db_engine: Engine,
) -> None:
    (lot_id,) = _seed_product_and_lots(db_engine, count=1)
    service = _make_service(db_engine)
    in_id = service.register_movement(
        MovementRequest(
            operation_key="op-rev-fail-seed",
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

    fail_once = {"armed": True}

    def _fail_reversal_audit(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        if fail_once["armed"] and "INSERT INTO audit_events" in statement:
            fail_once["armed"] = False
            raise RuntimeError("simulated reversal audit failure")

    rev_req = ReversalRequest(
        operation_key="op-rev-fail-aud",
        original_movement_id=in_id,
        actor_id=2,
        reason="Estorno com falha injetada na auditoria",
    )

    event.listen(db_engine, "before_cursor_execute", _fail_reversal_audit)
    try:
        with pytest.raises(RuntimeError, match="simulated reversal audit failure"):
            service.reverse_movement(rev_req)
    finally:
        event.remove(db_engine, "before_cursor_execute", _fail_reversal_audit)

    assert service.get_lot_balance(lot_id) == 10
    with Session(db_engine) as session:
        assert session.scalar(select(func.count(StockMovement.id))) == 1
        assert session.scalar(select(func.count(AuditEvent.id))) == 1

    # Retry must succeed and create exactly one reversal and one reversal audit event.
    rev_id = service.reverse_movement(rev_req)
    assert service.get_lot_balance(lot_id) == 0
    with Session(db_engine) as session:
        assert session.scalar(select(func.count(StockMovement.id))) == 2
        assert session.scalar(select(func.count(AuditEvent.id))) == 2
        ev = session.scalar(select(AuditEvent).where(AuditEvent.movement_id == rev_id))
        assert ev is not None and ev.event_type == AuditEventType.STOCK_MOVEMENT_REVERSED.value


def test_reversal_replay_rejected_when_audit_event_deleted(db_engine: Engine) -> None:
    (lot_id,) = _seed_product_and_lots(db_engine, count=1)
    service = _make_service(db_engine)
    in_id = service.register_movement(
        MovementRequest(
            operation_key="op-rev-del-seed",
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
    rev_req = ReversalRequest(
        operation_key="op-rev-del",
        original_movement_id=in_id,
        actor_id=2,
        reason="Estorno para testar exclusão de auditoria",
    )
    rev_id = service.reverse_movement(rev_req)

    with db_engine.begin() as conn:
        conn.execute(text("DELETE FROM audit_events WHERE movement_id = :mid"), {"mid": rev_id})

    with pytest.raises(AuditIntegrityError):
        service.reverse_movement(rev_req)

    with Session(db_engine) as session:
        assert session.scalar(select(func.count(AuditEvent.id))) == 1
