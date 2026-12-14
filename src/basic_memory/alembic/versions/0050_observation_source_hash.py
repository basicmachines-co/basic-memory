"""Cache observation identity for incremental publication.

Existing notes acquire hashes on their next publication. No table backfill.
"""

import sqlalchemy as sa
from alembic import op

revision = "0050"
down_revision = "0049"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("observation", sa.Column("source_hash", sa.String(64), nullable=True))


def downgrade() -> None:
    op.drop_column("observation", "source_hash")
