"""The journal row keeps the trusted author a resolved actor supplies.

A hosted runtime resolves who a write belongs to. When that person signed in, the
label they get in note frontmatter (`updated_by`) is copied onto the journal row,
and `GET /changes` publishes it as `author`. A write with no agent or connector
origin is named as the `user` actor; an `agent` or `mcp_client` write keeps its own
kind and name with `author` beside them. Nothing here reads authorship out of note
frontmatter or synthesizes a name from an id.
"""

import functools
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.deps.services import get_note_content_mutation_service
from basic_memory.file_utils import parse_frontmatter
from basic_memory.index.local_project import LocalProjectIndexRunner
from basic_memory.models import AcceptedProjectNoteChange, Project
from basic_memory.repository.project_repository import ProjectRepository
from basic_memory.schemas.v2 import ProjectChangesResponse
from basic_memory.services.note_content_writes import (
    NoteContentMutationActorContext,
    NoteContentMutationKind,
    NoteContentMutationService,
)

_PROFILE_ID = UUID("22222222-2222-4222-8222-222222222222")


@dataclass
class RecordingActorResolver:
    """Resolve every mutation to the actor the test sets, as a hosted runtime does."""

    author: str | None = None
    actor_kind: str | None = None
    actor_name: str | None = None

    def resolve_mutation_actor(
        self,
        *,
        mutation_kind: NoteContentMutationKind,
        requested: NoteContentMutationActorContext,
    ) -> NoteContentMutationActorContext:
        return NoteContentMutationActorContext(
            user_profile_id=_PROFILE_ID,
            source=requested.source,
            actor_kind=self.actor_kind,
            actor_name=self.actor_name,
            author=self.author,
        )


def install_actor_resolver(app: FastAPI, resolver: RecordingActorResolver) -> None:
    # FastAPI reads the override's parameters through __wrapped__, so the real
    # dependency's wiring still builds the service this override decorates.
    @functools.wraps(get_note_content_mutation_service)
    async def resolved_service(**dependencies: Any) -> NoteContentMutationService:
        service = await get_note_content_mutation_service(**dependencies)
        service.actor_resolver = resolver
        return service

    app.dependency_overrides[get_note_content_mutation_service] = resolved_service


@pytest.fixture
def actor_resolver(app: FastAPI) -> RecordingActorResolver:
    resolver = RecordingActorResolver()
    install_actor_resolver(app, resolver)
    return resolver


async def _create(
    client: AsyncClient, v2_project_url: str, content: str = "Body"
) -> dict[str, Any]:
    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Authored", "directory": "notes", "content": content},
        params={"fast": False},
    )
    assert response.status_code == 202, response.text
    return response.json()


async def _changes(client: AsyncClient, v2_project_url: str) -> ProjectChangesResponse:
    response = await client.get(f"{v2_project_url}/changes")
    assert response.status_code == 200, response.text
    return ProjectChangesResponse.model_validate(response.json())


async def _journal_rows(engine_factory, project: Project) -> list[AcceptedProjectNoteChange]:
    _, session_maker = engine_factory
    async with db.scoped_session(session_maker) as session:
        return list(
            (
                await session.scalars(
                    select(AcceptedProjectNoteChange)
                    .where(AcceptedProjectNoteChange.project_id == project.id)
                    .order_by(AcceptedProjectNoteChange.partition_position)
                )
            ).all()
        )


async def _updated_by(file_service, entity: dict[str, Any]) -> str | None:
    content, _ = await file_service.read_file(entity["file_path"])
    return parse_frontmatter(content).get("updated_by")


