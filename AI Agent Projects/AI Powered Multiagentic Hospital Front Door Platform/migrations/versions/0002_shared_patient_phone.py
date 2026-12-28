"""Allow family members to share one mobile number.

The unique constraint on ``patients.phone`` is replaced by a plain index: lookups by phone stay
fast, and a patient is now identified by phone + name at intake.

Revision ID: 0002
Revises: 0001
"""
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("patients") as batch_op:
        batch_op.drop_constraint("uq_patients_phone", type_="unique")
        batch_op.create_index("ix_patients_phone", ["phone"], unique=False)


def downgrade() -> None:
    # Fails if patients already share a phone; resolve duplicates first.
    with op.batch_alter_table("patients") as batch_op:
        batch_op.drop_index("ix_patients_phone")
        batch_op.create_unique_constraint("uq_patients_phone", ["phone"])
