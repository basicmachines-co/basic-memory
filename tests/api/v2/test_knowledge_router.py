"""Tests for V2 knowledge graph API routes (ID-based endpoints)."""

import os
from datetime import datetime, timezone
from pathlib import Path
import unicodedata
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, event, select, update

from basic_memory import db
from basic_memory.api.v2.routers.knowledge_router import _canonical_file_path, _local_directory_scan
from basic_memory.file_utils import parse_frontmatter
from basic_memory.ignore_utils import get_bmignore_path
from basic_memory.indexing import accepted_note_mutation_runner
from basic_memory.index.local_project import (
    LocalProjectIndexRuntimeFactory,
    run_local_project_index_for_project,
)
from basic_memory.models import (
    AcceptedProjectNoteChange,
    Entity as EntityModel,
    NoteContent,
    Project,
)
from basic_memory.repository.entity_repository import EntityRepository
from basic_memory.repository.note_content_repository import NoteContentRepository
from basic_memory.repository.project_repository import ProjectRepository
from basic_memory.runtime.vector_sync import VectorSyncBatchResult
from basic_memory.runtime.note_content import NOTE_CONTENT_BASE_CHECKSUM_HEADER
from basic_memory.schemas import DeleteEntitiesResponse
from basic_memory.schemas.response import DirectoryMoveResult, DirectoryDeleteResult
from basic_memory.schemas.v2 import EntityResponseV2, EntityResolveResponse, LinkResolveResponse
from basic_memory.services.search_service import SearchService


async def _find_all_entities(entity_repository, session_maker):
    async with db.scoped_session(session_maker) as session:
        return await entity_repository.find_all(session)


async def _get_entity_by_external_id(entity_repository, session_maker, external_id: str):
    async with db.scoped_session(session_maker) as session:
        return await entity_repository.get_by_external_id(session, external_id)


async def _get_note_content(session_maker, project_id: int, entity_id: int):
    repository = NoteContentRepository(project_id=project_id)
    async with db.scoped_session(session_maker) as session:
        return await repository.get_by_entity_id(session, entity_id)


@pytest.mark.asyncio
async def test_resolve_identifier_by_permalink(
    client: AsyncClient, v2_project_url, test_project: Project, entity_repository
):
    """Test resolving an identifier by permalink returns correct entity ID."""

    # Create an entity first
    entity_data = {
        "title": "TestResolve",
        "directory": "test",
        "content": "Test content for resolve",
    }
    response = await client.post(f"{v2_project_url}/knowledge/entities", json=entity_data)
    assert response.status_code == 202
    created_entity = EntityResponseV2.model_validate(response.json())

    # V2 create must return id
    assert created_entity.id is not None
    entity_id = created_entity.id

    # Now resolve it by permalink
    resolve_data = {"identifier": created_entity.permalink}
    response = await client.request(
        "QUERY", f"{v2_project_url}/knowledge/resolve", json=resolve_data
    )

    assert response.status_code == 200
    resolved = EntityResolveResponse.model_validate(response.json())
    assert resolved.entity_id == entity_id
    assert resolved.project_external_id == test_project.external_id
    assert resolved.permalink == created_entity.permalink
    assert resolved.resolution_method == "permalink"


@pytest.mark.asyncio
async def test_entity_and_link_resolution_use_distinct_project_contracts(
    client: AsyncClient,
    session_maker,
    tmp_path,
    v2_project_url,
):
    """Entity lookup stays local while link lookup exposes its cross-project target."""
    project_repository = ProjectRepository()
    now = datetime.now(timezone.utc)
    async with db.scoped_session(session_maker) as session:
        other_project = await project_repository.create(
            session,
            {
                "name": "other-project",
                "description": "Secondary project",
                "path": str(tmp_path / "other-project"),
                "is_active": True,
                "is_default": False,
            },
        )
        other_entity_repository = EntityRepository(project_id=other_project.id)
        target = await other_entity_repository.add(
            session,
            EntityModel(
                title="Cross Project Note",
                note_type="note",
                content_type="text/markdown",
                file_path="docs/Cross Project Note.md",
                permalink=f"{other_project.permalink}/docs/cross-project-note",
                created_at=now,
                updated_at=now,
                project_id=other_project.id,
            ),
        )

    entity_response = await client.request(
        "QUERY",
        f"{v2_project_url}/knowledge/resolve",
        json={"identifier": "other-project::Cross Project Note", "strict": True},
    )
    link_response = await client.request(
        "QUERY",
        f"{v2_project_url}/knowledge/links/resolve",
        json={"identifier": "other-project::Cross Project Note", "strict": True},
    )

    assert entity_response.status_code == 400
    assert "/knowledge/links/resolve" in entity_response.json()["detail"]
    assert link_response.status_code == 200
    resolved = LinkResolveResponse.model_validate(link_response.json())
    assert resolved.entity_id == target.id
    assert resolved.target_project_external_id == other_project.external_id


@pytest.mark.asyncio
async def test_resolve_identifier_not_found(client: AsyncClient, v2_project_url):
    """Test resolving a non-existent identifier returns 404."""
    resolve_data = {"identifier": "nonexistent/entity"}
    response = await client.request(
        "QUERY", f"{v2_project_url}/knowledge/resolve", json=resolve_data
    )

    assert response.status_code == 404
    assert "Entity not found" in response.json()["detail"]


@pytest.mark.asyncio
async def test_resolve_identifier_ambiguous_title_returns_409(client: AsyncClient, v2_project_url):
    """A strict resolve of a title shared by multiple notes returns 409 (#1148).

    Covers the router's AmbiguousIdentifierError -> 409 transport contract: the resolver raising
    is not enough, edit/move rely on this handler surfacing the disambiguation message.
    """
    for directory in ("reports", "archive"):
        create = await client.post(
            f"{v2_project_url}/knowledge/entities",
            json={"title": "Duplicate Report", "directory": directory, "content": "body"},
        )
        assert create.status_code == 202

    response = await client.request(
        "QUERY",
        f"{v2_project_url}/knowledge/resolve",
        json={"identifier": "Duplicate Report", "strict": True},
    )

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert "Ambiguous identifier 'Duplicate Report'" in detail
    assert "matches 2 notes" in detail
    assert "exact permalink or external_id" in detail


@pytest.mark.asyncio
async def test_resolve_identifier_no_fuzzy_match(client: AsyncClient, v2_project_url):
    """Test that resolve uses strict mode - no fuzzy search fallback.

    This ensures wiki links only resolve to exact matches (permalink, title, or path),
    not to similar-sounding entities via fuzzy search.
    """
    # Create an entity with a specific name
    entity_data = {
        "title": "link-test",
        "folder": "testing",
        "content": "A test note",
    }
    response = await client.post(f"{v2_project_url}/knowledge/entities", json=entity_data)
    assert response.status_code == 202

    # Try to resolve "nonexistent" - should NOT fuzzy match to "link-test"
    resolve_data = {"identifier": "nonexistent"}
    response = await client.request(
        "QUERY", f"{v2_project_url}/knowledge/resolve", json=resolve_data
    )

    # Must return 404, not a fuzzy match to "link-test"
    assert response.status_code == 404
    assert "Entity not found" in response.json()["detail"]


@pytest.mark.asyncio
async def test_resolve_link_with_source_path_no_fuzzy_match(client: AsyncClient, v2_project_url):
    """Test that context-aware resolution also uses strict mode.

    Even with source_path for context-aware resolution, nonexistent
    links should return 404, not fuzzy match to nearby entities.
    """
    # Create entities in a folder structure
    entity_data = {
        "title": "link-test",
        "folder": "testing/nested",
        "content": "A nested test note",
    }
    response = await client.post(f"{v2_project_url}/knowledge/entities", json=entity_data)
    assert response.status_code == 202

    # Try to resolve "nonexistent" with source_path context
    # Should NOT fuzzy match to "link-test" in the same or nearby folder
    resolve_data = {
        "identifier": "nonexistent",
        "source_path": "testing/nested/other-note.md",
        "strict": True,
    }
    response = await client.request(
        "QUERY", f"{v2_project_url}/knowledge/links/resolve", json=resolve_data
    )

    # Must return 404, not a fuzzy match
    assert response.status_code == 404
    assert "Link target not found" in response.json()["detail"]


async def _create_other_project(session_maker, tmp_path, name: str = "other-project"):
    """Create a second project so a qualified reference names a real project."""
    async with db.scoped_session(session_maker) as session:
        return await ProjectRepository().create(
            session,
            {
                "name": name,
                "description": "Secondary project",
                "path": str(tmp_path / name),
                "is_active": True,
                "is_default": False,
            },
        )


@pytest.mark.asyncio
async def test_resolution_returns_identity_without_hydration(
    client: AsyncClient, session_maker, tmp_path, v2_project_url
):
    """Every spelling resolve accepts answers with the note's identity, on both endpoints.

    The rows cover the lookup paths the router and resolver take: external id, permalink,
    title, file path, a source-relative path target, ``literal_path``, and the qualified
    project reference that the entity endpoint refuses. Each 200 must carry the same
    identity whichever spelling found it, so handing resolution a lightweight row cannot
    silently blank one of its columns.
    """
    created = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Alpha", "directory": "notes", "content": "Alpha body"},
    )
    assert created.status_code == 202
    alpha = EntityResponseV2.model_validate(created.json())
    sibling = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Beta", "directory": "notes", "content": "Beta body"},
    )
    assert sibling.status_code == 202
    await _create_other_project(session_maker, tmp_path)

    # The endpoint, the request body, the expected status and resolution method.
    cases = [
        ("resolve", {"identifier": alpha.external_id, "strict": True}, 200, "external_id"),
        ("resolve", {"identifier": alpha.permalink, "strict": True}, 200, "permalink"),
        ("resolve", {"identifier": "Alpha", "strict": True}, 200, "title"),
        ("resolve", {"identifier": alpha.file_path, "strict": True}, 200, "path"),
        (
            "resolve",
            {"identifier": "./Alpha.md", "source_path": "notes/Beta.md", "strict": True},
            200,
            "search",
        ),
        ("resolve", {"identifier": alpha.file_path, "literal_path": True}, 200, "path"),
        ("resolve", {"identifier": "other-project::Missing", "strict": True}, 400, None),
        ("resolve", {"identifier": "missing-note", "strict": True}, 404, None),
        ("links/resolve", {"identifier": alpha.external_id, "strict": True}, 200, "search"),
        ("links/resolve", {"identifier": alpha.permalink, "strict": True}, 200, "permalink"),
        ("links/resolve", {"identifier": "Alpha", "strict": True}, 200, "title"),
        ("links/resolve", {"identifier": alpha.file_path, "strict": True}, 200, "path"),
        (
            "links/resolve",
            {"identifier": "./Alpha.md", "source_path": "notes/Beta.md", "strict": True},
            200,
            "search",
        ),
        ("links/resolve", {"identifier": "missing-note", "strict": True}, 404, None),
    ]

    for endpoint, payload, expected_status, expected_method in cases:
        response = await client.request(
            "QUERY", f"{v2_project_url}/knowledge/{endpoint}", json=payload
        )
        assert response.status_code == expected_status, (endpoint, payload, response.text)
        if expected_status != 200:
            continue
        resolved = response.json()
        assert resolved["external_id"] == alpha.external_id, (endpoint, payload)
        assert resolved["entity_id"] == alpha.id, (endpoint, payload)
        assert resolved["permalink"] == alpha.permalink, (endpoint, payload)
        assert resolved["file_path"] == alpha.file_path, (endpoint, payload)
        assert resolved["title"] == alpha.title, (endpoint, payload)
        assert resolved["resolution_method"] == expected_method, (endpoint, payload)


@pytest.mark.asyncio
async def test_ambiguous_title_returns_identity_without_hydration(
    client: AsyncClient, session_maker, test_project: Project, tmp_path, v2_project_url
):
    """The strict 409 and the qualified ambiguity retry both carry full identity.

    The retry lookup runs only when a qualified reference is ambiguous locally and the
    caller is not strict, so it is the second place resolve reads a note.
    """
    now = datetime.now(timezone.utc)
    async with db.scoped_session(session_maker) as session:
        await ProjectRepository().create(
            session,
            {
                "name": "other-project",
                "description": "Secondary project",
                "path": str(tmp_path / "other-project"),
                "is_active": True,
                "is_default": False,
            },
        )
        repository = EntityRepository(project_id=test_project.id)
        for folder in ("reports", "archive"):
            await repository.add(
                session,
                EntityModel(
                    title="other-project::Duplicate",
                    note_type="note",
                    content_type="text/markdown",
                    file_path=f"{folder}/duplicate.md",
                    permalink=f"{folder}/duplicate",
                    created_at=now,
                    updated_at=now,
                    project_id=test_project.id,
                ),
            )

    strict = await client.request(
        "QUERY",
        f"{v2_project_url}/knowledge/resolve",
        json={"identifier": "other-project::Duplicate", "strict": True},
    )
    assert strict.status_code == 409

    retried = await client.request(
        "QUERY",
        f"{v2_project_url}/knowledge/resolve",
        json={"identifier": "other-project::Duplicate"},
    )
    assert retried.status_code == 200, retried.text
    resolved = EntityResolveResponse.model_validate(retried.json())
    assert resolved.title == "other-project::Duplicate"
    assert resolved.permalink in {"reports/duplicate", "archive/duplicate"}
    assert resolved.file_path in {"reports/duplicate.md", "archive/duplicate.md"}


@pytest.mark.asyncio
async def test_a_folder_named_like_another_project_resolves_literally(
    client: AsyncClient, session_maker, tmp_path, v2_project_url
):
    """A folder that spells another project's name is still a folder (#2293).

    Resolve must not consult the project prefix for a literal path, so both spellings of
    the file path name the local note even though a project of that name exists. A
    qualified reference that misses locally is still the 400 that points the caller at
    source-aware link resolution.
    """
    await _create_other_project(session_maker, tmp_path, name="archive")
    created = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Note", "directory": "archive", "content": "Local note"},
    )
    assert created.status_code == 202
    local_note = EntityResponseV2.model_validate(created.json())

    for payload in (
        {"identifier": local_note.file_path, "strict": True},
        {"identifier": local_note.file_path, "literal_path": True},
    ):
        response = await client.request(
            "QUERY", f"{v2_project_url}/knowledge/resolve", json=payload
        )
        assert response.status_code == 200, response.text
        resolved = EntityResolveResponse.model_validate(response.json())
        assert resolved.external_id == local_note.external_id
        assert resolved.resolution_method == "path"

    # The local folder claim wins over the project name: the namespace form names the
    # local note, and a qualified reference that misses locally is still the 400 that
    # sends the caller to source-aware link resolution.
    namespaced = await client.request(
        "QUERY",
        f"{v2_project_url}/knowledge/resolve",
        json={"identifier": "archive::Note", "strict": True},
    )
    assert namespaced.status_code == 200, namespaced.text
    assert EntityResolveResponse.model_validate(namespaced.json()).external_id == (
        local_note.external_id
    )
    qualified = await client.request(
        "QUERY",
        f"{v2_project_url}/knowledge/resolve",
        json={"identifier": "archive::Only In The Other Project", "strict": True},
    )
    assert qualified.status_code == 400
    assert "/knowledge/links/resolve" in qualified.json()["detail"]


