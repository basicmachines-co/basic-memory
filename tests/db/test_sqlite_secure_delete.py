"""Regression tests for #2405: deleted note text stays in the local SQLite index file.

Three layers keep deleted content out of the database file:

- ``PRAGMA secure_delete=ON`` on every SQLite connection zeroes freed pages (note
  bodies, observations, vector chunk text),
- FTS5 keeps deleted rows' tokens in its segments until they are merged, so deleting
  a note's search rows runs FTS5 ``optimize`` afterwards (``sqlite_fts_maintenance``).
  The FTS5 ``secure-delete`` option is deliberately not used: before SQLite 3.55.0 it
  can corrupt the index (https://sqlite.org/bugs/info/e86d30379622da2333367779d33459bd6a625688997b50d9c47a1dd6dadf571b).
- the merge and a ``PRAGMA wal_checkpoint(TRUNCATE)`` run after the delete commits, so
  the original ``INSERT`` frames in the WAL do not keep the deleted text and the
  index-wide merge does not hold SQLite's write lock inside the delete transaction.
"""

from datetime import datetime, timezone
from typing import cast

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.repository.accepted_note_search_repository import AcceptedNoteSearchRepository
from basic_memory.repository.search_index_row import SearchIndexRow
from basic_memory.repository.sqlite_fts_maintenance import (
    FTS5_OPTIMIZE_SQL,
    delete_removed_rows,
    is_sqlite_session,
    optimize_fts_index,
    run_pending_fts_purge,
    schedule_fts_purge,
)
from basic_memory.repository.sqlite_search_repository import SQLiteSearchRepository
from basic_memory.schemas.search import SearchItemType
from basic_memory.services.note_content_writes import accepted_note_transaction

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


async def _repository(
    tmp_path,
) -> tuple[SQLiteSearchRepository, AsyncEngine, async_sessionmaker[AsyncSession]]:
    db_path = tmp_path / "index.db"
    engine = db._create_sqlite_engine(f"sqlite+aiosqlite:///{db_path}", db.DatabaseType.FILESYSTEM)
    session_maker = async_sessionmaker(engine, expire_on_commit=False)
    repository = SQLiteSearchRepository(session_maker, project_id=1)
    await repository.init_search_index()
    return repository, engine, session_maker


async def _checkpoint(engine) -> None:
    async with engine.connect() as conn:
        await conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")


def _record_ft_events(engine: AsyncEngine) -> list[str]:
    """Record the delete, commit, optimize and checkpoint statements on one engine."""
    events: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def record_statement(conn, cursor, statement, parameters, context, executemany) -> None:
        lowered = statement.lower()
        if "values('optimize')" in lowered:
            events.append("optimize")
        elif "wal_checkpoint" in lowered:
            events.append("checkpoint")
        elif lowered.lstrip().startswith("delete from search_index"):
            events.append("delete")

    @event.listens_for(engine.sync_engine, "commit")
    def record_commit(conn) -> None:
        events.append("commit")

    return events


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
    """FTS5 keeps deleted tokens until segments merge; deleting search rows merges them.

    The production delete path must also truncate the WAL itself: a manual checkpoint
    here would hide a missing one and leave the deleted text in ``-wal`` frames.
    """
    repository, engine, _ = await _repository(tmp_path)
    db_path = tmp_path / "index.db"
    try:
        await repository.index_item(_row(1, 1, BODY))
        # The live row's INSERT frame sits in the WAL until the delete truncates it.
        assert MARKER.encode() in _file_bytes(db_path)

        await repository.delete_by_entity_id(1)
        assert MARKER.encode() not in _file_bytes(db_path)
    finally:
        await engine.dispose()

    assert MARKER.encode() not in _file_bytes(db_path)
    assert _integrity_ok(db_path)


@pytest.mark.asyncio
async def test_delete_runs_fts_purge_after_the_delete_transaction_commits(tmp_path):
    """The index-wide merge and WAL truncation happen after commit, not inside it."""
    repository, engine, _ = await _repository(tmp_path)
    events = _record_ft_events(engine)
    try:
        await repository.index_item(_row(1, 1, BODY))
        events.clear()

        await repository.delete_by_entity_id(1)
    finally:
        await engine.dispose()

    assert events.count("optimize") == 1
    assert events.count("checkpoint") == 1
    assert events.index("delete") < events.index("commit") < events.index("optimize")
    assert events.index("optimize") < events.index("checkpoint")


