"""Composition coverage for the configured project-index byte budget."""

from dataclasses import dataclass, replace
from unittest.mock import Mock

import pytest

from basic_memory.config import ConfigManager
from basic_memory.index.local_dependencies import LocalIndexProjectDependencies
from basic_memory.index.local_project import (
    LocalProjectIndexRuntimeFactory,
    run_local_project_index,
)
from basic_memory.runtime.jobs import (
    RuntimeIndexFileBatchJobRequest,
    RuntimeProjectIndexJobRequest,
)
from basic_memory.runtime.projects import ProjectRuntimeReference


class RuntimeFactoryEntityService:
    app_config = None

    async def resolve_permalink(self, *args: object, **kwargs: object) -> str:
        return "local"


@dataclass(slots=True)
class RecordingBatchEnqueuer:
    requests: list[RuntimeIndexFileBatchJobRequest]

    async def enqueue_index_file_batch(
        self,
        request: RuntimeIndexFileBatchJobRequest,
    ) -> None:
        self.requests.append(request)


def test_runtime_forwards_configured_byte_budget() -> None:
    dependencies = LocalIndexProjectDependencies(
        file_service=Mock(),
        file_indexer=Mock(),
        file_batch_indexer=Mock(),
        session_maker=Mock(),
        project_id=42,
        entity_repository=Mock(),
        relation_repository=Mock(),
        link_resolver=Mock(),
        search_service=Mock(),
        entity_service=RuntimeFactoryEntityService(),
        index_batch_max_bytes=1234,
    )

    runtime = LocalProjectIndexRuntimeFactory().runtime_from_dependencies(
        dependencies,
        project_external_id="project-external-id",
    )

    assert runtime.batch_max_bytes == 1234


@pytest.mark.asyncio
async def test_local_dependencies_carry_the_configured_byte_budget(test_project) -> None:
    dependencies = await LocalProjectIndexRuntimeFactory().dependencies_for_project(test_project)

    assert dependencies.index_batch_max_bytes == ConfigManager().config.index_batch_max_bytes


@pytest.mark.asyncio
async def test_local_project_index_bounds_batches_by_the_runtime_byte_budget(
    test_project, project_config
) -> None:
    (project_config.home / "a.md").write_bytes(b"x" * 30)
    (project_config.home / "b.md").write_bytes(b"x" * 40)
    (project_config.home / "c.md").write_bytes(b"x" * 50)
    enqueuer = RecordingBatchEnqueuer(requests=[])

    runtime = await LocalProjectIndexRuntimeFactory().runtime_for_project(test_project)
    result = await run_local_project_index(
        RuntimeProjectIndexJobRequest(
            project=ProjectRuntimeReference.from_project(test_project),
            embeddings=False,
        ),
        runtime=replace(
            runtime,
            batch_enqueuer=enqueuer,
            batch_size=10,
            batch_max_bytes=70,
        ),
    )

    assert [
        (request.target_paths(), request.batch_index, request.batch_count)
        for request in enqueuer.requests
    ] == [(("a.md", "b.md"), 0, 2), (("c.md",), 1, 2)]
    assert result.total_files == 3
    assert result.enqueued_batches == 2
