"""Store a receipt for every note write that carries an idempotency key.

A write whose response was lost is retried with the same key. Without a receipt the retry
applies the change a second time. The row is claimed before the mutation runs and completed
inside the transaction that accepts the mutation, so a retry reads the first call's outcome
back instead.

The key is unique per project, which is also the only lookup the claim and the replay make,
so the constraint's index serves those reads and the table carries no other index. Rows are
deleted by each keyed write once they are older than the retention window, and a key past
that window is reclaimed in place, so no scheduler is needed.

Works on SQLite (local) and Postgres (Cloud): plain columns, a JSON payload and a foreign
key to ``project.id`` that cascades with the project.

Revision ID: 0050
Revises: 0049
Create Date: 2026-12-13 21:00:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0050"
down_revision: Union[str, None] = "0049"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create the write_receipt table, re-runnable after a retry."""
    # Trigger: the table is already there.
    # Why: a retried migration must not fail with DuplicateTable, and a Postgres retry after
    # a failed build re-runs every revision from the stamped one.
    # Outcome: the upgrade is a no-op instead of an error.
    if "write_receipt" in sa.inspect(op.get_bind()).get_table_names():
        return
    op.create_table(
        "write_receipt",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=200), nullable=False),
        sa.Column("operation", sa.String(length=16), nullable=False),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        # The acquisition's own identity: a claim can only complete or abandon the row
        # while it still carries the token it was granted.
        sa.Column("claim_token", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("response", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        # Declared with the table so no standalone CREATE INDEX is emitted.
        sa.UniqueConstraint("project_id", "idempotency_key", name="uq_write_receipt_project_key"),
    )


def downgrade() -> None:
    """Drop the write_receipt table, re-runnable like the upgrade."""
    if "write_receipt" not in sa.inspect(op.get_bind()).get_table_names():
        return
    op.drop_table("write_receipt")
