"""Shared semantic vector synchronization for search repositories."""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

import logfire
from loguru import logger
from sqlalchemy import text

from basic_memory import db
from basic_memory.repository.embedding_overflow import embed_texts_isolating_overflow
from basic_memory.repository.semantic_chunking import VectorChunkRecord
from basic_memory.repository.semantic_errors import SemanticEmbeddingIrreducibleInputError
from basic_memory.runtime.note_object_metadata import NOTE_SOURCE_WIKI_PROJECTOR
from basic_memory.runtime.vector_sync import (
    VECTOR_SYNC_SAMPLE_ERROR_LIMIT,
    VectorSyncBatchResult,
)
from basic_memory.schemas.search import SearchItemType

if TYPE_CHECKING:  # pragma: no cover - import cycle exists only for static analysis
    from sqlalchemy.ext.asyncio import AsyncSession

    from basic_memory.repository.search_repository_base import SearchRepositoryBase

OVERSIZED_ENTITY_VECTOR_SHARD_SIZE = 256
SQLITE_MAX_PREPARE_WINDOW = 8
# Three binds per row keeps one batch far under both drivers' bind caps
# (asyncpg 32767, SQLite 32766).
CHUNK_METADATA_UPDATE_BATCH_SIZE = 2000


@dataclass(slots=True)
class _VectorSyncBatchAccumulator:
    """Mutable counters collected before publishing an immutable batch result."""

    entities_skipped: int = 0
    chunks_total: int = 0
    chunks_skipped: int = 0
    embedding_jobs_total: int = 0
    prepare_seconds_total: float = 0.0
    queue_wait_seconds_total: float = 0.0
    embed_seconds_total: float = 0.0
    write_seconds_total: float = 0.0
    sample_errors: list[str] = field(default_factory=list)

    def record_error(self, error: BaseException) -> None:
        """Retain a small, distinct sample without flooding callers."""
        message = " ".join(str(error).split())
        if not message:
            message = type(error).__name__
        if (
            message in self.sample_errors
            or len(self.sample_errors) >= VECTOR_SYNC_SAMPLE_ERROR_LIMIT
        ):
            return
        self.sample_errors.append(message)

    def freeze(
        self,
        *,
        entities_total: int,
        synced_entity_ids: set[int],
        deferred_entity_ids: set[int],
        failed_entity_ids: set[int],
        vector_index: str,
        embedding_model: str,
    ) -> VectorSyncBatchResult:
        """Return the immutable result after entity terminal states settle."""
        return VectorSyncBatchResult(
            entities_total=entities_total,
            entities_synced=len(synced_entity_ids),
            entities_failed=len(failed_entity_ids),
            entities_deferred=len(deferred_entity_ids),
            entities_skipped=self.entities_skipped,
            failed_entity_ids=tuple(sorted(failed_entity_ids)),
            deferred_entity_ids=tuple(sorted(deferred_entity_ids)),
            synced_entity_ids=tuple(sorted(synced_entity_ids)),
            sample_errors=tuple(self.sample_errors),
            vector_index=vector_index,
            embedding_model=embedding_model,
            chunks_total=self.chunks_total,
            chunks_skipped=self.chunks_skipped,
            embedding_jobs_total=self.embedding_jobs_total,
            prepare_seconds_total=self.prepare_seconds_total,
            queue_wait_seconds_total=self.queue_wait_seconds_total,
            embed_seconds_total=self.embed_seconds_total,
            write_seconds_total=self.write_seconds_total,
        )


@dataclass
class PreparedEntityVectorSync:
    """Prepared chunk mutations and embedding jobs for one entity."""

    entity_id: int
    sync_start: float
    source_rows_count: int
    embedding_jobs: list[PendingEmbeddingJob]
    chunks_total: int = 0
    chunks_skipped: int = 0
    entity_skipped: bool = False
    entity_complete: bool = True
    oversized_entity: bool = False
    pending_jobs_total: int = 0
    shard_index: int = 1
    shard_count: int = 1
    remaining_jobs_after_shard: int = 0
    prepare_seconds: float = 0.0
    queue_start: float | None = None
    delete_entity_vectors: bool = False
    stale_chunk_ids: list[int] = field(default_factory=list)
    staged_deletions: list[StagedVectorDeletion] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class StagedVectorDeletion:
    """Manifest generation durably staged for adapter deletion."""

    row_id: int
    chunk_key: str
    source_hash: str
    vector_index: str


@dataclass(frozen=True, slots=True)
class EntityVectorShardPlan:
    """Shard selection for one entity's pending embedding work."""

    scheduled_chunk_keys: set[str]
    pending_jobs_total: int
    shard_index: int
    shard_count: int
    remaining_jobs_after_shard: int
    oversized_entity: bool
    entity_complete: bool


@dataclass(frozen=True, slots=True)
class ChunkMetadataUpdate:
    """A reused chunk whose embedding stays but whose source location moved."""

    row_id: int
    source_row_id: int
    chunk_index: int


@dataclass(frozen=True, slots=True)
class DeleteEntityVectorPreparePlan:
    """Delete stale vector state for an entity with no indexable source rows."""

    entity_id: int
    sync_start: float
    prepare_start: float
    source_rows_count: int
    expected_deletions: list[StagedVectorDeletion]
    # True when the entity is deliberately kept out of semantic search, so the
    # cleanup reports a skip instead of ordinary sync work.
    entity_skipped: bool = False


@dataclass(frozen=True, slots=True)
class UpsertEntityVectorPreparePlan:
    """Write-side mutations planned from one entity's prefetched vector state."""

    entity_id: int
    sync_start: float
    prepare_start: float
    source_rows_count: int
    existing_by_key: dict[str, VectorChunkState]
    stale_ids: list[int]
    stale_deletions: list[StagedVectorDeletion]
    metadata_updates: list[ChunkMetadataUpdate]
    scheduled_records: list[VectorChunkRecord]
    entity_fingerprint: str
    embedding_model: str
    chunks_total: int
    chunks_skipped: int
    shard_plan: EntityVectorShardPlan


type EntityVectorPreparePlan = DeleteEntityVectorPreparePlan | UpsertEntityVectorPreparePlan


@dataclass(frozen=True, slots=True)
class PendingEmbeddingJob:
    """Pending embedding write entry with entity ownership metadata."""

    entity_id: int
    chunk_row_id: int
    chunk_key: str
    chunk_text: str
    source_hash: str


@dataclass(frozen=True, slots=True)
class EmbeddingPersistenceResult:
    """Manifest generations persisted or superseded during one adapter write."""

    persisted_row_ids: frozenset[int] = frozenset()
    superseded_row_ids: frozenset[int] = frozenset()


@dataclass
class EntitySyncRuntime:
    """Per-entity runtime counters used while flushes are in flight."""

    sync_start: float
    queue_start: float
    source_rows_count: int
    embedding_jobs_count: int
    remaining_jobs: int
    chunks_total: int = 0
    chunks_skipped: int = 0
    entity_skipped: bool = False
    entity_complete: bool = True
    oversized_entity: bool = False
    pending_jobs_total: int = 0
    shard_index: int = 1
    shard_count: int = 1
    remaining_jobs_after_shard: int = 0
    prepare_seconds: float = 0.0
    embed_seconds: float = 0.0
    write_seconds: float = 0.0
    superseded: bool = False


@dataclass(frozen=True)
class VectorChunkState:
    """Existing vector chunk state fetched for one prepare window."""

    id: int
    chunk_key: str
    source_hash: str
    entity_fingerprint: str
    embedding_model: str
    has_embedding: bool
    source_row_id: int
    chunk_index: int
    vector_index: str = ""
    embedding_status: str = ""


