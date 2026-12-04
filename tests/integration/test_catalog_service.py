import threading
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, event
from sqlalchemy.orm import Session

from farmacaps.application.catalog_service import (
    SQLITE_INT64_MAX,
    CatalogConflictError,
    CatalogService,
    ChangeProductBaseUnitRequest,
    CreateConversionRequest,
    CreateLotRequest,
    CreateProductRequest,
    ImmutableHistoryError,
    InvalidCatalogDataError,
    LotNotFoundError,
    ProductNotFoundError,
    ReassignLotProductRequest,
    UpdateProductOperationalParamsRequest,
)
from farmacaps.application.stock_service import (
    MovementItemInput,
    MovementRequest,
    ReversalRequest,
    StockService,
)
from farmacaps.infrastructure.database import create_database_engine
from farmacaps.infrastructure.models import Base, ExpiryStatus, MovementType, Product

FIXED_TODAY = date(2026, 12, 3)
FIXED_UTC_NOW = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "catalog_service_test.sqlite3"


@pytest.fixture
def db_engine(db_path: Path) -> Iterator[Engine]:
    engine = create_database_engine(db_path)
    Base.metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def _make_stock_service(engine: Engine) -> StockService:
    return StockService(
        engine,
        today_provider=lambda: FIXED_TODAY,
        utc_now_provider=lambda: FIXED_UTC_NOW,
    )


def _create_default_product(
    catalog: CatalogService,
    *,
    name: str = "Dipirona Sódica",
    base_unit: str = "comprimido",
    expiry_required: bool = True,
    min_stock: int | None = 10,
    target_stock: int | None = 50,
) -> int:
    snapshot = catalog.create_product(
        CreateProductRequest(
            name=name,
            strength="500 mg",
            presentation="Comprimido",
            category="Medicamentos",
            base_unit=base_unit,
            expiry_required=expiry_required,
            controlled_flag=False,
            min_stock=min_stock,
            target_stock=target_stock,
            location="Armário A",
        )
    )
    return snapshot.id


# ---------------------------------------------------------------------------
# 1 & 2. Valid registration & lot without automatic balance
# ---------------------------------------------------------------------------


def test_valid_product_lot_and_conversion_registration_without_generating_balance(
    db_engine: Engine,
) -> None:
    catalog = CatalogService(db_engine)
    stock = _make_stock_service(db_engine)

    product = catalog.create_product(
        CreateProductRequest(
            name="Clonazepam",
            strength="2 mg",
            presentation="Comprimido",
            category="Medicamentos",
            base_unit="comprimido",
            expiry_required=True,
            controlled_flag=True,
            min_stock=None,
            target_stock=None,
            location="Armário Controlados",
        )
    )
    assert product.id > 0
    assert product.active is True
    assert product.min_stock is None
    assert product.target_stock is None

    lot = catalog.create_lot(
        CreateLotRequest(
            product_id=product.id,
            lot_code="L-001",
            manufacturer="Lab Fictício",
            expiry_date=date(2027, 6, 30),
            expiry_status=ExpiryStatus.CONFIRMED,
            received_at=FIXED_UTC_NOW,
        )
    )
    assert lot.product_id == product.id
    assert lot.expiry_status == ExpiryStatus.CONFIRMED
    assert stock.get_lot_balance(lot.id) == 0

    pending_lot = catalog.create_lot(
        CreateLotRequest(
            product_id=product.id,
            lot_code=None,
            manufacturer=None,
            expiry_date=None,
            expiry_status=ExpiryStatus.UNKNOWN,
        )
    )
    assert pending_lot.expiry_status == ExpiryStatus.UNKNOWN
    assert stock.get_lot_balance(pending_lot.id) == 0

    conversion = catalog.create_conversion(
        CreateConversionRequest(
            product_id=product.id,
            package_label="Caixa c/ 30",
            units_per_package=30,
        )
    )
    assert conversion.units_per_package == 30
    assert conversion.active is True


