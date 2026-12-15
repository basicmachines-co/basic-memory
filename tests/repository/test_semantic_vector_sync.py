"""Focused edge-case coverage for shared semantic vector synchronization."""

from sqlalchemy.ext.asyncio import AsyncSession
from basic_memory.repository.search_scope import ProjectScope
import hashlib
from collections.abc import Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import override, Any
from unittest.mock import AsyncMock, Mock

import pytest

from basic_memory.repository import semantic_vector_sync
from basic_memory.repository import search_repository_base as search_repository_base_module
from basic_memory.repository.search_index_row import SearchIndexRow
from basic_memory.repository.search_repository_base import (
    SearchIndexKey,
    SearchRepositoryBase,
)
from basic_memory.repository.search_trace import SearchTraceCollector
from basic_memory.repository.semantic_chunking import VectorChunkRecord
from basic_memory.repository.semantic_errors import (
    SemanticEmbeddingInputTooLongError,
    SemanticEmbeddingIrreducibleInputError,
)
from basic_memory.schemas.search import SearchItemType, SearchRetrievalMode
from basic_memory.temporal import TemporalFilter


class _TestRepository(SearchRepositoryBase):
    """Small concrete repository whose hooks can be replaced per edge-case test."""

    _semantic_enabled = True
    _semantic_vector_k = 100
    _embedding_provider = None
    _semantic_embedding_sync_batch_size = 64
    _vector_dimensions = 4
    _vector_tables_initialized = False

    def __init__(self):
        self.session_maker = None
        self.project_id = 1
        self.scope = ProjectScope.single(1)

    @override
    async def init_search_index(self):
        pass

    @override
    async def get_entity_physical_chunk_keys(self, entity_id: int) -> set[str] | None:
        return None  # physical storage is not inspectable in this double

    @override
    async def search(
        self,
        search_text: str | None = None,
        permalink: str | list[str] | None = None,
        permalink_match: str | list[str] | None = None,
        title: str | None = None,
        note_types: list[str] | None = None,
        after_date: datetime | None = None,
        search_item_types: list[SearchItemType] | None = None,
        categories: list[str] | None = None,
        metadata_filters: dict[str, Any] | None = None,
        file_path_prefix: str | None = None,
        temporal: TemporalFilter | None = None,
        retrieval_mode: SearchRetrievalMode = SearchRetrievalMode.FTS,
        min_similarity: float | None = None,
        limit: int = 10,
        offset: int = 0,
        allow_relaxed: bool = False,
        session: AsyncSession | None = None,
        *,
        candidate_keys: Sequence[SearchIndexKey] | None = None,
        display_limit: int | None = None,
        trace: SearchTraceCollector | None = None,
        with_text: bool = True,
    ) -> list[SearchIndexRow]:
        return []

    @override
    async def _ensure_vector_tables(self):
        pass

    @override
    async def _write_embeddings(self, session, jobs, embeddings):
        pass

    @override
    async def _delete_entity_chunks(self, session, entity_id, *, expected_deletions=None):
        return []

    @override
    async def _delete_stale_chunks(
        self,
        session,
        stale_ids,
        entity_id,
        *,
        expected_deletions=None,
    ):
        return []


def _pending_job(
    entity_id: int = 1,
    row_id: int = 10,
    chunk_text: str = "chunk",
) -> semantic_vector_sync.PendingEmbeddingJob:
    return semantic_vector_sync.PendingEmbeddingJob(
        entity_id=entity_id,
        chunk_row_id=row_id,
        chunk_key=f"entity:{entity_id}:0",
        chunk_text=chunk_text,
        source_hash=hashlib.sha256(chunk_text.encode("utf-8")).hexdigest(),
    )


def _prepared_entity(
    entity_id: int = 1,
    *,
    embedding_jobs: list[semantic_vector_sync.PendingEmbeddingJob] | None = None,
    entity_complete: bool = True,
) -> semantic_vector_sync.PreparedEntityVectorSync:
    return semantic_vector_sync.PreparedEntityVectorSync(
        entity_id=entity_id,
        sync_start=0.0,
        source_rows_count=1,
        embedding_jobs=embedding_jobs or [],
        entity_complete=entity_complete,
    )


