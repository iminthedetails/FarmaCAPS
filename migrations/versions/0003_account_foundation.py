"""Add account security state and bootstrap audit without rebuilding historical tables."""

import sqlalchemy as sa
from alembic import op

revision = "0003_account_foundation"
down_revision = "0002_history_guards"
branch_labels = None
depends_on = None


def _guard(table: str, event: str, suffix: str, condition: str = "1") -> None:
    name = f"trg_{table}_{suffix}"
    op.execute(
        f"CREATE TRIGGER {name} BEFORE {event} ON {table} "
        f"WHEN {condition} BEGIN SELECT RAISE(ABORT, '{name}'); END"
    )


def upgrade() -> None:
    # Existing accounts predate authentication; do not silently activate them.
    if op.get_bind().execute(sa.text("SELECT 1 FROM users LIMIT 1")).first() is not None:
        raise RuntimeError("Contas anteriores ao provisionamento: migração recusada.")
    op.create_table(
        "user_security_state",
        sa.Column("user_id", sa.Integer(), nullable=False, autoincrement=False),
        sa.Column("credential_revision", sa.Integer(), nullable=False),
        sa.Column("must_change_password", sa.Boolean(), nullable=False),
        sa.PrimaryKeyConstraint("user_id", name="pk_user_security_state"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_user_security_state_user_id_users",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "typeof(credential_revision) = 'integer' AND credential_revision >= 0",
            name=op.f("ck_user_security_state_credential_revision_valid"),
        ),
        sa.CheckConstraint(
            "typeof(must_change_password) = 'integer' AND must_change_password IN (0, 1)",
            name=op.f("ck_user_security_state_must_change_password_valid"),
        ),
    )
    op.create_table(
        "security_events",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(64), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=True),
        sa.Column("target_user_id", sa.Integer(), nullable=False),
        sa.Column("result", sa.String(16), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_security_events"),
        sa.ForeignKeyConstraint(
            ["actor_id"], ["users.id"], name="fk_security_events_actor_id_users",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["target_user_id"], ["users.id"], name="fk_security_events_target_user_id_users",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("event_type = 'ADMIN_BOOTSTRAPPED'",
                           name=op.f("ck_security_events_event_type_valid")),
        sa.CheckConstraint(
            "actor_id IS NULL", name=op.f("ck_security_events_bootstrap_actor_absent"),
        ),
        sa.CheckConstraint("result = 'SUCCESS'", name=op.f("ck_security_events_result_valid")),
    )
    op.create_index("ix_security_events_occurred_at", "security_events", ["occurred_at"])
    _guard("users", "DELETE", "no_delete")
    _guard("users", "INSERT", "no_replace", "EXISTS (SELECT 1 FROM users WHERE "
           "id = NEW.id OR username = NEW.username)")
    _guard("users", "UPDATE", "fixed_identity", "NEW.id IS NOT OLD.id OR "
           "NEW.username IS NOT OLD.username OR NEW.created_at IS NOT OLD.created_at")
    _guard("user_security_state", "DELETE", "no_delete")
    _guard("user_security_state", "INSERT", "no_replace", "EXISTS (SELECT 1 FROM "
           "user_security_state WHERE user_id = NEW.user_id)")
    _guard("user_security_state", "UPDATE", "fixed_identity", "NEW.user_id IS NOT OLD.user_id")
    _guard("security_events", "DELETE", "no_delete")
    _guard("security_events", "UPDATE", "no_update")
    _guard("security_events", "INSERT", "no_replace", "EXISTS (SELECT 1 FROM "
           "security_events WHERE id = NEW.id)")


def downgrade() -> None:
    raise RuntimeError("Downgrade das contas recusado; restaure backup verificado.")