# ---------------------------------------------------------------------------
# 3, 4, 5 & 15. Validation of required fields, conversions, stock params, expiry
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": ""},
        {"name": "   "},
        {"category": ""},
        {"base_unit": "   "},
        {"expiry_required": "yes"},
        {"controlled_flag": 1},
        {"active": 0},
        {"location": "   "},
    ],
)
def test_rejects_invalid_required_or_typed_product_fields(
    db_engine: Engine, overrides: dict[str, Any]
) -> None:
    catalog = CatalogService(db_engine)
    payload: dict[str, Any] = {
        "name": "Produto Teste",
        "category": "Medicamentos",
        "base_unit": "unidade",
        "expiry_required": True,
        "controlled_flag": False,
    }
    payload.update(overrides)
    with pytest.raises(InvalidCatalogDataError):
        catalog.create_product(CreateProductRequest(**payload))


@pytest.mark.parametrize(
    ("min_stock", "target_stock"),
    [
        (-1, None),
        (None, -1),
        (50, 20),
        (True, 10),
        (10, False),
        (1.5, 10),
        (10, 20.5),
        (SQLITE_INT64_MAX + 1, None),
        (None, SQLITE_INT64_MAX + 1),
    ],
)
def test_rejects_invalid_stock_parameters_on_create_and_update(
    db_engine: Engine, min_stock: Any, target_stock: Any
) -> None:
    catalog = CatalogService(db_engine)
    with pytest.raises(InvalidCatalogDataError):
        catalog.create_product(
            CreateProductRequest(
                name="Dipirona",
                category="Medicamentos",
                base_unit="comprimido",
                expiry_required=True,
                controlled_flag=False,
                min_stock=min_stock,
                target_stock=target_stock,
            )
        )

    product_id = _create_default_product(catalog, min_stock=10, target_stock=50)
    with pytest.raises(InvalidCatalogDataError):
        catalog.update_product_operational_params(
            UpdateProductOperationalParamsRequest(
                product_id=product_id,
                min_stock=min_stock,
                target_stock=target_stock,
            )
        )


@pytest.mark.parametrize("bad_units", [0, -10, 1.5, True, False, SQLITE_INT64_MAX + 1])
def test_rejects_invalid_and_duplicate_conversions(
    db_engine: Engine, bad_units: Any
) -> None:
    catalog = CatalogService(db_engine)
    product_id = _create_default_product(catalog)

    with pytest.raises(InvalidCatalogDataError):
        catalog.create_conversion(
            CreateConversionRequest(
                product_id=product_id,
                package_label="Caixa",
                units_per_package=bad_units,
            )
        )

    with pytest.raises(ProductNotFoundError):
        catalog.create_conversion(
            CreateConversionRequest(
                product_id=99999,
                package_label="Caixa",
                units_per_package=10,
            )
        )

    catalog.create_conversion(
        CreateConversionRequest(
            product_id=product_id,
            package_label="Caixa c/ 20",
            units_per_package=20,
        )
    )
    with pytest.raises(CatalogConflictError):
        catalog.create_conversion(
            CreateConversionRequest(
                product_id=product_id,
                package_label="Caixa c/ 20",
                units_per_package=40,
            )
        )


def test_rejects_not_applicable_expiry_for_expiry_required_product(db_engine: Engine) -> None:
    catalog = CatalogService(db_engine)
    product_id = _create_default_product(catalog, expiry_required=True)

    with pytest.raises(InvalidCatalogDataError):
        catalog.create_lot(
            CreateLotRequest(
                product_id=product_id,
                lot_code="L-NA",
                manufacturer="Lab A",
                expiry_date=None,
                expiry_status=ExpiryStatus.NOT_APPLICABLE,
            )
        )


# ---------------------------------------------------------------------------
# 6, 16 & 17. Operational parameter updates, inactivation, rollback
# ---------------------------------------------------------------------------


