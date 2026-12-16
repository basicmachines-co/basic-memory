"""Fixtures for V2 API tests."""

from collections.abc import Generator
from typing import Any, AsyncGenerator

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import AsyncClient, ASGITransport

from basic_memory.models import Project
from app_state_overrides import install_test_app_state, override_app_state_attribute


@pytest_asyncio.fixture
async def app(test_config, engine_factory, app_config) -> AsyncGenerator[FastAPI, None]:
    """Create FastAPI test application."""
    from basic_memory.api.app import app

    with install_test_app_state(app, app_config=app_config, engine_factory=engine_factory):
        yield app


@pytest_asyncio.fixture
async def client(app: FastAPI) -> AsyncGenerator[AsyncClient, None]:
    """Create client using ASGI transport - same as CLI will use."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


@pytest.fixture(autouse=True)
def vector_sync_scheduler_spy(app: FastAPI) -> Generator[list[dict[str, Any]], None, None]:
    """Capture scheduled vector sync work without executing it."""
    scheduled: list[dict[str, Any]] = []

    class VectorSyncSchedulerSpy:
        def schedule_entity_vector_sync(self, *, entity_id: int, project_id: int) -> None:
            scheduled.append({"entity_id": entity_id, "project_id": project_id})

    with override_app_state_attribute(
        app, "entity_vector_sync_scheduler_override", VectorSyncSchedulerSpy()
    ):
        yield scheduled


@pytest.fixture(autouse=True)
def relation_resolution_scheduler_spy(app: FastAPI) -> Generator[list[dict[str, Any]], None, None]:
    """Capture scheduled forward-reference resolution without executing it."""
    scheduled: list[dict[str, Any]] = []

    class RelationResolutionSchedulerSpy:
        def schedule_relation_resolution(self, *, project_id: int) -> None:
            scheduled.append({"project_id": project_id})

    with override_app_state_attribute(
        app, "relation_resolution_scheduler_override", RelationResolutionSchedulerSpy()
    ):
        yield scheduled


@pytest.fixture
def v2_project_url(test_project: Project) -> str:
    """Create a URL prefix for v2 project-scoped routes using project external_id.

    This helps tests generate the correct URL for v2 project-scoped routes
    which use external_id UUIDs instead of permalinks or integer IDs.
    """
    return f"/v2/projects/{test_project.external_id}"


@pytest.fixture
def v2_projects_url() -> str:
    """Base URL for v2 project management endpoints."""
    return "/v2/projects"
