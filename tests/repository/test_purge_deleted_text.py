"""Regression tests for #2405: deleted note text must not stay readable in memory.db.

With ``sqlite_secure_delete`` on, every connection zeroes freed pages and each
delete batch is followed by one FTS5 'optimize' merge plus a TRUNCATE WAL
checkpoint, so neither the .db bytes nor the -wal frames keep deleted text.
"""

from pathlib import Path
from types import SimpleNamespace
from typing import cast

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.config import BasicMemoryConfig, ProjectEntry
from basic_memory.db import DatabaseType
from basic_memory.indexing.deleted_text_purge import SQLiteDeletedTextPurger
from basic_memory.repository.search_repository_base import SearchRepositoryBase
from basic_memory.repository.sqlite_search_repository import (
    SQLiteSearchRepository,
    purge_deleted_search_text,
)
from tests.sqlite_test_schema import restore_sqlite_schema

MARKER = "QQ2405MARKERSECRET"
SURVIVOR = "QQ2405SURVIVORROW"


def _config(db_dir: Path, *, secure_delete: bool) -> BasicMemoryConfig:
    return BasicMemoryConfig(
        env="test",
        projects={"test-project": ProjectEntry(path=str(db_dir))},
        default_project="test-project",
        sqlite_secure_delete=secure_delete,
    )


async def _truncate_checkpoint(engine: AsyncEngine) -> None:
    """Flush the WAL into the .db file so byte greps see the stored text."""
    async with engine.connect() as conn:
        conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")


async def _insert_search_row(
    session_maker: async_sessionmaker[AsyncSession], entity_id: int, token: str
) -> None:
    # A large body spills onto overflow pages and, written in its own commit,
    # forms its own FTS5 segment so a later delete leaves a mergeable marker.
    body = f"{token} " * 2000 + "agent memory note " * 2000
    async with db.scoped_session(session_maker) as session:
        await session.execute(
            text(
                "INSERT INTO search_index"
                "(rowid, id, title, content_stems, content_snippet,"
                " permalink, type, project_id, entity_id)"
                " VALUES (:rowid, :id, :title, :stems, :snippet,"
                " :permalink, 'entity', 1, :id)"
            ),
            {
                "rowid": entity_id,
                "id": entity_id,
                "title": f"Note {entity_id}",
                "stems": body,
                "snippet": body[:200],
                "permalink": f"notes/note-{entity_id}",
            },
        )


def _wal_bytes(db_path: Path) -> bytes:
    wal = Path(str(db_path) + "-wal")
    return wal.read_bytes() if wal.exists() else b""


async def test_purge_removes_deleted_text_from_db_and_wal(
    tmp_path: Path, sqlite_schema_script
) -> None:
    """Deleted search text leaves neither the .db bytes nor the -wal frames."""
    db_path = tmp_path / "memory.db"
    config = _config(tmp_path, secure_delete=True)
    async with db.engine_session_factory(db_path, DatabaseType.FILESYSTEM, config=config) as (
        engine,
        session_maker,
    ):
        await restore_sqlite_schema(engine, sqlite_schema_script)
        repository = SQLiteSearchRepository(session_maker, project_id=1, app_config=config)

        for entity_id in (1, 2, 3):
            await _insert_search_row(session_maker, entity_id, MARKER)
        await _insert_search_row(session_maker, 99, SURVIVOR)
        await _truncate_checkpoint(engine)

        for entity_id in (1, 2, 3):
            await repository.delete_by_entity_id(entity_id)
        # Pre-purge: FTS5 keeps the deleted term inside live segment rows, so the
        # marker is still readable in the file even though the rows are gone.
        assert MARKER.encode() in db_path.read_bytes()

        await repository.purge_deleted_text()

        assert MARKER.encode() not in db_path.read_bytes()
        assert MARKER.encode() not in _wal_bytes(db_path)
        # The surviving row still matches and the index passes its own check.
        async with db.scoped_session(session_maker) as session:
            rows = await session.execute(
                text("SELECT rowid FROM search_index WHERE search_index MATCH :token"),
                {"token": SURVIVOR},
            )
            assert [row[0] for row in rows.all()] == [99]
            await session.execute(
                text("INSERT INTO search_index(search_index) VALUES('integrity-check')")
            )


