"""Persist login throttling and append-only credential verification events."""

import sqlalchemy as sa
from alembic import op

revision = "0004_login_foundation"
down_revision = "0003_account_foundation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "login_limits",
        sa.Column("scope_id", sa.Integer(), nullable=False, autoincrement=False),
        sa.Column("user_id", sa.Integer(), nullable=True),
        sa.Column("failures", sa.Integer(), nullable=False),
        sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("blocked_until", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("scope_id", name="pk_login_limits"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="RESTRICT",
                                name="fk_login_limits_user_id_users"),
        sa.CheckConstraint(
            "typeof(scope_id) = 'integer' AND ((scope_id = 0 AND user_id IS NULL) "
            "OR (scope_id > 0 AND user_id IS NOT NULL AND scope_id = user_id))",
            name=op.f("ck_login_limits_scope_valid"),
        ),
        sa.CheckConstraint("typeof(failures) = 'integer' AND failures BETWEEN 0 AND 10",
                           name=op.f("ck_login_limits_failures_valid")),
        sa.CheckConstraint("window_started_at <= last_seen_at",
                           name=op.f("ck_login_limits_window_valid")),
    )
    op.create_table(
        "login_events",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("target_user_id", sa.Integer(), nullable=True),
        sa.Column("result", sa.String(16), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_login_events"),
        sa.ForeignKeyConstraint(["target_user_id"], ["users.id"], ondelete="RESTRICT",
                                name="fk_login_events_target_user_id_users"),
        sa.CheckConstraint("result IN ('SUCCESS', 'DENIED')",
                           name=op.f("ck_login_events_result_valid")),
        sa.CheckConstraint("result != 'SUCCESS' OR target_user_id IS NOT NULL",
                           name=op.f("ck_login_events_success_target_required")),
    )
    op.create_index("ix_login_events_occurred_at", "login_events", ["occurred_at"])
    for name, event, condition in (
        ("no_delete", "DELETE", "1"), ("no_update", "UPDATE", "1"),
        ("no_replace", "INSERT", "EXISTS (SELECT 1 FROM login_events WHERE id = NEW.id)"),
    ):
        op.execute(f"CREATE TRIGGER trg_login_events_{name} BEFORE {event} ON login_events "
                   f"WHEN {condition} BEGIN SELECT RAISE(ABORT, 'trg_login_events_{name}'); END")


def downgrade() -> None:
    raise RuntimeError("Downgrade da autenticação recusado; restaure backup verificado.")