def test_valid_update_of_operational_params_and_null_clearing(db_engine: Engine) -> None:
    catalog = CatalogService(db_engine)
    product_id = _create_default_product(catalog, min_stock=10, target_stock=50)

    updated = catalog.update_product_operational_params(
        UpdateProductOperationalParamsRequest(
            product_id=product_id,
            min_stock=20,
            target_stock=80,
            location="Prateleira B2",
        )
    )
    assert updated.min_stock == 20
    assert updated.target_stock == 80
    assert updated.location == "Prateleira B2"

    cleared = catalog.update_product_operational_params(
        UpdateProductOperationalParamsRequest(
            product_id=product_id,
            min_stock=None,
            target_stock=None,
            location=None,
        )
    )
    assert cleared.min_stock is None
    assert cleared.target_stock is None
    assert cleared.location is None


def test_inactivating_product_preserves_history_and_administrative_regularization(
    db_engine: Engine,
) -> None:
    catalog = CatalogService(db_engine)
    stock = _make_stock_service(db_engine)
    product_id = _create_default_product(catalog)
    lot = catalog.create_lot(
        CreateLotRequest(
            product_id=product_id,
            lot_code="L-INACT",
            manufacturer="Lab A",
            expiry_date=date(2027, 5, 1),
            expiry_status=ExpiryStatus.CONFIRMED,
        )
    )
    stock.register_movement(
        MovementRequest(
            operation_key="op-inact-seed",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot.id,
                quantity_delta=12,
                expected_product_id=lot.product_id,
                expected_base_unit=lot.product_base_unit,
                expected_product_revision=lot.product_identity_revision,
                expected_lot_revision=lot.identity_revision,
            )],
        )
    )

    inactivated = catalog.update_product_operational_params(
        UpdateProductOperationalParamsRequest(product_id=product_id, active=False)
    )
    assert inactivated.active is False
    assert stock.get_lot_balance(lot.id) == 12

    # Administrative return remains possible after inactivation.
    stock.register_movement(
        MovementRequest(
            operation_key="op-inact-return",
            movement_type=MovementType.RETURN_OUT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot.id,
                quantity_delta=-12,
                expected_product_id=lot.product_id,
                expected_base_unit=lot.product_base_unit,
                expected_product_revision=lot.product_identity_revision,
                expected_lot_revision=lot.identity_revision,
            )],
        )
    )
    assert stock.get_lot_balance(lot.id) == 0


def test_rollback_on_invalid_operational_update(db_engine: Engine) -> None:
    catalog = CatalogService(db_engine)
    product_id = _create_default_product(catalog, min_stock=10, target_stock=50)

    # New min_stock=60 conflicts with existing target_stock=50; location must not change either.
    with pytest.raises(InvalidCatalogDataError):
        catalog.update_product_operational_params(
            UpdateProductOperationalParamsRequest(
                product_id=product_id,
                min_stock=60,
                location="Local Não Persistido",
            )
        )

    persisted = catalog.get_product(product_id)
    assert persisted.min_stock == 10
    assert persisted.target_stock == 50
    assert persisted.location == "Armário A"


# ---------------------------------------------------------------------------
# 7, 8, 9, 10 & 11. Base unit protection (FC-004)
# ---------------------------------------------------------------------------


def test_allows_base_unit_change_before_movements_and_conversions_and_noop(
    db_engine: Engine,
) -> None:
    catalog = CatalogService(db_engine)
    product_id = _create_default_product(catalog, base_unit="comprimido")

    # Even with an unused lot (no StockMovementItem), base_unit change is allowed.
    catalog.create_lot(
        CreateLotRequest(
            product_id=product_id,
            lot_code="L-UNUSED",
            manufacturer="Lab A",
            expiry_date=date(2027, 8, 1),
            expiry_status=ExpiryStatus.CONFIRMED,
        )
    )

    changed = catalog.change_product_base_unit(
        ChangeProductBaseUnitRequest(product_id=product_id, new_base_unit="cápsula")
    )
    assert changed.base_unit == "cápsula"

    # Reapplying the same unit is a no-op.
    noop = catalog.change_product_base_unit(
        ChangeProductBaseUnitRequest(product_id=product_id, new_base_unit="cápsula")
    )
    assert noop.base_unit == "cápsula"


