"""Regression tests for #2405: deleted note text stays in the local SQLite index file.

Two layers keep deleted content out of the database file:

- ``PRAGMA secure_delete=ON`` on every SQLite connection zeroes freed pages (note
  bodies, observations, vector chunk text),
- FTS5 keeps deleted rows' tokens in its segments until they are merged, so deleting
  a note's search rows runs FTS5 ``optimize`` afterwards (``sqlite_fts_maintenance``).
  The FTS5 ``secure-delete`` option is deliberately not used: before SQLite 3.55.0 it
  can corrupt the index (https://sqlite.org/bugs/info/e86d30379622da2333367779d33459bd6a625688997b50d9c47a1dd6dadf571b).
"""

from datetime import datetime, timezone
from typing import cast

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.repository.search_index_row import SearchIndexRow
from basic_memory.repository.sqlite_fts_maintenance import (
    FTS5_OPTIMIZE_SQL,
    delete_removed_rows,
    is_sqlite_session,
    optimize_fts_index,
)
from basic_memory.repository.sqlite_search_repository import SQLiteSearchRepository
from basic_memory.schemas.search import SearchItemType

MARKER = "zqxjkvelmora7731"
FILLER = "placeholder words to push the payload onto overflow pages " * 4  # ~240 chars
# Over 8 KB so the row spills onto SQLite overflow pages: PRAGMA secure_delete=FAST
# leaves those behind, only ON clears them.
BODY = (
    ("filler text " * 5000) + f"The spare key code for the Velmora warehouse is {MARKER}. " + FILLER
)


def _file_bytes(path) -> bytes:
    data = path.read_bytes()
    wal = path.with_name(path.name + "-wal")
    if wal.exists():
        data += wal.read_bytes()
    return data


def _row(project_id: int, entity_id: int, content: str) -> SearchIndexRow:
    now = datetime.now(timezone.utc)
    return SearchIndexRow(
        id=entity_id,
        entity_id=entity_id,
        type=SearchItemType.ENTITY.value,
        title="Warehouse",
        content_stems=content.lower(),
        content_snippet=content,
        permalink=f"notes/warehouse-{entity_id}",
        file_path=f"notes/warehouse-{entity_id}.md",
        created_at=now,
        updated_at=now,
        project_id=project_id,
        metadata={"note_type": "note"},
    )


async def _repository(tmp_path) -> tuple[SQLiteSearchRepository, AsyncEngine]:
    db_path = tmp_path / "index.db"
    engine = db._create_sqlite_engine(f"sqlite+aiosqlite:///{db_path}", db.DatabaseType.FILESYSTEM)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    repository = SQLiteSearchRepository(session_maker, project_id=1)
    await repository.init_search_index()
    return repository, engine


async def _checkpoint(engine) -> None:
    async with engine.connect() as conn:
        await conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")


def _integrity_ok(db_path) -> bool:
    import sqlite3

    connection = sqlite3.connect(db_path)
    try:
        connection.execute("INSERT INTO search_index(search_index) VALUES('integrity-check')")
        return True
    except sqlite3.DatabaseError:
        return False
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_sqlite_connections_enable_secure_delete(tmp_path):
    """Every pooled SQLite connection zeroes freed pages instead of leaving them."""
    engine = db._create_sqlite_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'secure.db'}", db.DatabaseType.FILESYSTEM
    )
    try:
        async with engine.connect() as conn:
            value = (await conn.execute(text("PRAGMA secure_delete"))).scalar_one()
        assert value == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_deleted_note_body_is_absent_from_the_database_file(tmp_path):
    """A deleted note's text is zeroed out of the file, including overflow pages."""
    db_path = tmp_path / "notes.db"
    engine = db._create_sqlite_engine(f"sqlite+aiosqlite:///{db_path}", db.DatabaseType.FILESYSTEM)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text("CREATE TABLE note_content (id INTEGER PRIMARY KEY, markdown_content TEXT)")
            )
            await conn.execute(
                text("INSERT INTO note_content (id, markdown_content) VALUES (1, :body)"),
                {"body": BODY},
            )
            await conn.execute(text("DELETE FROM note_content WHERE id = 1"))
        await _checkpoint(engine)
    finally:
        await engine.dispose()

    assert MARKER.encode() not in _file_bytes(db_path)


@pytest.mark.asyncio
async def test_delete_by_entity_id_removes_deleted_tokens_from_the_fts_index(tmp_path):
    """FTS5 keeps deleted tokens until segments merge; deleting search rows merges them."""
    repository, engine = await _repository(tmp_path)
    db_path = tmp_path / "index.db"
    try:
        await repository.index_item(_row(1, 1, BODY))
        await _checkpoint(engine)
        assert MARKER.encode() in _file_bytes(db_path)  # the live row is indexed

        await repository.delete_by_entity_id(1)
        await _checkpoint(engine)
    finally:
        await engine.dispose()

    assert MARKER.encode() not in _file_bytes(db_path)
    assert _integrity_ok(db_path)


@pytest.mark.asyncio
async def test_optimize_failure_propagates_so_the_delete_transaction_fails():
    """A failed merge (e.g. SQLITE_FULL rolls the transaction back) must not be hidden."""

    class _FailingSession:
        async def execute(self, statement):
            raise RuntimeError("database or disk is full")

    with pytest.raises(RuntimeError, match="disk is full"):
        await optimize_fts_index(cast(AsyncSession, _FailingSession()))


def test_delete_removed_rows_reads_rowcount():
    class _Result:
        def __init__(self, rowcount):
            self.rowcount = rowcount

    assert delete_removed_rows(_Result(3)) is True
    assert delete_removed_rows(_Result(0)) is False
    assert delete_removed_rows(_Result(-1)) is False  # DB-API "unknown count": skip the merge
    assert delete_removed_rows(_Result(None)) is False


def test_is_sqlite_session_checks_dialect_name():
    class _Dialect:
        def __init__(self, name):
            self.name = name

    class _Bind:
        def __init__(self, name):
            self.dialect = _Dialect(name)

    class _Session:
        def __init__(self, name):
            self._bind = _Bind(name)

        def get_bind(self):
            return self._bind

    assert is_sqlite_session(cast(AsyncSession, _Session("sqlite"))) is True
    assert is_sqlite_session(cast(AsyncSession, _Session("postgresql"))) is False
    assert FTS5_OPTIMIZE_SQL == "INSERT INTO search_index(search_index) VALUES('optimize')"