def _batch_repository(
    monkeypatch: pytest.MonkeyPatch,
    prepared_window: list[semantic_vector_sync.PreparedEntityVectorSync | BaseException],
    *,
    batch_size: int = 2,
) -> _TestRepository:
    repository = _TestRepository()
    repository._semantic_embedding_sync_batch_size = batch_size
    monkeypatch.setattr(repository, "_embedding_provider", object())
    monkeypatch.setattr(repository, "_embedding_model_key", Mock(return_value="test-model"))
    repository._semantic_vector_index_name = "sqlite-vec"
    monkeypatch.setattr(repository, "_assert_semantic_available", Mock())
    monkeypatch.setattr(repository, "_ensure_vector_tables", AsyncMock())
    monkeypatch.setattr(repository, "_vector_prepare_window_size", Mock(return_value=8))
    monkeypatch.setattr(repository, "_log_vector_sync_runtime_settings", Mock())
    monkeypatch.setattr(
        repository,
        "_prepare_entity_vector_jobs_window",
        AsyncMock(return_value=prepared_window),
    )
    monkeypatch.setattr(repository, "_log_vector_sync_complete", Mock())
    monkeypatch.setattr(
        repository,
        "_flush_embedding_jobs",
        AsyncMock(return_value=(0.0, 0.0)),
    )
    monkeypatch.setattr(
        repository,
        "_finalize_completed_entity_syncs",
        Mock(return_value=0.0),
    )
    return repository


@pytest.mark.asyncio
async def test_vector_sync_handles_empty_batches_and_deferred_empty_entities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    empty_repository = _batch_repository(monkeypatch, [])

    empty_result = await semantic_vector_sync.sync_entity_vectors_internal(
        empty_repository,
        [],
        progress_callback=None,
        continue_on_error=True,
    )

    assert empty_result.entities_total == 0
    assert empty_result.vector_index == "sqlite-vec"
    assert empty_result.embedding_model == "test-model"

    deferred_repository = _batch_repository(
        monkeypatch,
        [_prepared_entity(entity_complete=False)],
    )
    deferred_result = await semantic_vector_sync.sync_entity_vectors_internal(
        deferred_repository,
        [1],
        progress_callback=None,
        continue_on_error=True,
    )

    assert deferred_result.entities_deferred == 1
    assert deferred_result.entities_synced == 0


@pytest.mark.asyncio
async def test_vector_sync_samples_distinct_errors_with_a_small_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _batch_repository(
        monkeypatch,
        [
            RuntimeError("first failure\nwith context"),
            RuntimeError("first failure with context"),
            ValueError("second failure"),
            RuntimeError(),
            RuntimeError("fourth distinct failure"),
        ],
    )

    result = await semantic_vector_sync.sync_entity_vectors_internal(
        repository,
        [1, 2, 3, 4, 5],
        progress_callback=None,
        continue_on_error=True,
    )

    assert result.entities_failed == 5
    assert result.sample_errors == (
        "first failure with context",
        "second failure",
        "RuntimeError",
    )
    assert result.vector_index == "sqlite-vec"
    assert result.embedding_model == "test-model"


@pytest.mark.asyncio
async def test_vector_sync_propagates_prepare_and_threshold_flush_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prepare_repository = _batch_repository(monkeypatch, [RuntimeError("prepare failed")])
    with pytest.raises(RuntimeError, match="prepare failed"):
        await semantic_vector_sync.sync_entity_vectors_internal(
            prepare_repository,
            [1],
            progress_callback=None,
            continue_on_error=False,
        )

    flush_repository = _batch_repository(
        monkeypatch,
        [_prepared_entity(embedding_jobs=[_pending_job()])],
        batch_size=1,
    )
    monkeypatch.setattr(
        flush_repository,
        "_flush_embedding_jobs",
        AsyncMock(side_effect=RuntimeError("flush failed")),
    )
    with pytest.raises(RuntimeError, match="flush failed"):
        await semantic_vector_sync.sync_entity_vectors_internal(
            flush_repository,
            [1],
            progress_callback=None,
            continue_on_error=False,
        )