def test_blocks_base_unit_change_after_movement_zero_balance_reversal_and_inactivation(
    db_engine: Engine,
) -> None:
    catalog = CatalogService(db_engine)
    stock = _make_stock_service(db_engine)
    product_id = _create_default_product(catalog, base_unit="comprimido")
    lot = catalog.create_lot(
        CreateLotRequest(
            product_id=product_id,
            lot_code="L-HIST",
            manufacturer="Lab A",
            expiry_date=date(2027, 8, 1),
            expiry_status=ExpiryStatus.CONFIRMED,
        )
    )

    inflow_id = stock.register_movement(
        MovementRequest(
            operation_key="op-bu-in",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot.id,
                quantity_delta=10,
                expected_product_id=lot.product_id,
                expected_base_unit=lot.product_base_unit,
                expected_product_revision=lot.product_identity_revision,
                expected_lot_revision=lot.identity_revision,
            )],
        )
    )

    # Blocked while balance > 0.
    with pytest.raises(ImmutableHistoryError):
        catalog.change_product_base_unit(
            ChangeProductBaseUnitRequest(product_id=product_id, new_base_unit="frasco")
        )

    # Consume all 10 units -> balance == 0, still blocked.
    outflow_id = stock.register_movement(
        MovementRequest(
            operation_key="op-bu-out",
            movement_type=MovementType.INTERNAL_CONSUMPTION,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot.id,
                quantity_delta=-10,
                expected_product_id=lot.product_id,
                expected_base_unit=lot.product_base_unit,
                expected_product_revision=lot.product_identity_revision,
                expected_lot_revision=lot.identity_revision,
            )],
        )
    )
    assert stock.get_lot_balance(lot.id) == 0
    with pytest.raises(ImmutableHistoryError):
        catalog.change_product_base_unit(
            ChangeProductBaseUnitRequest(product_id=product_id, new_base_unit="frasco")
        )

    # Reverse outflow and inflow -> balance == 0 with reversed movements, still blocked.
    stock.reverse_movement(
        ReversalRequest(
            operation_key="op-bu-rev-out",
            original_movement_id=outflow_id,
            actor_id=1,
            reason="Estorno saída",
        )
    )
    stock.reverse_movement(
        ReversalRequest(
            operation_key="op-bu-rev-in",
            original_movement_id=inflow_id,
            actor_id=1,
            reason="Estorno entrada",
        )
    )
    assert stock.get_lot_balance(lot.id) == 0

    # Even after product inactivation, history still blocks base_unit change.
    catalog.update_product_operational_params(
        UpdateProductOperationalParamsRequest(product_id=product_id, active=False)
    )
    with pytest.raises(ImmutableHistoryError):
        catalog.change_product_base_unit(
            ChangeProductBaseUnitRequest(product_id=product_id, new_base_unit="frasco")
        )

    # Keeping the exact same base_unit remains a no-op.
    same = catalog.change_product_base_unit(
        ChangeProductBaseUnitRequest(product_id=product_id, new_base_unit="comprimido")
    )
    assert same.base_unit == "comprimido"


@pytest.mark.parametrize("conversion_active", [True, False])
def test_blocks_base_unit_change_when_conversions_exist(
    db_engine: Engine, conversion_active: bool
) -> None:
    catalog = CatalogService(db_engine)
    product_id = _create_default_product(catalog, base_unit="comprimido")
    catalog.create_conversion(
        CreateConversionRequest(
            product_id=product_id,
            package_label="Caixa c/ 30",
            units_per_package=30,
            active=conversion_active,
        )
    )

    with pytest.raises(ImmutableHistoryError):
        catalog.change_product_base_unit(
            ChangeProductBaseUnitRequest(product_id=product_id, new_base_unit="caixa")
        )
    assert catalog.get_product(product_id).base_unit == "comprimido"


