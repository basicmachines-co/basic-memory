"""Tests for the ObservationRepository."""

from datetime import datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.exc import IntegrityError

from basic_memory import db
from basic_memory.utils import ensure_timezone_aware
from basic_memory.models import Entity, NoteContent, Observation, Project
from basic_memory.repository.observation_repository import (
    AcceptedObservationWrite,
    ObservationRepository,
)


@pytest_asyncio.fixture(scope="function")
async def repo(observation_repository):
    """Create an ObservationRepository instance"""
    return observation_repository


@pytest_asyncio.fixture(scope="function")
async def sample_observation(repo, sample_entity: Entity, session_maker):
    """Create a sample observation for testing"""
    observation_data = {
        "project_id": sample_entity.project_id,
        "entity_id": sample_entity.id,
        "content": "Test observation",
        "context": "test-context",
    }
    async with db.scoped_session(session_maker) as session:
        return await repo.create(session, observation_data)


async def _add_note_content_generation(
    session_maker: async_sessionmaker[AsyncSession],
    entity: Entity,
    *,
    generation: int,
) -> None:
    async with db.scoped_session(session_maker) as session:
        session.add(
            NoteContent(
                entity_id=entity.id,
                project_id=entity.project_id,
                external_id=f"content-{entity.external_id}",
                file_path=entity.file_path,
                markdown_content="# Current\n",
                db_version=generation,
                db_checksum=f"checksum-{generation}",
                file_write_status="synced",
            )
        )


@pytest.mark.asyncio
async def test_create_observation(
    observation_repository: ObservationRepository, sample_entity: Entity, session_maker
):
    """Test creating a new observation"""
    observation_data = {
        "project_id": sample_entity.project_id,
        "entity_id": sample_entity.id,
        "content": "Test content",
        "context": "test-context",
    }
    async with db.scoped_session(session_maker) as session:
        observation = await observation_repository.create(session, observation_data)

    assert observation.entity_id == sample_entity.id
    assert observation.content == "Test content"
    assert observation.id is not None  # Should be auto-generated


@pytest.mark.asyncio
async def test_create_observation_entity_does_not_exist(
    observation_repository: ObservationRepository, sample_entity: Entity, session_maker
):
    """Test creating a new observation"""
    observation_data = {
        "project_id": sample_entity.project_id,
        "entity_id": 99999,  # Non-existent entity ID (integer for Postgres compatibility)
        "content": "Test content",
        "context": "test-context",
    }
    with pytest.raises(IntegrityError):
        async with db.scoped_session(session_maker) as session:
            await observation_repository.create(session, observation_data)


@pytest.mark.asyncio
async def test_find_by_entity(
    observation_repository: ObservationRepository,
    sample_observation: Observation,
    sample_entity: Entity,
    session_maker,
):
    """Test finding observations by entity"""
    async with db.scoped_session(session_maker) as session:
        observations = await observation_repository.find_by_entity(session, sample_entity.id)
    assert len(observations) == 1
    assert observations[0].id == sample_observation.id
    assert observations[0].content == sample_observation.content


@pytest.mark.asyncio
async def test_find_by_context(
    observation_repository: ObservationRepository, sample_observation: Observation, session_maker
):
    """Test finding observations by context"""
    async with db.scoped_session(session_maker) as session:
        observations = await observation_repository.find_by_context(session, "test-context")
    assert len(observations) == 1
    assert observations[0].id == sample_observation.id
    assert observations[0].content == sample_observation.content