def plan_entity_vector_shard(
    pending_records: list[VectorChunkRecord],
    *,
    shard_size: int = OVERSIZED_ENTITY_VECTOR_SHARD_SIZE,
) -> EntityVectorShardPlan:
    """Select the bounded shard to process for one entity sync invocation."""
    if shard_size <= 0:
        raise ValueError("shard_size must be greater than zero")

    pending_jobs_total = len(pending_records)
    if pending_jobs_total == 0:
        return EntityVectorShardPlan(
            scheduled_chunk_keys=set(),
            pending_jobs_total=0,
            shard_index=1,
            shard_count=1,
            remaining_jobs_after_shard=0,
            oversized_entity=False,
            entity_complete=True,
        )

    ordered_pending_records = sorted(pending_records, key=lambda record: record["chunk_key"])
    scheduled_records = ordered_pending_records[:shard_size]
    remaining_jobs_after_shard = pending_jobs_total - len(scheduled_records)
    return EntityVectorShardPlan(
        scheduled_chunk_keys={record["chunk_key"] for record in scheduled_records},
        pending_jobs_total=pending_jobs_total,
        shard_index=1,
        shard_count=max(1, math.ceil(pending_jobs_total / shard_size)),
        remaining_jobs_after_shard=remaining_jobs_after_shard,
        oversized_entity=pending_jobs_total > shard_size,
        entity_complete=remaining_jobs_after_shard == 0,
    )


def log_vector_shard_plan(
    repository: SearchRepositoryBase,
    *,
    entity_id: int,
    shard_plan: EntityVectorShardPlan,
    shard_size: int = OVERSIZED_ENTITY_VECTOR_SHARD_SIZE,
) -> None:
    """Emit shard planning logs once the pending work is known."""
    if shard_plan.pending_jobs_total == 0:
        return

    if shard_plan.oversized_entity:
        logger.warning(
            "Vector sync oversized entity detected: project_id={project_id} "
            "entity_id={entity_id} pending_jobs_total={pending_jobs_total} "
            "shard_size={shard_size} shard_count={shard_count}",
            project_id=repository.project_id,
            entity_id=entity_id,
            pending_jobs_total=shard_plan.pending_jobs_total,
            shard_size=shard_size,
            shard_count=shard_plan.shard_count,
        )


