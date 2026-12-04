"""Fundamental ORM models for FarmaCAPS (Product, ProductConversion, Lot).

Timestamp convention:
    All ``DateTime`` columns (such as ``Lot.received_at``) store timestamps in UTC.
    Civil dates (such as ``Lot.expiry_date``) use ``datetime.date`` without timezone
    conversion.
"""

from datetime import date, datetime
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

NAMING_CONVENTION: dict[str, str] = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Shared declarative base for FarmaCAPS ORM models."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class ExpiryStatus(StrEnum):
    """Allowed expiry confirmation states for a lot."""

    CONFIRMED = "CONFIRMED"
    UNKNOWN = "UNKNOWN"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class Product(Base):
    """Catalog entry for a medication or health supply."""

    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint("length(trim(name)) > 0", name="products_name_not_empty"),
        CheckConstraint("length(trim(category)) > 0", name="products_category_not_empty"),
        CheckConstraint("length(trim(base_unit)) > 0", name="products_base_unit_not_empty"),
        CheckConstraint(
            "min_stock IS NULL OR (typeof(min_stock) = 'integer' AND min_stock >= 0)",
            name="products_min_stock_non_negative_int",
        ),
        CheckConstraint(
            "target_stock IS NULL OR (typeof(target_stock) = 'integer' AND target_stock >= 0)",
            name="products_target_stock_non_negative_int",
        ),
        CheckConstraint(
            "min_stock IS NULL OR target_stock IS NULL OR target_stock >= min_stock",
            name="products_target_gte_min",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    strength: Mapped[str | None] = mapped_column(String(100), nullable=True)
    presentation: Mapped[str | None] = mapped_column(String(100), nullable=True)
    category: Mapped[str] = mapped_column(String(100), nullable=False)
    base_unit: Mapped[str] = mapped_column(String(50), nullable=False)
    expiry_required: Mapped[bool] = mapped_column(Boolean, nullable=False)
    controlled_flag: Mapped[bool] = mapped_column(Boolean, nullable=False)
    min_stock: Mapped[int | None] = mapped_column(Integer, nullable=True)
    target_stock: Mapped[int | None] = mapped_column(Integer, nullable=True)
    active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("1")
    )
    location: Mapped[str | None] = mapped_column(String(150), nullable=True)

    conversions: Mapped[list["ProductConversion"]] = relationship(
        back_populates="product",
        passive_deletes="all",
    )
    lots: Mapped[list["Lot"]] = relationship(
        back_populates="product",
        passive_deletes="all",
    )


class ProductConversion(Base):
    """Integer conversion from a package label to a product's base unit."""

    __tablename__ = "conversions"
    __table_args__ = (
        CheckConstraint(
            "length(trim(package_label)) > 0",
            name="conversions_package_label_not_empty",
        ),
        CheckConstraint(
            "typeof(units_per_package) = 'integer' AND units_per_package > 0",
            name="conversions_units_per_package_pos_int",
        ),
        UniqueConstraint(
            "product_id",
            "package_label",
            name="uq_conversions_product_id_package_label",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="RESTRICT", name="fk_conversions_product_id"),
        nullable=False,
    )
    package_label: Mapped[str] = mapped_column(String(100), nullable=False)
    units_per_package: Mapped[int] = mapped_column(Integer, nullable=False)
    active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("1")
    )

    product: Mapped["Product"] = relationship(back_populates="conversions")