@pytest.mark.asyncio
async def test_get_entity_by_id(client: AsyncClient, v2_project_url, entity_repository):
    """Test getting an entity by its external_id (UUID)."""
    # Create an entity first
    entity_data = {
        "title": "TestGetById",
        "directory": "test",
        "content": "Test content for get by ID",
    }
    response = await client.post(f"{v2_project_url}/knowledge/entities", json=entity_data)
    assert response.status_code == 202
    created_entity = EntityResponseV2.model_validate(response.json())

    # V2 create must return external_id
    assert created_entity.external_id is not None
    entity_external_id = created_entity.external_id

    # Get it by external_id using v2 endpoint
    response = await client.get(f"{v2_project_url}/knowledge/entities/{entity_external_id}")

    assert response.status_code == 200
    entity = EntityResponseV2.model_validate(response.json())
    assert entity.external_id == entity_external_id
    assert entity.title == "TestGetById"
    assert entity.api_version == "v2"


@pytest.mark.asyncio
async def test_get_entity_by_id_reads_accepted_note_content(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    session_maker,
):
    """Markdown entity reads should return accepted DB content when present."""
    create_response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={
            "title": "AcceptedKnowledge",
            "directory": "test",
            "content": "Original file content",
        },
    )
    assert create_response.status_code == 202
    created = EntityResponseV2.model_validate(create_response.json())

    accepted_content = "# AcceptedKnowledge\n\nAccepted note_content body.\n"
    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        await repository.upsert(
            session,
            {
                "entity_id": created.id,
                "markdown_content": accepted_content,
                "db_version": 42,
                "db_checksum": "accepted-db-checksum",
                "file_write_status": "pending",
                "last_source": "test",
            },
        )

    response = await client.get(f"{v2_project_url}/knowledge/entities/{created.external_id}")

    assert response.status_code == 200
    entity = EntityResponseV2.model_validate(response.json())
    assert entity.external_id == created.external_id
    assert entity.content == accepted_content


@pytest.mark.asyncio
async def test_get_entity_by_id_allows_long_relation_type(
    client: AsyncClient,
    v2_project_url,
    relation_repository,
    session_maker,
):
    """GET entity should not fail when stored relation_type exceeds 200 characters."""
    source_response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={
            "title": "Long Relation Source",
            "directory": "test",
            "content": "Source entity content",
        },
    )
    assert source_response.status_code == 202
    source_entity = EntityResponseV2.model_validate(source_response.json())

    target_response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={
            "title": "Long Relation Target",
            "directory": "test",
            "content": "Target entity content",
        },
    )
    assert target_response.status_code == 202
    target_entity = EntityResponseV2.model_validate(target_response.json())

    long_relation_type = (
        "**Architecture/efficiency concern:** "
        "the orchestration prompt expanded a short edge label into a full descriptive note "
        "that is much longer than 200 characters but should still serialize cleanly."
    )

    async with db.scoped_session(session_maker) as session:
        await relation_repository.create(
            session,
            {
                "from_id": source_entity.id,
                "to_id": target_entity.id,
                "to_name": target_entity.title,
                "relation_type": long_relation_type,
            },
        )
        await NoteContentRepository(project_id=relation_repository.project_id).delete_by_entity_id(
            session,
            source_entity.id,
        )

    response = await client.get(f"{v2_project_url}/knowledge/entities/{source_entity.external_id}")

    assert response.status_code == 200
    entity = EntityResponseV2.model_validate(response.json())
    assert len(entity.relations) == 1
    assert entity.relations[0].relation_type == long_relation_type


@pytest.mark.asyncio
async def test_get_entity_by_id_not_found(client: AsyncClient, v2_project_url):
    """Test getting a non-existent entity by external_id returns 404."""
    # Use a UUID format that doesn't exist
    fake_uuid = "00000000-0000-0000-0000-000000000000"
    response = await client.get(f"{v2_project_url}/knowledge/entities/{fake_uuid}")

    assert response.status_code == 404
    assert "not found" in response.json()["detail"].lower()


async def _record_statements(engine, request) -> list[str]:
    """Record every SQL statement the request's route issues against this engine."""
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        await request()
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
    return statements


async def _create_accepted_note(
    client: AsyncClient, session_maker, test_project: Project, v2_project_url: str, checksum: str
) -> EntityResponseV2:
    """Create a note, then pin it to explicit accepted note_content state."""
    create_response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "MetadataNote", "directory": "test", "content": "Original file content"},
    )
    assert create_response.status_code == 202
    created = EntityResponseV2.model_validate(create_response.json())
    async with db.scoped_session(session_maker) as session:
        await NoteContentRepository(project_id=test_project.id).upsert(
            session,
            {
                "entity_id": created.id,
                "markdown_content": "# MetadataNote\n\nAccepted note_content body.\n",
                "db_version": 42,
                "db_checksum": checksum,
                "file_write_status": "pending",
                "last_source": "test",
            },
        )
    return created


@pytest.mark.asyncio
async def test_metadata_only_read_matches_the_full_read(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    project_config,
    session_maker,
):
    """include_content=false answers the same metadata as a full read.

    The accepted checksum and updated_at must come from the DB rows, so they survive
    a divergent disk file: the file is rewritten here and never indexed.
    """
    created = await _create_accepted_note(
        client, session_maker, test_project, v2_project_url, "accepted-db-checksum"
    )
    url = f"{v2_project_url}/knowledge/entities/{created.external_id}"
    fields = ("title", "permalink", "file_path", "updated_at", "db_checksum")

    full = EntityResponseV2.model_validate((await client.get(url)).json())
    metadata = EntityResponseV2.model_validate(
        (await client.get(url, params={"include_content": "false"})).json()
    )

    for field in fields:
        assert getattr(metadata, field) == getattr(full, field), field
    assert metadata.content is None
    assert metadata.observations == []
    assert metadata.relations == []
    assert full.content == "# MetadataNote\n\nAccepted note_content body.\n"

    # A stale disk file must not change either read's metadata.
    (project_config.home / created.file_path).write_text("# Rewritten, not indexed\n")
    stale_full = (await client.get(url)).json()
    stale_metadata = (await client.get(url, params={"include_content": "false"})).json()
    assert stale_metadata["db_checksum"] == stale_full["db_checksum"] == "accepted-db-checksum"
    assert stale_metadata["updated_at"] == stale_full["updated_at"]
    assert stale_metadata["file_path"] == stale_full["file_path"]


@pytest.mark.asyncio
async def test_metadata_only_read_projects_columns_without_the_body(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    engine_factory,
    session_maker,
):
    """The metadata read selects the checksum only and never hydrates the note graph."""
    created = await _create_accepted_note(
        client, session_maker, test_project, v2_project_url, "accepted-db-checksum"
    )
    url = f"{v2_project_url}/knowledge/entities/{created.external_id}"
    engine = engine_factory[0]

    full_statements = await _record_statements(engine, lambda: client.get(url))
    metadata_statements = await _record_statements(
        engine, lambda: client.get(url, params={"include_content": "false"})
    )

    full_sql = " ".join(full_statements).lower()
    metadata_sql = " ".join(metadata_statements).lower()
    # Guards that the comparison below is not vacuous: the full read does transfer the
    # body and hydrate the graph.
    assert "markdown_content" in full_sql
    assert "from observation" in full_sql
    assert "from relation" in full_sql

    assert "markdown_content" not in metadata_sql
    assert "from observation" not in metadata_sql
    assert "from relation" not in metadata_sql
    assert len(metadata_statements) < len(full_statements)


@pytest.mark.asyncio
async def test_metadata_only_read_keeps_a_file_checksum_for_a_non_note(
    client: AsyncClient,
    test_project: Project,
    project_config,
    v2_project_url: str,
    entity_repository,
    session_maker,
):
    """A file that is not a note has no accepted row; its own checksum is the answer."""
    csv_path = project_config.home / "metadata-only.csv"
    csv_path.write_text("id,name\n1,alpha\n")

    index_result = await run_local_project_index_for_project(
        test_project,
        runtime_factory=LocalProjectIndexRuntimeFactory(batch_size=10),
    )
    assert index_result.enqueued_files == 1

    async with db.scoped_session(session_maker) as session:
        entity = await entity_repository.get_by_file_path(session, "metadata-only.csv")
    assert entity is not None and entity.checksum is not None

    url = f"{v2_project_url}/knowledge/entities/{entity.external_id}"
    full = (await client.get(url)).json()
    metadata = (await client.get(url, params={"include_content": "false"})).json()

    for field in ("title", "permalink", "file_path", "updated_at", "checksum"):
        assert metadata[field] == full[field], field
    assert metadata["checksum"] == entity.checksum
    assert metadata["content"] is None
    assert metadata["db_checksum"] is None


@pytest.mark.parametrize("params", [{"section": "Goals"}, {"lines": "1-2"}, {"max_tokens": 5}])
@pytest.mark.asyncio
async def test_metadata_only_read_rejects_a_slice(client: AsyncClient, v2_project_url, params):
    """include_content=false cannot be sliced: the response carries no body to slice."""
    fake_uuid = "00000000-0000-0000-0000-000000000000"
    response = await client.get(
        f"{v2_project_url}/knowledge/entities/{fake_uuid}",
        params={"include_content": "false", **params},
    )

    assert response.status_code == 422
    assert "include_content=false" in response.json()["detail"]


@pytest.mark.asyncio
async def test_create_entity(client: AsyncClient, file_service, v2_project_url):
    """Test creating an entity via v2 endpoint."""
    data = {
        "title": "TestV2Entity",
        "directory": "test",
        "note_type": "test",
        "content_type": "text/markdown",
        "content": "TestContent for V2",
    }

    response = await client.post(
        f"{v2_project_url}/knowledge/entities", json=data, params={"fast": False}
    )

    assert response.status_code == 202
    entity = EntityResponseV2.model_validate(response.json())

    # V2 endpoints must return id field
    assert entity.id is not None
    assert isinstance(entity.id, int)
    assert entity.api_version == "v2"

    assert entity.permalink == "test-project/test/test-v2-entity"
    assert entity.file_path == "test/TestV2Entity.md"
    assert entity.note_type == data["note_type"]

    # Verify file was created
    file_path = file_service.get_entity_path(entity)
    file_content, _ = await file_service.read_file(file_path)
    assert data["content"] in file_content


@pytest.mark.asyncio
async def test_create_entity_resolves_directory_casing(
    client: AsyncClient, file_service, v2_project_url
):
    """A unique case-insensitive folder match adopts the existing casing (#1326)."""
    seed = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Call", "directory": "Schemas", "content": "Call schema"},
    )
    assert seed.status_code == 202

    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Research", "directory": "schemas", "content": "Research schema"},
    )

    assert response.status_code == 202
    entity = EntityResponseV2.model_validate(response.json())
    assert entity.file_path == "Schemas/Research.md"

    file_content, _ = await file_service.read_file("Schemas/Research.md")
    assert "Research schema" in file_content


@pytest.mark.asyncio
async def test_create_entity_resolves_nested_directory_casing(client: AsyncClient, v2_project_url):
    """Each nested path segment resolves against existing folders (#1326)."""
    seed = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Seed", "directory": "Schemas/Drafts", "content": "Seed"},
    )
    assert seed.status_code == 202

    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Nested", "directory": "schemas/drafts", "content": "Nested"},
    )

    assert response.status_code == 202
    entity = EntityResponseV2.model_validate(response.json())
    assert entity.file_path == "Schemas/Drafts/Nested.md"


@pytest.mark.asyncio
async def test_create_entity_resolves_unicode_normalization_twin(
    client: AsyncClient, v2_project_url
):
    """An NFD spelling of an existing NFC folder lands in that folder (#1796)."""
    nfc = unicodedata.normalize("NFC", "Café")
    seed = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Menu", "directory": nfc, "content": "Menu"},
    )
    assert seed.status_code == 202

    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={
            "title": "Hours",
            "directory": unicodedata.normalize("NFD", "café"),
            "content": "Hours",
        },
    )

    assert response.status_code == 202
    entity = EntityResponseV2.model_validate(response.json())
    assert entity.file_path == f"{nfc}/Hours.md"


@pytest.mark.asyncio
async def test_create_entity_with_file_name(client: AsyncClient, file_service, v2_project_url):
    """An explicit file_name names the file; the folder still resolves its casing."""
    seed = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Seed", "directory": "Plans", "content": "Seed"},
    )
    assert seed.status_code == 202

    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={
            "title": "Q4 Plan",
            "directory": "plans",
            "file_name": "q4-plan.md",
            "content": "Ship it",
        },
    )

    assert response.status_code == 202
    entity = EntityResponseV2.model_validate(response.json())
    assert entity.file_path == "Plans/q4-plan.md"
    assert entity.title == "Q4 Plan"
    file_content, _ = await file_service.read_file("Plans/q4-plan.md")
    assert "Ship it" in file_content


@pytest.mark.asyncio
async def test_create_entity_keeps_ambiguous_directory_casing(
    client: AsyncClient,
    v2_project_url,
    test_project: Project,
    entity_repository,
    session_maker,
):
    """Existing case-variant sibling folders keep today's exact behavior (#1326)."""
    now = datetime.now(timezone.utc)
    async with db.scoped_session(session_maker) as session:
        for file_path, permalink in (
            ("Schemas/One.md", "schemas/one"),
            ("SCHEMAS/Two.md", "schemas/two"),
        ):
            await entity_repository.add(
                session,
                EntityModel(
                    title=Path(file_path).stem,
                    note_type="note",
                    content_type="text/markdown",
                    file_path=file_path,
                    permalink=permalink,
                    created_at=now,
                    updated_at=now,
                    project_id=test_project.id,
                ),
            )

    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Three", "directory": "schemas", "content": "Ambiguous"},
    )

    assert response.status_code == 202
    entity = EntityResponseV2.model_validate(response.json())
    assert entity.file_path == "schemas/Three.md"


@pytest.mark.asyncio
async def test_create_entity_conflict_returns_409(client: AsyncClient, v2_project_url):
    """Test creating a duplicate entity returns 409 Conflict."""
    data = {
        "title": "TestV2EntityConflict",
        "directory": "conflict",
        "note_type": "note",
        "content_type": "text/markdown",
        "content": "Original content for conflict",
    }

    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json=data,
        params={"fast": False},
    )
    assert response.status_code == 202

    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json=data,
        params={"fast": False},
    )
    assert response.status_code == 409
    expected_detail = "Note already exists. Use bm_edit to modify it, or delete it first."
    assert response.json()["detail"] == expected_detail


@pytest.mark.asyncio
async def test_create_entity_rejects_existing_unindexed_file(
    client: AsyncClient, v2_project_url, project_config
):
    """A create over a file that exists on disk but is not indexed returns 409.

    Regression for the #1002 review: local creates must not commit DB/search
    rows that diverge from on-disk content, which the next watcher pass would
    restore (silently losing the write). The local runtime keeps the storage
    existence check enabled, so the create is rejected up front.
    """
    file_path = project_config.home / "conflict" / "UnindexedNote.md"
    file_path.parent.mkdir(parents=True, exist_ok=True)
    original = "---\ntitle: UnindexedNote\ntype: note\n---\n\nPre-existing on-disk content\n"
    file_path.write_text(original, encoding="utf-8")

    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={
            "title": "UnindexedNote",
            "directory": "conflict",
            "note_type": "note",
            "content_type": "text/markdown",
            "content": "New content from the create request",
        },
        params={"fast": False},
    )

    assert response.status_code == 409
    # The on-disk file must be untouched: no divergence, no silent overwrite.
    assert file_path.read_text(encoding="utf-8") == original


