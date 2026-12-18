"""Tests for the EntityRepository."""

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import PurePosixPath

import pytest
import pytest_asyncio
from sqlalchemy import event, inspect, select
from sqlalchemy.engine import Connection, ExecutionContext

from basic_memory import db
from basic_memory.models import Entity, Observation, Relation, Project
from basic_memory.repository.entity_repository import EntityRepository
from basic_memory.utils import generate_permalink


@pytest_asyncio.fixture
async def entity_with_observations(session_maker, sample_entity):
    """Create an entity with observations."""
    async with db.scoped_session(session_maker) as session:
        observations = [
            Observation(
                project_id=sample_entity.project_id,
                entity_id=sample_entity.id,
                content="First observation",
            ),
            Observation(
                project_id=sample_entity.project_id,
                entity_id=sample_entity.id,
                content="Second observation",
            ),
        ]
        session.add_all(observations)
        return sample_entity


@pytest_asyncio.fixture
async def related_results(session_maker, test_project: Project):
    """Create entities with relations between them."""
    async with db.scoped_session(session_maker) as session:
        source = Entity(
            project_id=test_project.id,
            title="source",
            note_type="test",
            permalink="source/source",
            file_path="source/source.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        target = Entity(
            project_id=test_project.id,
            title="target",
            note_type="test",
            permalink="target/target",
            file_path="target/target.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(source)
        session.add(target)
        await session.flush()

        relation = Relation(
            project_id=test_project.id,
            from_id=source.id,
            to_id=target.id,
            to_name=target.title,
            relation_type="connects_to",
        )
        session.add(relation)

        return source, target, relation


@pytest.mark.asyncio
async def test_create_entity(entity_repository: EntityRepository, session_maker):
    """Test creating a new entity"""
    entity_data = {
        "project_id": entity_repository.project_id,
        "title": "Test",
        "note_type": "test",
        "permalink": "test/test",
        "file_path": "test/test.md",
        "content_type": "text/markdown",
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }
    async with db.scoped_session(session_maker) as session:
        entity = await entity_repository.create(session, entity_data)

        # Verify returned object
        assert entity.id is not None
        assert entity.title == "Test"
        assert isinstance(entity.created_at, datetime)
        assert isinstance(entity.updated_at, datetime)

        # Verify in database
        found = await entity_repository.find_by_id(session, entity.id)
        assert found is not None
        assert found.id is not None
        assert found.id == entity.id
        assert found.title == entity.title

        # assert relations are eagerly loaded
        assert len(entity.observations) == 0
        assert len(entity.relations) == 0


@pytest.mark.asyncio
async def test_create_all(entity_repository: EntityRepository, session_maker):
    """Test creating a new entity"""
    entity_data = [
        {
            "project_id": entity_repository.project_id,
            "title": "Test_1",
            "note_type": "test",
            "permalink": "test/test-1",
            "file_path": "test/test_1.md",
            "content_type": "text/markdown",
            "created_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
        },
        {
            "project_id": entity_repository.project_id,
            "title": "Test-2",
            "note_type": "test",
            "permalink": "test/test-2",
            "file_path": "test/test_2.md",
            "content_type": "text/markdown",
            "created_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
        },
    ]
    async with db.scoped_session(session_maker) as session:
        entities = await entity_repository.create_all(session, entity_data)

        assert len(entities) == 2
        entity = entities[0]

        # Verify in database
        found = await entity_repository.find_by_id(session, entity.id)
        assert found is not None
        assert found.id is not None
        assert found.id == entity.id
        assert found.title == entity.title

        # assert relations are eagerly loaded
        assert len(entity.observations) == 0
        assert len(entity.relations) == 0


@pytest.mark.asyncio
async def test_find_by_id(
    entity_repository: EntityRepository, sample_entity: Entity, session_maker
):
    """Test finding an entity by ID"""
    async with db.scoped_session(session_maker) as session:
        found = await entity_repository.find_by_id(session, sample_entity.id)
        assert found is not None
        assert found.id == sample_entity.id
        assert found.title == sample_entity.title

        # Verify against direct database query
        stmt = select(Entity).where(Entity.id == sample_entity.id)
        result = await session.execute(stmt)
        db_entity = result.scalar_one()
        assert db_entity.id == found.id
        assert db_entity.title == found.title


@pytest.mark.asyncio
async def test_update_entity(
    entity_repository: EntityRepository, sample_entity: Entity, session_maker
):
    """Test updating an entity"""
    async with db.scoped_session(session_maker) as session:
        updated = await entity_repository.update(
            session, sample_entity.id, {"title": "Updated title"}
        )
        assert updated is not None
        assert updated.title == "Updated title"

        # Verify in database
        stmt = select(Entity).where(Entity.id == sample_entity.id)
        result = await session.execute(stmt)
        db_entity = result.scalar_one()
        assert db_entity.title == "Updated title"


@pytest.mark.asyncio
async def test_update_entity_returns_with_relations_and_observations(
    entity_repository: EntityRepository,
    entity_with_observations,
    test_project: Project,
    session_maker,
):
    """Test that update() returns entity with observations and relations eagerly loaded."""
    entity = entity_with_observations

    # Create a target entity and relation
    async with db.scoped_session(session_maker) as session:
        target = Entity(
            project_id=test_project.id,
            title="target",
            note_type="test",
            permalink="target/target",
            file_path="target/target.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(target)
        await session.flush()

        relation = Relation(
            project_id=test_project.id,
            from_id=entity.id,
            to_id=target.id,
            to_name=target.title,
            relation_type="connects_to",
        )
        session.add(relation)

        # Now update the entity
        updated = await entity_repository.update(
            session, entity.id, {"title": "Updated with relations"}
        )

        # Verify returned entity has observations and relations accessible
        # (would raise DetachedInstanceError if not eagerly loaded)
        assert updated is not None
        assert updated.title == "Updated with relations"

        # Access observations - should NOT raise DetachedInstanceError
        assert len(updated.observations) == 2
        assert updated.observations[0].content in ["First observation", "Second observation"]

        # Access relations - should NOT raise DetachedInstanceError
        assert len(updated.relations) == 1
        assert updated.relations[0].relation_type == "connects_to"
        assert updated.relations[0].to_name == "target"


@pytest.mark.asyncio
async def test_delete_entity(entity_repository: EntityRepository, sample_entity, session_maker):
    """Test deleting an entity."""
    async with db.scoped_session(session_maker) as session:
        result = await entity_repository.delete(session, sample_entity.id)
        assert result is True

        # Verify deletion
        deleted = await entity_repository.find_by_id(session, sample_entity.id)
        assert deleted is None


@pytest.mark.asyncio
async def test_delete_entity_with_observations(
    entity_repository: EntityRepository, entity_with_observations, session_maker
):
    """Test deleting an entity cascades to its observations."""
    entity = entity_with_observations

    async with db.scoped_session(session_maker) as session:
        result = await entity_repository.delete(session, entity.id)
        assert result is True

        # Verify entity deletion
        deleted = await entity_repository.find_by_id(session, entity.id)
        assert deleted is None

        # Verify observations were cascaded
        query = select(Observation).filter(Observation.entity_id == entity.id)
        result = await session.execute(query)
        remaining_observations = result.scalars().all()
        assert len(remaining_observations) == 0


@pytest.mark.asyncio
async def test_delete_entities_by_type(
    entity_repository: EntityRepository, sample_entity, session_maker
):
    """Test deleting entities by type."""
    async with db.scoped_session(session_maker) as session:
        result = await entity_repository.delete_by_fields(
            session, note_type=sample_entity.note_type
        )
        assert result is True

        # Verify deletion
        query = select(Entity).filter(Entity.note_type == sample_entity.note_type)
        result = await session.execute(query)
        remaining = result.scalars().all()
        assert len(remaining) == 0


@pytest.mark.asyncio
async def test_delete_entity_with_relations(
    entity_repository: EntityRepository, related_results, session_maker
):
    """Test deleting an entity cascades to its relations."""
    source, target, relation = related_results

    # Delete source entity
    async with db.scoped_session(session_maker) as session:
        result = await entity_repository.delete(session, source.id)
        assert result is True

        # Verify relation was cascaded
        query = select(Relation).filter(Relation.from_id == source.id)
        result = await session.execute(query)
        remaining_relations = result.scalars().all()
        assert len(remaining_relations) == 0

        # Verify target entity still exists.
        target_exists = await entity_repository.find_by_id(session, target.id)
        assert target_exists is not None


@pytest.mark.asyncio
async def test_delete_nonexistent_entity(entity_repository: EntityRepository, session_maker):
    """Test deleting an entity that doesn't exist."""
    async with db.scoped_session(session_maker) as session:
        result = await entity_repository.delete(session, 0)
    assert result is False


@pytest_asyncio.fixture
async def test_entities(session_maker, test_project: Project):
    """Create multiple test entities."""
    async with db.scoped_session(session_maker) as session:
        entities = [
            Entity(
                project_id=test_project.id,
                title="entity1",
                note_type="test",
                permalink="type1/entity1",
                file_path="type1/entity1.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
            Entity(
                project_id=test_project.id,
                title="entity2",
                note_type="test",
                permalink="type1/entity2",
                file_path="type1/entity2.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
            Entity(
                project_id=test_project.id,
                title="entity3",
                note_type="test",
                permalink="type2/entity3",
                file_path="type2/entity3.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
        ]
        session.add_all(entities)
        return entities


@pytest.mark.asyncio
async def test_find_by_permalinks(
    entity_repository: EntityRepository, test_entities, session_maker
):
    """Test finding multiple entities by their type/name pairs."""
    async with db.scoped_session(session_maker) as session:
        # Test finding multiple entities
        permalinks = [e.permalink for e in test_entities]
        found = await entity_repository.find_by_permalinks(session, permalinks)
        assert len(found) == 3
        names = {e.title for e in found}
        assert names == {"entity1", "entity2", "entity3"}

        # Test finding subset of entities
        permalinks = [e.permalink for e in test_entities if e.title != "entity2"]
        found = await entity_repository.find_by_permalinks(session, permalinks)
        assert len(found) == 2
        names = {e.title for e in found}
        assert names == {"entity1", "entity3"}

        # Test with non-existent entities
        permalinks = ["type1/entity1", "type3/nonexistent"]
        found = await entity_repository.find_by_permalinks(session, permalinks)
        assert len(found) == 1
        assert found[0].title == "entity1"

        # Test empty input
        found = await entity_repository.find_by_permalinks(session, [])
        assert len(found) == 0


@pytest.mark.asyncio
async def test_generate_permalink_from_file_path():
    """Test permalink generation from different file paths."""
    test_cases = [
        ("docs/My Feature.md", "docs/my-feature"),
        ("specs/API (v2).md", "specs/api-v2"),
        ("notes/2024/Q1 Planning!!!.md", "notes/2024/q1-planning"),
        ("test/Über File.md", "test/uber-file"),
        ("docs/my_feature_name.md", "docs/my-feature-name"),
        ("specs/multiple--dashes.md", "specs/multiple-dashes"),
        ("notes/trailing/space/ file.md", "notes/trailing/space/file"),
    ]

    for input_path, expected in test_cases:
        result = generate_permalink(input_path)
        assert result == expected, f"Failed for {input_path}"
        # Verify the result passes validation
        Entity(
            title="test",
            note_type="test",
            permalink=result,
            file_path=input_path,
            content_type="text/markdown",
        )  # This will raise ValueError if invalid


@pytest.mark.asyncio
async def test_get_by_title(entity_repository: EntityRepository, session_maker):
    """Test getting an entity by title."""
    # Create test entities
    async with db.scoped_session(session_maker) as session:
        entities = [
            Entity(
                project_id=entity_repository.project_id,
                title="Unique Title",
                note_type="test",
                permalink="test/unique-title",
                file_path="test/unique-title.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
            Entity(
                project_id=entity_repository.project_id,
                title="Another Title",
                note_type="test",
                permalink="test/another-title",
                file_path="test/another-title.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
            Entity(
                project_id=entity_repository.project_id,
                title="Another Title",
                note_type="test",
                permalink="test/another-title-1",
                file_path="test/another-title-1.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
        ]
        session.add_all(entities)
        await session.flush()

    async with db.scoped_session(session_maker) as session:
        # Test getting by exact title
        found = await entity_repository.get_by_title(session, "Unique Title")
        assert found is not None
        assert len(found) == 1
        assert found[0].title == "Unique Title"

        # Test case sensitivity
        found = await entity_repository.get_by_title(session, "unique title")
        assert not found  # Should be case-sensitive

        # Test non-existent title
        found = await entity_repository.get_by_title(session, "Non Existent")
        assert not found

        # Test multiple rows found
        found = await entity_repository.get_by_title(session, "Another Title")
        assert len(found) == 2


@pytest.mark.asyncio
async def test_get_by_title_returns_shortest_path_first(
    entity_repository: EntityRepository, session_maker
):
    """Test that duplicate titles are returned with shortest path first.

    When multiple entities share the same title in different folders,
    the one with the shortest file path should be returned first.
    This provides consistent, predictable link resolution.
    """
    async with db.scoped_session(session_maker) as session:
        # Create entities with same title but different path lengths
        # Insert in reverse order to ensure we're testing ordering, not insertion order
        entities = [
            Entity(
                project_id=entity_repository.project_id,
                title="My Note",
                note_type="note",
                permalink="archive/old/2024/my-note",
                file_path="archive/old/2024/My Note.md",  # longest path
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
            Entity(
                project_id=entity_repository.project_id,
                title="My Note",
                note_type="note",
                permalink="docs/my-note",
                file_path="docs/My Note.md",  # medium path
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
            Entity(
                project_id=entity_repository.project_id,
                title="My Note",
                note_type="note",
                permalink="my-note",
                file_path="My Note.md",  # shortest path (root)
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
        ]
        session.add_all(entities)
        await session.flush()

    async with db.scoped_session(session_maker) as session:
        # Get all entities with title "My Note"
        found = await entity_repository.get_by_title(session, "My Note")

        # Should return all 3
        assert len(found) == 3

        # Should be ordered by path length (shortest first)
        assert found[0].file_path == "My Note.md"  # shortest
        assert found[1].file_path == "docs/My Note.md"  # medium
        assert found[2].file_path == "archive/old/2024/My Note.md"  # longest


@pytest.mark.asyncio
async def test_get_by_file_path(entity_repository: EntityRepository, session_maker):
    """Test getting an entity by title."""
    # Create test entities
    async with db.scoped_session(session_maker) as session:
        entities = [
            Entity(
                project_id=entity_repository.project_id,
                title="Unique Title",
                note_type="test",
                permalink="test/unique-title",
                file_path="test/unique-title.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
        ]
        session.add_all(entities)
        await session.flush()

    async with db.scoped_session(session_maker) as session:
        # Test getting by file_path
        found = await entity_repository.get_by_file_path(session, "test/unique-title.md")
        assert found is not None
        assert found.title == "Unique Title"

        # Test non-existent file_path
        found = await entity_repository.get_by_file_path(session, "not/a/real/file.md")
        assert found is None


@pytest.mark.asyncio
async def test_get_distinct_directories(entity_repository: EntityRepository, session_maker):
    """Test getting distinct directory paths from entity file paths."""
    # Create test entities with various directory structures
    async with db.scoped_session(session_maker) as session:
        entities = [
            Entity(
                project_id=entity_repository.project_id,
                title="File 1",
                note_type="test",
                permalink="docs/guides/file1",
                file_path="docs/guides/file1.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
            Entity(
                project_id=entity_repository.project_id,
                title="File 2",
                note_type="test",
                permalink="docs/guides/file2",
                file_path="docs/guides/file2.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
            Entity(
                project_id=entity_repository.project_id,
                title="File 3",
                note_type="test",
                permalink="docs/api/file3",
                file_path="docs/api/file3.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
            Entity(
                project_id=entity_repository.project_id,
                title="File 4",
                note_type="test",
                permalink="specs/file4",
                file_path="specs/file4.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
            Entity(
                project_id=entity_repository.project_id,
                title="File 5",
                note_type="test",
                permalink="notes/2024/q1/file5",
                file_path="notes/2024/q1/file5.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
        ]
        session.add_all(entities)
        await session.flush()

    async with db.scoped_session(session_maker) as session:
        # Get distinct directories
        directories = await entity_repository.get_distinct_directories(session)

    # Verify directories are extracted correctly
    assert isinstance(directories, list)
    assert len(directories) > 0

    # Should include all parent directories but not filenames
    expected_dirs = {
        "docs",
        "docs/guides",
        "docs/api",
        "notes",
        "notes/2024",
        "notes/2024/q1",
        "specs",
    }
    assert set(directories) == expected_dirs

    # Verify results are sorted
    assert directories == sorted(directories)

    # Verify no file paths are included
    for dir_path in directories:
        assert not dir_path.endswith(".md")


@pytest.mark.asyncio
async def test_get_distinct_directories_empty_db(
    entity_repository: EntityRepository, session_maker
):
    """Test getting distinct directories when database is empty."""
    async with db.scoped_session(session_maker) as session:
        directories = await entity_repository.get_distinct_directories(session)
    assert directories == []


@pytest.mark.asyncio
async def test_find_by_directory_prefix(entity_repository: EntityRepository, session_maker):
    """Test finding entities by directory prefix."""
    # Create test entities in various directories
    async with db.scoped_session(session_maker) as session:
        entities = [
            Entity(
                project_id=entity_repository.project_id,
                title="File 1",
                note_type="test",
                permalink="docs/file1",
                file_path="docs/file1.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
            Entity(
                project_id=entity_repository.project_id,
                title="File 2",
                note_type="test",
                permalink="docs/guides/file2",
                file_path="docs/guides/file2.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
            Entity(
                project_id=entity_repository.project_id,
                title="File 3",
                note_type="test",
                permalink="docs/api/file3",
                file_path="docs/api/file3.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
            Entity(
                project_id=entity_repository.project_id,
                title="File 4",
                note_type="test",
                permalink="specs/file4",
                file_path="specs/file4.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
        ]
        session.add_all(entities)
        await session.flush()

    async with db.scoped_session(session_maker) as session:
        # Test finding all entities in "docs" directory and subdirectories
        docs_entities = await entity_repository.find_by_directory_prefix(session, "docs")
        assert len(docs_entities) == 3
        file_paths = {e.file_path for e in docs_entities}
        assert file_paths == {"docs/file1.md", "docs/guides/file2.md", "docs/api/file3.md"}

        # Test finding entities in "docs/guides" subdirectory
        guides_entities = await entity_repository.find_by_directory_prefix(session, "docs/guides")
        assert len(guides_entities) == 1
        assert guides_entities[0].file_path == "docs/guides/file2.md"

        # Test finding entities in "specs" directory
        specs_entities = await entity_repository.find_by_directory_prefix(session, "specs")
        assert len(specs_entities) == 1
        assert specs_entities[0].file_path == "specs/file4.md"

        # Test with root directory (empty string)
        all_entities = await entity_repository.find_by_directory_prefix(session, "")
        assert len(all_entities) == 4

        # Test with root directory (slash)
        all_entities = await entity_repository.find_by_directory_prefix(session, "/")
        assert len(all_entities) == 4

        # Test with non-existent directory
        nonexistent = await entity_repository.find_by_directory_prefix(session, "nonexistent")
        assert len(nonexistent) == 0


@pytest.mark.asyncio
async def test_find_by_directory_prefix_basic_fields_only(
    entity_repository: EntityRepository, session_maker
):
    """Test that find_by_directory_prefix returns basic entity fields.

    Note: This method uses use_query_options=False for performance,
    so it doesn't eager load relationships. Directory trees only need
    basic entity fields.
    """
    # Create test entity
    async with db.scoped_session(session_maker) as session:
        entity = Entity(
            project_id=entity_repository.project_id,
            title="Test Entity",
            note_type="test",
            permalink="docs/test",
            file_path="docs/test.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(entity)
        await session.flush()

    async with db.scoped_session(session_maker) as session:
        # Query entity by directory prefix
        entities = await entity_repository.find_by_directory_prefix(session, "docs")
        assert len(entities) == 1

        # Verify basic fields are present (all we need for directory trees)
        entity = entities[0]
        assert entity.title == "Test Entity"
        assert entity.file_path == "docs/test.md"
        assert entity.permalink == "docs/test"
        assert entity.note_type == "test"
        assert entity.content_type == "text/markdown"
        assert entity.updated_at is not None


@pytest.mark.asyncio
async def test_find_by_directory_prefix_root_skips_eager_loading(
    entity_repository: EntityRepository, session_maker
):
    """A root listing reads entity rows only, never the graph behind them."""
    async with db.scoped_session(session_maker) as session:
        source = Entity(
            project_id=entity_repository.project_id,
            title="Source",
            note_type="test",
            permalink="docs/source",
            file_path="docs/source.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        target = Entity(
            project_id=entity_repository.project_id,
            title="Target",
            note_type="test",
            permalink="notes/target",
            file_path="notes/target.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add_all([source, target])
        await session.flush()
        session.add_all(
            [
                Observation(
                    project_id=entity_repository.project_id,
                    entity_id=source.id,
                    content="Source observation",
                ),
                Relation(
                    project_id=entity_repository.project_id,
                    from_id=source.id,
                    to_id=target.id,
                    to_name="notes/target",
                    relation_type="links_to",
                ),
            ]
        )

    for root in ("", "/"):
        statements: list[str] = []

        def record_statement(
            connection: Connection,
            cursor: object,
            statement: str,
            parameters: Sequence[object] | Mapping[str, object],
            context: ExecutionContext,
            executemany: bool,
        ) -> None:
            statements.append(statement)

        async with db.scoped_session(session_maker) as session:
            engine = session.get_bind()
            event.listen(engine, "before_cursor_execute", record_statement)
            try:
                entities = await entity_repository.find_by_directory_prefix(session, root)
            finally:
                event.remove(engine, "before_cursor_execute", record_statement)

        assert {entity.file_path for entity in entities} == {
            "docs/source.md",
            "notes/target.md",
        }
        for entity in entities:
            # `Entity.relations` is a Python property over both mapped collections,
            # so the mapped relationship names are what `unloaded` reports.
            assert {
                "observations",
                "incoming_relations",
                "outgoing_relations",
            } <= set(inspect(entity).unloaded)
        assert len(statements) == 1


@pytest.mark.asyncio
async def test_get_all_file_paths(entity_repository: EntityRepository, session_maker):
    """Test getting all file paths for deletion detection during sync."""
    # Create test entities with various file paths
    async with db.scoped_session(session_maker) as session:
        entities = [
            Entity(
                project_id=entity_repository.project_id,
                title="File 1",
                note_type="test",
                permalink="docs/file1",
                file_path="docs/file1.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
            Entity(
                project_id=entity_repository.project_id,
                title="File 2",
                note_type="test",
                permalink="specs/file2",
                file_path="specs/file2.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
            Entity(
                project_id=entity_repository.project_id,
                title="File 3",
                note_type="test",
                permalink="notes/file3",
                file_path="notes/file3.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
        ]
        session.add_all(entities)
        await session.flush()

    async with db.scoped_session(session_maker) as session:
        # Get all file paths
        file_paths = await entity_repository.get_all_file_paths(session)

    # Verify results
    assert isinstance(file_paths, list)
    assert len(file_paths) == 3
    assert set(file_paths) == {"docs/file1.md", "specs/file2.md", "notes/file3.md"}


@pytest.mark.asyncio
async def test_get_all_file_paths_empty_db(entity_repository: EntityRepository, session_maker):
    """Test getting all file paths when database is empty."""
    async with db.scoped_session(session_maker) as session:
        file_paths = await entity_repository.get_all_file_paths(session)
    assert file_paths == []


@pytest.mark.asyncio
async def test_get_all_file_paths_performance(entity_repository: EntityRepository, session_maker):
    """Test that get_all_file_paths doesn't load entities or relationships.

    This method is optimized for deletion detection during streaming sync.
    It should only query file_path strings, not full entity objects.
    """
    # Create test entity with observations and relations
    async with db.scoped_session(session_maker) as session:
        # Create entities
        entity1 = Entity(
            project_id=entity_repository.project_id,
            title="Entity 1",
            note_type="test",
            permalink="test/entity1",
            file_path="test/entity1.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        entity2 = Entity(
            project_id=entity_repository.project_id,
            title="Entity 2",
            note_type="test",
            permalink="test/entity2",
            file_path="test/entity2.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add_all([entity1, entity2])
        await session.flush()

        # Add observations to entity1
        observation = Observation(
            project_id=entity_repository.project_id,
            entity_id=entity1.id,
            content="Test observation",
            category="note",
        )
        session.add(observation)

        # Add relation between entities
        relation = Relation(
            project_id=entity_repository.project_id,
            from_id=entity1.id,
            to_id=entity2.id,
            to_name=entity2.title,
            relation_type="relates_to",
        )
        session.add(relation)
        await session.flush()

    async with db.scoped_session(session_maker) as session:
        # Get all file paths - should be fast and not load relationships
        file_paths = await entity_repository.get_all_file_paths(session)

        # Verify results - just file paths, no entities or relationships loaded
        assert len(file_paths) == 2
        assert set(file_paths) == {"test/entity1.md", "test/entity2.md"}

        # Result should be list of strings, not entity objects
        for path in file_paths:
            assert isinstance(path, str)


@pytest.mark.asyncio
async def test_get_all_file_paths_project_isolation(
    entity_repository: EntityRepository, session_maker
):
    """Test that get_all_file_paths only returns paths from the current project."""
    # Create entities in the repository's project
    async with db.scoped_session(session_maker) as session:
        entity1 = Entity(
            project_id=entity_repository.project_id,
            title="Project 1 File",
            note_type="test",
            permalink="test/file1",
            file_path="test/file1.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(entity1)
        await session.flush()

        # Create a second project
        project2 = Project(name="other-project", path="/tmp/other")
        session.add(project2)
        await session.flush()

        # Create entity in different project
        entity2 = Entity(
            project_id=project2.id,
            title="Project 2 File",
            note_type="test",
            permalink="test/file2",
            file_path="test/file2.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(entity2)
        await session.flush()

    async with db.scoped_session(session_maker) as session:
        # Get all file paths for project 1
        file_paths = await entity_repository.get_all_file_paths(session)

        # Should only include files from project 1
        assert len(file_paths) == 1
        assert file_paths == ["test/file1.md"]


# -------------------------------------------------------------------------
# Tests for lightweight permalink resolution methods
# -------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_permalink_exists(
    entity_repository: EntityRepository, sample_entity: Entity, session_maker
):
    """Test checking if a permalink exists without loading full entity."""
    # Existing permalink should return True
    assert sample_entity.permalink is not None
    async with db.scoped_session(session_maker) as session:
        assert await entity_repository.permalink_exists(session, sample_entity.permalink) is True

        # Non-existent permalink should return False
        assert await entity_repository.permalink_exists(session, "nonexistent/permalink") is False


@pytest.mark.asyncio
async def test_permalink_exists_project_isolation(
    entity_repository: EntityRepository, session_maker
):
    """Test that permalink_exists respects project isolation."""
    async with db.scoped_session(session_maker) as session:
        # Create entity in repository's project
        entity1 = Entity(
            project_id=entity_repository.project_id,
            title="Project 1 Entity",
            note_type="test",
            permalink="test/entity1",
            file_path="test/entity1.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(entity1)

        # Create a second project with same permalink
        project2 = Project(name="other-project", path="/tmp/other")
        session.add(project2)
        await session.flush()

        entity2 = Entity(
            project_id=project2.id,
            title="Project 2 Entity",
            note_type="test",
            permalink="test/entity2",
            file_path="test/entity2.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(entity2)

    async with db.scoped_session(session_maker) as session:
        # Should find entity1's permalink in project 1
        assert await entity_repository.permalink_exists(session, "test/entity1") is True

        # Should NOT find entity2's permalink (it's in project 2)
        assert await entity_repository.permalink_exists(session, "test/entity2") is False


@pytest.mark.asyncio
async def test_get_file_path_for_permalink(
    entity_repository: EntityRepository, sample_entity: Entity, session_maker
):
    """Test getting file_path for a permalink without loading full entity."""
    # Existing permalink should return file_path
    assert sample_entity.permalink is not None
    async with db.scoped_session(session_maker) as session:
        file_path = await entity_repository.get_file_path_for_permalink(
            session, sample_entity.permalink
        )
        assert file_path == sample_entity.file_path

        # Non-existent permalink should return None
        result = await entity_repository.get_file_path_for_permalink(
            session, "nonexistent/permalink"
        )
        assert result is None


@pytest.mark.asyncio
async def test_get_permalink_for_file_path(
    entity_repository: EntityRepository, sample_entity: Entity, session_maker
):
    """Test getting permalink for a file_path without loading full entity."""
    # Existing file_path should return permalink
    async with db.scoped_session(session_maker) as session:
        permalink = await entity_repository.get_permalink_for_file_path(
            session, sample_entity.file_path
        )
        assert permalink == sample_entity.permalink

        # Non-existent file_path should return None
        result = await entity_repository.get_permalink_for_file_path(session, "nonexistent/path.md")
        assert result is None


@pytest.mark.asyncio
async def test_get_all_permalinks(entity_repository: EntityRepository, session_maker):
    """Test getting all permalinks without loading full entities."""
    async with db.scoped_session(session_maker) as session:
        entity1 = Entity(
            project_id=entity_repository.project_id,
            title="Entity 1",
            note_type="test",
            permalink="test/entity1",
            file_path="test/entity1.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        entity2 = Entity(
            project_id=entity_repository.project_id,
            title="Entity 2",
            note_type="test",
            permalink="test/entity2",
            file_path="test/entity2.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add_all([entity1, entity2])

    async with db.scoped_session(session_maker) as session:
        permalinks = await entity_repository.get_all_permalinks(session)

    assert len(permalinks) == 2
    assert set(permalinks) == {"test/entity1", "test/entity2"}

    # Results should be strings, not entities
    for permalink in permalinks:
        assert isinstance(permalink, str)


@pytest.mark.asyncio
async def test_find_by_ids_for_hydration_skips_eager_load_options(
    entity_repository: EntityRepository,
    sample_entity: Entity,
    monkeypatch: pytest.MonkeyPatch,
    session_maker,
):
    """Context hydration should bypass relationship loader options."""

    def fail_get_load_options():
        raise AssertionError("hydration lookup must not eager load entity relationships")

    monkeypatch.setattr(entity_repository, "get_load_options", fail_get_load_options)

    async with db.scoped_session(session_maker) as session:
        found = await entity_repository.find_by_ids_for_hydration(session, [sample_entity.id])

    assert len(found) == 1
    assert found[0].id == sample_entity.id
    assert found[0].title == sample_entity.title
    assert found[0].external_id == sample_entity.external_id


@pytest.mark.asyncio
async def test_find_by_ids_for_hydration_can_include_cross_project_entities(
    entity_repository: EntityRepository, sample_entity: Entity, session_maker
):
    """Context hydration can opt into IDs reached through explicit graph edges."""
    async with db.scoped_session(session_maker) as session:
        other_project = Project(name="other-project", path="/other")
        session.add(other_project)
        await session.flush()

        other_entity = Entity(
            project_id=other_project.id,
            title="Other Project Entity",
            note_type="test",
            permalink="other-project/entity",
            file_path="other-project/entity.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(other_entity)
        await session.flush()
        other_entity_id = other_entity.id

    async with db.scoped_session(session_maker) as session:
        project_scoped = await entity_repository.find_by_ids_for_hydration(
            session, [sample_entity.id, other_entity_id]
        )
        cross_project = await entity_repository.find_by_ids_for_hydration(
            session, [sample_entity.id, other_entity_id], include_cross_project=True
        )

    assert {entity.id for entity in project_scoped} == {sample_entity.id}
    assert {entity.id for entity in cross_project} == {sample_entity.id, other_entity_id}


@pytest.mark.asyncio
async def test_find_by_ids_for_hydration_loads_metadata_only_when_asked(
    entity_repository: EntityRepository, sample_entity: Entity, session_maker
):
    """The default column set stays minimal; summaries opt into the frontmatter JSON."""
    async with db.scoped_session(session_maker) as session:
        (default_lookup,) = await entity_repository.find_by_ids_for_hydration(
            session, [sample_entity.id]
        )
        assert "entity_metadata" in inspect(default_lookup).unloaded

    async with db.scoped_session(session_maker) as session:
        (with_metadata,) = await entity_repository.find_by_ids_for_hydration(
            session, [sample_entity.id], include_metadata=True
        )
        assert "entity_metadata" not in inspect(with_metadata).unloaded
        # The sample note pin nothing, so opting in reports the absence honestly.
        assert with_metadata.entity_metadata is None


@pytest.mark.asyncio
async def test_get_permalink_to_file_path_map(entity_repository: EntityRepository, session_maker):
    """Test getting permalink -> file_path mapping for bulk operations."""
    async with db.scoped_session(session_maker) as session:
        entity1 = Entity(
            project_id=entity_repository.project_id,
            title="Entity 1",
            note_type="test",
            permalink="test/entity1",
            file_path="test/entity1.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        entity2 = Entity(
            project_id=entity_repository.project_id,
            title="Entity 2",
            note_type="test",
            permalink="test/entity2",
            file_path="test/entity2.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add_all([entity1, entity2])

    async with db.scoped_session(session_maker) as session:
        mapping = await entity_repository.get_permalink_to_file_path_map(session)

    assert len(mapping) == 2
    assert mapping["test/entity1"] == "test/entity1.md"
    assert mapping["test/entity2"] == "test/entity2.md"


@pytest.mark.asyncio
async def test_get_file_path_to_permalink_map(entity_repository: EntityRepository, session_maker):
    """Test getting file_path -> permalink mapping for bulk operations."""
    async with db.scoped_session(session_maker) as session:
        entity1 = Entity(
            project_id=entity_repository.project_id,
            title="Entity 1",
            note_type="test",
            permalink="test/entity1",
            file_path="test/entity1.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        entity2 = Entity(
            project_id=entity_repository.project_id,
            title="Entity 2",
            note_type="test",
            permalink="test/entity2",
            file_path="test/entity2.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add_all([entity1, entity2])

    async with db.scoped_session(session_maker) as session:
        mapping = await entity_repository.get_file_path_to_permalink_map(session)

    assert len(mapping) == 2
    assert mapping["test/entity1.md"] == "test/entity1"
    assert mapping["test/entity2.md"] == "test/entity2"


@pytest.mark.asyncio
async def test_find_without_relations_returns_isolated_entities(
    entity_repository: EntityRepository, session_maker, test_project: Project
):
    """Entities with no incoming or outgoing relations are returned as orphans."""
    async with db.scoped_session(session_maker) as session:
        orphan = Entity(
            project_id=test_project.id,
            title="Orphan",
            note_type="test",
            permalink="orphan/orphan",
            file_path="orphan/orphan.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        source = Entity(
            project_id=test_project.id,
            title="Source",
            note_type="test",
            permalink="source/source",
            file_path="source/source.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        target = Entity(
            project_id=test_project.id,
            title="Target",
            note_type="test",
            permalink="target/target",
            file_path="target/target.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add_all([orphan, source, target])
        await session.flush()

        relation = Relation(
            project_id=test_project.id,
            from_id=source.id,
            to_id=target.id,
            to_name=target.title,
            relation_type="links_to",
        )
        session.add(relation)

    async with db.scoped_session(session_maker) as session:
        result = await entity_repository.find_without_relations(session)
        titles = {entity.title for entity in result}

    assert "Orphan" in titles
    assert "Source" not in titles
    assert "Target" not in titles


@pytest.mark.asyncio
async def test_find_without_relations_excludes_unresolved_outgoing_links(
    entity_repository: EntityRepository, session_maker, test_project: Project
):
    """Entities with unresolved outgoing relations are still connected source nodes."""
    async with db.scoped_session(session_maker) as session:
        source = Entity(
            project_id=test_project.id,
            title="Source",
            note_type="test",
            permalink="source/source",
            file_path="source/source.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        orphan = Entity(
            project_id=test_project.id,
            title="Orphan",
            note_type="test",
            permalink="orphan/orphan",
            file_path="orphan/orphan.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add_all([source, orphan])
        await session.flush()

        unresolved_relation = Relation(
            project_id=test_project.id,
            from_id=source.id,
            to_id=None,
            to_name="Missing Target",
            relation_type="links_to",
        )
        session.add(unresolved_relation)

    async with db.scoped_session(session_maker) as session:
        result = await entity_repository.find_without_relations(session)
        titles = {entity.title for entity in result}

    assert "Orphan" in titles
    assert "Source" not in titles


@pytest.mark.asyncio
async def test_find_without_relations_respects_project_scope(
    entity_repository: EntityRepository, session_maker, test_project: Project
):
    """Orphan detection only returns isolated entities for the active project."""
    async with db.scoped_session(session_maker) as session:
        active_orphan = Entity(
            project_id=test_project.id,
            title="Active Project Orphan",
            note_type="test",
            permalink="active/orphan",
            file_path="active/orphan.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        other_project = Project(name="other-project", path="/tmp/other")
        session.add_all([active_orphan, other_project])
        await session.flush()

        other_orphan = Entity(
            project_id=other_project.id,
            title="Other Project Orphan",
            note_type="test",
            permalink="other/orphan",
            file_path="other/orphan.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(other_orphan)

    async with db.scoped_session(session_maker) as session:
        result = await entity_repository.find_without_relations(session)
        titles = {entity.title for entity in result}

    assert "Active Project Orphan" in titles
    assert "Other Project Orphan" not in titles


@pytest.mark.asyncio
async def test_find_without_relations_empty_project(
    entity_repository: EntityRepository, session_maker
):
    """An empty project returns no orphans."""
    async with db.scoped_session(session_maker) as session:
        result = await entity_repository.find_without_relations(session)
    assert result == []


@pytest.mark.asyncio
async def test_get_by_file_paths_masks_markdown_path_without_markdown_type(
    entity_repository: EntityRepository, session_maker, test_project: Project
):
    """A markdown path with a non-markdown type reports an unknown checksum (issue #1538)."""
    now = datetime.now(timezone.utc)
    async with db.scoped_session(session_maker) as session:
        corrupt = Entity(
            project_id=test_project.id,
            title="#note.md#",
            note_type="file",
            permalink=None,
            file_path="notes/note.md",
            content_type="text/plain",
            checksum="corrupt-checksum",
            created_at=now,
            updated_at=now,
        )
        healthy = Entity(
            project_id=test_project.id,
            title="Healthy",
            note_type="note",
            permalink="notes/healthy",
            file_path="notes/healthy.md",
            content_type="text/markdown",
            checksum="healthy-checksum",
            created_at=now,
            updated_at=now,
        )
        session.add_all([corrupt, healthy])

    async with db.scoped_session(session_maker) as session:
        rows = await entity_repository.get_by_file_paths(
            session, ["notes/note.md", "notes/healthy.md"]
        )
        checksum_by_path = {row[0]: row[1] for row in rows}

    assert checksum_by_path["notes/note.md"] is None
    assert checksum_by_path["notes/healthy.md"] == "healthy-checksum"


@pytest.mark.parametrize(
    ("file_path", "is_markdown"),
    [
        ("note.md", True),
        ("notes/note.MARKDOWN", True),
        ("notes/.hidden.md", True),
        (".md", False),
        ("..md", bool(PurePosixPath("..md").suffix)),
        ("...md", bool(PurePosixPath("...md").suffix)),
        ("assets/..markdown", bool(PurePosixPath("assets/..markdown").suffix)),
        (".markdown", False),
        ("notes/.MD", False),
        ("notes/.markdown", False),
        ("notes/note.md.bak", False),
        ("notes/#note.md#", False),
    ],
)
async def test_get_by_file_paths_matches_note_path_semantics(
    entity_repository: EntityRepository,
    session_maker,
    test_project: Project,
    file_path: str,
    is_markdown: bool,
) -> None:
    """Only genuine note paths with a wrong indexed type need checksum repair."""
    now = datetime.now(timezone.utc)
    async with db.scoped_session(session_maker) as session:
        session.add(
            Entity(
                project_id=test_project.id,
                title=file_path,
                note_type="file",
                permalink=None,
                file_path=file_path,
                content_type="text/plain",
                checksum="current-checksum",
                created_at=now,
                updated_at=now,
            )
        )

    async with db.scoped_session(session_maker) as session:
        rows = await entity_repository.get_by_file_paths(session, [file_path])

    assert [(row[0], row[1]) for row in rows] == [
        (file_path, None if is_markdown else "current-checksum")
    ]


@pytest.mark.parametrize("include_resources", [False, True])
async def test_get_by_file_paths_keeps_batch_under_sqlite_bind_limit(
    entity_repository: EntityRepository, session_maker, include_resources: bool
) -> None:
    """A full detector batch must not bind every Markdown path twice."""
    parameter_counts: list[int] = []

    def record_parameter_count(
        connection: Connection,
        cursor: object,
        statement: str,
        parameters: Sequence[object] | Mapping[str, object],
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        parameter_counts.append(len(parameters))

    async with db.scoped_session(session_maker) as session:
        engine = session.get_bind()
        event.listen(engine, "before_cursor_execute", record_parameter_count)
        try:
            await entity_repository.get_by_file_paths(
                session,
                [
                    f"notes/note-{index}.txt"
                    if include_resources and index % 2
                    else f"notes/note-{index}.md"
                    for index in range(900)
                ],
            )
        finally:
            event.remove(engine, "before_cursor_execute", record_parameter_count)

    assert len(parameter_counts) == 1
    assert parameter_counts[0] <= 999


@pytest.mark.parametrize(
    ("provider_type", "expected_checksum"),
    [(None, None), ("text/markdown", None), ("text/plain", "current-checksum")],
)
async def test_get_by_file_paths_repairs_only_provider_classified_notes(
    entity_repository: EntityRepository,
    session_maker,
    test_project: Project,
    provider_type: str | None,
    expected_checksum: str | None,
) -> None:
    """Expected MIME comes from the provider, not the potentially corrupt indexed row."""
    now = datetime.now(timezone.utc)
    async with db.scoped_session(session_maker) as session:
        session.add(
            Entity(
                project_id=test_project.id,
                title="report.md",
                note_type="file",
                permalink=None,
                file_path="report.md",
                content_type="text/plain",
                checksum="current-checksum",
                created_at=now,
                updated_at=now,
            )
        )
    async with db.scoped_session(session_maker) as session:
        rows = await entity_repository.get_by_file_paths(
            session, ["report.md"], content_types={"report.md": provider_type}
        )
    assert [(row[0], row[1]) for row in rows] == [("report.md", expected_checksum)]


@pytest.mark.asyncio
async def test_directory_has_entities_matches_the_folder_exactly(
    entity_repository: EntityRepository, test_project: Project, session_maker
):
    """Accepted notes count as folder evidence before their files exist (#1775). The
    prefix compares exactly: no sibling folder and no LIKE wildcard satisfies it."""
    async with db.scoped_session(session_maker) as session:
        for file_path in ("logs/2026/today.md", "logs-archive/old.md", "a_b/note.md"):
            session.add(
                Entity(
                    project_id=test_project.id,
                    title=file_path,
                    note_type="note",
                    permalink=file_path.removesuffix(".md"),
                    file_path=file_path,
                    content_type="text/markdown",
                    created_at=datetime.now(timezone.utc),
                    updated_at=datetime.now(timezone.utc),
                )
            )

    async with db.scoped_session(session_maker) as session:
        assert await entity_repository.directory_has_entities(session, "logs") is True
        assert await entity_repository.directory_has_entities(session, "logs/2026") is True
        assert await entity_repository.directory_has_entities(session, "logs/2025") is False
        assert await entity_repository.directory_has_entities(session, "log") is False
        assert await entity_repository.directory_has_entities(session, "a_b") is True
        assert await entity_repository.directory_has_entities(session, "axb") is False
