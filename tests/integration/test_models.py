from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from farmacaps.infrastructure.database import create_database_engine
from farmacaps.infrastructure.models import Base, ExpiryStatus, Lot, Product, ProductConversion


@pytest.fixture
def db_engine(tmp_path: Path) -> Iterator[Engine]:
    engine = create_database_engine(tmp_path / "models_test.sqlite3")
    Base.metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def _create_sample_product(session: Session, **overrides: object) -> Product:
    data: dict[str, object] = {
        "name": "Dipirona Sódica",
        "strength": "500 mg",
        "presentation": "Comprimido",
        "category": "Medicamentos",
        "base_unit": "comprimido",
        "expiry_required": True,
        "controlled_flag": False,
        "min_stock": 20,
        "target_stock": 100,
        "location": "Armário A",
    }
    data.update(overrides)
    product = Product(**data)  # type: ignore[arg-type]
    session.add(product)
    session.flush()
    return product


def test_creates_three_fundamental_tables(db_engine: Engine) -> None:
    inspector = inspect(db_engine)
    tables = set(inspector.get_table_names())
    assert {"products", "conversions", "lots"}.issubset(tables)


def test_valid_product_registration(db_engine: Engine) -> None:
    with Session(db_engine) as session:
        product = _create_sample_product(session, min_stock=None, target_stock=None)
        session.commit()
        product_id = product.id

    with Session(db_engine) as session:
        loaded = session.get(Product, product_id)
        assert loaded is not None
        assert loaded.name == "Dipirona Sódica"
        assert loaded.active is True
        assert loaded.min_stock is None
        assert loaded.target_stock is None


def test_products_with_same_name_and_different_strengths(db_engine: Engine) -> None:
    with Session(db_engine) as session:
        p1 = _create_sample_product(session, name="Haloperidol", strength="1 mg")
        p2 = _create_sample_product(session, name="Haloperidol", strength="5 mg")
        session.commit()
        assert p1.id != p2.id


@pytest.mark.parametrize(
    ("min_stock", "target_stock"),
    [
        (-1, None),
        (-10, 50),
        (None, -1),
        (50, 20),
    ],
)
def test_rejects_invalid_stock_thresholds(
    db_engine: Engine, min_stock: int | None, target_stock: int | None
) -> None:
    with pytest.raises(IntegrityError), Session(db_engine) as session:
        _create_sample_product(session, min_stock=min_stock, target_stock=target_stock)
        session.commit()


def test_valid_package_conversion(db_engine: Engine) -> None:
    with Session(db_engine) as session:
        product = _create_sample_product(session)
        conversion = ProductConversion(
            product_id=product.id,
            package_label="Caixa c/ 30",
            units_per_package=30,
        )
        session.add(conversion)
        session.commit()
        conv_id = conversion.id

    with Session(db_engine) as session:
        loaded = session.get(ProductConversion, conv_id)
        assert loaded is not None
        assert loaded.units_per_package == 30
        assert loaded.active is True


@pytest.mark.parametrize("invalid_units", [0, -5, 1.5, 30.25])
def test_rejects_zero_negative_or_fractional_conversion(
    db_engine: Engine, invalid_units: float
) -> None:
    with Session(db_engine) as session:
        product = _create_sample_product(session)
        session.commit()
        product_id = product.id

    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO conversions (product_id, package_label, units_per_package, active) "
                "VALUES (:product_id, :label, :units, 1)"
            ),
            {"product_id": product_id, "label": "Caixa inválida", "units": invalid_units},
        )


def test_rejects_duplicate_conversion_for_same_product(db_engine: Engine) -> None:
    with Session(db_engine) as session:
        product = _create_sample_product(session)
        session.add(
            ProductConversion(
                product_id=product.id,
                package_label="Caixa c/ 30",
                units_per_package=30,
            )
        )
        session.commit()
        product_id = product.id

    with pytest.raises(IntegrityError), Session(db_engine) as session:
        session.add(
            ProductConversion(
                product_id=product_id,
                package_label="Caixa c/ 30",
                units_per_package=60,
            )
        )
        session.commit()