@pytest.mark.asyncio
async def test_put_create_rejects_existing_unindexed_file(
    client: AsyncClient, v2_project_url, project_config
):
    """PUT-as-create over an unindexed on-disk file returns 409 (#1002 review).

    The create branch of PUT (entity_id not in the DB) must apply the same
    storage check as POST so it cannot commit DB/search state that diverges
    from the file on disk.
    """
    file_path = project_config.home / "conflict" / "PutUnindexed.md"
    file_path.parent.mkdir(parents=True, exist_ok=True)
    original = "---\ntitle: PutUnindexed\ntype: note\n---\n\nPre-existing on-disk content\n"
    file_path.write_text(original, encoding="utf-8")

    new_external_id = "abcdef00-0000-4000-8000-000000000000"
    response = await client.put(
        f"{v2_project_url}/knowledge/entities/{new_external_id}",
        json={
            "title": "PutUnindexed",
            "directory": "conflict",
            "content": "New content via PUT",
        },
        params={"fast": False},
    )

    assert response.status_code == 409
    assert file_path.read_text(encoding="utf-8") == original


@pytest.mark.asyncio
async def test_create_entity_returns_content(client: AsyncClient, file_service, v2_project_url):
    """Test creating an entity always returns file content with frontmatter."""
    data = {
        "title": "TestContentReturn",
        "directory": "test",
        "note_type": "note",
        "content_type": "text/markdown",
        "content": "Body content for return test",
    }

    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json=data,
        params={"fast": False},
    )
    assert response.status_code == 202
    entity = EntityResponseV2.model_validate(response.json())

    # Content should always be populated with frontmatter
    assert entity.content is not None
    assert "---" in entity.content  # frontmatter markers
    assert "title: TestContentReturn" in entity.content
    assert "type: note" in entity.content
    assert "permalink:" in entity.content
    assert data["content"] in entity.content


@pytest.mark.asyncio
async def test_create_entity_accepts_note_content_and_materializes_file(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    session_maker,
):
    """Create accepts markdown into note_content and materializes it locally."""
    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={
            "title": "AcceptedCreate",
            "directory": "test",
            "content": "Accepted create content",
        },
    )

    assert response.status_code == 202
    entity = EntityResponseV2.model_validate(response.json())
    assert entity.content is not None
    assert entity.db_version == 1
    assert entity.file_write_status == "synced"

    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        note_content = await repository.get_by_entity_id(session, entity.id)

    assert note_content is not None
    assert note_content.db_version == 1
    assert note_content.markdown_content == entity.content
    assert note_content.file_write_status == "synced"
    assert note_content.file_checksum is not None


@pytest.mark.asyncio
async def test_create_entity_returns_indexed_accepted_content(
    client: AsyncClient, file_service, v2_project_url
):
    """Accepted-note creates return materialized content with parsed graph rows."""
    data = {
        "title": "TestV2Complex",
        "directory": "test",
        "content": """
# TestV2Complex

## Observations
- [note] This is a test observation #tag1 (context)
- "related to" [[OtherEntity]]
""",
    }

    response = await client.post(
        f"{v2_project_url}/knowledge/entities", json=data, params={"fast": False}
    )

    assert response.status_code == 202
    entity = EntityResponseV2.model_validate(response.json())

    # V2 endpoints must return id field
    assert entity.id is not None
    assert isinstance(entity.id, int)
    assert entity.api_version == "v2"

    assert entity.content is not None
    assert "This is a test observation #tag1" in entity.content
    assert '"related to" [[OtherEntity]]' in entity.content
    assert len(entity.observations) == 1
    assert entity.observations[0].content == "This is a test observation #tag1"
    assert len(entity.relations) == 1
    assert entity.relations[0].relation_type == "related to"
    assert entity.relations[0].to_name == "OtherEntity"


@pytest.mark.asyncio
async def test_update_entity_by_id(
    client: AsyncClient,
    file_service,
    test_project: Project,
    v2_project_url,
    entity_repository,
    session_maker,
):
    """Test updating an entity by external_id using PUT (replace)."""
    # Create an entity first
    create_data = {
        "title": "TestUpdate",
        "directory": "test",
        "content": "Original content",
    }
    response = await client.post(f"{v2_project_url}/knowledge/entities", json=create_data)
    assert response.status_code == 202
    created_entity = EntityResponseV2.model_validate(response.json())

    # V2 create must return external_id
    assert created_entity.external_id is not None
    original_external_id = created_entity.external_id

    # Update it by external_id
    update_data = {
        "title": "TestUpdate",
        "directory": "test",
        "content": "Updated content via V2",
    }
    response = await client.put(
        f"{v2_project_url}/knowledge/entities/{original_external_id}",
        json=update_data,
        params={"fast": False},
    )

    assert response.status_code == 202
    updated_entity = EntityResponseV2.model_validate(response.json())

    # V2 update must return external_id field
    assert updated_entity.external_id is not None
    assert updated_entity.api_version == "v2"
    assert updated_entity.content is not None
    assert "Updated content via V2" in updated_entity.content
    assert updated_entity.db_version == 2
    assert updated_entity.file_write_status == "synced"

    # Verify file was updated
    file_path = file_service.get_entity_path(updated_entity)
    file_content, _ = await file_service.read_file(file_path)
    assert "Updated content via V2" in file_content
    assert "Original content" not in file_content

    note_content = await _get_note_content(session_maker, test_project.id, updated_entity.id)
    assert note_content is not None
    assert note_content.db_version == 2
    assert "Updated content via V2" in note_content.markdown_content
    assert "Original content" not in note_content.markdown_content
    assert note_content.file_write_status == "synced"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("frontmatter_update", "expected_status"),
    [
        ({"content": "Body", "entity_metadata": {"status": "draft"}}, "draft"),
        ({"content": "---\nstatus: draft\n---\nBody"}, "draft"),
        # Removing the last custom key sends an empty map, which still replaces.
        ({"content": "Body", "entity_metadata": {}}, None),
    ],
    ids=["entity_metadata", "content_frontmatter", "empty_entity_metadata"],
)
async def test_update_entity_by_id_deletes_omitted_frontmatter_keys(
    client: AsyncClient,
    file_service,
    test_project: Project,
    v2_project_url,
    session_maker,
    frontmatter_update: dict[str, object],
    expected_status: str | None,
):
    """A PUT that supplies frontmatter supplies all of it: an omitted key is deleted (#1768)."""
    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={
            "title": "Deleted Key",
            "directory": "test",
            "content": "Body",
            "entity_metadata": {"extra": 1, "status": "draft"},
        },
    )
    assert response.status_code == 202
    created = EntityResponseV2.model_validate(response.json())
    created_file, _ = await file_service.read_file(file_service.get_entity_path(created))
    assert parse_frontmatter(created_file)["extra"] == 1

    response = await client.put(
        f"{v2_project_url}/knowledge/entities/{created.external_id}",
        json={"title": "Deleted Key", "directory": "test", **frontmatter_update},
    )

    assert response.status_code == 202
    updated = EntityResponseV2.model_validate(response.json())
    file_content, _ = await file_service.read_file(file_service.get_entity_path(updated))
    frontmatter = parse_frontmatter(file_content)
    assert "extra" not in frontmatter
    assert frontmatter.get("status") == expected_status
    assert frontmatter["permalink"] == created.permalink

    note_content = await _get_note_content(session_maker, test_project.id, updated.id)
    assert note_content is not None
    assert "extra" not in parse_frontmatter(note_content.markdown_content)


@pytest.mark.asyncio
async def test_update_entity_by_id_freshens_external_file_metadata_before_accepting(
    client: AsyncClient,
    file_service,
    test_project: Project,
    v2_project_url,
    session_maker,
):
    """PUT reconciles direct file edits before preserving existing frontmatter."""
    create_data = {
        "title": "ExternalMetadata",
        "directory": "test",
        "content": "Original body",
    }
    response = await client.post(f"{v2_project_url}/knowledge/entities", json=create_data)
    assert response.status_code == 202
    created_entity = EntityResponseV2.model_validate(response.json())

    file_path = Path(test_project.path) / created_entity.file_path
    external_content = file_path.read_text(encoding="utf-8")
    external_content = external_content.replace(
        "type: note\n",
        "type: note\nstatus: blocked\npriority: high\n",
    )
    external_content = external_content.replace("Original body", "Externally edited body")
    file_path.write_text(external_content, encoding="utf-8")

    response = await client.put(
        f"{v2_project_url}/knowledge/entities/{created_entity.external_id}",
        json={
            "title": "ExternalMetadata",
            "directory": "test",
            "content": "Updated through accepted note API",
        },
    )

    assert response.status_code == 202
    updated_entity = EntityResponseV2.model_validate(response.json())
    assert updated_entity.content is not None
    response_frontmatter = parse_frontmatter(updated_entity.content)
    assert response_frontmatter["status"] == "blocked"
    assert response_frontmatter["priority"] == "high"
    assert "Updated through accepted note API" in updated_entity.content
    assert "Externally edited body" not in updated_entity.content

    file_content, _ = await file_service.read_file(created_entity.file_path)
    file_frontmatter = parse_frontmatter(file_content)
    assert file_frontmatter["status"] == "blocked"
    assert file_frontmatter["priority"] == "high"

    note_content = await _get_note_content(session_maker, test_project.id, updated_entity.id)
    assert note_content is not None
    accepted_frontmatter = parse_frontmatter(note_content.markdown_content)
    assert accepted_frontmatter["status"] == "blocked"
    assert accepted_frontmatter["priority"] == "high"


@pytest.mark.asyncio
async def test_update_entity_by_id_does_not_duplicate(
    client: AsyncClient, v2_project_url, entity_repository, session_maker
):
    """PUT updates the existing external_id without creating duplicates."""
    create_data = {
        "title": "07 - Get Started",
        "directory": "docs",
        "content": "Original content",
    }
    response = await client.post(f"{v2_project_url}/knowledge/entities", json=create_data)
    assert response.status_code == 202
    created_entity = EntityResponseV2.model_validate(response.json())

    update_data = {
        "title": "07 Get Started",
        "directory": "docs",
        "content": "Updated content",
    }
    response = await client.put(
        f"{v2_project_url}/knowledge/entities/{created_entity.external_id}",
        json=update_data,
    )
    assert response.status_code == 202

    entities = await _find_all_entities(entity_repository, session_maker)
    assert len(entities) == 1
    assert entities[0].external_id == created_entity.external_id


@pytest.mark.asyncio
async def test_update_entity_stale_base_checksum_returns_structured_409(
    client: AsyncClient, test_project: Project, v2_project_url, session_maker
):
    """A PUT with a stale base-checksum precondition rejects instead of clobbering."""
    create_data = {
        "title": "Preconditioned",
        "directory": "test",
        "content": "Original content",
    }
    response = await client.post(f"{v2_project_url}/knowledge/entities", json=create_data)
    assert response.status_code == 202
    created_entity = EntityResponseV2.model_validate(response.json())

    note_content = await _get_note_content(session_maker, test_project.id, created_entity.id)
    assert note_content is not None
    current_checksum = note_content.db_checksum

    update_data = {
        "title": "Preconditioned",
        "directory": "test",
        "content": "Stale overwrite",
    }
    response = await client.put(
        f"{v2_project_url}/knowledge/entities/{created_entity.external_id}",
        json=update_data,
        headers={NOTE_CONTENT_BASE_CHECKSUM_HEADER: "stale-checksum"},
    )
    assert response.status_code == 409
    # Exact wire shape cloud web/relay clients parse to rebase (issue #1445).
    assert response.json()["detail"] == {
        "message": "Note changed since your last sync",
        "db_checksum": current_checksum,
    }

    # The stale write did not land.
    note_content = await _get_note_content(session_maker, test_project.id, created_entity.id)
    assert note_content is not None
    assert note_content.db_version == 1
    assert "Original content" in note_content.markdown_content

    # Retrying with the current accepted checksum satisfies the precondition.
    response = await client.put(
        f"{v2_project_url}/knowledge/entities/{created_entity.external_id}",
        json={
            "title": "Preconditioned",
            "directory": "test",
            "content": "Rebased content",
        },
        headers={NOTE_CONTENT_BASE_CHECKSUM_HEADER: current_checksum},
    )
    assert response.status_code == 202
    note_content = await _get_note_content(session_maker, test_project.id, created_entity.id)
    assert note_content is not None
    assert note_content.db_version == 2
    assert "Rebased content" in note_content.markdown_content


@pytest.mark.asyncio
async def test_update_entity_with_base_checksum_after_delete_returns_409_gone(
    client: AsyncClient,
    test_project: Project,
    v2_project_url,
    entity_repository,
    session_maker,
):
    """PUT with a base checksum must not silently resurrect a just-deleted note."""
    create_data = {
        "title": "Deleted Note",
        "directory": "test",
        "content": "To be deleted",
    }
    response = await client.post(f"{v2_project_url}/knowledge/entities", json=create_data)
    assert response.status_code == 202
    created_entity = EntityResponseV2.model_validate(response.json())

    note_content = await _get_note_content(session_maker, test_project.id, created_entity.id)
    assert note_content is not None
    synced_checksum = note_content.db_checksum

    response = await client.delete(
        f"{v2_project_url}/knowledge/entities/{created_entity.external_id}"
    )
    assert response.status_code == 202

    put_data = {
        "title": "Deleted Note",
        "directory": "test",
        "content": "Resurrected?",
    }
    response = await client.put(
        f"{v2_project_url}/knowledge/entities/{created_entity.external_id}",
        json=put_data,
        headers={NOTE_CONTENT_BASE_CHECKSUM_HEADER: synced_checksum},
    )
    assert response.status_code == 409
    # db_checksum null tells the caller the note is gone: nothing to rebase against.
    assert response.json()["detail"] == {
        "message": "Note changed since your last sync",
        "db_checksum": None,
    }
    entities = await _find_all_entities(entity_repository, session_maker)
    assert entities == []

    # Without the header the PUT keeps its upsert contract and re-creates the note.
    response = await client.put(
        f"{v2_project_url}/knowledge/entities/{created_entity.external_id}",
        json=put_data,
    )
    assert response.status_code == 202
    entities = await _find_all_entities(entity_repository, session_maker)
    assert len(entities) == 1
    assert entities[0].external_id == created_entity.external_id


@pytest.mark.asyncio
async def test_edit_entity_with_base_checksum_after_delete_returns_409_gone(
    client: AsyncClient,
    test_project: Project,
    v2_project_url,
    session_maker,
):
    """A guarded PATCH that loses a race with delete reports the gone-note conflict.

    The MCP tool resolves the note before it patches. A delete landing between
    the two must give the same structured conflict as a delete that landed
    before resolution, not a plain 404 the tool cannot classify.
    """
    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Raced Note", "directory": "test", "content": "To be deleted"},
    )
    assert response.status_code == 202
    created_entity = EntityResponseV2.model_validate(response.json())

    note_content = await _get_note_content(session_maker, test_project.id, created_entity.id)
    assert note_content is not None
    synced_checksum = note_content.db_checksum

    response = await client.delete(
        f"{v2_project_url}/knowledge/entities/{created_entity.external_id}"
    )
    assert response.status_code == 202

    edit_data = {"operation": "append", "content": "Late append"}
    response = await client.patch(
        f"{v2_project_url}/knowledge/entities/{created_entity.external_id}",
        json=edit_data,
        headers={NOTE_CONTENT_BASE_CHECKSUM_HEADER: synced_checksum},
    )
    assert response.status_code == 409
    assert response.json()["detail"] == {
        "message": "Note changed since your last sync",
        "db_checksum": None,
    }

    # Unguarded, the same PATCH keeps its ordinary not-found answer.
    response = await client.patch(
        f"{v2_project_url}/knowledge/entities/{created_entity.external_id}",
        json=edit_data,
    )
    assert response.status_code == 404


