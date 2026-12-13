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
  handler.) Contention is proved by a statement barrier: the test sees the UPDATE
  reach SQLite while the holder still owns the lock, and only then releases it. No
  test asserts an elapsed-time bound; the only timings left are generous hang guards.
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

Known limitation, not covered here: a move/vacate under lock pressure.
``RepositoryNoteMaterializationPublisher.clear_vacate_path`` runs inside the publish
session, so a lock there rolls the whole publish back with it (the row stays
recoverable as above). The ``InlineNoteFileDeleteEnqueuer``/``RepositoryMoveVacateClearer``
pair runs after commit in its own session, where the lock surfaces as
``cleanup_enqueue_failed=True`` on the result and the old path waits for the next
project index instead of being deleted. No test drives a move while a writer holds
this lock; ``docs/TRANSACTION_ISOLATION.md`` records the limitation.

The exhaustion tests are the only deviation from production PRAGMAs: they override
``busy_timeout`` to 200 ms so the budget expires inside a test, and state so where
they do it. Nothing here changes production behavior.
"""

import asyncio
import sqlite3
import threading
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.index.note_content_materialization import (
    InlineNoteFileDeleteEnqueuer,
    LocalNoteContentStorage,
    recover_stuck_materializations,
)
from basic_memory.indexing.note_file_delete_runner import RepositoryMoveVacateClearer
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
from basic_memory.runtime.note_content import (
    RuntimeNoteMaterializationJobRequest,
    RuntimeNoteMaterializationResult,
    RuntimeNoteMaterializationStatus,
)
from basic_memory.runtime.note_materialization import (
    RuntimePreparedNoteWrite,
    RuntimeWrittenFileState,
)
from basic_memory.services.file_service import FileService

PREVIOUS_FILE_CHECKSUM = "previous-file-checksum"
MATERIALIZED_CHECKSUM = "materialized-checksum"
MATERIALIZED_AT = datetime(2026, 8, 5, 1, 1, tzinfo=UTC)
# The only PRAGMA these tests change: a budget short enough to expire inside a test.
SHORT_BUDGET_MS = 200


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
) -> tuple[RuntimeNoteMaterializationJobRequest, RuntimeWrittenFileState]:
    request = RuntimeNoteMaterializationJobRequest(
        project_id=project_id,
        entity_id=entity_id,
        db_version=1,
        db_checksum=db_checksum,
        source="api",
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


def _contention_barrier(engine: AsyncEngine) -> tuple[threading.Event, Callable[[], None]]:
    """Return a flag set when the contended UPDATE reaches SQLite, plus its cleanup.

    ``before_cursor_execute`` fires on the aiosqlite worker thread, so the flag is a
    ``threading.Event`` waited on through ``asyncio.to_thread``; an ``asyncio.Event``
    cannot be set from that thread. The statement is the evidence, not elapsed time: an
    UPDATE of ``note_content`` can only be issued while the holder's write lock is held,
    because SQLite blocks it inside the busy handler until the lock is released.
    """
    started = threading.Event()

    def _record_update(_conn, _cursor, statement: str, _parameters, _context, _executemany) -> None:
        normalized = " ".join(statement.upper().split())
        if normalized.startswith("UPDATE") and "NOTE_CONTENT" in normalized:
            started.set()

    event.listen(engine.sync_engine, "before_cursor_execute", _record_update)
    return started, lambda: event.remove(
        engine.sync_engine, "before_cursor_execute", _record_update
    )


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


@pytest.mark.asyncio
async def test_claim_waits_out_a_transient_writer_under_the_production_busy_timeout(
    engine_factory,
    test_project: Project,
) -> None:
    """The claim is a fresh write transaction, so a transient writer only delays it."""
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
    holder_task = asyncio.create_task(
        _hold_note_content_lock(engine, entity_id, held=lock_held, release=release_lock)
    )
    claim_task: asyncio.Task[object] | None = None
    started: threading.Event | None = None
    remove_barrier: Callable[[], None] | None = None
    try:
        await asyncio.wait_for(lock_held.wait(), timeout=10)
        # Installed once the holder's own UPDATE has run, so the only matching
        # statement left is the claim's.
        started, remove_barrier = _contention_barrier(engine)
        claim_task = asyncio.create_task(
            RepositoryNoteMaterializationPreflight(
                session_maker=session_maker
            ).prepare_note_materialization(request)
        )
        assert started is not None
        assert await asyncio.wait_for(asyncio.to_thread(started.wait), timeout=10)
        # The claim's UPDATE reached SQLite and is parked in the busy handler: real
        # contention, proven by the statement rather than by elapsed time.
        assert not claim_task.done()
        release_lock.set()
        claimed = await asyncio.wait_for(claim_task, timeout=10)
    finally:
        if remove_barrier is not None:
            remove_barrier()
        release_lock.set()
        if claim_task is not None and not claim_task.done():
            claim_task.cancel()
        await asyncio.wait_for(holder_task, timeout=10)

    assert claimed.terminal_result is None
    assert claimed.require_prepared_write().file_path == file_path
    assert claimed.require_prepared_write().markdown_content == markdown
    note_content = await _note_content_row(session_maker, entity_id)
    assert note_content.file_write_status == "writing"
    assert note_content.last_materialization_error is None


@pytest.mark.asyncio
async def test_publish_waits_out_a_transient_writer_under_the_production_busy_timeout(
    engine_factory,
    test_project: Project,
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
    holder_task = asyncio.create_task(
        _hold_note_content_lock(engine, entity_id, held=lock_held, release=release_lock)
    )
    publish_task: asyncio.Task[object] | None = None
    started: threading.Event | None = None
    remove_barrier: Callable[[], None] | None = None
    try:
        await asyncio.wait_for(lock_held.wait(), timeout=10)
        # Installed after the claim committed and the holder's own UPDATE ran, so the
        # only matching statement left is the publish's.
        started, remove_barrier = _contention_barrier(engine)
        publish_task = asyncio.create_task(
            RepositoryNoteMaterializationPublisher(
                session_maker=session_maker
            ).publish_written_file_state(request, prepared, written_file)
        )
        assert started is not None
        assert await asyncio.wait_for(asyncio.to_thread(started.wait), timeout=10)
        assert not publish_task.done()
        release_lock.set()
        result = await asyncio.wait_for(publish_task, timeout=10)
    finally:
        if remove_barrier is not None:
            remove_barrier()
        release_lock.set()
        if publish_task is not None and not publish_task.done():
            publish_task.cancel()
        await asyncio.wait_for(holder_task, timeout=10)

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
