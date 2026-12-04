"""Transactional catalog management service for FarmaCAPS.

Protects historical ledger interpretability at the application layer (FC-004):
- Prevents changing a product's ``base_unit`` when any lot of that product has
  ledger history (``StockMovementItem``) or when any ``ProductConversion``
  (active or inactive) is registered for the product.
- Prevents reassigning a ``Lot`` to another ``Product`` when the lot has any
  ledger history.

Complementary database-level immutability triggers remain pending for the
migrations phase; this service alone does not prevent direct SQLite tampering.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import Enum
from typing import Final, TypeGuard

from sqlalchemy import Engine, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, selectinload

from farmacaps.infrastructure.database import SQLITE_BEGIN_IMMEDIATE_OPTION
from farmacaps.infrastructure.models import (
    ExpiryStatus,
    Lot,
    Product,
    ProductConversion,
    StockMovementItem,
)

SQLITE_INT64_MAX: Final[int] = 2**63 - 1


class _UnsetType(Enum):
    UNSET = "UNSET"


UNSET: Final[_UnsetType] = _UnsetType.UNSET


class CatalogServiceError(Exception):
    """Base exception for catalog service business and operational errors."""


class InvalidCatalogDataError(CatalogServiceError):
    """Raised when catalog input violates structural, type, or domain rules."""


class ProductNotFoundError(CatalogServiceError):
    """Raised when a referenced product does not exist."""


class LotNotFoundError(CatalogServiceError):
    """Raised when a referenced lot does not exist."""


class CatalogConflictError(CatalogServiceError):
    """Raised when a catalog operation violates a uniqueness constraint."""


class ImmutableHistoryError(CatalogServiceError):
    """Raised when a catalog change would compromise historical ledger meaning."""


class DatabaseLockedError(CatalogServiceError):
    """Raised when SQLite cannot acquire a lock within the configured busy timeout."""


@dataclass(frozen=True, slots=True)
class ProductSnapshot:
    """Immutable read-only view of a persisted Product."""

    id: int
    name: str
    strength: str | None
    presentation: str | None
    category: str
    base_unit: str
    expiry_required: bool
    controlled_flag: bool
    min_stock: int | None
    target_stock: int | None
    active: bool
    location: str | None
    identity_revision: int


@dataclass(frozen=True, slots=True)
class LotSnapshot:
    """Immutable read-only view of a persisted Lot and its product identity."""

    id: int
    product_id: int
    product_base_unit: str
    product_identity_revision: int
    identity_revision: int
    lot_code: str | None
    manufacturer: str | None
    expiry_date: date | None
    expiry_status: ExpiryStatus
    received_at: datetime | None


@dataclass(frozen=True, slots=True)
class ConversionSnapshot:
    """Immutable read-only view of a persisted ProductConversion."""

    id: int
    product_id: int
    package_label: str
    units_per_package: int
    active: bool


@dataclass(frozen=True, slots=True)
class CreateProductRequest:
    """Input contract for registering a new product."""

    name: str
    category: str
    base_unit: str
    expiry_required: bool
    controlled_flag: bool
    strength: str | None = None
    presentation: str | None = None
    min_stock: int | None = None
    target_stock: int | None = None
    active: bool = True
    location: str | None = None


@dataclass(frozen=True, slots=True)
class CreateLotRequest:
    """Input contract for registering a new lot (does not create stock balance)."""

    product_id: int
    expiry_status: ExpiryStatus
    lot_code: str | None = None
    manufacturer: str | None = None
    expiry_date: date | None = None
    received_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class CreateConversionRequest:
    """Input contract for registering a package-to-base-unit conversion."""

    product_id: int
    package_label: str
    units_per_package: int
    active: bool = True


@dataclass(frozen=True, slots=True)
class UpdateProductOperationalParamsRequest:
    """Controlled update of a product's operational parameters only."""

    product_id: int
    min_stock: int | None | _UnsetType = UNSET
    target_stock: int | None | _UnsetType = UNSET
    location: str | None | _UnsetType = UNSET
    active: bool | _UnsetType = UNSET


@dataclass(frozen=True, slots=True)
class ChangeProductBaseUnitRequest:
    """Input contract for changing a product's base stock unit when permitted."""

    product_id: int
    new_base_unit: str


@dataclass(frozen=True, slots=True)
class ReassignLotProductRequest:
    """Input contract for reassigning a lot to another product when permitted."""

    lot_id: int
    target_product_id: int


