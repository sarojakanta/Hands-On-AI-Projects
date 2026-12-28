"""Notification delivery tracking: retries, scheduling, failure reason, provider, de-duplication.

Revision ID: 0003
Revises: 0002
"""
import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("notifications") as batch_op:
        batch_op.add_column(sa.Column("provider_name", sa.String(length=20), nullable=True))
        batch_op.add_column(sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"))
        batch_op.add_column(sa.Column("next_attempt_at", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("scheduled_at", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("failed_at", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("failure_reason", sa.String(length=200), nullable=True))
        batch_op.add_column(sa.Column("dedupe_key", sa.String(length=120), nullable=True))
        batch_op.add_column(sa.Column("updated_at", sa.DateTime(), nullable=True))
        batch_op.alter_column("provider_message_id", existing_type=sa.String(length=60), type_=sa.String(length=160),
                              existing_nullable=True)
        batch_op.create_index("ix_notif_due", ["status", "next_attempt_at"], unique=False)
        batch_op.create_index("uq_notif_dedupe_key", ["dedupe_key"], unique=True)


def downgrade() -> None:
    with op.batch_alter_table("notifications") as batch_op:
        batch_op.drop_index("uq_notif_dedupe_key")
        batch_op.drop_index("ix_notif_due")
        batch_op.alter_column("provider_message_id", existing_type=sa.String(length=160), type_=sa.String(length=60),
                              existing_nullable=True)
        for col in ("updated_at", "dedupe_key", "failure_reason", "failed_at", "scheduled_at", "next_attempt_at",
                    "attempt_count", "provider_name"):
            batch_op.drop_column(col)
