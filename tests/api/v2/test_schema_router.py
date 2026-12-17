"""Tests for v2 schema router endpoints.

Tests the integration layer where ORM entities are converted to NoteData
and passed through the schema engine (infer, validate, diff).

Note types use one snake_case identity at write and query boundaries. Legacy stored
spellings remain part of the same logical population.
"""

from collections.abc import Generator
from pathlib import Path
from textwrap import dedent
from typing import Any, override

import pytest
from httpx import AsyncClient
from sqlalchemy import update

from basic_memory.models import Entity, Project
from basic_memory.schemas.base import Entity as EntitySchema
from basic_memory.deps.services import get_schema_validation_observer
from basic_memory.services.file_service import FileService
from basic_memory import db
from basic_memory.repository.note_content_repository import NoteContentRepository
from basic_memory.services.schema_validation_hooks import (
    SchemaValidationObserver,
    ValidatedNoteOutcome,
)


# --- Helpers ---


async def create_person_entities(entity_service, search_service):
    """Create multiple person entities with observations and relations for testing.

    Returns the created entities after indexing them for search.
    """
    persons = [
        EntitySchema(
            title="Alice",
            directory="people",
            note_type="person",
            content=dedent("""\
                ## Observations
                - [name] Alice Smith
                - [role] Engineer
                - [expertise] Python

                ## Relations
                - works_at [[Acme Corp]]
            """),
        ),
        EntitySchema(
            title="Bob",
            directory="people",
            note_type="person",
            content=dedent("""\
                ## Observations
                - [name] Bob Jones
                - [role] Designer
                - [expertise] UI/UX

                ## Relations
                - works_at [[Acme Corp]]
            """),
        ),
        EntitySchema(
            title="Carol",
            directory="people",
            note_type="person",
            content=dedent("""\
                ## Observations
                - [name] Carol Lee
                - [role] Manager

                ## Relations
                - works_at [[Globex]]
            """),
        ),
    ]

    created = []
    for schema in persons:
        entity, _ = await entity_service.create_or_update_entity(schema)
        await search_service.index_entity(entity)
        created.append(entity)

    return created


# --- Infer Endpoint Tests ---


@pytest.mark.asyncio
async def test_infer_schema(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """Infer a schema from person notes with observations and relations."""
    await create_person_entities(entity_service, search_service)

    response = await client.post(
        f"{v2_project_url}/schema/infer",
        params={"note_type": "person"},
    )

    assert response.status_code == 200
    data = response.json()

    assert data["note_type"] == "person"
    assert data["notes_analyzed"] == 3
    assert isinstance(data["field_frequencies"], list)
    assert isinstance(data["suggested_schema"], dict)
    assert isinstance(data["suggested_required"], list)
    assert isinstance(data["suggested_optional"], list)

    # "name" and "role" appear in all 3 notes -> should be in frequencies
    freq_names = [f["name"] for f in data["field_frequencies"]]
    assert "name" in freq_names
    assert "role" in freq_names

    # "name" appears in 100% of notes -> should be suggested as required
    assert "name" in data["suggested_required"]
    assert "role" in data["suggested_required"]


@pytest.mark.asyncio
async def test_infer_schema_no_matching_notes(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
):
    """Infer returns empty result when no notes of the given type exist."""
    response = await client.post(
        f"{v2_project_url}/schema/infer",
        params={"note_type": "nonexistent"},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["notes_analyzed"] == 0
    assert data["field_frequencies"] == []
    assert data["suggested_schema"] == {}
    assert data["suggested_required"] == []
    assert data["suggested_optional"] == []


@pytest.mark.asyncio
async def test_infer_schema_includes_relations(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """Infer detects relation types as fields alongside observations."""
    await create_person_entities(entity_service, search_service)

    response = await client.post(
        f"{v2_project_url}/schema/infer",
        params={"note_type": "person"},
    )

    assert response.status_code == 200
    data = response.json()

    # "works_at" relation appears in all 3 notes -> should be in frequencies
    freq_names = [f["name"] for f in data["field_frequencies"]]
    assert "works_at" in freq_names

    # Check it's identified as a relation source
    works_at = next(f for f in data["field_frequencies"] if f["name"] == "works_at")
    assert works_at["source"] == "relation"
    assert works_at["count"] == 3


# --- Validate Endpoint Tests ---


@pytest.mark.asyncio
async def test_validate_with_inline_schema(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """Validate a person note against an inline schema in its entity_metadata."""
    # Create a person entity with an inline schema in entity_metadata.
    # The resolver will pick this up as resolution path 1 (inline schema).
    entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Dave",
            directory="people",
            note_type="person",
            entity_metadata={
                "schema": {"name": "string", "role": "string"},
            },
            content=dedent("""\
                ## Observations
                - [name] Dave Wilson
                - [role] Architect
            """),
        )
    )
    await search_service.index_entity(entity)

    response = await client.post(
        f"{v2_project_url}/schema/validate",
        params={"note_type": "person"},
    )

    assert response.status_code == 200
    data = response.json()

    # Entity was found and validated
    assert data["total_notes"] == 1
    assert isinstance(data["results"], list)
    assert len(data["results"]) == 1

    result = data["results"][0]
    assert result["passed"] is True
    assert result["schema_entity"] == "person"

    # Both "name" and "role" should be present
    field_statuses = {fr["field_name"]: fr["status"] for fr in result["field_results"]}
    assert field_statuses["name"] == "present"
    assert field_statuses["role"] == "present"


@pytest.mark.asyncio
async def test_validate_invalid_mode_returns_client_error(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """Invalid inline schema modes are configuration errors, not HTTP 500s."""
    entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Invalid Mode Note",
            directory="people",
            note_type="invalid_mode",
            entity_metadata={
                "schema": {"name": "string"},
                "settings": {"validation": "banana"},
            },
            content="## Observations\n- [name] Invalid Mode\n",
        )
    )
    await search_service.index_entity(entity)

    responses = [
        await client.post(
            f"{v2_project_url}/schema/validate",
            params={"identifier": entity.permalink},
        ),
        await client.post(
            f"{v2_project_url}/schema/validate",
            params={"note_type": "invalid_mode"},
        ),
    ]

    for response in responses:
        assert response.status_code == 400
        assert "Invalid settings.validation value 'banana'" in response.json()["detail"]


@pytest.mark.asyncio
async def test_validate_with_explicit_schema_reference_by_permalink_slug(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """Validate resolves explicit schema refs by exact schema identifier (non-fuzzy)."""
    schema_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Strict Person V2",
            directory="schemas",
            note_type="schema",
            entity_metadata={
                "entity": "person",
                "schema": {"name": "string", "role": "string"},
            },
            content=dedent("""\
                ## Observations
                - [note] Strict schema for person notes
            """),
        )
    )
    await search_service.index_entity(schema_entity)

    note_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Frank",
            directory="people",
            note_type="person",
            entity_metadata={
                # Explicit schema identifier does not equal entity metadata field ("person")
                # and must resolve by schema identifier, not fuzzy text search.
                "schema": "strict-person-v2",
            },
            content=dedent("""\
                ## Observations
                - [name] Frank Nguyen
                - [role] Engineer
            """),
        )
    )
    await search_service.index_entity(note_entity)

    response = await client.post(
        f"{v2_project_url}/schema/validate",
        params={"identifier": note_entity.permalink},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["total_notes"] == 1
    assert len(data["results"]) == 1
    assert data["results"][0]["schema_entity"] == "person"
    assert data["results"][0]["passed"] is True


@pytest.mark.asyncio
async def test_validate_missing_required_field(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """Validate detects a missing required field and produces a warning."""
    # Schema requires "name" and "role", but note only has "name"
    entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Eve",
            directory="people",
            note_type="person",
            entity_metadata={
                "schema": {"name": "string", "role": "string"},
            },
            content=dedent("""\
                ## Observations
                - [name] Eve Martinez
            """),
        )
    )
    await search_service.index_entity(entity)

    response = await client.post(
        f"{v2_project_url}/schema/validate",
        params={"note_type": "person"},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["total_notes"] == 1

    result = data["results"][0]
    # Default validation mode is "warn" so missing required field produces warning, not error
    assert result["passed"] is True
    assert len(result["warnings"]) > 0
    assert any("role" in w for w in result["warnings"])


@pytest.mark.asyncio
async def test_validate_no_matching_notes(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
):
    """Validate returns empty result when no notes of the given type exist."""
    response = await client.post(
        f"{v2_project_url}/schema/validate",
        params={"note_type": "nonexistent"},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["total_notes"] == 0
    assert data["total_entities"] == 0
    assert data["results"] == []


@pytest.mark.asyncio
async def test_validate_total_entities_without_schema(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """Validate reports total_entities even when no schema exists (total_notes == 0)."""
    await create_person_entities(entity_service, search_service)

    response = await client.post(
        f"{v2_project_url}/schema/validate",
        params={"note_type": "person"},
    )

    assert response.status_code == 200
    data = response.json()
    # No schema -> no notes validated
    assert data["total_notes"] == 0
    # But entities of this type do exist
    assert data["total_entities"] == 3
    assert data["results"] == []


@pytest.mark.asyncio
async def test_validate_note_type_includes_canonical_and_legacy_spellings(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    session_maker,
):
    """One explicit type validates canonical rows and legacy camel-case rows."""
    canonical_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Canonical Task Item",
            directory="tasks",
            note_type="Task Item",
            entity_metadata={"schema": {"status": "string"}},
            content="## Observations\n- [status] active\n",
        )
    )
    legacy_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Legacy Task Item",
            directory="tasks",
            note_type="task_item",
            entity_metadata={"schema": {"status": "string"}},
            content="## Observations\n- [status] complete\n",
        )
    )

    # Simulate a row indexed by an older version before write-side canonicalization.
    async with session_maker() as session:
        await session.execute(
            update(Entity).where(Entity.id == legacy_entity.id).values(note_type="TaskItem")
        )
        await session.commit()

    response = await client.post(
        f"{v2_project_url}/schema/validate",
        params={"note_type": "task-item"},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["note_type"] == "task_item"
    assert data["total_entities"] == 2
    assert data["total_notes"] == 2
    assert {result["note_identifier"] for result in data["results"]} == {
        canonical_entity.title,
        legacy_entity.title,
    }


# --- All-Types Validation Tests (#1013) ---


@pytest.mark.asyncio
async def test_validate_all_types_with_schemas(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """Validate with no params covers every note type that has a schema defined."""
    person_schema, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Person Schema",
            directory="schemas",
            note_type="schema",
            entity_metadata={
                "entity": "person",
                "schema": {"name": "string", "role": "string"},
            },
            content=dedent("""\
                ## Observations
                - [note] Schema definition for person entities
            """),
        )
    )
    await search_service.index_entity(person_schema)

    # Second schema whose target type has no notes yet
    meeting_schema, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Meeting Schema",
            directory="schemas",
            note_type="schema",
            entity_metadata={
                "entity": "meeting",
                "schema": {"date": "string"},
            },
            content=dedent("""\
                ## Observations
                - [note] Schema definition for meeting entities
            """),
        )
    )
    await search_service.index_entity(meeting_schema)

    await create_person_entities(entity_service, search_service)

    response = await client.post(f"{v2_project_url}/schema/validate")

    assert response.status_code == 200
    data = response.json()
    assert data["note_type"] is None
    assert data["total_entities"] == 3
    assert data["total_notes"] == 3
    assert data["valid_count"] == 3
    assert len(data["results"]) == 3

    summaries = {s["note_type"]: s for s in data["type_summaries"]}
    assert set(summaries) == {"person", "meeting"}
    assert summaries["person"]["total_entities"] == 3
    assert summaries["person"]["total_notes"] == 3
    assert summaries["person"]["valid_count"] == 3
    assert summaries["meeting"]["total_entities"] == 0
    assert summaries["meeting"]["total_notes"] == 0


