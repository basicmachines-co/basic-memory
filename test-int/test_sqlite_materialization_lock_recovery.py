"""Native SQLite lock recovery for local note materialization.

Every SQLite connection Basic Memory opens gets WAL plus ``PRAGMA busy_timeout=10000``
(``db.py`` ``_configure_sqlite_connection``). These tests pin what that buys the
real claim/publish/status transactions of the local materialization path
(``indexing/note_materialization_runner.py``) against isolated, file-backed databases.

Behavior that motivates the assertions below:

- A transient writer (another connection holding ``BEGIN IMMEDIATE``) is absorbed by
  the busy handler: the claim and the publishing transaction wait for their UPDATE
  and then commit. pysqlite's legacy transaction mode emits no BEGIN for a SELECT, so
  the planning reads in ``publish_written_file_state`` do not pin a WAL snapshot; the
  write is a fresh deferred transaction and the busy handler applies. (A pinned read
  snapshot would instead fail immediately with SQLITE_BUSY, without invoking the
  handler.) Contention is proved where the UPDATE actually executes in SQLite: a
  ``SQLITE_TRACE_STMT`` callback on the contending connection records, on aiosqlite's
  worker thread, whether the holder was still alive as the statement started, and only
  then does the test release it. An injected 200 ms delay ahead of that execution and a
  no-holder negative control keep the record falsifiable, so a signal set too early
  cannot pass. No test asserts an elapsed-time bound; the only timings left are
  generous hang guards. The barrier's arrival wait carries its own deadline, so a missing
  signal fails the test instead of stranding an executor thread.
- A holder that outlives the budget costs two budgets end to end, not one:
  ``run_note_materialization``'s failure handler answers the publish SQLITE_BUSY by
  publishing a ``failed`` status, and that second UPDATE waits its own budget while
  the lock is still held. With the production 10 s budget a persistently locked note
  therefore blocks a materialization worker for roughly 20 s. The test counts the two
  real SQLITE_BUSY attempts -- one from each publisher -- instead of timing them.
- The end state depends on where the lock is let go: if the status write also times
  out the row stays ``writing``; if the holder releases first the status write lands
  and the row becomes ``failed``. The late-release test makes that deterministic by
  releasing and joining the holder on entry to the real failure-status publisher,
  after the publish has already spent its budget, instead of racing a sleep wake.
  Either way no retry machinery runs, the file is already on disk, and the next
  ``recover_stuck_materializations`` sweep re-drives the row through the same
  db_version-guarded preflight/publisher and marks it ``synced``.

A move's source cleanup is covered by
``test_source_marker_clear_lock_keeps_the_source_delete_and_the_stale_marker``.
``run_note_file_delete`` deletes the checksum-guarded source object *first*, then
``RepositoryMoveVacateClearer.clear_move_vacate`` retires its marker in its own
post-commit session, so a lock that outlives the budget leaves the source already deleted
and the marker row behind; ``enqueue_cleanup_file`` records that as
``cleanup_enqueue_failed=True`` on an otherwise ``written`` result. The stale marker
suppresses a later byte-identical object at that path (the move-orphan gate) and is
retired by a materialization to that path or by ``recover_move_vacates``; it never leaves
the old file on disk. The destination marker (``clear_vacate_path``) instead runs inside
the publish session, so it can only fail with the whole publish.
``docs/TRANSACTION_ISOLATION.md`` records both paths.

The exhaustion tests are the only deviation from production PRAGMAs: they override
``busy_timeout`` to 200 ms so the budget expires inside a test, and state so where
they do it. Nothing here changes production behavior.
"""

import asyncio
import sqlite3
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

import aiosqlite
import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.index.note_content_materialization import (
    InlineNoteFileDeleteEnqueuer,
    LocalNoteContentStorage,
    recover_move_vacates,
    recover_stuck_materializations,
)
from basic_memory.indexing.note_file_delete_runner import (
    MoveVacateClearer,
    RepositoryMoveVacateClearer,
)
from basic_memory.indexing.note_materialization_runner import (
    ContentStoreNoteMaterializationFileWriter,
    NoteMaterializationFileWriter,
    NoteMaterializationPublisher,
    NoteMaterializationStatusPublication,
    NoteMaterializationStatusPublisher,
    RepositoryNoteMaterializationPreflight,
    RepositoryNoteMaterializationPublisher,
    RepositoryNoteMaterializationStatusPublisher,
    run_note_materialization,
)
from basic_memory.models import Entity, NoteContent, Project
from basic_memory.repository.note_content_repository import NoteContentRepository
from basic_memory.repository.note_file_vacate_repository import NoteFileVacateRepository
from basic_memory.runtime.note_content import (
    RuntimeNoteMaterializationJobRequest,
    RuntimeNoteMaterializationResult,
    RuntimeNoteMaterializationStatus,
)
from basic_memory.runtime.note_materialization import (
    RuntimePreparedNoteWrite,
    RuntimeWrittenFileState,
)
from basic_memory.runtime.storage import (
    ProjectId,
    RuntimeFileChecksum,
    RuntimeFilePath,
)
from basic_memory.services.file_service import FileService

