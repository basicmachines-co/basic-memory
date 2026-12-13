"""Tests for the RelationRepository."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import delete, event, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from basic_memory import db
from basic_memory.models import Entity, NoteContent, Project, Relation, RelationSearchRefresh
from basic_memory.repository.relation_repository import (
    AcceptedRelationWrite,
    RELATION_GENERATION_WRITE_STATEMENT_SIZE,
    RelationRepository,
    ResolvedRelationWrite,
    ResolvedRelationWriteResult,
    current_relation_generation_statement,
    lock_note_content_before_entity_mutation,
)


@pytest_asyncio.fixture
async def source_entity(session_maker, test_project: Project):
    """Create a source entity for testing relations."""
    entity = Entity(
        project_id=test_project.id,
        title="test_source",
        note_type="test",
        permalink="source/test-source",
        file_path="source/test_source.md",
        content_type="text/markdown",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    async with db.scoped_session(session_maker) as session:
        session.add(entity)
        await session.flush()
        return entity


@pytest_asyncio.fixture
async def target_entity(session_maker, test_project: Project):
    """Create a target entity for testing relations."""
    entity = Entity(
        project_id=test_project.id,
        title="test_target",
        note_type="test",
        permalink="target/test-target",
        file_path="target/test_target.md",
        content_type="text/markdown",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    async with db.scoped_session(session_maker) as session:
        session.add(entity)
        await session.flush()
        return entity


@pytest_asyncio.fixture
async def test_relations(session_maker, source_entity, target_entity, test_project: Project):
    """Create test relations."""
    relations = [
        Relation(
            project_id=test_project.id,
            from_id=source_entity.id,
            to_id=target_entity.id,
            to_name=target_entity.title,
            relation_type="connects_to",
        ),
        Relation(
            project_id=test_project.id,
            from_id=source_entity.id,
            to_id=target_entity.id,
            to_name=target_entity.title,
            relation_type="depends_on",
        ),
    ]
    async with db.scoped_session(session_maker) as session:
        session.add_all(relations)
        await session.flush()
        return relations


@pytest_asyncio.fixture(scope="function")
async def related_entity(entity_repository, session_maker):
    """Create a second entity for testing relations"""
    entity_data = {
        "title": "Related Entity",
        "note_type": "test",
        "permalink": "test/related-entity",
        "file_path": "test/related_entity.md",
        "summary": "A related test entity",
        "content_type": "text/markdown",
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }
    async with db.scoped_session(session_maker) as session:
        return await entity_repository.create(session, entity_data)


async def set_note_content_generation(
    session_maker,
    *,
    source_entity: Entity,
    test_project: Project,
    generation: int,
) -> None:
    """Create or advance the authoritative generation for one relation source."""
    async with db.scoped_session(session_maker) as session:
        note_content = await session.get(NoteContent, source_entity.id)
        if note_content is None:
            session.add(
                NoteContent(
                    entity_id=source_entity.id,
                    project_id=test_project.id,
                    external_id=source_entity.external_id,
                    file_path=source_entity.file_path,
                    markdown_content=f"# Generation {generation}\n",
                    db_version=generation,
                    db_checksum=f"checksum-{generation}",
                    file_write_status="synced",
                )
            )
            return

        note_content.markdown_content = f"# Generation {generation}\n"
        note_content.db_version = generation
        note_content.db_checksum = f"checksum-{generation}"


@pytest_asyncio.fixture(scope="function")
async def sample_relation(
    relation_repository: RelationRepository,
    sample_entity: Entity,
    related_entity: Entity,
    session_maker,
):
    """Create a sample relation for testing"""
    relation_data = {
        "from_id": sample_entity.id,
        "to_id": related_entity.id,
        "to_name": related_entity.title,
        "relation_type": "test_relation",
        "context": "test-context",
    }
    async with db.scoped_session(session_maker) as session:
        return await relation_repository.create(session, relation_data)


@pytest_asyncio.fixture(scope="function")
async def multiple_relations(
    relation_repository: RelationRepository,
    sample_entity: Entity,
    related_entity: Entity,
    session_maker,
):
    """Create multiple relations for testing"""
    relations_data = [
        {
            "from_id": sample_entity.id,
            "to_id": related_entity.id,
            "to_name": related_entity.title,
            "relation_type": "relation_one",
            "context": "context_one",
        },
        {
            "from_id": sample_entity.id,
            "to_id": related_entity.id,
            "to_name": related_entity.title,
            "relation_type": "relation_two",
            "context": "context_two",
        },
        {
            "from_id": related_entity.id,
            "to_id": sample_entity.id,
            "to_name": related_entity.title,
            "relation_type": "relation_one",
            "context": "context_three",
        },
    ]
    async with db.scoped_session(session_maker) as session:
        return [await relation_repository.create(session, data) for data in relations_data]


@pytest.mark.asyncio
async def test_create_relation(
    relation_repository: RelationRepository,
    sample_entity: Entity,
    related_entity: Entity,
    session_maker,
):
    """Test creating a new relation"""
    relation_data = {
        "from_id": sample_entity.id,
        "to_id": related_entity.id,
        "to_name": related_entity.title,
        "relation_type": "test_relation",
        "context": "test-context",
    }
    async with db.scoped_session(session_maker) as session:
        relation = await relation_repository.create(session, relation_data)

    assert relation.from_id == sample_entity.id
    assert relation.to_id == related_entity.id
    assert relation.relation_type == "test_relation"
    assert relation.id is not None  # Should be auto-generated


@pytest.mark.asyncio
async def test_create_relation_entity_does_not_exist(
    relation_repository: RelationRepository,
    sample_entity: Entity,
    related_entity: Entity,
    session_maker,
):
    """Test creating a new relation"""
    relation_data = {
        "from_id": 99999,  # Non-existent entity ID (integer for Postgres compatibility)
        "to_id": related_entity.id,
        "to_name": related_entity.title,
        "relation_type": "test_relation",
        "context": "test-context",
    }
    with pytest.raises(IntegrityError):
        async with db.scoped_session(session_maker) as session:
            await relation_repository.create(session, relation_data)


@pytest.mark.asyncio
async def test_find_by_entities(
    relation_repository: RelationRepository,
    sample_relation: Relation,
    sample_entity: Entity,
    related_entity: Entity,
    session_maker,
):
    """Test finding relations between specific entities"""
    async with db.scoped_session(session_maker) as session:
        relations = await relation_repository.find_by_entities(
            session, sample_entity.id, related_entity.id
        )
    assert len(relations) == 1
    assert relations[0].id == sample_relation.id
    assert relations[0].relation_type == sample_relation.relation_type


@pytest.mark.asyncio
async def test_find_relation(
    relation_repository: RelationRepository, sample_relation: Relation, session_maker
):
    """Test finding relations by type"""
    async with db.scoped_session(session_maker) as session:
        relation = await relation_repository.find_relation(
            session=session,
            from_permalink=sample_relation.from_entity.permalink,
            to_permalink=sample_relation.to_entity.permalink,
            relation_type=sample_relation.relation_type,
        )
    assert relation is not None
    assert relation.id == sample_relation.id


@pytest.mark.asyncio
async def test_find_by_type(
    relation_repository: RelationRepository, sample_relation: Relation, session_maker
):
    """Test finding relations by type"""
    async with db.scoped_session(session_maker) as session:
        relations = await relation_repository.find_by_type(session, "test_relation")
    assert len(relations) == 1
    assert relations[0].id == sample_relation.id


@pytest.mark.asyncio
async def test_find_unresolved_relations(
    relation_repository: RelationRepository,
    sample_entity: Entity,
    related_entity: Entity,
    test_project: Project,
    session_maker,
):
    """Test creating a new relation"""
    await set_note_content_generation(
        session_maker,
        source_entity=sample_entity,
        test_project=test_project,
        generation=1,
    )
    relation_data = {
        "from_id": sample_entity.id,
        "to_id": None,
        "to_name": related_entity.title,
        "relation_type": "test_relation",
        "context": "test-context",
        "generation": 1,
    }
    async with db.scoped_session(session_maker) as session:
        relation = await relation_repository.create(session, relation_data)

        assert relation.from_id == sample_entity.id
        assert relation.to_id is None

        unresolved = await relation_repository.find_unresolved_relations(session)
        assert len(unresolved) == 1
        assert unresolved[0].id == relation.id


@pytest.mark.asyncio
async def test_delete_by_fields_single_field(
    relation_repository: RelationRepository, multiple_relations: list[Relation], session_maker
):
    """Test deleting relations by a single field."""
    # Delete all relations of type 'relation_one'
    async with db.scoped_session(session_maker) as session:
        result = await relation_repository.delete_by_fields(session, relation_type="relation_one")  # pyright: ignore [reportArgumentType]
        assert result is True

        # Verify deletion
        remaining = await relation_repository.find_by_type(session, "relation_one")
        assert len(remaining) == 0

        # Other relations should still exist
        others = await relation_repository.find_by_type(session, "relation_two")
        assert len(others) == 1


@pytest.mark.asyncio
async def test_delete_by_fields_multiple_fields(
    relation_repository: RelationRepository,
    multiple_relations: list[Relation],
    sample_entity: Entity,
    related_entity: Entity,
    session_maker,
):
    """Test deleting relations by multiple fields."""
    # Delete specific relation matching both from_id and relation_type
    async with db.scoped_session(session_maker) as session:
        result = await relation_repository.delete_by_fields(
            session,
            from_id=sample_entity.id,  # pyright: ignore [reportArgumentType]
            relation_type="relation_one",  # pyright: ignore [reportArgumentType]
        )
        assert result is True

        # Verify correct relation was deleted
        remaining = await relation_repository.find_by_entities(
            session, sample_entity.id, related_entity.id
        )
        assert len(remaining) == 1  # Only relation_two should remain
        assert remaining[0].relation_type == "relation_two"


@pytest.mark.asyncio
async def test_delete_by_fields_no_match(
    relation_repository: RelationRepository, multiple_relations: list[Relation], session_maker
):
    """Test delete_by_fields when no relations match."""
    async with db.scoped_session(session_maker) as session:
        result = await relation_repository.delete_by_fields(
            session,
            relation_type="nonexistent_type",  # pyright: ignore [reportArgumentType]
        )
    assert result is False


@pytest.mark.asyncio
async def test_delete_by_fields_all_fields(
    relation_repository: RelationRepository,
    multiple_relations: list[Relation],
    sample_entity: Entity,
    related_entity: Entity,
    session_maker,
):
    """Test deleting relation by matching all fields."""
    # Get first relation's data
    relation = multiple_relations[0]

    # Delete using all fields
    async with db.scoped_session(session_maker) as session:
        result = await relation_repository.delete_by_fields(
            session,
            from_id=relation.from_id,  # pyright: ignore [reportArgumentType]
            to_id=relation.to_id,  # pyright: ignore [reportArgumentType]
            relation_type=relation.relation_type,  # pyright: ignore [reportArgumentType]
        )
        assert result is True

        # Verify only exact match was deleted
        remaining = await relation_repository.find_by_type(session, relation.relation_type)
        assert len(remaining) == 1  # One other relation_one should remain


@pytest.mark.asyncio
async def test_delete_relation_by_id(relation_repository, test_relations, session_maker):
    """Test deleting a relation by ID."""
    relation = test_relations[0]

    async with db.scoped_session(session_maker) as session:
        result = await relation_repository.delete(session, relation.id)
        assert result is True

        # Verify deletion
        remaining = await relation_repository.find_one(
            session, relation_repository.select(Relation).filter(Relation.id == relation.id)
        )
        assert remaining is None


@pytest.mark.asyncio
async def test_delete_relations_by_type(relation_repository, test_relations, session_maker):
    """Test deleting relations by type."""
    async with db.scoped_session(session_maker) as session:
        result = await relation_repository.delete_by_fields(session, relation_type="connects_to")
        assert result is True

        # Verify specific type was deleted
        remaining = await relation_repository.find_by_type(session, "connects_to")
        assert len(remaining) == 0

        # Verify other type still exists
        others = await relation_repository.find_by_type(session, "depends_on")
        assert len(others) == 1


@pytest.mark.asyncio
async def test_delete_relations_by_entities(
    relation_repository, test_relations, source_entity, target_entity, session_maker
):
    """Test deleting relations between specific entities."""
    async with db.scoped_session(session_maker) as session:
        result = await relation_repository.delete_by_fields(
            session, from_id=source_entity.id, to_id=target_entity.id
        )
        assert result is True

        # Verify all relations between entities were deleted
        remaining = await relation_repository.find_by_entities(
            session, source_entity.id, target_entity.id
        )
        assert len(remaining) == 0


@pytest.mark.asyncio
async def test_delete_nonexistent_relation(relation_repository, session_maker):
    """Test deleting a relation that doesn't exist."""
    async with db.scoped_session(session_maker) as session:
        result = await relation_repository.delete_by_fields(session, relation_type="nonexistent")
    assert result is False