@pytest.mark.asyncio
async def test_flush_failure_emits_progress_once_for_a_multi_flush_entity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A multi-chunk irreducible entity fails on several flushes but is reported once.

    Its first flush drops the runtime and emits progress; the later flush finds no
    runtime left, so it must not count the same entity a second time.
    """
    repository = _batch_repository(
        monkeypatch,
        [
            _prepared_entity(
                embedding_jobs=[
                    _pending_job(row_id=10),
                    _pending_job(row_id=11),
                    _pending_job(row_id=12),
                ]
            )
        ],
    )
    irreducible = semantic_vector_sync.SemanticEmbeddingIrreducibleInputError(
        "Embedding provider rejected an input as too long at every split: chunk_row_ids=[10]",
        chunk_row_ids=[10, 11, 12],
        entity_ids=[1],
    )
    recorded_jobs: list[list[semantic_vector_sync.PendingEmbeddingJob]] = []

    async def record_flush(
        *,
        flush_jobs: list[semantic_vector_sync.PendingEmbeddingJob],
        **_kwargs: Any,
    ) -> tuple[float, float]:
        recorded_jobs.append(flush_jobs)
        raise irreducible

    monkeypatch.setattr(repository, "_flush_embedding_jobs", record_flush)
    progress: list[int] = []

    result = await semantic_vector_sync.sync_entity_vectors_internal(
        repository,
        [1],
        progress_callback=lambda entity_id, _completed, _total: progress.append(entity_id),
        continue_on_error=True,
    )

    # The entity really spanned two flushes, so the second failure met no runtime.
    assert len(recorded_jobs) == 2
    assert result.failed_entity_ids == (1,)
    assert progress == [1]


@pytest.mark.asyncio
async def test_flush_failure_attributes_an_irreducible_input_to_its_entity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The flush's persisted neighbour syncs while only the rejected entity fails."""
    repository = _batch_repository(
        monkeypatch,
        [
            _prepared_entity(entity_id=1, embedding_jobs=[_pending_job(entity_id=1, row_id=10)]),
            _prepared_entity(entity_id=2, embedding_jobs=[_pending_job(entity_id=2, row_id=20)]),
        ],
        batch_size=2,
    )

    async def flush(
        *,
        flush_jobs: list[semantic_vector_sync.PendingEmbeddingJob],
        entity_runtime: dict[int, semantic_vector_sync.EntitySyncRuntime],
        synced_entity_ids: set[int],
    ) -> tuple[float, float]:
        # Entity 1's vector persisted inside the flush, exactly as the real flush does.
        entity_runtime[1].remaining_jobs -= 1
        synced_entity_ids.add(1)
        raise semantic_vector_sync.SemanticEmbeddingIrreducibleInputError(
            "Embedding provider rejected an input as too long at every split: chunk_row_ids=[20]",
            chunk_row_ids=[20],
            entity_ids=[2],
        )

    monkeypatch.setattr(repository, "_flush_embedding_jobs", flush)
    finalized_with: list[set[int]] = []

    def finalize(
        *,
        entity_runtime: dict[int, semantic_vector_sync.EntitySyncRuntime],
        synced_entity_ids: set[int],
        deferred_entity_ids: set[int],
        progress_callback: Any = None,
    ) -> float:
        finalized_with.append(set(synced_entity_ids))
        entity_runtime.pop(1, None)
        return 0.0

    monkeypatch.setattr(repository, "_finalize_completed_entity_syncs", finalize)

    result = await semantic_vector_sync.sync_entity_vectors_internal(
        repository,
        [1, 2],
        progress_callback=None,
        continue_on_error=True,
    )

    # The handler asked the repository to finalize, and only the owning entity failed.
    assert finalized_with
    assert result.synced_entity_ids == (1,)
    assert result.failed_entity_ids == (2,)


@pytest.mark.asyncio
async def test_vector_sync_handles_final_flush_errors_and_orphan_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failed_repository = _batch_repository(
        monkeypatch,
        [_prepared_entity(embedding_jobs=[_pending_job()])],
    )
    monkeypatch.setattr(
        failed_repository,
        "_flush_embedding_jobs",
        AsyncMock(side_effect=RuntimeError("final flush failed")),
    )

    failed_result = await semantic_vector_sync.sync_entity_vectors_internal(
        failed_repository,
        [1],
        progress_callback=None,
        continue_on_error=True,
    )

    assert failed_result.failed_entity_ids == (1,)
    assert failed_result.sample_errors == ("final flush failed",)

    strict_repository = _batch_repository(
        monkeypatch,
        [_prepared_entity(embedding_jobs=[_pending_job()])],
    )
    monkeypatch.setattr(
        strict_repository,
        "_flush_embedding_jobs",
        AsyncMock(side_effect=RuntimeError("strict final flush failed")),
    )
    with pytest.raises(RuntimeError, match="strict final flush failed"):
        await semantic_vector_sync.sync_entity_vectors_internal(
            strict_repository,
            [1],
            progress_callback=None,
            continue_on_error=False,
        )

    orphan_repository = _batch_repository(
        monkeypatch,
        [_prepared_entity(embedding_jobs=[_pending_job()])],
        batch_size=1,
    )
    orphan_result = await semantic_vector_sync.sync_entity_vectors_internal(
        orphan_repository,
        [1],
        progress_callback=None,
        continue_on_error=True,
    )

    assert orphan_result.failed_entity_ids == (1,)
    assert orphan_result.sample_errors == ("Vector sync left unfinished entities after flushes.",)