async def sync_entity_vectors_internal(
    repository: SearchRepositoryBase,
    entity_ids: list[int],
    progress_callback: Callable[[int, int, int], Any] | None,
    continue_on_error: bool,
) -> VectorSyncBatchResult:
    """Run shared vector sync orchestration for one or many entities."""
    repository._assert_semantic_available()
    await repository._ensure_vector_tables()
    assert repository._embedding_provider is not None

    total_entities = len(entity_ids)
    vector_index = repository._semantic_vector_index_name
    embedding_model = repository._embedding_model_key()
    if total_entities == 0:
        return VectorSyncBatchResult(
            entities_total=0,
            entities_synced=0,
            entities_failed=0,
            vector_index=vector_index,
            embedding_model=embedding_model,
        )
    batch_start = time.perf_counter()
    backend_name = type(repository).__name__.removesuffix("SearchRepository").lower()
    batch_counters = _VectorSyncBatchAccumulator()

    repository._log_vector_sync_runtime_settings(
        backend_name=backend_name, entities_total=total_entities
    )
    logger.debug(
        "Vector batch sync start: project_id={project_id} entities_total={entities_total} "
        "sync_batch_size={sync_batch_size} prepare_window_size={prepare_window_size}",
        project_id=repository.project_id,
        entities_total=total_entities,
        sync_batch_size=repository._semantic_embedding_sync_batch_size,
        prepare_window_size=repository._vector_prepare_window_size(),
    )

    pending_jobs: list[PendingEmbeddingJob] = []
    entity_runtime: dict[int, EntitySyncRuntime] = {}
    failed_entity_ids: set[int] = set()
    deferred_entity_ids: set[int] = set()
    synced_entity_ids: set[int] = set()
    completed_entities = 0

    def emit_progress(entity_id: int) -> None:
        """Report terminal entity progress to callers such as the CLI.

        Trigger: an entity reaches a terminal state in this sync run.
        Why: operators need progress based on completed work, not the moment
        an entity merely enters prepare.
        Outcome: the progress bar advances when an entity is done for this
        run, whether it synced, skipped, deferred, or failed.
        """
        nonlocal completed_entities
        if progress_callback is None:
            return
        completed_entities += 1
        progress_callback(entity_id, completed_entities, total_entities)

    prepare_window_size = repository._vector_prepare_window_size()

    def handle_flush_failure(
        exc: Exception, flush_jobs: list[PendingEmbeddingJob], *, label: str
    ) -> None:
        """Fail only the entities a flush error belongs to, and finalize its neighbours.

        Trigger: ``_flush_embedding_jobs`` raised while ``continue_on_error`` is set.
        Why: an irreducible input leaves only its own entity undone, while the flush's
        neighbours already persisted their vectors and reached ``remaining_jobs == 0``.
        Failing every job in the flush would strand those neighbours: their runtime is
        dropped, so the orphan fail-safe below cannot rescue them either.
        Outcome: exactly the owning entities are reported failed; the same flush's
        completed neighbours finalize and are emitted as synced.
        """
        batch_counters.record_error(exc)
        affected_entity_ids = failed_entity_ids_for_flush(exc, flush_jobs=flush_jobs)
        failed_entity_ids.update(affected_entity_ids)
        synced_entity_ids.difference_update(affected_entity_ids)
        deferred_entity_ids.difference_update(affected_entity_ids)
        for affected_entity_id in affected_entity_ids:
            # Trigger: an entity can own jobs in more than one flush, so it can fail
            #          again on a later flush of the same run.
            # Why: progress counts terminal entities once, not once per flush.
            # Outcome: only the flush that drops the entity's runtime emits progress.
            if entity_runtime.pop(affected_entity_id, None) is not None:
                emit_progress(affected_entity_id)
        logger.warning(
            "Vector batch sync {label} failed: project_id={project_id} "
            "affected_entities={affected_entities} chunk_count={chunk_count} error={error}",
            label=label,
            project_id=repository.project_id,
            affected_entities=affected_entity_ids,
            chunk_count=len(flush_jobs),
            error=str(exc),
        )
        batch_counters.queue_wait_seconds_total += repository._finalize_completed_entity_syncs(
            entity_runtime=entity_runtime,
            synced_entity_ids=synced_entity_ids,
            deferred_entity_ids=deferred_entity_ids,
            progress_callback=emit_progress,
        )

    with logfire.span(
        "basic_memory.vector_sync.batch",
        project_id=repository.project_id,
        backend=backend_name,
        entities_total=total_entities,
        window_size=prepare_window_size,
    ) as batch_span:
        for window_start in range(0, total_entities, prepare_window_size):
            window_entity_ids = entity_ids[window_start : window_start + prepare_window_size]

            prepared_window = await repository._prepare_entity_vector_jobs_window(window_entity_ids)

            for entity_id, prepared in zip(window_entity_ids, prepared_window, strict=True):
                if isinstance(prepared, BaseException):
                    if not continue_on_error:
                        raise prepared
                    failed_entity_ids.add(entity_id)
                    batch_counters.record_error(prepared)
                    logger.warning(
                        "Vector batch sync entity prepare failed: project_id={project_id} "
                        "entity_id={entity_id} error={error}",
                        project_id=repository.project_id,
                        entity_id=entity_id,
                        error=str(prepared),
                    )
                    emit_progress(entity_id)
                    continue

                embedding_jobs_count = len(prepared.embedding_jobs)
                batch_counters.chunks_total += prepared.chunks_total
                batch_counters.chunks_skipped += prepared.chunks_skipped
                if prepared.entity_skipped:
                    batch_counters.entities_skipped += 1
                batch_counters.embedding_jobs_total += embedding_jobs_count
                batch_counters.prepare_seconds_total += prepared.prepare_seconds

                if embedding_jobs_count == 0:
                    if prepared.entity_complete:
                        synced_entity_ids.add(entity_id)
                    else:
                        deferred_entity_ids.add(entity_id)
                    total_seconds = time.perf_counter() - prepared.sync_start
                    # Trigger: this entity never entered the shared embedding queue.
                    # Why: queue wait should track real flush contention only.
                    # Outcome: skip-only and delete-only entities report queue_wait ~= 0.
                    queue_wait_seconds = 0.0
                    repository._log_vector_sync_complete(
                        entity_id=entity_id,
                        total_seconds=total_seconds,
                        prepare_seconds=prepared.prepare_seconds,
                        queue_wait_seconds=queue_wait_seconds,
                        embed_seconds=0.0,
                        write_seconds=0.0,
                        source_rows_count=prepared.source_rows_count,
                        chunks_total=prepared.chunks_total,
                        chunks_skipped=prepared.chunks_skipped,
                        embedding_jobs_count=0,
                        entity_skipped=prepared.entity_skipped,
                        entity_complete=prepared.entity_complete,
                        oversized_entity=prepared.oversized_entity,
                        pending_jobs_total=prepared.pending_jobs_total,
                        shard_index=prepared.shard_index,
                        shard_count=prepared.shard_count,
                        remaining_jobs_after_shard=prepared.remaining_jobs_after_shard,
                    )
                    emit_progress(entity_id)
                    continue

                entity_runtime[entity_id] = EntitySyncRuntime(
                    sync_start=prepared.sync_start,
                    queue_start=(
                        prepared.queue_start
                        if prepared.queue_start is not None
                        else prepared.sync_start + prepared.prepare_seconds
                    ),
                    source_rows_count=prepared.source_rows_count,
                    embedding_jobs_count=embedding_jobs_count,
                    remaining_jobs=embedding_jobs_count,
                    chunks_total=prepared.chunks_total,
                    chunks_skipped=prepared.chunks_skipped,
                    entity_skipped=prepared.entity_skipped,
                    entity_complete=prepared.entity_complete,
                    oversized_entity=prepared.oversized_entity,
                    pending_jobs_total=prepared.pending_jobs_total,
                    shard_index=prepared.shard_index,
                    shard_count=prepared.shard_count,
                    remaining_jobs_after_shard=prepared.remaining_jobs_after_shard,
                    prepare_seconds=prepared.prepare_seconds,
                )
                pending_jobs.extend(prepared.embedding_jobs)

                while len(pending_jobs) >= repository._semantic_embedding_sync_batch_size:
                    flush_jobs = pending_jobs[: repository._semantic_embedding_sync_batch_size]
                    pending_jobs = pending_jobs[repository._semantic_embedding_sync_batch_size :]
                    try:
                        embed_seconds, write_seconds = await repository._flush_embedding_jobs(
                            flush_jobs=flush_jobs,
                            entity_runtime=entity_runtime,
                            synced_entity_ids=synced_entity_ids,
                        )
                        batch_counters.embed_seconds_total += embed_seconds
                        batch_counters.write_seconds_total += write_seconds
                        batch_counters.queue_wait_seconds_total += (
                            repository._finalize_completed_entity_syncs(
                                entity_runtime=entity_runtime,
                                synced_entity_ids=synced_entity_ids,
                                deferred_entity_ids=deferred_entity_ids,
                                progress_callback=emit_progress,
                            )
                        )
                    except Exception as exc:
                        if not continue_on_error:
                            raise
                        handle_flush_failure(exc, flush_jobs, label="flush")

        if pending_jobs:
            flush_jobs = list(pending_jobs)
            pending_jobs = []
            try:
                embed_seconds, write_seconds = await repository._flush_embedding_jobs(
                    flush_jobs=flush_jobs,
                    entity_runtime=entity_runtime,
                    synced_entity_ids=synced_entity_ids,
                )
                batch_counters.embed_seconds_total += embed_seconds
                batch_counters.write_seconds_total += write_seconds
                batch_counters.queue_wait_seconds_total += (
                    repository._finalize_completed_entity_syncs(
                        entity_runtime=entity_runtime,
                        synced_entity_ids=synced_entity_ids,
                        deferred_entity_ids=deferred_entity_ids,
                        progress_callback=emit_progress,
                    )
                )
            except Exception as exc:
                if not continue_on_error:
                    raise
                handle_flush_failure(exc, flush_jobs, label="final flush")

        # Trigger: this should never happen after all flushes succeed.
        # Why: remaining jobs mean runtime tracking drifted from queued jobs.
        # Outcome: fail-safe marks these entities as failed to avoid false positives.
        if entity_runtime:
            orphan_runtime_entities = sorted(entity_runtime.keys())
            batch_counters.record_error(
                RuntimeError("Vector sync left unfinished entities after flushes.")
            )
            failed_entity_ids.update(orphan_runtime_entities)
            synced_entity_ids.difference_update(orphan_runtime_entities)
            deferred_entity_ids.difference_update(orphan_runtime_entities)
            logger.warning(
                "Vector batch sync left unfinished entities after flushes: "
                "project_id={project_id} unfinished_entities={unfinished_entities}",
                project_id=repository.project_id,
                unfinished_entities=orphan_runtime_entities,
            )
            for failed_entity_id in orphan_runtime_entities:
                emit_progress(failed_entity_id)

        synced_entity_ids.difference_update(failed_entity_ids)
        deferred_entity_ids.difference_update(failed_entity_ids)
        deferred_entity_ids.difference_update(synced_entity_ids)
        result = batch_counters.freeze(
            entities_total=total_entities,
            synced_entity_ids=synced_entity_ids,
            deferred_entity_ids=deferred_entity_ids,
            failed_entity_ids=failed_entity_ids,
            vector_index=vector_index,
            embedding_model=embedding_model,
        )

        # The batch span below carries these totals as attributes; the log line is
        # DEBUG so production does not pay for the same summary twice per batch.
        logger.debug(
            "Vector batch sync complete: project_id={project_id} entities_total={entities_total} "
            "entities_synced={entities_synced} entities_failed={entities_failed} "
            "entities_deferred={entities_deferred} "
            "entities_skipped={entities_skipped} chunks_total={chunks_total} "
            "chunks_skipped={chunks_skipped} embedding_jobs_total={embedding_jobs_total} "
            "prepare_seconds_total={prepare_seconds_total:.3f} "
            "queue_wait_seconds_total={queue_wait_seconds_total:.3f} "
            "embed_seconds_total={embed_seconds_total:.3f} "
            "write_seconds_total={write_seconds_total:.3f}",
            project_id=repository.project_id,
            entities_total=result.entities_total,
            entities_synced=result.entities_synced,
            entities_failed=result.entities_failed,
            entities_deferred=result.entities_deferred,
            entities_skipped=result.entities_skipped,
            chunks_total=result.chunks_total,
            chunks_skipped=result.chunks_skipped,
            embedding_jobs_total=result.embedding_jobs_total,
            prepare_seconds_total=result.prepare_seconds_total,
            queue_wait_seconds_total=result.queue_wait_seconds_total,
            embed_seconds_total=result.embed_seconds_total,
            write_seconds_total=result.write_seconds_total,
        )
        batch_total_seconds = time.perf_counter() - batch_start
        batch_attrs = {
            "backend": backend_name,
            "skip_only_batch": result.embedding_jobs_total == 0,
        }
        logfire.metric_histogram("vector_sync_batch_total_seconds", unit="s").record(
            batch_total_seconds, attributes=batch_attrs
        )
        logfire.metric_histogram("vector_sync_prepare_seconds", unit="s").record(
            result.prepare_seconds_total, attributes=batch_attrs
        )
        logfire.metric_histogram("vector_sync_queue_wait_seconds", unit="s").record(
            result.queue_wait_seconds_total, attributes=batch_attrs
        )
        logfire.metric_histogram("vector_sync_embed_seconds", unit="s").record(
            result.embed_seconds_total, attributes=batch_attrs
        )
        logfire.metric_histogram("vector_sync_write_seconds", unit="s").record(
            result.write_seconds_total, attributes=batch_attrs
        )
        logfire.metric_counter("vector_sync_entities_total").add(
            result.entities_total, attributes=batch_attrs
        )
        logfire.metric_counter("vector_sync_entities_skipped").add(
            result.entities_skipped, attributes=batch_attrs
        )
        logfire.metric_counter("vector_sync_entities_deferred").add(
            result.entities_deferred, attributes=batch_attrs
        )
        logfire.metric_counter("vector_sync_embedding_jobs_total").add(
            result.embedding_jobs_total, attributes=batch_attrs
        )
        logfire.metric_counter("vector_sync_chunks_total").add(
            result.chunks_total, attributes=batch_attrs
        )
        logfire.metric_counter("vector_sync_chunks_skipped").add(
            result.chunks_skipped, attributes=batch_attrs
        )
        if batch_span is not None:
            batch_span.set_attributes(
                {
                    "backend": backend_name,
                    "entities_synced": result.entities_synced,
                    "entities_failed": result.entities_failed,
                    "entities_deferred": result.entities_deferred,
                    "entities_skipped": result.entities_skipped,
                    "embedding_jobs_total": result.embedding_jobs_total,
                    "chunks_total": result.chunks_total,
                    "chunks_skipped": result.chunks_skipped,
                    "sync_batch_size": repository._semantic_embedding_sync_batch_size,
                    "prepare_seconds_total": result.prepare_seconds_total,
                    "queue_wait_seconds_total": result.queue_wait_seconds_total,
                    "embed_seconds_total": result.embed_seconds_total,
                    "write_seconds_total": result.write_seconds_total,
                    "batch_total_seconds": batch_total_seconds,
                }
            )

    return result


