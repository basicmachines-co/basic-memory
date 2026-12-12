"""Store each entity's file path alias so the alias fallback is an indexed lookup.

A link that misses every exact permalink, title, and path match falls back to a forgiving
filename alias: the path casefolded with underscores read as hyphens. That fallback selected
``(id, file_path)`` for every entity in the project and compared aliases in Python, once or
twice per missed link, so a large import read the whole project once per dangling link
(#2256).

``entity.file_path_alias`` now holds that alias for every row, and an index scoped by
project finds matches directly. As in 0043, the backfill computes values in Python with the
application's own function, in id-ordered batches, so SQLite and Postgres hold identical
values. Both backends add a NOT NULL column with an empty-string default that only satisfies
ALTER TABLE; the backfill replaces it in every row.

On Postgres the whole upgrade runs outside the migration transaction, so no lock outlives
its own statement. Adding a column with a constant default only changes the catalog
(Postgres 11+): it takes an ACCESS EXCLUSIVE lock for milliseconds and never scans or
rewrites the table. Each backfill batch commits on its own, holding row locks on at most
BACKFILL_BATCH_SIZE rows. The index is built CONCURRENTLY, which does not block writes.
A retry after a failure repeats every step safely.

Revision ID: 0047
Revises: 0046
Create Date: 2026-12-08 11:30:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

from basic_memory.alembic.postgres_indexes import build_index_concurrently

# The stored alias must be byte-identical to what the running application computes for
# new writes, so the backfill uses the application's own function rather than a copy.
from basic_memory.utils import file_path_alias

revision: str = "0047"
down_revision: Union[str, None] = "0046"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

BACKFILL_BATCH_SIZE = 1000
INDEX_NAME = "ix_entity_project_file_path_alias"


def _backfill(connection: sa.Connection) -> None:
    """Compute the alias for every entity row, one id-ordered batch at a time."""
    last_id = 0
    while True:
        rows = connection.execute(
            sa.text(
                "SELECT id, file_path FROM entity WHERE id > :last_id ORDER BY id LIMIT :limit"
            ),
            {"last_id": last_id, "limit": BACKFILL_BATCH_SIZE},
        ).all()
        if not rows:
            return
        connection.execute(
            sa.text("UPDATE entity SET file_path_alias = :alias WHERE id = :id"),
            [
                {"id": entity_id, "alias": file_path_alias(file_path)}
                for entity_id, file_path in rows
            ],
        )
        last_id = rows[-1][0]


def upgrade() -> None:
    """Add, backfill, and index the file path alias."""
    connection = op.get_bind()

    if connection.dialect.name != "postgresql":
        op.execute("ALTER TABLE entity ADD COLUMN file_path_alias VARCHAR NOT NULL DEFAULT ''")
        _backfill(connection)
        op.execute(
            f"CREATE INDEX IF NOT EXISTS {INDEX_NAME} ON entity (project_id, file_path_alias)"
        )
        return

    # Trigger: Postgres, where hosted tenants keep serving reads and writes while migrating.
    # Why: inside the migration transaction the ADD COLUMN lock would last until commit,
    # blocking every read and write of entity for the whole backfill and index build.
    # Outcome: every statement commits on its own; see the module docstring for the locks.
    with op.get_context().autocommit_block():
        op.execute(
            "ALTER TABLE entity ADD COLUMN IF NOT EXISTS file_path_alias "
            "VARCHAR NOT NULL DEFAULT ''"
        )
        _backfill(connection)
        build_index_concurrently(INDEX_NAME, "ON entity (project_id, file_path_alias)")


def downgrade() -> None:
    """Drop the file path alias and its index."""
    op.execute(f"DROP INDEX IF EXISTS {INDEX_NAME}")
    op.drop_column("entity", "file_path_alias")
