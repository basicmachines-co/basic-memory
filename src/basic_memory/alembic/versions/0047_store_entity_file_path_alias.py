"""Store each entity's file path alias so the alias fallback is an indexed lookup.

A link that misses every exact permalink, title, and path match falls back to a forgiving
filename alias: the path casefolded with underscores read as hyphens. That fallback selected
``(id, file_path)`` for every entity in the project and compared aliases in Python, once or
twice per missed link, so a large import read the whole project once per dangling link
(#2256).

``entity.file_path_alias`` now holds that alias for every row, and an index scoped by
project finds matches directly. As in 0043, the backfill computes values in Python with the
application's own function, in id-ordered batches, so SQLite and Postgres hold identical
values. SQLite gets a NOT NULL column with an empty-string default that only satisfies
ALTER TABLE; Postgres adds it nullable, backfills, then sets NOT NULL.

Revision ID: 0047
Revises: 0046
Create Date: 2026-12-08 11:30:00.000000

"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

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
    is_postgres = connection.dialect.name == "postgresql"

    if is_postgres:
        op.execute("ALTER TABLE entity ADD COLUMN file_path_alias VARCHAR")
    else:
        op.execute("ALTER TABLE entity ADD COLUMN file_path_alias VARCHAR NOT NULL DEFAULT ''")

    _backfill(connection)

    if is_postgres:
        op.execute("ALTER TABLE entity ALTER COLUMN file_path_alias SET NOT NULL")

    op.execute(f"CREATE INDEX IF NOT EXISTS {INDEX_NAME} ON entity (project_id, file_path_alias)")


def downgrade() -> None:
    """Drop the file path alias and its index."""
    op.execute(f"DROP INDEX IF EXISTS {INDEX_NAME}")
    op.drop_column("entity", "file_path_alias")