class Lot(Base):
    """Individual lot associated with a product.

    ``expiry_date`` is stored as a civil date without timezone conversion.
    ``received_at`` follows the UTC timestamp convention.
    """

    __tablename__ = "lots"
    __table_args__ = (
        CheckConstraint(
            "lot_code IS NULL OR length(trim(lot_code)) > 0",
            name="lots_lot_code_not_blank",
        ),
        CheckConstraint(
            "manufacturer IS NULL OR length(trim(manufacturer)) > 0",
            name="lots_manufacturer_not_blank",
        ),
        CheckConstraint(
            "expiry_status IN ('CONFIRMED', 'UNKNOWN', 'NOT_APPLICABLE')",
            name="lots_expiry_status_valid",
        ),
        CheckConstraint(
            "(expiry_status = 'CONFIRMED' AND expiry_date IS NOT NULL) OR "
            "(expiry_status IN ('UNKNOWN', 'NOT_APPLICABLE') AND expiry_date IS NULL)",
            name="lots_expiry_status_date_consistency",
        ),
        Index("ix_lots_product_id_expiry_date", "product_id", "expiry_date"),
        Index(
            "uq_lots_product_lot_manufacturer_confirmed",
            "product_id",
            "lot_code",
            "manufacturer",
            unique=True,
            sqlite_where=text("lot_code IS NOT NULL AND manufacturer IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="RESTRICT", name="fk_lots_product_id"),
        nullable=False,
    )
    lot_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    manufacturer: Mapped[str | None] = mapped_column(String(150), nullable=True)
    expiry_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    expiry_status: Mapped[str] = mapped_column(String(20), nullable=False)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    product: Mapped["Product"] = relationship(back_populates="lots")


class MovementType(StrEnum):
    """Allowed stock movement types."""

    INITIAL_INVENTORY = "INITIAL_INVENTORY"
    RECEIPT = "RECEIPT"
    INTERNAL_CONSUMPTION = "INTERNAL_CONSUMPTION"
    CONSOLIDATED_DISPENSING = "CONSOLIDATED_DISPENSING"
    TRANSFER_IN = "TRANSFER_IN"
    TRANSFER_OUT = "TRANSFER_OUT"
    RETURN_IN = "RETURN_IN"
    RETURN_OUT = "RETURN_OUT"
    LOSS = "LOSS"
    DAMAGE = "DAMAGE"
    EXPIRY_DISPOSAL = "EXPIRY_DISPOSAL"
    ADJUSTMENT_IN = "ADJUSTMENT_IN"
    ADJUSTMENT_OUT = "ADJUSTMENT_OUT"
    REVERSAL = "REVERSAL"


class StockMovement(Base):
    """Header record for a stock ledger movement.

    Timestamp convention:
        ``created_at`` must be supplied in UTC. SQLite does not automatically
        preserve timezone offsets, so callers and services must enforce UTC
        explicitly.

    Provisional limitation:
        ``actor_id`` is a mandatory positive integer identifying the responsible
        professional. Although the ``users`` table already exists, ``actor_id``
        remains without a foreign key until the planned integration phase
        (migrations, fixture adaptation, authentication, and authorization).
    """

    __tablename__ = "stock_movements"
    __table_args__ = (
        UniqueConstraint("operation_key", name="uq_stock_movements_operation_key"),
        UniqueConstraint("reversal_of_id", name="uq_stock_movements_reversal_of_id"),
        CheckConstraint(
            "length(trim(operation_key)) > 0",
            name="stock_movements_operation_key_not_empty",
        ),
        CheckConstraint(
            "movement_type IN ("
            "'INITIAL_INVENTORY', 'RECEIPT', 'INTERNAL_CONSUMPTION', "
            "'CONSOLIDATED_DISPENSING', 'TRANSFER_IN', 'TRANSFER_OUT', "
            "'RETURN_IN', 'RETURN_OUT', 'LOSS', 'DAMAGE', 'EXPIRY_DISPOSAL', "
            "'ADJUSTMENT_IN', 'ADJUSTMENT_OUT', 'REVERSAL')",
            name="stock_movements_movement_type_valid",
        ),
        CheckConstraint(
            "typeof(actor_id) = 'integer' AND actor_id > 0",
            name="stock_movements_actor_id_pos_int",
        ),
        CheckConstraint(
            "reason IS NULL OR length(trim(reason)) > 0",
            name="stock_movements_reason_not_blank",
        ),
        CheckConstraint(
            "document_reference IS NULL OR length(trim(document_reference)) > 0",
            name="stock_movements_document_reference_not_blank",
        ),
        CheckConstraint(
            "movement_type NOT IN ("
            "'ADJUSTMENT_IN', 'ADJUSTMENT_OUT', 'LOSS', 'DAMAGE', "
            "'EXPIRY_DISPOSAL', 'REVERSAL') "
            "OR (reason IS NOT NULL AND length(trim(reason)) > 0)",
            name="stock_movements_reason_required_for_types",
        ),
        CheckConstraint(
            "(movement_type = 'REVERSAL' AND reversal_of_id IS NOT NULL) OR "
            "(movement_type != 'REVERSAL' AND reversal_of_id IS NULL)",
            name="stock_movements_reversal_consistency",
        ),
        CheckConstraint(
            "reversal_of_id IS NULL OR reversal_of_id != id",
            name="stock_movements_no_self_reversal",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    operation_key: Mapped[str] = mapped_column(String(128), nullable=False)
    movement_type: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    document_reference: Mapped[str | None] = mapped_column(String(150), nullable=True)
    reversal_of_id: Mapped[int | None] = mapped_column(
        ForeignKey(
            "stock_movements.id",
            ondelete="RESTRICT",
            name="fk_stock_movements_reversal_of_id",
        ),
        nullable=True,
    )

    items: Mapped[list["StockMovementItem"]] = relationship(
        back_populates="movement",
        passive_deletes="all",
    )
    reversed_movement: Mapped["StockMovement | None"] = relationship(
        remote_side="StockMovement.id",
        foreign_keys=[reversal_of_id],
    )


class StockMovementItem(Base):
    """Per-lot quantity delta line belonging to a StockMovement.

    Quantities are expressed in the product's base stock unit:
    positive values represent stock inflows and negative values represent
    outflows. Zero is forbidden.
    """

    __tablename__ = "stock_movement_items"
    __table_args__ = (
        CheckConstraint(
            "typeof(quantity_delta) = 'integer' AND quantity_delta != 0",
            name="stock_movement_items_quantity_delta_nonzero_int",
        ),
        UniqueConstraint(
            "movement_id",
            "lot_id",
            name="uq_stock_movement_items_movement_id_lot_id",
        ),
        Index("ix_stock_movement_items_lot_id", "lot_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    movement_id: Mapped[int] = mapped_column(
        ForeignKey(
            "stock_movements.id",
            ondelete="RESTRICT",
            name="fk_stock_movement_items_movement_id",
        ),
        nullable=False,
    )
    lot_id: Mapped[int] = mapped_column(
        ForeignKey(
            "lots.id",
            ondelete="RESTRICT",
            name="fk_stock_movement_items_lot_id",
        ),
        nullable=False,
    )
    quantity_delta: Mapped[int] = mapped_column(Integer, nullable=False)

    movement: Mapped["StockMovement"] = relationship(back_populates="items")
    lot: Mapped["Lot"] = relationship()


class UserRole(StrEnum):
    """Access profile identifiers for future authentication and authorization.

    This enumeration defines stable textual role names only and does not
    constitute an authorization mechanism by itself.
    """

    TECHNICAL_ADMIN = "TECHNICAL_ADMIN"
    NURSING_COORDINATOR = "NURSING_COORDINATOR"
    NURSING_TECHNICIAN = "NURSING_TECHNICIAN"
    READ_ONLY = "READ_ONLY"


class User(Base):
    """Persistent user account infrastructure (without authentication yet).

    ``password_hash`` is strictly a storage column for future Argon2id hashes;
    this model does not hash, verify, or normalize credentials, and no default
    or administrative users are provisioned automatically.
    ``created_at`` follows the UTC timestamp convention.
    """

    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("username", name="uq_users_username"),
        CheckConstraint(
            "typeof(username) = 'text' "
            "AND instr(username, char(0)) = 0 "
            "AND length(username) BETWEEN 3 AND 64 "
            "AND username NOT GLOB '*[^a-z0-9._-]*'",
            name="users_username_canonical_format",
        ),
        CheckConstraint(
            "typeof(display_name) = 'text' "
            "AND instr(display_name, char(0)) = 0 "
            "AND length(trim(display_name, "
            "char(9) || char(10) || char(11) || char(12) || char(13) || char(32))) > 0 "
            "AND length(display_name) <= 150",
            name="users_display_name_valid",
        ),
        CheckConstraint(
            "typeof(password_hash) = 'text' "
            "AND instr(password_hash, char(0)) = 0 "
            "AND length(trim(password_hash, "
            "char(9) || char(10) || char(11) || char(12) || char(13) || char(32))) > 0",
            name="users_password_hash_not_empty",
        ),
        CheckConstraint(
            "role IN ('TECHNICAL_ADMIN', 'NURSING_COORDINATOR', "
            "'NURSING_TECHNICIAN', 'READ_ONLY')",
            name="users_role_valid",
        ),
        CheckConstraint(
            "typeof(active) = 'integer' AND active IN (0, 1)",
            name="users_active_boolean",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False)
    display_name: Mapped[str] = mapped_column(String(150), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(512), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AuditEventType(StrEnum):
    """Allowed audit event types for stock ledger operations."""

    STOCK_MOVEMENT_REGISTERED = "STOCK_MOVEMENT_REGISTERED"
    STOCK_MOVEMENT_REVERSED = "STOCK_MOVEMENT_REVERSED"


class AuditEvent(Base):
    """Transactional audit event linked 1:1 to a StockMovement.

    ``actor_id`` remains a provisional positive integer without a foreign key to
    ``users.id`` until authentication and authorization are integrated.
    ``occurred_at`` follows the UTC timestamp convention.
    """

    __tablename__ = "audit_events"
    __table_args__ = (
        UniqueConstraint("movement_id", name="uq_audit_events_movement_id"),
        CheckConstraint(
            "event_type IN ('STOCK_MOVEMENT_REGISTERED', 'STOCK_MOVEMENT_REVERSED')",
            name="audit_events_event_type_valid",
        ),
        CheckConstraint(
            "typeof(actor_id) = 'integer' AND actor_id > 0",
            name="audit_events_actor_id_pos_int",
        ),
        Index("ix_audit_events_occurred_at", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_id: Mapped[int] = mapped_column(Integer, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    movement_id: Mapped[int] = mapped_column(
        ForeignKey(
            "stock_movements.id",
            ondelete="RESTRICT",
            name="fk_audit_events_movement_id",
        ),
        nullable=False,
    )

    movement: Mapped["StockMovement"] = relationship()



