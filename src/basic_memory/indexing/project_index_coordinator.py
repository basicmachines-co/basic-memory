"""Storage-neutral project-index coordinator fan-out."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol, Self

from basic_memory.indexing.batching import plan_index_batch_ranges
from basic_memory.indexing.change_planning import ChangeReport
from basic_memory.indexing.embedding_index_planning import (
    DeferredEmbeddingTargetSource,
    EmbeddingBatchVectorSync,
    EmbeddingIndexBatchJobRequest,
    EmbeddingIndexTarget,
    run_embedding_index_batch,
)
from basic_memory.indexing.models import IndexFileBatchJobResult
from basic_memory.indexing.project_index_maintenance import (
    ProjectIndexMaintenanceRunner,
    ProjectIndexMovedEntitySearchRefresher,
    ProjectIndexVectorMaintenance,
)
from basic_memory.indexing.project_index_progress import ProjectIndexCompletion
from basic_memory.runtime.jobs import (
    RuntimeIndexFileBatchJobRequest,
    RuntimeJobId,
    RuntimeObservedIndexFile,
    RuntimeProjectIndexJobRequest,
)
from basic_memory.runtime.projects import ProjectRuntimeReference
from basic_memory.runtime.storage import (
    ProjectExternalId,
    ProjectId,
    ProjectName,
    ProjectPath,
    ProjectPermalink,
)


class ProjectIndexRequestSource(Protocol):
    """Minimal source shape for project-index requests."""

    @property
    def project_id(self) -> ProjectId: ...

    @property
    def project_external_id(self) -> ProjectExternalId: ...

    @property
    def project_name(self) -> ProjectName | None: ...

    @property
    def project_permalink(self) -> ProjectPermalink | None: ...

    @property
    def project_path(self) -> ProjectPath: ...

    @property
    def force_full(self) -> bool: ...

    @property
    def search(self) -> bool: ...

    @property
    def embeddings(self) -> bool: ...


class ProjectIndexObservedFileSource(Protocol):
    """Capability that lists the current storage objects eligible for indexing."""

    async def list_observed_index_files(self) -> tuple[RuntimeObservedIndexFile, ...]: ...


class ProjectIndexChangeDetector(Protocol):
    """Capability that compares observed storage files with indexed project state."""

    async def detect_all_changes(
        self,
        storage_files: Mapping[str, RuntimeObservedIndexFile],
    ) -> ChangeReport: ...


class ProjectIndexSearchRowRepairer(Protocol):
    """Capability that rebuilds search rows for entities that have none."""

    async def restore_missing_search_rows(self) -> tuple[EmbeddingIndexTarget, ...]:
        """Rebuild missing search projections; return the restored entity versions."""
        ...


class ProjectIndexWorkflowStarter(Protocol):
    """Capability that starts product-visible project-index workflow progress."""

    async def start_project_index_workflow(
        self,
        request: ProjectIndexRequest,
        *,
        total_files: int,
        batch_count: int,
        batch_size: int,
        coordinator_job_id: RuntimeJobId | None,
    ) -> ProjectIndexCompletion | None: ...


class ProjectIndexBatchEnqueuer(Protocol):
    """Capability that queues one child file-index batch request."""

    async def enqueue_index_file_batch(
        self,
        request: RuntimeIndexFileBatchJobRequest,
    ) -> IndexFileBatchJobResult | None: ...


class ProjectIndexFanoutFailureRecorder(Protocol):
    """Capability that records a project-index fan-out failure.

    Adapters that persist failures against a durable workflow carry that
    workflow identity themselves; the coordinator only reports what failed.
    """

    async def record_project_index_fanout_failure(
        self,
        *,
        error_message: str,
        progress: str,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class ProjectIndexRequest:
    """Project-index target identity and mode flags."""

    project: ProjectRuntimeReference
    force_full: bool
    search: bool
    embeddings: bool

    @classmethod
    def from_source(cls, source: ProjectIndexRequestSource) -> Self:
        """Build a project-index request from queue payloads or boundary models."""
        project_external_id = str(source.project_external_id).strip()
        if not project_external_id:
            raise ValueError(f"Project {source.project_id} is missing external_id")

        project_path = str(source.project_path).strip()
        if not project_path:
            raise ValueError(f"Project {source.project_id} is missing path")

        project_name = str(source.project_name).strip() if source.project_name else None
        project_permalink = (
            str(source.project_permalink).strip() if source.project_permalink else None
        )
        return cls(
            project=ProjectRuntimeReference(
                project_id=source.project_id,
                project_external_id=project_external_id,
                project_name=project_name,
                project_permalink=project_permalink,
                project_path=project_path,
            ),
            force_full=source.force_full,
            search=source.search,
            embeddings=source.embeddings,
        )

    def workflow_payload_metadata(self) -> dict[str, object]:
        """Serialize to the existing workflow metadata payload shape."""
        return {
            **self.project.workflow_metadata(),
            "force_full": self.force_full,
            "search": self.search,
            "embeddings": self.embeddings,
        }


@dataclass(frozen=True, slots=True)
class ProjectIndexBatchJobPlan:
    """Portable project-index child batch job requests."""

    total_files: int
    batch_count: int
    batch_requests: tuple[RuntimeIndexFileBatchJobRequest, ...]


@dataclass(frozen=True, slots=True)
class ProjectIndexCoordinatorResult:
    """Summary of one project-index coordinator fan-out run."""

    total_files: int
    enqueued_files: int
    enqueued_batches: int
    deleted_files: int
    moved_files: int = 0
    restored_search_entities: int = 0
    relation_cleanup_entity_ids: frozenset[int] = frozenset()
    batch_results: tuple[IndexFileBatchJobResult, ...] = ()
    completion: ProjectIndexCompletion | None = None

    @property
    def indexed_bytes(self) -> int:
        """Stored bytes indexed by batches this run executed inline.

        Queued batches run as their own jobs and report their own bytes.
        """
        return sum(batch_result.indexed_bytes for batch_result in self.batch_results)


def build_project_index_batch_job_plan(
    *,
    request: ProjectIndexRequest,
    observed_files: Sequence[RuntimeObservedIndexFile],
    batch_size: int,
    batch_max_bytes: int | None = None,
) -> ProjectIndexBatchJobPlan:
    """Build runtime child job requests for one project-index fan-out.

    ``batch_size`` caps the files per batch and ``batch_max_bytes`` caps their
    observed total; ``None`` keeps the count-only plan older and Cloud callers
    expect. The caller's file order is preserved, a file whose observed size is
    unknown costs no bytes, and one file over the budget runs as a batch alone.
    """
    if batch_size <= 0:
        raise ValueError("batch_size must be greater than zero")

    batch_ranges = plan_index_batch_ranges(
        [observed_file.size for observed_file in observed_files],
        max_files=batch_size,
        max_bytes=batch_max_bytes,
    )
    batches = tuple(
        tuple(observed_files[batch_range.start : batch_range.stop]) for batch_range in batch_ranges
    )
    batch_count = len(batches)
    batch_requests = tuple(
        RuntimeIndexFileBatchJobRequest(
            project=request.project,
            batch_index=batch_index,
            batch_count=batch_count,
            file_paths=tuple(target.path for target in batch_targets),
            observed_files=batch_targets,
            index_embeddings=request.embeddings,
            force_full=request.force_full,
        )
        for batch_index, batch_targets in enumerate(batches)
    )
    return ProjectIndexBatchJobPlan(
        total_files=len(observed_files),
        batch_count=batch_count,
        batch_requests=batch_requests,
    )


def project_index_storage_files_from_observed(
    observed_files: Sequence[RuntimeObservedIndexFile],
) -> dict[str, RuntimeObservedIndexFile]:
    """Map observed files by project-relative path for change detection."""
    return {observed_file.path: observed_file for observed_file in observed_files}


def select_project_index_target_files(
    *,
    observed_files: Sequence[RuntimeObservedIndexFile],
    change_report: ChangeReport,
    force_full: bool,
) -> tuple[RuntimeObservedIndexFile, ...]:
    """Select observed files that should be submitted to file-index batches."""
    if force_full:
        return tuple(observed_files)

    target_paths = set(change_report.new_files) | set(change_report.modified_files)
    return tuple(
        observed_file for observed_file in observed_files if observed_file.path in target_paths
    )


async def run_project_index_coordinator(
    request: RuntimeProjectIndexJobRequest,
    *,
    coordinator_job_id: RuntimeJobId | None,
    observed_file_source: ProjectIndexObservedFileSource,
    change_detector: ProjectIndexChangeDetector,
    maintenance_runner: ProjectIndexMaintenanceRunner,
    moved_entity_search_refresher: ProjectIndexMovedEntitySearchRefresher,
    workflow_starter: ProjectIndexWorkflowStarter | None,
    batch_enqueuer: ProjectIndexBatchEnqueuer,
    fanout_failure_recorder: ProjectIndexFanoutFailureRecorder | None,
    batch_size: int,
    batch_max_bytes: int | None = None,
    embedding_vector_sync: EmbeddingBatchVectorSync | None = None,
    deferred_embedding_targets: DeferredEmbeddingTargetSource | None = None,
    search_row_repairer: ProjectIndexSearchRowRepairer | None = None,
) -> ProjectIndexCoordinatorResult:
    """Run the storage-neutral project-index coordinator fan-out."""
    if not request.search:
        raise ValueError("index_project currently requires search=True")

    observed_files = await observed_file_source.list_observed_index_files()
    change_report = await change_detector.detect_all_changes(
        project_index_storage_files_from_observed(observed_files)
    )
    move_run = await maintenance_runner.run_move_batches(
        moved_files=change_report.moved_files,
        batch_size=batch_size,
    )
    moved_entity_ids_to_refresh = move_run.moved_entity_ids | move_run.relation_cleanup_entity_ids
    if moved_entity_ids_to_refresh:
        await moved_entity_search_refresher.refresh_moved_entities(
            sorted(moved_entity_ids_to_refresh)
        )
    delete_run = await maintenance_runner.run_delete_batches(
        deleted_paths=change_report.deleted_files,
        batch_size=batch_size,
    )
    # A deleted entity has no path for change detection or a later file job.
    # Sweep once before fan-out, including when the project is now empty (#2373).
    if (
        request.force_full
        and request.embeddings
        and isinstance(maintenance_runner, ProjectIndexVectorMaintenance)
    ):
        await maintenance_runner.delete_stale_vector_rows()

    index_request = ProjectIndexRequest(
        project=request.project,
        force_full=request.force_full,
        search=request.search,
        embeddings=request.embeddings,
    )
    batch_plan = build_project_index_batch_job_plan(
        request=index_request,
        observed_files=select_project_index_target_files(
            observed_files=observed_files,
            change_report=change_report,
            force_full=request.force_full,
        ),
        batch_size=batch_size,
        batch_max_bytes=batch_max_bytes,
    )
    completion = None
    if workflow_starter is not None:
        completion = await workflow_starter.start_project_index_workflow(
            index_request,
            total_files=batch_plan.total_files,
            batch_count=batch_plan.batch_count,
            batch_size=batch_size,
            coordinator_job_id=coordinator_job_id,
        )

    enqueued_files = 0
    enqueued_batches = 0
    batch_results: list[IndexFileBatchJobResult] = []
    try:
        for runtime_request in batch_plan.batch_requests:
            batch_result = await batch_enqueuer.enqueue_index_file_batch(runtime_request)
            if batch_result is not None:
                batch_results.append(batch_result)
            enqueued_batches += 1
            enqueued_files += len(runtime_request.target_paths())
    except Exception as exc:
        if fanout_failure_recorder is not None:
            await fanout_failure_recorder.record_project_index_fanout_failure(
                error_message=(
                    "Failed to enqueue project index batch jobs after "
                    f"{enqueued_files}/{batch_plan.total_files} files: {exc}"
                ),
                progress="fan-out failed",
            )
        raise

    # Trigger: an entity still has no search rows after this pass's file batches.
    # Why: change detection compares checksums only, so an unchanged file whose
    #   rows were dropped (a migration that recreated search_index, a lost
    #   refresh) never reaches a batch, and with no rows it has no vectors (#1826).
    # Outcome: rebuild those projections now, after the batches so only entities
    #   that stayed broken are touched, and embed them with this pass's targets.
    restored_search_targets = (
        await search_row_repairer.restore_missing_search_rows()
        if search_row_repairer is not None
        else ()
    )

    await sync_project_index_vector_targets(
        request=request,
        batch_results=batch_results,
        embedding_vector_sync=embedding_vector_sync,
        deferred_embedding_targets=deferred_embedding_targets,
        extra_vector_targets=restored_search_targets,
    )

    return ProjectIndexCoordinatorResult(
        total_files=len(observed_files),
        enqueued_files=enqueued_files,
        enqueued_batches=enqueued_batches,
        deleted_files=delete_run.total_deleted_entities,
        moved_files=move_run.total_updated_files,
        restored_search_entities=len(restored_search_targets),
        relation_cleanup_entity_ids=(
            move_run.relation_cleanup_entity_ids | delete_run.relation_cleanup_entity_ids
        ),
        batch_results=tuple(batch_results),
        completion=completion,
    )


async def sync_project_index_vector_targets(
    *,
    request: RuntimeProjectIndexJobRequest,
    batch_results: Sequence[IndexFileBatchJobResult],
    embedding_vector_sync: EmbeddingBatchVectorSync | None,
    deferred_embedding_targets: DeferredEmbeddingTargetSource | None = None,
    extra_vector_targets: Sequence[EmbeddingIndexTarget] = (),
) -> None:
    """Refresh vectors produced by inline project-index batch execution.

    Entities a previous pass left unfinished ride along with this pass's
    changed files, so an oversized note keeps advancing one shard per pass
    until it is fully embedded and its marker clears. ``extra_vector_targets``
    carries entities the pass touched outside a file batch, such as restored
    search projections.
    """
    if not request.embeddings or embedding_vector_sync is None:
        return

    # Trigger: the runtime can list entities whose last vector sync deferred shards.
    # Why: an unchanged note produces no file-index target, so without this its
    # remaining shards wait for an edit or a manual `bm reindex` (#1605).
    # Outcome: those entities join the batch; the planner dedupes any entity that
    # is also a changed-file target, and completion clears the marker.
    deferred_targets = (
        await deferred_embedding_targets.list_deferred_embedding_targets()
        if deferred_embedding_targets is not None
        else ()
    )
    vector_targets = (
        *(target for batch_result in batch_results for target in batch_result.vector_targets),
        *extra_vector_targets,
        *deferred_targets,
    )
    if not vector_targets:
        return

    await run_embedding_index_batch(
        EmbeddingIndexBatchJobRequest(
            project_id=request.project.project_id,
            project_path=request.project.project_path,
            entities=vector_targets,
        ),
        vector_sync=embedding_vector_sync,
    )