@pytest.mark.asyncio
async def test_accepted_note_delete_purge_runs_only_after_its_transaction_commits(tmp_path):
    """A caller-owned transaction (accepted note delete) defers the purge to commit."""
    repository, engine, session_maker = await _repository(tmp_path)
    events = _record_ft_events(engine)
    delete_repository = AcceptedNoteSearchRepository(project_id=1)
    try:
        await repository.index_item(_row(1, 1, BODY))
        events.clear()

        async with accepted_note_transaction(session_maker) as session:
            await delete_repository.delete_entity(session, 1)
            # Inside the delete transaction no index-wide merge holds the write lock.
            assert "optimize" not in events

        assert events.count("optimize") == 1
        assert events.count("checkpoint") == 1
        assert events.index("delete") < events.index("commit") < events.index("optimize")
        assert events.index("optimize") < events.index("checkpoint")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_permalink_and_project_delete_paths_truncate_the_wal(tmp_path):
    """The other standalone search delete methods also purge after their own commit."""
    repository, engine, _ = await _repository(tmp_path)
    db_path = tmp_path / "index.db"
    events = _record_ft_events(engine)
    try:
        await repository.index_item(_row(1, 1, BODY))
        events.clear()
        await repository.delete_by_permalink("notes/warehouse-1", SearchItemType.ENTITY)
        assert events.count("optimize") == 1
        assert events.count("checkpoint") == 1
        assert MARKER.encode() not in _file_bytes(db_path)

        events.clear()
        await repository.index_item(_row(1, 2, BODY))
        events.clear()
        await repository.delete_project_search_rows()
        assert events.count("optimize") == 1
        assert events.count("checkpoint") == 1
        assert MARKER.encode() not in _file_bytes(db_path)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_optimize_failure_propagates_after_the_delete_commits(tmp_path):
    """A failed post-commit merge reaches the caller; the committed delete stays deleted."""
    repository, engine, session_maker = await _repository(tmp_path)

    def fail_optimize(conn, cursor, statement, parameters, context, executemany) -> None:
        if "values('optimize')" in statement.lower():
            raise RuntimeError("database or disk is full")

    event.listen(engine.sync_engine, "before_cursor_execute", fail_optimize)
    try:
        await repository.index_item(_row(1, 1, BODY))

        with pytest.raises(RuntimeError, match="disk is full"):
            await repository.delete_by_entity_id(1)

        async with session_maker() as session:
            remaining = await session.scalar(
                text("SELECT count(*) FROM search_index WHERE entity_id = 1")
            )
        assert remaining == 0
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", fail_optimize)
        await engine.dispose()


@pytest.mark.asyncio
async def test_busy_wal_checkpoint_does_not_fail_the_committed_delete(tmp_path):
    """A reader holding a WAL snapshot makes TRUNCATE report busy; the delete still succeeds."""
    import sqlite3

    repository, engine, _ = await _repository(tmp_path)
    db_path = tmp_path / "index.db"
    try:
        await repository.index_item(_row(1, 1, BODY))
        reader = sqlite3.connect(db_path, isolation_level=None)
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM search_index").fetchone()
        try:
            await repository.delete_by_entity_id(1)
        finally:
            reader.execute("COMMIT")
            reader.close()

        assert await repository.get_entity_search_rows(1) == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_rolled_back_delete_never_runs_the_fts_purge(tmp_path):
    """A delete whose transaction rolls back schedules nothing that reaches the file."""
    repository, engine, session_maker = await _repository(tmp_path)
    events = _record_ft_events(engine)
    try:
        await repository.index_item(_row(1, 1, BODY))
        events.clear()

        with pytest.raises(RuntimeError, match="rollback"):
            async with db.scoped_session(session_maker) as session:
                await session.execute(text("DELETE FROM search_index WHERE entity_id = 1"))
                schedule_fts_purge(session)
                raise RuntimeError("rollback")
    finally:
        await engine.dispose()

    assert "optimize" not in events
    assert "checkpoint" not in events


@pytest.mark.asyncio
async def test_optimize_failure_propagates():
    """A failed merge (e.g. SQLITE_FULL) must not be hidden from the caller."""

    class _FailingSession:
        async def execute(self, statement):
            raise RuntimeError("database or disk is full")

    with pytest.raises(RuntimeError, match="disk is full"):
        await optimize_fts_index(cast(AsyncSession, _FailingSession()))


@pytest.mark.asyncio
async def test_purge_helpers_ignore_sessions_without_info():
    """Test doubles without a session ``info`` mapping skip the purge instead of failing."""

    class _PlainSession:
        async def execute(self, statement):  # pragma: no cover - must never be called
            raise AssertionError("no SQL expected")

    schedule_fts_purge(cast(AsyncSession, _PlainSession()))
    await run_pending_fts_purge(cast(AsyncSession, _PlainSession()))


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