def test_vector_shard_planning_and_logging_edges(monkeypatch) -> None:
    empty_plan = semantic_vector_sync.plan_entity_vector_shard(
        [],
        shard_size=semantic_vector_sync.OVERSIZED_ENTITY_VECTOR_SHARD_SIZE,
    )
    assert empty_plan.entity_complete is True
    assert empty_plan.scheduled_chunk_keys == set()

    repository = _TestRepository()
    warning = Mock()
    monkeypatch.setattr(semantic_vector_sync.logger, "warning", warning)

    semantic_vector_sync.log_vector_shard_plan(
        repository,
        entity_id=1,
        shard_plan=empty_plan,
    )
    warning.assert_not_called()

    oversized_records: list[VectorChunkRecord] = [
        {
            "chunk_key": f"chunk-{index:03d}",
            "chunk_text": "text",
            "source_hash": "hash",
            "source_type": "entity",
            "source_row_id": 1,
            "chunk_index": index,
        }
        for index in range(semantic_vector_sync.OVERSIZED_ENTITY_VECTOR_SHARD_SIZE + 1)
    ]
    oversized_plan = semantic_vector_sync.plan_entity_vector_shard(
        oversized_records,
        shard_size=semantic_vector_sync.OVERSIZED_ENTITY_VECTOR_SHARD_SIZE,
    )
    semantic_vector_sync.log_vector_shard_plan(
        repository,
        entity_id=1,
        shard_plan=oversized_plan,
    )

    assert oversized_plan.oversized_entity is True
    warning.assert_called_once()

    monkeypatch.setattr(search_repository_base_module, "OVERSIZED_ENTITY_VECTOR_SHARD_SIZE", 2)
    compatibility_plan = repository._plan_entity_vector_shard(oversized_records[:3])
    assert compatibility_plan.scheduled_chunk_keys == {"chunk-000", "chunk-001"}

    with pytest.raises(ValueError, match="shard_size must be greater than zero"):
        semantic_vector_sync.plan_entity_vector_shard(oversized_records[:1], shard_size=0)


@pytest.mark.asyncio
async def test_prepare_window_handles_empty_inputs_and_a_failed_read(monkeypatch) -> None:
    """An empty window short-circuits without SQL, and a failed read never aborts the batch."""
    repository = _TestRepository()
    assert await semantic_vector_sync.prepare_entity_vector_jobs_window(repository, []) == []

    session = AsyncMock()

    source_rows = await semantic_vector_sync.fetch_prepare_window_source_rows(
        repository,
        session,
        [],
    )
    existing_rows = await semantic_vector_sync.fetch_prepare_window_existing_rows(
        repository,
        session,
        [],
    )
    projector_owned_entity_ids = (
        await semantic_vector_sync.fetch_prepare_window_projector_owned_entity_ids(
            repository,
            session,
            [],
        )
    )

    assert source_rows == {}
    assert existing_rows == {}
    assert projector_owned_entity_ids == set()
    manifest_sql = semantic_vector_sync.prepare_window_existing_rows_sql(":entity_id_0")
    assert "embedding_status" in manifest_sql
    assert "search_vector_embeddings" not in manifest_sql
    session.execute.assert_not_awaited()

    @asynccontextmanager
    async def scoped_session(_session_maker):
        yield session

    monkeypatch.setattr(semantic_vector_sync.db, "scoped_session", scoped_session)
    monkeypatch.setattr(
        repository,
        "_prepare_vector_session",
        AsyncMock(side_effect=RuntimeError("read failed")),
    )

    prepared = await semantic_vector_sync.prepare_entity_vector_jobs_window(
        repository,
        [1, 2],
    )

    assert len(prepared) == 2
    assert all(isinstance(result, RuntimeError) for result in prepared)