PREVIOUS_FILE_CHECKSUM = "previous-file-checksum"
MATERIALIZED_CHECKSUM = "materialized-checksum"
MATERIALIZED_AT = datetime(2026, 8, 5, 1, 1, tzinfo=UTC)
# The only PRAGMA these tests change: a budget short enough to expire inside a test.
SHORT_BUDGET_MS = 200
# A hang guard, not a timing assertion: this deadline is passed into the blocking
# ``Event.wait`` itself, because cancelling the awaiting coroutine cannot stop a thread
# that is already inside it, and that thread would pin the loop's default executor.
BARRIER_ARRIVAL_TIMEOUT_S = 10.0
# Strictly longer, so the inner wait returns its own ``False`` before the outer guard
# could cancel the coroutine and leave the thread waiting.
BARRIER_ARRIVAL_GRACE_S = 5.0


def _require_sqlite(engine: AsyncEngine) -> None:
    if engine.dialect.name != "sqlite":
        pytest.skip("native SQLite lock behavior")


async def _seed_materializing_note(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    project_id: int,
    file_path: str,
    markdown: str,
    db_checksum: str,
) -> int:
    """Seed an accepted note the preflight can claim, exactly as a save leaves it."""
    async with db.scoped_session(session_maker) as session:
        entity = Entity(
            project_id=project_id,
            title="SQLite lock recovery",
            note_type="note",
            content_type="text/markdown",
            file_path=file_path,
            checksum=PREVIOUS_FILE_CHECKSUM,
        )
        session.add(entity)
        await session.flush()
        entity_id = entity.id
        await NoteContentRepository(project_id=project_id).create(
            session,
            NoteContent(
                entity_id=entity_id,
                markdown_content=markdown,
                db_version=1,
                db_checksum=db_checksum,
                file_version=None,
                file_checksum=PREVIOUS_FILE_CHECKSUM,
                file_write_status="writing",
            ),
        )
    return entity_id


def _materialization_inputs(
    *,
    project_id: int,
    entity_id: int,
    file_path: str,
    db_checksum: str,
    cleanup_file_path: str | None = None,
    cleanup_file_checksum: str | None = None,
) -> tuple[RuntimeNoteMaterializationJobRequest, RuntimeWrittenFileState]:
    request = RuntimeNoteMaterializationJobRequest(
        project_id=project_id,
        entity_id=entity_id,
        db_version=1,
        db_checksum=db_checksum,
        source="api",
        cleanup_file_path=cleanup_file_path,
        cleanup_file_checksum=cleanup_file_checksum,
    )
    written_file = RuntimeWrittenFileState(
        file_path=file_path,
        file_checksum=MATERIALIZED_CHECKSUM,
        file_updated_at=MATERIALIZED_AT,
        storage_checksum="materialized-etag",
    )
    return request, written_file


async def _note_content_row(
    session_maker: async_sessionmaker[AsyncSession], entity_id: int
) -> NoteContent:
    async with db.scoped_session(session_maker) as session:
        note_content = await session.get(NoteContent, entity_id)
    assert note_content is not None
    return note_content


async def _hold_note_content_lock(
    engine: AsyncEngine,
    entity_id: int,
    *,
    held: asyncio.Event,
    release: asyncio.Event,
    done: threading.Event | None = None,
) -> None:
    """Take SQLite's write lock on the materialization row until `release` is set."""
    async with engine.connect() as holder:
        await holder.execute(text("BEGIN IMMEDIATE"))
        await holder.execute(
            text(
                "UPDATE note_content SET last_materialization_error='lock holder' "
                "WHERE entity_id = :entity_id"
            ),
            {"entity_id": entity_id},
        )
        held.set()
        await release.wait()
        await holder.rollback()
    # Set only once the lock is gone and the connection returned, so a barrier reading it
    # never mistakes a holder that is still rolling back for a released one.
    if done is not None:
        done.set()


def _short_budget_engine(
    engine: AsyncEngine,
    budget_ms: int,
) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    """Second engine on the same file whose only difference is a short busy timeout."""
    short_engine = db._create_sqlite_engine(
        f"sqlite+aiosqlite:///{engine.url.database}",
        db.DatabaseType.FILESYSTEM,
    )

    # Registered after the production connect listener, so it runs last and wins.
    @event.listens_for(short_engine.sync_engine, "connect")
    def _shorten_busy_timeout(dbapi_conn, _connection_record) -> None:
        cursor = dbapi_conn.cursor()
        try:
            cursor.execute(f"PRAGMA busy_timeout={budget_ms}")
        finally:
            cursor.close()

    session_maker = async_sessionmaker(
        bind=short_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )
    return short_engine, session_maker


async def _assert_busy_timeout(engine: AsyncEngine, expected_ms: int) -> None:
    async with engine.connect() as probe:
        configured = (await probe.execute(text("PRAGMA busy_timeout"))).scalar_one()
    assert configured == expected_ms


def _busy_code(error: BaseException) -> int:
    """SQLITE_BUSY is 5; mask extended variants so the code, not a message, is asserted."""
    orig = getattr(error, "orig", error)
    error_code = getattr(orig, "sqlite_errorcode", None)
    assert isinstance(error_code, int), f"expected a SQLite result code, got {error!r}"
    return error_code & 0xFF


def _holder_alive(done: threading.Event | None) -> Callable[[], bool]:
    """Whether the lock holder is still holding, read from its own completion event.

    Evaluated on aiosqlite's worker thread at the instant SQLite starts the contended
    statement, so the answer is the holder's state at that instant. ``None`` means the
    test started no holder at all, and nothing can be holding the lock.
    """
    return lambda: done is not None and not done.is_set()