@pytest.mark.asyncio
async def test_validate_all_types_no_schemas(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """Validate with no params returns an empty report when no schemas are defined."""
    # Notes exist, but nothing covers them
    await create_person_entities(entity_service, search_service)

    response = await client.post(f"{v2_project_url}/schema/validate")

    assert response.status_code == 200
    data = response.json()
    assert data["note_type"] is None
    assert data["total_notes"] == 0
    assert data["total_entities"] == 0
    assert data["results"] == []
    assert data["type_summaries"] == []


@pytest.mark.asyncio
async def test_validate_all_types_normalizes_target_type(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """Schema declaring entity 'Person' still covers snake_case 'person' notes."""
    schema_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Person Schema",
            directory="schemas",
            note_type="schema",
            entity_metadata={
                "entity": "Person",
                "schema": {"name": "string", "role": "string"},
            },
            content=dedent("""\
                ## Observations
                - [note] Schema with capitalized target type
            """),
        )
    )
    await search_service.index_entity(schema_entity)

    await create_person_entities(entity_service, search_service)

    response = await client.post(f"{v2_project_url}/schema/validate")

    assert response.status_code == 200
    data = response.json()
    assert data["total_entities"] == 3
    assert data["total_notes"] == 3

    summaries = {s["note_type"]: s for s in data["type_summaries"]}
    # The summary carries the type label as the schema author wrote it
    assert set(summaries) == {"Person"}
    assert summaries["Person"]["total_entities"] == 3
    assert summaries["Person"]["valid_count"] == 3


@pytest.mark.asyncio
async def test_validate_all_types_discovers_inline_schema(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """No-argument validation includes types covered only by inline schemas."""
    entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Inline Task",
            directory="tasks",
            note_type="task",
            entity_metadata={"schema": {"status": "string"}},
            content=dedent("""\
                ## Observations
                - [status] active
            """),
        )
    )
    await search_service.index_entity(entity)

    response = await client.post(f"{v2_project_url}/schema/validate")

    assert response.status_code == 200
    data = response.json()
    assert data["total_entities"] == 1
    assert data["total_notes"] == 1
    assert data["valid_count"] == 1
    assert data["type_summaries"] == [
        {
            "note_type": "task",
            "total_notes": 1,
            "total_entities": 1,
            "valid_count": 1,
            "warning_count": 0,
            "error_count": 0,
        }
    ]


@pytest.mark.asyncio
async def test_validate_all_types_discovers_cross_type_explicit_schema_reference(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """Explicit schema references cover a type even when entity targets differ."""
    schema_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Reusable Work Schema",
            directory="schemas",
            note_type="schema",
            entity_metadata={
                "entity": "work_item",
                "schema": {"status": "string"},
            },
            content=dedent("""\
                ## Observations
                - [note] Shared schema for work records
            """),
        )
    )
    await search_service.index_entity(schema_entity)

    task_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Referenced Task",
            directory="tasks",
            note_type="task",
            entity_metadata={"schema": "reusable-work-schema"},
            content=dedent("""\
                ## Observations
                - [status] active
            """),
        )
    )
    await search_service.index_entity(task_entity)

    response = await client.post(f"{v2_project_url}/schema/validate")

    assert response.status_code == 200
    data = response.json()
    assert data["total_entities"] == 1
    assert data["total_notes"] == 1
    assert data["valid_count"] == 1

    summaries = {summary["note_type"]: summary for summary in data["type_summaries"]}
    assert set(summaries) == {"task", "work_item"}
    assert summaries["task"]["total_entities"] == 1
    assert summaries["task"]["valid_count"] == 1
    assert summaries["work_item"]["total_entities"] == 0


# --- Frontmatter Validation Tests ---


@pytest.mark.asyncio
async def test_validate_with_frontmatter_rules_passes(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """Validate a note whose frontmatter matches settings.frontmatter rules."""
    # Schema note with frontmatter validation rules
    schema_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Person Schema FM",
            directory="schemas",
            note_type="schema",
            entity_metadata={
                "entity": "person_fm",
                "schema": {"name": "string"},
                "settings": {
                    "validation": "warn",
                    "frontmatter": {
                        "tags?(array)": "string",
                        "status?(enum)": ["draft", "published"],
                    },
                },
            },
            content=dedent("""\
                ## Observations
                - [note] Schema with frontmatter rules
            """),
        )
    )
    await search_service.index_entity(schema_entity)

    # Note with matching frontmatter
    note_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Grace",
            directory="people",
            note_type="person_fm",
            entity_metadata={
                "tags": ["engineer", "python"],
                "status": "published",
            },
            content=dedent("""\
                ## Observations
                - [name] Grace Hopper
            """),
        )
    )
    await search_service.index_entity(note_entity)

    response = await client.post(
        f"{v2_project_url}/schema/validate",
        params={"identifier": note_entity.permalink},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["total_notes"] == 1
    result = data["results"][0]
    assert result["passed"] is True
    assert result["warnings"] == []
    # Should have field results for "name" (observation) + "tags" + "status" (frontmatter)
    field_names = [fr["field_name"] for fr in result["field_results"]]
    assert "tags" in field_names
    assert "status" in field_names


@pytest.mark.asyncio
async def test_validate_frontmatter_missing_required_key_warns(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """Missing required frontmatter key produces a warning."""
    schema_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Person Schema FM2",
            directory="schemas",
            note_type="schema",
            entity_metadata={
                "entity": "person_fm2",
                "schema": {"name": "string"},
                "settings": {
                    "validation": "warn",
                    "frontmatter": {
                        "status": "string",  # required
                    },
                },
            },
            content=dedent("""\
                ## Observations
                - [note] Schema requiring status frontmatter
            """),
        )
    )
    await search_service.index_entity(schema_entity)

    # Note without the required "status" frontmatter key
    note_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Hank",
            directory="people",
            note_type="person_fm2",
            content=dedent("""\
                ## Observations
                - [name] Hank Pym
            """),
        )
    )
    await search_service.index_entity(note_entity)

    response = await client.post(
        f"{v2_project_url}/schema/validate",
        params={"identifier": note_entity.permalink},
    )

    assert response.status_code == 200
    data = response.json()
    result = data["results"][0]
    assert result["passed"] is True
    assert any("status" in w for w in result["warnings"])