# ---------------------------------------------------------------------------
# 12, 13, 14 & 15. Lot-to-product reassignment protection (FC-004)
# ---------------------------------------------------------------------------


def test_allows_lot_reassignment_without_history_and_checks_compatibility_and_uniqueness(
    db_engine: Engine,
) -> None:
    catalog = CatalogService(db_engine)
    p_no_exp = _create_default_product(
        catalog, name="Esparadrapo", base_unit="rolo", expiry_required=False
    )
    p_req_exp = _create_default_product(
        catalog, name="Dipirona", base_unit="comprimido", expiry_required=True
    )
    p_other_req = _create_default_product(
        catalog, name="Paracetamol", base_unit="comprimido", expiry_required=True
    )

    lot_confirmed = catalog.create_lot(
        CreateLotRequest(
            product_id=p_req_exp,
            lot_code="L-MOVE",
            manufacturer="Lab A",
            expiry_date=date(2027, 9, 1),
            expiry_status=ExpiryStatus.CONFIRMED,
        )
    )

    # Reapplying the same product_id is a no-op.
    noop = catalog.reassign_lot_product(
        ReassignLotProductRequest(lot_id=lot_confirmed.id, target_product_id=p_req_exp)
    )
    assert noop.product_id == p_req_exp

    # Valid reassignment to another compatible product.
    moved = catalog.reassign_lot_product(
        ReassignLotProductRequest(lot_id=lot_confirmed.id, target_product_id=p_other_req)
    )
    assert moved.product_id == p_other_req

    # Reassignment of NOT_APPLICABLE lot to expiry_required=True product must fail.
    lot_na = catalog.create_lot(
        CreateLotRequest(
            product_id=p_no_exp,
            lot_code="L-NA-1",
            manufacturer="Lab B",
            expiry_date=None,
            expiry_status=ExpiryStatus.NOT_APPLICABLE,
        )
    )
    with pytest.raises(InvalidCatalogDataError):
        catalog.reassign_lot_product(
            ReassignLotProductRequest(lot_id=lot_na.id, target_product_id=p_req_exp)
        )

    # Reassignment that violates confirmed lot uniqueness must fail with CatalogConflictError.
    lot_dup = catalog.create_lot(
        CreateLotRequest(
            product_id=p_req_exp,
            lot_code="L-MOVE",
            manufacturer="Lab A",
            expiry_date=date(2028, 1, 1),
            expiry_status=ExpiryStatus.CONFIRMED,
        )
    )
    with pytest.raises(CatalogConflictError):
        catalog.reassign_lot_product(
            ReassignLotProductRequest(lot_id=lot_dup.id, target_product_id=p_other_req)
        )

    with pytest.raises(LotNotFoundError):
        catalog.reassign_lot_product(
            ReassignLotProductRequest(lot_id=99999, target_product_id=p_other_req)
        )