def vector_prepare_window_size(
    repository: SearchRepositoryBase,
    *,
    max_window_size: int = SQLITE_MAX_PREPARE_WINDOW,
) -> int:
    """Return the number of entities to prepare in one orchestration window."""
    # Trigger: the shared window path batches reads and then fans back out
    # into per-entity prepare work.
    # Why: SQLite benefits from concurrency too, but letting the default path
    # explode to the full embed batch size creates unnecessary write contention.
    # Outcome: local backends get a small bounded window, while Postgres keeps
    # its explicit higher concurrency override.
    return max(
        1,
        min(repository._semantic_embedding_sync_batch_size, max_window_size),
    )


def prepare_window_entity_params(
    repository: SearchRepositoryBase,
    entity_ids: list[int],
) -> tuple[str, dict[str, object]]:
    """Build deterministic bind params for one prepare window."""
    placeholders = ", ".join(f":entity_id_{index}" for index in range(len(entity_ids)))
    params: dict[str, object] = {"project_id": repository.project_id}
    params.update({f"entity_id_{index}": entity_id for index, entity_id in enumerate(entity_ids)})
    return placeholders, params


async def fetch_prepare_window_source_rows(
    repository: SearchRepositoryBase,
    session: AsyncSession,
    entity_ids: list[int],
) -> dict[int, list[Any]]:
    """Fetch all search_index rows needed for one prepare window."""
    grouped_rows: dict[int, list[Any]] = {entity_id: [] for entity_id in entity_ids}
    if not entity_ids:
        return grouped_rows

    placeholders, params = repository._prepare_window_entity_params(entity_ids)
    params.update(
        {
            "entity_type": SearchItemType.ENTITY.value,
            "observation_type": SearchItemType.OBSERVATION.value,
            "relation_type_type": SearchItemType.RELATION.value,
        }
    )
    result = await session.execute(
        text(
            "SELECT entity_id, id, type, title, permalink, content_stems, content_snippet, "
            "category, relation_type "
            "FROM search_index "
            f"WHERE project_id = :project_id AND entity_id IN ({placeholders}) "
            "ORDER BY entity_id ASC, "
            "CASE type "
            "WHEN :entity_type THEN 0 "
            "WHEN :observation_type THEN 1 "
            "WHEN :relation_type_type THEN 2 "
            "ELSE 3 END, id ASC"
        ),
        params,
    )
    for row in result.fetchall():
        grouped_rows.setdefault(int(row.entity_id), []).append(row)
    return grouped_rows


async def fetch_prepare_window_projector_owned_entity_ids(
    repository: SearchRepositoryBase,
    session: AsyncSession,
    entity_ids: list[int],
) -> set[int]:
    """Return window entities whose current accepted revision the Wiki projector wrote.

    Ownership follows note_content.last_source rather than the file name, so a
    hand-written index.md stays embedded and a generated page that a person or
    agent edits is embedded again on its next sync.
    """
    if not entity_ids:
        return set()

    placeholders, params = repository._prepare_window_entity_params(entity_ids)
    params["projector_source"] = NOTE_SOURCE_WIKI_PROJECTOR
    result = await session.execute(
        text(
            "SELECT entity_id FROM note_content "
            f"WHERE project_id = :project_id AND entity_id IN ({placeholders}) "
            "AND last_source = :projector_source"
        ),
        params,
    )
    return {int(row.entity_id) for row in result.fetchall()}


def prepare_window_existing_rows_sql(placeholders: str) -> str:
    """Build SQL for existing chunk and embedding rows in one prepare window."""
    return (
        "SELECT c.entity_id, c.id, c.chunk_key, c.source_hash, c.entity_fingerprint, "
        "c.embedding_model, c.vector_index, c.embedding_status, "
        "c.source_row_id, c.chunk_index "
        "FROM search_vector_chunks c "
        f"WHERE c.project_id = :project_id AND c.entity_id IN ({placeholders}) "
        "ORDER BY c.entity_id ASC, c.chunk_key ASC"
    )


async def fetch_prepare_window_existing_rows(
    repository: SearchRepositoryBase,
    session: AsyncSession,
    entity_ids: list[int],
) -> dict[int, list[VectorChunkState]]:
    """Fetch all persisted chunk state needed for one prepare window."""
    grouped_rows: dict[int, list[VectorChunkState]] = {entity_id: [] for entity_id in entity_ids}
    if not entity_ids:
        return grouped_rows

    placeholders, params = repository._prepare_window_entity_params(entity_ids)
    result = await session.execute(
        text(repository._prepare_window_existing_rows_sql(placeholders)), params
    )
    for row in result.mappings().all():
        grouped_rows.setdefault(int(row["entity_id"]), []).append(
            VectorChunkState(
                id=int(row["id"]),
                chunk_key=str(row["chunk_key"]),
                source_hash=str(row["source_hash"]),
                entity_fingerprint=str(row["entity_fingerprint"]),
                embedding_model=str(row["embedding_model"]),
                vector_index=str(row["vector_index"]),
                embedding_status=str(row["embedding_status"]),
                source_row_id=int(row["source_row_id"]),
                chunk_index=int(row["chunk_index"]),
                has_embedding=(
                    str(row["embedding_status"]) == "ready"
                    and str(row["vector_index"]) == repository._semantic_vector_index_name
                ),
            )
        )
    return grouped_rows


