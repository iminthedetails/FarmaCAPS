"""Protect historical records and catalog revisions on migrated SQLite databases."""
from alembic import op

revision = "0002_history_guards"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def _guard(table: str, event: str, suffix: str, condition: str = "1") -> None:
    # All identifiers and expressions below are frozen migration constants.
    name = f"trg_{table}_{suffix}"
    op.execute(
        f"CREATE TRIGGER {name} BEFORE {event} ON {table} "
        f"WHEN {condition} BEGIN SELECT RAISE(ABORT, '{name}'); END"
    )


def _changed(*columns: str) -> str:
    return " OR ".join(f"NEW.{column} IS NOT OLD.{column}" for column in columns)


def upgrade() -> None:
    # Direct DELETE and UPDATE are not the only mutation paths: REPLACE can
    # delete a conflicting row without firing DELETE triggers on some connections.
    # Guard every unique key of the protected tables before INSERT as well.
    keys = {
        "products": "id = NEW.id",
        "lots": (
            "id = NEW.id OR (product_id = NEW.product_id AND lot_code = NEW.lot_code "
            "AND manufacturer = NEW.manufacturer)"
        ),
        "conversions": (
            "id = NEW.id OR (product_id = NEW.product_id AND package_label = NEW.package_label)"
        ),
        "stock_movements": (
            "id = NEW.id OR operation_key = NEW.operation_key "
            "OR reversal_of_id = NEW.reversal_of_id"
        ),
        "stock_movement_items": (
            "id = NEW.id OR (movement_id = NEW.movement_id AND lot_id = NEW.lot_id)"
        ),
        "audit_events": "id = NEW.id OR movement_id = NEW.movement_id",
        "inventory_sessions": (
            "id = NEW.id OR operation_key = NEW.operation_key "
            "OR adjustment_in_movement_id = NEW.adjustment_in_movement_id "
            "OR adjustment_out_movement_id = NEW.adjustment_out_movement_id"
        ),
        "inventory_lines": (
            "id = NEW.id OR (inventory_id = NEW.inventory_id AND lot_id = NEW.lot_id)"
        ),
        "replenishment_requests": "id = NEW.id OR operation_key = NEW.operation_key",
        "replenishment_lines": (
            "id = NEW.id OR (request_id = NEW.request_id AND product_id = NEW.product_id)"
        ),
        "replenishment_receipts": "id = NEW.id OR movement_id = NEW.movement_id",
    }
    for table, condition in keys.items():
        _guard(table, "INSERT", "no_replace", f"EXISTS (SELECT 1 FROM {table} WHERE {condition})")
        _guard(table, "DELETE", "no_delete")

    for table in (
        "stock_movements", "stock_movement_items", "audit_events", "replenishment_lines",
        "replenishment_receipts",
    ):
        _guard(table, "UPDATE", "no_update")

    # Catalog identity edits other than the existing service operations require
    # a future explicit, audited correction policy. Operational fields stay mutable.
    _guard("products", "UPDATE", "fixed_identity", _changed(
        "id", "name", "strength", "presentation", "category", "expiry_required", "controlled_flag"
    ))
    _guard("lots", "UPDATE", "fixed_identity", _changed(
        "id", "lot_code", "manufacturer", "expiry_date", "expiry_status", "received_at"
    ))
    _guard("conversions", "UPDATE", "fixed_identity", _changed(
        "id", "product_id", "package_label", "units_per_package"
    ))
    for table, field in (("products", "base_unit"), ("lots", "product_id")):
        _guard(table, "INSERT", "initial_revision", "NEW.identity_revision IS NOT 0")
        _guard(table, "UPDATE", "revision_step", (
            f"(NEW.{field} IS OLD.{field} AND NEW.identity_revision IS NOT OLD.identity_revision) "
            f"OR (NEW.{field} IS NOT OLD.{field} AND "
            "(OLD.identity_revision = 9223372036854775807 "
            "OR NEW.identity_revision IS NOT OLD.identity_revision + 1))"
        ))
    _guard("products", "UPDATE", "unit_history", (
        "NEW.base_unit IS NOT OLD.base_unit AND ("
        "EXISTS (SELECT 1 FROM lots l JOIN stock_movement_items i ON i.lot_id = l.id "
        "WHERE l.product_id = OLD.id) OR "
        "EXISTS (SELECT 1 FROM conversions c WHERE c.product_id = OLD.id))"
    ))
    _guard("lots", "UPDATE", "product_history", (
        "NEW.product_id IS NOT OLD.product_id AND EXISTS "
        "(SELECT 1 FROM stock_movement_items WHERE lot_id = OLD.id)"
    ))
    _guard("lots", "UPDATE", "no_replace_update", (
        "EXISTS (SELECT 1 FROM lots WHERE id != OLD.id AND product_id = NEW.product_id "
        "AND lot_code = NEW.lot_code AND manufacturer = NEW.manufacturer)"
    ))
    _guard("inventory_sessions", "UPDATE", "no_replace_update", (
        "EXISTS (SELECT 1 FROM inventory_sessions WHERE id != OLD.id AND "
        "(adjustment_in_movement_id = NEW.adjustment_in_movement_id "
        "OR adjustment_out_movement_id = NEW.adjustment_out_movement_id))"
    ))
    for event in ("INSERT", "UPDATE"):
        _guard("lots", event, f"expiry_compat_{event.lower()}", (
            "NEW.expiry_status = 'NOT_APPLICABLE' AND EXISTS "
            "(SELECT 1 FROM products WHERE id = NEW.product_id AND expiry_required = 1)"
        ))

    # The service inserts the movement header, then items, then the audit event.
    # Once the event exists, further items may not be appended to that movement.
    _guard("stock_movement_items", "INSERT", "sealed_movement", (
        "EXISTS (SELECT 1 FROM audit_events WHERE movement_id = NEW.movement_id)"
    ))
    _guard("audit_events", "INSERT", "consistent_movement", (
        "NOT EXISTS (SELECT 1 FROM stock_movements m WHERE m.id = NEW.movement_id "
        "AND m.actor_id = NEW.actor_id AND m.created_at = NEW.occurred_at "
        "AND NEW.event_type = CASE WHEN m.movement_type = 'REVERSAL' "
        "THEN 'STOCK_MOVEMENT_REVERSED' ELSE 'STOCK_MOVEMENT_REGISTERED' END "
        "AND EXISTS (SELECT 1 FROM stock_movement_items i WHERE i.movement_id = m.id))"
    ))

    _guard("inventory_sessions", "UPDATE", "closed_or_fixed", (
        "OLD.status != 'OPEN' OR " + _changed("id", "operation_key", "opened_by_id", "opened_at")
    ))
    _guard("inventory_sessions", "INSERT", "initial_state", (
        "NEW.status != 'OPEN' OR NEW.count_revision != 0"
    ))
    _guard("inventory_sessions", "UPDATE", "revision_step", (
        "NEW.count_revision IS NOT OLD.count_revision AND "
        "(NEW.status != 'OPEN' OR OLD.count_revision = 9223372036854775807 "
        "OR NEW.count_revision IS NOT OLD.count_revision + 1)"
    ))
    _guard("inventory_sessions", "UPDATE", "nonempty_close", (
        "NEW.status != 'OPEN' AND NOT EXISTS "
        "(SELECT 1 FROM inventory_lines WHERE inventory_id = OLD.id)"
    ))
    _guard("inventory_lines", "INSERT", "open_uncounted", (
        "NOT EXISTS (SELECT 1 FROM inventory_sessions WHERE id = NEW.inventory_id "
        "AND status = 'OPEN' AND count_revision = 0) OR NEW.counted_quantity IS NOT NULL"
    ))
    _guard("inventory_lines", "UPDATE", "closed_or_fixed", (
        "NOT EXISTS (SELECT 1 FROM inventory_sessions WHERE id = OLD.inventory_id "
        "AND status = 'OPEN') OR " + _changed(
            "id", "inventory_id", "lot_id", "expected_product_id", "expected_base_unit",
            "expected_product_revision", "expected_lot_revision", "expected_quantity",
            "expected_last_movement_item_id",
        )
    ))

    _guard("replenishment_requests", "INSERT", "initial_state", "NEW.status != 'DRAFT'")
    _guard("replenishment_requests", "UPDATE", "closed_or_fixed", (
        "OLD.status = 'CANCELLED' OR " + _changed(
            "id", "operation_key", "created_by_id", "created_at", "document_reference"
        ) + " OR (OLD.status = 'FORWARDED' AND (NEW.status = 'DRAFT' OR "
        + _changed("forwarded_by_id", "forwarded_at") + "))"
        " OR (OLD.status = 'DRAFT' AND NEW.status = 'CANCELLED' "
        "AND NEW.forwarded_by_id IS NOT NULL)"
    ))
    _guard("replenishment_requests", "UPDATE", "nonempty_transition", (
        "NEW.status != 'DRAFT' AND NOT EXISTS "
        "(SELECT 1 FROM replenishment_lines WHERE request_id = OLD.id)"
    ))
    _guard("replenishment_lines", "INSERT", "draft_only", (
        "NOT EXISTS (SELECT 1 FROM replenishment_requests WHERE id = NEW.request_id "
        "AND status = 'DRAFT')"
    ))
    _guard("replenishment_receipts", "INSERT", "consistent_receipt", (
        "NOT EXISTS (SELECT 1 FROM replenishment_lines l "
        "JOIN replenishment_requests r ON r.id = l.request_id "
        "JOIN products p ON p.id = l.product_id "
        "JOIN stock_movements m ON m.id = NEW.movement_id "
        "JOIN audit_events a ON a.movement_id = m.id "
        "WHERE l.id = NEW.request_line_id AND r.status = 'FORWARDED' "
        "AND m.movement_type = 'RECEIPT' AND p.base_unit = l.expected_base_unit "
        "AND p.identity_revision = l.expected_product_revision "
        "AND EXISTS (SELECT 1 FROM stock_movement_items WHERE movement_id = m.id) "
        "AND NOT EXISTS (SELECT 1 FROM stock_movement_items i JOIN lots t ON t.id = i.lot_id "
        "WHERE i.movement_id = m.id AND (t.product_id != l.product_id OR i.quantity_delta <= 0)) "
        "AND NOT EXISTS (SELECT 1 FROM stock_movements WHERE reversal_of_id = m.id))"
    ))


def downgrade() -> None:
    raise RuntimeError("Downgrade das proteções de histórico recusado; restaure backup verificado.")