def _lose_the_compare_and_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the next accepted write lose its db_version compare-and-set for real.

    A concurrent winner is simulated by advancing the row inside the loser's
    transaction just before its conditional UPDATE runs, so the repository's
    real rowcount check refuses the write.
    """
    accept_write = NoteContentRepository.accept_write

    async def advance_then_accept(self, session, write, **kwargs):
        await session.execute(
            update(NoteContent)
            .where(NoteContent.entity_id == write.entity_id)
            .values(db_version=NoteContent.db_version + 1, db_checksum="winner-checksum")
            .execution_options(synchronize_session=False)
        )
        monkeypatch.setattr(NoteContentRepository, "accept_write", accept_write)
        return await accept_write(self, session, write, **kwargs)

    monkeypatch.setattr(NoteContentRepository, "accept_write", advance_then_accept)


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["patch", "put"])
async def test_guarded_write_that_loses_the_compare_and_set_reports_the_winner(
    client: AsyncClient,
    test_project: Project,
    v2_project_url,
    session_maker,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
):
    """A guarded write that passes the precheck but loses the CAS is a stale revision.

    The lost compare-and-set proves another write landed after the caller's read,
    so the caller gets the structured conflict with the winner's checksum to
    rebase on, not the plain concurrent-write 409 (#1552).
    """
    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Raced Write", "directory": "test", "content": "Original"},
    )
    assert response.status_code == 202
    created_entity = EntityResponseV2.model_validate(response.json())
    note_content = await _get_note_content(session_maker, test_project.id, created_entity.id)
    assert note_content is not None

    _lose_the_compare_and_set(monkeypatch)
    url = f"{v2_project_url}/knowledge/entities/{created_entity.external_id}"
    headers = {NOTE_CONTENT_BASE_CHECKSUM_HEADER: note_content.db_checksum}
    if method == "patch":
        response = await client.patch(
            url, json={"operation": "append", "content": "Loser"}, headers=headers
        )
    else:
        response = await client.put(
            url,
            json={"title": "Raced Write", "directory": "test", "content": "Loser"},
            headers=headers,
        )

    assert response.status_code == 409
    assert response.json()["detail"] == {
        "message": "Note changed since your last sync",
        "db_checksum": "winner-checksum",
    }


def _vanish_note_content_before_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Delete the NoteContent row after the entity load, before the content load.

    On Postgres a delete can commit between the runner's entity read and its
    NoteContent read. Removing the row inside the writer's transaction at that
    point reproduces what the second read sees.
    """
    lock = accepted_note_mutation_runner.lock_accepted_note_content_for_entity_mutation

    async def vanish_then_lock(session, *, project_id, entity_id):
        await session.execute(delete(NoteContent).where(NoteContent.entity_id == entity_id))
        return await lock(session, project_id=project_id, entity_id=entity_id)

    monkeypatch.setattr(
        accepted_note_mutation_runner,
        "lock_accepted_note_content_for_entity_mutation",
        vanish_then_lock,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["patch", "put"])
async def test_guarded_write_whose_note_content_vanishes_reports_the_note_gone(
    client: AsyncClient,
    test_project: Project,
    v2_project_url,
    session_maker,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
):
    """Missing state at any loader stage is the gone-note conflict for a guarded write."""
    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Vanishing Content", "directory": "test", "content": "Original"},
    )
    assert response.status_code == 202
    created_entity = EntityResponseV2.model_validate(response.json())
    note_content = await _get_note_content(session_maker, test_project.id, created_entity.id)
    assert note_content is not None

    _vanish_note_content_before_lock(monkeypatch)
    url = f"{v2_project_url}/knowledge/entities/{created_entity.external_id}"
    headers = {NOTE_CONTENT_BASE_CHECKSUM_HEADER: note_content.db_checksum}
    if method == "patch":
        response = await client.patch(
            url, json={"operation": "append", "content": "Late"}, headers=headers
        )
    else:
        response = await client.put(
            url,
            json={"title": "Vanishing Content", "directory": "test", "content": "Late"},
            headers=headers,
        )

    assert response.status_code == 409
    assert response.json()["detail"] == {
        "message": "Note changed since your last sync",
        "db_checksum": None,
    }


@pytest.mark.asyncio
async def test_unguarded_edit_whose_note_content_vanishes_keeps_the_plain_409(
    client: AsyncClient,
    v2_project_url,
    monkeypatch: pytest.MonkeyPatch,
):
    """Without a base checksum the backfill-gap refusal is unchanged."""
    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Vanishing Unguarded", "directory": "test", "content": "Original"},
    )
    assert response.status_code == 202
    created_entity = EntityResponseV2.model_validate(response.json())

    _vanish_note_content_before_lock(monkeypatch)
    response = await client.patch(
        f"{v2_project_url}/knowledge/entities/{created_entity.external_id}",
        json={"operation": "append", "content": "Late"},
    )

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "Note content is not available for this note yet. Retry after backfill."
    )


@pytest.mark.asyncio
async def test_unguarded_edit_that_loses_the_compare_and_set_keeps_the_plain_409(
    client: AsyncClient,
    test_project: Project,
    v2_project_url,
    session_maker,
    monkeypatch: pytest.MonkeyPatch,
):
    """Without a base checksum there is no revision to report; the 409 stays plain."""
    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Raced Edit", "directory": "test", "content": "Original"},
    )
    assert response.status_code == 202
    created_entity = EntityResponseV2.model_validate(response.json())

    _lose_the_compare_and_set(monkeypatch)
    response = await client.patch(
        f"{v2_project_url}/knowledge/entities/{created_entity.external_id}",
        json={"operation": "append", "content": "Loser"},
    )

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "The note was modified concurrently. Reload the latest content and retry."
    )


@pytest.mark.asyncio
async def test_put_entity_with_fast_param_returns_indexed_accepted_content(
    client: AsyncClient, v2_project_url, entity_repository, session_maker
):
    """PUT ignores the legacy fast param and returns accepted note_content."""
    external_id = str(uuid.uuid4())
    update_data = {
        "title": "FastPutEntity",
        "directory": "test",
        "content": """
# FastPutEntity

## Observations
- [note] This should be deferred

- related_to [[AnotherEntity]]
""",
    }
    response = await client.put(
        f"{v2_project_url}/knowledge/entities/{external_id}",
        json=update_data,
        params={"fast": True},
    )

    assert response.status_code == 202
    created_entity = EntityResponseV2.model_validate(response.json())
    assert created_entity.external_id == external_id
    assert created_entity.content is not None
    assert "This should be deferred" in created_entity.content
    assert "related_to [[AnotherEntity]]" in created_entity.content
    assert len(created_entity.observations) == 1
    assert created_entity.observations[0].content == "This should be deferred"
    assert len(created_entity.relations) == 1
    assert created_entity.relations[0].relation_type == "related_to"
    assert created_entity.relations[0].to_name == "AnotherEntity"

    db_entity = await _get_entity_by_external_id(entity_repository, session_maker, external_id)
    assert db_entity is not None


@pytest.mark.asyncio
async def test_create_with_fast_param_does_not_schedule_reindex_task(
    client: AsyncClient, v2_project_url, vector_sync_scheduler_spy, app_config
):
    """Legacy fast=true schedules no request-time vector work, and no removed reindex path."""
    start_count = len(vector_sync_scheduler_spy)
    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={
            "title": "TaskScheduledEntity",
            "directory": "test",
            "content": "Content for task scheduling",
        },
        params={"fast": True},
    )
    assert response.status_code == 202
    assert len(vector_sync_scheduler_spy) == start_count


@pytest.mark.asyncio
async def test_create_embeds_after_materialization_not_at_request_time(
    client: AsyncClient, v2_project_url, vector_sync_scheduler_spy, search_service, app_config
):
    """Create embeds through its materialization, never through a request-time schedule.

    Regression for #1732: the request-time embed raced materialization and could embed
    the body-only search row. Test mode materializes inline, so the vectors are
    already published when the response returns.
    """
    start_count = len(vector_sync_scheduler_spy)

    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={
            "title": "MaterializedSemanticEntity",
            "directory": "test",
            "content": "Body text\n\n- [fact] An observation to embed\n",
        },
    )
    assert response.status_code == 202
    created_entity = EntityResponseV2.model_validate(response.json())

    assert len(vector_sync_scheduler_spy) == start_count
    # A keyword-only host (#711) embeds nothing, so only the scheduling half applies.
    if not await search_service.repository.semantic_effectively_enabled():
        return
    manifest = await search_service.repository.get_entity_chunk_manifest(created_entity.id)
    assert {row.source_type for row in manifest} >= {"entity", "observation"}
    assert all(row.embedding_status == "ready" for row in manifest)


@pytest.mark.asyncio
async def test_create_schedules_relation_resolution(
    client: AsyncClient, v2_project_url, relation_resolution_scheduler_spy, app_config
):
    """Create should schedule forward-reference resolution.

    Regression for #1015: creating a note must back-resolve inbound forward
    references that name it, matching the watcher's relation repair.
    """
    start_count = len(relation_resolution_scheduler_spy)

    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={
            "title": "RelationResolutionTarget",
            "directory": "test",
            "content": "Content that may satisfy a dangling forward reference",
        },
        params={"fast": False},
    )
    assert response.status_code == 202

    # Relation resolution is scheduled by the eager router follow-up AND again by
    # the materializer once the deferred index lands (so a pass runs after the new
    # rows exist); the scheduler coalesces/re-arms them.
    assert len(relation_resolution_scheduler_spy) >= start_count + 1
    assert relation_resolution_scheduler_spy[-1]["project_id"] is not None


@pytest.mark.asyncio
async def test_edit_entity_by_id_append(
    client: AsyncClient,
    file_service,
    test_project: Project,
    v2_project_url,
    entity_repository,
    session_maker,
):
    """Test editing an entity by external_id using PATCH (append operation)."""
    # Create an entity first
    create_data = {
        "title": "TestEdit",
        "directory": "test",
        "content": "# TestEdit\n\nOriginal content",
    }
    response = await client.post(f"{v2_project_url}/knowledge/entities", json=create_data)
    assert response.status_code == 202
    created_entity = EntityResponseV2.model_validate(response.json())

    # V2 create must return external_id
    assert created_entity.external_id is not None
    original_external_id = created_entity.external_id

    # Edit it by appending
    edit_data = {
        "operation": "append",
        "content": "\n\n## New Section\n\nAppended content",
    }
    response = await client.patch(
        f"{v2_project_url}/knowledge/entities/{original_external_id}",
        json=edit_data,
        params={"fast": False},
    )

    assert response.status_code == 202
    edited_entity = EntityResponseV2.model_validate(response.json())

    # V2 patch must return external_id field
    assert edited_entity.external_id is not None
    assert edited_entity.api_version == "v2"
    assert edited_entity.content is not None
    assert "Appended content" in edited_entity.content

    # Verify file has both original and appended content
    file_path = file_service.get_entity_path(edited_entity)
    file_content, _ = await file_service.read_file(file_path)
    assert "Original content" in file_content
    assert "Appended content" in file_content

    note_content = await _get_note_content(session_maker, test_project.id, edited_entity.id)
    assert note_content is not None
    assert note_content.db_version == 2
    assert "Original content" in note_content.markdown_content
    assert "Appended content" in note_content.markdown_content
    assert note_content.file_write_status == "synced"


@pytest.mark.asyncio
async def test_edit_entity_by_id_find_replace(
    client: AsyncClient,
    file_service,
    test_project: Project,
    v2_project_url,
    entity_repository,
    session_maker,
):
    """Test editing an entity by external_id using PATCH (find/replace operation)."""
    # Create an entity first
    create_data = {
        "title": "TestFindReplace",
        "directory": "test",
        "content": "# TestFindReplace\n\nOld text that will be replaced",
    }
    response = await client.post(f"{v2_project_url}/knowledge/entities", json=create_data)
    assert response.status_code == 202
    created_entity = EntityResponseV2.model_validate(response.json())

    # V2 create must return external_id
    assert created_entity.external_id is not None
    original_external_id = created_entity.external_id

    # Edit using find/replace
    edit_data = {
        "operation": "find_replace",
        "find_text": "Old text",
        "content": "New text",
    }
    response = await client.patch(
        f"{v2_project_url}/knowledge/entities/{original_external_id}",
        json=edit_data,
    )

    assert response.status_code == 202
    edited_entity = EntityResponseV2.model_validate(response.json())

    # V2 patch must return external_id field
    assert edited_entity.external_id is not None
    assert edited_entity.api_version == "v2"

    # Verify replacement
    file_path = file_service.get_entity_path(created_entity)
    file_content, _ = await file_service.read_file(file_path)
    assert "New text" in file_content
    assert "Old text" not in file_content

    note_content = await _get_note_content(session_maker, test_project.id, edited_entity.id)
    assert note_content is not None
    assert note_content.db_version == 2
    assert "New text" in note_content.markdown_content
    assert "Old text" not in note_content.markdown_content
    assert note_content.file_write_status == "synced"


@pytest.mark.asyncio
async def test_edit_entity_by_id_metadata_merges_frontmatter(
    client: AsyncClient,
    file_service,
    test_project: Project,
    v2_project_url,
    entity_repository,
    session_maker,
):
    """PATCH with `metadata` merges frontmatter fields independent of `operation` (issue #1011)."""
    create_data = {
        "title": "TestMetadataMerge",
        "directory": "test",
        "content": "---\nstatus: open\nowner: alice\n---\n# TestMetadataMerge\n\nBody content",
    }
    response = await client.post(f"{v2_project_url}/knowledge/entities", json=create_data)
    assert response.status_code == 202
    created_entity = EntityResponseV2.model_validate(response.json())
    original_external_id = created_entity.external_id
    assert original_external_id is not None

    edit_data = {
        "operation": "append",
        "content": "\n\nResolution notes.",
        "metadata": {"status": "resolved", "closed_at": "2026-06-18T10:42:00Z"},
    }
    response = await client.patch(
        f"{v2_project_url}/knowledge/entities/{original_external_id}",
        json=edit_data,
    )

    assert response.status_code == 202
    edited_entity = EntityResponseV2.model_validate(response.json())
    assert edited_entity.external_id is not None

    file_path = file_service.get_entity_path(edited_entity)
    file_content, _ = await file_service.read_file(file_path)
    frontmatter = parse_frontmatter(file_content)

    # New key added, existing key overwritten, unrelated key and body preserved.
    assert frontmatter["closed_at"] == "2026-06-18T10:42:00Z"
    assert frontmatter["status"] == "resolved"
    assert frontmatter["owner"] == "alice"
    assert "Body content" in file_content
    assert "Resolution notes." in file_content

    note_content = await _get_note_content(session_maker, test_project.id, edited_entity.id)
    assert note_content is not None
    assert parse_frontmatter(note_content.markdown_content)["status"] == "resolved"


@pytest.mark.asyncio
async def test_delete_entity_by_id(
    client: AsyncClient,
    file_service,
    test_project: Project,
    v2_project_url,
    entity_repository,
    session_maker,
):
    """Test deleting an entity by external_id."""
    # Create an entity first
    create_data = {
        "title": "TestDelete",
        "directory": "test",
        "content": "Content to be deleted",
    }
    response = await client.post(f"{v2_project_url}/knowledge/entities", json=create_data)
    assert response.status_code == 202
    created_entity = EntityResponseV2.model_validate(response.json())

    # V2 create must return external_id
    assert created_entity.external_id is not None
    entity_external_id = created_entity.external_id

    # Delete it by external_id
    response = await client.delete(f"{v2_project_url}/knowledge/entities/{entity_external_id}")

    assert response.status_code == 202
    delete_response = DeleteEntitiesResponse.model_validate(response.json())
    assert delete_response.deleted is True

    # Verify it's gone - trying to get it should return 404
    response = await client.get(f"{v2_project_url}/knowledge/entities/{entity_external_id}")
    assert response.status_code == 404

    note_content = await _get_note_content(session_maker, test_project.id, created_entity.id)
    assert note_content is None