@pytest.mark.asyncio
async def test_validate_frontmatter_enum_mismatch_warns(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """Frontmatter enum mismatch produces a warning."""
    schema_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Person Schema FM3",
            directory="schemas",
            note_type="schema",
            entity_metadata={
                "entity": "person_fm3",
                "schema": {"name": "string"},
                "settings": {
                    "validation": "warn",
                    "frontmatter": {
                        "status?(enum)": ["draft", "published"],
                    },
                },
            },
            content=dedent("""\
                ## Observations
                - [note] Schema with enum frontmatter
            """),
        )
    )
    await search_service.index_entity(schema_entity)

    # Note with invalid enum value in frontmatter
    note_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Iris",
            directory="people",
            note_type="person_fm3",
            entity_metadata={
                "status": "archived",  # not in [draft, published]
            },
            content=dedent("""\
                ## Observations
                - [name] Iris West
            """),
        )
    )
    await search_service.index_entity(note_entity)

    response = await client.post(
        f"{v2_project_url}/schema/validate",
        params={"identifier": note_entity.permalink},
    )

    assert response.status_code == 200
    data = response.json()
    result = data["results"][0]
    assert result["passed"] is True
    # Should have a warning about the enum mismatch
    assert any("status" in w for w in result["warnings"])
    # The field result should show enum_mismatch
    status_fr = next(fr for fr in result["field_results"] if fr["field_name"] == "status")
    assert status_fr["status"] == "enum_mismatch"


# --- Declared frontmatter types (#2202) ---


async def create_typed_frontmatter_schema(
    entity_service,
    search_service,
    *,
    entity: str,
    frontmatter: dict[str, Any],
    validation: str = "strict",
):
    """Create a schema note whose settings.frontmatter declares key types."""
    schema_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title=f"{entity} Schema",
            directory="schemas",
            note_type="schema",
            entity_metadata={
                "entity": entity,
                "version": 1,
                "schema": {"note?": "string"},
                "settings": {"validation": validation, "frontmatter": frontmatter},
            },
            content="Schema with declared frontmatter types.\n",
        )
    )
    await search_service.index_entity(schema_entity)
    return schema_entity


async def create_typed_note(
    entity_service,
    search_service,
    *,
    title: str,
    note_type: str,
    entity_metadata: dict[str, Any],
):
    """Create a note carrying the frontmatter keys a typed schema validates."""
    note_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title=title,
            directory="notes",
            note_type=note_type,
            entity_metadata=entity_metadata,
            content=dedent("""\
                ## Observations
                - [note] a note with declared frontmatter types
            """),
        )
    )
    await search_service.index_entity(note_entity)
    return note_entity