def test_blocks_lot_reassignment_after_movement_even_with_zero_balance_and_reversal(
    db_engine: Engine,
) -> None:
    catalog = CatalogService(db_engine)
    stock = _make_stock_service(db_engine)
    p1 = _create_default_product(catalog, name="Med A")
    p2 = _create_default_product(catalog, name="Med B")

    lot = catalog.create_lot(
        CreateLotRequest(
            product_id=p1,
            lot_code="L-LOCKED",
            manufacturer="Lab A",
            expiry_date=date(2027, 10, 1),
            expiry_status=ExpiryStatus.CONFIRMED,
        )
    )

    in_id = stock.register_movement(
        MovementRequest(
            operation_key="op-reass-in",
            movement_type=MovementType.RECEIPT,
            actor_id=1,
            items=[MovementItemInput(
                lot_id=lot.id,
                quantity_delta=5,
                expected_product_id=lot.product_id,
                expected_base_unit=lot.product_base_unit,
                expected_product_revision=lot.product_identity_revision,
                expected_lot_revision=lot.identity_revision,
            )],
        )
    )

    with pytest.raises(ImmutableHistoryError):
        catalog.reassign_lot_product(
            ReassignLotProductRequest(lot_id=lot.id, target_product_id=p2)
        )

    # Reverse inflow -> balance == 0, still has movement history -> still blocked.
    stock.reverse_movement(
        ReversalRequest(
            operation_key="op-reass-rev",
            original_movement_id=in_id,
            actor_id=1,
            reason="Estorno de teste",
        )
    )
    assert stock.get_lot_balance(lot.id) == 0

    with pytest.raises(ImmutableHistoryError):
        catalog.reassign_lot_product(
            ReassignLotProductRequest(lot_id=lot.id, target_product_id=p2)
        )
    assert catalog.get_lot(lot.id).product_id == p1


# ---------------------------------------------------------------------------
# 18. Deterministic concurrency: stock movement vs. base_unit change
# ---------------------------------------------------------------------------