# -------------------------------------------------------------------------
# Tests for generation-versioned relation persistence
# -------------------------------------------------------------------------


def test_current_relation_generation_fence_is_portable() -> None:
    """Postgres locks the source row while SQLite safely omits unsupported syntax."""
    statement = current_relation_generation_statement(
        project_id=1,
        entity_id=2,
        generation=3,
    )

    postgres_sql = str(statement.compile(dialect=postgresql.dialect()))
    sqlite_sql = str(statement.compile(dialect=sqlite.dialect()))

    assert "FOR UPDATE" in postgres_sql
    assert "FOR UPDATE" not in sqlite_sql


@pytest.mark.asyncio
async def test_bulk_note_content_fence_sorts_ids_and_is_portable() -> None:
    """Bulk mutation fences share PostgreSQL locking and SQLite omission semantics."""
    session = AsyncMock(spec=AsyncSession)

    await lock_note_content_before_entity_mutation(
        session,
        project_id=1,
        entity_ids=[3, 1, 2, 2],
    )

    statement = session.execute.await_args.args[0]
    statement_params = statement.compile().params
    assert [1, 2, 3] in statement_params.values()
    assert "ORDER BY note_content.entity_id" in str(statement.compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE" in str(statement.compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE" not in str(statement.compile(dialect=sqlite.dialect()))

    session.reset_mock()
    await lock_note_content_before_entity_mutation(
        session,
        project_id=1,
        entity_ids=(),
    )
    session.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_upsert_relation_generation_rejects_empty_and_unbounded_chunks(
    relation_repository: RelationRepository,
    session_maker,
) -> None:
    """Publication statements require one bounded set of unique identities."""
    oversized_relations = [
        AcceptedRelationWrite(
            relation_type="documents",
            target_name=f"Target {index}",
            context=None,
        )
        for index in range(RELATION_GENERATION_WRITE_STATEMENT_SIZE + 1)
    ]
    async with db.scoped_session(session_maker) as session:
        with pytest.raises(ValueError, match="requires at least one relation"):
            await relation_repository.upsert_relation_generation(
                session,
                entity_id=1,
                generation=1,
                relations=[],
            )
        with pytest.raises(ValueError, match="exceeds the bounded statement size"):
            await relation_repository.upsert_relation_generation(
                session,
                entity_id=1,
                generation=1,
                relations=oversized_relations,
            )


@pytest.mark.asyncio
async def test_upsert_relation_generation_resets_resolver_owned_target(
    relation_repository: RelationRepository,
    source_entity: Entity,
    target_entity: Entity,
    test_project: Project,
    session_maker,
) -> None:
    """A newer accepted generation owns context while resolution remains derived."""
    await set_note_content_generation(
        session_maker,
        source_entity=source_entity,
        test_project=test_project,
        generation=1,
    )
    write = AcceptedRelationWrite(
        relation_type="documents",
        target_name="Target Alias",
        context="generation one",
    )
    async with db.scoped_session(session_maker) as session:
        result = await relation_repository.upsert_relation_generation(
            session,
            entity_id=source_entity.id,
            generation=1,
            relations=[write],
        )

    assert result.generation_is_current
    async with db.scoped_session(session_maker) as session:
        relation = (await relation_repository.find_by_type(session, "documents"))[0]
        relation.to_id = target_entity.id

    await set_note_content_generation(
        session_maker,
        source_entity=source_entity,
        test_project=test_project,
        generation=2,
    )
    async with db.scoped_session(session_maker) as session:
        result = await relation_repository.upsert_relation_generation(
            session,
            entity_id=source_entity.id,
            generation=2,
            relations=[
                AcceptedRelationWrite(
                    relation_type="documents",
                    target_name="Target Alias",
                    context="generation two",
                )
            ],
        )

    assert result.generation_is_current
    async with db.scoped_session(session_maker) as session:
        relation = (await relation_repository.find_by_type(session, "documents"))[0]

    assert relation.generation == 2
    assert relation.context == "generation two"
    assert relation.to_id is None
    assert relation.to_name == "Target Alias"


@pytest.mark.asyncio
async def test_upsert_relation_generation_persists_pre_resolved_self_target(
    relation_repository: RelationRepository,
    source_entity: Entity,
    test_project: Project,
    session_maker,
) -> None:
    """Publication preserves the only target resolved safely from accepted bytes."""
    await set_note_content_generation(
        session_maker,
        source_entity=source_entity,
        test_project=test_project,
        generation=1,
    )

    async with db.scoped_session(session_maker) as session:
        result = await relation_repository.upsert_relation_generation(
            session,
            entity_id=source_entity.id,
            generation=1,
            relations=[
                AcceptedRelationWrite(
                    relation_type="documents",
                    target_name=source_entity.file_path,
                    context=None,
                    target_id=source_entity.id,
                )
            ],
        )

    assert result.generation_is_current
    async with db.scoped_session(session_maker) as session:
        relation = (await relation_repository.find_by_type(session, "documents"))[0]
        unresolved = await relation_repository.find_unresolved_relations(session)

    assert relation.to_id == source_entity.id
    assert relation.to_name == source_entity.file_path
    assert unresolved == []


@pytest.mark.asyncio
async def test_upsert_relation_generation_replaces_pre_resolved_self_alias(
    relation_repository: RelationRepository,
    source_entity: Entity,
    test_project: Project,
    session_maker,
) -> None:
    """A newer authored alias replaces the same self-edge without crossing unique domains."""
    await set_note_content_generation(
        session_maker,
        source_entity=source_entity,
        test_project=test_project,
        generation=1,
    )
    async with db.scoped_session(session_maker) as session:
        first = await relation_repository.upsert_relation_generation(
            session,
            entity_id=source_entity.id,
            generation=1,
            relations=[
                AcceptedRelationWrite(
                    relation_type="documents",
                    target_name=source_entity.file_path,
                    context=None,
                    target_id=source_entity.id,
                )
            ],
        )
    assert first.generation_is_current

    await set_note_content_generation(
        session_maker,
        source_entity=source_entity,
        test_project=test_project,
        generation=2,
    )
    async with db.scoped_session(session_maker) as session:
        second = await relation_repository.upsert_relation_generation(
            session,
            entity_id=source_entity.id,
            generation=2,
            relations=[
                AcceptedRelationWrite(
                    relation_type="documents",
                    target_name=source_entity.title,
                    context="new alias",
                    target_id=source_entity.id,
                )
            ],
        )
    assert second.generation_is_current

    async with db.scoped_session(session_maker) as session:
        relations = await relation_repository.find_by_type(session, "documents")

    assert len(relations) == 1
    assert relations[0].generation == 2
    assert relations[0].to_id == source_entity.id
    assert relations[0].to_name == source_entity.title
    assert relations[0].context == "new alias"


@pytest.mark.asyncio
async def test_stale_relation_generation_cannot_reinsert_absent_key_or_cleanup_newer_rows(
    relation_repository: RelationRepository,
    source_entity: Entity,
    test_project: Project,
    session_maker,
) -> None:
    """The source fence makes every statement from an already-stale writer inert."""
    await set_note_content_generation(
        session_maker,
        source_entity=source_entity,
        test_project=test_project,
        generation=2,
    )
    async with db.scoped_session(session_maker) as session:
        current = await relation_repository.upsert_relation_generation(
            session,
            entity_id=source_entity.id,
            generation=2,
            relations=[
                AcceptedRelationWrite(
                    relation_type="current",
                    target_name="Current Target",
                    context=None,
                )
            ],
        )
    assert current.generation_is_current

    async with db.scoped_session(session_maker) as session:
        stale_upsert = await relation_repository.upsert_relation_generation(
            session,
            entity_id=source_entity.id,
            generation=1,
            relations=[
                AcceptedRelationWrite(
                    relation_type="removed",
                    target_name="Removed Target",
                    context=None,
                )
            ],
        )
    async with db.scoped_session(session_maker) as session:
        stale_cleanup = await relation_repository.cleanup_relation_generations(
            session,
            entity_id=source_entity.id,
            generation=1,
            published_identities=frozenset({("removed", "Removed Target")}),
        )

    assert not stale_upsert.generation_is_current
    assert not stale_cleanup.generation_is_current
    async with db.scoped_session(session_maker) as session:
        relations = await relation_repository.find_all(session)

    assert [(relation.relation_type, relation.generation) for relation in relations] == [
        ("current", 2)
    ]


@pytest.mark.asyncio
async def test_newer_relation_generation_replaces_then_cleans_older_set(
    relation_repository: RelationRepository,
    source_entity: Entity,
    test_project: Project,
    session_maker,
) -> None:
    """A later generation updates retained identities before removing superseded rows."""
    await set_note_content_generation(
        session_maker,
        source_entity=source_entity,
        test_project=test_project,
        generation=1,
    )
    async with db.scoped_session(session_maker) as session:
        await relation_repository.upsert_relation_generation(
            session,
            entity_id=source_entity.id,
            generation=1,
            relations=[
                AcceptedRelationWrite("old", "Old Target", None),
                AcceptedRelationWrite("shared", "Shared Target", "old context"),
            ],
        )
    async with db.scoped_session(session_maker) as session:
        await relation_repository.cleanup_relation_generations(
            session,
            entity_id=source_entity.id,
            generation=1,
            published_identities=frozenset({("old", "Old Target"), ("shared", "Shared Target")}),
        )

    await set_note_content_generation(
        session_maker,
        source_entity=source_entity,
        test_project=test_project,
        generation=2,
    )
    async with db.scoped_session(session_maker) as session:
        current = await relation_repository.upsert_relation_generation(
            session,
            entity_id=source_entity.id,
            generation=2,
            relations=[
                AcceptedRelationWrite("new", "New Target", None),
                AcceptedRelationWrite("shared", "Shared Target", "new context"),
            ],
        )
    async with db.scoped_session(session_maker) as session:
        cleanup = await relation_repository.cleanup_relation_generations(
            session,
            entity_id=source_entity.id,
            generation=2,
            published_identities=frozenset({("new", "New Target"), ("shared", "Shared Target")}),
        )

    assert current.generation_is_current
    assert cleanup.generation_is_current
    async with db.scoped_session(session_maker) as session:
        relations = sorted(await relation_repository.find_all(session), key=lambda row: row.to_name)

    assert [
        (relation.relation_type, relation.to_name, relation.context, relation.generation)
        for relation in relations
    ] == [
        ("new", "New Target", None, 2),
        ("shared", "Shared Target", "new context", 2),
    ]


@pytest.mark.asyncio
async def test_empty_relation_generation_cleanup_removes_the_older_set(
    relation_repository: RelationRepository,
    source_entity: Entity,
    test_project: Project,
    session_maker,
) -> None:
    """An accepted empty relation set still publishes through guarded cleanup."""
    await set_note_content_generation(
        session_maker,
        source_entity=source_entity,
        test_project=test_project,
        generation=2,
    )
    async with db.scoped_session(session_maker) as session:
        await relation_repository.add(
            session,
            Relation(
                project_id=test_project.id,
                from_id=source_entity.id,
                to_name="Removed Target",
                relation_type="removed",
                generation=1,
            ),
        )

    async with db.scoped_session(session_maker) as session:
        cleanup = await relation_repository.cleanup_relation_generations(
            session,
            entity_id=source_entity.id,
            generation=2,
            published_identities=frozenset(),
        )

    assert cleanup.generation_is_current
    async with db.scoped_session(session_maker) as session:
        assert await relation_repository.find_all(session) == []


@pytest.mark.asyncio
async def test_same_generation_republish_removes_relations_it_no_longer_writes(
    relation_repository: RelationRepository,
    source_entity: Entity,
    test_project: Project,
    session_maker,
) -> None:
    """A full reindex of unchanged bytes after a parser change drops stale edges (#1741)."""
    await set_note_content_generation(
        session_maker,
        source_entity=source_entity,
        test_project=test_project,
        generation=3,
    )
    first_parse = [
        AcceptedRelationWrite("links_to", "Kept Target", None),
        AcceptedRelationWrite("links_to", "Inline Code Target", None),
    ]
    async with db.scoped_session(session_maker) as session:
        await relation_repository.upsert_relation_generation(
            session, entity_id=source_entity.id, generation=3, relations=first_parse
        )
    async with db.scoped_session(session_maker) as session:
        await relation_repository.cleanup_relation_generations(
            session,
            entity_id=source_entity.id,
            generation=3,
            published_identities=frozenset(
                (relation.relation_type, relation.target_name) for relation in first_parse
            ),
        )

    # Same bytes, same generation, new parser: the inline-code link is gone.
    second_parse = [AcceptedRelationWrite("links_to", "Kept Target", None)]
    async with db.scoped_session(session_maker) as session:
        await relation_repository.upsert_relation_generation(
            session, entity_id=source_entity.id, generation=3, relations=second_parse
        )
    async with db.scoped_session(session_maker) as session:
        cleanup = await relation_repository.cleanup_relation_generations(
            session,
            entity_id=source_entity.id,
            generation=3,
            published_identities=frozenset({("links_to", "Kept Target")}),
        )

    assert cleanup.generation_is_current
    async with db.scoped_session(session_maker) as session:
        relations = await relation_repository.find_all(session)
    assert [(relation.to_name, relation.generation) for relation in relations] == [
        ("Kept Target", 3)
    ]


@pytest.mark.asyncio
async def test_apply_resolved_targets_accepts_empty_plan(
    relation_repository: RelationRepository,
    session_maker,
):
    """An empty resolver batch has no transaction side effects."""
    async with db.scoped_session(session_maker) as session:
        result = await relation_repository.apply_resolved_targets(session, [])

    assert result == ResolvedRelationWriteResult(
        affected_entity_ids=frozenset(),
        duplicate_relation_ids=(),
    )


@pytest.mark.asyncio
async def test_legacy_relation_without_note_content_remains_resolvable(
    relation_repository: RelationRepository,
    source_entity: Entity,
    target_entity: Entity,
    test_project: Project,
    session_maker,
) -> None:
    """Migration-era generation-zero relations remain live until source bootstrap."""
    legacy_relation = Relation(
        project_id=test_project.id,
        from_id=source_entity.id,
        to_id=None,
        to_name=target_entity.title,
        relation_type="documents",
        generation=0,
    )
    async with db.scoped_session(session_maker) as session:
        session.add(legacy_relation)
        await session.flush()
        relation_id = legacy_relation.id

    async with db.scoped_session(session_maker) as session:
        unresolved = await relation_repository.find_unresolved_relations(session)
    assert [relation.id for relation in unresolved] == [relation_id]

    async with db.scoped_session(session_maker) as session:
        result = await relation_repository.apply_resolved_targets(
            session,
            [
                ResolvedRelationWrite(
                    relation_id=relation_id,
                    from_id=source_entity.id,
                    generation=0,
                    original_target_name=target_entity.title,
                    target_id=target_entity.id,
                    target_external_id=target_entity.external_id,
                    relation_type="documents",
                )
            ],
        )

    assert result == ResolvedRelationWriteResult(
        affected_entity_ids=frozenset({source_entity.id}),
        duplicate_relation_ids=(),
    )
    async with db.scoped_session(session_maker) as session:
        relation = await relation_repository.find_by_id(session, relation_id)

    assert relation is not None
    assert relation.to_id == target_entity.id
    assert relation.generation == 0


@pytest.mark.asyncio
async def test_legacy_relation_becomes_stale_after_note_content_bootstrap(
    relation_repository: RelationRepository,
    source_entity: Entity,
    target_entity: Entity,
    test_project: Project,
    session_maker,
) -> None:
    """Bootstrapping the source closes the generation-zero compatibility path."""
    legacy_relation = Relation(
        project_id=test_project.id,
        from_id=source_entity.id,
        to_id=None,
        to_name=target_entity.title,
        relation_type="documents",
        generation=0,
    )
    async with db.scoped_session(session_maker) as session:
        session.add(legacy_relation)
        await session.flush()
        relation_id = legacy_relation.id

    await set_note_content_generation(
        session_maker,
        source_entity=source_entity,
        test_project=test_project,
        generation=1,
    )
    write = ResolvedRelationWrite(
        relation_id=relation_id,
        from_id=source_entity.id,
        generation=0,
        original_target_name=target_entity.title,
        target_id=target_entity.id,
        target_external_id=target_entity.external_id,
        relation_type="documents",
    )

    async with db.scoped_session(session_maker) as session:
        unresolved = await relation_repository.find_unresolved_relations(session)
        result = await relation_repository.apply_resolved_targets(session, [write])

    assert unresolved == []
    assert result == ResolvedRelationWriteResult(
        affected_entity_ids=frozenset(),
        duplicate_relation_ids=(),
        stale_relation_ids=(relation_id,),
    )


@pytest.mark.asyncio
async def test_apply_resolved_targets_batches_updates_and_duplicate_cleanup(
    relation_repository: RelationRepository,
    source_entity: Entity,
    target_entity: Entity,
    related_entity: Entity,
    test_project: Project,
    session_maker,
):
    """Targets update together while redundant resolved edges are removed."""
    await set_note_content_generation(
        session_maker,
        source_entity=source_entity,
        test_project=test_project,
        generation=1,
    )
    accepted_target = Relation(
        project_id=test_project.id,
        from_id=source_entity.id,
        to_id=None,
        to_name="Target Alias",
        relation_type="documents",
        generation=1,
    )
    accepted_related = Relation(
        project_id=test_project.id,
        from_id=source_entity.id,
        to_id=None,
        to_name="Related Alias",
        relation_type="references",
        generation=1,
    )
    existing_edge = Relation(
        project_id=test_project.id,
        from_id=source_entity.id,
        to_id=target_entity.id,
        to_name=target_entity.title,
        relation_type="links_to",
        generation=1,
    )
    redundant_unresolved = Relation(
        project_id=test_project.id,
        from_id=source_entity.id,
        to_id=None,
        to_name="Duplicate Target Alias",
        relation_type="links_to",
        generation=1,
    )
    async with db.scoped_session(session_maker) as session:
        session.add_all([accepted_target, accepted_related, existing_edge, redundant_unresolved])
        await session.flush()
        accepted_target_id = accepted_target.id
        accepted_related_id = accepted_related.id
        redundant_unresolved_id = redundant_unresolved.id

    async with db.scoped_session(session_maker) as session:
        result = await relation_repository.apply_resolved_targets(
            session,
            [
                ResolvedRelationWrite(
                    relation_id=accepted_related_id,
                    from_id=source_entity.id,
                    generation=1,
                    original_target_name="Related Alias",
                    target_id=related_entity.id,
                    target_external_id=related_entity.external_id,
                    relation_type="references",
                ),
                ResolvedRelationWrite(
                    relation_id=redundant_unresolved_id,
                    from_id=source_entity.id,
                    generation=1,
                    original_target_name="Duplicate Target Alias",
                    target_id=target_entity.id,
                    target_external_id=target_entity.external_id,
                    relation_type="links_to",
                ),
                ResolvedRelationWrite(
                    relation_id=accepted_target_id,
                    from_id=source_entity.id,
                    generation=1,
                    original_target_name="Target Alias",
                    target_id=target_entity.id,
                    target_external_id=target_entity.external_id,
                    relation_type="documents",
                ),
            ],
        )

    assert result == ResolvedRelationWriteResult(
        affected_entity_ids=frozenset({source_entity.id}),
        duplicate_relation_ids=(redundant_unresolved_id,),
    )

    async with db.scoped_session(session_maker) as session:
        documents = await relation_repository.find_by_type(session, "documents")
        references = await relation_repository.find_by_type(session, "references")
        links = await relation_repository.find_by_type(session, "links_to")
        redundant = await relation_repository.find_by_id(session, redundant_unresolved_id)

    assert [(relation.to_id, relation.to_name) for relation in documents] == [
        (target_entity.id, "Target Alias")
    ]
    assert [(relation.to_id, relation.to_name) for relation in references] == [
        (related_entity.id, "Related Alias")
    ]
    assert [(relation.to_id, relation.to_name) for relation in links] == [
        (target_entity.id, target_entity.title)
    ]
    assert redundant is None


@pytest.mark.asyncio
async def test_apply_resolved_targets_preserves_customer_aliases(
    relation_repository: RelationRepository,
    source_entity: Entity,
    target_entity: Entity,
    related_entity: Entity,
    test_project: Project,
    session_maker,
):
    """Resolver-owned target backfill leaves customer-authored aliases unchanged."""
    await set_note_content_generation(
        session_maker,
        source_entity=source_entity,
        test_project=test_project,
        generation=1,
    )
    first_relation = Relation(
        project_id=test_project.id,
        from_id=source_entity.id,
        to_id=None,
        to_name=target_entity.title,
        relation_type="renames_to",
        generation=1,
    )
    second_relation = Relation(
        project_id=test_project.id,
        from_id=source_entity.id,
        to_id=None,
        to_name=related_entity.title,
        relation_type="renames_to",
        generation=1,
    )
    async with db.scoped_session(session_maker) as session:
        session.add_all([first_relation, second_relation])
        await session.flush()
        first_relation_id = first_relation.id
        second_relation_id = second_relation.id

    async with db.scoped_session(session_maker) as session:
        result = await relation_repository.apply_resolved_targets(
            session,
            [
                ResolvedRelationWrite(
                    relation_id=first_relation_id,
                    from_id=source_entity.id,
                    generation=1,
                    original_target_name=target_entity.title,
                    target_id=related_entity.id,
                    target_external_id=related_entity.external_id,
                    relation_type="renames_to",
                ),
                ResolvedRelationWrite(
                    relation_id=second_relation_id,
                    from_id=source_entity.id,
                    generation=1,
                    original_target_name=related_entity.title,
                    target_id=target_entity.id,
                    target_external_id=target_entity.external_id,
                    relation_type="renames_to",
                ),
            ],
        )

    assert result.duplicate_relation_ids == ()
    async with db.scoped_session(session_maker) as session:
        relations = await relation_repository.find_by_type(session, "renames_to")

    assert {(relation.id, relation.to_id, relation.to_name) for relation in relations} == {
        (first_relation_id, related_entity.id, target_entity.title),
        (second_relation_id, target_entity.id, related_entity.title),
    }


@pytest.mark.asyncio
async def test_apply_resolved_targets_bounds_sql_for_oversized_collision_domain(
    relation_repository: RelationRepository,
    source_entity: Entity,
    test_project: Project,
    session_maker,
):
    """One large collision domain stays bounded without rewriting customer aliases."""
    await set_note_content_generation(
        session_maker,
        source_entity=source_entity,
        test_project=test_project,
        generation=1,
    )
    domain_size = 1_100
    now = datetime.now(timezone.utc)
    target_entities = [
        Entity(
            project_id=test_project.id,
            title=f"Large Domain Target {index}",
            note_type="test",
            permalink=f"large-domain/target-{index}",
            file_path=f"large-domain/target-{index}.md",
            content_type="text/markdown",
            created_at=now,
            updated_at=now,
        )
        for index in range(domain_size)
    ]
    async with db.scoped_session(session_maker) as session:
        session.add_all(target_entities)
        await session.flush()
        unresolved_relations = [
            Relation(
                project_id=test_project.id,
                from_id=source_entity.id,
                to_id=None,
                to_name=target_entities[(index + 1) % domain_size].title,
                relation_type="large_domain",
                generation=1,
            )
            for index in range(domain_size)
        ]
        session.add_all(unresolved_relations)
        await session.flush()
        writes = [
            ResolvedRelationWrite(
                relation_id=relation.id,
                from_id=source_entity.id,
                generation=1,
                original_target_name=relation.to_name,
                target_id=target.id,
                target_external_id=target.external_id,
                relation_type=relation.relation_type,
            )
            for relation, target in zip(unresolved_relations, target_entities, strict=True)
        ]
        expected_targets = {
            (target.id, relation.to_name)
            for relation, target in zip(unresolved_relations, target_entities, strict=True)
        }

    async with db.scoped_session(session_maker) as session:
        result = await relation_repository.apply_resolved_targets(session, writes)

    assert result == ResolvedRelationWriteResult(
        affected_entity_ids=frozenset({source_entity.id}),
        duplicate_relation_ids=(),
    )
    async with db.scoped_session(session_maker) as session:
        resolved_targets = set(
            (
                await session.execute(
                    select(Relation.to_id, Relation.to_name).where(
                        Relation.project_id == test_project.id,
                        Relation.relation_type == "large_domain",
                    )
                )
            )
            .tuples()
            .all()
        )

    assert resolved_targets == expected_targets


@pytest.mark.asyncio
async def test_apply_resolved_targets_is_inert_after_source_generation_advances(
    relation_repository: RelationRepository,
    source_entity: Entity,
    target_entity: Entity,
    test_project: Project,
    session_maker,
):
    """A resolver plan cannot mutate relation intent from an older accepted note."""
    await set_note_content_generation(
        session_maker,
        source_entity=source_entity,
        test_project=test_project,
        generation=1,
    )
    unresolved_relation = Relation(
        project_id=test_project.id,
        from_id=source_entity.id,
        to_id=None,
        to_name="Target Alias",
        relation_type="documents",
        generation=1,
    )
    async with db.scoped_session(session_maker) as session:
        session.add(unresolved_relation)
        await session.flush()
        relation_id = unresolved_relation.id

    stale_write = ResolvedRelationWrite(
        relation_id=relation_id,
        from_id=source_entity.id,
        generation=1,
        original_target_name=unresolved_relation.to_name,
        target_id=target_entity.id,
        target_external_id=target_entity.external_id,
        relation_type=unresolved_relation.relation_type,
    )
    await set_note_content_generation(
        session_maker,
        source_entity=source_entity,
        test_project=test_project,
        generation=2,
    )

    async with db.scoped_session(session_maker) as session:
        result = await relation_repository.apply_resolved_targets(session, [stale_write])

    assert result == ResolvedRelationWriteResult(
        affected_entity_ids=frozenset(),
        duplicate_relation_ids=(),
        stale_relation_ids=(relation_id,),
    )
    async with db.scoped_session(session_maker) as session:
        relation = await relation_repository.find_by_id(session, relation_id)
        pending_refreshes = await relation_repository.list_pending_search_refreshes(session)

    assert relation is not None
    assert relation.to_id is None
    assert relation.to_name == "Target Alias"
    assert pending_refreshes == []


@pytest.mark.asyncio
async def test_apply_resolved_targets_rejects_relation_newer_than_source_generation(
    relation_repository: RelationRepository,
    source_entity: Entity,
    target_entity: Entity,
    test_project: Project,
    session_maker,
):
    """A relation ahead of authoritative note content fails as corrupted state."""
    await set_note_content_generation(
        session_maker,
        source_entity=source_entity,
        test_project=test_project,
        generation=1,
    )
    future_relation = Relation(
        project_id=test_project.id,
        from_id=source_entity.id,
        to_id=None,
        to_name="Future Alias",
        relation_type="documents",
        generation=2,
    )
    async with db.scoped_session(session_maker) as session:
        session.add(future_relation)
        await session.flush()
        relation_id = future_relation.id

    async with db.scoped_session(session_maker) as session:
        with pytest.raises(
            RuntimeError,
            match="Relation generation cannot be newer than its source note_content",
        ):
            await relation_repository.apply_resolved_targets(
                session,
                [
                    ResolvedRelationWrite(
                        relation_id=relation_id,
                        from_id=source_entity.id,
                        generation=1,
                        original_target_name="Future Alias",
                        target_id=target_entity.id,
                        target_external_id=target_entity.external_id,
                        relation_type="documents",
                    )
                ],
            )


@pytest.mark.asyncio
async def test_apply_resolved_targets_replaces_older_resolved_occupant(
    relation_repository: RelationRepository,
    source_entity: Entity,
    target_entity: Entity,
    test_project: Project,
    session_maker,
):
    """Current intent wins the resolved uniqueness key from an older generation."""
    await set_note_content_generation(
        session_maker,
        source_entity=source_entity,
        test_project=test_project,
        generation=2,
    )
    older_resolved_relation = Relation(
        project_id=test_project.id,
        from_id=source_entity.id,
        to_id=target_entity.id,
        to_name="Older Alias",
        relation_type="documents",
        generation=1,
    )
    current_unresolved_relation = Relation(
        project_id=test_project.id,
        from_id=source_entity.id,
        to_id=None,
        to_name="Current Alias",
        relation_type="documents",
        generation=2,
    )
    async with db.scoped_session(session_maker) as session:
        session.add_all([older_resolved_relation, current_unresolved_relation])
        await session.flush()
        older_relation_id = older_resolved_relation.id
        current_relation_id = current_unresolved_relation.id

    async with db.scoped_session(session_maker) as session:
        result = await relation_repository.apply_resolved_targets(
            session,
            [
                ResolvedRelationWrite(
                    relation_id=current_relation_id,
                    from_id=source_entity.id,
                    generation=2,
                    original_target_name="Current Alias",
                    target_id=target_entity.id,
                    target_external_id=target_entity.external_id,
                    relation_type="documents",
                )
            ],
        )

    assert result == ResolvedRelationWriteResult(
        affected_entity_ids=frozenset({source_entity.id}),
        duplicate_relation_ids=(),
    )
    async with db.scoped_session(session_maker) as session:
        older_relation = await relation_repository.find_by_id(session, older_relation_id)
        current_relation = await relation_repository.find_by_id(session, current_relation_id)

    assert older_relation is None
    assert current_relation is not None
    assert current_relation.to_id == target_entity.id
    assert current_relation.to_name == "Current Alias"
    assert current_relation.generation == 2


@pytest.mark.asyncio
async def test_apply_resolved_targets_chooses_lowest_id_for_current_alias_collision(
    relation_repository: RelationRepository,
    source_entity: Entity,
    target_entity: Entity,
    test_project: Project,
    session_maker,
):
    """Same-generation aliases resolving to one target choose a stable winner."""
    await set_note_content_generation(
        session_maker,
        source_entity=source_entity,
        test_project=test_project,
        generation=3,
    )
    first_relation = Relation(
        project_id=test_project.id,
        from_id=source_entity.id,
        to_id=None,
        to_name="Alias A",
        relation_type="documents",
        generation=3,
    )
    second_relation = Relation(
        project_id=test_project.id,
        from_id=source_entity.id,
        to_id=None,
        to_name="Alias B",
        relation_type="documents",
        generation=3,
    )
    async with db.scoped_session(session_maker) as session:
        session.add_all([first_relation, second_relation])
        await session.flush()
        first_relation_id = first_relation.id
        second_relation_id = second_relation.id

    writes = [
        ResolvedRelationWrite(
            relation_id=second_relation_id,
            from_id=source_entity.id,
            generation=3,
            original_target_name="Alias B",
            target_id=target_entity.id,
            target_external_id=target_entity.external_id,
            relation_type="documents",
        ),
        ResolvedRelationWrite(
            relation_id=first_relation_id,
            from_id=source_entity.id,
            generation=3,
            original_target_name="Alias A",
            target_id=target_entity.id,
            target_external_id=target_entity.external_id,
            relation_type="documents",
        ),
    ]
    async with db.scoped_session(session_maker) as session:
        result = await relation_repository.apply_resolved_targets(session, writes)

    assert result == ResolvedRelationWriteResult(
        affected_entity_ids=frozenset({source_entity.id}),
        duplicate_relation_ids=(second_relation_id,),
    )
    async with db.scoped_session(session_maker) as session:
        winner = await relation_repository.find_by_id(session, first_relation_id)
        duplicate = await relation_repository.find_by_id(session, second_relation_id)

    assert winner is not None
    assert winner.to_id == target_entity.id
    assert winner.to_name == "Alias A"
    assert duplicate is None


@pytest.mark.asyncio
async def test_apply_resolved_targets_skips_reused_target_identity(
    relation_repository: RelationRepository,
    source_entity: Entity,
    target_entity: Entity,
    test_project: Project,
    session_maker,
):
    """A stale target ID cannot connect an edge to a replacement entity."""
    await set_note_content_generation(
        session_maker,
        source_entity=source_entity,
        test_project=test_project,
        generation=1,
    )
    unresolved_relation = Relation(
        project_id=test_project.id,
        from_id=source_entity.id,
        to_id=None,
        to_name="Original Target Alias",
        relation_type="documents",
        generation=1,
    )
    async with db.scoped_session(session_maker) as session:
        session.add(unresolved_relation)
        await session.flush()
        relation_id = unresolved_relation.id

    stale_write = ResolvedRelationWrite(
        relation_id=relation_id,
        from_id=source_entity.id,
        generation=1,
        original_target_name=unresolved_relation.to_name,
        target_id=target_entity.id,
        target_external_id=target_entity.external_id,
        relation_type=unresolved_relation.relation_type,
    )

    # Trigger: the snapshotted target is deleted before relation repair commits.
    # Why: SQLite can reuse its numeric ID for an unrelated entity.
    # Outcome: the replacement has the same database ID but a new stable external ID.
    now = datetime.now(timezone.utc)
    async with db.scoped_session(session_maker) as session:
        await session.execute(delete(Entity).where(Entity.id == target_entity.id))
        replacement = Entity(
            id=target_entity.id,
            project_id=test_project.id,
            title="Replacement Target",
            note_type="test",
            permalink="target/replacement-target",
            file_path="target/replacement_target.md",
            content_type="text/markdown",
            created_at=now,
            updated_at=now,
        )
        session.add(replacement)
        await session.flush()
        replacement_external_id = replacement.external_id

    async with db.scoped_session(session_maker) as session:
        result = await relation_repository.apply_resolved_targets(session, [stale_write])

    assert result == ResolvedRelationWriteResult(
        affected_entity_ids=frozenset(),
        duplicate_relation_ids=(),
        stale_relation_ids=(relation_id,),
    )
    assert replacement_external_id != stale_write.target_external_id
    async with db.scoped_session(session_maker) as session:
        relation = await relation_repository.find_by_id(session, relation_id)

    assert relation is not None
    assert relation.to_id is None
    assert relation.to_name == "Original Target Alias"


@pytest.mark.asyncio
async def test_apply_resolved_targets_skips_reused_relation_identity(
    relation_repository: RelationRepository,
    source_entity: Entity,
    target_entity: Entity,
    test_project: Project,
    session_maker,
):
    """A stale command cannot resolve a replacement row that reused its database ID."""
    await set_note_content_generation(
        session_maker,
        source_entity=source_entity,
        test_project=test_project,
        generation=1,
    )
    original_relation = Relation(
        project_id=test_project.id,
        from_id=source_entity.id,
        to_id=None,
        to_name="Original Alias",
        relation_type="documents",
        generation=1,
    )
    async with db.scoped_session(session_maker) as session:
        session.add(original_relation)
        await session.flush()
        reused_relation_id = original_relation.id

    stale_write = ResolvedRelationWrite(
        relation_id=reused_relation_id,
        from_id=source_entity.id,
        generation=1,
        original_target_name=original_relation.to_name,
        target_id=target_entity.id,
        target_external_id=target_entity.external_id,
        relation_type=original_relation.relation_type,
    )

    # Trigger: accepted-note replacement deletes the old unresolved row before repair writes.
    # Why: SQLite may reuse the deleted row ID for a different outgoing relation.
    # Outcome: the replacement deliberately carries the same ID but a different identity.
    async with db.scoped_session(session_maker) as session:
        assert await relation_repository.delete(session, reused_relation_id)
        session.add(
            Relation(
                id=reused_relation_id,
                project_id=test_project.id,
                from_id=source_entity.id,
                to_id=None,
                to_name="Replacement Alias",
                relation_type="supersedes",
                generation=1,
            )
        )

    async with db.scoped_session(session_maker) as session:
        result = await relation_repository.apply_resolved_targets(session, [stale_write])

    assert result == ResolvedRelationWriteResult(
        affected_entity_ids=frozenset(),
        duplicate_relation_ids=(),
        stale_relation_ids=(reused_relation_id,),
    )
    async with db.scoped_session(session_maker) as session:
        replacement = await relation_repository.find_by_id(session, reused_relation_id)
        pending_refreshes = await relation_repository.list_pending_search_refreshes(session)

    assert replacement is not None
    assert replacement.to_id is None
    assert replacement.to_name == "Replacement Alias"
    assert replacement.relation_type == "supersedes"
    assert pending_refreshes == []


@pytest.mark.asyncio
async def test_stale_generation_cannot_begin_relation_publication(
    relation_repository: RelationRepository,
    source_entity: Entity,
    test_project: Project,
    session_maker,
):
    """A stale generation cannot create retry work that would mask a newer snapshot."""
    await set_note_content_generation(
        session_maker,
        source_entity=source_entity,
        test_project=test_project,
        generation=2,
    )

    async with db.scoped_session(session_maker) as session:
        result = await relation_repository.begin_relation_generation_publication(
            session,
            entity_id=source_entity.id,
            generation=1,
        )

    assert not result.generation_is_current
    async with db.scoped_session(session_maker) as session:
        markers = list(
            (
                await session.scalars(
                    select(RelationSearchRefresh).where(
                        RelationSearchRefresh.entity_id == source_entity.id
                    )
                )
            ).all()
        )
    assert markers == []


@pytest.mark.asyncio
async def test_resolution_touches_sources_and_entity_rendered_targets(
    session_maker, source_entity, target_entity, test_relations, test_project: Project
):
    """A resolved source changes; a target changes only while it renders from its entity row.

    A target with stored note content shows outgoing links only, so a new incoming
    link leaves its cached response correct.
    """
    repository = RelationRepository(project_id=test_project.id)

    async with db.scoped_session(session_maker) as session:
        touched = await repository.note_ids_touched_by_resolution(
            session, source_entity_ids=[source_entity.id]
        )
    assert touched == {source_entity.external_id, target_entity.external_id}

    await set_note_content_generation(
        session_maker, source_entity=target_entity, test_project=test_project, generation=1
    )
    async with db.scoped_session(session_maker) as session:
        touched = await repository.note_ids_touched_by_resolution(
            session, source_entity_ids=[source_entity.id]
        )
        nothing = await repository.note_ids_touched_by_resolution(session, source_entity_ids=[])
    assert touched == {source_entity.external_id}
    assert nothing == frozenset()


# --- Unresolved incoming links a context read can report (#2206) ---


async def _add_note(
    session_maker,
    project_id: int,
    *,
    title: str,
    permalink: str,
    file_path: str,
) -> Entity:
    """Create one note row with the identity a relation target text names."""
    entity = Entity(
        project_id=project_id,
        title=title,
        note_type="note",
        permalink=permalink,
        file_path=file_path,
        content_type="text/markdown",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    async with db.scoped_session(session_maker) as session:
        session.add(entity)
        await session.flush()
        return entity


@pytest.mark.asyncio
async def test_unresolved_incoming_links_report_only_drainable_names(
    relation_repository: RelationRepository,
    session_maker,
    test_project: Project,
    engine_factory,
    db_backend,
):
    """A pending link is reported only while some pass could still drain it.

    The invariant the context read depends on: whatever sets `relations_pending`
    must be reducible by the resolver. A dangling target, an ambiguous title, a
    row another project owns, and a row a newer generation superseded are all
    excluded here rather than left to the caller.
    """
    async with db.scoped_session(session_maker) as session:
        other_project = Project(name="other-project", path="/other-project")
        session.add(other_project)
        await session.flush()
        other_project_id = other_project.id

    target = await _add_note(
        session_maker,
        test_project.id,
        title="Alias Target",
        permalink="notes/alias-target",
        file_path="notes/Alias Target.md",
    )
    await _add_note(
        session_maker,
        test_project.id,
        title="Shared Title",
        permalink="notes/shared-a",
        file_path="notes/Shared A.md",
    )
    await _add_note(
        session_maker,
        test_project.id,
        title="Shared Title",
        permalink="notes/shared-b",
        file_path="notes/Shared B.md",
    )
    source = await _add_note(
        session_maker,
        test_project.id,
        title="Source",
        permalink="notes/source",
        file_path="notes/Source.md",
    )
    await set_note_content_generation(
        session_maker, source_entity=source, test_project=test_project, generation=1
    )

    # A source whose publication already advanced past the generation its rows carry.
    stale_target = await _add_note(
        session_maker,
        test_project.id,
        title="Stale Target",
        permalink="notes/stale-target",
        file_path="notes/Stale Target.md",
    )
    stale_source = await _add_note(
        session_maker,
        test_project.id,
        title="Stale Source",
        permalink="notes/stale-source",
        file_path="notes/Stale Source.md",
    )
    await set_note_content_generation(
        session_maker, source_entity=stale_source, test_project=test_project, generation=1
    )

    async with db.scoped_session(session_maker) as session:
        await relation_repository.upsert_relation_generation(
            session,
            entity_id=source.id,
            generation=1,
            relations=[
                # (i) the target note's permalink, (ii) a title only it holds.
                AcceptedRelationWrite("depends_on", "notes/alias-target", None),
                AcceptedRelationWrite("relates_to", "Alias Target", None),
                # (iii) a title two notes hold: no pass wires it up.
                AcceptedRelationWrite("mentions", "Shared Title", None),
            ],
        )
        await relation_repository.upsert_relation_generation(
            session,
            entity_id=stale_source.id,
            generation=1,
            relations=[AcceptedRelationWrite("depends_on", "notes/stale-target", None)],
        )
    await set_note_content_generation(
        session_maker, source_entity=stale_source, test_project=test_project, generation=2
    )

    # (v) the same kind of target text published by another project's note.
    foreign_target = await _add_note(
        session_maker,
        test_project.id,
        title="Foreign Target",
        permalink="notes/foreign-target",
        file_path="notes/Foreign Target.md",
    )
    other_source = await _add_note(
        session_maker,
        other_project_id,
        title="Other Source",
        permalink="other/source",
        file_path="other/Source.md",
    )
    await set_note_content_generation(
        session_maker, source_entity=other_source, test_project=other_project, generation=1
    )
    async with db.scoped_session(session_maker) as session:
        await RelationRepository(project_id=other_project_id).upsert_relation_generation(
            session,
            entity_id=other_source.id,
            generation=1,
            relations=[AcceptedRelationWrite("depends_on", "notes/foreign-target", None)],
        )

    names: set[str] = {
        name
        for name in (
            target.permalink,
            target.title,
            target.file_path,
            stale_target.permalink,
            foreign_target.permalink,
            "Shared Title",
            # (iv) a target text that names no note at all.
            "notes/does-not-exist",
        )
        if name is not None
    }

    engine, _ = engine_factory
    statements: list[tuple[str, object]] = []

    def record(*args: object) -> None:
        statement = str(args[2])
        # Connection setup (PRAGMA foreign_keys) is not part of the read's cost.
        if statement.lstrip().upper().startswith("PRAGMA"):
            return
        statements.append((statement, args[3]))

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        async with db.scoped_session(session_maker) as session:
            links = await relation_repository.find_unresolved_incoming_links(session, names=names)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)

    # One bounded statement answers the question for every name at once.
    assert len(statements) == 1, statements
    assert {(link.to_name, link.title_matches) for link in links} == {
        ("notes/alias-target", 0),
        ("Alias Target", 1),
        ("Shared Title", 2),
    }

    # The read is index-served on the relation table: bounded by project and name,
    # never a scan of every relation in the project.
    statement, parameters = statements[0]
    async with engine.connect() as connection:
        if db_backend == "postgres":
            # Tiny test tables make a sequential scan the cheapest plan; turning it
            # off shows whether the index can serve the query at all.
            await connection.exec_driver_sql("SET enable_seqscan = off")
            plan_rows = await connection.exec_driver_sql(f"EXPLAIN {statement}", parameters)
            plan = "\n".join(str(row[-1]) for row in plan_rows.all())
            await connection.exec_driver_sql("RESET enable_seqscan")
            assert "Index Scan" in plan or "Bitmap Index Scan" in plan, plan
            assert "Seq Scan on relation" not in plan, plan
        else:
            plan_rows = await connection.exec_driver_sql(
                f"EXPLAIN QUERY PLAN {statement}", parameters
            )
            plan = "\n".join(str(row[-1]) for row in plan_rows.all())
            assert "SEARCH relation USING INDEX" in plan, plan
            assert "SCAN relation" not in plan, plan


@pytest.mark.asyncio
async def test_unresolved_incoming_links_costs_nothing_without_names(
    relation_repository: RelationRepository,
    source_entity: Entity,
    test_project: Project,
    session_maker,
):
    """A caller with no note names asks the database nothing."""
    await set_note_content_generation(
        session_maker, source_entity=source_entity, test_project=test_project, generation=1
    )
    async with db.scoped_session(session_maker) as session:
        await relation_repository.upsert_relation_generation(
            session,
            entity_id=source_entity.id,
            generation=1,
            relations=[AcceptedRelationWrite("documents", "Alias Target", None)],
        )

    async with db.scoped_session(session_maker) as session:
        assert await relation_repository.find_unresolved_incoming_links(session, names=[]) == []