async def prepare_entity_vector_jobs_window(
    repository: SearchRepositoryBase,
    entity_ids: list[int],
) -> list[PreparedEntityVectorSync | BaseException]:
    """Prepare one entity window with batched reads and one write transaction."""
    if not entity_ids:
        return []

    try:
        async with db.scoped_session(repository.session_maker) as session:
            await repository._prepare_vector_session(session)
            source_rows_by_entity = await repository._fetch_prepare_window_source_rows(
                session, entity_ids
            )
            existing_rows_by_entity = await repository._fetch_prepare_window_existing_rows(
                session, entity_ids
            )
            projector_owned_entity_ids = (
                await repository._fetch_prepare_window_projector_owned_entity_ids(
                    session, entity_ids
                )
            )
    except Exception as exc:
        # Trigger: the shared read pass failed before we had entity-level diffs.
        # Why: once the window-level read session breaks, we cannot safely
        # distinguish one entity from another inside that window.
        # Outcome: every entity in the window gets the same failure object.
        return [exc for _ in entity_ids]

    prepared_by_index: dict[int, PreparedEntityVectorSync | BaseException] = {}
    mutation_plans: list[tuple[int, EntityVectorPreparePlan]] = []
    for index, entity_id in enumerate(entity_ids):
        try:
            planned = plan_entity_vector_jobs_prefetched(
                repository,
                entity_id=entity_id,
                source_rows=source_rows_by_entity.get(entity_id, []),
                existing_rows=existing_rows_by_entity.get(entity_id, []),
                projector_owned=entity_id in projector_owned_entity_ids,
            )
        except Exception as exc:
            prepared_by_index[index] = exc
            continue

        if isinstance(planned, PreparedEntityVectorSync):
            prepared_by_index[index] = planned
        else:
            mutation_plans.append((index, planned))

    if mutation_plans:
        try:
            # Trigger: every entity in this prepare window has already been
            # diffed against one shared read snapshot.
            # Why: opening and committing one transaction per entity adds a
            # Neon round-trip and repeated writer setup for the same window.
            # Outcome: apply the planned mutations in input order and commit
            # the whole window once; skip-only entities never enter the write.
            async with repository._prepare_entity_write_scope():
                async with db.scoped_session(repository.session_maker) as session:
                    await repository._prepare_vector_session(session)
                    await repository._lock_external_vector_write(session)
                    plans_to_apply = mutation_plans
                    if repository._replans_prepare_under_write_lock():
                        # Trigger: entity deletion, or a newer sync of the same entity,
                        # can finish after the shared read snapshot but before this
                        # prepare transaction gets the write lock.
                        # Why: applying that stale plan would recreate a manifest for
                        # an entity the delete just removed, or publish an obsolete
                        # chunk as ready next to the current one (#1734).
                        # Outcome: re-read and re-plan under the lock before making
                        # any manifest mutation.
                        mutation_entity_ids = [plan.entity_id for _index, plan in mutation_plans]
                        locked_source_rows = await repository._fetch_prepare_window_source_rows(
                            session,
                            mutation_entity_ids,
                        )
                        locked_existing_rows = await repository._fetch_prepare_window_existing_rows(
                            session,
                            mutation_entity_ids,
                        )
                        plans_to_apply = []
                        for index, original_plan in mutation_plans:
                            replanned = plan_entity_vector_jobs_prefetched(
                                repository,
                                entity_id=original_plan.entity_id,
                                source_rows=locked_source_rows.get(
                                    original_plan.entity_id,
                                    [],
                                ),
                                existing_rows=locked_existing_rows.get(
                                    original_plan.entity_id,
                                    [],
                                ),
                                projector_owned=(
                                    original_plan.entity_id in projector_owned_entity_ids
                                ),
                            )
                            if isinstance(replanned, PreparedEntityVectorSync):
                                prepared_by_index[index] = replanned
                            else:
                                plans_to_apply.append((index, replanned))

                    for index, plan in plans_to_apply:
                        prepared_by_index[index] = await apply_entity_vector_prepare_plan(
                            repository,
                            session,
                            plan,
                        )
                    await session.commit()

            for index, _plan in mutation_plans:
                prepared = prepared_by_index[index]
                if isinstance(prepared, PreparedEntityVectorSync):
                    try:
                        await repository._finalize_prepared_vector_deletions(prepared)
                    except Exception as exc:
                        prepared_by_index[index] = exc
        except Exception as exc:
            # The mutation plans share one transaction, so a failed write
            # invalidates every entity whose result depended on that commit.
            for index, _plan in mutation_plans:
                prepared_by_index[index] = exc

    return [prepared_by_index[index] for index in range(len(entity_ids))]


async def prepare_entity_vector_jobs(
    repository: SearchRepositoryBase,
    entity_id: int,
) -> PreparedEntityVectorSync:
    """Prepare chunk mutations and embedding jobs for one entity."""
    prepared_window = await repository._prepare_entity_vector_jobs_window([entity_id])
    prepared = prepared_window[0]
    if isinstance(prepared, BaseException):
        raise prepared
    return prepared


async def prepare_entity_vector_jobs_prefetched(
    repository: SearchRepositoryBase,
    *,
    entity_id: int,
    source_rows: list[Any],
    existing_rows: list[VectorChunkState],
) -> PreparedEntityVectorSync:
    """Prepare one entity using prefetched rows and its own write transaction."""
    planned = plan_entity_vector_jobs_prefetched(
        repository,
        entity_id=entity_id,
        source_rows=source_rows,
        existing_rows=existing_rows,
    )
    if isinstance(planned, PreparedEntityVectorSync):
        return planned

    async with repository._prepare_entity_write_scope():
        async with db.scoped_session(repository.session_maker) as session:
            await repository._prepare_vector_session(session)
            await repository._lock_external_vector_write(session)
            locked_plan = planned
            if repository._replans_prepare_under_write_lock():
                locked_source_rows = await repository._fetch_prepare_window_source_rows(
                    session,
                    [entity_id],
                )
                locked_existing_rows = await repository._fetch_prepare_window_existing_rows(
                    session,
                    [entity_id],
                )
                locked_plan = plan_entity_vector_jobs_prefetched(
                    repository,
                    entity_id=entity_id,
                    source_rows=locked_source_rows.get(entity_id, []),
                    existing_rows=locked_existing_rows.get(entity_id, []),
                )
                if isinstance(locked_plan, PreparedEntityVectorSync):
                    return locked_plan

            prepared = await apply_entity_vector_prepare_plan(
                repository,
                session,
                locked_plan,
            )
            await session.commit()
        await repository._finalize_prepared_vector_deletions(prepared)
        return prepared