@pytest.mark.asyncio
async def test_delete_observations(
    session_maker: async_sessionmaker[AsyncSession], repo, test_project: Project
):
    """Test deleting observations by entity_id."""
    # Create test entity
    async with db.scoped_session(session_maker) as session:
        entity = Entity(
            project_id=test_project.id,
            title="test_entity",
            note_type="test",
            permalink="test/test-entity",
            file_path="test/test_entity.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(entity)
        await session.flush()

        # Create test observations
        obs1 = Observation(
            project_id=test_project.id,
            entity_id=entity.id,
            content="Test observation 1",
        )
        obs2 = Observation(
            project_id=test_project.id,
            entity_id=entity.id,
            content="Test observation 2",
        )
        session.add_all([obs1, obs2])

    # Test deletion by entity_id
    async with db.scoped_session(session_maker) as session:
        deleted = await repo.delete_by_fields(session, entity_id=entity.id)
        assert deleted is True

        # Verify observations were deleted
        remaining = await repo.find_by_entity(session, entity.id)
        assert len(remaining) == 0


@pytest.mark.asyncio
async def test_delete_observation_by_id(
    session_maker: async_sessionmaker[AsyncSession], repo, test_project: Project
):
    """Test deleting a single observation by its ID."""
    # Create test entity
    async with db.scoped_session(session_maker) as session:
        entity = Entity(
            project_id=test_project.id,
            title="test_entity",
            note_type="test",
            permalink="test/test-entity",
            file_path="test/test_entity.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(entity)
        await session.flush()

        # Create test observation
        obs = Observation(
            project_id=test_project.id,
            entity_id=entity.id,
            content="Test observation",
        )
        session.add(obs)

    # Test deletion by ID
    async with db.scoped_session(session_maker) as session:
        deleted = await repo.delete(session, obs.id)
        assert deleted is True

        # Verify observation was deleted
        remaining = await repo.find_by_id(session, obs.id)
        assert remaining is None


@pytest.mark.asyncio
async def test_delete_observation_by_content(
    session_maker: async_sessionmaker[AsyncSession], repo, test_project: Project
):
    """Test deleting observations by content."""
    # Create test entity
    async with db.scoped_session(session_maker) as session:
        entity = Entity(
            project_id=test_project.id,
            title="test_entity",
            note_type="test",
            permalink="test/test-entity",
            file_path="test/test_entity.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(entity)
        await session.flush()

        # Create test observations
        obs1 = Observation(
            project_id=test_project.id,
            entity_id=entity.id,
            content="Delete this observation",
        )
        obs2 = Observation(
            project_id=test_project.id,
            entity_id=entity.id,
            content="Keep this observation",
        )
        session.add_all([obs1, obs2])

    # Test deletion by content
    async with db.scoped_session(session_maker) as session:
        deleted = await repo.delete_by_fields(session, content="Delete this observation")
        assert deleted is True

        # Verify only matching observation was deleted
        remaining = await repo.find_by_entity(session, entity.id)
        assert len(remaining) == 1
        assert remaining[0].content == "Keep this observation"


@pytest.mark.asyncio
async def test_find_by_category(
    session_maker: async_sessionmaker[AsyncSession], repo, test_project: Project
):
    """Test finding observations by their category."""
    # Create test entity
    async with db.scoped_session(session_maker) as session:
        entity = Entity(
            project_id=test_project.id,
            title="test_entity",
            note_type="test",
            permalink="test/test-entity",
            file_path="test/test_entity.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(entity)
        await session.flush()

        # Create test observations with different categories
        observations = [
            Observation(
                project_id=test_project.id,
                entity_id=entity.id,
                content="Tech observation",
                category="tech",
            ),
            Observation(
                project_id=test_project.id,
                entity_id=entity.id,
                content="Design observation",
                category="design",
            ),
            Observation(
                project_id=test_project.id,
                entity_id=entity.id,
                content="Another tech observation",
                category="tech",
            ),
        ]
        session.add_all(observations)
        await session.commit()

    # Find tech observations
    async with db.scoped_session(session_maker) as session:
        tech_obs = await repo.find_by_category(session, "tech")
        assert len(tech_obs) == 2
        assert all(obs.category == "tech" for obs in tech_obs)
        assert set(obs.content for obs in tech_obs) == {
            "Tech observation",
            "Another tech observation",
        }

        # Find design observations
        design_obs = await repo.find_by_category(session, "design")
        assert len(design_obs) == 1
        assert design_obs[0].category == "design"
        assert design_obs[0].content == "Design observation"

        # Search for non-existent category
        missing_obs = await repo.find_by_category(session, "missing")
        assert len(missing_obs) == 0


@pytest.mark.asyncio
async def test_observation_categories(
    session_maker: async_sessionmaker[AsyncSession], repo, test_project: Project
):
    """Test retrieving distinct observation categories."""
    # Create test entity
    async with db.scoped_session(session_maker) as session:
        entity = Entity(
            project_id=test_project.id,
            title="test_entity",
            note_type="test",
            permalink="test/test-entity",
            file_path="test/test_entity.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(entity)
        await session.flush()

        # Create observations with various categories
        observations = [
            Observation(
                project_id=test_project.id,
                entity_id=entity.id,
                content="First tech note",
                category="tech",
            ),
            Observation(
                project_id=test_project.id,
                entity_id=entity.id,
                content="Second tech note",
                category="tech",  # Duplicate category
            ),
            Observation(
                project_id=test_project.id,
                entity_id=entity.id,
                content="Design note",
                category="design",
            ),
            Observation(
                project_id=test_project.id,
                entity_id=entity.id,
                content="Feature note",
                category="feature",
            ),
        ]
        session.add_all(observations)
        await session.commit()

    # Get distinct categories
    async with db.scoped_session(session_maker) as session:
        categories = await repo.observation_categories(session)

    # Should have unique categories in a deterministic order
    assert set(categories) == {"tech", "design", "feature"}


@pytest.mark.asyncio
async def test_find_by_category_with_empty_db(repo, session_maker):
    """Test category operations with an empty database."""
    # Find by category should return empty list
    async with db.scoped_session(session_maker) as session:
        obs = await repo.find_by_category(session, "tech")
        assert len(obs) == 0

        # Get categories should return empty list
        categories = await repo.observation_categories(session)
        assert len(categories) == 0


@pytest.mark.asyncio
async def test_find_by_category_case_sensitivity(
    session_maker: async_sessionmaker[AsyncSession], repo, test_project: Project
):
    """Test how category search handles case sensitivity."""
    async with db.scoped_session(session_maker) as session:
        entity = Entity(
            project_id=test_project.id,
            title="test_entity",
            note_type="test",
            permalink="test/test-entity",
            file_path="test/test_entity.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(entity)
        await session.flush()

        # Create a test observation
        obs = Observation(
            project_id=test_project.id,
            entity_id=entity.id,
            content="Tech note",
            category="tech",  # lowercase in database
        )
        session.add(obs)
        await session.commit()

    # Search should work regardless of case
    # Note: If we want case-insensitive search, we'll need to update the query
    # For now, this test documents the current behavior
    async with db.scoped_session(session_maker) as session:
        exact_match = await repo.find_by_category(session, "tech")
        assert len(exact_match) == 1

        upper_case = await repo.find_by_category(session, "TECH")
        assert len(upper_case) == 0  # Currently case-sensitive


@pytest.mark.asyncio
async def test_observation_permalink_truncates_long_content(
    session_maker: async_sessionmaker[AsyncSession], repo, test_project: Project
):
    """Test that observation permalinks truncate long content.

    This test validates the fix for issue #446 where:
    - Long observation content (like transcript dialogue) created permalinks
      exceeding PostgreSQL's btree index limit of 2704 bytes.
    - Content is now truncated to 200 chars in the permalink property.
    """
    async with db.scoped_session(session_maker) as session:
        entity = Entity(
            project_id=test_project.id,
            title="test_entity",
            note_type="test",
            permalink="test/test-entity",
            file_path="test/test_entity.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(entity)
        await session.flush()

        # Create observation with very long content (5000+ chars to simulate transcript)
        long_content = "A" * 5000  # Well over the 200 char limit
        obs = Observation(
            project_id=test_project.id,
            entity_id=entity.id,
            content=long_content,
            category="transcript",
        )
        session.add(obs)
        await session.flush()

        # Access the permalink property
        permalink = obs.permalink

        # The full content would create a permalink like:
        # test/test-entity/observations/transcript/AAAA...5000 chars
        # With truncation, it should be much shorter

        # Content portion should be truncated to 200 chars
        # Permalink format: entity_permalink/observations/category/content
        assert len(permalink) < 300  # Should be well under 300 chars total
        assert len(long_content[:200]) == 200  # Verify truncation length

        # Verify the permalink contains expected parts
        assert "test/test-entity" in permalink or "test-entity" in permalink
        assert "observations" in permalink
        assert "transcript" in permalink

        # Full 5000-char content should NOT be in permalink
        assert long_content not in permalink


@pytest.mark.asyncio
async def test_observation_permalink_short_content_unchanged(
    session_maker: async_sessionmaker[AsyncSession], repo, test_project: Project
):
    """Test that short observation content is not unnecessarily truncated."""
    async with db.scoped_session(session_maker) as session:
        entity = Entity(
            project_id=test_project.id,
            title="test_entity",
            note_type="test",
            permalink="test/test-entity",
            file_path="test/test_entity.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(entity)
        await session.flush()

        # Create observation with short content
        short_content = "Short observation content"
        obs = Observation(
            project_id=test_project.id,
            entity_id=entity.id,
            content=short_content,
            category="note",
        )
        session.add(obs)
        await session.flush()

        permalink = obs.permalink

        # Short content should be fully included (after permalink normalization)
        # The generate_permalink function normalizes the content
        assert "short-observation-content" in permalink.lower()


@pytest.mark.asyncio
async def test_observation_permalink_disambiguates_truncated_content(
    session_maker: async_sessionmaker[AsyncSession], repo, test_project: Project
):
    """Regression test for issue #909: shared 200-char prefixes must not collide.

    Truncating content to 200 chars (PostgreSQL btree limit) made two distinct
    observations with the same category and an identical 200-char prefix produce
    the same synthetic permalink, silently dropping the second from the search
    index. A digest of the full content now disambiguates them.
    """
    async with db.scoped_session(session_maker) as session:
        entity = Entity(
            project_id=test_project.id,
            title="test_entity",
            note_type="test",
            permalink="test/test-entity",
            file_path="test/test_entity.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(entity)
        await session.flush()

        shared_prefix = "x" * 210  # identical beyond the 200-char truncation point
        obs_alpha = Observation(
            project_id=test_project.id,
            entity_id=entity.id,
            content=f"{shared_prefix} ALPHA_UNIQUE_MARKER",
            category="note",
        )
        obs_beta = Observation(
            project_id=test_project.id,
            entity_id=entity.id,
            content=f"{shared_prefix} BETA_UNIQUE_MARKER",
            category="note",
        )
        session.add_all([obs_alpha, obs_beta])
        await session.flush()

        # Distinct content must yield distinct permalinks despite the shared prefix
        assert obs_alpha.permalink != obs_beta.permalink

        # The digest suffix must keep permalinks under the PostgreSQL btree budget
        assert len(obs_alpha.permalink) < 300
        assert len(obs_beta.permalink) < 300

        # Truly identical long content must still produce the same permalink so
        # exact duplicates continue to dedupe in the search index
        obs_beta_dup = Observation(
            project_id=test_project.id,
            entity_id=entity.id,
            content=f"{shared_prefix} BETA_UNIQUE_MARKER",
            category="note",
        )
        session.add(obs_beta_dup)
        await session.flush()
        assert obs_beta_dup.permalink == obs_beta.permalink


@pytest.mark.asyncio
async def test_replace_observations_for_current_generation_inserts_full_set(
    observation_repository: ObservationRepository,
    sample_entity: Entity,
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    """The current generation replaces the complete parsed observation set."""
    writes = [
        AcceptedObservationWrite(
            content="Pour over gives clarity",
            category="method",
            context="brewing",
            tags=["coffee"],
        ),
        AcceptedObservationWrite(
            content="Water at 205F",
            category="technique",
            context=None,
            tags=None,
        ),
    ]
    await _add_note_content_generation(session_maker, sample_entity, generation=7)
    async with db.scoped_session(session_maker) as session:
        result = await observation_repository.replace_observations_for_generation(
            session,
            entity_id=sample_entity.id,
            generation=7,
            observations=writes,
        )

    assert result.generation_is_current
    async with db.scoped_session(session_maker) as session:
        observations = await observation_repository.find_by_entity(session, sample_entity.id)

    by_content = {observation.content: observation for observation in observations}
    assert set(by_content) == {"Pour over gives clarity", "Water at 205F"}
    assert by_content["Pour over gives clarity"].category == "method"
    assert by_content["Pour over gives clarity"].context == "brewing"
    assert by_content["Pour over gives clarity"].tags == ["coffee"]
    assert by_content["Water at 205F"].context is None


@pytest.mark.asyncio
async def test_replace_observations_for_generation_uses_default_for_missing_category(
    observation_repository: ObservationRepository,
    sample_entity: Entity,
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    """Category-less markdown keeps the existing ``note`` persistence default."""
    await _add_note_content_generation(session_maker, sample_entity, generation=3)
    async with db.scoped_session(session_maker) as session:
        result = await observation_repository.replace_observations_for_generation(
            session,
            entity_id=sample_entity.id,
            generation=3,
            observations=[
                AcceptedObservationWrite(
                    content="Remember this #todo",
                    category=None,
                    context=None,
                    tags=["todo"],
                )
            ],
        )

    assert result.generation_is_current
    async with db.scoped_session(session_maker) as session:
        observations = await observation_repository.find_by_entity(session, sample_entity.id)
    assert len(observations) == 1
    assert observations[0].category == "note"


@pytest.mark.asyncio
async def test_replace_observations_for_generation_preserves_duplicate_lines(
    observation_repository: ObservationRepository,
    sample_entity: Entity,
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    """Exact duplicate source lines remain distinct rows for Markdown fidelity."""
    await _add_note_content_generation(session_maker, sample_entity, generation=4)
    duplicate = AcceptedObservationWrite(
        content="same source line",
        category="note",
        context=None,
        tags=["exact"],
    )
    async with db.scoped_session(session_maker) as session:
        result = await observation_repository.replace_observations_for_generation(
            session,
            entity_id=sample_entity.id,
            generation=4,
            observations=[duplicate, duplicate],
        )

    assert result.generation_is_current
    async with db.scoped_session(session_maker) as session:
        observations = await observation_repository.find_by_entity(session, sample_entity.id)
    assert [observation.content for observation in observations] == [
        "same source line",
        "same source line",
    ]


@pytest.mark.asyncio
async def test_replace_observations_for_generation_clears_when_empty(
    observation_repository: ObservationRepository,
    sample_entity: Entity,
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    """An empty desired set is a legitimate current-generation wipe."""
    await _add_note_content_generation(session_maker, sample_entity, generation=5)
    async with db.scoped_session(session_maker) as session:
        session.add(
            Observation(
                project_id=sample_entity.project_id,
                entity_id=sample_entity.id,
                content="stale",
            )
        )

    async with db.scoped_session(session_maker) as session:
        result = await observation_repository.replace_observations_for_generation(
            session,
            entity_id=sample_entity.id,
            generation=5,
            observations=[],
        )

    assert result.generation_is_current
    async with db.scoped_session(session_maker) as session:
        observations = await observation_repository.find_by_entity(session, sample_entity.id)
    assert observations == []


@pytest.mark.asyncio
async def test_replace_observations_for_stale_generation_is_noop(
    observation_repository: ObservationRepository,
    sample_entity: Entity,
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    """A stale fence cannot delete the current rows or insert its desired set."""
    await _add_note_content_generation(session_maker, sample_entity, generation=8)
    async with db.scoped_session(session_maker) as session:
        existing = Observation(
            project_id=sample_entity.project_id,
            entity_id=sample_entity.id,
            content="current",
        )
        session.add(existing)
        await session.flush()
        existing_id = existing.id

    async with db.scoped_session(session_maker) as session:
        result = await observation_repository.replace_observations_for_generation(
            session,
            entity_id=sample_entity.id,
            generation=7,
            observations=[
                AcceptedObservationWrite(
                    content="stale",
                    category="note",
                    context=None,
                    tags=None,
                )
            ],
        )

    assert not result.generation_is_current
    async with db.scoped_session(session_maker) as session:
        observations = await observation_repository.find_by_entity(session, sample_entity.id)
    assert [(observation.id, observation.content) for observation in observations] == [
        (existing_id, "current")
    ]


@pytest.mark.asyncio
async def test_replace_observations_for_generation_is_project_scoped(
    observation_repository: ObservationRepository,
    sample_entity: Entity,
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    """A repository cannot claim another project's note_content fence."""
    del sample_entity
    async with db.scoped_session(session_maker) as session:
        other_project = Project(
            name="other-observation-project",
            permalink="other-observation-project",
            path="/other-observation-project",
        )
        session.add(other_project)
        await session.flush()
        other_entity = Entity(
            project_id=other_project.id,
            title="Other",
            note_type="note",
            permalink="other",
            file_path="other.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(other_entity)
        await session.flush()
        session.add_all(
            [
                NoteContent(
                    entity_id=other_entity.id,
                    project_id=other_project.id,
                    external_id=f"content-{other_entity.external_id}",
                    file_path=other_entity.file_path,
                    markdown_content="# Other\n",
                    db_version=2,
                    db_checksum="other-checksum",
                    file_write_status="synced",
                ),
                Observation(
                    project_id=other_project.id,
                    entity_id=other_entity.id,
                    content="other current",
                ),
            ]
        )
        other_project_id = other_project.id
        other_entity_id = other_entity.id

    async with db.scoped_session(session_maker) as session:
        result = await observation_repository.replace_observations_for_generation(
            session,
            entity_id=other_entity_id,
            generation=2,
            observations=[],
        )

    assert not result.generation_is_current
    other_repository = ObservationRepository(project_id=other_project_id)
    async with db.scoped_session(session_maker) as session:
        observations = await other_repository.find_by_entity(session, other_entity_id)
    assert [observation.content for observation in observations] == ["other current"]


@pytest.mark.asyncio
async def test_reconcile_observations_returns_surviving_ids_in_document_order(
    observation_repository: ObservationRepository,
    sample_entity: Entity,
    session_maker: async_sessionmaker[AsyncSession],
):
    await _add_note_content_generation(session_maker, sample_entity, generation=1)

    async def publish(*items: AcceptedObservationWrite) -> tuple[int, ...]:
        async with db.scoped_session(session_maker) as session:
            result = await observation_repository.replace_observations_for_generation(
                session, entity_id=sample_entity.id, generation=1, observations=items
            )
            return result.observation_ids

    a = AcceptedObservationWrite("Same", None, "first", ["tag"])
    b = AcceptedObservationWrite("Same", "note", "second", ["tag"])
    c = AcceptedObservationWrite("Other", "fact", None, None)
    first, second, duplicate, other = await publish(a, b, a, c)
    assert await publish(c, a, a, b) == (other, first, duplicate, second)
    assert await publish(b, c) == (second, other)
    async with db.scoped_session(session_maker) as session:
        rows = await observation_repository.find_by_entity(session, sample_entity.id)
        assert {row.id: row.duplicate_index for row in rows} == {second: 0, other: 0}


@pytest.mark.asyncio
@pytest.mark.parametrize(("tags", "context"), [([], None), (None, "")])
async def test_legacy_observation_acquires_hash_on_publication(
    observation_repository: ObservationRepository,
    sample_entity: Entity,
    session_maker: async_sessionmaker[AsyncSession],
    tags: list[str] | None,
    context: str | None,
) -> None:
    """An edit after upgrade must not make an unchanged fact look newly recorded."""
    await _add_note_content_generation(session_maker, sample_entity, generation=2)
    async with db.scoped_session(session_maker) as session:
        legacy = Observation(
            project_id=sample_entity.project_id,
            entity_id=sample_entity.id,
            content="Keep a backup",
            category="decision",
            tags=tags,
            context=context,
        )
        session.add(legacy)
        await session.flush()
        legacy_id = legacy.id

    fact = AcceptedObservationWrite("Keep a backup", "decision", None, None)
    async with db.scoped_session(session_maker) as session:
        result = await observation_repository.replace_observations_for_generation(
            session, entity_id=sample_entity.id, generation=2, observations=[fact]
        )
    assert result.observation_ids == (legacy_id,)
    async with db.scoped_session(session_maker) as session:
        [stored] = await observation_repository.find_by_entity(session, sample_entity.id)
        assert stored.id == legacy_id
        assert stored.created_at_inferred is True
        assert stored.created_at is not None
        assert ensure_timezone_aware(stored.created_at) == sample_entity.created_at
        assert stored.source_hash == fact.source_hash()