@pytest.mark.asyncio
async def test_prepare_window_reports_shared_transaction_failure_for_mutation_plans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _TestRepository()
    skip_result = _prepared_entity(entity_id=1)
    sessions = iter([AsyncMock(), AsyncMock()])

    @asynccontextmanager
    async def scoped_session(_session_maker):
        yield next(sessions)

    @asynccontextmanager
    async def write_scope():
        yield

    def _stub_plan(repository, *, entity_id, source_rows, existing_rows, projector_owned):
        if entity_id == 1:
            return skip_result
        if entity_id == 4:
            raise ValueError("planning failed")
        return semantic_vector_sync.DeleteEntityVectorPreparePlan(
            entity_id=entity_id,
            sync_start=0.0,
            prepare_start=0.0,
            source_rows_count=0,
            expected_deletions=[],
        )

    monkeypatch.setattr(semantic_vector_sync.db, "scoped_session", scoped_session)
    monkeypatch.setattr(repository, "_prepare_vector_session", AsyncMock())
    lock_external_vector_write = AsyncMock()
    monkeypatch.setattr(
        repository,
        "_lock_external_vector_write",
        lock_external_vector_write,
    )
    fetch_source_rows = AsyncMock(return_value={})
    fetch_existing_rows = AsyncMock(return_value={})
    monkeypatch.setattr(repository, "_fetch_prepare_window_source_rows", fetch_source_rows)
    monkeypatch.setattr(repository, "_fetch_prepare_window_existing_rows", fetch_existing_rows)
    monkeypatch.setattr(
        repository,
        "_fetch_prepare_window_projector_owned_entity_ids",
        AsyncMock(return_value=set()),
    )
    monkeypatch.setattr(repository, "_uses_external_vector_index", Mock(return_value=True))
    monkeypatch.setattr(repository, "_prepare_entity_write_scope", write_scope)
    monkeypatch.setattr(semantic_vector_sync, "plan_entity_vector_jobs_prefetched", _stub_plan)
    monkeypatch.setattr(
        repository,
        "_delete_entity_chunks",
        AsyncMock(side_effect=[None, RuntimeError("write failed")]),
    )

    prepared = await semantic_vector_sync.prepare_entity_vector_jobs_window(
        repository,
        [1, 2, 3, 4],
    )

    assert prepared[0] is skip_result
    assert isinstance(prepared[1], RuntimeError)
    assert prepared[1] is prepared[2]
    assert str(prepared[1]) == "write failed"
    assert isinstance(prepared[3], ValueError)
    assert str(prepared[3]) == "planning failed"
    lock_external_vector_write.assert_awaited_once()
    assert fetch_source_rows.await_count == 2
    assert fetch_existing_rows.await_count == 2


@pytest.mark.asyncio
async def test_prepare_single_entity_propagates_window_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _TestRepository()
    prepared_entity = _prepared_entity()
    monkeypatch.setattr(
        repository,
        "_prepare_entity_vector_jobs_window",
        AsyncMock(return_value=[prepared_entity]),
    )

    assert await semantic_vector_sync.prepare_entity_vector_jobs(repository, 1) is prepared_entity

    monkeypatch.setattr(
        repository,
        "_prepare_entity_vector_jobs_window",
        AsyncMock(return_value=[RuntimeError("failed")]),
    )

    with pytest.raises(RuntimeError, match="failed"):
        await semantic_vector_sync.prepare_entity_vector_jobs(repository, 1)


