"""Locate the Postgres server a test session uses, one database per xdist worker.

CI provides a single Postgres service through BASIC_MEMORY_TEST_POSTGRES_URL. Every
test truncates and rebuilds the schema, so xdist workers sharing one database would
wipe each other's rows. Each worker therefore gets its own database on that server,
named after the configured database plus the worker id. Without xdist, the session
uses the configured database unchanged.

Without a configured URL, each session (and so each worker) starts its own
testcontainers server, which is already isolated.
"""

import asyncio
import functools
import os
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, URL, create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DisconnectionError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from basic_memory import db
from basic_memory.models import Base
from basic_memory.models.search import (
    CREATE_POSTGRES_SEARCH_INDEX_FTS,
    CREATE_POSTGRES_SEARCH_INDEX_FTS_CHUNKS_INDEX,
    CREATE_POSTGRES_SEARCH_INDEX_FTS_CHUNKS_SCRIPT_NGRAMS_INDEX,
    CREATE_POSTGRES_SEARCH_INDEX_FTS_CHUNKS_TABLE,
    CREATE_POSTGRES_SEARCH_INDEX_METADATA,
    CREATE_POSTGRES_SEARCH_INDEX_PERMALINK,
    CREATE_POSTGRES_SEARCH_INDEX_ENTITY_ID,
    CREATE_POSTGRES_SEARCH_INDEX_RELATION_FROM_ID,
    CREATE_POSTGRES_SEARCH_INDEX_SCRIPT_NGRAMS_FTS,
    CREATE_POSTGRES_SEARCH_INDEX_TABLE,
    CREATE_POSTGRES_SEARCH_VECTOR_CHUNKS_INDEX,
    CREATE_POSTGRES_SEARCH_VECTOR_CHUNKS_LOCATION_INDEX,
    CREATE_POSTGRES_SEARCH_VECTOR_CHUNKS_TABLE,
)

SEARCH_SCHEMA = [
    CREATE_POSTGRES_SEARCH_INDEX_TABLE,
    CREATE_POSTGRES_SEARCH_INDEX_FTS,
    CREATE_POSTGRES_SEARCH_INDEX_SCRIPT_NGRAMS_FTS,
    CREATE_POSTGRES_SEARCH_INDEX_FTS_CHUNKS_TABLE,
    CREATE_POSTGRES_SEARCH_INDEX_FTS_CHUNKS_INDEX,
    CREATE_POSTGRES_SEARCH_INDEX_FTS_CHUNKS_SCRIPT_NGRAMS_INDEX,
    CREATE_POSTGRES_SEARCH_INDEX_METADATA,
    CREATE_POSTGRES_SEARCH_INDEX_PERMALINK,
    CREATE_POSTGRES_SEARCH_INDEX_ENTITY_ID,
    CREATE_POSTGRES_SEARCH_INDEX_RELATION_FROM_ID,
    CREATE_POSTGRES_SEARCH_VECTOR_CHUNKS_TABLE,
    CREATE_POSTGRES_SEARCH_VECTOR_CHUNKS_INDEX,
    CREATE_POSTGRES_SEARCH_VECTOR_CHUNKS_LOCATION_INDEX,
]


def configured_postgres_sync_url() -> str | None:
    """Return the psycopg2 URL of this session's database on the configured server."""
    configured_url = os.environ.get("BASIC_MEMORY_TEST_POSTGRES_URL") or os.environ.get(
        "POSTGRES_TEST_URL"
    )
    if not configured_url:
        return None

    sync_url = (
        configured_url.replace("postgresql+asyncpg://", "postgresql+psycopg2://", 1)
        .replace("postgresql://", "postgresql+psycopg2://", 1)
        .replace("postgres://", "postgresql+psycopg2://", 1)
    )
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if not worker:
        return sync_url
    return _fresh_worker_database(sync_url, worker)


def pooled_test_engine(async_url: str) -> AsyncEngine:
    """Create one test's pooled asyncpg engine.

    The session-wide engine uses NullPool because it outlives each test's event loop,
    and an asyncpg connection only works on the loop that opened it. NullPool opens a
    new connection, with a SCRAM login hashed in Python, for every scoped session, and
    one note write opens dozens. That churn made Postgres tests several times slower
    than SQLite. A pool per test keeps connections, and the caller disposes it at
    teardown.

    CLI tests still run commands in-process under their own asyncio.run loop, so a
    connection checked out on a different loop than the one that opened it is
    discarded and replaced.
    """
    engine = create_async_engine(async_url, echo=False, pool_size=5, max_overflow=10)

    @event.listens_for(engine.sync_engine, "connect")
    def remember_loop(dbapi_connection, connection_record) -> None:
        connection_record.info["loop"] = asyncio.get_running_loop()

    @event.listens_for(engine.sync_engine, "checkout")
    def reject_other_loop(dbapi_connection, connection_record, proxy) -> None:
        if connection_record.info["loop"] is not asyncio.get_running_loop():
            raise DisconnectionError("pooled connection belongs to another event loop")

    return engine