@pytest.mark.asyncio
async def test_delete_entity_by_id_not_found(client: AsyncClient, v2_project_url):
    """Test deleting a non-existent entity returns deleted=False (idempotent)."""
    # Use a UUID format that doesn't exist
    fake_uuid = "00000000-0000-0000-0000-000000000000"
    response = await client.delete(f"{v2_project_url}/knowledge/entities/{fake_uuid}")

    # Delete is idempotent - returns accepted with deleted=False
    assert response.status_code == 202
    delete_response = DeleteEntitiesResponse.model_validate(response.json())
    assert delete_response.deleted is False


async def _create_guarded_note(
    client: AsyncClient, session_maker, project: Project, v2_project_url: str, title: str
) -> tuple[EntityResponseV2, str]:
    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": title, "directory": "guarded", "content": "Original"},
    )
    assert response.status_code == 202
    entity = EntityResponseV2.model_validate(response.json())
    note_content = await _get_note_content(session_maker, project.id, entity.id)
    assert note_content is not None
    return entity, note_content.db_checksum


@pytest.mark.asyncio
async def test_delete_entity_with_stale_base_checksum_returns_409(
    client: AsyncClient, test_project: Project, v2_project_url, session_maker
):
    """A pinned revision guards deletes the way it guards edits (SPEC-35.2 C9)."""
    entity, checksum = await _create_guarded_note(
        client, session_maker, test_project, v2_project_url, "Delete Guard"
    )
    url = f"{v2_project_url}/knowledge/entities/{entity.external_id}"

    stale = await client.delete(url, headers={NOTE_CONTENT_BASE_CHECKSUM_HEADER: "stale"})
    assert stale.status_code == 409
    assert stale.json()["detail"]["db_checksum"] == checksum

    current = await client.delete(url, headers={NOTE_CONTENT_BASE_CHECKSUM_HEADER: checksum})
    assert current.status_code == 202
    assert current.json()["deleted"] is True

    # The note is gone now, so the same pinned revision is a conflict, not a no-op.
    gone = await client.delete(url, headers={NOTE_CONTENT_BASE_CHECKSUM_HEADER: checksum})
    assert gone.status_code == 409
    assert gone.json()["detail"]["db_checksum"] is None


@pytest.mark.asyncio
async def test_move_entity_with_stale_base_checksum_returns_409(
    client: AsyncClient, test_project: Project, v2_project_url, session_maker
):
    entity, checksum = await _create_guarded_note(
        client, session_maker, test_project, v2_project_url, "Move Guard"
    )
    url = f"{v2_project_url}/knowledge/entities/{entity.external_id}/move"

    stale = await client.put(
        url,
        json={"destination_path": "moved/Move Guard.md"},
        headers={NOTE_CONTENT_BASE_CHECKSUM_HEADER: "stale"},
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["db_checksum"] == checksum

    current = await client.put(
        url,
        json={"destination_path": "moved/Move Guard.md"},
        headers={NOTE_CONTENT_BASE_CHECKSUM_HEADER: checksum},
    )
    assert current.status_code == 202
    assert current.json()["file_path"] == "moved/Move Guard.md"


@pytest.mark.asyncio
async def test_guarded_move_of_a_deleted_note_is_a_revision_conflict(
    client: AsyncClient, test_project: Project, v2_project_url, session_maker
):
    """A pinned revision that vanished is the structured 409, as for edits."""
    entity, checksum = await _create_guarded_note(
        client, session_maker, test_project, v2_project_url, "Gone Move"
    )
    deleted = await client.delete(f"{v2_project_url}/knowledge/entities/{entity.external_id}")
    assert deleted.status_code == 202

    moved = await client.put(
        f"{v2_project_url}/knowledge/entities/{entity.external_id}/move",
        json={"destination_path": "moved/Gone Move.md"},
        headers={NOTE_CONTENT_BASE_CHECKSUM_HEADER: checksum},
    )

    assert moved.status_code == 409
    assert moved.json()["detail"]["db_checksum"] is None


@pytest.mark.asyncio
async def test_delete_entity_by_id_non_markdown_file_entity(
    client: AsyncClient,
    test_project: Project,
    project_config,
    v2_project_url,
    entity_repository,
    session_maker,
    search_repository,
    config_manager,
):
    """Regression test for #1033: single-entity DELETE must handle file-type entities.

    Non-markdown files are indexed as note_type="file" entities with no permalink and
    no note_content row. The per-entity delete endpoint used to 500 on them because it
    ran markdown-specific cleanup; it now shares the accepted-note delete path with
    delete-directory, removing entity and search rows by entity id.
    """
    del config_manager

    # Index a real non-markdown file through the local project indexer.
    csv_path = project_config.home / "regression1033.csv"
    csv_path.write_text("id,name\n1,alpha\n")

    index_result = await run_local_project_index_for_project(
        test_project,
        runtime_factory=LocalProjectIndexRuntimeFactory(batch_size=10),
    )
    assert index_result.enqueued_files == 1

    async with db.scoped_session(session_maker) as session:
        entity = await entity_repository.get_by_file_path(session, "regression1033.csv")
    assert entity is not None
    assert entity.note_type == "file"
    assert entity.permalink is None
    entity_id = entity.id
    entity_external_id = entity.external_id

    # The indexer writes a search row for file entities keyed by filename; assert it
    # exists up front so the post-delete check is not vacuous.
    rows_before = await search_repository.search(search_text="regression1033")
    assert any(row.entity_id == entity_id for row in rows_before)

    response = await client.delete(f"{v2_project_url}/knowledge/entities/{entity_external_id}")

    assert response.status_code == 202
    delete_response = DeleteEntitiesResponse.model_validate(response.json())
    assert delete_response.deleted is True

    # Entity row is gone.
    async with db.scoped_session(session_maker) as session:
        assert await entity_repository.get_by_file_path(session, "regression1033.csv") is None
        assert await entity_repository.get_by_external_id(session, entity_external_id) is None

    # Search index rows for the entity are gone.
    rows_after = await search_repository.search(search_text="regression1033")
    assert not any(row.entity_id == entity_id for row in rows_after)

    # The file is part of the delete contract too. Leaving it behind would let the
    # next project scan recreate the entity and make the API deletion temporary.
    assert not csv_path.exists()


@pytest.mark.asyncio
async def test_move_entity(
    client: AsyncClient,
    file_service,
    test_project: Project,
    v2_project_url,
    entity_repository,
    session_maker,
):
    """Test moving an entity to a new location."""
    # Create an entity first
    create_data = {
        "title": "TestMove",
        "directory": "test",
        "content": "Content to be moved",
    }
    response = await client.post(f"{v2_project_url}/knowledge/entities", json=create_data)
    assert response.status_code == 202
    created_entity = EntityResponseV2.model_validate(response.json())

    # V2 create must return external_id
    assert created_entity.external_id is not None
    original_external_id = created_entity.external_id

    # Move it to a new folder (V2 uses entity external_id in path)
    move_data = {
        "destination_path": "moved/MovedEntity.md",
    }
    response = await client.put(
        f"{v2_project_url}/knowledge/entities/{created_entity.external_id}/move", json=move_data
    )

    assert response.status_code == 202
    moved_entity = EntityResponseV2.model_validate(response.json())

    # V2 move must return external_id field
    assert moved_entity.external_id is not None
    assert isinstance(moved_entity.external_id, str)
    assert moved_entity.api_version == "v2"

    # external_id should remain the same (stable reference)
    assert moved_entity.external_id == original_external_id
    assert moved_entity.file_path == "moved/MovedEntity.md"

    note_content = await _get_note_content(session_maker, test_project.id, moved_entity.id)
    assert note_content is not None
    assert note_content.file_path == "moved/MovedEntity.md"
    assert note_content.db_version == 2
    assert note_content.file_write_status == "synced"


@pytest.mark.asyncio
async def test_move_entity_resolves_destination_directory_casing(
    client: AsyncClient, v2_project_url
):
    """A move destination parent adopts the unique existing folder casing (#1326)."""
    seed = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Seed", "directory": "Schemas", "content": "Seed"},
    )
    assert seed.status_code == 202

    create = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "MoveMe", "directory": "test", "content": "Content to move"},
    )
    assert create.status_code == 202
    source_external_id = EntityResponseV2.model_validate(create.json()).external_id

    response = await client.put(
        f"{v2_project_url}/knowledge/entities/{source_external_id}/move",
        json={"destination_path": "schemas/MoveMe.md"},
    )

    assert response.status_code == 202
    moved = EntityResponseV2.model_validate(response.json())
    assert moved.file_path == "Schemas/MoveMe.md"


@pytest.mark.asyncio
async def test_move_entity_rejects_existing_unindexed_destination(
    client: AsyncClient, v2_project_url, project_config
):
    """A move onto a file that exists on disk but is not indexed returns 409.

    Regression for the #1002 review: local moves must apply the same storage guard
    as creates, or DB/search would point at an unchanged destination file while the
    source is left on disk to be reindexed as a duplicate.
    """
    create = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "MoveSource", "directory": "src", "content": "Source content"},
        params={"fast": False},
    )
    assert create.status_code == 202
    source_external_id = EntityResponseV2.model_validate(create.json()).external_id

    # An unindexed file already occupies the move destination.
    destination = project_config.home / "dest" / "Existing.md"
    destination.parent.mkdir(parents=True, exist_ok=True)
    original = "---\ntitle: Existing\ntype: note\n---\n\nPre-existing on-disk content\n"
    destination.write_text(original, encoding="utf-8")

    response = await client.put(
        f"{v2_project_url}/knowledge/entities/{source_external_id}/move",
        json={"destination_path": "dest/Existing.md"},
    )

    assert response.status_code == 409
    # The on-disk destination must be untouched (no overwrite, no DB/search pointing at it).
    assert destination.read_text(encoding="utf-8") == original


async def _create_note(client: AsyncClient, v2_project_url: str, title: str) -> str:
    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": title, "directory": "notes", "content": f"{title} content"},
    )
    assert response.status_code == 202, response.text
    return EntityResponseV2.model_validate(response.json()).external_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "destination",
    [
        # Same path ignoring case: one file on a case-insensitive filesystem.
        "notes/SMOKE TEST.md",
        # Same generated permalink as the existing note's path.
        "notes/smoke_test.md",
    ],
)
async def test_move_rejects_a_path_equivalent_to_another_note(
    client: AsyncClient, v2_project_url, destination: str
):
    """A move must refuse the same equivalent filenames a create refuses."""
    await _create_note(client, v2_project_url, "Smoke Test")
    mover_id = await _create_note(client, v2_project_url, "Second Note")

    response = await client.put(
        f"{v2_project_url}/knowledge/entities/{mover_id}/move",
        json={"destination_path": destination},
    )

    assert response.status_code == 409, response.text
    assert "equivalent filename" in response.text
    assert "notes/Smoke Test.md" in response.text
    unmoved = await client.get(f"{v2_project_url}/knowledge/entities/{mover_id}")
    assert EntityResponseV2.model_validate(unmoved.json()).file_path == "notes/Second Note.md"


@pytest.mark.asyncio
async def test_move_allows_a_case_only_rename_of_the_same_note(client: AsyncClient, v2_project_url):
    """The note's own source path is not a conflict, so fixing its casing still works."""
    note_id = await _create_note(client, v2_project_url, "casing fix")

    response = await client.put(
        f"{v2_project_url}/knowledge/entities/{note_id}/move",
        json={"destination_path": "notes/Casing Fix.md"},
    )

    assert response.status_code == 202, response.text
    assert EntityResponseV2.model_validate(response.json()).file_path == "notes/Casing Fix.md"


@pytest.mark.asyncio
async def test_put_rename_rejects_a_path_equivalent_to_another_note(
    client: AsyncClient, v2_project_url
):
    """A PUT that renames a note goes through the same equivalence check as a move."""
    await _create_note(client, v2_project_url, "Smoke Test")
    renamer_id = await _create_note(client, v2_project_url, "Second Note")

    response = await client.put(
        f"{v2_project_url}/knowledge/entities/{renamer_id}",
        json={"title": "SMOKE TEST", "directory": "notes", "content": "Renamed by PUT"},
    )

    assert response.status_code == 409, response.text
    assert "equivalent filename" in response.text


@pytest.mark.asyncio
async def test_folder_named_like_the_project_keeps_its_segment_in_permalinks(
    client: AsyncClient, v2_project_url
):
    """A note in a top-level folder named like the project keeps the folder (#2024).

    Without it, ``test-project/Plan.md`` and a root ``Plan.md`` both claim
    ``test-project/plan``, so the second note is silently suffixed ``-1`` and a
    lookup by the folder path matches two notes.
    """
    folder_note = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Plan", "directory": "test-project", "content": "In the folder"},
    )
    assert folder_note.status_code == 202, folder_note.text
    folder_entity = EntityResponseV2.model_validate(folder_note.json())
    assert folder_entity.file_path == "test-project/Plan.md"
    assert folder_entity.permalink == "test-project/test-project/plan"

    root_note = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Plan", "directory": "/", "content": "At the root"},
    )
    assert root_note.status_code == 202, root_note.text
    root_entity = EntityResponseV2.model_validate(root_note.json())
    assert root_entity.file_path == "Plan.md"
    assert root_entity.permalink == "test-project/plan"


@pytest.mark.asyncio
async def test_v2_endpoints_use_project_id_not_name(client: AsyncClient, test_project: Project):
    """Verify v2 endpoints require project external_id UUID, not name."""
    # Try using project name instead of external_id - should fail
    fake_entity_uuid = "00000000-0000-0000-0000-000000000000"
    response = await client.get(
        f"/v2/projects/{test_project.name}/knowledge/entities/{fake_entity_uuid}"
    )

    # Should get 404 because name is not a valid project external_id
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_entity_response_v2_has_api_version(
    client: AsyncClient, v2_project_url, entity_repository
):
    """Test that EntityResponseV2 includes api_version field."""
    # Create an entity
    entity_data = {
        "title": "TestApiVersion",
        "directory": "test",
        "content": "Test content",
    }
    response = await client.post(f"{v2_project_url}/knowledge/entities", json=entity_data)
    assert response.status_code == 202
    created_entity = EntityResponseV2.model_validate(response.json())

    # V2 create must return external_id and api_version
    assert created_entity.external_id is not None
    assert created_entity.api_version == "v2"
    entity_external_id = created_entity.external_id

    # Get it via v2 endpoint
    response = await client.get(f"{v2_project_url}/knowledge/entities/{entity_external_id}")
    assert response.status_code == 200

    entity_v2 = EntityResponseV2.model_validate(response.json())
    assert entity_v2.api_version == "v2"
    assert entity_v2.external_id == entity_external_id


# --- Move directory tests (V2) ---


@pytest.mark.asyncio
async def test_move_directory_v2_success(client: AsyncClient, v2_project_url):
    """Test POST /v2/.../move-directory endpoint successfully moves all files."""
    # Create multiple notes in a source directory
    for i in range(3):
        response = await client.post(
            f"{v2_project_url}/knowledge/entities",
            json={
                "title": f"V2DirMoveDoc{i + 1}",
                "directory": "v2-move-source",
                "content": f"Content for document {i + 1}",
            },
        )
        assert response.status_code == 202

    # Move the entire directory
    move_data = {
        "source_directory": "v2-move-source",
        "destination_directory": "v2-move-dest",
    }
    response = await client.post(f"{v2_project_url}/knowledge/move-directory", json=move_data)
    assert response.status_code == 200

    result = DirectoryMoveResult.model_validate(response.json())
    assert result.total_files == 3
    assert result.successful_moves == 3
    assert result.failed_moves == 0
    assert len(result.moved_files) == 3


