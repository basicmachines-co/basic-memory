"""A v2 request reads the project row once, and its config derives from that read.

A v2 request that needs both the internal project ID and the project config used
to read the project row twice: once in the path dependency and once more in the
config dependency. These tests count the SQL the real app sends through its own
dependency graph (no ``dependency_overrides``, no mocks), so a second project
read is visible as a regression instead of a slow-path surprise.

The project HOME matters as much as the count: each request must see its own
project's config, sequentially and concurrently, because the file service reads
notes under ``project_config.home``.

Each expected count below is one validated-project read plus the route's own
project reads, which this change leaves alone. The baseline with the old
dependencies was one higher wherever config is consumed:

- resource GET: 1 validated + 1 hot read view
  (``load_note_content_read_view_with_default_repositories``) = 2 (was 3);
- accepted-note PUT: 1 validated + 1 accept-transaction lookup
  (``load_accepted_note_mutation_project``, before the note lock) = 2 (was 3);
- QUERY placement: 1 validated + 1 route ``get_by_id`` for the permalink = 2
  (was 3);
- graph: 1 validated only = 1 (unchanged control).
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.models import Project
from basic_memory.models.knowledge import Entity
from basic_memory.repository import EntityRepository
from basic_memory.repository.project_repository import ProjectRepository

# The only table this change is about. Statements are matched on the FROM clause
# so the assertion holds for both SQLite and Postgres rendering.
PROJECT_FROM = "FROM project"


class RecordedStatements:
    """Every statement and pool checkout one engine sees inside the block."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine.sync_engine
        self.statements: list[str] = []
        self.checkouts = 0

    def _record_statement(self, _conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        self.statements.append(statement)

    def _record_checkout(self, *_args: Any) -> None:
        self.checkouts += 1

    @property
    def project_selects(self) -> int:
        return sum(1 for statement in self.statements if PROJECT_FROM in statement)


@contextmanager
def recorded(engine: AsyncEngine) -> Iterator[RecordedStatements]:
    """Record project SELECTs and connection checkouts while the block runs."""
    recording = RecordedStatements(engine)
    event.listen(recording._engine, "before_cursor_execute", recording._record_statement)
    event.listen(recording._engine, "checkout", recording._record_checkout)
    try:
        yield recording
    finally:
        event.remove(recording._engine, "before_cursor_execute", recording._record_statement)
        event.remove(recording._engine, "checkout", recording._record_checkout)


async def seed_file_entity(
    session_maker: async_sessionmaker[AsyncSession],
    project: Project,
    file_path: str,
    content: str,
) -> Entity:
    """Write a non-markdown file on disk and seed its entity row."""
    disk_path = Path(project.path) / file_path
    disk_path.parent.mkdir(parents=True, exist_ok=True)
    disk_path.write_text(content)

    now = datetime.now(timezone.utc)
    entity = Entity(
        title=Path(file_path).name,
        note_type="file",
        content_type="text/plain",
        file_path=file_path,
        checksum="seeded",
        created_at=now,
        updated_at=now,
    )
    async with db.scoped_session(session_maker) as session:
        return await EntityRepository(project_id=project.id).add(session, entity)


async def create_project(session_maker, tmp_path: Path, name: str) -> Project:
    """Create a second project the way the repository does."""
    project_path = tmp_path / name
    project_path.mkdir(parents=True, exist_ok=True)
    async with db.scoped_session(session_maker) as session:
        return await ProjectRepository().create(
            session,
            {
                "name": name,
                "description": f"{name} project",
                "path": str(project_path),
                "is_active": True,
                "is_default": False,
            },
        )


async def create_note(client: AsyncClient, v2_project_url: str) -> dict[str, Any]:
    created = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Traffic", "directory": "notes", "content": "# Traffic\n\nFirst"},
        params={"fast": False},
    )
    assert created.status_code == 202, created.text
    return created.json()


# --- One project SELECT per request ---