def _is_strict_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_valid_positive_id(value: object) -> TypeGuard[int]:
    return _is_strict_int(value) and 1 <= value <= SQLITE_INT64_MAX


def _is_valid_non_negative_int(value: object) -> TypeGuard[int]:
    return _is_strict_int(value) and 0 <= value <= SQLITE_INT64_MAX


def _is_strict_date(value: object) -> TypeGuard[date]:
    return isinstance(value, date) and not isinstance(value, datetime)


def _is_database_locked_error(exc: OperationalError) -> bool:
    message = str(exc.orig).lower() if exc.orig is not None else str(exc).lower()
    return "locked" in message or "busy" in message


def _require_non_empty_text(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidCatalogDataError(f"{field_name} deve ser um texto obrigatório não vazio.")
    return value


def _validate_optional_text(value: object, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise InvalidCatalogDataError(f"{field_name} não pode ser vazio quando informado.")
    return value


def _validate_stock_thresholds(
    min_stock: int | None,
    target_stock: int | None,
) -> None:
    if min_stock is not None and not _is_valid_non_negative_int(min_stock):
        raise InvalidCatalogDataError(
            "min_stock deve ser um inteiro não negativo dentro dos limites do SQLite."
        )
    if target_stock is not None and not _is_valid_non_negative_int(target_stock):
        raise InvalidCatalogDataError(
            "target_stock deve ser um inteiro não negativo dentro dos limites do SQLite."
        )
    if min_stock is not None and target_stock is not None and target_stock < min_stock:
        raise InvalidCatalogDataError(
            "target_stock não pode ser inferior a min_stock."
        )


def _to_product_snapshot(product: Product) -> ProductSnapshot:
    return ProductSnapshot(
        id=product.id,
        name=product.name,
        strength=product.strength,
        presentation=product.presentation,
        category=product.category,
        base_unit=product.base_unit,
        expiry_required=product.expiry_required,
        controlled_flag=product.controlled_flag,
        min_stock=product.min_stock,
        target_stock=product.target_stock,
        active=product.active,
        location=product.location,
        identity_revision=product.identity_revision,
    )


def _normalize_stored_utc_datetime(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _to_lot_snapshot(lot: Lot, product: Product) -> LotSnapshot:
    return LotSnapshot(
        id=lot.id,
        product_id=lot.product_id,
        product_base_unit=product.base_unit,
        product_identity_revision=product.identity_revision,
        identity_revision=lot.identity_revision,
        lot_code=lot.lot_code,
        manufacturer=lot.manufacturer,
        expiry_date=lot.expiry_date,
        expiry_status=ExpiryStatus(lot.expiry_status),
        received_at=_normalize_stored_utc_datetime(lot.received_at),
    )


def _to_conversion_snapshot(conversion: ProductConversion) -> ConversionSnapshot:
    return ConversionSnapshot(
        id=conversion.id,
        product_id=conversion.product_id,
        package_label=conversion.package_label,
        units_per_package=conversion.units_per_package,
        active=conversion.active,
    )


class CatalogService:
    """Transactional service for managing products, lots, and unit conversions."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    @contextmanager
    def _immediate_write_session(self) -> Iterator[Session]:
        """Acquire a BEGIN IMMEDIATE write transaction on a single SQLite connection."""
        try:
            with self._engine.connect() as base_conn:
                conn = base_conn.execution_options(**{SQLITE_BEGIN_IMMEDIATE_OPTION: True})
                with Session(bind=conn, autoflush=False) as session, session.begin():
                    # Acquire SQLite RESERVED write lock before any check or mutation.
                    session.connection()
                    yield session
        except OperationalError as exc:
            if _is_database_locked_error(exc):
                raise DatabaseLockedError(
                    "Banco temporariamente indisponível por bloqueio."
                ) from exc
            raise

    def get_product(self, product_id: int) -> ProductSnapshot:
        """Return an immutable snapshot of an existing product."""
        if not _is_valid_positive_id(product_id):
            raise InvalidCatalogDataError("product_id deve ser um inteiro positivo válido.")
        try:
            with Session(self._engine) as session, session.begin():
                product = session.get(Product, product_id)
                if product is None:
                    raise ProductNotFoundError(f"Produto {product_id} não encontrado.")
                return _to_product_snapshot(product)
        except OperationalError as exc:
            if _is_database_locked_error(exc):
                raise DatabaseLockedError(
                    "Banco temporariamente indisponível por bloqueio."
                ) from exc
            raise

    def get_lot(self, lot_id: int) -> LotSnapshot:
        """Return an immutable snapshot of an existing lot and its product identity."""
        if not _is_valid_positive_id(lot_id):
            raise InvalidCatalogDataError("lot_id deve ser um inteiro positivo válido.")
        try:
            with Session(self._engine) as session, session.begin():
                lot = session.scalar(
                    select(Lot).options(selectinload(Lot.product)).where(Lot.id == lot_id)
                )
                if lot is None:
                    raise LotNotFoundError(f"Lote {lot_id} não encontrado.")
                return _to_lot_snapshot(lot, lot.product)
        except OperationalError as exc:
            if _is_database_locked_error(exc):
                raise DatabaseLockedError(
                    "Banco temporariamente indisponível por bloqueio."
                ) from exc
            raise

    def create_product(self, request: CreateProductRequest) -> ProductSnapshot:
        """Validate and persist a new product."""
        name = _require_non_empty_text(request.name, "name")
        category = _require_non_empty_text(request.category, "category")
        base_unit = _require_non_empty_text(request.base_unit, "base_unit")
        strength = _validate_optional_text(request.strength, "strength")
        presentation = _validate_optional_text(request.presentation, "presentation")
        location = _validate_optional_text(request.location, "location")

        if not isinstance(request.expiry_required, bool):
            raise InvalidCatalogDataError("expiry_required deve ser booleano.")
        if not isinstance(request.controlled_flag, bool):
            raise InvalidCatalogDataError("controlled_flag deve ser booleano.")
        if not isinstance(request.active, bool):
            raise InvalidCatalogDataError("active deve ser booleano.")

        _validate_stock_thresholds(request.min_stock, request.target_stock)

        with self._immediate_write_session() as session:
            product = Product(
                name=name,
                strength=strength,
                presentation=presentation,
                category=category,
                base_unit=base_unit,
                expiry_required=request.expiry_required,
                controlled_flag=request.controlled_flag,
                min_stock=request.min_stock,
                target_stock=request.target_stock,
                active=request.active,
                location=location,
                identity_revision=0,
            )
            session.add(product)
            try:
                session.flush()
            except IntegrityError as exc:
                raise InvalidCatalogDataError("Falha de integridade ao cadastrar produto.") from exc
            snapshot = _to_product_snapshot(product)

        return snapshot

    def create_lot(self, request: CreateLotRequest) -> LotSnapshot:
        """Validate and persist a new lot without generating any stock balance."""
        if not _is_valid_positive_id(request.product_id):
            raise InvalidCatalogDataError("product_id deve ser um inteiro positivo válido.")

        expiry_status = self._validate_expiry_status(request.expiry_status)
        lot_code = _validate_optional_text(request.lot_code, "lot_code")
        manufacturer = _validate_optional_text(request.manufacturer, "manufacturer")
        self._validate_expiry_date_consistency(expiry_status, request.expiry_date)

        received_at_utc: datetime | None = None
        if request.received_at is not None:
            if (
                not isinstance(request.received_at, datetime)
                or request.received_at.tzinfo is None
                or request.received_at.utcoffset() is None
            ):
                raise InvalidCatalogDataError(
                    "received_at deve ser um datetime com deslocamento de fuso horário válido."
                )
            received_at_utc = request.received_at.astimezone(UTC)

        with self._immediate_write_session() as session:
            product = session.get(Product, request.product_id)
            if product is None:
                raise ProductNotFoundError(f"Produto {request.product_id} não encontrado.")

            self._validate_lot_expiry_compatibility(product=product, expiry_status=expiry_status)

            lot = Lot(
                product_id=product.id,
                lot_code=lot_code,
                manufacturer=manufacturer,
                expiry_date=request.expiry_date,
                expiry_status=expiry_status.value,
                received_at=received_at_utc,
                identity_revision=0,
            )
            session.add(lot)
            try:
                session.flush()
            except IntegrityError as exc:
                raise CatalogConflictError(
                    f"Lote já cadastrado para o produto {request.product_id} com o mesmo código e "
                    "fabricante."
                ) from exc
            snapshot = _to_lot_snapshot(lot, product)

        return snapshot

    def create_conversion(self, request: CreateConversionRequest) -> ConversionSnapshot:
        """Validate and persist a package-to-base-unit conversion."""
        if not _is_valid_positive_id(request.product_id):
            raise InvalidCatalogDataError("product_id deve ser um inteiro positivo válido.")
        package_label = _require_non_empty_text(request.package_label, "package_label")
        if not _is_valid_positive_id(request.units_per_package):
            raise InvalidCatalogDataError(
                "units_per_package deve ser um inteiro positivo dentro dos limites do SQLite."
            )
        if not isinstance(request.active, bool):
            raise InvalidCatalogDataError("active deve ser booleano.")

        with self._immediate_write_session() as session:
            product = session.get(Product, request.product_id)
            if product is None:
                raise ProductNotFoundError(f"Produto {request.product_id} não encontrado.")

            conversion = ProductConversion(
                product_id=product.id,
                package_label=package_label,
                units_per_package=request.units_per_package,
                active=request.active,
            )
            session.add(conversion)
            try:
                session.flush()
            except IntegrityError as exc:
                raise CatalogConflictError(
                    f"Conversão '{package_label}' já cadastrada para o produto "
                    f"{request.product_id}."
                ) from exc
            snapshot = _to_conversion_snapshot(conversion)

        return snapshot

    def update_product_operational_params(
        self,
        request: UpdateProductOperationalParamsRequest,
    ) -> ProductSnapshot:
        """Update min_stock, target_stock, location, and/or active status of a product."""
        if not _is_valid_positive_id(request.product_id):
            raise InvalidCatalogDataError("product_id deve ser um inteiro positivo válido.")

        if request.min_stock is not UNSET and request.min_stock is not None and not (
            _is_valid_non_negative_int(request.min_stock)
        ):
            raise InvalidCatalogDataError(
                "min_stock deve ser None ou um inteiro não negativo dentro dos limites do SQLite."
            )
        if request.target_stock is not UNSET and request.target_stock is not None and not (
            _is_valid_non_negative_int(request.target_stock)
        ):
            raise InvalidCatalogDataError(
                "target_stock deve ser None ou um inteiro não negativo dentro dos limites do "
                "SQLite."
            )
        if request.location is not UNSET:
            _validate_optional_text(request.location, "location")
        if request.active is not UNSET and not isinstance(request.active, bool):
            raise InvalidCatalogDataError("active deve ser booleano.")

        with self._immediate_write_session() as session:
            product = session.get(Product, request.product_id)
            if product is None:
                raise ProductNotFoundError(f"Produto {request.product_id} não encontrado.")

            effective_min = (
                product.min_stock if request.min_stock is UNSET else request.min_stock
            )
            effective_target = (
                product.target_stock if request.target_stock is UNSET else request.target_stock
            )
            _validate_stock_thresholds(effective_min, effective_target)

            if request.min_stock is not UNSET:
                product.min_stock = request.min_stock
            if request.target_stock is not UNSET:
                product.target_stock = request.target_stock
            if request.location is not UNSET:
                product.location = request.location
            if request.active is not UNSET:
                product.active = request.active

            try:
                session.flush()
            except IntegrityError as exc:
                raise InvalidCatalogDataError(
                    "Falha de integridade ao atualizar parâmetros operacionais do produto."
                ) from exc
            snapshot = _to_product_snapshot(product)

        return snapshot

    def change_product_base_unit(
        self,
        request: ChangeProductBaseUnitRequest,
    ) -> ProductSnapshot:
        """Change a product's base_unit only if no ledger history or conversions exist."""
        if not _is_valid_positive_id(request.product_id):
            raise InvalidCatalogDataError("product_id deve ser um inteiro positivo válido.")
        new_base_unit = _require_non_empty_text(request.new_base_unit, "new_base_unit")

        with self._immediate_write_session() as session:
            product = session.get(Product, request.product_id)
            if product is None:
                raise ProductNotFoundError(f"Produto {request.product_id} não encontrado.")

            if product.base_unit == new_base_unit:
                return _to_product_snapshot(product)

            has_movement_history = (
                session.scalar(
                    select(StockMovementItem.id)
                    .join(Lot, StockMovementItem.lot_id == Lot.id)
                    .where(Lot.product_id == product.id)
                    .limit(1)
                )
                is not None
            )
            if has_movement_history:
                raise ImmutableHistoryError(
                    f"Não é permitido alterar a unidade básica do produto {product.id} porque "
                    "existe histórico de movimentações em seus lotes."
                )

            has_conversions = (
                session.scalar(
                    select(ProductConversion.id)
                    .where(ProductConversion.product_id == product.id)
                    .limit(1)
                )
                is not None
            )
            if has_conversions:
                raise ImmutableHistoryError(
                    f"Não é permitido alterar a unidade básica do produto {product.id} enquanto "
                    "existirem conversões de embalagem cadastradas."
                )

            if product.identity_revision >= SQLITE_INT64_MAX:
                raise InvalidCatalogDataError(
                    f"Revisão de identidade do produto {product.id} excederia o limite inteiro do "
                    "SQLite."
                )

            product.base_unit = new_base_unit
            product.identity_revision += 1
            try:
                session.flush()
            except IntegrityError as exc:
                raise InvalidCatalogDataError(
                    "Falha de integridade ao alterar unidade básica do produto."
                ) from exc
            snapshot = _to_product_snapshot(product)

        return snapshot

    def reassign_lot_product(self, request: ReassignLotProductRequest) -> LotSnapshot:
        """Reassign a lot to another product only if the lot has no ledger history."""
        if not _is_valid_positive_id(request.lot_id):
            raise InvalidCatalogDataError("lot_id deve ser um inteiro positivo válido.")
        if not _is_valid_positive_id(request.target_product_id):
            raise InvalidCatalogDataError("target_product_id deve ser um inteiro positivo válido.")

        with self._immediate_write_session() as session:
            lot = session.get(Lot, request.lot_id)
            if lot is None:
                raise LotNotFoundError(f"Lote {request.lot_id} não encontrado.")

            target_product = session.get(Product, request.target_product_id)
            if target_product is None:
                raise ProductNotFoundError(f"Produto {request.target_product_id} não encontrado.")

            if lot.product_id == target_product.id:
                return _to_lot_snapshot(lot, target_product)

            has_movement_history = (
                session.scalar(
                    select(StockMovementItem.id)
                    .where(StockMovementItem.lot_id == lot.id)
                    .limit(1)
                )
                is not None
            )
            if has_movement_history:
                raise ImmutableHistoryError(
                    f"Não é permitido reassociar o lote {lot.id} porque já existe histórico de "
                    "movimentações."
                )

            self._validate_lot_expiry_compatibility(
                product=target_product,
                expiry_status=ExpiryStatus(lot.expiry_status),
            )

            if lot.identity_revision >= SQLITE_INT64_MAX:
                raise InvalidCatalogDataError(
                    f"Revisão de identidade do lote {lot.id} excederia o limite inteiro do SQLite."
                )

            lot.product_id = target_product.id
            lot.identity_revision += 1
            try:
                session.flush()
            except IntegrityError as exc:
                raise CatalogConflictError(
                    f"Não é possível reassociar o lote {request.lot_id} ao produto "
                    f"{request.target_product_id} por conflito de unicidade."
                ) from exc
            snapshot = _to_lot_snapshot(lot, target_product)

        return snapshot

    @staticmethod
    def _validate_expiry_status(value: object) -> ExpiryStatus:
        if isinstance(value, ExpiryStatus):
            return value
        if isinstance(value, str):
            try:
                return ExpiryStatus(value)
            except ValueError as exc:
                raise InvalidCatalogDataError(f"expiry_status inválido: {value!r}.") from exc
        raise InvalidCatalogDataError(f"expiry_status inválido: {value!r}.")

    @staticmethod
    def _validate_expiry_date_consistency(
        expiry_status: ExpiryStatus,
        expiry_date: date | None,
    ) -> None:
        if expiry_status == ExpiryStatus.CONFIRMED:
            if not _is_strict_date(expiry_date):
                raise InvalidCatalogDataError(
                    "expiry_status CONFIRMED exige expiry_date como data civil (datetime.date)."
                )
        elif expiry_date is not None:
            raise InvalidCatalogDataError(
                f"expiry_status {expiry_status.value} exige expiry_date nula."
            )

    @staticmethod
    def _validate_lot_expiry_compatibility(
        *,
        product: Product,
        expiry_status: ExpiryStatus,
    ) -> None:
        if product.expiry_required and expiry_status == ExpiryStatus.NOT_APPLICABLE:
            raise InvalidCatalogDataError(
                f"Produto '{product.name}' exige controle de validade e não aceita "
                "expiry_status NOT_APPLICABLE."
            )
