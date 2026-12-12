"""Search rows owned by one note are found by index on Postgres (#2256).

Every indexed note deletes and rereads the search rows it owns, matched by `entity_id`
or by a relation's `from_id`. Without indexes on those columns each statement read every
row in the project.
"""

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine

pytestmark = pytest.mark.postgres

OWNER_INDEXES = ("ix_search_index_entity_id", "ix_search_index_relation_from_id")
# Enough notes that reading the whole project costs more than the owner lookups.
SEEDED_NOTES = 2000


@pytest.fixture(autouse=True)
def _require_postgres_backend(db_backend):
    """SQLite's search_index is an FTS5 virtual table and carries no ordinary indexes."""
    if db_backend != "postgres":
        pytest.skip("search_index owner indexes exist only on Postgres")


async def _search_index_plan(engine: AsyncEngine, run: Callable[[], Awaitable[object]]) -> str:
    """Run one repository call and return the Postgres plan of its search_index statement."""
    statements: list[tuple[str, Sequence[Any]]] = []

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        statements.append((statement, parameters))

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        await run()
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)

    owner_statements = [entry for entry in statements if "FROM search_index" in entry[0]]
    assert len(owner_statements) == 1, statements
    statement, parameters = owner_statements[0]

    async with engine.connect() as connection:
        plan_rows = await connection.exec_driver_sql(f"EXPLAIN {statement}", parameters)
    return "\n".join(str(row[0]) for row in plan_rows.all())


@pytest.fixture
async def seeded_project(search_repository, engine_factory) -> None:
    """Fill one project with an entity row and a relation row per note, then ANALYZE.

    Without rows and statistics the planner scans the whole (empty) project through
    the primary key, which says nothing about how a real project is read.
    """
    engine: AsyncEngine = engine_factory[0]
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "INSERT INTO search_index (id, project_id, type, permalink, entity_id, from_id, "
                "created_at, updated_at) "
                "SELECT n, CAST(:project_id AS INTEGER), 'entity', 'note-' || n, n, NULL, now(), now() "
                "FROM generate_series(1, CAST(:notes AS INTEGER)) AS n "
                "UNION ALL "
                "SELECT n, CAST(:project_id AS INTEGER), 'relation', 'note-' || n || '/links_to/x', n, n, now(), now() "
                "FROM generate_series(1, CAST(:notes AS INTEGER)) AS n"
            ),
            {"project_id": search_repository.project_id, "notes": SEEDED_NOTES},
        )
        await connection.execute(text("ANALYZE search_index"))


@pytest.mark.asyncio
async def test_deleting_a_notes_search_rows_uses_owner_indexes(
    search_repository, engine_factory, seeded_project
) -> None:
    engine: AsyncEngine = engine_factory[0]

    plan = await _search_index_plan(engine, lambda: search_repository.delete_by_entity_id(1000))

    for index_name in OWNER_INDEXES:
        assert index_name in plan, plan
    assert "Seq Scan" not in plan, plan


@pytest.mark.asyncio
async def test_reading_a_notes_search_rows_uses_owner_indexes(
    search_repository, engine_factory, seeded_project
) -> None:
    engine: AsyncEngine = engine_factory[0]

    plan = await _search_index_plan(engine, lambda: search_repository.get_entity_search_rows(1000))

    for index_name in OWNER_INDEXES:
        assert index_name in plan, plan
    assert "Seq Scan" not in plan, plan
