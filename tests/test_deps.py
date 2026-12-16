"""Tests for dependency injection functions in the deps package."""

import inspect
import pathlib
import threading

import pytest
from fastapi import FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient

from basic_memory.config import ProjectConfig
from basic_memory.runtime.api_container import ApiContainer, resolve_container
from basic_memory.runtime import api_container as container_module
from basic_memory.deps import (
    AppConfigDep,
    ReadCacheDep,
    ValidatedProject,
    get_app_config,
    get_project_config_v2_external,
    get_read_cache,
    get_validated_project,
    validate_project_external_id,
)
from basic_memory.deps.services import (
    get_entity_vector_sync_scheduler,
    get_relation_resolution_scheduler,
)
from basic_memory.index.local_schedulers import LocalRelationResolutionScheduler
from basic_memory.models.project import Project
from basic_memory.repository.project_repository import ProjectRepository
from basic_memory.runtime.mode import resolve_runtime_mode


def _request_for(app: FastAPI) -> Request:
    return Request({"type": "http", "app": app})


def _anyio_worker_threads() -> list[threading.Thread]:
    return [
        thread
        for thread in threading.enumerate()
        if thread.name == "AnyIO worker thread" and thread.is_alive()
    ]


@pytest.mark.asyncio
async def test_get_app_config_reads_the_test_override(app_config):
    """A config installed for the test wins over the composition root.

    Why: tests mutate their config (upload limits, feature flags) and must reach
    the request without a dependency override; see tests/app_state_overrides.py.
    """
    app = FastAPI()
    app.state.app_config_override = app_config

    assert await get_app_config(_request_for(app)) is app_config


@pytest.mark.asyncio
async def test_get_app_config_reads_lifespan_container(app_config):
    """API requests get the config the lifespan stored on app.state."""
    app = FastAPI()
    app.state.container = ApiContainer(
        config=app_config, mode=resolve_runtime_mode(is_test_env=True)
    )

    assert await get_app_config(_request_for(app)) is app_config


@pytest.mark.asyncio
async def test_get_app_config_falls_back_to_composition_root(app_config, config_manager):
    """Requests without a lifespan (CLI/MCP local ASGI) resolve via the composition root."""
    app = FastAPI()

    resolved = await get_app_config(_request_for(app))

    # resolve_container() reads the config the config_manager fixture wrote to disk.
    assert resolved.default_project == app_config.default_project
    assert resolved.projects == app_config.projects


def test_resolve_container_prefers_installed_container(app_config, monkeypatch):
    """A lifespan-installed container wins over creating a fresh one."""
    installed = ApiContainer(config=app_config, mode=resolve_runtime_mode(is_test_env=True))
    monkeypatch.setattr(container_module, "_container", installed)

    assert resolve_container() is installed


@pytest.mark.asyncio
async def test_get_read_cache_reads_lifespan_container(app_config):
    """API requests preserve the container's absent cache backend."""
    app = FastAPI()
    app.state.container = ApiContainer(
        config=app_config,
        mode=resolve_runtime_mode(is_test_env=True),
    )

    assert await get_read_cache(_request_for(app)) is None


@pytest.mark.asyncio
async def test_get_read_cache_falls_back_to_composition_root(app_config, monkeypatch):
    """Off-lifespan requests preserve the composition root's absent cache backend."""
    app = FastAPI()
    installed = ApiContainer(
        config=app_config,
        mode=resolve_runtime_mode(is_test_env=True),
    )
    monkeypatch.setattr(container_module, "_container", installed)

    assert await get_read_cache(_request_for(app)) is None


@pytest.mark.asyncio
async def test_config_and_read_cache_deps_resolve_on_the_event_loop(app_config):
    """Neither provider may hop to anyio's worker pool to read an attribute (#1345).

    A sync FastAPI dependency runs on a non-daemon worker thread that anyio parks
    for reuse, so a one-shot CLI process then depends on that thread being stopped
    at loop exit. Resolving on the loop removes the dependency on that path.
    """
    app = FastAPI()
    app.state.container = ApiContainer(
        config=app_config, mode=resolve_runtime_mode(is_test_env=True)
    )

    @app.get("/probe")
    async def probe(config: AppConfigDep, read_cache: ReadCacheDep) -> dict[str, str | None]:
        return {"default_project": config.default_project, "read_cache": repr(read_cache)}

    workers_before = len(_anyio_worker_threads())

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/probe")

    assert response.status_code == 200
    assert response.json() == {"default_project": app_config.default_project, "read_cache": "None"}
    # Idle workers left by earlier tests may still be winding down, so only
    # growth is a regression.
    assert len(_anyio_worker_threads()) <= workers_before


