"""Store a receipt for every note write that carries an idempotency key.

A write whose response was lost is retried with the same key. Without a receipt the retry
applies the change a second time. The row is claimed before the mutation runs and completed
once the mutation commits, so a retry reads the first call's outcome back instead.

The key is unique per project, which is also the only lookup the claim and the replay make,
so the constraint's index serves those reads and the table carries no other index. Rows are
deleted by each keyed write once they are older than the retention window, so no scheduler
is needed.

Works on SQLite (local) and Postgres (Cloud): plain columns, a JSON payload and a foreign
key to ``project.id`` that cascades with the project.

Revision ID: 0049
Revises: 0048
Create Date: 2026-12-13 21:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0049"
down_revision: Union[str, None] = "0048"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create the write_receipt table."""
    op.create_table(
        "write_receipt",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=200), nullable=False),
        sa.Column("operation", sa.String(length=16), nullable=False),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("response", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        # Declared with the table so no standalone CREATE INDEX is emitted.
        sa.UniqueConstraint("project_id", "idempotency_key", name="uq_write_receipt_project_key"),
    )


def downgrade() -> None:
    """Drop the write_receipt table."""
    op.drop_table("write_receipt")