async def validate_note_by_identifier(client: AsyncClient, v2_project_url: str, permalink: str):
    response = await client.post(
        f"{v2_project_url}/schema/validate",
        params={"identifier": permalink},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["total_notes"] == 1
    return data["results"][0]


@pytest.mark.asyncio
async def test_validate_frontmatter_scalar_type_mismatch_is_an_error_in_strict_mode(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """The #2202 report: `description: 123` no longer passes `description: string`."""
    await create_typed_frontmatter_schema(
        entity_service,
        search_service,
        entity="pilot_scalar",
        frontmatter={"description": "string"},
        validation="strict",
    )
    note_entity = await create_typed_note(
        entity_service,
        search_service,
        title="Wrong shape",
        note_type="pilot_scalar",
        entity_metadata={"description": 123},
    )

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is False
    assert len(result["errors"]) == 1
    assert "description" in result["errors"][0]
    assert "integer" in result["errors"][0]
    description = next(fr for fr in result["field_results"] if fr["field_name"] == "description")
    assert description["status"] == "type_mismatch"


@pytest.mark.asyncio
async def test_validate_frontmatter_scalar_type_mismatch_warns_in_warn_mode(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """The same mismatch is a warning, not a failure, in the default warn mode."""
    await create_typed_frontmatter_schema(
        entity_service,
        search_service,
        entity="pilot_scalar_warn",
        frontmatter={"description": "string"},
        validation="warn",
    )
    note_entity = await create_typed_note(
        entity_service,
        search_service,
        title="Wrong shape warn",
        note_type="pilot_scalar_warn",
        entity_metadata={"description": 123},
    )

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is True
    assert result["errors"] == []
    assert len(result["warnings"]) == 1
    assert "description" in result["warnings"][0]


@pytest.mark.asyncio
async def test_validate_frontmatter_array_shape_and_item_types(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """A scalar for a declared array, and a non-string item, are both reported."""
    await create_typed_frontmatter_schema(
        entity_service,
        search_service,
        entity="pilot_arrays",
        frontmatter={"topics?(array)": "string", "tags(array)": "string"},
    )
    note_entity = await create_typed_note(
        entity_service,
        search_service,
        title="Wrong arrays",
        note_type="pilot_arrays",
        entity_metadata={"topics": "single", "tags": ["infra", 5]},
    )

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is False
    assert len(result["errors"]) == 2
    assert any("topics" in error and "array of string" in error for error in result["errors"])
    assert any("tags" in error and "5" in error for error in result["errors"])


@pytest.mark.asyncio
async def test_validate_frontmatter_declared_types_accept_valid_values(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """Controls: the right shapes produce no diagnostics at all."""
    await create_typed_frontmatter_schema(
        entity_service,
        search_service,
        entity="pilot_valid",
        frontmatter={
            "description": "string",
            "topics?(array)": "string",
            "tags(array)": "string",
        },
    )
    note_entity = await create_typed_note(
        entity_service,
        search_service,
        title="Right shape",
        note_type="pilot_valid",
        entity_metadata={"description": "ok", "topics": ["a"], "tags": ["a", "b"]},
    )

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is True
    assert result["warnings"] == []
    assert result["errors"] == []


@pytest.mark.asyncio
async def test_validate_accepts_tag_shorthand_under_a_declared_array(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """A bare `tags:` string is intentional note-format shorthand, not a type error."""
    await create_typed_frontmatter_schema(
        entity_service,
        search_service,
        entity="pilot_tags",
        frontmatter={"tags(array)": "string"},
    )
    note_entity = await create_typed_note(
        entity_service,
        search_service,
        title="Shorthand tags",
        note_type="pilot_tags",
        entity_metadata={"tags": "infra,hiring"},
    )

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is True
    assert result["warnings"] == []
    tags = next(fr for fr in result["field_results"] if fr["field_name"] == "tags")
    assert tags["status"] == "present"
    assert tags["values"] == ["infra", "hiring"]


@pytest.mark.asyncio
async def test_validate_uses_accepted_revision_over_pending_file(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
    session_maker,
):
    """The accepted revision is authoritative, even while the file lags behind it."""
    await create_typed_frontmatter_schema(
        entity_service,
        search_service,
        entity="pilot_pending",
        frontmatter={"description": "string"},
    )
    # Created with valid frontmatter, so the materialized file still says `description: ok`.
    pending_entity = await create_typed_note(
        entity_service,
        search_service,
        title="Pending description",
        note_type="pilot_pending",
        entity_metadata={"description": "ok"},
    )
    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        await repository.upsert(
            session,
            {
                "entity_id": pending_entity.id,
                "markdown_content": dedent("""\
                    ---
                    title: Pending description
                    permalink: notes/pending-description
                    type: pilot_pending
                    description: 123
                    ---

                    ## Observations
                    - [note] numeric description, not yet materialized
                """),
                "db_version": 42,
                "db_checksum": "accepted-db-checksum",
                "file_write_status": "pending",
                "last_source": "test",
            },
        )

    # Mirrored control: created wrong, then accepted content fixes it.
    accepted_entity = await create_typed_note(
        entity_service,
        search_service,
        title="Accepted description",
        note_type="pilot_pending",
        entity_metadata={"description": 123},
    )
    async with db.scoped_session(session_maker) as session:
        await repository.upsert(
            session,
            {
                "entity_id": accepted_entity.id,
                "markdown_content": dedent("""\
                    ---
                    title: Accepted description
                    permalink: notes/accepted-description
                    type: pilot_pending
                    description: ok
                    ---

                    ## Observations
                    - [note] valid description, still pending materialization
                """),
                "db_version": 43,
                "db_checksum": "accepted-db-checksum-2",
                "file_write_status": "pending",
                "last_source": "test",
            },
        )

    pending_result = await validate_note_by_identifier(
        client, v2_project_url, pending_entity.permalink
    )
    accepted_result = await validate_note_by_identifier(
        client, v2_project_url, accepted_entity.permalink
    )

    assert pending_result["passed"] is False
    assert any("description" in error for error in pending_result["errors"])
    assert accepted_result["passed"] is True
    assert accepted_result["errors"] == []


@pytest.mark.asyncio
async def test_validate_reads_the_file_when_a_note_has_no_accepted_content(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
    session_maker,
):
    """Without an accepted row, the file's YAML types are the ones validated."""
    await create_typed_frontmatter_schema(
        entity_service,
        search_service,
        entity="pilot_file",
        frontmatter={"description": "string"},
    )
    note_entity = await create_typed_note(
        entity_service,
        search_service,
        title="File only",
        note_type="pilot_file",
        entity_metadata={"description": 123},
    )
    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        assert await repository.delete_by_entity_id(session, note_entity.id)

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is False
    assert len(result["errors"]) == 1
    assert "integer" in result["errors"][0]


@pytest.mark.asyncio
async def test_validate_falls_back_to_indexed_metadata_on_unparseable_frontmatter(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
    session_maker,
):
    """A note whose accepted content will not parse still returns a report, not a 500."""
    await create_typed_frontmatter_schema(
        entity_service,
        search_service,
        entity="pilot_broken",
        frontmatter={"description": "string"},
    )
    note_entity = await create_typed_note(
        entity_service,
        search_service,
        title="Broken frontmatter",
        note_type="pilot_broken",
        entity_metadata={"description": "ok"},
    )
    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        await repository.upsert(
            session,
            {
                "entity_id": note_entity.id,
                "markdown_content": dedent("""\
                    ---
                    title: Broken frontmatter
                    description: [unclosed
                    ---

                    ## Observations
                    - [note] malformed frontmatter
                """),
                "db_version": 44,
                "db_checksum": "broken-db-checksum",
                "file_write_status": "pending",
                "last_source": "test",
            },
        )

    # Falls back to the indexed metadata, where the value is already a string.
    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is True
    assert result["warnings"] == []


@pytest.mark.asyncio
async def test_validation_reads_raw_types_without_changing_search_metadata(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """Index/search metadata keeps its normalized shape; only validation sees YAML types."""
    await create_typed_frontmatter_schema(
        entity_service,
        search_service,
        entity="pilot_metadata",
        frontmatter={"description": "string", "tags(array)": "string"},
    )
    note_entity = await create_typed_note(
        entity_service,
        search_service,
        title="Metadata untouched",
        note_type="pilot_metadata",
        entity_metadata={"description": 123, "tags": ["infra"]},
    )

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is False
    assert note_entity.entity_metadata["description"] == "123"
    assert note_entity.entity_metadata["tags"] == ["infra"]

    inferred = await client.post(
        f"{v2_project_url}/schema/infer", params={"note_type": "pilot_metadata"}
    )
    assert inferred.status_code == 200
    sources = {freq["name"]: freq["source"] for freq in inferred.json()["field_frequencies"]}
    assert sources["description"] == "frontmatter"

    drift = await client.get(f"{v2_project_url}/schema/diff/pilot_metadata")
    assert drift.status_code == 200
    assert drift.json()["dropped_fields"] == []


# --- Required headings (#547) ---


async def create_required_sections_schema(
    entity_service,
    search_service,
    *,
    entity: str,
    sections: list[str],
    validation: str = "warn",
):
    """Create a schema note whose settings.sections requires note headings."""
    schema_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title=f"{entity} Schema",
            directory="schemas",
            note_type="schema",
            entity_metadata={
                "entity": entity,
                "version": 1,
                "schema": {"note?": "string"},
                "settings": {"validation": validation, "sections": sections},
            },
            content="Schema with required headings.\n",
        )
    )
    await search_service.index_entity(schema_entity)
    return schema_entity


async def create_sectioned_note(
    entity_service,
    search_service,
    *,
    title: str,
    note_type: str,
    body: str,
):
    """Create a note whose body is exactly the Markdown under test."""
    note_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title=title,
            directory="notes",
            note_type=note_type,
            content=body,
        )
    )
    await search_service.index_entity(note_entity)
    return note_entity


def assert_no_heading_warning(result: dict[str, Any]) -> None:
    """The report carries no heading diagnostic at all."""
    assert not [msg for msg in result["warnings"] + result["errors"] if "Missing heading" in msg]


@pytest.mark.asyncio
async def test_validate_reports_no_warning_for_a_present_heading(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """A note carrying the required heading is clean."""
    await create_required_sections_schema(
        entity_service, search_service, entity="heading_present", sections=["Decisions"]
    )
    note_entity = await create_sectioned_note(
        entity_service,
        search_service,
        title="Standup with decisions",
        note_type="heading_present",
        body=dedent("""\
            ## Decisions

            We ship on Friday.
        """),
    )

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is True
    assert result["warnings"] == []
    assert result["errors"] == []


@pytest.mark.asyncio
async def test_validate_warns_about_a_missing_heading(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """In warn mode a missing heading is a warning and the note still passes."""
    await create_required_sections_schema(
        entity_service, search_service, entity="heading_warn", sections=["Decisions"]
    )
    note_entity = await create_sectioned_note(
        entity_service,
        search_service,
        title="Standup without decisions",
        note_type="heading_warn",
        body="## Agenda\n\nWe ship on Friday.\n",
    )

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is True
    assert result["errors"] == []
    assert result["warnings"] == ["Missing heading: Decisions"]


@pytest.mark.asyncio
async def test_validate_errors_about_a_missing_heading_in_strict_mode(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """The same absence fails the note under settings.validation: strict."""
    await create_required_sections_schema(
        entity_service,
        search_service,
        entity="heading_strict",
        sections=["Decisions"],
        validation="strict",
    )
    note_entity = await create_sectioned_note(
        entity_service,
        search_service,
        title="Strict standup without decisions",
        note_type="heading_strict",
        body="## Agenda\n\nWe ship on Friday.\n",
    )

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is False
    assert result["warnings"] == []
    assert result["errors"] == ["Missing heading: Decisions"]


@pytest.mark.asyncio
async def test_validate_does_not_count_a_heading_inside_fenced_code(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """A heading shown as an example is text, not structure."""
    await create_required_sections_schema(
        entity_service, search_service, entity="heading_fenced", sections=["Decisions"]
    )
    note_entity = await create_sectioned_note(
        entity_service,
        search_service,
        title="Standup with a template",
        note_type="heading_fenced",
        body=dedent("""\
            ## Agenda

            ```markdown
            ## Decisions
            ```
        """),
    )

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["warnings"] == ["Missing heading: Decisions"]


@pytest.mark.asyncio
async def test_validate_does_not_count_an_indented_code_block_as_a_heading(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """An indented code block on the first body line is code, not a heading.

    The first body line is the one a stripping frontmatter parse would flatten, so the
    "## Decisions" control below proves this note really is scanned past that line.
    """
    await create_required_sections_schema(
        entity_service, search_service, entity="heading_indented", sections=["Code", "Decisions"]
    )
    note_entity = await create_sectioned_note(
        entity_service,
        search_service,
        title="Indented example",
        note_type="heading_indented",
        body=(
            "    # Code\n"  # first body line: an indented code block, not a heading
            "\n"
            "## Decisions\n"  # control: a real heading after the code block
            "\n"
            "We ship on Friday.\n"
        ),
    )

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is True
    assert result["errors"] == []
    assert result["warnings"] == ["Missing heading: Code"]


@pytest.mark.asyncio
async def test_validate_reports_the_same_headings_by_identifier_and_by_note_type(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """Single and batch validation see the same body, so they report the same absence."""
    await create_required_sections_schema(
        entity_service,
        search_service,
        entity="heading_parity",
        sections=["Attendees", "Decisions"],
        validation="strict",
    )
    note_entity = await create_sectioned_note(
        entity_service,
        search_service,
        title="Parity standup",
        note_type="heading_parity",
        body="## Attendees\n\nPaul and Claude.\n",
    )

    single = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    response = await client.post(
        f"{v2_project_url}/schema/validate", params={"note_type": "heading_parity"}
    )
    assert response.status_code == 200
    batch = response.json()["results"][0]

    assert single["passed"] == batch["passed"]
    assert single["warnings"] == batch["warnings"]
    assert single["errors"] == ["Missing heading: Decisions"]
    assert batch["errors"] == single["errors"]


@pytest.mark.asyncio
async def test_validate_reads_headings_from_the_accepted_revision(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
    session_maker,
):
    """The accepted revision supplies the body too, even while the file lags behind it."""
    await create_required_sections_schema(
        entity_service, search_service, entity="heading_pending", sections=["Decisions"]
    )
    # Created without the heading, so the materialized file has none either.
    note_entity = await create_sectioned_note(
        entity_service,
        search_service,
        title="Accepted heading",
        note_type="heading_pending",
        body="## Agenda\n\nWe ship on Friday.\n",
    )
    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        await repository.upsert(
            session,
            {
                "entity_id": note_entity.id,
                "markdown_content": dedent("""\
                    ---
                    title: Accepted heading
                    permalink: notes/accepted-heading
                    type: heading_pending
                    ---

                    ## Decisions

                    We ship on Friday, accepted but not yet materialized.
                """),
                "db_version": 45,
                "db_checksum": "accepted-heading-checksum",
                "file_write_status": "pending",
                "last_source": "test",
            },
        )

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is True
    assert_no_heading_warning(result)


@pytest.mark.asyncio
async def test_validate_reads_headings_from_the_file_when_no_revision_is_accepted(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
    session_maker,
):
    """Without an accepted row the file's body is the one scanned."""
    await create_required_sections_schema(
        entity_service, search_service, entity="heading_file", sections=["Decisions"]
    )
    note_entity = await create_sectioned_note(
        entity_service,
        search_service,
        title="File heading",
        note_type="heading_file",
        body=dedent("""\
            ## Decisions

            We ship on Friday.
        """),
    )
    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        assert await repository.delete_by_entity_id(session, note_entity.id)

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is True
    assert_no_heading_warning(result)


# --- Diff Endpoint Tests ---


@pytest.mark.asyncio
async def test_diff_no_schema_found(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
):
    """Diff returns empty drift report when no schema exists for the type."""
    response = await client.get(
        f"{v2_project_url}/schema/diff/nonexistent",
    )

    assert response.status_code == 200
    data = response.json()
    assert data["note_type"] == "nonexistent"
    assert data["new_fields"] == []
    assert data["dropped_fields"] == []
    assert data["cardinality_changes"] == []


@pytest.mark.asyncio
async def test_diff_with_schema_note(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """Diff detects new fields and drift when a schema note exists."""
    # Create a schema note (type="schema" with entity/schema metadata).
    # The search_fn in the router looks for schema notes by searching
    # with types=["schema"] and then returns row.metadata from the search index.
    schema_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Person Schema",
            directory="schemas",
            note_type="schema",
            entity_metadata={
                "entity": "person",
                "version": 1,
                "schema": {"name": "string", "role": "string"},
            },
            content=dedent("""\
                ## Observations
                - [note] Schema definition for person entities
            """),
        )
    )
    await search_service.index_entity(schema_entity)

    # Create person entities with extra fields not in schema
    await create_person_entities(entity_service, search_service)

    response = await client.get(
        f"{v2_project_url}/schema/diff/person",
    )

    assert response.status_code == 200
    data = response.json()
    assert data["note_type"] == "person"
    assert isinstance(data["new_fields"], list)
    assert isinstance(data["dropped_fields"], list)
    assert isinstance(data["cardinality_changes"], list)


@pytest.mark.asyncio
async def test_diff_note_type_containing_slash(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """A note type with "/" (e.g. "CI/CD") reaches the diff route instead of a 404."""
    schema_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="CI/CD Schema",
            directory="schemas",
            note_type="schema",
            entity_metadata={
                "entity": "CI/CD",
                "version": 1,
                "schema": {"name": "string"},
            },
            content="# CI/CD schema\n",
        )
    )
    await search_service.index_entity(schema_entity)
    pipeline, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Pipeline",
            directory="ops",
            note_type="CI/CD",
            entity_metadata={"name": "Pipeline", "owner": "ops"},
            content="# Pipeline\n",
        )
    )
    await search_service.index_entity(pipeline)

    response = await client.get(f"{v2_project_url}/schema/diff/CI%2FCD")

    assert response.status_code == 200
    data = response.json()
    assert data["note_type"] == "CI/CD"
    assert data["schema_found"] is True


@pytest.mark.asyncio
async def test_diff_invalid_mode_returns_client_error(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """Invalid file-backed schema modes return their actionable parser error."""
    schema_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Invalid Diff Schema",
            directory="schemas",
            note_type="schema",
            entity_metadata={
                "entity": "invalid_diff",
                "schema": {"name": "string"},
                "settings": {"validation": "banana"},
            },
            content="## Observations\n- [note] Invalid mode fixture\n",
        )
    )
    await search_service.index_entity(schema_entity)

    response = await client.get(f"{v2_project_url}/schema/diff/invalid_diff")

    assert response.status_code == 400
    assert "Invalid settings.validation value 'banana'" in response.json()["detail"]


# --- File-based schema frontmatter tests ---


@pytest.mark.asyncio
async def test_validate_reads_schema_from_file_not_database(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
    file_service: FileService,
):
    """Validate uses schema frontmatter from the file, not stale database metadata.

    Simulates the core bug from #634: user edits a schema file to change
    validation mode from 'warn' to 'strict', but the file watcher hasn't
    synced. The database still has 'warn', but validation should use 'strict'
    from the file.
    """
    # Create schema entity — DB gets validation=warn
    schema_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Editable Schema",
            directory="schemas",
            note_type="schema",
            entity_metadata={
                "entity": "editable_type",
                "schema": {"name": "string", "role": "string"},
                "settings": {"validation": "warn"},
            },
            content=dedent("""\
                ## Observations
                - [note] Schema that will be edited on disk
            """),
        )
    )
    await search_service.index_entity(schema_entity)

    # Overwrite the file on disk with validation=strict
    file_path = Path(file_service.base_path) / schema_entity.file_path
    file_path.write_text(
        dedent("""\
        ---
        title: Editable Schema
        permalink: schemas/editable-schema
        type: schema
        entity: editable_type
        schema:
          name: string
          role: string
        settings:
          validation: strict
        ---

        # Editable Schema

        ## Observations
        - [note] Schema that will be edited on disk
    """)
    )

    # Create a note missing "role" — strict mode should produce errors, not warnings
    note_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="TestNote",
            directory="notes",
            note_type="editable_type",
            content=dedent("""\
                ## Observations
                - [name] Test Person
            """),
        )
    )
    await search_service.index_entity(note_entity)

    response = await client.post(
        f"{v2_project_url}/schema/validate",
        params={"identifier": note_entity.permalink},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["total_notes"] == 1
    result = data["results"][0]
    # strict mode: missing required field is an error, not a warning
    assert result["passed"] is False
    assert any("role" in e for e in result["errors"])


@pytest.mark.asyncio
async def test_validate_falls_back_to_db_on_incomplete_frontmatter(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
    file_service: FileService,
):
    """Validate falls back to database metadata when file has incomplete frontmatter.

    Simulates a mid-edit state where the user has removed the 'schema' key
    from the file. The validator should use the last-known-good metadata
    from the database rather than failing with a 500.
    """
    schema_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Incomplete Schema",
            directory="schemas",
            note_type="schema",
            entity_metadata={
                "entity": "incomplete_type",
                "schema": {"name": "string"},
            },
            content=dedent("""\
                ## Observations
                - [note] Schema that will have incomplete frontmatter
            """),
        )
    )
    await search_service.index_entity(schema_entity)

    # Overwrite file with frontmatter missing the 'schema' key
    file_path = Path(file_service.base_path) / schema_entity.file_path
    file_path.write_text(
        dedent("""\
        ---
        title: Incomplete Schema
        permalink: schemas/incomplete-schema
        type: schema
        entity: incomplete_type
        ---

        # Incomplete Schema

        ## Observations
        - [note] Mid-edit state
    """)
    )

    # Create a note to validate against this schema
    note_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="FallbackNote",
            directory="notes",
            note_type="incomplete_type",
            content=dedent("""\
                ## Observations
                - [name] Test Fallback
            """),
        )
    )
    await search_service.index_entity(note_entity)

    response = await client.post(
        f"{v2_project_url}/schema/validate",
        params={"note_type": "incomplete_type"},
    )

    # Should not 500 — falls back to DB metadata and validates successfully
    assert response.status_code == 200
    data = response.json()
    assert data["total_notes"] == 1
    result = data["results"][0]
    assert result["passed"] is True