def plan_entity_vector_jobs_prefetched(
    repository: SearchRepositoryBase,
    *,
    entity_id: int,
    source_rows: list[Any],
    existing_rows: list[VectorChunkState],
    projector_owned: bool = False,
) -> PreparedEntityVectorSync | EntityVectorPreparePlan:
    """Plan one entity from prefetched rows without opening a write transaction."""
    sync_start = time.perf_counter()
    prepare_start = sync_start
    source_rows_count = len(source_rows)

    def delete_entity_chunks() -> DeleteEntityVectorPreparePlan:
        """Plan cleanup for an entity without indexable semantic source rows."""
        return DeleteEntityVectorPreparePlan(
            entity_id=entity_id,
            sync_start=sync_start,
            prepare_start=prepare_start,
            source_rows_count=source_rows_count,
            expected_deletions=[
                StagedVectorDeletion(
                    row_id=row.id,
                    chunk_key=row.chunk_key,
                    source_hash=row.source_hash,
                    vector_index=row.vector_index,
                )
                for row in existing_rows
            ],
        )

    # Trigger: the Wiki projector wrote this entity's current accepted revision
    #   (a generated index.md or log.md).
    # Why: those pages are link lists and change logs that every projection
    #   rewrites; embedding them costs worker time and adds noise to semantic
    #   results. Their search rows and relations stay, because the graph uses
    #   their links. Only the vectors go.
    # Outcome: plan the same cleanup as an entity with no semantic source rows,
    #   so existing vectors are deleted and nothing is embedded, and report the
    #   entity as skipped.
    if projector_owned:
        return replace(delete_entity_chunks(), entity_skipped=True)

    if not source_rows:
        return delete_entity_chunks()

    chunk_records = repository._build_chunk_records(source_rows)
    built_chunk_records_count = len(chunk_records)
    if not chunk_records:
        return delete_entity_chunks()

    current_embedding_model = repository._embedding_model_key()
    current_vector_index = repository._semantic_vector_index_name
    existing_by_key = {row.chunk_key: row for row in existing_rows}
    incoming_chunk_keys = {record["chunk_key"] for record in chunk_records}
    stale_ids = [
        row.id for chunk_key, row in existing_by_key.items() if chunk_key not in incoming_chunk_keys
    ]
    stale_deletions = [
        StagedVectorDeletion(
            row_id=row.id,
            chunk_key=row.chunk_key,
            source_hash=row.source_hash,
            vector_index=row.vector_index,
        )
        for chunk_key, row in existing_by_key.items()
        if chunk_key not in incoming_chunk_keys
    ]
    orphan_ids = {row.id for row in existing_rows if not row.has_embedding}

    metadata_updates: list[ChunkMetadataUpdate] = []
    pending_records: list[VectorChunkRecord] = []
    skipped_chunks_count = 0
    for record in chunk_records:
        current = existing_by_key.get(record["chunk_key"])
        if current is None:
            pending_records.append(record)
            continue

        same_source_hash = current.source_hash == record["source_hash"]
        same_location = (
            current.source_row_id == record["source_row_id"]
            and current.chunk_index == record["chunk_index"]
        )
        same_embedding_model = current.embedding_model == current_embedding_model
        same_vector_index = current.vector_index in {"", current_vector_index}

        if (
            same_source_hash
            and current.id not in orphan_ids
            and same_embedding_model
            and same_vector_index
        ):
            # A sibling edit changes the note fingerprint but leaves this vector valid.
            if not same_location:
                metadata_updates.append(
                    ChunkMetadataUpdate(
                        row_id=current.id,
                        source_row_id=record["source_row_id"],
                        chunk_index=record["chunk_index"],
                    )
                )
            skipped_chunks_count += 1
            continue

        pending_records.append(record)

    if not pending_records and not metadata_updates and not stale_ids:
        prepare_seconds = time.perf_counter() - prepare_start
        return PreparedEntityVectorSync(
            entity_id=entity_id,
            sync_start=sync_start,
            source_rows_count=source_rows_count,
            embedding_jobs=[],
            chunks_total=built_chunk_records_count,
            chunks_skipped=built_chunk_records_count,
            entity_skipped=True,
            prepare_seconds=prepare_seconds,
        )

    shard_plan = repository._plan_entity_vector_shard(pending_records)
    repository._log_vector_shard_plan(entity_id=entity_id, shard_plan=shard_plan)

    # Trigger: oversized entities can still produce many changed chunks even
    # after the read side is batched.
    # Why: retain the existing shard cap so one entity cannot monopolize a sync run.
    # Outcome: batching removes read overhead without changing deferred semantics.
    scheduled_records = [
        record
        for record in sorted(pending_records, key=lambda record: record["chunk_key"])
        if record["chunk_key"] in shard_plan.scheduled_chunk_keys
    ]

    return UpsertEntityVectorPreparePlan(
        entity_id=entity_id,
        sync_start=sync_start,
        prepare_start=prepare_start,
        source_rows_count=source_rows_count,
        existing_by_key=existing_by_key,
        stale_ids=stale_ids,
        stale_deletions=stale_deletions,
        metadata_updates=metadata_updates,
        scheduled_records=scheduled_records,
        entity_fingerprint=repository._build_entity_fingerprint(chunk_records),
        embedding_model=current_embedding_model,
        chunks_total=built_chunk_records_count,
        chunks_skipped=skipped_chunks_count,
        shard_plan=shard_plan,
    )


async def apply_entity_vector_prepare_plan(
    repository: SearchRepositoryBase,
    session: AsyncSession,
    plan: EntityVectorPreparePlan,
) -> PreparedEntityVectorSync:
    """Apply one planned entity mutation inside the caller-owned transaction."""
    if isinstance(plan, DeleteEntityVectorPreparePlan):
        staged_deletions = await repository._delete_entity_chunks(
            session,
            plan.entity_id,
            expected_deletions=plan.expected_deletions,
        )
        return PreparedEntityVectorSync(
            entity_id=plan.entity_id,
            sync_start=plan.sync_start,
            source_rows_count=plan.source_rows_count,
            embedding_jobs=[],
            entity_skipped=plan.entity_skipped,
            prepare_seconds=time.perf_counter() - plan.prepare_start,
            delete_entity_vectors=True,
            staged_deletions=staged_deletions,
        )

    staged_deletions: list[StagedVectorDeletion] = []
    if plan.stale_ids:
        staged_deletions = await repository._delete_stale_chunks(
            session,
            plan.stale_ids,
            plan.entity_id,
            expected_deletions=plan.stale_deletions,
        )
    await apply_chunk_metadata_updates(
        repository,
        session,
        metadata_updates=plan.metadata_updates,
        entity_fingerprint=plan.entity_fingerprint,
        embedding_model=plan.embedding_model,
    )

    embedding_jobs: list[PendingEmbeddingJob] = []
    if plan.scheduled_records:
        embedding_jobs = await repository._upsert_scheduled_chunk_records(
            session,
            entity_id=plan.entity_id,
            scheduled_records=plan.scheduled_records,
            existing_by_key=plan.existing_by_key,
            entity_fingerprint=plan.entity_fingerprint,
            embedding_model=plan.embedding_model,
        )

    prepare_seconds = time.perf_counter() - plan.prepare_start
    return PreparedEntityVectorSync(
        entity_id=plan.entity_id,
        sync_start=plan.sync_start,
        source_rows_count=plan.source_rows_count,
        embedding_jobs=embedding_jobs,
        chunks_total=plan.chunks_total,
        chunks_skipped=plan.chunks_skipped,
        entity_complete=plan.shard_plan.entity_complete,
        oversized_entity=plan.shard_plan.oversized_entity,
        pending_jobs_total=plan.shard_plan.pending_jobs_total,
        shard_index=plan.shard_plan.shard_index,
        shard_count=plan.shard_plan.shard_count,
        remaining_jobs_after_shard=plan.shard_plan.remaining_jobs_after_shard,
        prepare_seconds=prepare_seconds,
        queue_start=time.perf_counter(),
        stale_chunk_ids=[deletion.row_id for deletion in staged_deletions],
        staged_deletions=staged_deletions,
    )