# Fixtures resolve the URL for every test; the database is rebuilt once per session.
@functools.cache
def _fresh_worker_database(sync_url: str, worker: str) -> str:
    """Recreate this worker's database with the test schema and return its URL.

    The database is dropped first, so a session never inherits state a previous run
    left on a reused server (a schema a test created, a half-reset table).
    """
    server_url = make_url(sync_url)
    worker_url = server_url.set(database=f"{server_url.database}_{worker}")

    # CREATE DATABASE cannot run inside a transaction block. Callers only rewrite the
    # psycopg2 URL to asyncpg; these admin connections use psycopg (v3), the installed
    # sync driver.
    admin = create_engine(
        server_url.set(drivername="postgresql+psycopg"), isolation_level="AUTOCOMMIT"
    )
    try:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{worker_url.database}" WITH (FORCE)'))
            conn.execute(text(f'CREATE DATABASE "{worker_url.database}"'))
    finally:
        admin.dispose()

    # Why: the per-test reset only runs for tests that use the engine fixture. A worker's
    #      first test may instead start the MCP lifespan, whose migrations would build the
    #      Alembic schema (naive timestamps, extra foreign keys) that create_all never fixes.
    # Outcome: every worker starts from the same metadata schema, stamped at head.
    _build_test_schema(worker_url)

    return worker_url.render_as_string(hide_password=False)


def _build_test_schema(worker_url: URL) -> None:
    engine = create_engine(worker_url.set(drivername="postgresql+psycopg"))
    try:
        with engine.begin() as conn:
            Base.metadata.create_all(conn)
            for statement in SEARCH_SCHEMA:
                conn.execute(statement)
            _stamp_head(conn)
    finally:
        engine.dispose()


def _stamp_head(conn: Connection) -> None:
    alembic_dir = Path(db.__file__).parent / "alembic"
    head = ScriptDirectory(str(alembic_dir)).get_current_head()
    conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)"))
    conn.execute(text("INSERT INTO alembic_version (version_num) VALUES (:head)"), {"head": head})


# --- Per-test reset ---
# Tables the search repositories create themselves; Base.metadata does not model them.
_SEARCH_TABLE_NAMES = frozenset({"search_index", "search_index_fts_chunks", "search_vector_chunks"})

# alembic_version keeps its row: it records that this database is at head, and
# stamping it again on every test would cost an Alembic run per test.
_TABLE_NAMES_QUERY = text(
    "SELECT relname FROM pg_class "
    "WHERE relnamespace = current_schema()::regnamespace "
    "AND relkind = 'r' AND relname <> 'alembic_version'"
)


def expected_table_names() -> frozenset[str]:
    """Every table a clean test schema must have, resolved at call time.

    Resolved per call because a test module can declare a model after conftest
    import (``ModelTest`` in tests/repository/test_repository.py).
    """
    return frozenset(Base.metadata.tables) | _SEARCH_TABLE_NAMES


async def reset_postgres_schema(engine: AsyncEngine, async_url: str) -> None:
    """Clear the shared schema between tests, rebuilding it only when it was damaged."""
    if await _schema_needs_rebuild(engine):
        await rebuild_postgres_schema(engine, async_url)
    try:
        await _truncate_all_tables(engine)
    except ProgrammingError:
        # Trigger: a test altered a table the baseline expects (renamed a column,
        # replaced it with a view), so TRUNCATE cannot clear every table.
        # Why: TRUNCATE is one statement per test and repairs nothing; recreating
        # the schema is the only path that restores the shape.
        # Outcome: the schema is rebuilt once, then cleared as usual.
        await rebuild_postgres_schema(engine, async_url)
        await _truncate_all_tables(engine)


async def rebuild_postgres_schema(engine: AsyncEngine, async_url: str) -> None:
    """Recreate the whole test schema, then clear it."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        for statement in SEARCH_SCHEMA:
            await conn.execute(statement)
        await _truncate_all_tables(conn)
        alembic_version_exists = (
            await conn.execute(text("SELECT to_regclass('public.alembic_version')"))
        ).scalar() is not None

    if not alembic_version_exists:
        command.stamp(_alembic_config(async_url), "head")


async def _truncate_all_tables(engine_or_connection: AsyncEngine | AsyncConnection) -> None:
    """Clear every table in one statement, resetting identity columns."""
    if isinstance(engine_or_connection, AsyncConnection):
        await _truncate_tables_on(engine_or_connection)
        return
    async with engine_or_connection.begin() as conn:
        await _truncate_tables_on(conn)


async def _truncate_tables_on(conn: AsyncConnection) -> None:
    table_names = [name for (name,) in await conn.execute(_TABLE_NAMES_QUERY)]
    if not table_names:
        return
    quoted_names = ", ".join(f'"{name}"' for name in sorted(table_names))
    await conn.execute(text(f"TRUNCATE TABLE {quoted_names} RESTART IDENTITY CASCADE"))


async def _schema_needs_rebuild(engine: AsyncEngine) -> bool:
    """Whether a table the baseline expects is gone, e.g. dropped by a test."""
    async with engine.connect() as conn:
        present = {name for (name,) in await conn.execute(_TABLE_NAMES_QUERY)}
    return not expected_table_names() <= present


def _alembic_config(async_url: str) -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(db.__file__).parent / "alembic"))
    cfg.set_main_option("sqlalchemy.url", async_url)
    cfg.set_main_option("revision_environment", "false")
    return cfg
