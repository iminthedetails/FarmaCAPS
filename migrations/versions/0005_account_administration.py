"""Append-only administration audit, without rebuilding account or historical tables."""

import sqlalchemy as sa
from alembic import op

revision = "0005_account_administration"
down_revision = "0004_login_foundation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "account_events",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(64), nullable=False),
        sa.Column("actor_id", sa.Integer(), nullable=False),
        sa.Column("target_user_id", sa.Integer(), nullable=False),
        sa.Column("role_after", sa.String(32), nullable=False),
        sa.Column("active_after", sa.Boolean(), nullable=False),
        sa.Column("revision_after", sa.Integer(), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_account_events"),
        sa.ForeignKeyConstraint(["actor_id"], ["users.id"], ondelete="RESTRICT",
                                name="fk_account_events_actor_id_users"),
        sa.ForeignKeyConstraint(["target_user_id"], ["users.id"], ondelete="RESTRICT",
                                name="fk_account_events_target_user_id_users"),
        sa.CheckConstraint(
            "event_type IN ('ACCOUNT_CREATED', 'ROLE_CHANGED', 'ACCOUNT_ACTIVATED', "
            "'ACCOUNT_DEACTIVATED', 'PASSWORD_RESET', 'PASSWORD_CHANGED')",
            name=op.f("ck_account_events_event_type_valid"),
        ),
        sa.CheckConstraint(
            "(event_type = 'PASSWORD_CHANGED' AND actor_id = target_user_id) OR "
            "(event_type != 'PASSWORD_CHANGED' AND actor_id != target_user_id)",
            name=op.f("ck_account_events_actor_target_valid"),
        ),
        sa.CheckConstraint("role_after IN ('TECHNICAL_ADMIN', 'NURSING_COORDINATOR', "
                           "'NURSING_TECHNICIAN', 'READ_ONLY')",
                           name=op.f("ck_account_events_role_valid")),
        sa.CheckConstraint("typeof(active_after) = 'integer' AND active_after IN (0, 1)",
                           name=op.f("ck_account_events_active_valid")),
        sa.CheckConstraint("typeof(revision_after) = 'integer' AND revision_after >= 0",
                           name=op.f("ck_account_events_revision_valid")),
    )
    op.create_index("ix_account_events_occurred_at", "account_events", ["occurred_at"])
    for name, event, condition in (
        ("no_delete", "DELETE", "1"), ("no_update", "UPDATE", "1"),
        ("no_replace", "INSERT", "EXISTS (SELECT 1 FROM account_events WHERE id = NEW.id)"),
    ):
        op.execute(f"CREATE TRIGGER trg_account_events_{name} BEFORE {event} ON account_events "
                   f"WHEN {condition} BEGIN SELECT RAISE(ABORT, 'trg_account_events_{name}'); END")


def downgrade() -> None:
    raise RuntimeError("Downgrade da administração recusado; restaure backup verificado.")