async def apply_chunk_metadata_updates(
    repository: SearchRepositoryBase,
    session: AsyncSession,
    *,
    metadata_updates: list[ChunkMetadataUpdate],
    entity_fingerprint: str,
    embedding_model: str,
) -> None:
    """Repair moved source pointers in bounded batches after a rewrite (#1786)."""
    timestamp_expr = repository._timestamp_now_expr()
    for start in range(0, len(metadata_updates), CHUNK_METADATA_UPDATE_BATCH_SIZE):
        batch = metadata_updates[start : start + CHUNK_METADATA_UPDATE_BATCH_SIZE]
        params: dict[str, object] = {
            "project_id": repository.project_id,
            "entity_fingerprint": entity_fingerprint,
            "embedding_model": embedding_model,
        }
        values: list[str] = []
        # The SQL template is built from integer enumerate() indices only.
        for index, update in enumerate(batch):
            params[f"id_{index}"] = update.row_id
            params[f"source_row_id_{index}"] = update.source_row_id
            params[f"chunk_index_{index}"] = update.chunk_index
            # Constraint: Postgres cannot infer bind types inside a bare VALUES list,
            # so each value is cast; SQLite accepts the same casts.
            values.append(
                f"(CAST(:id_{index} AS BIGINT), "
                f"CAST(:source_row_id_{index} AS INTEGER), "
                f"CAST(:chunk_index_{index} AS INTEGER))"
            )
        await session.execute(
            text(
                "WITH moved (id, source_row_id, chunk_index) AS "
                f"(VALUES {', '.join(values)}) "
                "UPDATE search_vector_chunks "
                "SET entity_fingerprint = :entity_fingerprint, "
                "embedding_model = :embedding_model, "
                "source_row_id = moved.source_row_id, "
                "chunk_index = moved.chunk_index, "
                f"updated_at = {timestamp_expr} "
                "FROM moved "
                "WHERE search_vector_chunks.id = moved.id "
                "AND search_vector_chunks.project_id = :project_id"
            ),
            params,
        )


async def upsert_scheduled_chunk_records(
    repository: SearchRepositoryBase,
    session: AsyncSession,
    *,
    entity_id: int,
    scheduled_records: list[VectorChunkRecord],
    existing_by_key: dict[str, VectorChunkState],
    entity_fingerprint: str,
    embedding_model: str,
) -> list[PendingEmbeddingJob]:
    """Upsert scheduled chunk rows and return embedding jobs."""
    repository._assert_manifest_vector_ownership(
        current.vector_index
        for record in scheduled_records
        if (current := existing_by_key.get(record["chunk_key"])) is not None
    )
    timestamp_expr = repository._timestamp_now_expr()
    embedding_jobs: list[PendingEmbeddingJob] = []
    for record in scheduled_records:
        current = existing_by_key.get(record["chunk_key"])
        if current:
            if (
                current.source_hash != record["source_hash"]
                or current.entity_fingerprint != entity_fingerprint
                or current.embedding_model != embedding_model
                or current.vector_index != repository._semantic_vector_index_name
                or not current.has_embedding
            ):
                await session.execute(
                    text(
                        "UPDATE search_vector_chunks "
                        "SET chunk_text = :chunk_text, source_hash = :source_hash, "
                        "source_type = :source_type, source_row_id = :source_row_id, "
                        "chunk_index = :chunk_index, "
                        "entity_fingerprint = :entity_fingerprint, "
                        "embedding_model = :embedding_model, "
                        "vector_index = :vector_index, "
                        "embedding_status = 'pending', "
                        f"updated_at = {timestamp_expr} "
                        "WHERE id = :id"
                    ),
                    {
                        "id": current.id,
                        "chunk_text": record["chunk_text"],
                        "source_hash": record["source_hash"],
                        "source_type": record["source_type"],
                        "source_row_id": record["source_row_id"],
                        "chunk_index": record["chunk_index"],
                        "entity_fingerprint": entity_fingerprint,
                        "embedding_model": embedding_model,
                        "vector_index": repository._semantic_vector_index_name,
                    },
                )
            embedding_jobs.append(
                PendingEmbeddingJob(
                    entity_id=entity_id,
                    chunk_row_id=current.id,
                    chunk_key=record["chunk_key"],
                    chunk_text=record["chunk_text"],
                    source_hash=record["source_hash"],
                )
            )
            continue

        inserted = await session.execute(
            text(
                "INSERT INTO search_vector_chunks ("
                "entity_id, project_id, chunk_key, chunk_text, source_hash, "
                "source_type, source_row_id, chunk_index, "
                "entity_fingerprint, embedding_model, updated_at"
                ", vector_index, embedding_status"
                ") VALUES ("
                ":entity_id, :project_id, :chunk_key, :chunk_text, :source_hash, "
                ":source_type, :source_row_id, :chunk_index, "
                ":entity_fingerprint, :embedding_model, "
                f"{timestamp_expr}, :vector_index, 'pending'"
                ") RETURNING id"
            ),
            {
                "entity_id": entity_id,
                "project_id": repository.project_id,
                "chunk_key": record["chunk_key"],
                "chunk_text": record["chunk_text"],
                "source_hash": record["source_hash"],
                "source_type": record["source_type"],
                "source_row_id": record["source_row_id"],
                "chunk_index": record["chunk_index"],
                "entity_fingerprint": entity_fingerprint,
                "embedding_model": embedding_model,
                "vector_index": repository._semantic_vector_index_name,
            },
        )
        embedding_jobs.append(
            PendingEmbeddingJob(
                entity_id=entity_id,
                chunk_row_id=int(inserted.scalar_one()),
                chunk_key=record["chunk_key"],
                chunk_text=record["chunk_text"],
                source_hash=record["source_hash"],
            )
        )
    return embedding_jobs


def failed_entity_ids_for_flush(
    error: BaseException, *, flush_jobs: Sequence[PendingEmbeddingJob]
) -> list[int]:
    """Return the entity IDs a failed flush should report as failed.

    Trigger: ``_flush_embedding_jobs`` raised for one queued flush.
    Why: an irreducible input breaks only the entity that owns it — the flush's other
    entities persisted their vectors before the raise — while a provider-wide failure
    breaks every job in the flush.
    Outcome: the caller fails exactly the entities the error belongs to.
    """
    if isinstance(error, SemanticEmbeddingIrreducibleInputError):
        return sorted(error.entity_ids)
    return sorted({job.entity_id for job in flush_jobs})


async def flush_embedding_jobs(
    repository: SearchRepositoryBase,
    flush_jobs: list[PendingEmbeddingJob],
    entity_runtime: dict[int, EntitySyncRuntime],
    synced_entity_ids: set[int],
) -> tuple[float, float]:
    """Embed and persist one queued flush chunk."""
    if not flush_jobs:
        return 0.0, 0.0
    assert repository._embedding_provider is not None

    embed_start = time.perf_counter()
    texts = [job.chunk_text for job in flush_jobs]
    isolated = await embed_texts_isolating_overflow(repository._embedding_provider, texts)
    embed_seconds = time.perf_counter() - embed_start

    # Trigger: an input was too long for the provider at every split.
    # Why: its manifest row must keep waiting for a smaller chunk, while the rest of the
    #      flush is already embeddable and must not be held back by it.
    # Outcome: only the embeddable jobs are written; the irreducible ones are reported
    #          to the caller below, attributed to the entities that own them.
    embeddable_jobs: list[PendingEmbeddingJob] = []
    embeddable_vectors: list[list[float]] = []
    irreducible_jobs: list[PendingEmbeddingJob] = []
    for job, vector in zip(flush_jobs, isolated.vectors, strict=True):
        if vector is None:
            irreducible_jobs.append(job)
        else:
            embeddable_jobs.append(job)
            embeddable_vectors.append(vector)

    write_start = time.perf_counter()
    persistence = await repository._persist_embeddings(embeddable_jobs, embeddable_vectors)
    write_seconds = time.perf_counter() - write_start

    expected_row_ids = {job.chunk_row_id for job in embeddable_jobs}
    classified_row_ids = persistence.persisted_row_ids | persistence.superseded_row_ids
    if classified_row_ids != expected_row_ids:
        raise RuntimeError("Embedding persistence did not classify every manifest row.")

    flush_size = len(flush_jobs)
    entity_job_counts: dict[int, int] = {}
    for job in embeddable_jobs:
        entity_job_counts[job.entity_id] = entity_job_counts.get(job.entity_id, 0) + 1
        if job.chunk_row_id in persistence.superseded_row_ids:
            runtime = entity_runtime.get(job.entity_id)
            if runtime is not None:
                runtime.superseded = True

    for entity_id, entity_job_count in entity_job_counts.items():
        runtime = entity_runtime.get(entity_id)
        if runtime is None:
            continue
        runtime.remaining_jobs -= entity_job_count

        # Attribute flush wall-clock to entities in proportion to rows written.
        flush_share = entity_job_count / flush_size
        runtime.embed_seconds += embed_seconds * flush_share
        runtime.write_seconds += write_seconds * flush_share

        if runtime.remaining_jobs <= 0 and runtime.entity_complete and not runtime.superseded:
            synced_entity_ids.add(entity_id)

    if irreducible_jobs:
        # Trigger: these inputs cannot fit the model however they are partitioned.
        # Why: their rows stay pending, so the flush did not complete and the caller's
        #      continue_on_error path must report their entities instead of claiming
        #      success. Neighbours persist first so they keep their vectors, and the
        #      error carries the owning entities so the caller fails only those.
        # Outcome: the run records the owning entities as failed plus a sample error, the
        #          flush's neighbours finalize, and the next index pass retries the rows.
        raise SemanticEmbeddingIrreducibleInputError(
            "Embedding provider rejected an input as too long at every split: "
            f"chunk_row_ids={sorted(job.chunk_row_id for job in irreducible_jobs)}",
            chunk_row_ids=[job.chunk_row_id for job in irreducible_jobs],
            entity_ids=sorted({job.entity_id for job in irreducible_jobs}),
        )

    return embed_seconds, write_seconds


