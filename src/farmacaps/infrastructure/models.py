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
        CheckConstraint(
            "typeof(identity_revision) = 'integer' AND identity_revision >= 0",
            name="products_identity_revision_non_negative_int",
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
    identity_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )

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
        CheckConstraint(
            "typeof(identity_revision) = 'integer' AND identity_revision >= 0",
            name="lots_identity_revision_non_negative_int",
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
    identity_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )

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


class InventoryStatus(StrEnum):
    """Lifecycle states for a physical inventory session."""

    OPEN = "OPEN"
    APPROVED = "APPROVED"
    CANCELLED = "CANCELLED"


class InventorySession(Base):
    """Partial physical inventory session covering selected lots.

    Operator identifiers (``opened_by_id``, ``approved_by_id``,
    ``cancelled_by_id``) remain provisional positive integers without foreign
    keys to ``users.id`` until authentication and migrations are integrated.
    Timestamps follow the UTC convention.
    """

    __tablename__ = "inventory_sessions"
    __table_args__ = (
        UniqueConstraint("operation_key", name="uq_inventory_sessions_operation_key"),
        UniqueConstraint(
            "adjustment_in_movement_id",
            name="uq_inventory_sessions_adjustment_in_movement_id",
        ),
        UniqueConstraint(
            "adjustment_out_movement_id",
            name="uq_inventory_sessions_adjustment_out_movement_id",
        ),
        CheckConstraint(
            "typeof(operation_key) = 'text' AND length(trim(operation_key)) > 0",
            name="inventory_sessions_operation_key_not_empty",
        ),
        CheckConstraint(
            "status IN ('OPEN', 'APPROVED', 'CANCELLED')",
            name="inventory_sessions_status_valid",
        ),
        CheckConstraint(
            "typeof(opened_by_id) = 'integer' AND opened_by_id > 0",
            name="inventory_sessions_opened_by_id_pos_int",
        ),
        CheckConstraint(
            "typeof(count_revision) = 'integer' AND count_revision >= 0",
            name="inventory_sessions_count_revision_non_negative_int",
        ),
        CheckConstraint(
            "approved_by_id IS NULL OR (typeof(approved_by_id) = 'integer' AND approved_by_id > 0)",
            name="inventory_sessions_approved_by_id_pos_int",
        ),
        CheckConstraint(
            "cancelled_by_id IS NULL OR "
            "(typeof(cancelled_by_id) = 'integer' AND cancelled_by_id > 0)",
            name="inventory_sessions_cancelled_by_id_pos_int",
        ),
        CheckConstraint(
            "approval_reason IS NULL OR "
            "(typeof(approval_reason) = 'text' AND length(trim(approval_reason)) > 0)",
            name="inventory_sessions_approval_reason_not_blank",
        ),
        CheckConstraint(
            "cancellation_reason IS NULL OR "
            "(typeof(cancellation_reason) = 'text' AND length(trim(cancellation_reason)) > 0)",
            name="inventory_sessions_cancellation_reason_not_blank",
        ),
        CheckConstraint(
            "adjustment_in_movement_id IS NULL OR adjustment_out_movement_id IS NULL OR "
            "adjustment_in_movement_id != adjustment_out_movement_id",
            name="inventory_sessions_distinct_adjustments",
        ),
        CheckConstraint(
            "(status = 'OPEN' "
            "AND approved_by_id IS NULL AND approved_at IS NULL AND approval_reason IS NULL "
            "AND cancelled_by_id IS NULL AND cancelled_at IS NULL "
            "AND cancellation_reason IS NULL "
            "AND adjustment_in_movement_id IS NULL AND adjustment_out_movement_id IS NULL) "
            "OR (status = 'APPROVED' "
            "AND approved_by_id IS NOT NULL AND approved_at IS NOT NULL "
            "AND approval_reason IS NOT NULL "
            "AND cancelled_by_id IS NULL AND cancelled_at IS NULL "
            "AND cancellation_reason IS NULL) "
            "OR (status = 'CANCELLED' "
            "AND cancelled_by_id IS NOT NULL AND cancelled_at IS NOT NULL "
            "AND cancellation_reason IS NOT NULL "
            "AND approved_by_id IS NULL AND approved_at IS NULL AND approval_reason IS NULL "
            "AND adjustment_in_movement_id IS NULL AND adjustment_out_movement_id IS NULL)",
            name="inventory_sessions_status_fields_consistency",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    operation_key: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    count_revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    opened_by_id: Mapped[int] = mapped_column(Integer, nullable=False)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    approved_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approval_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    cancelled_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancellation_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    adjustment_in_movement_id: Mapped[int | None] = mapped_column(
        ForeignKey(
            "stock_movements.id",
            ondelete="RESTRICT",
            name="fk_inventory_sessions_adjustment_in_movement_id",
        ),
        nullable=True,
    )
    adjustment_out_movement_id: Mapped[int | None] = mapped_column(
        ForeignKey(
            "stock_movements.id",
            ondelete="RESTRICT",
            name="fk_inventory_sessions_adjustment_out_movement_id",
        ),
        nullable=True,
    )

    lines: Mapped[list["InventoryLine"]] = relationship(
        back_populates="inventory",
        passive_deletes="all",
    )


class InventoryLine(Base):
    """Per-lot expected snapshot and physical count line inside an InventorySession."""

    __tablename__ = "inventory_lines"
    __table_args__ = (
        UniqueConstraint(
            "inventory_id",
            "lot_id",
            name="uq_inventory_lines_inventory_id_lot_id",
        ),
        CheckConstraint(
            "typeof(expected_base_unit) = 'text' AND length(trim(expected_base_unit)) > 0",
            name="inventory_lines_expected_base_unit_not_empty",
        ),
        CheckConstraint(
            "typeof(expected_quantity) = 'integer' AND expected_quantity >= 0",
            name="inventory_lines_expected_quantity_non_negative_int",
        ),
        CheckConstraint(
            "counted_quantity IS NULL OR "
            "(typeof(counted_quantity) = 'integer' AND counted_quantity >= 0)",
            name="inventory_lines_counted_quantity_non_negative_int",
        ),
        CheckConstraint(
            "counted_by_id IS NULL OR (typeof(counted_by_id) = 'integer' AND counted_by_id > 0)",
            name="inventory_lines_counted_by_id_pos_int",
        ),
        CheckConstraint(
            "discrepancy_reason IS NULL OR "
            "(typeof(discrepancy_reason) = 'text' AND length(trim(discrepancy_reason)) > 0)",
            name="inventory_lines_discrepancy_reason_not_blank",
        ),
        CheckConstraint(
            "(counted_quantity IS NULL AND counted_by_id IS NULL AND counted_at IS NULL) "
            "OR (counted_quantity IS NOT NULL AND counted_by_id IS NOT NULL "
            "AND counted_at IS NOT NULL)",
            name="inventory_lines_count_fields_consistency",
        ),
        CheckConstraint(
            "typeof(expected_product_revision) = 'integer' AND expected_product_revision >= 0",
            name="inventory_lines_expected_product_revision_non_negative_int",
        ),
        CheckConstraint(
            "typeof(expected_lot_revision) = 'integer' AND expected_lot_revision >= 0",
            name="inventory_lines_expected_lot_revision_non_negative_int",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    inventory_id: Mapped[int] = mapped_column(
        ForeignKey(
            "inventory_sessions.id",
            ondelete="RESTRICT",
            name="fk_inventory_lines_inventory_id",
        ),
        nullable=False,
    )
    lot_id: Mapped[int] = mapped_column(
        ForeignKey(
            "lots.id",
            ondelete="RESTRICT",
            name="fk_inventory_lines_lot_id",
        ),
        nullable=False,
    )
    expected_product_id: Mapped[int] = mapped_column(
        ForeignKey(
            "products.id",
            ondelete="RESTRICT",
            name="fk_inventory_lines_expected_product_id",
        ),
        nullable=False,
    )
    expected_base_unit: Mapped[str] = mapped_column(String(50), nullable=False)
    expected_product_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    expected_lot_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    expected_quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    expected_last_movement_item_id: Mapped[int | None] = mapped_column(
        ForeignKey(
            "stock_movement_items.id",
            ondelete="RESTRICT",
            name="fk_inventory_lines_expected_last_movement_item_id",
        ),
        nullable=True,
    )
    counted_quantity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    counted_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    counted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    discrepancy_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)

    inventory: Mapped["InventorySession"] = relationship(back_populates="lines")
    lot: Mapped["Lot"] = relationship()
    expected_product: Mapped["Product"] = relationship()


class ReplenishmentStatus(StrEnum):
    """Lifecycle states for a replenishment request.

    Only ``DRAFT``, ``FORWARDED``, and ``CANCELLED`` are persisted in SQLite.
    ``PARTIALLY_RECEIVED`` and ``FULLY_RECEIVED`` are derived from net receipts
    (excluding full reversals) so stored state cannot drift after reversals.
    """

    DRAFT = "DRAFT"
    FORWARDED = "FORWARDED"
    PARTIALLY_RECEIVED = "PARTIALLY_RECEIVED"
    FULLY_RECEIVED = "FULLY_RECEIVED"
    CANCELLED = "CANCELLED"


class ReplenishmentRequest(Base):
    """Auxiliary replenishment request header.

    Operator identifiers (``created_by_id``, ``forwarded_by_id``,
    ``cancelled_by_id``) remain provisional positive integers without foreign
    keys to ``users.id`` until authentication and migrations are integrated.
    Timestamps follow the UTC convention.
    """

    __tablename__ = "replenishment_requests"
    __table_args__ = (
        UniqueConstraint("operation_key", name="uq_replenishment_requests_operation_key"),
        CheckConstraint(
            "typeof(operation_key) = 'text' AND length(trim(operation_key)) > 0",
            name="replenishment_requests_operation_key_not_empty",
        ),
        CheckConstraint(
            "status IN ('DRAFT', 'FORWARDED', 'CANCELLED')",
            name="replenishment_requests_status_valid",
        ),
        CheckConstraint(
            "typeof(created_by_id) = 'integer' AND created_by_id > 0",
            name="replenishment_requests_created_by_id_pos_int",
        ),
        CheckConstraint(
            "forwarded_by_id IS NULL OR "
            "(typeof(forwarded_by_id) = 'integer' AND forwarded_by_id > 0)",
            name="replenishment_requests_forwarded_by_id_pos_int",
        ),
        CheckConstraint(
            "cancelled_by_id IS NULL OR "
            "(typeof(cancelled_by_id) = 'integer' AND cancelled_by_id > 0)",
            name="replenishment_requests_cancelled_by_id_pos_int",
        ),
        CheckConstraint(
            "document_reference IS NULL OR "
            "(typeof(document_reference) = 'text' AND length(trim(document_reference)) > 0)",
            name="replenishment_requests_document_reference_not_blank",
        ),
        CheckConstraint(
            "cancellation_reason IS NULL OR "
            "(typeof(cancellation_reason) = 'text' AND length(trim(cancellation_reason)) > 0)",
            name="replenishment_requests_cancellation_reason_not_blank",
        ),
        CheckConstraint(
            "(status = 'DRAFT' "
            "AND forwarded_by_id IS NULL AND forwarded_at IS NULL "
            "AND cancelled_by_id IS NULL AND cancelled_at IS NULL "
            "AND cancellation_reason IS NULL) "
            "OR (status = 'FORWARDED' "
            "AND forwarded_by_id IS NOT NULL AND forwarded_at IS NOT NULL "
            "AND cancelled_by_id IS NULL AND cancelled_at IS NULL "
            "AND cancellation_reason IS NULL) "
            "OR (status = 'CANCELLED' "
            "AND cancelled_by_id IS NOT NULL AND cancelled_at IS NOT NULL "
            "AND cancellation_reason IS NOT NULL "
            "AND ((forwarded_by_id IS NULL AND forwarded_at IS NULL) "
            "OR (forwarded_by_id IS NOT NULL AND forwarded_at IS NOT NULL)))",
            name="replenishment_requests_status_fields_consistency",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    operation_key: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    created_by_id: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    forwarded_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    forwarded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    document_reference: Mapped[str | None] = mapped_column(String(150), nullable=True)
    cancelled_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancellation_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)

    lines: Mapped[list["ReplenishmentLine"]] = relationship(
        back_populates="request",
        passive_deletes="all",
    )


class ReplenishmentLine(Base):
    """Per-product requested quantity line inside a ReplenishmentRequest."""

    __tablename__ = "replenishment_lines"
    __table_args__ = (
        UniqueConstraint(
            "request_id",
            "product_id",
            name="uq_replenishment_lines_request_id_product_id",
        ),
        CheckConstraint(
            "typeof(expected_base_unit) = 'text' AND length(trim(expected_base_unit)) > 0",
            name="replenishment_lines_expected_base_unit_not_empty",
        ),
        CheckConstraint(
            "typeof(expected_product_revision) = 'integer' AND expected_product_revision >= 0",
            name="replenishment_lines_expected_product_revision_non_negative_int",
        ),
        CheckConstraint(
            "typeof(requested_quantity) = 'integer' AND requested_quantity > 0",
            name="replenishment_lines_requested_quantity_pos_int",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_id: Mapped[int] = mapped_column(
        ForeignKey(
            "replenishment_requests.id",
            ondelete="RESTRICT",
            name="fk_replenishment_lines_request_id",
        ),
        nullable=False,
    )
    product_id: Mapped[int] = mapped_column(
        ForeignKey(
            "products.id",
            ondelete="RESTRICT",
            name="fk_replenishment_lines_product_id",
        ),
        nullable=False,
    )
    expected_base_unit: Mapped[str] = mapped_column(String(50), nullable=False)
    expected_product_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    requested_quantity: Mapped[int] = mapped_column(Integer, nullable=False)

    request: Mapped["ReplenishmentRequest"] = relationship(back_populates="lines")
    product: Mapped["Product"] = relationship()
    receipts: Mapped[list["ReplenishmentReceipt"]] = relationship(
        back_populates="request_line",
        passive_deletes="all",
    )


class ReplenishmentReceipt(Base):
    """Link between a ReplenishmentLine and a RECEIPT StockMovement."""

    __tablename__ = "replenishment_receipts"
    __table_args__ = (
        UniqueConstraint("movement_id", name="uq_replenishment_receipts_movement_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_line_id: Mapped[int] = mapped_column(
        ForeignKey(
            "replenishment_lines.id",
            ondelete="RESTRICT",
            name="fk_replenishment_receipts_request_line_id",
        ),
        nullable=False,
    )
    movement_id: Mapped[int] = mapped_column(
        ForeignKey(
            "stock_movements.id",
            ondelete="RESTRICT",
            name="fk_replenishment_receipts_movement_id",
        ),
        nullable=False,
    )

    request_line: Mapped["ReplenishmentLine"] = relationship(back_populates="receipts")
    movement: Mapped["StockMovement"] = relationship()






class UserSecurityState(Base):
    """Credential revision and mandatory change flag, separate from account identity."""

    __tablename__ = "user_security_state"
    __table_args__ = (
        CheckConstraint(
            "typeof(credential_revision) = 'integer' AND credential_revision >= 0",
            name="credential_revision_valid",
        ),
        CheckConstraint(
            "typeof(must_change_password) = 'integer' AND must_change_password IN (0, 1)",
            name="must_change_password_valid",
        ),
    )

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), primary_key=True, autoincrement=False
    )
    credential_revision: Mapped[int] = mapped_column(Integer, nullable=False)
    must_change_password: Mapped[bool] = mapped_column(Boolean, nullable=False)


class SecurityEvent(Base):
    """Separate security audit; initially only successful explicit bootstrap."""

    __tablename__ = "security_events"
    __table_args__ = (
        CheckConstraint("event_type = 'ADMIN_BOOTSTRAPPED'", name="event_type_valid"),
        CheckConstraint("actor_id IS NULL", name="bootstrap_actor_absent"),
        CheckConstraint("result = 'SUCCESS'", name="result_valid"),
        Index("ix_security_events_occurred_at", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    target_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    result: Mapped[str] = mapped_column(String(16), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class LoginLimit(Base):
    """Persisted login counter; scope zero is installation-wide."""

    __tablename__ = "login_limits"
    __table_args__ = (
        CheckConstraint(
            "typeof(scope_id) = 'integer' AND ((scope_id = 0 AND user_id IS NULL) "
            "OR (scope_id > 0 AND user_id IS NOT NULL AND scope_id = user_id))",
            name="scope_valid",
        ),
        CheckConstraint("typeof(failures) = 'integer' AND failures BETWEEN 0 AND 10",
                        name="failures_valid"),
        CheckConstraint("window_started_at <= last_seen_at", name="window_valid"),
    )

    scope_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    failures: Mapped[int] = mapped_column(Integer, nullable=False)
    window_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    blocked_until: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class LoginEvent(Base):
    """Append-only credential verification outcomes, no submitted identity or secrets."""

    __tablename__ = "login_events"
    __table_args__ = (
        CheckConstraint("result IN ('SUCCESS', 'DENIED')", name="result_valid"),
        CheckConstraint("result != 'SUCCESS' OR target_user_id IS NOT NULL",
                        name="success_target_required"),
        Index("ix_login_events_occurred_at", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    target_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=True
    )
    result: Mapped[str] = mapped_column(String(16), nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AccountEvent(Base):
    """Append-only successful account administration events, without credentials."""

    __tablename__ = "account_events"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('ACCOUNT_CREATED', 'ROLE_CHANGED', 'ACCOUNT_ACTIVATED', "
            "'ACCOUNT_DEACTIVATED', 'PASSWORD_RESET', 'PASSWORD_CHANGED')",
            name="event_type_valid",
        ),
        CheckConstraint(
            "(event_type = 'PASSWORD_CHANGED' AND actor_id = target_user_id) OR "
            "(event_type != 'PASSWORD_CHANGED' AND actor_id != target_user_id)",
            name="actor_target_valid",
        ),
        CheckConstraint("role_after IN ('TECHNICAL_ADMIN', 'NURSING_COORDINATOR', "
                        "'NURSING_TECHNICIAN', 'READ_ONLY')", name="role_valid"),
        CheckConstraint("typeof(active_after) = 'integer' AND active_after IN (0, 1)",
                        name="active_valid"),
        CheckConstraint("typeof(revision_after) = 'integer' AND revision_after >= 0",
                        name="revision_valid"),
        Index("ix_account_events_occurred_at", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    target_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    role_after: Mapped[str] = mapped_column(String(32), nullable=False)
    active_after: Mapped[bool] = mapped_column(Boolean, nullable=False)
    revision_after: Mapped[int] = mapped_column(Integer, nullable=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