def test_concurrent_movement_and_base_unit_change_serializes_and_rejects_stale_change(
    db_path: Path,
) -> None:
    engine1 = create_database_engine(db_path)
    engine2 = create_database_engine(db_path)
    Base.metadata.create_all(engine1)
    try:
        catalog1 = CatalogService(engine1)
        catalog2 = CatalogService(engine2)
        stock1 = _make_stock_service(engine1)

        product_id = _create_default_product(catalog1, base_unit="comprimido")
        lot = catalog1.create_lot(
            CreateLotRequest(
                product_id=product_id,
                lot_code="L-CONC",
                manufacturer="Lab A",
                expiry_date=date(2027, 12, 31),
                expiry_status=ExpiryStatus.CONFIRMED,
            )
        )

        stock_tx_acquired = threading.Event()
        catalog_tx_attempting = threading.Event()
        hook_state = {"stock_armed": True, "catalog_armed": True}

        def _on_engine1_after_execute(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _parameters: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            if hook_state["stock_armed"] and statement.strip().upper() == "BEGIN IMMEDIATE":
                hook_state["stock_armed"] = False
                stock_tx_acquired.set()
                assert catalog_tx_attempting.wait(timeout=3.0)

        def _on_engine2_before_execute(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _parameters: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            if hook_state["catalog_armed"] and statement.strip().upper() == "BEGIN IMMEDIATE":
                hook_state["catalog_armed"] = False
                catalog_tx_attempting.set()

        event.listen(engine1, "after_cursor_execute", _on_engine1_after_execute)
        event.listen(engine2, "before_cursor_execute", _on_engine2_before_execute)

        stock_outcome: list[int | Exception] = []
        catalog_outcome: list[object] = []

        def _stock_worker() -> None:
            try:
                mov_id = stock1.register_movement(
                    MovementRequest(
                        operation_key="op-conc-cat-1",
                        movement_type=MovementType.RECEIPT,
                        actor_id=1,
                        items=[MovementItemInput(
                lot_id=lot.id,
                quantity_delta=10,
                expected_product_id=lot.product_id,
                expected_base_unit=lot.product_base_unit,
                expected_product_revision=lot.product_identity_revision,
                expected_lot_revision=lot.identity_revision,
            )],
                    )
                )
                stock_outcome.append(mov_id)
            except Exception as exc:  # noqa: BLE001
                stock_outcome.append(exc)

        def _catalog_worker() -> None:
            assert stock_tx_acquired.wait(timeout=3.0)
            try:
                res = catalog2.change_product_base_unit(
                    ChangeProductBaseUnitRequest(
                        product_id=product_id,
                        new_base_unit="frasco",
                    )
                )
                catalog_outcome.append(res)
            except Exception as exc:  # noqa: BLE001
                catalog_outcome.append(exc)

        t1 = threading.Thread(target=_stock_worker)
        t2 = threading.Thread(target=_catalog_worker)
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        assert not t1.is_alive()
        assert not t2.is_alive()

        assert len(stock_outcome) == 1
        assert isinstance(stock_outcome[0], int)
        assert len(catalog_outcome) == 1
        assert isinstance(catalog_outcome[0], ImmutableHistoryError)

        assert stock1.get_lot_balance(lot.id) == 10
        with Session(engine1) as session:
            persisted_product = session.get(Product, product_id)
            assert persisted_product is not None
            assert persisted_product.base_unit == "comprimido"
    finally:
        engine1.dispose()
        engine2.dispose()


# ---------------------------------------------------------------------------
# FC-007 regression tests: Lot.received_at UTC normalization & validation
# ---------------------------------------------------------------------------


class _NullOffsetTz(tzinfo):
    def utcoffset(self, _dt: datetime | None) -> None:
        return None

    def dst(self, _dt: datetime | None) -> None:
        return None

    def tzname(self, _dt: datetime | None) -> str:
        return "NULL_OFFSET"


def test_fc007_lot_received_at_offset_converted_to_utc_and_matches_get_lot(
    db_engine: Engine,
) -> None:
    catalog = CatalogService(db_engine)
    product_id = _create_default_product(catalog)

    brt = timezone(timedelta(hours=-3))
    received_brt = datetime(2026, 12, 3, 12, 0, 0, tzinfo=brt)
    expected_utc = datetime(2026, 12, 3, 15, 0, 0, tzinfo=UTC)

    created = catalog.create_lot(
        CreateLotRequest(
            product_id=product_id,
            lot_code="L-TZ-01",
            manufacturer="Lab A",
            expiry_date=date(2027, 6, 30),
            expiry_status=ExpiryStatus.CONFIRMED,
            received_at=received_brt,
        )
    )
    loaded = catalog.get_lot(created.id)

    assert created.received_at == expected_utc
    assert created.received_at is not None and created.received_at.tzinfo == UTC
    assert loaded.received_at == expected_utc
    assert loaded.received_at is not None and loaded.received_at.tzinfo == UTC
    assert created == loaded
    assert created.expiry_date == date(2027, 6, 30)


def test_fc007_lot_received_at_none_preserved(db_engine: Engine) -> None:
    catalog = CatalogService(db_engine)
    product_id = _create_default_product(catalog)

    created = catalog.create_lot(
        CreateLotRequest(
            product_id=product_id,
            lot_code="L-TZ-NONE",
            manufacturer="Lab A",
            expiry_date=date(2027, 6, 30),
            expiry_status=ExpiryStatus.CONFIRMED,
            received_at=None,
        )
    )
    loaded = catalog.get_lot(created.id)

    assert created.received_at is None
    assert loaded.received_at is None
    assert created == loaded


@pytest.mark.parametrize(
    "invalid_received_at",
    [
        datetime(2026, 12, 3, 12, 0, 0),
        datetime(2026, 12, 3, 12, 0, 0, tzinfo=_NullOffsetTz()),
    ],
    ids=["naive_datetime", "tzinfo_without_utcoffset"],
)
def test_fc007_rejects_naive_or_invalid_utcoffset_received_at(
    db_engine: Engine, invalid_received_at: datetime
) -> None:
    catalog = CatalogService(db_engine)
    product_id = _create_default_product(catalog)

    with pytest.raises(InvalidCatalogDataError):
        catalog.create_lot(
            CreateLotRequest(
                product_id=product_id,
                lot_code="L-TZ-BAD",
                manufacturer="Lab A",
                expiry_date=date(2027, 6, 30),
                expiry_status=ExpiryStatus.CONFIRMED,
                received_at=invalid_received_at,
            )
        )