@pytest.mark.asyncio
async def test_relation_resolution_scheduler_provider_reuses_search_service_for_vectors(
    test_project: Project,
    session_maker,
    entity_repository,
    relation_repository,
    search_service,
    app_config,
):
    """The write path's resolution pass re-embeds through the same search service."""
    scheduler = await get_relation_resolution_scheduler(
        request=_request_for(FastAPI()),
        project_external_id=str(test_project.external_id),
        session_maker=session_maker,
        entity_repository=entity_repository,
        relation_repository=relation_repository,
        search_service=search_service,
        app_config=app_config,
        read_cache=None,
    )

    assert isinstance(scheduler, LocalRelationResolutionScheduler)
    assert scheduler.vector_sync is search_service


@pytest.mark.asyncio
async def test_scheduler_providers_return_the_app_state_override(
    test_project: Project,
    session_maker,
    entity_repository,
    relation_repository,
    search_service,
    app_config,
):
    """The two scheduler providers honor a spy installed on app.state.

    Why: a test that installs a spy here keeps ``app.dependency_overrides`` empty,
    which is what stops FastAPI from rebuilding the Depends graph per request.
    """
    app = FastAPI()
    vector_sync_override = object()
    relation_resolution_override = object()
    app.state.entity_vector_sync_scheduler_override = vector_sync_override
    app.state.relation_resolution_scheduler_override = relation_resolution_override
    request = _request_for(app)
    project_external_id = str(test_project.external_id)

    assert (
        await get_entity_vector_sync_scheduler(
            request=request,
            project_external_id=project_external_id,
            search_service=search_service,
            app_config=app_config,
            read_cache=None,
        )
        is vector_sync_override
    )
    assert (
        await get_relation_resolution_scheduler(
            request=request,
            project_external_id=project_external_id,
            session_maker=session_maker,
            entity_repository=entity_repository,
            relation_repository=relation_repository,
            search_service=search_service,
            app_config=app_config,
            read_cache=None,
        )
        is relation_resolution_override
    )


@pytest.mark.asyncio
async def test_get_validated_project_success(
    project_repository: ProjectRepository, test_project: Project, session_maker
):
    """get_validated_project resolves the project's immutable scalars from the external UUID."""
    project = await get_validated_project(
        session_maker=session_maker,
        project_id=test_project.external_id,
        project_repository=project_repository,
    )

    assert project.id == test_project.id
    assert project.external_id == test_project.external_id
    assert project.name == test_project.name
    assert project.home == pathlib.Path(test_project.path)


@pytest.mark.asyncio
async def test_get_validated_project_not_found(
    project_repository: ProjectRepository, session_maker
):
    """get_validated_project raises HTTPException when no project matches."""
    fake_uuid = "00000000-0000-0000-0000-000000000000"
    with pytest.raises(HTTPException) as exc_info:
        await get_validated_project(
            session_maker=session_maker,
            project_id=fake_uuid,
            project_repository=project_repository,
        )

    assert exc_info.value.status_code == 404
    assert f"Project with external_id '{fake_uuid}' not found" in exc_info.value.detail


@pytest.mark.asyncio
async def test_validate_project_external_id_derives_from_validated_project(
    test_project: Project,
):
    """The path ID is derived from the already-resolved project, with no session of its own."""
    project = ValidatedProject(
        id=test_project.id,
        external_id=test_project.external_id,
        name=test_project.name,
        home=pathlib.Path(test_project.path),
    )

    assert await validate_project_external_id(project=project) == test_project.id


@pytest.mark.asyncio
async def test_get_project_config_v2_external_queries_nothing(test_project: Project):
    """The config derives from the resolved project and opens no session to read it again."""
    project = ValidatedProject(
        id=test_project.id,
        external_id=test_project.external_id,
        name=test_project.name,
        home=pathlib.Path(test_project.path),
    )

    config = await get_project_config_v2_external(project=project)

    assert config == ProjectConfig(name=test_project.name, home=pathlib.Path(test_project.path))
    # Trigger: this provider used to take a session maker and re-read the row by id.
    # Why: that second read is exactly the duplicate project SELECT this change removes.
    # Outcome: the signature proves it cannot query.
    assert list(inspect.signature(get_project_config_v2_external).parameters) == ["project"]