@pytest.mark.asyncio
async def test_a_web_write_names_the_signed_in_person(
    client: AsyncClient,
    v2_project_url: str,
    engine_factory,
    test_project: Project,
    actor_resolver: RecordingActorResolver,
) -> None:
    actor_resolver.author = "Ada Lovelace"
    await _create(client, v2_project_url)

    [row] = await _journal_rows(engine_factory, test_project)
    # The row keeps the origin (none) and the person's trusted label beside it.
    assert (row.actor_kind, row.actor_name) == (None, None)
    assert row.actor_user_profile_id == str(_PROFILE_ID)
    assert row.author == "Ada Lovelace"

    [change] = (await _changes(client, v2_project_url)).changes
    assert (change.actor_kind, change.actor_name) == ("user", "Ada Lovelace")
    assert change.author == "Ada Lovelace"
    assert change.user_id == str(_PROFILE_ID)


@pytest.mark.asyncio
async def test_an_agent_write_keeps_its_origin_and_carries_the_author_beside_it(
    client: AsyncClient,
    v2_project_url: str,
    engine_factory,
    test_project: Project,
    actor_resolver: RecordingActorResolver,
) -> None:
    actor_resolver.actor_kind = "agent"
    actor_resolver.actor_name = "board-key"
    # An API key's label can be composite, so it is shown whole and never parsed.
    actor_resolver.author = "Member via Key"
    await _create(client, v2_project_url)

    [row] = await _journal_rows(engine_factory, test_project)
    assert (row.actor_kind, row.actor_name) == ("agent", "board-key")
    assert row.author == "Member via Key"

    [change] = (await _changes(client, v2_project_url)).changes
    assert (change.actor_kind, change.actor_name) == ("agent", "board-key")
    assert change.author == "Member via Key"
    assert change.user_id == str(_PROFILE_ID)


@pytest.mark.asyncio
async def test_a_unicode_label_round_trips_like_the_note_frontmatter(
    client: AsyncClient,
    v2_project_url: str,
    engine_factory,
    test_project: Project,
    file_service,
    actor_resolver: RecordingActorResolver,
) -> None:
    actor_resolver.author = "José Núñez"
    entity = await _create(client, v2_project_url)

    updated_by = await _updated_by(file_service, entity)
    [row] = await _journal_rows(engine_factory, test_project)
    [change] = (await _changes(client, v2_project_url)).changes

    assert updated_by == "José Núñez"
    # The journal is byte-equal to the label the note's frontmatter carries: the
    # display name is never flattened to ASCII on its way to the row.
    assert row.author is not None
    assert row.author.encode("utf-8") == updated_by.encode("utf-8")
    assert change.author is not None
    assert change.author.encode("utf-8") == updated_by.encode("utf-8")


@pytest.mark.asyncio
async def test_authored_frontmatter_never_becomes_the_author(
    client: AsyncClient,
    v2_project_url: str,
    engine_factory,
    test_project: Project,
) -> None:
    # No resolver stands in for a hosted runtime, so nobody signed in. A caller can
    # write any frontmatter they like, and none of it may name the journal's author.
    await _create(client, v2_project_url, "---\nupdated_by: Mallory\n---\n\nBody")

    [row] = await _journal_rows(engine_factory, test_project)
    assert (row.actor_kind, row.actor_name, row.author) == (None, None, None)

    [change] = (await _changes(client, v2_project_url)).changes
    assert (change.actor_kind, change.actor_name, change.author) == (None, None, None)


@pytest.mark.asyncio
async def test_a_storage_write_has_no_author(
    client: AsyncClient,
    v2_project_url: str,
    project_repository: ProjectRepository,
    session_maker: async_sessionmaker[AsyncSession],
    test_project: Project,
) -> None:
    # A file written to the project folder with no API call reaches the journal
    # through the index, where no person signed anything.
    note = Path(test_project.path) / "notes" / "from-storage.md"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_bytes(
        b"---\ntitle: from-storage\ntype: note\npermalink: notes/from-storage\n"
        b"updated_by: Mallory\n---\n\n# Note\n"
    )
    await LocalProjectIndexRunner(
        project_repository=project_repository, session_maker=session_maker
    ).index_project(test_project.id, force_full=True)

    [change] = (await _changes(client, v2_project_url)).changes
    assert (change.source, change.actor_kind, change.author) == ("storage", None, None)