@pytest.mark.asyncio
async def test_prefetched_prepare_handles_empty_chunks_and_stale_rows(monkeypatch) -> None:
    session = SimpleNamespace(commit=AsyncMock())

    @asynccontextmanager
    async def scoped_session(_session_maker):
        yield session

    @asynccontextmanager
    async def write_scope():
        yield

    monkeypatch.setattr(semantic_vector_sync.db, "scoped_session", scoped_session)
    repository = _TestRepository()
    delete_entity_chunks = AsyncMock(return_value=[])
    monkeypatch.setattr(repository, "_prepare_entity_write_scope", write_scope)
    monkeypatch.setattr(repository, "_prepare_vector_session", AsyncMock())
    lock_external_vector_write = AsyncMock()
    monkeypatch.setattr(
        repository,
        "_lock_external_vector_write",
        lock_external_vector_write,
    )
    monkeypatch.setattr(repository, "_delete_entity_chunks", delete_entity_chunks)
    monkeypatch.setattr(repository, "_build_chunk_records", Mock(return_value=[]))

    empty_chunks = await semantic_vector_sync.prepare_entity_vector_jobs_prefetched(
        repository,
        entity_id=1,
        source_rows=[object()],
        existing_rows=[],
    )

    assert empty_chunks.embedding_jobs == []
    delete_entity_chunks.assert_awaited_once_with(session, 1, expected_deletions=[])

    record = {
        "chunk_key": "new",
        "chunk_text": "text",
        "source_hash": "source-hash",
        "source_type": "entity",
        "source_row_id": 1,
        "chunk_index": 0,
    }
    stale_row = semantic_vector_sync.VectorChunkState(
        id=7,
        chunk_key="old",
        source_hash="old-hash",
        entity_fingerprint="old-fingerprint",
        embedding_model="model",
        has_embedding=True,
        source_row_id=1,
        chunk_index=0,
    )
    monkeypatch.setattr(repository, "_build_chunk_records", Mock(return_value=[record]))
    monkeypatch.setattr(
        repository,
        "_build_entity_fingerprint",
        Mock(return_value="fingerprint"),
    )
    monkeypatch.setattr(repository, "_embedding_model_key", Mock(return_value="model"))
    monkeypatch.setattr(
        repository,
        "_timestamp_now_expr",
        Mock(return_value="CURRENT_TIMESTAMP"),
    )
    monkeypatch.setattr(repository, "_log_vector_shard_plan", Mock())
    delete_stale_chunks = AsyncMock(return_value=[])
    monkeypatch.setattr(repository, "_delete_stale_chunks", delete_stale_chunks)
    monkeypatch.setattr(
        repository,
        "_upsert_scheduled_chunk_records",
        AsyncMock(return_value=[]),
    )

    await semantic_vector_sync.prepare_entity_vector_jobs_prefetched(
        repository,
        entity_id=1,
        source_rows=[object()],
        existing_rows=[stale_row],
    )

    delete_stale_chunks.assert_awaited_once_with(
        session,
        [7],
        1,
        expected_deletions=[
            semantic_vector_sync.StagedVectorDeletion(
                row_id=7,
                chunk_key="old",
                source_hash="old-hash",
                vector_index="",
            )
        ],
    )
    assert lock_external_vector_write.await_count == 2


@pytest.mark.asyncio
async def test_prefetched_prepare_returns_unchanged_entity_without_write(monkeypatch) -> None:
    repository = _TestRepository()
    record = {
        "chunk_key": "existing",
        "chunk_text": "text",
        "source_hash": "source-hash",
        "source_type": "entity",
        "source_row_id": 1,
        "chunk_index": 0,
    }
    existing_row = semantic_vector_sync.VectorChunkState(
        id=7,
        chunk_key="existing",
        source_hash="source-hash",
        entity_fingerprint="fingerprint",
        embedding_model="model",
        has_embedding=True,
        source_row_id=1,
        chunk_index=0,
    )
    monkeypatch.setattr(repository, "_build_chunk_records", Mock(return_value=[record]))
    monkeypatch.setattr(
        repository,
        "_build_entity_fingerprint",
        Mock(return_value="fingerprint"),
    )
    monkeypatch.setattr(repository, "_embedding_model_key", Mock(return_value="model"))

    prepared = await semantic_vector_sync.prepare_entity_vector_jobs_prefetched(
        repository,
        entity_id=1,
        source_rows=[object()],
        existing_rows=[existing_row],
    )

    assert prepared.entity_skipped is True
    assert prepared.embedding_jobs == []