class _ExecutionBarrier:
    """Whether the holder was alive when the contended UPDATE started in SQLite.

    ``SQLITE_TRACE_STMT`` fires inside ``sqlite3_step`` on aiosqlite's worker thread,
    before the statement requests its write lock, so it is the first point at which the
    statement is genuinely executing. A SQLAlchemy ``before_cursor_execute`` listener
    fires earlier, on the event-loop thread and before the call is queued to the worker:
    a flag set there says nothing about contention, and a test that releases the holder on
    it passes with no contention at all.
    """

    def __init__(self, *, delegate_delay_s: float, holder_alive: Callable[[], bool]) -> None:
        self.delegate_delay_s = delegate_delay_s
        self.holder_alive = holder_alive
        self.arrived = threading.Event()
        self.holder_alive_at_execution: list[bool] = []
        # Keyed by the raw connection: a trace callback belongs to one connection.
        self.watched: dict[int, tuple[aiosqlite.Connection, sqlite3.Connection]] = {}

    @staticmethod
    def matches(statement: str) -> bool:
        normalized = " ".join(statement.upper().split())
        return normalized.startswith("UPDATE") and "NOTE_CONTENT" in normalized

    def trace(self, statement: str) -> None:
        if self.matches(statement):
            self.holder_alive_at_execution.append(self.holder_alive())
            self.arrived.set()

    def watch(self, connection: aiosqlite.Connection, raw: sqlite3.Connection) -> None:
        if id(raw) in self.watched:
            return
        self.watched[id(raw)] = (connection, raw)
        raw.set_trace_callback(self.trace)


async def _await_barrier_arrival(barrier: _ExecutionBarrier) -> None:
    """Wait until the contended UPDATE starts in SQLite, on a deadline the thread obeys.

    ``asyncio.wait_for`` cancels the coroutine it awaits but cannot stop a thread already
    inside ``threading.Event.wait``: the thread keeps waiting and keeps its executor slot,
    so an ``arrived`` that never gets set would hang teardown instead of failing the test.
    The deadline therefore goes into ``Event.wait`` itself; the outer guard is grace only,
    long enough for the thread to return its own ``False`` first.
    """
    arrived = await asyncio.wait_for(
        asyncio.to_thread(barrier.arrived.wait, BARRIER_ARRIVAL_TIMEOUT_S),
        timeout=BARRIER_ARRIVAL_TIMEOUT_S + BARRIER_ARRIVAL_GRACE_S,
    )
    assert arrived, "the contended UPDATE never reached SQLite within the hang guard"


@asynccontextmanager
async def _barrier_at_sqlite_execution(
    *,
    delegate_delay_s: float,
    holder_alive: Callable[[], bool],
) -> AsyncIterator[_ExecutionBarrier]:
    """Signal from inside SQLite's execution of the contended statement.

    The wrapper covers ``aiosqlite.Cursor.execute`` for the duration and only for a
    matching statement: it registers the trace callback on that cursor's connection, waits
    ``delegate_delay_s`` on the same worker thread, then hands the statement to the real
    cursor. The delay is the falsifier -- an ``arrived`` set by anything earlier than
    SQLite would free the holder during it, and ``holder_alive_at_execution`` would record
    ``False`` instead of ``True``.

    Both the wrapper and every trace callback are dropped in ``finally``, before any
    caller's engine disposal, so no teardown and no later test inherits them.
    """
    barrier = _ExecutionBarrier(delegate_delay_s=delegate_delay_s, holder_alive=holder_alive)
    original_execute = aiosqlite.Cursor.execute

    async def execute_with_barrier(
        self: aiosqlite.Cursor,
        sql: str,
        parameters: Iterable[Any] | None = None,
    ) -> aiosqlite.Cursor:
        if not barrier.matches(sql):
            return await original_execute(self, sql, parameters)
        if parameters is None:
            parameters = []

        def run() -> None:
            # On the worker thread the connection may legally take a trace callback, and
            # the callback is registered before the statement can start.
            barrier.watch(self._conn, self._cursor.connection)
            time.sleep(barrier.delegate_delay_s)
            # aiosqlite hands the same value straight to sqlite3; its annotation is the
            # wider ``Iterable``, the sqlite3 stub the narrower parameter union.
            self._cursor.execute(sql, parameters)  # ty: ignore[invalid-argument-type]

        await self._execute(run)
        return self

    setattr(aiosqlite.Cursor, "execute", execute_with_barrier)
    try:
        yield barrier
    finally:
        setattr(aiosqlite.Cursor, "execute", original_execute)
        for connection, raw in barrier.watched.values():
            # sqlite3 refuses a cross-thread callback change, so clear it where it was set.
            await connection._execute(raw.set_trace_callback, None)


class _RecordingPublisher:
    """The real publisher, recording the SQLITE_BUSY it re-raises instead of hiding it."""

    def __init__(
        self,
        inner: NoteMaterializationPublisher,
        raised: list[OperationalError],
    ) -> None:
        self.inner = inner
        self.raised = raised

    async def publish_written_file_state(
        self,
        request: RuntimeNoteMaterializationJobRequest,
        prepared_write: RuntimePreparedNoteWrite,
        written_file: RuntimeWrittenFileState,
    ) -> RuntimeNoteMaterializationResult:
        try:
            return await self.inner.publish_written_file_state(
                request, prepared_write, written_file
            )
        except OperationalError as exc:
            self.raised.append(exc)
            raise