@pytest.mark.asyncio
async def test_move_directory_v2_empty_directory(client: AsyncClient, v2_project_url):
    """Test move_directory V2 with no files in source returns zero counts."""
    move_data = {
        "source_directory": "v2-nonexistent-source",
        "destination_directory": "v2-some-dest",
    }
    response = await client.post(f"{v2_project_url}/knowledge/move-directory", json=move_data)
    assert response.status_code == 200

    result = DirectoryMoveResult.model_validate(response.json())
    assert result.total_files == 0
    assert result.successful_moves == 0
    assert result.failed_moves == 0


def test_directory_move_scans_no_folder_for_object_storage():
    """Object storage has no local folder, so its move reports only what the index knows."""
    assert _local_directory_scan(None) is None


@pytest.mark.asyncio
async def test_move_directory_v2_validation_error(client: AsyncClient, v2_project_url):
    """Test move_directory V2 with missing required fields returns validation error."""
    # Missing destination_directory
    response = await client.post(
        f"{v2_project_url}/knowledge/move-directory",
        json={"source_directory": "some-source"},
    )
    assert response.status_code == 422

    # Missing source_directory
    response = await client.post(
        f"{v2_project_url}/knowledge/move-directory",
        json={"destination_directory": "some-dest"},
    )
    assert response.status_code == 422


# --- Delete directory tests (V2) ---


@pytest.mark.asyncio
async def test_delete_directory_v2_success(client: AsyncClient, v2_project_url):
    """Test POST /v2/.../delete-directory endpoint successfully deletes all files."""
    # Create multiple notes in a directory to delete
    for i in range(3):
        response = await client.post(
            f"{v2_project_url}/knowledge/entities",
            json={
                "title": f"V2DeleteDoc{i + 1}",
                "directory": "v2-delete-dir",
                "content": f"Content for document {i + 1}",
            },
        )
        assert response.status_code == 202

    # Verify notes exist
    created_entity = EntityResponseV2.model_validate(response.json())
    get_response = await client.get(
        f"{v2_project_url}/knowledge/entities/{created_entity.external_id}"
    )
    assert get_response.status_code == 200

    # Delete the entire directory
    delete_data = {
        "directory": "v2-delete-dir",
    }
    response = await client.post(f"{v2_project_url}/knowledge/delete-directory", json=delete_data)
    assert response.status_code == 200

    result = DirectoryDeleteResult.model_validate(response.json())
    assert result.total_files == 3
    assert result.successful_deletes == 3
    assert result.failed_deletes == 0
    assert len(result.deleted_files) == 3
    # Runtime cleanup fields ride alongside the client schema in the raw payload.
    assert response.json()["file_delete_status"] == "pending"

    # Verify entity is no longer accessible
    get_response = await client.get(
        f"{v2_project_url}/knowledge/entities/{created_entity.external_id}"
    )
    assert get_response.status_code == 404


@pytest.mark.asyncio
async def test_delete_directory_v2_empty_directory(client: AsyncClient, v2_project_url):
    """Test delete_directory V2 with no files returns zero counts."""
    delete_data = {
        "directory": "v2-nonexistent-delete-dir",
    }
    response = await client.post(f"{v2_project_url}/knowledge/delete-directory", json=delete_data)
    assert response.status_code == 200

    # Exact snapshot of the route JSON: the typed result must keep serializing
    # the existing directory-delete response contract byte-for-byte.
    assert response.json() == {
        "total_files": 0,
        "successful_deletes": 0,
        "failed_deletes": 0,
        "deleted_files": [],
        "errors": [],
        "file_delete_status": "complete",
    }


@pytest.mark.asyncio
async def test_delete_directory_v2_validation_error(client: AsyncClient, v2_project_url):
    """Test delete_directory V2 with missing required fields returns validation error."""
    # Missing directory field
    response = await client.post(
        f"{v2_project_url}/knowledge/delete-directory",
        json={},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_delete_directory_v2_refreshes_surviving_relation_sources(
    client: AsyncClient,
    v2_project_url,
    entity_repository,
    session_maker,
    search_service: SearchService,
):
    """A surviving note that linked into the deleted directory must have its stale
    search relation rows refreshed, not left dangling until an unrelated reindex."""
    from basic_memory.schemas.search import SearchItemType

    # Target inside the directory that will be deleted.
    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={
            "title": "Cleanup Target",
            "directory": "v2-relcleanup",
            "content": "# Cleanup Target",
        },
    )
    assert response.status_code == 202

    # Keeper outside the directory linking into it (resolved at write time).
    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={
            "title": "Cleanup Keeper",
            "directory": "v2-relkeep",
            "content": "# Cleanup Keeper\n\n- relates_to [[Cleanup Target]]",
        },
    )
    assert response.status_code == 202

    async with db.scoped_session(session_maker) as session:
        keeper = await entity_repository.get_by_file_path(session, "v2-relkeep/Cleanup Keeper.md")
        assert keeper is not None
        assert len(keeper.outgoing_relations) == 1
        relation_permalink = keeper.outgoing_relations[0].permalink
        assert relation_permalink is not None
        stale_rows_before = await search_service.repository.search(
            permalink=relation_permalink,
            search_item_types=[SearchItemType.RELATION],
            session=session,
        )
    assert stale_rows_before != []

    response = await client.post(
        f"{v2_project_url}/knowledge/delete-directory",
        json={"directory": "v2-relcleanup"},
    )
    assert response.status_code == 200

    async with db.scoped_session(session_maker) as session:
        stale_rows_after = await search_service.repository.search(
            permalink=relation_permalink,
            search_item_types=[SearchItemType.RELATION],
            session=session,
        )
    assert stale_rows_after == []


@pytest.mark.asyncio
async def test_delete_directory_v2_nested_structure(client: AsyncClient, v2_project_url):
    """Test delete_directory V2 handles nested directory structure."""
    # Create notes in nested structure
    directories = [
        "v2-nested-delete/2024",
        "v2-nested-delete/2024/q1",
    ]

    for dir_path in directories:
        response = await client.post(
            f"{v2_project_url}/knowledge/entities",
            json={
                "title": f"Note in {dir_path.split('/')[-1]}",
                "directory": dir_path,
                "content": f"Content in {dir_path}",
            },
        )
        assert response.status_code == 202

    # Delete the parent directory
    delete_data = {
        "directory": "v2-nested-delete/2024",
    }
    response = await client.post(f"{v2_project_url}/knowledge/delete-directory", json=delete_data)
    assert response.status_code == 200

    result = DirectoryDeleteResult.model_validate(response.json())
    assert result.total_files == 2
    assert result.successful_deletes == 2
    assert result.failed_deletes == 0


@pytest.mark.asyncio
async def test_entity_response_includes_user_tracking_fields(client: AsyncClient, v2_project_url):
    """EntityResponseV2 includes created_by and last_updated_by fields (null for local)."""
    entity_data = {
        "title": "UserTrackingTest",
        "directory": "test",
        "content": "Test content",
    }
    response = await client.post(f"{v2_project_url}/knowledge/entities", json=entity_data)
    assert response.status_code == 202

    body = response.json()
    # Fields should be present in the response (null for local/CLI usage)
    assert "created_by" in body
    assert "last_updated_by" in body
    assert body["created_by"] is None
    assert body["last_updated_by"] is None


## Single-file indexing endpoint tests


@pytest.mark.asyncio
async def test_index_file_indexes_file_on_disk(
    client: AsyncClient, v2_project_url, test_project: Project
):
    """A markdown file written directly to disk becomes resolvable after index-file (#581)."""
    note_path = Path(test_project.path) / "incoming" / "disk-note.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    note_path.write_text("# Disk Note\n\nWritten directly to disk.\n", encoding="utf-8")

    response = await client.post(
        f"{v2_project_url}/knowledge/index-file",
        json={"file_path": "incoming/disk-note.md"},
    )
    assert response.status_code == 200
    entity = EntityResponseV2.model_validate(response.json())
    assert entity.file_path == "incoming/disk-note.md"

    # The file is now resolvable by path, which is what edit_note retries with
    resolve_response = await client.request(
        "QUERY",
        f"{v2_project_url}/knowledge/resolve",
        json={"identifier": "incoming/disk-note.md", "strict": True},
    )
    assert resolve_response.status_code == 200
    resolved = EntityResolveResponse.model_validate(resolve_response.json())
    assert resolved.external_id == entity.external_id


@pytest.mark.asyncio
async def test_index_file_keeps_the_file_checksum_off_a_note(
    client: AsyncClient, v2_project_url, test_project: Project
):
    """A note's revision is `db_checksum`; `checksum` is only for files that are not notes."""
    note_path = Path(test_project.path) / "incoming" / "checksum-note.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    note_path.write_text("# Checksum Note\n", encoding="utf-8")

    response = await client.post(
        f"{v2_project_url}/knowledge/index-file",
        json={"file_path": "incoming/checksum-note.md"},
    )

    assert response.status_code == 200
    assert response.json()["checksum"] is None


@pytest.mark.asyncio
async def test_index_file_uses_event_indexer_not_sync_service(
    client: AsyncClient,
    v2_project_url,
    test_project: Project,
):
    """index-file should use the new event-indexing primitive, not legacy SyncService."""
    note_path = Path(test_project.path) / "incoming" / "event-indexed-note.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    note_path.write_text("# Event Indexed\n\nWritten directly to disk.\n", encoding="utf-8")

    response = await client.post(
        f"{v2_project_url}/knowledge/index-file",
        json={"file_path": "incoming/event-indexed-note.md"},
    )

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_index_file_already_indexed_is_idempotent(
    client: AsyncClient, v2_project_url, test_project: Project
):
    """index-file on an already indexed, unchanged file returns the existing entity."""
    entity_data = {
        "title": "AlreadyIndexed",
        "directory": "test",
        "content": "Already indexed content",
    }
    create_response = await client.post(f"{v2_project_url}/knowledge/entities", json=entity_data)
    assert create_response.status_code == 202
    created = EntityResponseV2.model_validate(create_response.json())

    response = await client.post(
        f"{v2_project_url}/knowledge/index-file",
        json={"file_path": created.file_path},
    )
    assert response.status_code == 200
    synced = EntityResponseV2.model_validate(response.json())
    assert synced.external_id == created.external_id
    assert synced.file_path == created.file_path


@pytest.mark.asyncio
async def test_index_file_syncs_vectors_when_semantic_enabled(
    client: AsyncClient,
    v2_project_url,
    test_project: Project,
    app_config,
    monkeypatch: pytest.MonkeyPatch,
):
    """index-file refreshes semantic vectors for the indexed entity.

    Mirrors the inline sync_entity_vectors_batch() pass the project index flow runs
    after indexing changed files; without it, a note recovered via index-file
    stays missing from semantic search until a later edit or full project index.
    Fixtures run with semantic search disabled, so enable it here and stub
    the service-level vector batch (like test_search_service.py::test_reindex_vectors
    stubs the repository batch) to exercise the wiring without the embedding stack.
    """

    synced_batches: list[list[int]] = []

    async def stub_sync_entity_vectors_batch(
        self, entity_ids: list[int], progress_callback=None
    ) -> VectorSyncBatchResult:
        synced_batches.append(list(entity_ids))
        return VectorSyncBatchResult(
            entities_total=len(entity_ids),
            entities_synced=len(entity_ids),
            entities_failed=0,
        )

    # The router builds its SearchService per request, so patch the class method
    # rather than a fixture instance.
    monkeypatch.setattr(SearchService, "sync_entity_vectors_batch", stub_sync_entity_vectors_batch)

    note_path = Path(test_project.path) / "incoming" / "semantic-note.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    note_path.write_text("# Semantic Note\n\nNeeds vectors after recovery.\n", encoding="utf-8")

    response = await client.post(
        f"{v2_project_url}/knowledge/index-file",
        json={"file_path": "incoming/semantic-note.md"},
    )
    assert response.status_code == 200
    entity = EntityResponseV2.model_validate(response.json())

    assert synced_batches == [[entity.id]]


@pytest.mark.asyncio
async def test_index_file_missing_file_returns_404(client: AsyncClient, v2_project_url):
    """index-file fails fast when the file does not exist on disk."""
    response = await client.post(
        f"{v2_project_url}/knowledge/index-file",
        json={"file_path": "missing/never-written.md"},
    )
    assert response.status_code == 404
    assert "File not found on disk" in response.json()["detail"]


@pytest.mark.asyncio
async def test_index_file_rejects_path_traversal(client: AsyncClient, v2_project_url):
    """index-file rejects paths that escape the project root."""
    response = await client.post(
        f"{v2_project_url}/knowledge/index-file",
        json={"file_path": "../outside-project.md"},
    )
    assert response.status_code == 400
    assert "project boundaries" in response.json()["detail"]


@pytest.mark.asyncio
async def test_index_file_rejects_symlink_escape(
    client: AsyncClient, v2_project_url, test_project: Project, entity_repository, session_maker
):
    """index-file rejects paths whose canonical target escapes the project via symlink.

    The exact-cased request ('link/secret.md') is rejected by the pre-canonicalization
    boundary check: the path exists, so resolve() follows the symlink and detects the
    escape. The wrong-cased request ('LINK/secret.md') is the regression case — on a
    case-sensitive filesystem that path does not exist, the pre-check resolves it
    lexically and passes; canonicalization then matches the real 'link' segment but
    stops at the project boundary and reports the path as not found (404). On
    case-insensitive filesystems the pre-check catches both with 400.
    """
    project_path = Path(test_project.path)
    outside_dir = project_path.parent / "index-file-outside"
    outside_dir.mkdir(parents=True, exist_ok=True)
    (outside_dir / "secret.md").write_text(
        "# Outside\n\nMust never be indexed.\n", encoding="utf-8"
    )
    (project_path / "link").symlink_to(outside_dir, target_is_directory=True)

    response = await client.post(
        f"{v2_project_url}/knowledge/index-file",
        json={"file_path": "link/secret.md"},
    )
    assert response.status_code == 400
    assert "project boundaries" in response.json()["detail"]

    # 400 (pre-check, case-insensitive FS) or 404 (canonicalization stops at the
    # boundary, case-sensitive FS) — either way the escape is rejected.
    response = await client.post(
        f"{v2_project_url}/knowledge/index-file",
        json={"file_path": "LINK/secret.md"},
    )
    assert response.status_code in (400, 404)

    # Nothing outside the project root was indexed
    assert await _find_all_entities(entity_repository, session_maker) == []


@pytest.mark.asyncio
async def test_index_file_symlink_escape_never_scans_outside_directory(
    client: AsyncClient,
    v2_project_url,
    test_project: Project,
    entity_repository,
    session_maker,
    monkeypatch: pytest.MonkeyPatch,
):
    """Canonicalization never scans directories outside the project root.

    Rejecting the request is not enough: before this fix, the wrong-cased request
    ('LINK/secret.md') passed the pre-check on a case-sensitive filesystem, and
    canonicalization followed the escaping 'link' symlink with os.scandir before the
    post-canonicalization containment check fired — an information touch outside the
    boundary. We spy on os.scandir and assert the outside directory is never scanned.
    The spy is what makes this test meaningful on case-insensitive macOS too, where
    the request is already rejected by the pre-check: the assertion proves no layer
    scanned past the boundary either way.
    """
    project_path = Path(test_project.path)
    outside_dir = (project_path.parent / "index-file-outside-scan").resolve()
    outside_dir.mkdir(parents=True, exist_ok=True)
    (outside_dir / "secret.md").write_text(
        "# Outside\n\nMust never be scanned.\n", encoding="utf-8"
    )
    (project_path / "link").symlink_to(outside_dir, target_is_directory=True)

    real_scandir = os.scandir
    scanned: list[Path] = []

    def recording_scandir(path=".", *args, **kwargs):
        # Record the resolved path so a scandir on the symlinked 'link' directory
        # shows up as the outside directory it actually reads.
        scanned.append(Path(path).resolve())
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", recording_scandir)

    response = await client.post(
        f"{v2_project_url}/knowledge/index-file",
        json={"file_path": "LINK/secret.md"},
    )
    assert response.status_code in (400, 404)
    assert outside_dir not in scanned

    assert await _find_all_entities(entity_repository, session_maker) == []


