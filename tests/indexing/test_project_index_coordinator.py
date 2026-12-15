"""Tests for the storage-neutral project-index coordinator fan-out."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

import pytest

from basic_memory.indexing.change_planning import ChangeReport
from basic_memory.indexing.embedding_index_planning import EmbeddingIndexTarget
from basic_memory.indexing.models import (
    IndexFileBatchJobResult,
    IndexFileJobResult,
    IndexFileJobStatus,
)
from basic_memory.indexing.project_index_coordinator import (
    ProjectIndexBatchJobPlan,
    ProjectIndexRequest,
    build_project_index_batch_job_plan,
    run_project_index_coordinator,
)
from basic_memory.indexing.project_index_maintenance import (
    ProjectIndexDeleteRun,
    ProjectIndexMoveRun,
)
from basic_memory.runtime.jobs import (
    RuntimeIndexFileBatchJobRequest,
    RuntimeObservedIndexFile,
    RuntimeProjectIndexJobRequest,
)
from basic_memory.runtime.projects import ProjectRuntimeReference
from basic_memory.runtime.vector_sync import VectorSyncBatchResult


@dataclass(frozen=True, slots=True)
class ProjectIndexSource:
    project_id: int
    project_external_id: str
    project_name: str | None
    project_permalink: str | None
    project_path: str
    force_full: bool
    search: bool
    embeddings: bool


@dataclass(slots=True)
class StaticObservedFileSource:
    observed_files: tuple[RuntimeObservedIndexFile, ...]

    async def list_observed_index_files(self) -> tuple[RuntimeObservedIndexFile, ...]:
        return self.observed_files


@dataclass(slots=True)
class StaticChangeDetector:
    change_report: ChangeReport

    async def detect_all_changes(
        self,
        storage_files: Mapping[str, RuntimeObservedIndexFile],
    ) -> ChangeReport:
        return self.change_report


@dataclass(slots=True)
class EmptyProjectIndexMaintenanceRunner:
    async def run_move_batches(
        self,
        *,
        moved_files: Mapping[str, str],
        batch_size: int,
    ) -> ProjectIndexMoveRun:
        return ProjectIndexMoveRun(
            total_moves=len(moved_files),
            total_updated_files=0,
            records=(),
        )

    async def run_delete_batches(
        self,
        *,
        deleted_paths: Sequence[str],
        batch_size: int,
    ) -> ProjectIndexDeleteRun:
        return ProjectIndexDeleteRun(
            total_deletes=len(deleted_paths),
            total_deleted_entities=0,
            relation_cleanup_entity_ids=frozenset(),
            records=(),
        )


@dataclass(slots=True)
class RecordingMovedEntitySearchRefresher:
    refreshed_entity_ids: list[list[int]] = field(default_factory=list)

    async def refresh_moved_entities(self, entity_ids: Sequence[int]) -> None:
        self.refreshed_entity_ids.append(list(entity_ids))


@dataclass(slots=True)
class StaticProjectIndexBatchEnqueuer:
    result: IndexFileBatchJobResult
    requests: list[RuntimeIndexFileBatchJobRequest] = field(default_factory=list)

    async def enqueue_index_file_batch(
        self,
        request: RuntimeIndexFileBatchJobRequest,
    ) -> IndexFileBatchJobResult:
        self.requests.append(request)
        return self.result


@dataclass(slots=True)
class RecordingEmbeddingVectorSync:
    entity_batches: list[list[int]] = field(default_factory=list)

    async def sync_entity_vectors_batch(
        self,
        entity_ids: list[int],
    ) -> VectorSyncBatchResult:
        self.entity_batches.append(entity_ids)
        return VectorSyncBatchResult(
            entities_total=len(entity_ids),
            entities_synced=len(entity_ids),
            entities_failed=0,
        )


def test_project_index_request_serializes_existing_payload_metadata() -> None:
    request = ProjectIndexRequest.from_source(
        ProjectIndexSource(
            project_id=42,
            project_external_id="external-project",
            project_name="Project Name",
            project_permalink="project-name",
            project_path="project",
            force_full=True,
            search=True,
            embeddings=False,
        )
    )

    assert request.workflow_payload_metadata() == {
        "project_id": 42,
        "project_external_id": "external-project",
        "project_name": "Project Name",
        "project_permalink": "project-name",
        "project_path": "project",
        "force_full": True,
        "search": True,
        "embeddings": False,
    }


def test_project_index_batch_job_plan_builds_runtime_batch_requests() -> None:
    request = ProjectIndexRequest.from_source(
        ProjectIndexSource(
            project_id=42,
            project_external_id="external-project",
            project_name="Project Name",
            project_permalink="project-name",
            project_path="project",
            force_full=False,
            search=True,
            embeddings=False,
        )
    )
    observed_files = (
        RuntimeObservedIndexFile(path="notes/a.md", checksum="a", size=10),
        RuntimeObservedIndexFile(path="notes/b.txt", checksum="b", size=20),
        RuntimeObservedIndexFile(path="notes/c.md", checksum="c", size=30),
    )

    plan = build_project_index_batch_job_plan(
        request=request,
        observed_files=observed_files,
        batch_size=2,
    )

    assert plan == ProjectIndexBatchJobPlan(
        total_files=3,
        batch_count=2,
        batch_requests=(
            RuntimeIndexFileBatchJobRequest(
                project=request.project,
                batch_index=0,
                batch_count=2,
                file_paths=("notes/a.md", "notes/b.txt"),
                observed_files=observed_files[:2],
                index_embeddings=False,
            ),
            RuntimeIndexFileBatchJobRequest(
                project=request.project,
                batch_index=1,
                batch_count=2,
                file_paths=("notes/c.md",),
                observed_files=observed_files[2:],
                index_embeddings=False,
            ),
        ),
    )


def batch_plan_request() -> ProjectIndexRequest:
    return ProjectIndexRequest.from_source(
        ProjectIndexSource(
            project_id=42,
            project_external_id="external-project",
            project_name="Project Name",
            project_permalink="project-name",
            project_path="project",
            force_full=False,
            search=True,
            embeddings=False,
        )
    )


def plan_summary(
    plan: ProjectIndexBatchJobPlan,
) -> tuple[int, int, list[tuple[tuple[str, ...], tuple[RuntimeObservedIndexFile, ...], int, int]]]:
    """Flatten a plan so count, numbering, paths and observed metadata are all asserted."""
    return (
        plan.total_files,
        plan.batch_count,
        [
            (
                request.file_paths,
                request.observed_files,
                request.batch_index,
                request.batch_count,
            )
            for request in plan.batch_requests
        ],
    )


def test_project_index_batch_job_plan_groups_by_byte_budget() -> None:
    observed_files = (
        RuntimeObservedIndexFile(path="notes/a.md", checksum="a", size=10),
        RuntimeObservedIndexFile(path="notes/b.md", checksum="b", size=10),
        RuntimeObservedIndexFile(path="notes/c.md", checksum="c", size=10),
    )

    plan = build_project_index_batch_job_plan(
        request=batch_plan_request(),
        observed_files=observed_files,
        batch_size=10,
        batch_max_bytes=25,
    )

    assert plan_summary(plan) == (
        3,
        2,
        [
            (("notes/a.md", "notes/b.md"), observed_files[:2], 0, 2),
            (("notes/c.md",), observed_files[2:], 1, 2),
        ],
    )


def test_project_index_batch_job_plan_fills_an_exact_byte_boundary() -> None:
    observed_files = (
        RuntimeObservedIndexFile(path="notes/a.md", checksum="a", size=10),
        RuntimeObservedIndexFile(path="notes/b.md", checksum="b", size=15),
        RuntimeObservedIndexFile(path="notes/c.md", checksum="c", size=1),
    )

    plan = build_project_index_batch_job_plan(
        request=batch_plan_request(),
        observed_files=observed_files,
        batch_size=10,
        batch_max_bytes=25,
    )

    assert plan_summary(plan) == (
        3,
        2,
        [
            (("notes/a.md", "notes/b.md"), observed_files[:2], 0, 2),
            (("notes/c.md",), observed_files[2:], 1, 2),
        ],
    )


def test_project_index_batch_job_plan_runs_an_oversized_file_alone() -> None:
    observed_files = (
        RuntimeObservedIndexFile(path="notes/a.md", checksum="a", size=10),
        RuntimeObservedIndexFile(path="notes/b.md", checksum="b", size=100),
        RuntimeObservedIndexFile(path="notes/c.md", checksum="c", size=10),
    )

    plan = build_project_index_batch_job_plan(
        request=batch_plan_request(),
        observed_files=observed_files,
        batch_size=10,
        batch_max_bytes=25,
    )

    assert plan_summary(plan) == (
        3,
        3,
        [
            (("notes/a.md",), observed_files[:1], 0, 3),
            (("notes/b.md",), observed_files[1:2], 1, 3),
            (("notes/c.md",), observed_files[2:], 2, 3),
        ],
    )


def test_project_index_batch_job_plan_keeps_unknown_sizes_and_never_drops_files() -> None:
    observed_files = (
        RuntimeObservedIndexFile(path="notes/a.md", checksum="a", size=None),
        RuntimeObservedIndexFile(path="notes/b.md", checksum="b", size=10),
        RuntimeObservedIndexFile(path="notes/c.md", checksum="c", size=None),
    )

    plan = build_project_index_batch_job_plan(
        request=batch_plan_request(),
        observed_files=observed_files,
        batch_size=10,
        batch_max_bytes=25,
    )

    # An unknown size costs no bytes, so it neither splits a batch nor disappears.
    assert plan_summary(plan) == (
        3,
        1,
        [
            (
                ("notes/a.md", "notes/b.md", "notes/c.md"),
                observed_files,
                0,
                1,
            ),
        ],
    )


def test_project_index_batch_job_plan_count_bound_still_applies_under_a_huge_budget() -> None:
    observed_files = (
        RuntimeObservedIndexFile(path="notes/a.md", checksum="a", size=10),
        RuntimeObservedIndexFile(path="notes/b.md", checksum="b", size=10),
        RuntimeObservedIndexFile(path="notes/c.md", checksum="c", size=10),
    )

    plan = build_project_index_batch_job_plan(
        request=batch_plan_request(),
        observed_files=observed_files,
        batch_size=2,
        batch_max_bytes=8 * 1024 * 1024,
    )

    assert plan_summary(plan) == (
        3,
        2,
        [
            (("notes/a.md", "notes/b.md"), observed_files[:2], 0, 2),
            (("notes/c.md",), observed_files[2:], 1, 2),
        ],
    )


def test_project_index_batch_job_plan_with_no_observed_files_is_empty() -> None:
    plan = build_project_index_batch_job_plan(
        request=batch_plan_request(),
        observed_files=(),
        batch_size=10,
        batch_max_bytes=25,
    )

    assert plan_summary(plan) == (0, 0, [])


def test_project_index_batch_job_plan_rejects_a_non_positive_byte_budget() -> None:
    with pytest.raises(ValueError, match="max_bytes must be greater than zero"):
        build_project_index_batch_job_plan(
            request=batch_plan_request(),
            observed_files=(RuntimeObservedIndexFile(path="notes/a.md", size=10),),
            batch_size=10,
            batch_max_bytes=0,
        )


@pytest.mark.asyncio
async def test_project_index_coordinator_syncs_inline_vector_targets() -> None:
    batch_result = IndexFileBatchJobResult(
        total_files=2,
        processed_files=2,
        missing_files=0,
        failed_files=0,
        file_results=(
            IndexFileJobResult(
                status=IndexFileJobStatus.processed,
                reason="file indexed: notes/a.md",
                entity_id=42,
                entity_checksum="checksum-a",
            ),
            IndexFileJobResult(
                status=IndexFileJobStatus.processed,
                reason="file indexed: notes/b.md",
                entity_id=43,
                entity_checksum="checksum-b",
            ),
        ),
        vector_targets=(
            EmbeddingIndexTarget(entity_id=42, entity_checksum="checksum-a"),
            EmbeddingIndexTarget(entity_id=42, entity_checksum="checksum-a"),
            EmbeddingIndexTarget(entity_id=43, entity_checksum="checksum-b"),
        ),
    )
    batch_enqueuer = StaticProjectIndexBatchEnqueuer(batch_result)
    vector_sync = RecordingEmbeddingVectorSync()

    result = await run_project_index_coordinator(
        RuntimeProjectIndexJobRequest(
            project=ProjectRuntimeReference(
                project_id=7,
                project_external_id="external-project",
                project_path="/tmp/project",
                project_name="Project Name",
                project_permalink="project-name",
            ),
            force_full=False,
            search=True,
            embeddings=True,
        ),
        coordinator_job_id=None,
        observed_file_source=StaticObservedFileSource(
            observed_files=(
                RuntimeObservedIndexFile(path="notes/a.md", checksum="checksum-a", size=10),
                RuntimeObservedIndexFile(path="notes/b.md", checksum="checksum-b", size=20),
            )
        ),
        change_detector=StaticChangeDetector(ChangeReport(new_files=["notes/a.md", "notes/b.md"])),
        maintenance_runner=EmptyProjectIndexMaintenanceRunner(),
        moved_entity_search_refresher=RecordingMovedEntitySearchRefresher(),
        workflow_starter=None,
        batch_enqueuer=batch_enqueuer,
        fanout_failure_recorder=None,
        batch_size=10,
        embedding_vector_sync=vector_sync,
    )

    assert vector_sync.entity_batches == [[42, 43]]
    assert result.batch_results == (batch_result,)
