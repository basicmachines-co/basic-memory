"""Build Postgres indexes in migrations without blocking writes.

A plain CREATE INDEX holds a SHARE lock on its table for the whole build, and inside a
migration's transaction until that transaction commits, so every insert, update, and
delete on the table waits. A hosted tenant's search_index holds hundreds of thousands of
rows. From 0047 on, every Postgres index a migration creates goes through
``build_index_concurrently`` (tests/test_postgres_concurrent_index_migrations.py fails
otherwise).
"""

from alembic import op
from sqlalchemy import text


def build_index_concurrently(index_name: str, definition: str) -> None:
    """Create ``index_name`` with CREATE INDEX CONCURRENTLY, replacing an invalid leftover.

    ``definition`` is everything after the index name, e.g. ``"ON entity (project_id)"``.

    Constraint: CREATE INDEX CONCURRENTLY cannot run inside a transaction block, so call
    this inside ``op.get_context().autocommit_block()``. Postgres rejects it otherwise.
    """
    connection = op.get_bind()

    # Trigger: an earlier concurrent build of this index failed or was cancelled.
    # Why: a failed CREATE INDEX CONCURRENTLY leaves the index behind, marked invalid.
    # IF NOT EXISTS would then skip the build, and the planner never uses an invalid index.
    # Outcome: the leftover is dropped, so a retried migration builds a valid index.
    leftover_is_invalid = connection.execute(
        text("SELECT NOT indisvalid FROM pg_index WHERE indexrelid = to_regclass(:name)"),
        {"name": index_name},
    ).scalar()
    if leftover_is_invalid:
        connection.execute(text(f"DROP INDEX CONCURRENTLY IF EXISTS {index_name}"))

    connection.execute(text(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {index_name} {definition}"))