def test_multiple_lots_for_same_product(db_engine: Engine) -> None:
    with Session(db_engine) as session:
        product = _create_sample_product(session)
        lot1 = Lot(
            product_id=product.id,
            lot_code="L001",
            manufacturer="Lab A",
            expiry_date=date(2027, 6, 30),
            expiry_status=ExpiryStatus.CONFIRMED,
            received_at=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
        )
        lot2 = Lot(
            product_id=product.id,
            lot_code="L002",
            manufacturer="Lab A",
            expiry_date=date(2027, 12, 31),
            expiry_status=ExpiryStatus.CONFIRMED,
            received_at=datetime(2026, 12, 2, 12, 0, tzinfo=UTC),
        )
        session.add_all([lot1, lot2])
        session.commit()
        assert lot1.id != lot2.id


def test_rejects_lot_with_nonexistent_product(db_engine: Engine) -> None:
    with pytest.raises(IntegrityError), Session(db_engine) as session:
        session.add(
            Lot(
                product_id=99999,
                lot_code="L999",
                manufacturer="Lab X",
                expiry_date=date(2027, 1, 1),
                expiry_status=ExpiryStatus.CONFIRMED,
            )
        )
        session.commit()


@pytest.mark.parametrize(
    ("expiry_status", "expiry_date"),
    [
        (ExpiryStatus.CONFIRMED, None),
        (ExpiryStatus.UNKNOWN, date(2027, 5, 1)),
        (ExpiryStatus.NOT_APPLICABLE, date(2027, 5, 1)),
        ("INVALID_STATUS", None),
        ("INVALID_STATUS", date(2027, 5, 1)),
    ],
)
def test_rejects_inconsistent_expiry_status(
    db_engine: Engine, expiry_status: str, expiry_date: date | None
) -> None:
    with Session(db_engine) as session:
        product = _create_sample_product(session)
        session.commit()
        product_id = product.id

    with pytest.raises(IntegrityError), Session(db_engine) as session:
        session.add(
            Lot(
                product_id=product_id,
                lot_code="L100",
                manufacturer="Lab A",
                expiry_date=expiry_date,
                expiry_status=expiry_status,
            )
        )
        session.commit()


@pytest.mark.parametrize(
    ("lot_code", "manufacturer", "expiry_status"),
    [
        (None, None, ExpiryStatus.UNKNOWN),
        ("L-PEND", None, ExpiryStatus.UNKNOWN),
        (None, "Lab Pendente", ExpiryStatus.NOT_APPLICABLE),
    ],
)
def test_accepts_pending_review_lots(
    db_engine: Engine,
    lot_code: str | None,
    manufacturer: str | None,
    expiry_status: ExpiryStatus,
) -> None:
    with Session(db_engine) as session:
        product = _create_sample_product(session)
        lot = Lot(
            product_id=product.id,
            lot_code=lot_code,
            manufacturer=manufacturer,
            expiry_date=None,
            expiry_status=expiry_status,
        )
        session.add(lot)
        session.commit()
        assert lot.id is not None


def test_rejects_duplicate_confirmed_lot_key(db_engine: Engine) -> None:
    with Session(db_engine) as session:
        product = _create_sample_product(session)
        session.add(
            Lot(
                product_id=product.id,
                lot_code="L-DUP",
                manufacturer="Lab A",
                expiry_date=date(2027, 6, 30),
                expiry_status=ExpiryStatus.CONFIRMED,
            )
        )
        session.commit()
        product_id = product.id

    with pytest.raises(IntegrityError), Session(db_engine) as session:
        session.add(
            Lot(
                product_id=product_id,
                lot_code="L-DUP",
                manufacturer="Lab A",
                expiry_date=date(2028, 1, 31),
                expiry_status=ExpiryStatus.CONFIRMED,
            )
        )
        session.commit()


@pytest.mark.parametrize("dependent_kind", ["conversion", "lot"])
def test_rejects_deleting_product_with_dependents(
    db_engine: Engine, dependent_kind: str
) -> None:
    with Session(db_engine) as session:
        product = _create_sample_product(session)
        if dependent_kind == "conversion":
            session.add(
                ProductConversion(
                    product_id=product.id,
                    package_label="Caixa c/ 10",
                    units_per_package=10,
                )
            )
        else:
            session.add(
                Lot(
                    product_id=product.id,
                    lot_code="L-DEP",
                    manufacturer="Lab A",
                    expiry_date=date(2027, 3, 15),
                    expiry_status=ExpiryStatus.CONFIRMED,
                )
            )
        session.commit()
        product_id = product.id

    with pytest.raises(IntegrityError), db_engine.begin() as conn:
        conn.execute(text("DELETE FROM products WHERE id = :id"), {"id": product_id})
