"""Index search_index by the note that owns each row.

Every indexed note deletes and rewrites the search rows it owns. Those statements match
rows by ``entity_id`` or, for relation rows, ``from_id``, and the ``entity_id`` foreign
key cascades note deletes the same way. On Postgres only ``project_id`` and the row-key
columns were indexed, so each of those statements read every row in the project. A
30K-note Cloud import read 58B search_index tuples in 251K sequential scans (#2256).

Postgres only: SQLite's search_index is an FTS5 virtual table, which cannot carry
ordinary indexes.

Both indexes are built CONCURRENTLY outside the migration transaction: a plain build would
block every write to search_index for as long as it takes to index a large tenant.

Revision ID: 0048
Revises: 0047
Create Date: 2026-12-08 12:30:00.000000

"""

from typing import Sequence, Union

from alembic import op

from basic_memory.alembic.postgres_indexes import build_index_concurrently

revision: str = "0048"
down_revision: Union[str, None] = "0047"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

INDEX_NAMES = ("ix_search_index_entity_id", "ix_search_index_relation_from_id")


def upgrade() -> None:
    """Create the owner indexes on Postgres."""
    if op.get_bind().dialect.name != "postgresql":
        return

    # The index definitions must match CREATE_POSTGRES_SEARCH_INDEX_ENTITY_ID and
    # CREATE_POSTGRES_SEARCH_INDEX_RELATION_FROM_ID in models/search.py, which is what
    # the test suite creates instead of migrating.
    with op.get_context().autocommit_block():
        build_index_concurrently("ix_search_index_entity_id", "ON search_index (entity_id)")
        build_index_concurrently(
            "ix_search_index_relation_from_id",
            "ON search_index (from_id) WHERE type = 'relation'",
        )


def downgrade() -> None:
    """Drop the owner indexes on Postgres."""
    if op.get_bind().dialect.name != "postgresql":
        return

    for index_name in INDEX_NAMES:
        op.execute(f"DROP INDEX IF EXISTS {index_name}")