class _RecordingStatusPublisher:
    """The real status publisher, with an optional hook that runs on entry.

    The hook is how the late-release test frees the lock at the exact moment the failure
    handler starts its status write, so that write's outcome follows what the test set
    rather than when the holder's sleep wake happens to be scheduled.
    """

    def __init__(
        self,
        inner: NoteMaterializationStatusPublisher,
        raised: list[OperationalError],
        *,
        before_write: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.inner = inner
        self.raised = raised
        self.before_write = before_write

    async def publish_note_materialization_status(
        self,
        request: RuntimeNoteMaterializationJobRequest,
        publication: NoteMaterializationStatusPublication,
    ) -> None:
        if self.before_write is not None:
            await self.before_write()
        try:
            await self.inner.publish_note_materialization_status(request, publication)
        except OperationalError as exc:
            self.raised.append(exc)
            raise


class _LockBarrierWriter:
    """The production content-store writer, with a barrier before the publish.

    The barrier is the only addition: it lets the test take SQLite's write lock in the
    window between the claim and the publish, so the lock timing is deterministic
    instead of a race against the production code's own scheduling.
    """

    def __init__(
        self,
        inner: NoteMaterializationFileWriter,
        *,
        written: asyncio.Event,
        lock_held: asyncio.Event,
    ) -> None:
        self.inner = inner
        self.written = written
        self.lock_held = lock_held

    async def write_prepared_note(
        self,
        prepared_write: RuntimePreparedNoteWrite,
    ) -> RuntimeWrittenFileState:
        written_file = await self.inner.write_prepared_note(prepared_write)
        self.written.set()
        await self.lock_held.wait()
        return written_file


class _LockBarrierVacateClearer:
    """The real move-vacate clearer, with a lock holder that spans its marker DELETE.

    The barrier is the only addition. It lets the test take SQLite's write lock as
    ``clear_move_vacate`` starts, so the marker ``DELETE`` -- the statement
    ``run_note_file_delete`` issues *after* it already deleted the guarded source object
    -- is the one that parks in the busy handler.
    """

    def __init__(
        self,
        inner: MoveVacateClearer,
        *,
        engine: AsyncEngine,
        entity_id: int,
        lock_held: asyncio.Event,
        release_lock: asyncio.Event,
        raised: list[OperationalError],
    ) -> None:
        self.inner = inner
        self.engine = engine
        self.entity_id = entity_id
        self.lock_held = lock_held
        self.release_lock = release_lock
        self.raised = raised

    async def clear_move_vacate(
        self,
        *,
        project_id: ProjectId,
        file_path: RuntimeFilePath,
        file_checksum: RuntimeFileChecksum | None,
    ) -> None:
        holder_task = asyncio.create_task(
            _hold_note_content_lock(
                self.engine,
                self.entity_id,
                held=self.lock_held,
                release=self.release_lock,
            )
        )
        try:
            await asyncio.wait_for(self.lock_held.wait(), timeout=10)
            await self.inner.clear_move_vacate(
                project_id=project_id,
                file_path=file_path,
                file_checksum=file_checksum,
            )
        except OperationalError as exc:
            self.raised.append(exc)
            raise
        finally:
            self.release_lock.set()
            await asyncio.wait_for(holder_task, timeout=10)


@pytest.mark.parametrize("delegate_delay_s", [0.0, 0.2])
@pytest.mark.asyncio
async def test_claim_waits_out_a_transient_writer_under_the_production_busy_timeout(
    engine_factory,
    test_project: Project,
    delegate_delay_s: float,
) -> None:
    """The claim is a fresh write transaction, so a transient writer only delays it.

    Contention is recorded where the claim's UPDATE starts in SQLite, while the holder is
    still holding. The delayed run injects 200 ms on the worker thread ahead of that
    execution: a signal from anywhere earlier would free the holder inside the delay and
    record ``False``, so the passing record is evidence of contention, not of timing.
    """
    engine, session_maker = engine_factory
    _require_sqlite(engine)

    file_path = "notes/claim-writer.md"
    markdown = "# Claim writer\n"
    db_checksum = "claim-db-checksum"
    entity_id = await _seed_materializing_note(
        session_maker,
        project_id=test_project.id,
        file_path=file_path,
        markdown=markdown,
        db_checksum=db_checksum,
    )
    request, _ = _materialization_inputs(
        project_id=test_project.id,
        entity_id=entity_id,
        file_path=file_path,
        db_checksum=db_checksum,
    )

    lock_held = asyncio.Event()
    release_lock = asyncio.Event()
    holder_done = threading.Event()
    holder_task = asyncio.create_task(
        _hold_note_content_lock(
            engine, entity_id, held=lock_held, release=release_lock, done=holder_done
        )
    )
    claim_task: asyncio.Task[object] | None = None
    try:
        await asyncio.wait_for(lock_held.wait(), timeout=10)
        # Installed once the holder's own UPDATE has run, so the only matching statement
        # left is the claim's.
        async with _barrier_at_sqlite_execution(
            delegate_delay_s=delegate_delay_s,
            holder_alive=_holder_alive(holder_done),
        ) as barrier:
            claim_task = asyncio.create_task(
                RepositoryNoteMaterializationPreflight(
                    session_maker=session_maker
                ).prepare_note_materialization(request)
            )
            await _await_barrier_arrival(barrier)
            assert not claim_task.done()
            release_lock.set()
            claimed = await asyncio.wait_for(claim_task, timeout=10)
            # Recorded inside SQLite as the claim's UPDATE started, with the holder still
            # holding: real contention, proven where the statement executes. Asserted after
            # the statement finished so a record made any earlier would show up here too.
            assert barrier.holder_alive_at_execution == [True]
    finally:
        release_lock.set()
        if claim_task is not None and not claim_task.done():
            claim_task.cancel()
        await asyncio.wait_for(holder_task, timeout=10)

    assert holder_done.is_set()
    assert claimed.terminal_result is None
    assert claimed.require_prepared_write().file_path == file_path
    assert claimed.require_prepared_write().markdown_content == markdown
    note_content = await _note_content_row(session_maker, entity_id)
    assert note_content.file_write_status == "writing"
    assert note_content.last_materialization_error is None


@pytest.mark.parametrize("delegate_delay_s", [0.0, 0.2])
@pytest.mark.asyncio
async def test_publish_waits_out_a_transient_writer_under_the_production_busy_timeout(
    engine_factory,
    test_project: Project,
    delegate_delay_s: float,
) -> None:
    """A writer that lets go inside the 10 s budget costs a wait, not a failure."""
    engine, session_maker = engine_factory
    _require_sqlite(engine)

    file_path = "notes/transient-writer.md"
    markdown = "# Transient writer\n"
    db_checksum = "transient-db-checksum"
    entity_id = await _seed_materializing_note(
        session_maker,
        project_id=test_project.id,
        file_path=file_path,
        markdown=markdown,
        db_checksum=db_checksum,
    )
    request, written_file = _materialization_inputs(
        project_id=test_project.id,
        entity_id=entity_id,
        file_path=file_path,
        db_checksum=db_checksum,
    )

    prepared = (
        await RepositoryNoteMaterializationPreflight(
            session_maker=session_maker
        ).prepare_note_materialization(request)
    ).require_prepared_write()
    assert (await _note_content_row(session_maker, entity_id)).file_write_status == "writing"

    lock_held = asyncio.Event()
    release_lock = asyncio.Event()
    holder_done = threading.Event()
    holder_task = asyncio.create_task(
        _hold_note_content_lock(
            engine, entity_id, held=lock_held, release=release_lock, done=holder_done
        )
    )
    publish_task: asyncio.Task[object] | None = None
    try:
        await asyncio.wait_for(lock_held.wait(), timeout=10)
        # Installed after the claim committed and the holder's own UPDATE ran, so the
        # only matching statement left is the publish's.
        async with _barrier_at_sqlite_execution(
            delegate_delay_s=delegate_delay_s,
            holder_alive=_holder_alive(holder_done),
        ) as barrier:
            publish_task = asyncio.create_task(
                RepositoryNoteMaterializationPublisher(
                    session_maker=session_maker
                ).publish_written_file_state(request, prepared, written_file)
            )
            await _await_barrier_arrival(barrier)
            assert not publish_task.done()
            release_lock.set()
            result = await asyncio.wait_for(publish_task, timeout=10)
            assert barrier.holder_alive_at_execution == [True]
    finally:
        release_lock.set()
        if publish_task is not None and not publish_task.done():
            publish_task.cancel()
        await asyncio.wait_for(holder_task, timeout=10)

    assert holder_done.is_set()
    assert result.status is RuntimeNoteMaterializationStatus.written
    # The busy handler, not a retry, carried this publish across the writer: the
    # UPDATE was held in SQLite until the lock went away and then committed.

    note_content = await _note_content_row(session_maker, entity_id)
    assert note_content.file_write_status == "synced"
    assert note_content.file_version == 1
    assert note_content.file_checksum == MATERIALIZED_CHECKSUM
    assert note_content.db_version == 1
    assert note_content.last_materialization_error is None


@pytest.mark.asyncio
async def test_claim_barrier_records_no_contention_without_a_holder(
    engine_factory,
    test_project: Project,
) -> None:
    """The barrier reports the state it finds: with no holder there is no contention.

    The claim runs unopposed and still reaches SQLite inside the barrier, so the record is
    ``False``. That keeps ``holder_alive_at_execution`` a measurement rather than a flag
    that is ``True`` by construction in the contended tests.
    """
    engine, session_maker = engine_factory
    _require_sqlite(engine)

    file_path = "notes/unopposed-claim.md"
    markdown = "# Unopposed claim\n"
    db_checksum = "unopposed-db-checksum"
    entity_id = await _seed_materializing_note(
        session_maker,
        project_id=test_project.id,
        file_path=file_path,
        markdown=markdown,
        db_checksum=db_checksum,
    )
    request, _ = _materialization_inputs(
        project_id=test_project.id,
        entity_id=entity_id,
        file_path=file_path,
        db_checksum=db_checksum,
    )

    async with _barrier_at_sqlite_execution(
        delegate_delay_s=0.2,
        holder_alive=_holder_alive(None),
    ) as barrier:
        claimed = await asyncio.wait_for(
            RepositoryNoteMaterializationPreflight(
                session_maker=session_maker
            ).prepare_note_materialization(request),
            timeout=10,
        )
        await _await_barrier_arrival(barrier)

    assert barrier.holder_alive_at_execution == [False]
    assert claimed.terminal_result is None
    assert claimed.require_prepared_write().file_path == file_path


@pytest.mark.asyncio
async def test_run_note_materialization_pays_a_second_budget_for_the_failed_status(
    engine_factory,
    test_project: Project,
    config_home: Path,
) -> None:
    """A persistent lock costs two budgets and leaves the row `writing` for recovery.

    Production uses a 10 s budget. This test drives the same components
    ``LocalNoteContentMaterializationProvider._materialize_write_now`` wires, through a
    second engine on the same file whose only difference is a 200 ms busy timeout, so
    both budgets expire inside the test instead of stalling it for twenty seconds. The
    holder never releases, so each publisher's UPDATE is a real budget expiry: the test
    counts those two attempts instead of measuring elapsed time.
    """
    engine, session_maker = engine_factory
    _require_sqlite(engine)

    file_path = "notes/lock-exhaustion.md"
    markdown = "# Lock exhaustion\n\nA lock outlived the budget.\n"
    db_checksum = "exhaustion-db-checksum"
    entity_id = await _seed_materializing_note(
        session_maker,
        project_id=test_project.id,
        file_path=file_path,
        markdown=markdown,
        db_checksum=db_checksum,
    )
    request, _ = _materialization_inputs(
        project_id=test_project.id,
        entity_id=entity_id,
        file_path=file_path,
        db_checksum=db_checksum,
    )
    file_service = FileService(config_home)
    storage = LocalNoteContentStorage(file_service)

    short_engine, short_session_maker = _short_budget_engine(engine, SHORT_BUDGET_MS)
    written = asyncio.Event()
    lock_held = asyncio.Event()
    release_lock = asyncio.Event()
    holder_task: asyncio.Task[None] | None = None
    # Both real SQLITE_BUSY attempts in order: the publish's, then the status write's.
    attempts: list[OperationalError] = []
    try:
        await _assert_busy_timeout(short_engine, SHORT_BUDGET_MS)

        run_task = asyncio.create_task(
            run_note_materialization(
                request,
                preflight=RepositoryNoteMaterializationPreflight(session_maker=short_session_maker),
                writer=_LockBarrierWriter(
                    ContentStoreNoteMaterializationFileWriter(storage),
                    written=written,
                    lock_held=lock_held,
                ),
                publisher=_RecordingPublisher(
                    RepositoryNoteMaterializationPublisher(session_maker=short_session_maker),
                    attempts,
                ),
                status_publisher=_RecordingStatusPublisher(
                    RepositoryNoteMaterializationStatusPublisher(session_maker=short_session_maker),
                    attempts,
                ),
                cleanup_enqueuer=InlineNoteFileDeleteEnqueuer(
                    storage,
                    vacate_clearer=RepositoryMoveVacateClearer(session_maker=short_session_maker),
                ),
            )
        )
        # The claim committed and the file is on disk; the holder spans the publish and
        # the status write that answers its failure, and only lets go in `finally`.
        await asyncio.wait_for(written.wait(), timeout=10)
        holder_task = asyncio.create_task(
            _hold_note_content_lock(engine, entity_id, held=lock_held, release=release_lock)
        )
        await asyncio.wait_for(lock_held.wait(), timeout=10)
        with pytest.raises(OperationalError) as escaped:
            await asyncio.wait_for(run_task, timeout=10)
    finally:
        release_lock.set()
        if holder_task is not None:
            await asyncio.wait_for(holder_task, timeout=10)
        await short_engine.dispose()

    # Two budgets, not one: each publisher's UPDATE is its own session and its own
    # expiry. Nothing retries; the second wait is the failure path's single write.
    assert len(attempts) == 2
    assert [_busy_code(attempt) for attempt in attempts] == [sqlite3.SQLITE_BUSY] * 2
    # The error that escapes to the caller is the status write's, not the publish's.
    assert attempts[1] is escaped.value

    # Both writes rolled back, so the claim survives unmaterialized while the file
    # itself is already written. Recovery re-drives it from there.
    stuck = await _note_content_row(session_maker, entity_id)
    assert stuck.file_write_status == "writing"
    assert stuck.file_version is None
    assert (config_home / file_path).read_text(encoding="utf-8") == markdown

    recovered = await recover_stuck_materializations(
        session_maker=session_maker,
        file_service=file_service,
        project_id=test_project.id,
    )

    assert recovered.attempted == 1
    assert recovered.written == 1
    converged = await _note_content_row(session_maker, entity_id)
    assert converged.file_write_status == "synced"
    assert converged.file_version == 1
    assert converged.db_version == 1


@pytest.mark.asyncio
async def test_run_note_materialization_records_failed_when_the_writer_lets_go_late(
    engine_factory,
    test_project: Project,
    config_home: Path,
) -> None:
    """A release on entry to the status write lets it land: `failed`.

    The publish has already spent its budget, so the row is only repairable through
    the same stuck-row sweep; `failed` is a recoverable state, not a dead end. The
    release is synchronized with the failure handler rather than timed: the status
    publisher frees and joins the holder before its own UPDATE, so a delayed scheduler
    cannot turn the intended `failed` into a second timeout.
    """
    engine, session_maker = engine_factory
    _require_sqlite(engine)

    file_path = "notes/late-release.md"
    markdown = "# Late release\n\nThe status write landed.\n"
    db_checksum = "late-release-db-checksum"
    entity_id = await _seed_materializing_note(
        session_maker,
        project_id=test_project.id,
        file_path=file_path,
        markdown=markdown,
        db_checksum=db_checksum,
    )
    request, _ = _materialization_inputs(
        project_id=test_project.id,
        entity_id=entity_id,
        file_path=file_path,
        db_checksum=db_checksum,
    )
    file_service = FileService(config_home)
    storage = LocalNoteContentStorage(file_service)

    short_engine, short_session_maker = _short_budget_engine(engine, SHORT_BUDGET_MS)
    written = asyncio.Event()
    lock_held = asyncio.Event()
    release_lock = asyncio.Event()
    holder_task: asyncio.Task[None] | None = None
    status_attempts: list[OperationalError] = []

    async def release_and_join_holder() -> None:
        """Free the lock on entry to the failure-status write, then wait for it."""
        release_lock.set()
        if holder_task is not None:
            await asyncio.wait_for(holder_task, timeout=10)

    try:
        await _assert_busy_timeout(short_engine, SHORT_BUDGET_MS)

        run_task = asyncio.create_task(
            run_note_materialization(
                request,
                preflight=RepositoryNoteMaterializationPreflight(session_maker=short_session_maker),
                writer=_LockBarrierWriter(
                    ContentStoreNoteMaterializationFileWriter(storage),
                    written=written,
                    lock_held=lock_held,
                ),
                publisher=RepositoryNoteMaterializationPublisher(session_maker=short_session_maker),
                status_publisher=_RecordingStatusPublisher(
                    RepositoryNoteMaterializationStatusPublisher(session_maker=short_session_maker),
                    status_attempts,
                    before_write=release_and_join_holder,
                ),
                cleanup_enqueuer=InlineNoteFileDeleteEnqueuer(
                    storage,
                    vacate_clearer=RepositoryMoveVacateClearer(session_maker=short_session_maker),
                ),
            )
        )
        await asyncio.wait_for(written.wait(), timeout=10)
        holder_task = asyncio.create_task(
            _hold_note_content_lock(engine, entity_id, held=lock_held, release=release_lock)
        )
        await asyncio.wait_for(lock_held.wait(), timeout=10)
        with pytest.raises(OperationalError) as escaped:
            await asyncio.wait_for(run_task, timeout=10)
    finally:
        release_lock.set()
        if holder_task is not None:
            await asyncio.wait_for(holder_task, timeout=10)
        await short_engine.dispose()

    assert _busy_code(escaped.value) == sqlite3.SQLITE_BUSY
    # Only the publish hit the lock; the status write found it already released.
    assert status_attempts == []

    failed = await _note_content_row(session_maker, entity_id)
    assert failed.file_write_status == "failed"
    assert failed.file_version is None
    assert (config_home / file_path).read_text(encoding="utf-8") == markdown

    recovered = await recover_stuck_materializations(
        session_maker=session_maker,
        file_service=file_service,
        project_id=test_project.id,
    )

    assert recovered.attempted == 1
    assert recovered.written == 1
    converged = await _note_content_row(session_maker, entity_id)
    assert converged.file_write_status == "synced"
    assert converged.file_version == 1


@pytest.mark.asyncio
async def test_publish_preserves_a_newer_accepted_generation_without_a_retry(
    engine_factory,
    test_project: Project,
) -> None:
    """A newer accepted write that lands before the publish keeps its CAS."""
    engine, session_maker = engine_factory
    _require_sqlite(engine)

    file_path = "notes/newer-generation.md"
    markdown = "# Original\n"
    db_checksum = "original-db-checksum"
    entity_id = await _seed_materializing_note(
        session_maker,
        project_id=test_project.id,
        file_path=file_path,
        markdown=markdown,
        db_checksum=db_checksum,
    )
    request, written_file = _materialization_inputs(
        project_id=test_project.id,
        entity_id=entity_id,
        file_path=file_path,
        db_checksum=db_checksum,
    )
    prepared = (
        await RepositoryNoteMaterializationPreflight(
            session_maker=session_maker
        ).prepare_note_materialization(request)
    ).require_prepared_write()

    async with db.scoped_session(session_maker) as session:
        entity = await session.get(Entity, entity_id)
        assert entity is not None
        original_mtime = entity.mtime
        original_size = entity.size
        # A concurrent accepted write advances the row after the claim committed.
        note_content = await session.get(NoteContent, entity_id)
        assert note_content is not None
        note_content.db_version = 2
        note_content.db_checksum = "newer-db-checksum"
        note_content.markdown_content = "# Newer accepted write\n"
        note_content.file_write_status = "pending"

    result = await asyncio.wait_for(
        RepositoryNoteMaterializationPublisher(
            session_maker=session_maker
        ).publish_written_file_state(request, prepared, written_file),
        timeout=10,
    )

    assert result.status is RuntimeNoteMaterializationStatus.stale
    assert result.written_file_orphaned is False

    note_content = await _note_content_row(session_maker, entity_id)
    async with db.scoped_session(session_maker) as session:
        entity = await session.get(Entity, entity_id)
    assert entity is not None
    # The older materialization recorded its file lineage as stale and left the
    # newer generation pending; it never claims the newer version as materialized.
    assert note_content.db_version == 2
    assert note_content.db_checksum == "newer-db-checksum"
    assert note_content.markdown_content == "# Newer accepted write\n"
    assert note_content.file_write_status == "pending"
    assert note_content.file_version == 1
    assert entity.mtime == original_mtime
    assert entity.size == original_size


@pytest.mark.asyncio
async def test_source_marker_clear_lock_keeps_the_source_delete_and_the_stale_marker(
    engine_factory,
    test_project: Project,
    config_home: Path,
) -> None:
    """A lock on the post-commit marker clear cannot resurrect the moved source object.

    ``run_note_file_delete`` deletes the checksum-guarded source object first and only
    then calls ``RepositoryMoveVacateClearer.clear_move_vacate`` in its own session, so
    the holder taken inside the clearer spans the marker ``DELETE`` alone: the source is
    already gone when that write expires. The marker left behind is bookkeeping -- it
    gates a later byte-identical object at that path -- and ``recover_move_vacates``
    retires it without touching newer bytes.
    """
    engine, session_maker = engine_factory
    _require_sqlite(engine)

    source_path = "notes/moved-from.md"
    file_path = "notes/moved-to.md"
    markdown = "# Moved\n\nThe accepted destination copy.\n"
    db_checksum = "move-db-checksum"
    entity_id = await _seed_materializing_note(
        session_maker,
        project_id=test_project.id,
        file_path=file_path,
        markdown=markdown,
        db_checksum=db_checksum,
    )

    source_bytes = b"# Moved\n\nThe source object the move left behind.\n"
    source_checksum = sha256(source_bytes).hexdigest()
    source_file = config_home / source_path
    source_file.parent.mkdir(parents=True, exist_ok=True)
    source_file.write_bytes(source_bytes)
    vacate_repository = NoteFileVacateRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        await vacate_repository.record_vacate(
            session,
            entity_id=entity_id,
            file_path=source_path,
            file_checksum=source_checksum,
        )

    request, _ = _materialization_inputs(
        project_id=test_project.id,
        entity_id=entity_id,
        file_path=file_path,
        db_checksum=db_checksum,
        cleanup_file_path=source_path,
        cleanup_file_checksum=source_checksum,
    )
    file_service = FileService(config_home)
    storage = LocalNoteContentStorage(file_service)

    short_engine, short_session_maker = _short_budget_engine(engine, SHORT_BUDGET_MS)
    lock_held = asyncio.Event()
    release_lock = asyncio.Event()
    clear_attempts: list[OperationalError] = []
    try:
        await _assert_busy_timeout(short_engine, SHORT_BUDGET_MS)
        result = await asyncio.wait_for(
            run_note_materialization(
                request,
                preflight=RepositoryNoteMaterializationPreflight(session_maker=short_session_maker),
                writer=ContentStoreNoteMaterializationFileWriter(storage),
                publisher=RepositoryNoteMaterializationPublisher(session_maker=short_session_maker),
                status_publisher=RepositoryNoteMaterializationStatusPublisher(
                    session_maker=short_session_maker
                ),
                cleanup_enqueuer=InlineNoteFileDeleteEnqueuer(
                    storage,
                    vacate_clearer=_LockBarrierVacateClearer(
                        RepositoryMoveVacateClearer(session_maker=short_session_maker),
                        engine=engine,
                        entity_id=entity_id,
                        lock_held=lock_held,
                        release_lock=release_lock,
                        raised=clear_attempts,
                    ),
                ),
            ),
            timeout=10,
        )
    finally:
        release_lock.set()
        await short_engine.dispose()

    # Exactly one budget expired and it was the marker write's: the publish had already
    # committed, so only the post-commit cleanup ever met the lock.
    assert [_busy_code(attempt) for attempt in clear_attempts] == [sqlite3.SQLITE_BUSY]
    # The cleanup failure is recorded on a successful write, not as a rolled-back publish.
    assert result.status is RuntimeNoteMaterializationStatus.written
    assert result.cleanup_enqueue_failed is True

    # The guarded storage delete ran first, so the source object is gone for good.
    assert not source_file.exists()
    assert (config_home / file_path).read_text(encoding="utf-8") == markdown
    materialized = await _note_content_row(session_maker, entity_id)
    assert materialized.file_write_status == "synced"
    assert materialized.file_version == 1
    assert materialized.file_checksum == sha256(markdown.encode("utf-8")).hexdigest()

    # Only the marker outlived its source object: stale bookkeeping, not a duplicate file.
    async with db.scoped_session(session_maker) as session:
        markers = await vacate_repository.load_vacate_markers(session, [source_path])
    assert markers[source_path].file_checksum == source_checksum

    # Different bytes at the vacated path are newer data, never the moved note's leftover.
    newer_source = "# Moved\n\nNew bytes written at the vacated path.\n"
    source_file.write_text(newer_source, encoding="utf-8")
    recovered = await recover_move_vacates(
        session_maker=session_maker,
        file_service=file_service,
        project_id=test_project.id,
    )

    assert recovered == 1
    assert source_file.read_text(encoding="utf-8") == newer_source
    assert (config_home / file_path).read_text(encoding="utf-8") == markdown
    async with db.scoped_session(session_maker) as session:
        remaining_markers = await vacate_repository.load_vacate_markers(session, [source_path])
    assert remaining_markers == {}
    converged = await _note_content_row(session_maker, entity_id)
    assert converged.file_write_status == "synced"
    assert converged.file_version == 1