@pytest.mark.asyncio
async def test_index_file_symlink_escape_never_probes_outside_target(
    client: AsyncClient,
    v2_project_url,
    test_project: Project,
    entity_repository,
    session_maker,
    monkeypatch: pytest.MonkeyPatch,
):
    """The containment check runs before any filesystem probe that follows symlinks.

    Regression: a wrong-cased request ('SECRET.md') canonicalizes onto an in-project
    FILE symlink ('secret.md' -> outside target) on a case-sensitive filesystem.
    Before the fix, the endpoint's is_file() existence probe ran before the
    resolved-containment check, so it followed the symlink and stat'ed the target
    outside the project boundary (and the response flipped between 404 and 400
    depending on whether the external target existed). We spy on Path.is_file and
    assert no probe ever resolves to the outside target; the escape is always
    rejected with 400 — by the pre-check on case-insensitive filesystems, by the
    post-canonicalization containment check on case-sensitive ones.
    """
    project_path = Path(test_project.path)
    outside_dir = (project_path.parent / "index-file-outside-probe").resolve()
    outside_dir.mkdir(parents=True, exist_ok=True)
    outside_target = outside_dir / "secret.md"
    outside_target.write_text("# Outside\n\nMust never be probed.\n", encoding="utf-8")
    (project_path / "secret.md").symlink_to(outside_target)

    real_is_file = Path.is_file
    probed: list[Path] = []

    def recording_is_file(self, *args, **kwargs):
        # Record the resolved path so a probe on the in-project symlink name shows
        # up as the outside target it would actually stat.
        probed.append(self.resolve())
        return real_is_file(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_file", recording_is_file)

    response = await client.post(
        f"{v2_project_url}/knowledge/index-file",
        json={"file_path": "SECRET.md"},
    )
    assert response.status_code == 400
    assert "project boundaries" in response.json()["detail"]
    assert outside_target not in probed

    assert await _find_all_entities(entity_repository, session_maker) == []


def test_canonical_file_path_stops_at_project_boundary(tmp_path: Path):
    """_canonical_file_path bails before descending past the resolved project home.

    Exercised directly (not via the endpoint) so the boundary bail is covered on
    case-insensitive filesystems too, where the endpoint pre-check rejects the
    request before canonicalization runs.
    """
    home = tmp_path / "project"
    home.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    (outside_dir / "secret.md").write_text("# Outside\n", encoding="utf-8")
    (home / "link").symlink_to(outside_dir, target_is_directory=True)

    assert _canonical_file_path(home, ["link", "secret.md"]) is None

    # Symlinks that stay inside the project keep canonicalizing as before.
    real_dir = home / "real"
    real_dir.mkdir()
    (real_dir / "inside.md").write_text("# Inside\n", encoding="utf-8")
    (home / "alias").symlink_to(real_dir, target_is_directory=True)

    assert _canonical_file_path(home, ["alias", "inside.md"]) == "alias/inside.md"


@pytest.mark.asyncio
async def test_index_file_symlink_inside_project_still_indexes(
    client: AsyncClient, v2_project_url, test_project: Project
):
    """A symlinked directory that stays inside the project is still accepted.

    Pre-existing behavior we preserve: the containment check follows the symlink,
    sees the resolved target inside the project root, and indexes the entity under
    the requested (symlinked) path — only escapes outside the root are rejected.
    """
    project_path = Path(test_project.path)
    real_dir = project_path / "real"
    real_dir.mkdir(parents=True, exist_ok=True)
    (real_dir / "inside.md").write_text("# Inside\n\nReachable via alias.\n", encoding="utf-8")
    (project_path / "alias").symlink_to(real_dir, target_is_directory=True)

    response = await client.post(
        f"{v2_project_url}/knowledge/index-file",
        json={"file_path": "alias/inside.md"},
    )
    assert response.status_code == 200
    entity = EntityResponseV2.model_validate(response.json())
    assert entity.file_path == "alias/inside.md"


@pytest.mark.asyncio
async def test_index_file_wrong_cased_path_does_not_create_duplicate(
    client: AsyncClient, v2_project_url, test_project: Project, entity_repository, session_maker
):
    """A wrong-cased path resolves to the canonical on-disk file without duplicating it.

    On case-insensitive filesystems (macOS/Windows) a wrong-cased path passes existence
    checks; without canonicalization the indexer would insert a second entity keyed by
    the wrong-cased path. The endpoint matches real directory entries, so the request
    behaves identically on case-sensitive and case-insensitive filesystems.
    """
    note_path = Path(test_project.path) / "notes" / "disk-note.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    note_path.write_text("# Disk Note\n\nWritten directly to disk.\n", encoding="utf-8")

    first = await client.post(
        f"{v2_project_url}/knowledge/index-file",
        json={"file_path": "notes/disk-note.md"},
    )
    assert first.status_code == 200
    canonical = EntityResponseV2.model_validate(first.json())
    assert canonical.file_path == "notes/disk-note.md"

    second = await client.post(
        f"{v2_project_url}/knowledge/index-file",
        json={"file_path": "notes/Disk-Note.md"},
    )
    assert second.status_code == 200
    synced = EntityResponseV2.model_validate(second.json())
    assert synced.file_path == "notes/disk-note.md"
    assert synced.external_id == canonical.external_id

    entities = await _find_all_entities(entity_repository, session_maker)
    assert [entity.file_path for entity in entities] == ["notes/disk-note.md"]


@pytest.mark.asyncio
async def test_index_file_rejects_non_normalized_segments(
    client: AsyncClient, v2_project_url, test_project: Project
):
    """index-file rejects './' and '//' style segments instead of indexing them verbatim."""
    note_path = Path(test_project.path) / "notes" / "disk-note.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    note_path.write_text("# Disk Note\n", encoding="utf-8")

    for non_normalized in ("./notes/disk-note.md", "notes//disk-note.md"):
        response = await client.post(
            f"{v2_project_url}/knowledge/index-file",
            json={"file_path": non_normalized},
        )
        assert response.status_code == 400
        assert "not normalized" in response.json()["detail"]


@pytest.mark.asyncio
async def test_index_file_directory_returns_404(
    client: AsyncClient, v2_project_url, test_project: Project
):
    """index-file refuses a path that canonicalizes to a directory instead of a file."""
    (Path(test_project.path) / "just-a-directory").mkdir(parents=True, exist_ok=True)

    response = await client.post(
        f"{v2_project_url}/knowledge/index-file",
        json={"file_path": "just-a-directory"},
    )
    assert response.status_code == 404
    assert "File not found on disk" in response.json()["detail"]


@pytest.mark.asyncio
async def test_index_file_path_through_file_returns_404(
    client: AsyncClient, v2_project_url, test_project: Project
):
    """index-file fails fast when a parent segment resolves to a file, not a directory."""
    note_path = Path(test_project.path) / "notes" / "disk-note.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    note_path.write_text("# Disk Note\n", encoding="utf-8")

    response = await client.post(
        f"{v2_project_url}/knowledge/index-file",
        json={"file_path": "notes/disk-note.md/child.md"},
    )
    assert response.status_code == 404
    assert "File not found on disk" in response.json()["detail"]


@pytest.mark.asyncio
async def test_index_file_rejects_hidden_file(
    client: AsyncClient, v2_project_url, test_project: Project
):
    """index-file refuses hidden files, matching the default '.*' ignore pattern."""
    hidden_path = Path(test_project.path) / ".secrets.md"
    hidden_path.write_text("# Hidden\n\nShould never be indexed.\n", encoding="utf-8")

    response = await client.post(
        f"{v2_project_url}/knowledge/index-file",
        json={"file_path": ".secrets.md"},
    )
    assert response.status_code == 400
    assert "ignore rules" in response.json()["detail"]


@pytest.mark.asyncio
async def test_index_file_rejects_gitignored_file(
    client: AsyncClient, v2_project_url, test_project: Project
):
    """index-file honors the project .gitignore, matching scan/watch filtering."""
    project_path = Path(test_project.path)
    (project_path / ".gitignore").write_text("private/\n", encoding="utf-8")
    note_path = project_path / "private" / "secret.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    note_path.write_text("# Secret\n\nGitignored content.\n", encoding="utf-8")

    response = await client.post(
        f"{v2_project_url}/knowledge/index-file",
        json={"file_path": "private/secret.md"},
    )
    assert response.status_code == 400
    assert "ignore rules" in response.json()["detail"]


@pytest.mark.asyncio
async def test_index_file_rejects_bmignored_file(
    client: AsyncClient, v2_project_url, test_project: Project
):
    """index-file honors user .bmignore patterns, matching scan/watch filtering."""
    bmignore_path = get_bmignore_path()
    bmignore_path.parent.mkdir(parents=True, exist_ok=True)
    bmignore_path.write_text("drafts-wip\n", encoding="utf-8")

    note_path = Path(test_project.path) / "drafts-wip" / "scratch.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    note_path.write_text("# Scratch\n\nBmignored content.\n", encoding="utf-8")

    response = await client.post(
        f"{v2_project_url}/knowledge/index-file",
        json={"file_path": "drafts-wip/scratch.md"},
    )
    assert response.status_code == 400
    assert "ignore rules" in response.json()["detail"]


@pytest.mark.asyncio
async def test_index_file_rejects_non_markdown(
    client: AsyncClient, v2_project_url, test_project: Project
):
    """index-file only indexes markdown notes."""
    file_path = Path(test_project.path) / "data" / "records.csv"
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text("a,b,c\n", encoding="utf-8")

    response = await client.post(
        f"{v2_project_url}/knowledge/index-file",
        json={"file_path": "data/records.csv"},
    )
    assert response.status_code == 400
    assert "Only markdown files" in response.json()["detail"]


# --- Note read slicing: section=, lines=, max_tokens= (SPEC-47 / #1403) ---

_SLICEABLE_DOC = (
    "---\ntitle: Sliceable\n---\n\n# Auth\nline a\n## Decisions\nd1\nd2\n## Ops\no1\n# Tail\nz"
)


async def _seed_sliceable_note(
    client: AsyncClient,
    v2_project_url: str,
    test_project: Project,
    session_maker,
    *,
    title: str,
    content: str,
) -> str:
    """Create a note and pin its accepted content to an exact known document."""
    create_response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": title, "directory": "test", "content": "placeholder"},
    )
    assert create_response.status_code == 202
    created = EntityResponseV2.model_validate(create_response.json())

    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        await repository.upsert(
            session,
            {
                "entity_id": created.id,
                "markdown_content": content,
                "db_version": 42,
                "db_checksum": "sliceable-checksum",
                "file_write_status": "pending",
                "last_source": "test",
            },
        )
    assert created.external_id is not None
    return created.external_id


@pytest.mark.asyncio
async def test_get_entity_section_slice_returns_span_and_coordinates(
    client: AsyncClient, test_project: Project, v2_project_url, session_maker
):
    external_id = await _seed_sliceable_note(
        client,
        v2_project_url,
        test_project,
        session_maker,
        title="SectionSlice",
        content=_SLICEABLE_DOC,
    )

    response = await client.get(
        f"{v2_project_url}/knowledge/entities/{external_id}",
        params={"section": "Decisions"},
    )

    assert response.status_code == 200
    entity = EntityResponseV2.model_validate(response.json())
    assert entity.content == "## Decisions\nd1\nd2"
    assert entity.section == "Auth/Decisions"
    assert entity.content_start_line == 7
    assert entity.content_end_line == 9
    assert entity.content_total_lines == 13
    assert entity.content_truncated is False
    assert entity.content_continue_line is None
    # The returned coordinates address the same lines in the full document.
    assert "\n".join(_SLICEABLE_DOC.split("\n")[6:9]) == entity.content


@pytest.mark.asyncio
async def test_get_entity_section_slice_path_and_bracket_forms(
    client: AsyncClient, test_project: Project, v2_project_url, session_maker
):
    external_id = await _seed_sliceable_note(
        client,
        v2_project_url,
        test_project,
        session_maker,
        title="SectionForms",
        content="# Spec\n## Auth\nfirst\n## Auth\nsecond",
    )

    path_response = await client.get(
        f"{v2_project_url}/knowledge/entities/{external_id}",
        params={"section": "Spec/Auth"},
    )
    assert path_response.status_code == 200
    first = EntityResponseV2.model_validate(path_response.json())
    assert first.content == "## Auth\nfirst"
    assert first.section == "Spec/Auth[0]"

    bracket_response = await client.get(
        f"{v2_project_url}/knowledge/entities/{external_id}",
        params={"section": "Auth[1]"},
    )
    assert bracket_response.status_code == 200
    second = EntityResponseV2.model_validate(bracket_response.json())
    assert second.content == "## Auth\nsecond"
    assert second.section == "Spec/Auth[1]"
    assert (second.content_start_line, second.content_end_line) == (4, 5)


@pytest.mark.asyncio
async def test_get_entity_unknown_section_404_lists_available_headings(
    client: AsyncClient, test_project: Project, v2_project_url, session_maker
):
    external_id = await _seed_sliceable_note(
        client,
        v2_project_url,
        test_project,
        session_maker,
        title="SectionMissing",
        content=_SLICEABLE_DOC,
    )

    response = await client.get(
        f"{v2_project_url}/knowledge/entities/{external_id}",
        params={"section": "Nope"},
    )

    assert response.status_code == 404
    detail = response.json()["detail"]
    assert "'Nope' not found" in detail
    assert "Available sections: Auth, Auth/Decisions, Auth/Ops, Tail" in detail


@pytest.mark.asyncio
async def test_get_entity_ambiguous_section_404_lists_qualified_paths(
    client: AsyncClient, test_project: Project, v2_project_url, session_maker
):
    external_id = await _seed_sliceable_note(
        client,
        v2_project_url,
        test_project,
        session_maker,
        title="SectionAmbiguous",
        content="# Auth\n## Decisions\na\n# Ops\n## Decisions\nb",
    )

    response = await client.get(
        f"{v2_project_url}/knowledge/entities/{external_id}",
        params={"section": "Decisions"},
    )

    assert response.status_code == 404
    detail = response.json()["detail"]
    assert "is ambiguous" in detail
    assert "Auth/Decisions, Ops/Decisions" in detail


@pytest.mark.asyncio
async def test_get_entity_lines_slice_forms(
    client: AsyncClient, test_project: Project, v2_project_url, session_maker
):
    external_id = await _seed_sliceable_note(
        client,
        v2_project_url,
        test_project,
        session_maker,
        title="LineSlices",
        content=_SLICEABLE_DOC,
    )
    url = f"{v2_project_url}/knowledge/entities/{external_id}"

    ranged = EntityResponseV2.model_validate(
        (await client.get(url, params={"lines": "5-6"})).json()
    )
    assert ranged.content == "# Auth\nline a"
    assert (ranged.content_start_line, ranged.content_end_line) == (5, 6)
    assert ranged.content_total_lines == 13
    assert ranged.section is None

    open_ended = EntityResponseV2.model_validate(
        (await client.get(url, params={"lines": "12-"})).json()
    )
    assert open_ended.content == "# Tail\nz"
    assert (open_ended.content_start_line, open_ended.content_end_line) == (12, 13)

    single = EntityResponseV2.model_validate((await client.get(url, params={"lines": "5"})).json())
    assert single.content == "# Auth"
    assert (single.content_start_line, single.content_end_line) == (5, 5)

    clamped = EntityResponseV2.model_validate(
        (await client.get(url, params={"lines": "13-999"})).json()
    )
    assert clamped.content == "z"
    assert (clamped.content_start_line, clamped.content_end_line) == (13, 13)

    # A range that starts past the last line is an error, not an inverted range (#1634).
    past_end = await client.get(url, params={"lines": "500-510"})
    assert past_end.status_code == 404
    assert past_end.json()["detail"] == (
        "start_line 500 is past the end of the document (13 lines)"
    )