async def test_purge_is_noop_when_secure_delete_disabled(
    tmp_path: Path, sqlite_schema_script
) -> None:
    """Default config leaves the index untouched: opt-in means no hidden cost."""
    db_path = tmp_path / "memory.db"
    config = _config(tmp_path, secure_delete=False)
    async with db.engine_session_factory(db_path, DatabaseType.FILESYSTEM, config=config) as (
        engine,
        session_maker,
    ):
        await restore_sqlite_schema(engine, sqlite_schema_script)
        repository = SQLiteSearchRepository(session_maker, project_id=1, app_config=config)

        await _insert_search_row(session_maker, 1, MARKER)
        await _truncate_checkpoint(engine)
        await repository.delete_by_entity_id(1)
        await _truncate_checkpoint(engine)

        await repository.purge_deleted_text()

        assert MARKER.encode() in db_path.read_bytes()


async def test_purge_tolerates_busy_wal_checkpoint(tmp_path: Path, sqlite_schema_script) -> None:
    """A concurrent reader blocks TRUNCATE; the purge still merges and retries later."""
    db_path = tmp_path / "memory.db"
    config = _config(tmp_path, secure_delete=True)
    async with db.engine_session_factory(db_path, DatabaseType.FILESYSTEM, config=config) as (
        engine,
        session_maker,
    ):
        await restore_sqlite_schema(engine, sqlite_schema_script)
        repository = SQLiteSearchRepository(session_maker, project_id=1, app_config=config)

        await _insert_search_row(session_maker, 1, MARKER)
        await _truncate_checkpoint(engine)
        await repository.delete_by_entity_id(1)

        # Pin a read snapshot on a second pooled connection so the checkpoint
        # cannot truncate the WAL this time.
        reader = await engine.connect()
        await reader.exec_driver_sql("BEGIN")
        await reader.exec_driver_sql("SELECT count(*) FROM search_index")
        try:
            await repository.purge_deleted_text()
        finally:
            await reader.close()
        # The merge still ran: the marker is gone from the .db bytes even though
        # the blocked checkpoint left the WAL in place for the next purge.
        await _truncate_checkpoint(engine)
        assert MARKER.encode() not in db_path.read_bytes()

        await repository.purge_deleted_text()
        assert MARKER.encode() not in _wal_bytes(db_path)


async def test_base_purge_deleted_text_is_noop() -> None:
    """Backends without a local index file (Postgres) purge nothing."""
    await SearchRepositoryBase.purge_deleted_text(cast(SearchRepositoryBase, None))


async def test_purge_skips_non_sqlite_session_factory() -> None:
    """A Postgres-bound session factory has no local index file to purge."""
    fake_engine = SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))
    fake_session_maker = SimpleNamespace(kw={"bind": fake_engine})

    await purge_deleted_search_text(
        cast(async_sessionmaker[AsyncSession], fake_session_maker),
        secure_delete_enabled=True,
    )


async def test_purge_skips_merge_when_search_index_missing(tmp_path: Path) -> None:
    """An uninitialized database has no search_index to optimize (#2405).

    search_index is created at runtime by init_search_index(), not by an Alembic
    migration, so a purge that reaches such a database (e.g. removing a project
    that was never indexed) must skip the merge instead of raising
    OperationalError, while the WAL checkpoint still runs.
    """
    db_path = tmp_path / "memory.db"
    config = _config(tmp_path, secure_delete=True)
    async with db.engine_session_factory(db_path, DatabaseType.FILESYSTEM, config=config) as (
        engine,
        session_maker,
    ):
        # Deliberately no schema restore: search_index does not exist.
        await purge_deleted_search_text(session_maker, secure_delete_enabled=True)

        async with db.scoped_session(session_maker) as session:
            result = await session.execute(
                text(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'search_index'"
                )
            )
            assert result.scalar() is None


async def test_sqlite_deleted_text_purger_delegates(tmp_path: Path) -> None:
    """The composition adapter forwards the config flag to the purge function."""
    purger = SQLiteDeletedTextPurger(
        session_maker=cast(async_sessionmaker[AsyncSession], SimpleNamespace()),
        app_config=_config(tmp_path, secure_delete=False),
    )

    # Disabled flag: the adapter calls the function, which returns before any DB work.
    await purger.purge_deleted_text()