def finalize_completed_entity_syncs(
    repository: SearchRepositoryBase,
    *,
    entity_runtime: dict[int, EntitySyncRuntime],
    synced_entity_ids: set[int],
    deferred_entity_ids: set[int],
    progress_callback: Callable[[int], None] | None = None,
) -> float:
    """Finalize completed entities and return cumulative queue wait seconds."""
    queue_wait_seconds_total = 0.0
    for entity_id, runtime in list(entity_runtime.items()):
        if runtime.remaining_jobs > 0:
            continue

        if runtime.entity_complete and not runtime.superseded:
            synced_entity_ids.add(entity_id)
        else:
            deferred_entity_ids.add(entity_id)
        completed_at = time.perf_counter()
        total_seconds = completed_at - runtime.sync_start
        # Trigger: queue wait should represent time spent behind shared flush
        # work after prepare finished.
        # Why: skip-only entities never entered that queue, and mixed batches
        # should only charge queue time to entities that actually waited.
        # Outcome: skip-only batches stay near zero while real contention remains visible.
        queue_wait_seconds = max(
            0.0,
            completed_at - runtime.queue_start - runtime.embed_seconds - runtime.write_seconds,
        )
        queue_wait_seconds_total += queue_wait_seconds
        repository._log_vector_sync_complete(
            entity_id=entity_id,
            total_seconds=total_seconds,
            prepare_seconds=runtime.prepare_seconds,
            queue_wait_seconds=queue_wait_seconds,
            embed_seconds=runtime.embed_seconds,
            write_seconds=runtime.write_seconds,
            source_rows_count=runtime.source_rows_count,
            chunks_total=runtime.chunks_total,
            chunks_skipped=runtime.chunks_skipped,
            embedding_jobs_count=runtime.embedding_jobs_count,
            entity_skipped=runtime.entity_skipped,
            entity_complete=runtime.entity_complete,
            oversized_entity=runtime.oversized_entity,
            pending_jobs_total=runtime.pending_jobs_total,
            shard_index=runtime.shard_index,
            shard_count=runtime.shard_count,
            remaining_jobs_after_shard=runtime.remaining_jobs_after_shard,
        )
        entity_runtime.pop(entity_id, None)
        if progress_callback is not None:
            progress_callback(entity_id)

    return queue_wait_seconds_total


def log_vector_sync_runtime_settings(
    repository: SearchRepositoryBase,
    *,
    backend_name: str,
    entities_total: int,
) -> None:
    """Log the resolved embedding runtime knobs before the first prepare window."""
    assert repository._embedding_provider is not None

    provider = repository._embedding_provider
    runtime_attrs = provider.runtime_log_attrs() if hasattr(provider, "runtime_log_attrs") else {}
    if runtime_attrs:
        logger.debug(
            "Vector batch runtime settings: project_id={project_id} backend={backend} "
            "entities_total={entities_total} provider={provider} model_name={model_name} "
            "dimensions={dimensions} sync_batch_size={sync_batch_size} "
            "{runtime_attrs}",
            project_id=repository.project_id,
            backend=backend_name,
            entities_total=entities_total,
            provider=type(provider).__name__,
            model_name=provider.model_name,
            dimensions=provider.dimensions,
            sync_batch_size=repository._semantic_embedding_sync_batch_size,
            runtime_attrs=" ".join(f"{key}={value}" for key, value in runtime_attrs.items()),
            **runtime_attrs,
        )
        return

    logger.debug(
        "Vector batch runtime settings: project_id={project_id} backend={backend} "
        "entities_total={entities_total} provider={provider} sync_batch_size={sync_batch_size}",
        project_id=repository.project_id,
        backend=backend_name,
        entities_total=entities_total,
        provider=type(provider).__name__,
        sync_batch_size=repository._semantic_embedding_sync_batch_size,
    )


def log_vector_sync_complete(
    repository: SearchRepositoryBase,
    *,
    entity_id: int,
    total_seconds: float,
    prepare_seconds: float,
    queue_wait_seconds: float,
    embed_seconds: float,
    write_seconds: float,
    source_rows_count: int,
    chunks_total: int,
    chunks_skipped: int,
    embedding_jobs_count: int,
    entity_skipped: bool,
    entity_complete: bool,
    oversized_entity: bool,
    pending_jobs_total: int,
    shard_index: int,
    shard_count: int,
    remaining_jobs_after_shard: int,
) -> None:
    """Log completion and slow-entity warnings with a consistent format."""
    if total_seconds > 10:
        logger.warning(
            "Vector sync slow entity: project_id={project_id} entity_id={entity_id} "
            "total_seconds={total_seconds:.3f} prepare_seconds={prepare_seconds:.3f} "
            "queue_wait_seconds={queue_wait_seconds:.3f} embed_seconds={embed_seconds:.3f} "
            "write_seconds={write_seconds:.3f} source_rows_count={source_rows_count} "
            "chunks_total={chunks_total} chunks_skipped={chunks_skipped} "
            "embedding_jobs_count={embedding_jobs_count} entity_skipped={entity_skipped} "
            "entity_complete={entity_complete} oversized_entity={oversized_entity} "
            "pending_jobs_total={pending_jobs_total} shard_index={shard_index} "
            "shard_count={shard_count} "
            "remaining_jobs_after_shard={remaining_jobs_after_shard}",
            project_id=repository.project_id,
            entity_id=entity_id,
            total_seconds=total_seconds,
            prepare_seconds=prepare_seconds,
            queue_wait_seconds=queue_wait_seconds,
            embed_seconds=embed_seconds,
            write_seconds=write_seconds,
            source_rows_count=source_rows_count,
            chunks_total=chunks_total,
            chunks_skipped=chunks_skipped,
            embedding_jobs_count=embedding_jobs_count,
            entity_skipped=entity_skipped,
            entity_complete=entity_complete,
            oversized_entity=oversized_entity,
            pending_jobs_total=pending_jobs_total,
            shard_index=shard_index,
            shard_count=shard_count,
            remaining_jobs_after_shard=remaining_jobs_after_shard,
        )
