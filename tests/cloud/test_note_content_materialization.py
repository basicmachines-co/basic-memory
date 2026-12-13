"""Tests for local note-content materialization adapters."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import basic_memory.index.note_content_materialization as note_content_materialization
from basic_memory.index.note_content_materialization import (
    InlineNoteFileDeleteEnqueuer,
    LocalNoteContentMaterializationProvider,
    LocalNoteContentStorage,
    recover_move_vacates,
    recover_stuck_materializations,
    run_recovery_materialization,
)
from basic_memory import db
from basic_memory.models import Project
from basic_memory.repository.entity_repository import EntityRepository
from basic_memory.repository.note_content_repository import (
    AcceptedNoteContentWrite,
    NoteContentRepository,
)
from basic_memory.repository.note_file_vacate_repository import NoteFileVacateRepository
from basic_memory.read_cache import (
    ReadCacheChange,
    ReadCacheInvalidator,
    ReadCacheInvalidationStatus,
)
from basic_memory.runtime.cleanup import RuntimeNoteFileDeleteJobRequest
from basic_memory.indexing.models import FileIndexOperation, FileIndexResult
from basic_memory.runtime.note_content import (
    NOTE_CONTENT_EXTERNAL_CHANGE_SYNC_ERROR,
    RuntimeAcceptedNoteChange,
    RuntimeAcceptedNoteResponse,
    RuntimeNoteContentResponsePayload,
    RuntimeNoteMaterializationJobRequest,
    RuntimeNoteMaterializationResult,
    RuntimeNoteMaterializationStatus,
    RuntimePendingNoteFileDelete,
    RuntimePendingNoteMaterialization,
    runtime_note_content_payload_as_dict,
)
from basic_memory.runtime.vector_sync import VectorSyncBatchResult
from basic_memory.services.file_service import FileService

PROJECT_EXTERNAL_ID = "00000000-0000-0000-0000-000000000007"


class RecordingFileIndexer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def index_file(self, file_path: str, *, source: str) -> FileIndexResult:
        self.calls.append((file_path, source))
        return FileIndexResult(
            indexed_bytes=0,
            file_path=file_path,
            entity_id=42,
            external_id="note-1",
            title="Test note",
            permalink="notes/test",
            checksum="indexed-checksum",
            content_checksum=None,
            operation=FileIndexOperation.updated,
        )


class RecordingReadCache:
    """Records every invalidation, scoped or whole-project, in call order."""

    def __init__(self) -> None:
        self.invalidated_project_ids: list[str] = []
        self.changes: list[ReadCacheChange] = []

    async def invalidate(
        self,
        project_id: str,
        change: ReadCacheChange,
    ) -> ReadCacheInvalidationStatus:
        self.invalidated_project_ids.append(project_id)
        self.changes.append(change)
        return ReadCacheInvalidationStatus.invalidated

    async def invalidate_project(self, project_id: str) -> ReadCacheInvalidationStatus:
        return await self.invalidate(project_id, ReadCacheChange.whole_project())


def accepted_materialization_change() -> RuntimeAcceptedNoteChange[
    RuntimeNoteContentResponsePayload
]:
    return RuntimeAcceptedNoteChange(
        status_code=202,
        payload=RuntimeAcceptedNoteResponse(
            external_id="note-1",
            entity_id=42,
            title="Test note",
            note_type="note",
            content_type="text/markdown",
            permalink="notes/test",
            file_path="notes/test.md",
            markdown_content="# Test\n",
            entity_metadata={"topic": "runtime"},
            created_at=datetime(2026, 6, 22, 12, 0, tzinfo=UTC),
            updated_at=datetime(2026, 6, 22, 12, 0, tzinfo=UTC),
            created_by="creator",
            last_updated_by="editor",
            db_version=4,
            db_checksum="db-checksum",
            file_version=None,
            file_checksum=None,
            file_write_status="pending",
            last_source="api",
            file_updated_at=None,
            last_materialization_error=None,
        ),
        materialization=RuntimePendingNoteMaterialization(
            project_id=7,
            entity_id=42,
            db_version=4,
            db_checksum="db-checksum",
            source="api",
        ),
    )


def local_materialization_provider(
    indexer: RecordingFileIndexer,
    *,
    test_mode: bool = True,
    read_cache: ReadCacheInvalidator | None = None,
) -> LocalNoteContentMaterializationProvider:
    # test_mode=True keeps materialization inline so these tests can assert the
    # result synchronously; production defers it to a background task.
    return LocalNoteContentMaterializationProvider(
        session_maker=cast(async_sessionmaker[AsyncSession], object()),
        file_service=cast(FileService, object()),
        project_external_id=PROJECT_EXTERNAL_ID,
        read_cache=read_cache,
        file_indexer=indexer,
        test_mode=test_mode,
    )


@pytest.mark.asyncio
async def test_local_note_content_storage_writes_accepted_markdown_bytes(tmp_path) -> None:
    """Accepted-note materialization stores the same bytes the DB snapshot checksums."""
    storage = LocalNoteContentStorage(FileService(tmp_path))
    content = "# Accepted\n\nUses LF bytes.\n"

    checksum = await storage.write_file("notes/accepted.md", content)

    assert (tmp_path / "notes" / "accepted.md").read_bytes() == content.encode("utf-8")
    assert checksum == sha256(content.encode("utf-8")).hexdigest()


@pytest.mark.asyncio
async def test_inline_delete_skips_old_path_aliasing_live_file(tmp_path) -> None:
    """A case-only rename must not delete the note's only file (P0 regression).

    On a case-insensitive filesystem the old and new paths are the same inode, so
    the checksum guard passes against the just-written new file and the cleanup
    would delete the note's only copy. A hard link reproduces that same-inode
    aliasing portably (case variants collide on the very filesystems where the
    hazard occurs, so distinct hard-linked names stand in for them).
    """
    content = b"# Note\n"
    (tmp_path / "notes").mkdir()
    live = tmp_path / "notes" / "foo.md"
    live.write_bytes(content)
    old_alias = tmp_path / "notes" / "alias.md"
    os.link(live, old_alias)  # same inode, as a case-only rename produces on APFS/NTFS
    checksum = sha256(content).hexdigest()
    cleared: list[tuple[int, str, str | None]] = []

    class RecordingVacateClearer:
        async def clear_move_vacate(
            self,
            *,
            project_id: int,
            file_path: str,
            file_checksum: str | None,
        ) -> None:
            cleared.append((project_id, file_path, file_checksum))

    enqueuer = InlineNoteFileDeleteEnqueuer(
        LocalNoteContentStorage(FileService(tmp_path)),
        vacate_clearer=RecordingVacateClearer(),
    )
    await enqueuer.enqueue_note_file_delete(
        RuntimeNoteFileDeleteJobRequest(
            project_id=1,
            entity_id=7,
            file_path="notes/alias.md",
            file_checksum=checksum,
            live_file_path="notes/foo.md",
        )
    )

    assert live.exists(), "case-only rename deleted the note's only file"
    assert cleared == [(1, "notes/alias.md", checksum)]


@pytest.mark.asyncio
async def test_inline_delete_removes_genuine_old_file(tmp_path) -> None:
    """A real rename to a distinct path still cleans up the stale old file."""
    content = b"# Note\n"
    (tmp_path / "notes").mkdir()
    old = tmp_path / "notes" / "old.md"
    old.write_bytes(content)
    (tmp_path / "notes" / "new.md").write_bytes(content)
    checksum = sha256(content).hexdigest()

    enqueuer = InlineNoteFileDeleteEnqueuer(LocalNoteContentStorage(FileService(tmp_path)))
    await enqueuer.enqueue_note_file_delete(
        RuntimeNoteFileDeleteJobRequest(
            project_id=1,
            entity_id=7,
            file_path="notes/old.md",
            file_checksum=checksum,
            live_file_path="notes/new.md",
        )
    )

    assert not old.exists(), "genuine old file was not cleaned up after move"


class RecordingRelationCleanupRefresher:
    def __init__(self) -> None:
        self.refreshed: list[list[int]] = []

    async def refresh_moved_entities(self, entity_ids: Sequence[int]) -> None:
        self.refreshed.append(list(entity_ids))


class FailingRelationCleanupRefresher:
    async def refresh_moved_entities(self, entity_ids: Sequence[int]) -> None:
        raise RuntimeError("search refresh unavailable")


def accepted_delete_change(
    relation_cleanup_entity_ids: frozenset[int] = frozenset(),
) -> RuntimeAcceptedNoteChange[RuntimeNoteContentResponsePayload]:
    # file_checksum=None makes the guarded file cleanup a planning no-op, so these
    # tests exercise only the post-delete relation search refresh.
    return RuntimeAcceptedNoteChange(
        status_code=200,
        payload={"deleted": True},
        file_delete=RuntimePendingNoteFileDelete(
            project_id=7,
            entity_id=42,
            file_path="notes/test.md",
        ),
        relation_cleanup_entity_ids=relation_cleanup_entity_ids,
    )


def delete_materialization_provider(
    relation_cleanup_refresher: RecordingRelationCleanupRefresher
    | FailingRelationCleanupRefresher
    | None,
) -> LocalNoteContentMaterializationProvider:
    return LocalNoteContentMaterializationProvider(
        session_maker=cast(async_sessionmaker[AsyncSession], object()),
        file_service=cast(FileService, object()),
        project_external_id=PROJECT_EXTERNAL_ID,
        read_cache=None,
        relation_cleanup_refresher=relation_cleanup_refresher,
        # test_mode keeps the cleanup inline so these unit tests can assert
        # synchronously; production defers it to the worker pool (see the
        # deferral test below).
        test_mode=True,
    )


@pytest.mark.asyncio
async def test_materialize_delete_refreshes_surviving_relation_sources() -> None:
    """Sources that linked to the deleted note get their search rows re-indexed (#1351)."""
    refresher = RecordingRelationCleanupRefresher()
    provider = delete_materialization_provider(refresher)

    accepted = accepted_delete_change(relation_cleanup_entity_ids=frozenset({9, 3}))
    result = await provider.materialize_delete_change(accepted)

    assert result is accepted
    assert refresher.refreshed == [[3, 9]]


@pytest.mark.asyncio
async def test_materialize_delete_skips_refresh_without_surviving_sources() -> None:
    refresher = RecordingRelationCleanupRefresher()
    provider = delete_materialization_provider(refresher)

    await provider.materialize_delete_change(accepted_delete_change())

    assert refresher.refreshed == []


@pytest.mark.asyncio
async def test_materialize_delete_without_refresher_leaves_cleanup_to_runtime() -> None:
    """A provider wired without the refresher (cloud) must not crash on cleanup ids."""
    provider = delete_materialization_provider(None)

    accepted = accepted_delete_change(relation_cleanup_entity_ids=frozenset({3}))
    result = await provider.materialize_delete_change(accepted)

    assert result is accepted


@pytest.mark.asyncio
async def test_materialize_delete_refresh_failure_is_non_fatal() -> None:
    """The delete already committed; a failed derived-state refresh must not fail it."""
    provider = delete_materialization_provider(FailingRelationCleanupRefresher())

    accepted = accepted_delete_change(relation_cleanup_entity_ids=frozenset({3}))
    result = await provider.materialize_delete_change(accepted)

    assert result is accepted


@pytest.mark.asyncio
async def test_materialize_delete_defers_refresh_off_the_response_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In production the linker reindex is submitted to the pool, not awaited (#1368 review)."""
    import basic_memory.index.note_content_materialization as materialization_module

    submitted: list[tuple[object, int, tuple[int, int]]] = []

    class _RecordingPool:
        def submit(self, work, *, workers, key) -> None:
            submitted.append((work, workers, key))
            work.close()  # we assert submission, not execution

    monkeypatch.setattr(materialization_module, "_materialization_pool", _RecordingPool())

    refresher = RecordingRelationCleanupRefresher()
    provider = LocalNoteContentMaterializationProvider(
        session_maker=cast(async_sessionmaker[AsyncSession], object()),
        file_service=cast(FileService, object()),
        project_external_id=PROJECT_EXTERNAL_ID,
        read_cache=None,
        relation_cleanup_refresher=refresher,
        test_mode=False,
    )

    accepted = accepted_delete_change(relation_cleanup_entity_ids=frozenset({9, 3}))
    result = await provider.materialize_delete_change(accepted)

    assert result is accepted
    # The refresh was handed to the pool, keyed on the deleted note, and NOT run inline.
    assert len(submitted) == 1
    assert submitted[0][2] == (7, 42)
    assert refresher.refreshed == []


@pytest.mark.asyncio
async def test_local_materialization_returns_conflict_without_indexing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runtime file conflicts are returned to callers before local search indexing."""
    requests: list[RuntimeNoteMaterializationJobRequest] = []

    async def fake_run_note_materialization(
        request: RuntimeNoteMaterializationJobRequest,
        **_: Any,
    ) -> RuntimeNoteMaterializationResult:
        requests.append(request)
        return RuntimeNoteMaterializationResult(
            entity_id=42,
            status=RuntimeNoteMaterializationStatus.conflict,
            reason="Refusing to overwrite notes/test.md",
            file_path="notes/test.md",
            file_checksum="external-checksum",
        )

    monkeypatch.setattr(
        note_content_materialization,
        "run_note_materialization",
        fake_run_note_materialization,
    )
    indexer = RecordingFileIndexer()

    result = await local_materialization_provider(indexer).materialize_write_change(
        accepted_materialization_change()
    )

    assert requests == [
        RuntimeNoteMaterializationJobRequest(
            project_id=7,
            entity_id=42,
            db_version=4,
            db_checksum="db-checksum",
            source="api",
        )
    ]
    assert indexer.calls == []
    response_payload = runtime_note_content_payload_as_dict(result.payload)
    assert response_payload["file_write_status"] == "external_change_detected"
    assert response_payload["last_materialization_error"] == "Refusing to overwrite notes/test.md"
    assert response_payload["file_checksum"] == "external-checksum"
    assert response_payload["sync_error"] == NOTE_CONTENT_EXTERNAL_CHANGE_SYNC_ERROR


@pytest.mark.asyncio
async def test_local_materialization_defers_write_off_the_accept_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Production (test_mode=False) returns the accepted DB state at once, writes async.

    Cloud parity: the accept persists note_content and returns 202; the markdown
    file (source of truth) and its index are written off the request path.
    """
    requests: list[RuntimeNoteMaterializationJobRequest] = []

    async def fake_run_note_materialization(
        request: RuntimeNoteMaterializationJobRequest,
        **_: Any,
    ) -> RuntimeNoteMaterializationResult:
        requests.append(request)
        return RuntimeNoteMaterializationResult(
            entity_id=42,
            status=RuntimeNoteMaterializationStatus.conflict,
            reason="deferred",
            file_path="notes/test.md",
            file_checksum="c",
        )

    monkeypatch.setattr(
        note_content_materialization,
        "run_note_materialization",
        fake_run_note_materialization,
    )
    # Isolate the module-global pool so its workers don't outlive this test loop.
    pool = note_content_materialization._MaterializationWorkerPool()
    monkeypatch.setattr(note_content_materialization, "_materialization_pool", pool)
    indexer = RecordingFileIndexer()
    read_cache = RecordingReadCache()
    accepted = accepted_materialization_change()

    result = await local_materialization_provider(
        indexer,
        test_mode=False,
        read_cache=read_cache,
    ).materialize_write_change(accepted)

    # Returned immediately with the accepted DB state — no inline write yet.
    assert result is accepted
    assert requests == []
    assert read_cache.invalidated_project_ids == []

    # The write happens off the accept path via the bounded pool; drain to confirm.
    await pool.join()
    assert len(requests) == 1
    # Only the status publication retired reads: no index pass ran, so the
    # outer scope recorded nothing. Without a project change record the status
    # change cannot name the note, so it retires the whole project.
    assert read_cache.invalidated_project_ids == [PROJECT_EXTERNAL_ID]
    assert read_cache.changes == [ReadCacheChange.whole_project()]
    await pool.aclose()


@pytest.mark.asyncio
async def test_drain_pending_materializations_waits_for_queued_work(monkeypatch) -> None:
    """One-shot clients must drain queued file writes before the loop closes, or the
    source-of-truth markdown file is lost even though the API reported it accepted."""
    pool = note_content_materialization._MaterializationWorkerPool()
    monkeypatch.setattr(note_content_materialization, "_materialization_pool", pool)
    ran = asyncio.Event()

    async def work() -> None:
        ran.set()

    pool.submit(work(), workers=1, key=(1, 1))
    await note_content_materialization.drain_pending_materializations()

    assert ran.is_set()
    await pool.aclose()


@pytest.mark.asyncio
async def test_local_materialization_schedules_relation_resolution_after_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After the deferred index inserts the new note's rows, the materializer must
    back-resolve inbound forward references (#1002 review) — the eager router pass
    can run before the index lands."""
    accepted = accepted_materialization_change()

    async def fake_run_note_materialization(
        request: RuntimeNoteMaterializationJobRequest,
        **_: Any,
    ) -> RuntimeNoteMaterializationResult:
        return RuntimeNoteMaterializationResult(
            entity_id=42,
            status=RuntimeNoteMaterializationStatus.written,
            reason="written",
        )

    async def fake_load_indexed(**_: Any):
        return accepted.payload

    monkeypatch.setattr(
        note_content_materialization,
        "run_note_materialization",
        fake_run_note_materialization,
    )
    monkeypatch.setattr(
        note_content_materialization,
        "load_indexed_note_content_response_payload",
        fake_load_indexed,
    )

    scheduled: list[int] = []

    class RecordingScheduler:
        def schedule_relation_resolution(self, *, project_id: int) -> None:
            scheduled.append(project_id)

    read_cache = RecordingReadCache()
    provider = LocalNoteContentMaterializationProvider(
        session_maker=cast(async_sessionmaker[AsyncSession], object()),
        file_service=cast(FileService, object()),
        project_external_id=PROJECT_EXTERNAL_ID,
        read_cache=read_cache,
        file_indexer=RecordingFileIndexer(),
        test_mode=True,
        relation_resolution_scheduler=RecordingScheduler(),
    )

    await provider.materialize_write_change(accepted)

    assert accepted.materialization is not None
    assert scheduled == [accepted.materialization.project_id]
    assert read_cache.invalidated_project_ids == [
        PROJECT_EXTERNAL_ID,
        PROJECT_EXTERNAL_ID,
    ]


class RecordingVectorSync:
    """Records each embed together with the indexer calls that preceded it."""

    def __init__(self, indexer: RecordingFileIndexer, *, error: Exception | None = None) -> None:
        self.indexer = indexer
        self.error = error
        self.calls: list[tuple[int, int]] = []

    async def sync_entity_vectors(self, entity_id: int) -> VectorSyncBatchResult:
        self.calls.append((entity_id, len(self.indexer.calls)))
        if self.error is not None:
            raise self.error
        return VectorSyncBatchResult(entities_total=1, entities_synced=1, entities_failed=0)


def written_materialization(monkeypatch: pytest.MonkeyPatch, indexed_payload) -> None:
    """Make materialization report a written file and an indexed payload."""

    async def fake_run_note_materialization(
        request: RuntimeNoteMaterializationJobRequest,
        **_: Any,
    ) -> RuntimeNoteMaterializationResult:
        return RuntimeNoteMaterializationResult(
            entity_id=42,
            status=RuntimeNoteMaterializationStatus.written,
            reason="written",
        )

    async def fake_load_indexed(**_: Any):
        return indexed_payload

    monkeypatch.setattr(
        note_content_materialization,
        "run_note_materialization",
        fake_run_note_materialization,
    )
    monkeypatch.setattr(
        note_content_materialization,
        "load_indexed_note_content_response_payload",
        fake_load_indexed,
    )


@pytest.mark.asyncio
async def test_local_materialization_embeds_once_after_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The note embeds from the rows its materialized file produced (#1732)."""
    accepted = accepted_materialization_change()
    indexed_payload = replace(cast(RuntimeAcceptedNoteResponse, accepted.payload), title="Indexed")
    written_materialization(monkeypatch, indexed_payload)
    indexer = RecordingFileIndexer()
    vector_sync = RecordingVectorSync(indexer)
    provider = replace(local_materialization_provider(indexer), entity_vector_sync=vector_sync)

    result = await provider.materialize_write_change(accepted)

    # One embed, for the accepted entity, after its single index call.
    assert vector_sync.calls == [(42, 1)]
    assert result.payload == indexed_payload


@pytest.mark.asyncio
async def test_production_materialization_hands_embed_to_vector_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow embed must not hold the materialization worker (#1732 review).

    The file write finishes and returns while the embed waits in the vector pool;
    the shutdown drain still waits for that embed.
    """
    accepted = accepted_materialization_change()
    written_materialization(monkeypatch, accepted.payload)
    vector_pool = note_content_materialization._MaterializationWorkerPool()
    monkeypatch.setattr(note_content_materialization, "_vector_sync_pool", vector_pool)
    indexer = RecordingFileIndexer()
    release_embed = asyncio.Event()
    embedded: list[int] = []

    class SlowVectorSync:
        async def sync_entity_vectors(self, entity_id: int) -> VectorSyncBatchResult:
            await release_embed.wait()
            embedded.append(entity_id)
            return VectorSyncBatchResult(entities_total=1, entities_synced=1, entities_failed=0)

    read_cache = RecordingReadCache()
    provider = replace(
        local_materialization_provider(indexer, test_mode=False, read_cache=read_cache),
        entity_vector_sync=SlowVectorSync(),
    )

    await provider._materialize_write_now(accepted)
    assert indexer.calls == [("notes/test.md", "note-content-materialization")]
    assert embedded == []

    release_embed.set()
    await note_content_materialization.drain_pending_materializations()
    assert embedded == [42]
    # Two invalidations close the materialization; the embed adds its own.
    assert read_cache.invalidated_project_ids == [PROJECT_EXTERNAL_ID] * 3
    await vector_pool.aclose()


@pytest.mark.asyncio
async def test_local_materialization_keeps_indexed_result_when_embed_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed embed is logged; the written and indexed note is still reported."""
    accepted = accepted_materialization_change()
    indexed_payload = replace(cast(RuntimeAcceptedNoteResponse, accepted.payload), title="Indexed")
    written_materialization(monkeypatch, indexed_payload)
    indexer = RecordingFileIndexer()
    vector_sync = RecordingVectorSync(indexer, error=RuntimeError("provider down"))
    provider = replace(local_materialization_provider(indexer), entity_vector_sync=vector_sync)

    result = await provider.materialize_write_change(accepted)

    assert vector_sync.calls == [(42, 1)]
    assert result.payload == indexed_payload


@pytest.mark.asyncio
async def test_materialization_pool_bounds_concurrency_and_drains() -> None:
    """Failsafe: the pool runs at most `workers` materializations at once.

    This bound is the whole point — unbounded create_task let every deferred
    write run concurrently and collapsed the tail under load.
    """
    pool = note_content_materialization._MaterializationWorkerPool()
    in_flight = 0
    peak = 0
    done = 0

    async def work() -> None:
        nonlocal in_flight, peak, done
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        done += 1

    # Distinct note keys so the jobs spread across the pool instead of
    # serializing on one worker.
    for entity_id in range(20):
        pool.submit(work(), workers=3, key=(1, entity_id))
    await pool.join()

    assert done == 20  # every submitted materialization ran
    assert peak <= 3  # never more than `workers` in flight at once
    await pool.aclose()


@pytest.mark.asyncio
async def test_materialization_pool_serializes_same_note_jobs_in_submission_order() -> None:
    """Two queued writes for one note run on the same worker FIFO, in order.

    Concurrent preflights for one note race the writer guard: the older job's
    file write changes the on-disk checksum, so the newer job reads unexpected
    content and publishes a false external_change_detected on the LATEST
    accepted row — the note is never materialized and is falsely flagged as
    conflicted.
    """
    pool = note_content_materialization._MaterializationWorkerPool()
    events: list[str] = []
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    async def first_write() -> None:
        events.append("first:start")
        first_started.set()
        await release_first.wait()
        events.append("first:end")

    async def second_write() -> None:
        events.append("second:start")
        events.append("second:end")

    note_key = (7, 42)
    pool.submit(first_write(), workers=4, key=note_key)
    pool.submit(second_write(), workers=4, key=note_key)

    await first_started.wait()
    # Give the three idle workers every chance to (wrongly) start the second
    # job while the first is still in flight.
    for _ in range(10):
        await asyncio.sleep(0)
    assert events == ["first:start"], "second write for the same note started concurrently"

    release_first.set()
    await pool.join()
    assert events == ["first:start", "first:end", "second:start", "second:end"]
    await pool.aclose()


@pytest.mark.asyncio
async def test_materialization_pool_runs_different_notes_concurrently() -> None:
    """A blocked note must not stall materializations for unrelated notes."""
    pool = note_content_materialization._MaterializationWorkerPool()
    blocked_started = asyncio.Event()
    release_blocked = asyncio.Event()
    other_done = asyncio.Event()

    async def blocked_write() -> None:
        blocked_started.set()
        await release_blocked.wait()

    async def other_write() -> None:
        other_done.set()

    blocked_key = (1, 1)
    pool.submit(blocked_write(), workers=4, key=blocked_key)
    # Pick a note the pool's own routing sends to a different worker, so the
    # test cannot drift from the production hash routing.
    other_key = next(
        (1, entity_id)
        for entity_id in range(2, 100)
        if pool._worker_index((1, entity_id)) != pool._worker_index(blocked_key)
    )
    pool.submit(other_write(), workers=4, key=other_key)

    await blocked_started.wait()
    # The unrelated note completes while the first note's worker is blocked.
    await asyncio.wait_for(other_done.wait(), timeout=1)

    release_blocked.set()
    await pool.join()
    await pool.aclose()


# --- Startup recovery of stuck materializations ---


async def _seed_stuck_note_content(
    session_maker,
    *,
    project_id: int,
    entity_id: int,
    markdown_content: str,
    db_version: int,
    db_checksum: str,
    file_write_status: str,
) -> None:
    """Insert an accepted note_content row left mid-materialization by a crash."""
    repository = NoteContentRepository(project_id=project_id)
    async with db.scoped_session(session_maker) as session:
        await repository.accept_write(
            session,
            AcceptedNoteContentWrite(
                entity_id=entity_id,
                markdown_content=markdown_content,
                db_version=db_version,
                db_checksum=db_checksum,
                last_source="api",
                updated_at=datetime.now(UTC),
            ),
        )
        # accept_write always lands "pending"; a crash after the preflight would
        # have advanced it to "writing", so set the state we want to recover from.
        row = await repository.select_by_id(session, entity_id)
        assert row is not None
        row.file_write_status = file_write_status
        await session.flush()


@pytest.mark.asyncio
async def test_recover_stuck_materializations_writes_file_and_marks_synced(
    session_maker,
    test_project: Project,
    sample_entity,
    file_service: FileService,
) -> None:
    """A note stuck in 'writing' is re-materialized to disk and reaches 'synced'."""
    await _seed_stuck_note_content(
        session_maker,
        project_id=test_project.id,
        entity_id=sample_entity.id,
        markdown_content="# Recovered\n\nThe crash left this unwritten.\n",
        db_version=1,
        db_checksum="db-checksum-1",
        file_write_status="writing",
    )

    recovered = await recover_stuck_materializations(
        session_maker=session_maker,
        file_service=file_service,
        project_id=test_project.id,
    )

    assert recovered.attempted == 1
    assert recovered.written == 1
    written = file_service.base_path / sample_entity.file_path
    assert written.read_text(encoding="utf-8") == "# Recovered\n\nThe crash left this unwritten.\n"

    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        row = await repository.get_by_entity_id(session, sample_entity.id)
    assert row is not None
    assert row.file_write_status == "synced"
    assert row.file_checksum is not None
    assert row.file_version == 1


@pytest.mark.asyncio
async def test_materializing_an_accepted_edit_forgets_the_sync_original(
    session_maker,
    test_project: Project,
    sample_entity,
    file_service: FileService,
) -> None:
    """Once accepted content is on disk, a sync client's original is stale.

    Recognizing it afterwards would let a one-way sync silently revert the edit on
    storage while the index kept it (basic-memory-cloud#2350).
    """
    entity_repository = EntityRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        assert await entity_repository.update_fields(
            session, sample_entity.id, {"sync_checksum": "synced-original"}
        )
    await _seed_stuck_note_content(
        session_maker,
        project_id=test_project.id,
        entity_id=sample_entity.id,
        markdown_content="# Edited\n\nAccepted through MCP.\n",
        db_version=1,
        db_checksum="db-checksum-1",
        file_write_status="writing",
    )

    recovered = await recover_stuck_materializations(
        session_maker=session_maker,
        file_service=file_service,
        project_id=test_project.id,
    )

    assert recovered.written == 1
    async with db.scoped_session(session_maker) as session:
        entity = await entity_repository.select_by_id(session, sample_entity.id)
    assert entity is not None
    assert entity.sync_checksum is None


@pytest.mark.asyncio
async def test_recover_stuck_materializations_settles_the_accepted_journal_row(
    session_maker,
    test_project: Project,
    sample_entity,
    file_service: FileService,
) -> None:
    """Recovery carries no journal position, but must still settle the note's row (#1625)."""
    from sqlalchemy import select

    from basic_memory.models import AcceptedProjectNoteChange

    await _seed_stuck_note_content(
        session_maker,
        project_id=test_project.id,
        entity_id=sample_entity.id,
        markdown_content="# Recovered\n",
        db_version=2,
        db_checksum="db-checksum-2",
        file_write_status="writing",
    )
    async with db.scoped_session(session_maker) as session:
        for position, version in ((1, 1), (2, 2), (3, 3)):
            session.add(
                AcceptedProjectNoteChange(
                    project_id=test_project.id,
                    project_external_id=test_project.external_id,
                    partition_position=position,
                    entity_id=sample_entity.id,
                    note_external_id=sample_entity.external_id,
                    permalink=sample_entity.permalink,
                    title=sample_entity.title,
                    operation="updated",
                    file_path=sample_entity.file_path,
                    accepted_at=datetime.now(UTC),
                    source="api",
                    db_version=version,
                )
            )

    await recover_stuck_materializations(
        session_maker=session_maker,
        file_service=file_service,
        project_id=test_project.id,
    )

    async with db.scoped_session(session_maker) as session:
        rows = (
            await session.execute(
                select(AcceptedProjectNoteChange).order_by(
                    AcceptedProjectNoteChange.partition_position
                )
            )
        ).scalars()
        settled = {row.db_version: row.materialized_at is not None for row in rows}
    # Versions up to the recovered one settle; a newer accepted version still waits.
    assert settled == {1: True, 2: True, 3: False}


@pytest.mark.asyncio
async def test_move_vacate_recovery_waits_for_destination_then_cleans_source(
    session_maker,
    test_project: Project,
    sample_entity,
    file_service: FileService,
) -> None:
    """A crash-lost move cleanup waits for destination recovery, then converges."""
    markdown_content = "# Moved across restart\n"
    source_relative = "old/moved-across-restart.md"
    source = file_service.base_path / source_relative
    source.parent.mkdir(parents=True)
    source.write_bytes(markdown_content.encode())
    source_checksum = sha256(source.read_bytes()).hexdigest()
    await _seed_stuck_note_content(
        session_maker,
        project_id=test_project.id,
        entity_id=sample_entity.id,
        markdown_content=markdown_content,
        db_version=1,
        db_checksum=sha256(markdown_content.encode()).hexdigest(),
        file_write_status="writing",
    )
    vacate_repository = NoteFileVacateRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        await vacate_repository.record_vacate(
            session,
            entity_id=sample_entity.id,
            file_path=source_relative,
            file_checksum=source_checksum,
        )

    # The old source is still the only materialized copy, so cleanup must wait.
    assert (
        await recover_move_vacates(
            session_maker=session_maker,
            file_service=file_service,
            project_id=test_project.id,
        )
        == 0
    )
    assert source.exists()

    recovered = await recover_stuck_materializations(
        session_maker=session_maker,
        file_service=file_service,
        project_id=test_project.id,
    )
    assert recovered.attempted == 1
    assert recovered.written == 1
    assert (
        await recover_move_vacates(
            session_maker=session_maker,
            file_service=file_service,
            project_id=test_project.id,
        )
        == 1
    )

    assert not source.exists()
    assert (file_service.base_path / sample_entity.file_path).read_text() == markdown_content
    async with db.scoped_session(session_maker) as session:
        assert await vacate_repository.load_vacate_markers(session, [source_relative]) == {}


@pytest.mark.asyncio
async def test_recover_stuck_materializations_re_drives_failed_row(
    session_maker,
    test_project: Project,
    sample_entity,
    file_service: FileService,
) -> None:
    """A row a transient write error left 'failed' is recovered on the next sweep.

    A failed publish (ENOSPC, permissions) is terminal without recovery: nothing
    else retries it, the accepted file never lands on disk, and the next scan's
    delete reconciliation destroys the entity — data loss of an acknowledged write.
    """
    await _seed_stuck_note_content(
        session_maker,
        project_id=test_project.id,
        entity_id=sample_entity.id,
        markdown_content="# Recovered after transient failure\n",
        db_version=1,
        db_checksum="db-checksum-1",
        file_write_status="failed",
    )

    recovered = await recover_stuck_materializations(
        session_maker=session_maker,
        file_service=file_service,
        project_id=test_project.id,
    )

    assert recovered.attempted == 1
    assert recovered.written == 1
    written = file_service.base_path / sample_entity.file_path
    assert written.read_text(encoding="utf-8") == "# Recovered after transient failure\n"

    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        row = await repository.get_by_entity_id(session, sample_entity.id)
    assert row is not None
    assert row.file_write_status == "synced"


requires_unprivileged_user = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="root can write a directory whatever its mode",
)


@requires_unprivileged_user
@pytest.mark.asyncio
async def test_recover_stuck_materializations_retries_failed_row_after_permissions_return(
    session_maker,
    test_project: Project,
    sample_entity,
    file_service: FileService,
) -> None:
    """A failed row a read-only directory caused stays readable and is re-driven later.

    The pre-accept probe refuses the clear case, but an advisory miss still fails
    after the accept (root, ACLs, network filesystems). That row must keep its
    accepted bytes, be republished as 'failed' rather than 'writing', and land on
    disk once the directory accepts writes.
    """
    markdown_content = "# Accepted but unwritable\n\nStill readable.\n"
    await _seed_stuck_note_content(
        session_maker,
        project_id=test_project.id,
        entity_id=sample_entity.id,
        markdown_content=markdown_content,
        db_version=1,
        db_checksum="db-checksum-1",
        file_write_status="failed",
    )
    repository = NoteContentRepository(project_id=test_project.id)
    written = file_service.base_path / sample_entity.file_path
    directory = written.parent
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o555)
    try:
        blocked = await recover_stuck_materializations(
            session_maker=session_maker,
            file_service=file_service,
            project_id=test_project.id,
        )
        assert blocked.attempted == 1
        assert not written.exists()
        async with db.scoped_session(session_maker) as session:
            row = await repository.get_by_entity_id(session, sample_entity.id)
        assert row is not None
        # Re-published as failed, never left mid-write, and still readable.
        assert row.file_write_status == "failed"
        assert row.markdown_content == markdown_content
    finally:
        directory.chmod(0o755)

    recovered = await recover_stuck_materializations(
        session_maker=session_maker,
        file_service=file_service,
        project_id=test_project.id,
    )
    assert recovered.written == 1
    assert written.read_text(encoding="utf-8") == markdown_content
    async with db.scoped_session(session_maker) as session:
        row = await repository.get_by_entity_id(session, sample_entity.id)
    assert row is not None
    assert row.file_write_status == "synced"


@pytest.mark.asyncio
async def test_recover_stuck_materializations_returns_zero_when_none_stuck(
    session_maker,
    test_project: Project,
    sample_entity,
    file_service: FileService,
) -> None:
    """A project with no writing/pending rows performs no recovery work."""
    await _seed_stuck_note_content(
        session_maker,
        project_id=test_project.id,
        entity_id=sample_entity.id,
        markdown_content="# Already materialized\n",
        db_version=1,
        db_checksum="db-checksum-1",
        file_write_status="synced",
    )

    recovered = await recover_stuck_materializations(
        session_maker=session_maker,
        file_service=file_service,
        project_id=test_project.id,
    )

    assert recovered.attempted == 0
    assert recovered.written == 0


@pytest.mark.asyncio
async def test_recover_stuck_materializations_is_non_fatal_per_row(
    session_maker,
    test_project: Project,
    sample_entity,
    file_service: FileService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row that raises during recovery is logged and skipped, not propagated."""
    await _seed_stuck_note_content(
        session_maker,
        project_id=test_project.id,
        entity_id=sample_entity.id,
        markdown_content="# Poisoned\n",
        db_version=1,
        db_checksum="db-checksum-1",
        file_write_status="writing",
    )

    async def boom(*_: Any, **__: Any) -> None:
        raise RuntimeError("storage unavailable")

    monkeypatch.setattr(note_content_materialization, "run_recovery_materialization", boom)

    recovered = await recover_stuck_materializations(
        session_maker=session_maker,
        file_service=file_service,
        project_id=test_project.id,
    )

    assert recovered.attempted == 1
    assert recovered.written == 0


@pytest.mark.asyncio
async def test_recover_stuck_materializations_does_not_overwrite_unexpected_file(
    session_maker,
    test_project: Project,
    sample_entity,
    file_service: FileService,
) -> None:
    """The write guard refuses to clobber a file it did not expect (not reverted)."""
    await _seed_stuck_note_content(
        session_maker,
        project_id=test_project.id,
        entity_id=sample_entity.id,
        markdown_content="# DB content\n",
        db_version=1,
        db_checksum="db-checksum-1",
        file_write_status="writing",
    )
    # A never-materialized row expects no file on disk (file_checksum is None);
    # an unexpected external file at the path trips the conflict guard.
    target = file_service.base_path / sample_entity.file_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("# External edit\n", encoding="utf-8")

    recovered = await recover_stuck_materializations(
        session_maker=session_maker,
        file_service=file_service,
        project_id=test_project.id,
    )

    assert recovered.attempted == 1
    assert recovered.written == 0
    assert target.read_text(encoding="utf-8") == "# External edit\n"

    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        row = await repository.get_by_entity_id(session, sample_entity.id)
    assert row is not None
    assert row.file_write_status == "external_change_detected"


@pytest.mark.asyncio
async def test_recover_stuck_materializations_publishes_already_written_file(
    session_maker,
    test_project: Project,
    sample_entity,
    file_service: FileService,
) -> None:
    """A crash after the file write but before publish is recovered, not a conflict.

    The row is left 'writing' with file_checksum None while the correct accepted
    content is already on disk. Recovery must recognise the same content, skip the
    redundant write, and publish to 'synced' instead of raising an external-change
    conflict — the arguably-more-common crash location the guard alone mishandles.
    """
    markdown_content = "# Recovered\n\nThe file was written before the crash.\n"
    await _seed_stuck_note_content(
        session_maker,
        project_id=test_project.id,
        entity_id=sample_entity.id,
        markdown_content=markdown_content,
        db_version=1,
        db_checksum="db-checksum-1",
        file_write_status="writing",
    )
    # Simulate the crash-after-write-before-publish window: the accepted content
    # is already on disk while the row still reads 'writing' (file_checksum None).
    target = file_service.base_path / sample_entity.file_path
    target.parent.mkdir(parents=True, exist_ok=True)
    # write_bytes: the crash-written file must be byte-identical to the accepted
    # content; text mode would translate \n to \r\n on Windows and read as an
    # external edit instead of an already-written file
    target.write_bytes(markdown_content.encode("utf-8"))

    recovered = await recover_stuck_materializations(
        session_maker=session_maker,
        file_service=file_service,
        project_id=test_project.id,
    )

    assert recovered.attempted == 1
    assert recovered.written == 1
    assert target.read_text(encoding="utf-8") == markdown_content

    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        row = await repository.get_by_entity_id(session, sample_entity.id)
    assert row is not None
    assert row.file_write_status == "synced"
    assert row.file_checksum is not None
    assert row.file_version == 1


@pytest.mark.asyncio
async def test_run_recovery_materialization_does_not_revert_newer_accepted_version(
    session_maker,
    test_project: Project,
    sample_entity,
    file_service: FileService,
) -> None:
    """A stale recovery request (older db_version) must not overwrite the newer accepted note.

    Models the sweep capturing a stuck row at version N, then a concurrent accept
    advancing it to N+1 before recovery materializes: the db_version guard trips in
    preflight so the older content is never written.
    """
    await _seed_stuck_note_content(
        session_maker,
        project_id=test_project.id,
        entity_id=sample_entity.id,
        markdown_content="# Newer accepted v2\n",
        db_version=2,
        db_checksum="db-checksum-2",
        file_write_status="writing",
    )

    # Request built from the now-stale v1 snapshot the sweep would have captured.
    stale_request = RuntimeNoteMaterializationJobRequest(
        project_id=test_project.id,
        entity_id=sample_entity.id,
        db_version=1,
        db_checksum="db-checksum-1",
        source="note-content-materialization-recovery",
    )

    result = await run_recovery_materialization(
        stale_request,
        session_maker=session_maker,
        file_service=file_service,
    )

    assert result.status is RuntimeNoteMaterializationStatus.stale
    # The v1 content was never written; the accepted v2 row is intact.
    assert not (file_service.base_path / sample_entity.file_path).exists()
    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        row = await repository.get_by_entity_id(session, sample_entity.id)
    assert row is not None
    assert row.db_version == 2
    assert row.markdown_content == "# Newer accepted v2\n"
    assert row.file_write_status == "writing"


def _filesystem_is_case_insensitive(directory) -> bool:
    probe = directory / "CaseProbe.md"
    probe.write_text("probe")
    try:
        return (directory / "caseprobe.md").exists()
    finally:
        probe.unlink()


@pytest.mark.asyncio
async def test_inline_delete_adopts_accepted_casing_for_case_only_rename(tmp_path) -> None:
    """A case-only rename must leave the directory entry spelled the accepted way (#1281).

    The atomic write replaces bytes through the existing entry, so the entry keeps
    the old casing; without an explicit rename the next scan reads it as a move
    back and the rename silently never happens.
    """
    if not _filesystem_is_case_insensitive(tmp_path):
        pytest.skip("requires a case-insensitive filesystem")
    content = b"# Config\n"
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "config.md").write_bytes(content)

    enqueuer = InlineNoteFileDeleteEnqueuer(LocalNoteContentStorage(FileService(tmp_path)))
    await enqueuer.enqueue_note_file_delete(
        RuntimeNoteFileDeleteJobRequest(
            project_id=1,
            entity_id=7,
            file_path="docs/config.md",
            file_checksum=sha256(content).hexdigest(),
            live_file_path="docs/Config.md",
        )
    )

    assert [p.name for p in (tmp_path / "docs").iterdir()] == ["Config.md"]
    assert (tmp_path / "docs" / "Config.md").read_bytes() == content