@pytest.mark.asyncio
async def test_validate_falls_back_to_db_on_missing_file(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
    file_service: FileService,
):
    """Validate falls back to database metadata when schema file is missing.

    Simulates a race condition where the file has been deleted but the
    database still has the entity. The validator should use DB metadata
    rather than failing entirely.
    """
    schema_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Missing File Schema",
            directory="schemas",
            note_type="schema",
            entity_metadata={
                "entity": "missing_file_type",
                "schema": {"name": "string"},
            },
            content=dedent("""\
                ## Observations
                - [note] Schema whose file will be deleted
            """),
        )
    )
    await search_service.index_entity(schema_entity)

    # Delete the schema file from disk
    file_path = Path(file_service.base_path) / schema_entity.file_path
    file_path.unlink()

    # Create a note to validate
    note_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="OrphanNote",
            directory="notes",
            note_type="missing_file_type",
            content=dedent("""\
                ## Observations
                - [name] Test Orphan
            """),
        )
    )
    await search_service.index_entity(note_entity)

    response = await client.post(
        f"{v2_project_url}/schema/validate",
        params={"note_type": "missing_file_type"},
    )

    # Should not 500 — falls back to DB metadata and validates
    assert response.status_code == 200
    data = response.json()
    assert data["total_notes"] == 1
    result = data["results"][0]
    assert result["passed"] is True


