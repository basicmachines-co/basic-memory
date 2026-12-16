"""Record when a fact first appeared. NULL uses the owning note's creation time."""

import sqlalchemy as sa
from alembic import op

revision = "0051"
down_revision = "0050"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("observation", sa.Column("created_at", sa.DateTime(timezone=True), nullable=True))

    op.add_column("observation", sa.Column("created_at_inferred", sa.Boolean(), nullable=True))


def downgrade() -> None:
    op.drop_column("observation", "created_at_inferred")
    op.drop_column("observation", "created_at")