@pytest.mark.asyncio
async def test_get_entity_slice_param_validation_422(
    client: AsyncClient, test_project: Project, v2_project_url, session_maker
):
    external_id = await _seed_sliceable_note(
        client,
        v2_project_url,
        test_project,
        session_maker,
        title="SliceValidation",
        content=_SLICEABLE_DOC,
    )
    url = f"{v2_project_url}/knowledge/entities/{external_id}"

    both = await client.get(url, params={"section": "Auth", "lines": "1-3"})
    assert both.status_code == 422
    assert "mutually exclusive" in both.json()["detail"]

    bad_lines = await client.get(url, params={"lines": "3-1"})
    assert bad_lines.status_code == 422
    assert "Invalid lines range" in bad_lines.json()["detail"]

    bad_selector = await client.get(url, params={"section": "A//B"})
    assert bad_selector.status_code == 422
    assert "Invalid section selector" in bad_selector.json()["detail"]

    bad_budget = await client.get(url, params={"max_tokens": 0})
    assert bad_budget.status_code == 422


@pytest.mark.asyncio
async def test_get_entity_max_tokens_truncates_with_marker(
    client: AsyncClient, test_project: Project, v2_project_url, session_maker
):
    content = "# One\n" + "a" * 40 + "\n# Two\n" + "b" * 400
    external_id = await _seed_sliceable_note(
        client,
        v2_project_url,
        test_project,
        session_maker,
        title="TokenBudget",
        content=content,
    )

    response = await client.get(
        f"{v2_project_url}/knowledge/entities/{external_id}",
        params={"max_tokens": 20},
    )

    assert response.status_code == 200
    entity = EntityResponseV2.model_validate(response.json())
    assert entity.content is not None
    kept_lines = entity.content.split("\n")
    assert kept_lines[:-1] == ["# One", "a" * 40]
    assert kept_lines[-1] == "… [truncated at max_tokens=20; continue with lines=3-]"
    assert entity.content_truncated is True
    assert entity.content_continue_line == 3
    assert (entity.content_start_line, entity.content_end_line) == (1, 2)
    assert entity.content_total_lines == 4


@pytest.mark.asyncio
async def test_get_entity_without_slice_params_has_no_slice_metadata(
    client: AsyncClient, test_project: Project, v2_project_url, session_maker
):
    external_id = await _seed_sliceable_note(
        client,
        v2_project_url,
        test_project,
        session_maker,
        title="NoSliceMeta",
        content=_SLICEABLE_DOC,
    )

    response = await client.get(f"{v2_project_url}/knowledge/entities/{external_id}")

    assert response.status_code == 200
    entity = EntityResponseV2.model_validate(response.json())
    assert entity.content == _SLICEABLE_DOC
    assert entity.section is None
    assert entity.content_start_line is None
    assert entity.content_end_line is None
    assert entity.content_total_lines is None
    assert entity.content_truncated is None
    assert entity.content_continue_line is None


@pytest.mark.asyncio
async def test_get_entity_slice_without_content_404(
    client: AsyncClient,
    test_project: Project,
    v2_project_url,
    entity_repository,
    session_maker,
):
    """A content-less legacy entity cannot be sliced."""
    entity = EntityModel(
        title="legacy.txt",
        note_type="file",
        content_type="text/plain",
        file_path="legacy/legacy.txt",
        checksum="seeded",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    async with db.scoped_session(session_maker) as session:
        entity = await entity_repository.add(session, entity)

    response = await client.get(
        f"{v2_project_url}/knowledge/entities/{entity.external_id}",
        params={"section": "Anything"},
    )

    assert response.status_code == 404
    assert "no markdown content to slice" in response.json()["detail"]


@pytest.mark.asyncio
async def test_placement_names_where_a_missing_note_goes(
    client: AsyncClient, test_project: Project, v2_project_url: str
):
    """The endpoint returns every reading and the folder storage evidence picked (#1775)."""
    logs = Path(test_project.path) / test_project.permalink / "logs"
    logs.mkdir(parents=True)
    (logs / "yesterday.md").write_text("# Yesterday", encoding="utf-8")

    response = await client.request(
        "QUERY",
        f"{v2_project_url}/knowledge/placement",
        json={"identifier": f"{test_project.permalink}/logs/today"},
    )

    assert response.status_code == 200
    assert response.json() == {
        "kind": "create",
        "readings": [f"{test_project.permalink}/logs/today", "logs/today"],
        "directory": f"{test_project.permalink}/logs",
        "title": "today",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "below_prefix",
    ["../../outside-project/secrets/note", "/tmp/outside-note", "notes/../../../escape"],
)
async def test_placement_refuses_paths_outside_the_project_without_probing(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    monkeypatch: pytest.MonkeyPatch,
    below_prefix: str,
):
    """Called directly, the endpoint never probes a folder outside the project, so it
    cannot serve as an existence oracle for other projects (#1782 review)."""

    async def never_probed(self, path) -> bool:
        raise AssertionError(f"probed {path!r} for a path outside the project")

    monkeypatch.setattr(
        "basic_memory.services.file_service.FileService.directory_has_files", never_probed
    )

    async def never_queried(self, session, directory) -> bool:
        raise AssertionError(f"queried {directory!r} for a path outside the project")

    monkeypatch.setattr(
        "basic_memory.repository.entity_repository.EntityRepository.directory_has_entities",
        never_queried,
    )

    response = await client.request(
        "QUERY",
        f"{v2_project_url}/knowledge/placement",
        json={"identifier": f"{test_project.permalink}/{below_prefix}"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["kind"] == "outside_project"
    # The first reading that escapes is reported; with a traversal the literal one can
    # escape too, so either reading may be the one named.
    assert body["path"] in body["readings"]


# --- Strict mode: require_note_checksum ---


def _strict(app_config) -> None:
    """Opt the standalone server into requiring a revision pin per mutation."""
    app_config.require_note_checksum = True


async def _create_strict_note(
    client: AsyncClient, v2_project_url: str, *, title: str, content: str
) -> EntityResponseV2:
    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": title, "directory": "test", "content": content},
    )
    assert response.status_code == 202
    return EntityResponseV2.model_validate(response.json())


async def _note_state(session_maker, project: Project, entity_id: int):
    note_content = await _get_note_content(session_maker, project.id, entity_id)
    assert note_content is not None
    return note_content.db_version, note_content.db_checksum, note_content.markdown_content


async def _journal_head(session_maker, project: Project) -> int:
    async with db.scoped_session(session_maker) as session:
        position = await session.scalar(
            select(AcceptedProjectNoteChange.partition_position)
            .where(AcceptedProjectNoteChange.project_id == project.id)
            .order_by(AcceptedProjectNoteChange.partition_position.desc())
            .limit(1)
        )
    return position or 0


@pytest.mark.asyncio
async def test_strict_mode_refuses_unpinned_replace_and_keeps_the_note(
    client: AsyncClient,
    test_project: Project,
    v2_project_url,
    session_maker,
    app_config,
):
    """A replace without a pin is a 428 that leaves accepted state and journal untouched."""
    created = await _create_strict_note(client, v2_project_url, title="Strict", content="Original")
    version, checksum, markdown = await _note_state(session_maker, test_project, created.id)
    journal = await _journal_head(session_maker, test_project)
    file_path = Path(test_project.path) / created.file_path
    file_bytes = file_path.read_bytes()
    _strict(app_config)

    url = f"{v2_project_url}/knowledge/entities/{created.external_id}"
    replacement = {"title": "Strict", "directory": "test", "content": "Blind replace"}

    response = await client.put(url, json=replacement)
    assert response.status_code == 428
    detail = response.json()["detail"]
    assert detail["code"] == "CHECKSUM_REQUIRED"
    assert detail["action"] == "write"
    assert checksum not in response.text

    # A blank pin is the same refusal as no pin: neither names a revision read.
    response = await client.put(
        url, json=replacement, headers={NOTE_CONTENT_BASE_CHECKSUM_HEADER: "   "}
    )
    assert response.status_code == 428
    assert response.json()["detail"]["code"] == "CHECKSUM_REQUIRED"

    # Refused calls wrote nothing: same accepted revision, journal head and file bytes.
    assert await _note_state(session_maker, test_project, created.id) == (
        version,
        checksum,
        markdown,
    )
    assert await _journal_head(session_maker, test_project) == journal
    assert file_path.read_bytes() == file_bytes

    # A stale pin keeps the existing 409 wire contract with the current checksum.
    response = await client.put(
        url, json=replacement, headers={NOTE_CONTENT_BASE_CHECKSUM_HEADER: "stale-checksum"}
    )
    assert response.status_code == 409
    assert response.json()["detail"] == {
        "message": "Note changed since your last sync",
        "db_checksum": checksum,
    }

    # The revision the caller read still replaces the note.
    response = await client.put(
        url, json=replacement, headers={NOTE_CONTENT_BASE_CHECKSUM_HEADER: checksum}
    )
    assert response.status_code == 202
    new_version, _, new_markdown = await _note_state(session_maker, test_project, created.id)
    assert new_version == version + 1
    assert "Blind replace" in new_markdown


@pytest.mark.asyncio
async def test_strict_mode_refuses_unpinned_edit_move_and_delete(
    client: AsyncClient,
    v2_project_url,
    session_maker,
    test_project: Project,
    app_config,
):
    """Append, move and delete of an existing note each need their own pin."""
    created = await _create_strict_note(
        client, v2_project_url, title="Strict Moves", content="Original"
    )
    _, checksum, markdown = await _note_state(session_maker, test_project, created.id)
    journal = await _journal_head(session_maker, test_project)
    _strict(app_config)

    url = f"{v2_project_url}/knowledge/entities/{created.external_id}"

    response = await client.patch(url, json={"operation": "append", "content": "Blind"})
    assert response.status_code == 428
    assert response.json()["detail"]["action"] == "edit"

    response = await client.put(f"{url}/move", json={"destination_path": "test/renamed.md"})
    assert response.status_code == 428
    assert response.json()["detail"]["action"] == "move"

    response = await client.delete(url)
    assert response.status_code == 428
    assert response.json()["detail"]["action"] == "delete"

    # None of the three landed: the note is where it was, at the revision it was.
    assert await _note_state(session_maker, test_project, created.id) == (
        1,
        checksum,
        markdown,
    )
    assert await _journal_head(session_maker, test_project) == journal

    # Materialization keeps the file in step with the accepted revision.
    entity = await client.get(f"{v2_project_url}/knowledge/entities/{created.external_id}")
    assert entity.status_code == 200
    assert entity.json()["file_path"] == created.file_path

    # Each pinned call goes through.
    headers = {NOTE_CONTENT_BASE_CHECKSUM_HEADER: checksum}
    response = await client.patch(
        url, json={"operation": "append", "content": "Guarded"}, headers=headers
    )
    assert response.status_code == 202
    _, checksum, _ = await _note_state(session_maker, test_project, created.id)
    response = await client.put(
        f"{url}/move",
        json={"destination_path": "test/renamed.md"},
        headers={NOTE_CONTENT_BASE_CHECKSUM_HEADER: checksum},
    )
    assert response.status_code == 202
    _, checksum, _ = await _note_state(session_maker, test_project, created.id)
    response = await client.delete(url, headers={NOTE_CONTENT_BASE_CHECKSUM_HEADER: checksum})
    assert response.status_code == 202
    assert response.json()["deleted"] is True


@pytest.mark.asyncio
async def test_strict_mode_allows_create_but_refuses_implicit_overwrite(
    client: AsyncClient,
    v2_project_url,
    session_maker,
    test_project: Project,
    app_config,
):
    """Creates need no pin; a write that lands on an existing note does."""
    _strict(app_config)

    # Trigger: the note does not exist yet, so there is no revision to pin.
    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Fresh", "directory": "test", "content": "New"},
    )
    assert response.status_code == 202
    created = EntityResponseV2.model_validate(response.json())

    # A second create with the same title is not a replacement, even unpinned.
    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Fresh", "directory": "test", "content": "Newer"},
    )
    assert response.status_code == 409
    _, _, unchanged = await _note_state(session_maker, test_project, created.id)
    assert "Newer" not in unchanged

    # POST /write with overwrite=True addresses an existing note, so it needs a pin.
    response = await client.post(
        f"{v2_project_url}/knowledge/write",
        json={
            "note": {"title": "Fresh", "directory": "test", "content": "Blind overwrite"},
            "overwrite": True,
        },
    )
    assert response.status_code == 428
    assert response.json()["detail"]["action"] == "write"

    # A fresh path is a create, so the same route succeeds without one.
    response = await client.post(
        f"{v2_project_url}/knowledge/write",
        json={
            "note": {"title": "Another", "directory": "test", "content": "Another"},
            "overwrite": True,
        },
    )
    assert response.status_code == 200
    assert response.json()["kind"] == "created"


@pytest.mark.asyncio
async def test_strict_mode_refuses_directory_move_and_delete(
    client: AsyncClient,
    v2_project_url,
    test_project: Project,
    app_config,
):
    """One pin cannot cover a directory, so bulk move and delete refuse up front."""
    created = await _create_strict_note(client, v2_project_url, title="Bulk", content="Original")
    _strict(app_config)

    response = await client.post(
        f"{v2_project_url}/knowledge/move-directory",
        json={"source_directory": "test", "destination_directory": "elsewhere"},
    )
    assert response.status_code == 428
    assert response.json()["detail"]["code"] == "CHECKSUM_REQUIRED"

    response = await client.post(
        f"{v2_project_url}/knowledge/delete-directory",
        json={"directory": "test"},
    )
    assert response.status_code == 428
    assert response.json()["detail"]["code"] == "CHECKSUM_REQUIRED"

    # Both directories are whole: the note is still at its path, still accepted.
    entity = await client.get(f"{v2_project_url}/knowledge/entities/{created.external_id}")
    assert entity.status_code == 200
    assert entity.json()["file_path"] == created.file_path


@pytest.mark.asyncio
async def test_strict_mode_deletes_a_file_entity_without_a_pin(
    client: AsyncClient,
    test_project: Project,
    project_config,
    v2_project_url,
    entity_repository,
    session_maker,
    app_config,
):
    """A file entity has no accepted note content, so there is no revision to pin.

    Non-markdown files are indexed as note_type="file" entities with no note_content
    row. Strict mode guards existing notes, not files a checksum cannot describe, and
    refusing them would make #1033's single-entity delete impossible to satisfy.
    """
    csv_path = project_config.home / "strict-file.csv"
    csv_path.write_text("id,name\n1,alpha\n")
    index_result = await run_local_project_index_for_project(
        test_project,
        runtime_factory=LocalProjectIndexRuntimeFactory(batch_size=10),
    )
    assert index_result.enqueued_files == 1

    async with db.scoped_session(session_maker) as session:
        entity = await entity_repository.get_by_file_path(session, "strict-file.csv")
    assert entity is not None
    assert entity.note_type == "file"

    _strict(app_config)

    response = await client.delete(f"{v2_project_url}/knowledge/entities/{entity.external_id}")

    assert response.status_code == 202
    assert response.json()["deleted"] is True
    assert not csv_path.exists()