@pytest.mark.asyncio
async def test_diff_falls_back_to_db_on_missing_file(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
    file_service: FileService,
):
    """Diff endpoint falls back to DB metadata when schema file is missing."""
    schema_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Diff Missing Schema",
            directory="schemas",
            note_type="schema",
            entity_metadata={
                "entity": "diff_missing_type",
                "schema": {"name": "string", "role": "string"},
            },
            content=dedent("""\
                ## Observations
                - [note] Schema for diff fallback test
            """),
        )
    )
    await search_service.index_entity(schema_entity)

    # Delete the schema file
    file_path = Path(file_service.base_path) / schema_entity.file_path
    file_path.unlink()

    # Create person entities
    await create_person_entities(entity_service, search_service)

    response = await client.get(
        f"{v2_project_url}/schema/diff/diff_missing_type",
    )

    # Should not 500 — falls back to DB metadata for schema resolution
    assert response.status_code == 200
    data = response.json()
    assert data["note_type"] == "diff_missing_type"


# --- Validation observer seam ---


class RecordingValidationObserver(SchemaValidationObserver):
    """Captures what a deployment overriding the seam would actually see."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[ValidatedNoteOutcome, ...]]] = []

    @override
    async def on_notes_validated(
        self,
        *,
        project_external_id: str,
        outcomes,
    ) -> None:
        self.calls.append((project_external_id, tuple(outcomes)))


@pytest.fixture
def validation_observer(app) -> Generator[RecordingValidationObserver, None, None]:
    observer = RecordingValidationObserver()
    app.dependency_overrides[get_schema_validation_observer] = lambda: observer
    yield observer
    app.dependency_overrides.pop(get_schema_validation_observer, None)


@pytest.mark.asyncio
async def test_validation_observer_sees_a_passing_note_by_external_id(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
    validation_observer: RecordingValidationObserver,
):
    """The seam reports which schema was satisfied, and by which note."""
    entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Dave",
            directory="people",
            note_type="person",
            entity_metadata={"schema": {"name": "string", "role": "string"}},
            content=dedent("""\
                ## Observations
                - [name] Dave Wilson
                - [role] Architect
            """),
        )
    )
    await search_service.index_entity(entity)

    response = await client.post(
        f"{v2_project_url}/schema/validate",
        params={"note_type": "person"},
    )
    assert response.status_code == 200

    assert len(validation_observer.calls) == 1
    project_external_id, outcomes = validation_observer.calls[0]
    assert project_external_id == test_project.external_id
    assert len(outcomes) == 1
    outcome = outcomes[0]
    assert outcome.note_external_id == entity.external_id
    assert outcome.schema_entity == "person"
    assert outcome.passed is True


@pytest.mark.asyncio
async def test_validation_observer_reports_a_failing_note_as_failing(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
    validation_observer: RecordingValidationObserver,
):
    """A note that misses a required field must not look like a pass.

    Awarding on this seam is only safe if `passed` tracks the report.
    """
    entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Erin",
            directory="people",
            note_type="person",
            entity_metadata={
                "schema": {"name": "string", "role": "string"},
                # Strict, so the missing field is an error rather than a
                # warning; `passed` only goes false on errors.
                "settings": {"validation": "strict"},
            },
            content=dedent("""\
                ## Observations
                - [name] Erin Only
            """),
        )
    )
    await search_service.index_entity(entity)

    response = await client.post(
        f"{v2_project_url}/schema/validate",
        params={"identifier": "Erin"},
    )
    assert response.status_code == 200

    assert len(validation_observer.calls) == 1
    _, outcomes = validation_observer.calls[0]
    assert [o.passed for o in outcomes] == [response.json()["results"][0]["passed"]]
    assert outcomes[0].passed is False


@pytest.mark.asyncio
async def test_validation_observer_is_told_once_when_nothing_was_validated(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    validation_observer: RecordingValidationObserver,
):
    """An empty validation is still a validation, and reports no outcomes.

    Entities whose frontmatter resolves to no schema are skipped in the report,
    and they are skipped here too rather than arriving as unvalidated passes.
    """
    response = await client.post(
        f"{v2_project_url}/schema/validate",
        params={"note_type": "person"},
    )
    assert response.status_code == 200

    assert len(validation_observer.calls) == 1
    _, outcomes = validation_observer.calls[0]
    assert outcomes == ()


@pytest.mark.asyncio
async def test_validation_observer_sees_every_scope_exactly_once(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
    validation_observer: RecordingValidationObserver,
):
    """All three exits from the endpoint report, and none reports twice.

    The endpoint returns from three separate branches -- one note, one type,
    every schema-covered type -- and a seam that only covered some of them
    would award on one scope and silently miss the others.
    """
    entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Dave",
            directory="people",
            note_type="person",
            entity_metadata={"schema": {"name": "string"}},
            content=dedent("""\
                ## Observations
                - [name] Dave Wilson
            """),
        )
    )
    await search_service.index_entity(entity)

    for params in ({"identifier": "Dave"}, {"note_type": "person"}, {}):
        response = await client.post(f"{v2_project_url}/schema/validate", params=params)
        assert response.status_code == 200

    assert len(validation_observer.calls) == 3, "one report per request, whatever its scope"
    for _, outcomes in validation_observer.calls:
        assert [o.note_external_id for o in outcomes] == [entity.external_id]
        assert all(o.passed for o in outcomes)


@pytest.mark.asyncio
async def test_core_ships_a_no_op_observer(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """Without an override, validation behaves exactly as it did before."""
    entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Dave",
            directory="people",
            note_type="person",
            entity_metadata={"schema": {"name": "string"}},
            content="## Observations\n- [name] Dave Wilson\n",
        )
    )
    await search_service.index_entity(entity)

    response = await client.post(
        f"{v2_project_url}/schema/validate",
        params={"note_type": "person"},
    )

    assert response.status_code == 200
    assert response.json()["results"][0]["passed"] is True


@pytest.mark.asyncio
async def test_validation_observer_is_told_when_the_identifier_resolves_to_nothing(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    validation_observer: RecordingValidationObserver,
):
    """The fourth exit reports too, or the contract depends on request shape.

    An unresolvable identifier returns the same empty report an empty note type
    returns. If only one of them notified, "once per request" would quietly mean
    "once per request, unless you asked by identifier".
    """
    response = await client.post(
        f"{v2_project_url}/schema/validate",
        params={"identifier": "no-such-note-anywhere"},
    )

    assert response.status_code == 200
    assert response.json()["total_notes"] == 0
    assert len(validation_observer.calls) == 1
    _, outcomes = validation_observer.calls[0]
    assert outcomes == ()


@pytest.mark.asyncio
async def test_validation_outcome_names_the_schema_the_note_pointed_at(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
    validation_observer: RecordingValidationObserver,
):
    """Two schema notes can cover one entity, so the entity cannot identify one.

    `schema_entity` comes from the schema's own `entity:` frontmatter, so both
    of these report `person`. Only the reference the note carried says which
    schema actually produced the result.
    """
    schema_note, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="strict-person-v2",
            directory="schemas",
            note_type="schema",
            entity_metadata={
                "entity": "person",
                "version": 2,
                "schema": {"name": "string"},
            },
            content="Strict person schema.\n",
        )
    )
    await search_service.index_entity(schema_note)

    entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Fran",
            directory="people",
            note_type="person",
            entity_metadata={"schema": "strict-person-v2"},
            content=dedent("""\
                ## Observations
                - [name] Fran Baker
            """),
        )
    )
    await search_service.index_entity(entity)

    response = await client.post(
        f"{v2_project_url}/schema/validate",
        params={"identifier": "Fran"},
    )
    assert response.status_code == 200

    _, outcomes = validation_observer.calls[0]
    assert len(outcomes) == 1
    outcome = outcomes[0]
    assert outcome.schema_entity == "person", "the covered type, shared by every person schema"
    assert outcome.schema_reference == "strict-person-v2", "the schema this note actually used"


@pytest.mark.asyncio
async def test_an_inline_schema_has_no_reference_to_report(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
    validation_observer: RecordingValidationObserver,
):
    """Nothing was pointed at, so None is the honest answer rather than a guess."""
    entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Gus",
            directory="people",
            note_type="person",
            entity_metadata={"schema": {"name": "string"}},
            content="## Observations\n- [name] Gus Inline\n",
        )
    )
    await search_service.index_entity(entity)

    response = await client.post(
        f"{v2_project_url}/schema/validate",
        params={"note_type": "person"},
    )
    assert response.status_code == 200

    _, outcomes = validation_observer.calls[0]
    assert len(outcomes) == 1
    assert outcomes[0].schema_entity == "person"
    assert outcomes[0].schema_reference is None


@pytest.mark.asyncio
async def test_frontmatter_satisfies_schema_fields_in_validate_infer_and_diff(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """The #1973 report: `attendees: 4` in frontmatter satisfies `attendees: integer`."""
    schema_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Meeting Schema",
            directory="schemas",
            note_type="schema",
            entity_metadata={
                "entity": "meeting",
                "version": 1,
                "schema": {"attendees": "integer, how many attended"},
            },
            content="Schema for meetings.",
        )
    )
    await search_service.index_entity(schema_entity)
    meeting, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Standup Monday",
            directory="meetings",
            note_type="meeting",
            entity_metadata={"attendees": 4},
            content=dedent("""\
                ## Observations
                - [action] ship the release
            """),
        )
    )
    await search_service.index_entity(meeting)

    validated = await client.post(
        f"{v2_project_url}/schema/validate", params={"note_type": "meeting"}
    )
    assert validated.status_code == 200
    [result] = validated.json()["results"]
    assert result["warnings"] == []
    assert [(fr["field_name"], fr["status"]) for fr in result["field_results"]] == [
        ("attendees", "present")
    ]

    inferred = await client.post(f"{v2_project_url}/schema/infer", params={"note_type": "meeting"})
    assert inferred.status_code == 200
    sources = {freq["name"]: freq["source"] for freq in inferred.json()["field_frequencies"]}
    assert sources == {"attendees": "frontmatter", "action": "observation"}

    drift = await client.get(f"{v2_project_url}/schema/diff/meeting")
    assert drift.status_code == 200
    assert drift.json()["dropped_fields"] == []