@pytest.mark.asyncio
async def test_resource_get_reads_the_project_once(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    session_maker,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """The resource GET saves one project SELECT and one pool checkout."""
    entity = await seed_file_entity(
        session_maker, test_project, "traffic/read.txt", "resource body"
    )
    url = f"{v2_project_url}/resource/{entity.external_id}"
    # Warm the route once so the measurement is of the steady-state path, not of
    # first-request setup (imports, reflection, cache population).
    assert (await client.get(url)).status_code == 200

    with recorded(engine_factory[0]) as recording:
        response = await client.get(url)

    assert response.status_code == 200, response.text
    assert response.text == "resource body"
    assert recording.project_selects == 2
    assert recording.checkouts == 2


@pytest.mark.asyncio
async def test_put_reads_the_project_once(
    client: AsyncClient,
    v2_project_url: str,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """The accepted-note PUT reads the project once; its post-commit jobs vary."""
    note = await create_note(client, v2_project_url)
    url = f"{v2_project_url}/knowledge/entities/{note['external_id']}"

    def put() -> Any:
        return client.put(
            url,
            json={"title": "Traffic", "directory": "notes", "content": "# Traffic\n\nSecond"},
            params={"fast": False},
        )

    assert (await put()).status_code == 202
    with recorded(engine_factory[0]) as recording:
        response = await put()

    assert response.status_code == 202, response.text
    assert recording.project_selects == 2


@pytest.mark.asyncio
async def test_query_placement_reads_the_project_once(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """A QUERY route that consumes the config reads the project once (not twice)."""

    async def place() -> Response:
        return await client.request(
            "QUERY",
            f"{v2_project_url}/knowledge/placement",
            json={"identifier": "notes/placement.md"},
        )

    assert (await place()).status_code == 200
    with recorded(engine_factory[0]) as recording:
        response = await place()

    assert response.status_code == 200, response.text
    assert recording.project_selects == 2


@pytest.mark.asyncio
async def test_control_route_without_config_reads_the_project_once(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """A route that needs only the ID reads the project once, before and after."""
    url = f"{v2_project_url}/knowledge/graph"
    assert (await client.get(url)).status_code == 200

    with recorded(engine_factory[0]) as recording:
        response = await client.get(url)

    assert response.status_code == 200, response.text
    assert recording.project_selects == 1


# --- Unknown and distinct projects ---


@pytest.mark.asyncio
async def test_unknown_external_id_reads_nothing_and_keeps_the_detail(
    client: AsyncClient,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """An unknown project answers the unchanged 404 after exactly one project SELECT."""
    unknown = "00000000-0000-0000-0000-000000000000"
    with recorded(engine_factory[0]) as recording:
        response = await client.get(f"/v2/projects/{unknown}/knowledge/graph")

    assert response.status_code == 404
    assert response.json()["detail"] == f"Project with external_id '{unknown}' not found."
    assert recording.project_selects == 1


@pytest.mark.asyncio
async def test_distinct_projects_do_not_share_the_resolved_project(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    session_maker,
    tmp_path: Path,
) -> None:
    """Sequential, crossed and concurrent requests each see only their own project."""
    other = await create_project(session_maker, tmp_path, "traffic-other")
    other_url = f"/v2/projects/{other.external_id}"

    first = await seed_file_entity(session_maker, test_project, "traffic/first.txt", "first body")
    second = await seed_file_entity(session_maker, other, "traffic/second.txt", "second body")

    # Sequential: each route project answers from its own home.
    first_response = await client.get(f"{v2_project_url}/resource/{first.external_id}")
    second_response = await client.get(f"{other_url}/resource/{second.external_id}")
    assert first_response.status_code == 200, first_response.text
    assert first_response.text == "first body"
    assert second_response.status_code == 200, second_response.text
    assert second_response.text == "second body"

    # Crossed: the entity belongs to the other project, so the route project cannot see it.
    crossed = await client.get(f"{v2_project_url}/resource/{second.external_id}")
    assert crossed.status_code == 404, crossed.text

    # Concurrent: one request's project never leaks into another's config.
    concurrent_first, concurrent_second = await asyncio.gather(
        client.get(f"{v2_project_url}/resource/{first.external_id}"),
        client.get(f"{other_url}/resource/{second.external_id}"),
    )
    assert concurrent_first.status_code == 200, concurrent_first.text
    assert concurrent_first.text == "first body"
    assert concurrent_second.status_code == 200, concurrent_second.text
    assert concurrent_second.text == "second body"


# --- OpenAPI route contract ---


def test_openapi_keeps_the_external_uuid_path_contract(client: AsyncClient, app) -> None:
    """The path parameters stay required UUIDs, and QUERY routes stay out of the schema."""
    schema = app.openapi()

    operation = schema["paths"]["/v2/projects/{project_id}/resource/{entity_id}"]["get"]
    parameters = {parameter["name"]: parameter for parameter in operation["parameters"]}
    assert parameters["project_id"]["in"] == "path"
    assert parameters["project_id"]["required"] is True
    assert parameters["entity_id"]["in"] == "path"
    assert parameters["entity_id"]["required"] is True

    assert "/v2/projects/{project_id}/knowledge/placement" not in schema["paths"]