@pytest.mark.asyncio
async def test_flush_embedding_jobs_handles_empty_mismatch_and_missing_runtime(monkeypatch) -> None:
    repository = _TestRepository()
    embedding_provider = SimpleNamespace(embed_documents=AsyncMock(return_value=[]))
    monkeypatch.setattr(
        repository,
        "_embedding_provider",
        embedding_provider,
    )

    assert await semantic_vector_sync.flush_embedding_jobs(repository, [], {}, set()) == (
        0.0,
        0.0,
    )

    job = _pending_job()
    with pytest.raises(RuntimeError, match="unexpected number"):
        await semantic_vector_sync.flush_embedding_jobs(repository, [job], {}, set())

    session = SimpleNamespace(commit=AsyncMock())

    @asynccontextmanager
    async def scoped_session(_session_maker):
        yield session

    monkeypatch.setattr(semantic_vector_sync.db, "scoped_session", scoped_session)
    monkeypatch.setattr(repository, "_prepare_vector_session", AsyncMock())
    monkeypatch.setattr(repository, "_write_embeddings", AsyncMock())
    embedding_provider.embed_documents = AsyncMock(return_value=[[0.1]])

    embed_seconds, write_seconds = await semantic_vector_sync.flush_embedding_jobs(
        repository,
        [job],
        {},
        set(),
    )

    assert embed_seconds >= 0
    assert write_seconds >= 0


def test_finalize_completed_entity_syncs_defers_incomplete_entities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = _TestRepository()
    monkeypatch.setattr(repository, "_log_vector_sync_complete", Mock())
    runtime = semantic_vector_sync.EntitySyncRuntime(
        sync_start=0.0,
        queue_start=0.0,
        source_rows_count=1,
        embedding_jobs_count=1,
        remaining_jobs=0,
        entity_complete=False,
    )
    deferred_entity_ids: set[int] = set()

    semantic_vector_sync.finalize_completed_entity_syncs(
        repository,
        entity_runtime={1: runtime},
        synced_entity_ids=set(),
        deferred_entity_ids=deferred_entity_ids,
    )

    assert deferred_entity_ids == {1}


@pytest.mark.asyncio
async def test_flush_persists_embeddable_subset_and_reports_irreducible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chunk too long to embed must not cost its neighbours their vectors."""
    repository = _TestRepository()

    async def embed_documents(texts: list[str]) -> list[list[float]]:
        if any(text.startswith("irreducible") for text in texts):
            raise SemanticEmbeddingInputTooLongError("input is too long")
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    monkeypatch.setattr(
        repository,
        "_embedding_provider",
        SimpleNamespace(dimensions=4, embed_documents=embed_documents),
    )
    persisted: list[tuple[list[int], list[list[float]]]] = []

    async def persist_embeddings(
        jobs: Sequence[semantic_vector_sync.PendingEmbeddingJob],
        embeddings: Sequence[list[float]],
    ) -> semantic_vector_sync.EmbeddingPersistenceResult:
        persisted.append(([job.chunk_row_id for job in jobs], list(embeddings)))
        return semantic_vector_sync.EmbeddingPersistenceResult(
            persisted_row_ids=frozenset(job.chunk_row_id for job in jobs)
        )

    monkeypatch.setattr(repository, "_persist_embeddings", persist_embeddings)

    jobs = [
        _pending_job(entity_id=1, row_id=10, chunk_text="auth chunk"),
        _pending_job(entity_id=2, row_id=20, chunk_text="irreducible chunk"),
        _pending_job(entity_id=1, row_id=11, chunk_text="login chunk"),
    ]
    entity_runtime = {
        1: semantic_vector_sync.EntitySyncRuntime(
            sync_start=0.0,
            queue_start=0.0,
            source_rows_count=1,
            embedding_jobs_count=2,
            remaining_jobs=2,
        ),
        2: semantic_vector_sync.EntitySyncRuntime(
            sync_start=0.0,
            queue_start=0.0,
            source_rows_count=1,
            embedding_jobs_count=1,
            remaining_jobs=1,
        ),
    }
    synced_entity_ids: set[int] = set()

    with pytest.raises(
        SemanticEmbeddingIrreducibleInputError, match=r"chunk_row_ids=\[20\]"
    ) as caught:
        await semantic_vector_sync.flush_embedding_jobs(
            repository, jobs, entity_runtime, synced_entity_ids
        )

    # The error names the undeliverable row and only the entity that owns it, so the
    # caller can fail that entity instead of its flush neighbours.
    assert caught.value.chunk_row_ids == (20,)
    assert caught.value.entity_ids == (2,)
    # Only the embeddable subset is written, in input order and with matching vectors.
    assert persisted == [([10, 11], [[1.0, 0.0, 0.0, 0.0], [1.0, 0.0, 0.0, 0.0]])]
    # The neighbour's entity still completes; the irreducible rows keeps its job pending.
    assert synced_entity_ids == {1}
    assert entity_runtime[1].remaining_jobs == 0
    assert entity_runtime[2].remaining_jobs == 1