# --- Timestamp enums (#2291 and #2290 review) ---
# One ISO spelling for the assertion and one unquoted YAML spelling for the note: an
# author-written `2026-12-12T10:30:00Z` parses to a datetime, and validation must compare
# it with an enum member spelled the way the indexer spells the note's value.


SLOT_TIME = "2026-12-12T10:30:00+00:00"
SLOT_YAML = "2026-12-12T10:30:00Z"


# --- Timestamp enums on the declaration side (#2291 review) ---
# A schema file may declare an enum member unquoted, so YAML parses it into a datetime.
# The parser must spell that member the way the indexer spells the note's value.


async def create_raw_timestamp_enum_schema(
    entity_service,
    search_service,
    file_service: FileService,
    *,
    entity: str,
    enum_path: str,
) -> Entity:
    """Create a schema note whose `slot` enum is written unquoted on disk.

    The entity service's YAML dumper quotes and spaces a declared timestamp, so the
    file is overwritten with the literal text an author writes. Validation reads the
    schema from the file, which is what makes this the declaration-side path.
    """
    schema_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title=f"{entity} Schema",
            directory="schemas",
            note_type="schema",
            entity_metadata={
                "entity": entity,
                "version": 1,
                "schema": {"note?": "string"},
            },
            content="Schema with an unquoted timestamp enum.\n",
        )
    )
    await search_service.index_entity(schema_entity)

    declaration = {
        "schema": (
            "schema:\n  slot?(enum): [2026-12-12T10:30:00Z]\nsettings:\n  validation: strict\n"
        ),
        "settings.frontmatter": (
            "schema:\n  note?: string\n"
            "settings:\n  validation: strict\n"
            "  frontmatter:\n    slot?(enum): [2026-12-12T10:30:00Z]\n"
        ),
    }[enum_path]
    header = dedent(f"""\
        ---
        title: {entity} Schema
        permalink: {schema_entity.permalink}
        type: schema
        entity: {entity}
        version: 1
    """)
    file_path = Path(file_service.base_path) / schema_entity.file_path
    file_path.write_text(f"{header}{declaration}---\n")
    return schema_entity


@pytest.mark.asyncio
@pytest.mark.parametrize("enum_path", ["schema", "settings.frontmatter"])
async def test_an_unquoted_timestamp_declaration_matches_a_timestamp_enum(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
    session_maker,
    file_service: FileService,
    enum_path: str,
):
    """`slot?(enum): [2026-12-12T10:30:00Z]` matches the note's unquoted timestamp."""
    entity = "pilot_timestamp_declared"
    await create_raw_timestamp_enum_schema(
        entity_service, search_service, file_service, entity=entity, enum_path=enum_path
    )
    note_entity = await create_typed_note(
        entity_service,
        search_service,
        title="Slot timestamp declared",
        note_type=entity,
        entity_metadata={},
    )
    await accept_pending_slot_note(test_project, session_maker, note_entity, slot=SLOT_YAML)

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is True
    assert result["errors"] == []
    slot = next(fr for fr in result["field_results"] if fr["field_name"] == "slot")
    assert slot["status"] == "present"
    assert slot["values"] == [SLOT_TIME]


@pytest.mark.asyncio
@pytest.mark.parametrize("enum_path", ["schema", "settings.frontmatter"])
async def test_a_different_unquoted_timestamp_fails_a_timestamp_enum_declaration(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
    session_maker,
    file_service: FileService,
    enum_path: str,
):
    """The negative control: normalizing the declaration adds no new members."""
    entity = "pilot_timestamp_declared_bad"
    await create_raw_timestamp_enum_schema(
        entity_service, search_service, file_service, entity=entity, enum_path=enum_path
    )
    note_entity = await create_typed_note(
        entity_service,
        search_service,
        title="Slot timestamp declared bad",
        note_type=entity,
        entity_metadata={},
    )
    await accept_pending_slot_note(
        test_project, session_maker, note_entity, slot="2026-12-12T11:00:00Z"
    )

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is False
    assert len(result["errors"]) == 1
    slot = next(fr for fr in result["field_results"] if fr["field_name"] == "slot")
    assert slot["status"] == "enum_mismatch"
    assert slot["values"] == ["2026-12-12T11:00:00+00:00"]


# --- Tag shorthand in content enums (#2290 review) ---
# A note's `tags: infra, hiring` is note-format shorthand the indexer splits into tags,
# so a content `tags(enum)` compares the split tags instead of the whole string.


async def create_tag_enum_schema(
    entity_service,
    search_service,
    *,
    entity: str,
):
    """Create a strict schema note whose content `tags` enum allows two tags."""
    schema_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title=f"{entity} Schema",
            directory="schemas",
            note_type="schema",
            entity_metadata={
                "entity": entity,
                "version": 1,
                "schema": {"tags?(enum)": ["infra", "hiring"]},
                "settings": {"validation": "strict"},
            },
            content="Schema with a tag enum.\n",
        )
    )
    await search_service.index_entity(schema_entity)


