"""Render the SQLite test schema once per session and replay it into each test DB.

Every test used to build its own schema: ``Base.metadata.create_all`` plus the
FTS5 and vector DDL, about thirty compiled statements through SQLAlchemy's
connection machinery, ten thousand times per suite. The schema is the same for
every test, so it is rendered once into SQL text, and each test replays that one
script with a single ``executescript`` on the connection its engine already
holds.
"""

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from basic_memory.config import BasicMemoryConfig
from basic_memory.models import Base
from basic_memory.models.search import (
    CREATE_SEARCH_INDEX,
    CREATE_SQLITE_SEARCH_VECTOR_CHUNKS,
    CREATE_SQLITE_SEARCH_VECTOR_CHUNKS_LOCATION,
    CREATE_SQLITE_SEARCH_VECTOR_CHUNKS_PROJECT_ENTITY,
    CREATE_SQLITE_SEARCH_VECTOR_CHUNKS_UNIQUE,
)
from basic_memory.repository.search_repository import create_search_repository

# The ORM models cover the tables; these statements add the FTS5 index and the
# vector chunk manifest, which no ORM model represents.
_SQLITE_SEARCH_STORAGE = (
    CREATE_SEARCH_INDEX,
    CREATE_SQLITE_SEARCH_VECTOR_CHUNKS,
    CREATE_SQLITE_SEARCH_VECTOR_CHUNKS_PROJECT_ENTITY,
    CREATE_SQLITE_SEARCH_VECTOR_CHUNKS_LOCATION,
    CREATE_SQLITE_SEARCH_VECTOR_CHUNKS_UNIQUE,
)


@dataclass
class SchemaScript:
    """A rendered SQLite test schema, ready to replay into a fresh database.

    ``table_names`` records the ORM tables the script was built from: a test module
    that declares a model after the session's first test (``ModelTest`` in
    tests/repository/test_repository.py) changes that set, and the script must be
    rebuilt instead of silently dropping the table for the rest of the session.
    """

    db_path: Path
    initialize_search_storage: bool
    script: str
    table_names: frozenset[str] = field(default_factory=frozenset)

    async def ensure_current(self) -> None:
        """Rebuild the script when ORM tables were registered after it was rendered."""
        if self.table_names == frozenset(Base.metadata.tables):
            return
        fresh = await build_schema_script(
            self.db_path, initialize_search_storage=self.initialize_search_storage
        )
        self.script = fresh.script
        self.table_names = fresh.table_names


async def build_schema_script(
    db_path: Path, *, initialize_search_storage: bool = False
) -> SchemaScript:
    """Render the test schema into ``db_path`` and return it as replayable SQL.

    ``initialize_search_storage`` builds the vector storage production creates when
    it opens a database (#1955), so integration tests open theirs the same way.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.unlink(missing_ok=True)

    if initialize_search_storage:
        await _build_semantic_search_storage(db_path)
    else:
        _build_plain_search_storage(db_path)

    return SchemaScript(
        db_path=db_path,
        initialize_search_storage=initialize_search_storage,
        script=_dump_schema_script(db_path),
        table_names=frozenset(Base.metadata.tables),
    )


def _build_plain_search_storage(db_path: Path) -> None:
    """Create the ORM tables plus the keyword-search storage, as unit tests need them."""
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        Base.metadata.create_all(engine)
        with engine.begin() as connection:
            for statement in _SQLITE_SEARCH_STORAGE:
                connection.execute(statement)
    finally:
        engine.dispose()


async def _build_semantic_search_storage(db_path: Path) -> None:
    """Create the schema plus vector storage the way the application does at open."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        # Trigger: integration tests need the search and vector tables before any
        # request runs.
        # Why: left to the first embedding, the vector-table DDL runs while other
        # connections search; each schema change reloads their view of the
        # database, and a reconnect that overlaps the DDL fails with "vtable
        # constructor failed: search_index" (#1955).
        # Outcome: the template carries the same storage a production open creates.
        await create_search_repository(
            session_maker, project_id=1, app_config=BasicMemoryConfig(env="test")
        ).init_search_index()
    finally:
        await engine.dispose()


def _dump_schema_script(db_path: Path) -> str:
    """Render every declared object's SQL text into one replayable script.

    Objects are left out when SQLite recreates them for us: ``sqlite_%`` objects are
    SQLite's own, FTS5 marks its shadow tables as ``shadow``, and sqlite-vec creates
    its internal tables itself as plain tables named after the virtual table, so
    those are matched by prefix.
    """
    connection = sqlite3.connect(db_path)
    try:
        statements = [
            row[0]
            for row in connection.execute(
                """
                SELECT sql FROM sqlite_master
                WHERE sql IS NOT NULL
                  AND name NOT LIKE 'sqlite_%'
                  AND name NOT IN (SELECT name FROM pragma_table_list WHERE type = 'shadow')
                  AND NOT EXISTS (
                      SELECT 1 FROM pragma_table_list AS virtual_table
                      WHERE virtual_table.type = 'virtual'
                        AND sqlite_master.name GLOB virtual_table.name || '_*'
                  )
                ORDER BY rowid
                """
            )
        ]
    finally:
        connection.close()

    return ";\n".join(statements) + ";"


async def restore_sqlite_schema(engine: AsyncEngine, template: SchemaScript) -> None:
    """Replay the session schema into a test database the engine just opened."""
    await template.ensure_current()

    async with engine.connect() as connection:
        raw_connection = await connection.get_raw_connection()
        # executescript must run on the engine's own aiosqlite connection: it is the
        # connection that owns this database, and replaying vec0 DDL needs the
        # extension loaded here.
        driver_connection: Any = raw_connection.driver_connection
        if "using vec0" in template.script.lower():
            await _load_sqlite_vec(driver_connection)
        await driver_connection.executescript(template.script)


async def _load_sqlite_vec(driver_connection: Any) -> None:
    """Load the sqlite-vec extension on a test connection, as production does."""
    import sqlite_vec

    await driver_connection.enable_load_extension(True)
    await driver_connection.load_extension(sqlite_vec.loadable_path())
    await driver_connection.enable_load_extension(False)