@pytest.mark.asyncio
async def test_shorthand_tags_satisfy_a_strict_content_tag_enum(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """The #2290 finding: `tags: infra, hiring` passes `tags(enum): [infra, hiring]`."""
    await create_tag_enum_schema(entity_service, search_service, entity="pilot_tag_enum")
    note_entity = await create_typed_note(
        entity_service,
        search_service,
        title="Shorthand tags enum",
        note_type="pilot_tag_enum",
        entity_metadata={"tags": "infra, hiring"},
    )

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is True
    assert result["errors"] == []
    tags = next(fr for fr in result["field_results"] if fr["field_name"] == "tags")
    assert tags["status"] == "present"
    assert tags["values"] == ["infra", "hiring"]


@pytest.mark.asyncio
async def test_an_unknown_shorthand_tag_fails_a_strict_content_tag_enum(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """The negative control: splitting the shorthand adds no new members."""
    await create_tag_enum_schema(entity_service, search_service, entity="pilot_tag_enum_bad")
    note_entity = await create_typed_note(
        entity_service,
        search_service,
        title="Shorthand tags enum bad",
        note_type="pilot_tag_enum_bad",
        entity_metadata={"tags": "infra, oncall"},
    )

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is False
    assert len(result["errors"]) == 1
    assert "oncall" in result["errors"][0]
    tags = next(fr for fr in result["field_results"] if fr["field_name"] == "tags")
    assert tags["status"] == "enum_mismatch"
    assert tags["values"] == ["infra", "oncall"]


@pytest.mark.asyncio
async def test_a_hash_prefixed_tag_list_satisfies_a_strict_content_tag_enum(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """`tags: ["#infra", hiring]` spells the tags the indexer stores."""
    await create_tag_enum_schema(entity_service, search_service, entity="pilot_tag_enum_hash")
    note_entity = await create_typed_note(
        entity_service,
        search_service,
        title="Hash tags enum",
        note_type="pilot_tag_enum_hash",
        entity_metadata={"tags": ["#infra", "hiring"]},
    )

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is True
    assert result["errors"] == []
    tags = next(fr for fr in result["field_results"] if fr["field_name"] == "tags")
    assert tags["status"] == "present"
    assert tags["values"] == ["infra", "hiring"]


@pytest.mark.asyncio
async def test_a_comma_inside_a_tag_list_item_satisfies_a_strict_content_tag_enum(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """`tags: ["infra, hiring"]` is the shorthand written as one list item."""
    await create_tag_enum_schema(entity_service, search_service, entity="pilot_tag_enum_comma")
    note_entity = await create_typed_note(
        entity_service,
        search_service,
        title="Comma tags enum",
        note_type="pilot_tag_enum_comma",
        entity_metadata={"tags": ["infra, hiring"]},
    )

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is True
    assert result["errors"] == []
    tags = next(fr for fr in result["field_results"] if fr["field_name"] == "tags")
    assert tags["status"] == "present"
    assert tags["values"] == ["infra", "hiring"]


@pytest.mark.asyncio
async def test_an_unknown_tag_in_a_tag_list_fails_a_strict_content_tag_enum(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """The negative control: reading the tags adds no new members."""
    await create_tag_enum_schema(entity_service, search_service, entity="pilot_tag_enum_bad_list")
    note_entity = await create_typed_note(
        entity_service,
        search_service,
        title="Bad list tags enum",
        note_type="pilot_tag_enum_bad_list",
        entity_metadata={"tags": ["#infra", "oncall"]},
    )

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is False
    assert len(result["errors"]) == 1
    assert "oncall" in result["errors"][0]
    tags = next(fr for fr in result["field_results"] if fr["field_name"] == "tags")
    assert tags["status"] == "enum_mismatch"
    assert tags["values"] == ["infra", "oncall"]


@pytest.mark.asyncio
async def test_a_hash_prefixed_tag_list_satisfies_a_declared_frontmatter_tag_enum(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """A settings.frontmatter `tags?(enum)` reads the same tags as the content path."""
    await create_typed_frontmatter_schema(
        entity_service,
        search_service,
        entity="pilot_tag_fm_enum",
        frontmatter={"tags?(enum)": ["infra", "hiring"]},
        validation="strict",
    )
    note_entity = await create_typed_note(
        entity_service,
        search_service,
        title="Declared frontmatter tags enum",
        note_type="pilot_tag_fm_enum",
        entity_metadata={"tags": ["#infra", "hiring"]},
    )

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is True
    assert result["errors"] == []
    tags = next(fr for fr in result["field_results"] if fr["field_name"] == "tags")
    assert tags["status"] == "present"
    assert tags["values"] == ["infra", "hiring"]


@pytest.mark.asyncio
async def test_an_empty_tag_list_fails_a_required_strict_frontmatter_tag_enum(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
):
    """`tags: []` spells no tags, so a required enum reports the key missing."""
    await create_typed_frontmatter_schema(
        entity_service,
        search_service,
        entity="pilot_tag_fm_enum_empty",
        frontmatter={"tags(enum)": ["infra", "hiring"]},
        validation="strict",
    )
    note_entity = await create_typed_note(
        entity_service,
        search_service,
        title="Empty declared frontmatter tags enum",
        note_type="pilot_tag_fm_enum_empty",
        entity_metadata={"tags": []},
    )

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is False
    assert result["errors"] == ["Missing required frontmatter key: tags"]
    tags = next(fr for fr in result["field_results"] if fr["field_name"] == "tags")
    assert tags["status"] == "missing"


# --- Timestamp enums through strict validation (#2290 review) ---


async def create_timestamp_enum_schema(
    entity_service,
    search_service,
    *,
    entity: str,
    enum_path: str,
):
    """Create a strict schema note whose `slot` enum allows one ISO timestamp."""
    rule = {"slot?(enum)": [SLOT_TIME]}
    settings: dict[str, Any] = {"validation": "strict"}
    if enum_path == "settings.frontmatter":
        settings["frontmatter"] = rule
    schema_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title=f"{entity} Schema",
            directory="schemas",
            note_type="schema",
            entity_metadata={
                "entity": entity,
                "version": 1,
                "schema": rule if enum_path == "schema" else {"note?": "string"},
                "settings": settings,
            },
            content="Schema with a timestamp enum.\n",
        )
    )
    await search_service.index_entity(schema_entity)


async def accept_pending_slot_note(
    test_project: Project,
    session_maker,
    entity: Entity,
    *,
    slot: str,
):
    """Accept a revision whose unquoted `slot:` still waits to be written to the file."""
    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        await repository.upsert(
            session,
            {
                "entity_id": entity.id,
                "markdown_content": dedent(f"""\
                    ---
                    title: {entity.title}
                    permalink: {entity.permalink}
                    type: {entity.note_type}
                    slot: {slot}
                    ---

                    ## Observations
                    - [note] slot timestamp, not yet materialized
                """),
                "db_version": 60,
                "db_checksum": f"slot-{slot}",
                "file_write_status": "pending",
                "last_source": "test",
            },
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("enum_path", ["schema", "settings.frontmatter"])
async def test_an_unquoted_timestamp_satisfies_a_timestamp_enum(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
    session_maker,
    enum_path: str,
):
    """`slot: 2026-12-12T10:30:00Z` matches the quoted ISO enum on either path."""
    await create_timestamp_enum_schema(
        entity_service, search_service, entity="pilot_timestamp_ok", enum_path=enum_path
    )
    note_entity = await create_typed_note(
        entity_service,
        search_service,
        title="Slot timestamp",
        note_type="pilot_timestamp_ok",
        entity_metadata={},
    )
    await accept_pending_slot_note(test_project, session_maker, note_entity, slot=SLOT_YAML)

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is True
    assert result["errors"] == []
    slot = next(fr for fr in result["field_results"] if fr["field_name"] == "slot")
    assert slot["status"] == "present"
    assert slot["values"] == [SLOT_TIME]


@pytest.mark.asyncio
@pytest.mark.parametrize("enum_path", ["schema", "settings.frontmatter"])
async def test_a_different_unquoted_timestamp_is_still_an_enum_mismatch(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_service,
    search_service,
    session_maker,
    enum_path: str,
):
    """The negative control: a timestamp outside the enum is still rejected."""
    await create_timestamp_enum_schema(
        entity_service, search_service, entity="pilot_timestamp_bad", enum_path=enum_path
    )
    note_entity = await create_typed_note(
        entity_service,
        search_service,
        title="Slot timestamp bad",
        note_type="pilot_timestamp_bad",
        entity_metadata={},
    )
    await accept_pending_slot_note(
        test_project, session_maker, note_entity, slot="2026-12-12T11:00:00Z"
    )

    result = await validate_note_by_identifier(client, v2_project_url, note_entity.permalink)

    assert result["passed"] is False
    assert len(result["errors"]) == 1
    assert "slot" in result["errors"][0]
    slot = next(fr for fr in result["field_results"] if fr["field_name"] == "slot")
    assert slot["status"] == "enum_mismatch"
    assert slot["values"] == ["2026-12-12T11:00:00+00:00"]


# --- Schema fields constrain instances, not definitions (#2287 review) ---


@pytest.mark.asyncio
async def test_schema_fields_only_constrain_instances(
    client: AsyncClient, v2_project_url: str, entity_service, search_service
) -> None:
    for kind, metadata in [
        (
            "schema",
            {
                "entity": "invoice",
                "schema": {"currency": "string"},
                "settings": {"validation": "strict"},
            },
        ),
        ("invoice", {}),
    ]:
        note, _ = await entity_service.create_or_update_entity(
            EntitySchema(
                title=f"Sample {kind}",
                directory="finance",
                note_type=kind,
                entity_metadata=metadata,
                content="No currency specified.",
            )
        )
        await search_service.index_entity(note)

    endpoint = f"{v2_project_url}/schema/validate"
    report = await client.post(endpoint, params={"note_type": "invoice"})
    assert report.status_code == 200
    assert report.json()["error_count"] == 1
    definitions = await client.post(endpoint, params={"note_type": "schema"})
    assert definitions.status_code == 200
    assert definitions.json()["total_entities"] == 1
    assert definitions.json()["total_notes"] == 0
    assert definitions.json()["error_count"] == 0
