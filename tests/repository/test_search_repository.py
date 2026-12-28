"""Tests for the SearchRepository."""

from datetime import datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import text

from basic_memory import db
from basic_memory.models import Entity
from basic_memory.models.project import Project
from basic_memory.repository.search_repository import SearchIndexRow
from basic_memory.repository import postgres_search_query, sqlite_search_query
from basic_memory.repository.postgres_search_repository import PostgresSearchRepository
from basic_memory.schemas.search import SearchItemType


def is_postgres_backend(search_repository):
    """Helper to check if search repository is Postgres-based."""
    return isinstance(search_repository, PostgresSearchRepository)


def fts_query(search_repository):
    """The term-preparation module for the repository's backend."""
    if is_postgres_backend(search_repository):
        return postgres_search_query
    return sqlite_search_query


@pytest_asyncio.fixture
async def search_entity(session_maker, test_project: Project):
    """Create a test entity for search testing."""
    async with db.scoped_session(session_maker) as session:
        entity = Entity(
            project_id=test_project.id,
            title="Search Test Entity",
            note_type="test",
            permalink="test/search-test-entity",
            file_path="test/search_test_entity.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(entity)
        await session.flush()
        return entity


@pytest_asyncio.fixture
async def second_project(project_repository, session_maker):
    """Create a second project for testing project isolation."""
    project_data = {
        "name": "Second Test Project",
        "description": "Another project for testing",
        "path": "/second/project/path",
        "is_active": True,
        "is_default": None,
    }
    async with db.scoped_session(session_maker) as session:
        return await project_repository.create(session, project_data)


@pytest_asyncio.fixture
async def second_project_repository(session_maker, second_project, search_repository):
    """Create a backend-appropriate repository for the second project.

    Uses the same type as search_repository to ensure backend consistency.
    """
    # Use the same repository class as the main search_repository
    return type(search_repository)(session_maker, project_id=second_project.id)


@pytest_asyncio.fixture
async def second_entity(session_maker, second_project: Project):
    """Create a test entity in the second project."""
    async with db.scoped_session(session_maker) as session:
        entity = Entity(
            project_id=second_project.id,
            title="Second Project Entity",
            note_type="test",
            permalink="test/second-project-entity",
            file_path="test/second_project_entity.md",
            content_type="text/markdown",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        )
        session.add(entity)
        await session.flush()
        return entity


@pytest.mark.asyncio
async def test_init_search_index(search_repository, app_config):
    """Test that search index can be initialized."""
    from basic_memory.config import DatabaseBackend

    await search_repository.init_search_index()

    # Verify search_index table exists (backend-specific query)
    async with db.scoped_session(search_repository.session_maker) as session:
        if app_config.database_backend == DatabaseBackend.POSTGRES:
            # For Postgres, query information_schema
            result = await session.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_name = 'search_index';"
                )
            )
        else:
            # For SQLite, query sqlite_master
            result = await session.execute(
                text("SELECT name FROM sqlite_master WHERE type='table' AND name='search_index';")
            )

        table_name = result.scalar()
        assert table_name == "search_index"


@pytest.mark.asyncio
async def test_init_search_index_degrades_when_extension_loading_unavailable(
    search_repository, monkeypatch
):
    """Regression for #711: when sqlite-vec cannot be loaded (e.g. python.org Python
    3.12 ships sqlite3 without enable_load_extension), init must NOT crash. It should
    log a warning, mark the repository as semantic-disabled, and let the rest of the
    process come up so Claude Desktop's MCP handshake completes."""
    if is_postgres_backend(search_repository):
        pytest.skip("python.org enable_load_extension issue is SQLite-specific")

    from basic_memory.repository.semantic_errors import SemanticDependenciesMissingError

    # Force the codepath even if semantic_search wasn't enabled by default.
    search_repository._semantic_enabled = True

    async def _raise_missing():
        raise SemanticDependenciesMissingError("simulated: enable_load_extension missing")

    monkeypatch.setattr(search_repository, "_ensure_vector_tables", _raise_missing)

    # Must not raise — startup needs to complete even when the semantic stack is dead.
    await search_repository.init_search_index()

    assert search_repository._semantic_enabled is False, (
        "Repository should mark itself semantic-disabled after a missing-deps error "
        "so downstream calls short-circuit cleanly instead of re-attempting load."
    )


@pytest.mark.asyncio
async def test_ensure_sqlite_vec_loaded_raises_typed_error_without_extension_support(
    search_repository, monkeypatch
):
    """Regression for #711: AttributeError from a sqlite3.Connection that lacks
    enable_load_extension must surface as SemanticDependenciesMissingError so the
    init-time handler can degrade. Otherwise the AttributeError bubbles through and
    crashes startup before Claude Desktop completes its handshake."""
    if is_postgres_backend(search_repository):
        pytest.skip("enable_load_extension is SQLite-specific")

    from basic_memory.repository.semantic_errors import SemanticDependenciesMissingError
    from sqlalchemy.exc import OperationalError as SAOperationalError

    # Stub session that always reports vec missing on probe, then yields a connection
    # whose driver_connection has no enable_load_extension attribute (mirroring the
    # python.org sqlite3 build).
    class _StubDriverConnection:
        # Deliberately omit enable_load_extension to mimic the python.org build.
        pass

    class _StubRawConnection:
        driver_connection = _StubDriverConnection()

    class _StubAsyncConnection:
        async def get_raw_connection(self):
            return _StubRawConnection()

    class _StubSession:
        async def execute(self, _stmt):
            # First (and any) probe call reports vec missing.
            raise SAOperationalError("SELECT vec_version()", {}, Exception("no vec"))

        async def connection(self):
            return _StubAsyncConnection()

    with pytest.raises(SemanticDependenciesMissingError) as exc_info:
        await search_repository._ensure_sqlite_vec_loaded(_StubSession())

    assert "enable_load_extension" in str(exc_info.value)


@pytest.mark.asyncio
async def test_init_search_index_preserves_data(search_repository, search_entity):
    """Regression test: calling init_search_index() twice should preserve indexed data.

    This test prevents regression of the bug fixed in PR #503 where
    init_search_index() was dropping existing data on every call due to
    an unconditional DROP TABLE statement.

    The bug caused search to work immediately after creating notes, but
    return empty results after MCP server restarts (~30 minutes in Claude Desktop).
    """
    # Create and index a search item
    search_row = SearchIndexRow(
        id=search_entity.id,
        type=SearchItemType.ENTITY.value,
        title=search_entity.title,
        content_stems="regression test content for server restart",
        content_snippet="This content should persist across init_search_index calls",
        permalink=search_entity.permalink,
        file_path=search_entity.file_path,
        entity_id=search_entity.id,
        metadata={"note_type": search_entity.note_type},
        created_at=search_entity.created_at,
        updated_at=search_entity.updated_at,
        project_id=search_repository.project_id,
    )
    await search_repository.index_item(search_row)

    # Verify it's searchable
    results = await search_repository.search(search_text="regression test")
    assert len(results) == 1
    assert results[0].title == search_entity.title

    # Re-initialize the search index (simulates MCP server restart)
    await search_repository.init_search_index()

    # Verify data is still there after re-initialization
    results_after = await search_repository.search(search_text="regression test")
    assert len(results_after) == 1, "Search index data was lost after init_search_index()"
    assert results_after[0].id == search_entity.id


@pytest.mark.asyncio
async def test_index_item(search_repository, search_entity):
    """Test indexing an item with project_id."""
    # Create search index row for the entity
    search_row = SearchIndexRow(
        id=search_entity.id,
        type=SearchItemType.ENTITY.value,
        title=search_entity.title,
        content_stems="search test entity content",
        content_snippet="This is a test entity for search",
        permalink=search_entity.permalink,
        file_path=search_entity.file_path,
        entity_id=search_entity.id,
        metadata={"note_type": search_entity.note_type},
        created_at=search_entity.created_at,
        updated_at=search_entity.updated_at,
        project_id=search_repository.project_id,
    )

    # Index the item
    await search_repository.index_item(search_row)

    # Search for the item
    results = await search_repository.search(search_text="search test")

    # Verify we found the item
    assert len(results) == 1
    assert results[0].title == search_entity.title
    assert results[0].project_id == search_repository.project_id


@pytest.mark.asyncio
async def test_sqlite_text_search_matches_full_content_snippet(search_repository, search_entity):
    """SQLite finds terms beyond the Postgres-sized content_stems prefix (#1065)."""
    if is_postgres_backend(search_repository):
        pytest.skip("The full content_snippet FTS column is SQLite-specific")

    marker = "latecontentmarker"
    search_row = SearchIndexRow(
        id=search_entity.id,
        type=SearchItemType.ENTITY.value,
        title=search_entity.title,
        content_stems="prefix content only",
        content_snippet=f"{'x' * 7000} {marker}",
        permalink=search_entity.permalink,
        file_path=search_entity.file_path,
        entity_id=search_entity.id,
        metadata={"note_type": search_entity.note_type},
        created_at=search_entity.created_at,
        updated_at=search_entity.updated_at,
        project_id=search_repository.project_id,
    )
    await search_repository.index_item(search_row)

    results = await search_repository.search(search_text=marker)

    assert [result.id for result in results] == [search_entity.id]


@pytest.mark.asyncio
async def test_sqlite_word_query_keeps_terms_in_one_search_column(search_repository, search_entity):
    """Adding the script channel must not broaden established word-query matches."""
    if is_postgres_backend(search_repository):
        pytest.skip("SQLite's per-column FTS matching is backend-specific")

    search_row = SearchIndexRow(
        id=search_entity.id,
        type=SearchItemType.ENTITY.value,
        title="alpha",
        content_stems="beta",
        content_snippet="beta",
        permalink=search_entity.permalink,
        file_path=search_entity.file_path,
        entity_id=search_entity.id,
        metadata={"note_type": search_entity.note_type},
        created_at=search_entity.created_at,
        updated_at=search_entity.updated_at,
        project_id=search_repository.project_id,
    )
    await search_repository.index_item(search_row)

    assert await search_repository.search(search_text="alpha beta") == []


@pytest.mark.asyncio
async def test_not_excludes_a_term_found_in_any_column(search_repository, search_entity):
    """NOT applies to the whole note, not to each searched column on its own."""
    search_row = SearchIndexRow(
        id=search_entity.id,
        type=SearchItemType.ENTITY.value,
        title="Coffee Brewing",
        content_stems="pour over gives clarity",
        content_snippet="pour over gives clarity",
        permalink=search_entity.permalink,
        file_path=search_entity.file_path,
        entity_id=search_entity.id,
        metadata={"note_type": search_entity.note_type},
        created_at=search_entity.created_at,
        updated_at=search_entity.updated_at,
        project_id=search_repository.project_id,
    )
    await search_repository.index_item(search_row)

    assert await search_repository.search(search_text="coffee NOT pour") == []
    kept = await search_repository.search(search_text="coffee NOT decaf")
    assert [row.permalink for row in kept] == [search_entity.permalink]


@pytest.mark.asyncio
async def test_index_item_upsert_on_duplicate_permalink(search_repository, search_entity):
    """Test that indexing the same permalink twice uses upsert instead of failing.

    This tests the fix for the race condition where parallel entity indexing
    could cause IntegrityError on the unique permalink constraint.
    """
    # First insert
    search_row1 = SearchIndexRow(
        id=search_entity.id,
        type=SearchItemType.ENTITY.value,
        title="Original Title",
        content_stems="original content",
        content_snippet="Original content snippet",
        permalink=search_entity.permalink,
        file_path=search_entity.file_path,
        entity_id=search_entity.id,
        metadata={"note_type": search_entity.note_type},
        created_at=search_entity.created_at,
        updated_at=search_entity.updated_at,
        project_id=search_repository.project_id,
    )
    await search_repository.index_item(search_row1)

    # Verify first insert worked
    results = await search_repository.search(search_text="original")
    assert len(results) == 1
    assert results[0].title == "Original Title"

    # Second insert with same permalink but different content (simulates race condition)
    # This should NOT raise IntegrityError - it should upsert (update) instead
    search_row2 = SearchIndexRow(
        id=search_entity.id,
        type=SearchItemType.ENTITY.value,
        title="Updated Title",
        content_stems="updated content",
        content_snippet="Updated content snippet",
        permalink=search_entity.permalink,  # Same permalink!
        file_path=search_entity.file_path,
        entity_id=search_entity.id,
        metadata={"note_type": search_entity.note_type},
        created_at=search_entity.created_at,
        updated_at=search_entity.updated_at,
        project_id=search_repository.project_id,
    )
    # This should succeed without raising IntegrityError
    await search_repository.index_item(search_row2)

    # Verify the row was updated, not duplicated
    results_after = await search_repository.search(search_text="updated")
    assert len(results_after) == 1
    assert results_after[0].title == "Updated Title"

    # Verify old content is gone (was replaced)
    results_old = await search_repository.search(search_text="original")
    assert len(results_old) == 0


@pytest.mark.asyncio
async def test_bulk_index_items_upsert_on_duplicate_permalink(search_repository, search_entity):
    """Test that bulk_index_items uses upsert for duplicate permalinks.

    This tests the fix for race conditions during bulk entity indexing.
    """
    # First bulk insert
    search_row1 = SearchIndexRow(
        id=search_entity.id,
        type=SearchItemType.ENTITY.value,
        title="Bulk Original Title",
        content_stems="bulk original content",
        content_snippet="Bulk original content snippet",
        permalink=search_entity.permalink,
        file_path=search_entity.file_path,
        entity_id=search_entity.id,
        metadata={"note_type": search_entity.note_type},
        created_at=search_entity.created_at,
        updated_at=search_entity.updated_at,
        project_id=search_repository.project_id,
    )
    await search_repository.bulk_index_items([search_row1])

    # Verify first insert worked
    results = await search_repository.search(search_text="bulk original")
    assert len(results) == 1
    assert results[0].title == "Bulk Original Title"

    # Second bulk insert with same permalink (simulates race condition)
    search_row2 = SearchIndexRow(
        id=search_entity.id,
        type=SearchItemType.ENTITY.value,
        title="Bulk Updated Title",
        content_stems="bulk updated content",
        content_snippet="Bulk updated content snippet",
        permalink=search_entity.permalink,  # Same permalink!
        file_path=search_entity.file_path,
        entity_id=search_entity.id,
        metadata={"note_type": search_entity.note_type},
        created_at=search_entity.created_at,
        updated_at=search_entity.updated_at,
        project_id=search_repository.project_id,
    )
    # This should succeed without raising IntegrityError
    await search_repository.bulk_index_items([search_row2])

    # Verify the row was updated
    results_after = await search_repository.search(search_text="bulk updated")
    assert len(results_after) == 1
    assert results_after[0].title == "Bulk Updated Title"


@pytest.mark.asyncio
async def test_project_isolation(
    search_repository, second_project_repository, search_entity, second_entity
):
    """Test that search is isolated by project."""
    # Index entities in both projects
    search_row1 = SearchIndexRow(
        id=search_entity.id,
        type=SearchItemType.ENTITY.value,
        title=search_entity.title,
        content_stems="unique first project content",
        content_snippet="This is a test entity in the first project",
        permalink=search_entity.permalink,
        file_path=search_entity.file_path,
        entity_id=search_entity.id,
        metadata={"note_type": search_entity.note_type},
        created_at=search_entity.created_at,
        updated_at=search_entity.updated_at,
        project_id=search_repository.project_id,
    )

    search_row2 = SearchIndexRow(
        id=second_entity.id,
        type=SearchItemType.ENTITY.value,
        title=second_entity.title,
        content_stems="unique second project content",
        content_snippet="This is a test entity in the second project",
        permalink=second_entity.permalink,
        file_path=second_entity.file_path,
        entity_id=second_entity.id,
        metadata={"note_type": second_entity.note_type},
        created_at=second_entity.created_at,
        updated_at=second_entity.updated_at,
        project_id=second_project_repository.project_id,
    )

    # Index items in their respective repositories
    await search_repository.index_item(search_row1)
    await second_project_repository.index_item(search_row2)

    # Search in first project
    results1 = await search_repository.search(search_text="unique first")
    assert len(results1) == 1
    assert results1[0].title == search_entity.title
    assert results1[0].project_id == search_repository.project_id

    # Search in second project
    results2 = await second_project_repository.search(search_text="unique second")
    assert len(results2) == 1
    assert results2[0].title == second_entity.title
    assert results2[0].project_id == second_project_repository.project_id

    # Make sure first project can't see second project's content
    results_cross1 = await search_repository.search(search_text="unique second")
    assert len(results_cross1) == 0

    # Make sure second project can't see first project's content
    results_cross2 = await second_project_repository.search(search_text="unique first")
    assert len(results_cross2) == 0


@pytest.mark.asyncio
async def test_delete_by_permalink(search_repository, search_entity):
    """Test deleting an item by permalink respects project isolation."""
    # Index the item
    search_row = SearchIndexRow(
        id=search_entity.id,
        type=SearchItemType.ENTITY.value,
        title=search_entity.title,
        content_stems="content to delete",
        content_snippet="This content should be deleted",
        permalink=search_entity.permalink,
        file_path=search_entity.file_path,
        entity_id=search_entity.id,
        metadata={"note_type": search_entity.note_type},
        created_at=search_entity.created_at,
        updated_at=search_entity.updated_at,
        project_id=search_repository.project_id,
    )

    await search_repository.index_item(search_row)

    # Verify it exists
    results = await search_repository.search(search_text="content to delete")
    assert len(results) == 1

    # Delete by permalink
    await search_repository.delete_by_permalink(search_entity.permalink, SearchItemType.ENTITY)

    # Verify it's gone
    results_after = await search_repository.search(search_text="content to delete")
    assert len(results_after) == 0


@pytest.mark.asyncio
async def test_delete_by_entity_id(search_repository, search_entity):
    """Test deleting an item by entity_id respects project isolation."""
    # Index the item
    search_row = SearchIndexRow(
        id=search_entity.id,
        type=SearchItemType.ENTITY.value,
        title=search_entity.title,
        content_stems="entity to delete",
        content_snippet="This entity should be deleted",
        permalink=search_entity.permalink,
        file_path=search_entity.file_path,
        entity_id=search_entity.id,
        metadata={"note_type": search_entity.note_type},
        created_at=search_entity.created_at,
        updated_at=search_entity.updated_at,
        project_id=search_repository.project_id,
    )

    await search_repository.index_item(search_row)

    # Verify it exists
    results = await search_repository.search(search_text="entity to delete")
    assert len(results) == 1

    # Delete by entity_id
    await search_repository.delete_by_entity_id(search_entity.id)

    # Verify it's gone
    results_after = await search_repository.search(search_text="entity to delete")
    assert len(results_after) == 0


@pytest.mark.asyncio
async def test_delete_by_entity_id_removes_legacy_ownerless_rows(search_repository, search_entity):
    """Deleting an entity also removes legacy rows with entity_id=None (id/from_id ownership)."""
    sibling_entity_id = search_entity.id + 1000
    note_metadata = {"note_type": search_entity.note_type}

    legacy_entity_row = SearchIndexRow(
        id=search_entity.id,
        type=SearchItemType.ENTITY.value,
        title="Legacy Ownerless Entity",
        content_stems="legacy ownerless entity token",
        content_snippet="legacy ownerless entity token",
        permalink="legacy/ownerless-entity",
        file_path="legacy/ownerless-entity.md",
        entity_id=None,
        created_at=search_entity.created_at,
        updated_at=search_entity.updated_at,
        project_id=search_repository.project_id,
        metadata=note_metadata,
    )
    legacy_relation_row = SearchIndexRow(
        id=search_entity.id + 500,
        type=SearchItemType.RELATION.value,
        title="Legacy Ownerless Relation",
        content_stems="legacy ownerless relation token",
        content_snippet="legacy ownerless relation token",
        permalink="legacy/ownerless-entity/relates_to/target",
        file_path="legacy/ownerless-entity.md",
        entity_id=None,
        from_id=search_entity.id,
        to_id=search_entity.id + 900,
        relation_type="relates_to",
        created_at=search_entity.created_at,
        updated_at=search_entity.updated_at,
        project_id=search_repository.project_id,
        metadata=note_metadata,
    )
    sibling_legacy_row = SearchIndexRow(
        id=sibling_entity_id,
        type=SearchItemType.ENTITY.value,
        title="Sibling Legacy Entity",
        content_stems="sibling legacy entity token",
        content_snippet="sibling legacy entity token",
        permalink="legacy/sibling-entity",
        file_path="legacy/sibling-entity.md",
        entity_id=None,
        created_at=search_entity.created_at,
        updated_at=search_entity.updated_at,
        project_id=search_repository.project_id,
        metadata=note_metadata,
    )
    colliding_observation_row = SearchIndexRow(
        id=search_entity.id,
        type=SearchItemType.OBSERVATION.value,
        title="Sibling Observation",
        content_stems="sibling collision observation token",
        content_snippet="sibling collision observation token",
        permalink="legacy/sibling-entity/observations/note/sibling-obs",
        file_path="legacy/sibling-entity.md",
        entity_id=sibling_entity_id,
        category="note",
        created_at=search_entity.created_at,
        updated_at=search_entity.updated_at,
        project_id=search_repository.project_id,
        metadata=note_metadata,
    )

    for row in (
        legacy_entity_row,
        legacy_relation_row,
        sibling_legacy_row,
        colliding_observation_row,
    ):
        await search_repository.index_item(row)

    await search_repository.delete_by_entity_id(search_entity.id)

    assert await search_repository.get_entity_search_rows(search_entity.id) == []
    assert await search_repository.search(search_text="legacy ownerless entity token") == []
    assert await search_repository.search(search_text="legacy ownerless relation token") == []
    assert len(await search_repository.search(search_text="sibling legacy entity token")) == 1
    assert (
        len(await search_repository.search(search_text="sibling collision observation token")) == 1
    )


@pytest.mark.asyncio
async def test_to_insert_includes_project_id(search_repository):
    """Test that the to_insert method includes project_id."""
    # Create a search index row with project_id
    row = SearchIndexRow(
        id=1234,
        type=SearchItemType.ENTITY.value,
        title="Test Title",
        content_stems="test content",
        content_snippet="test snippet",
        permalink="test/permalink",
        file_path="test/file.md",
        metadata={"test": "metadata"},
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        project_id=search_repository.project_id,
    )

    # Get insert data
    insert_data = row.to_insert()

    # Verify project_id is included
    assert "project_id" in insert_data
    assert insert_data["project_id"] == search_repository.project_id


def test_directory_property():
    """Test the directory property of SearchIndexRow."""
    # Test a file in a nested directory
    row1 = SearchIndexRow(
        id=1,
        type=SearchItemType.ENTITY.value,
        file_path="projects/notes/ideas.md",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        project_id=1,
    )
    assert row1.directory == "/projects/notes"

    # Test a file at the root level
    row2 = SearchIndexRow(
        id=2,
        type=SearchItemType.ENTITY.value,
        file_path="README.md",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        project_id=1,
    )
    assert row2.directory == "/"

    # Test a non-entity type with empty file_path
    row3 = SearchIndexRow(
        id=3,
        type=SearchItemType.OBSERVATION.value,
        file_path="",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        project_id=1,
    )
    assert row3.directory == ""


class TestSearchTermPreparation:
    """Test cases for search term preparation.

    Note: Tests with `[sqlite]` marker test SQLite FTS5-specific implementation details.
    Tests with `[asyncio-sqlite]` or `[asyncio-postgres]` test backend-agnostic functionality.
    """

    def test_simple_terms_get_prefix_wildcard(self, search_repository):
        """Simple alphanumeric terms should get prefix matching."""
        if is_postgres_backend(search_repository):
            # Postgres tsquery uses :* for prefix matching
            assert fts_query(search_repository).prepare_search_term("hello") == "hello:*"
            assert fts_query(search_repository).prepare_search_term("project") == "project:*"
            assert fts_query(search_repository).prepare_search_term("test123") == "test123:*"
        else:
            # SQLite FTS5 uses * for prefix matching
            assert fts_query(search_repository).prepare_search_term("hello") == "hello*"
            assert fts_query(search_repository).prepare_search_term("project") == "project*"
            assert fts_query(search_repository).prepare_search_term("test123") == "test123*"

    def test_terms_with_existing_wildcard_unchanged(self, search_repository):
        """Terms that already contain * should remain unchanged."""
        if is_postgres_backend(search_repository):
            # Postgres uses different syntax (:* instead of *)
            assert fts_query(search_repository).prepare_search_term("hello*") == "hello:*"
            assert fts_query(search_repository).prepare_search_term("test*world") == "test:*world"
        else:
            assert fts_query(search_repository).prepare_search_term("hello*") == "hello*"
            assert fts_query(search_repository).prepare_search_term("test*world") == "test*world"

    def test_multi_word_query_with_a_wildcard(self, search_repository):
        """A wildcard on one word of several must stay valid query syntax on both backends."""
        prepare = fts_query(search_repository).prepare_search_term
        if is_postgres_backend(search_repository):
            # Every word joins with "&"; a bare "foo cache:*" is rejected by to_tsquery.
            assert prepare("foo cache*") == "foo:* & cache:*"
            assert prepare("IT-644 cache*") == "IT-644:* & cache:*"
            assert prepare("IT-644 *cache") == "IT-644:* & cache:*"
        else:
            assert prepare("foo cache*") == "foo* AND cache*"
            assert prepare("IT-644 cache*") == '"IT-644"* AND cache*'

    def test_boolean_operators_preserved(self, search_repository):
        """Boolean operators should be preserved without modification."""
        if is_postgres_backend(search_repository):
            # Postgres converts AND/OR/NOT to &/|/!
            assert (
                fts_query(search_repository).prepare_search_term("hello AND world")
                == "hello & world"
            )
            assert fts_query(search_repository).prepare_search_term("cat OR dog") == "cat | dog"
            # NOT must be converted to "& !" for proper tsquery syntax
            assert (
                fts_query(search_repository).prepare_search_term("project NOT meeting")
                == "project & !meeting"
            )
            assert (
                fts_query(search_repository).prepare_search_term("(hello AND world) OR test")
                == "(hello & world) | test"
            )
        else:
            assert (
                fts_query(search_repository).prepare_search_term("hello AND world")
                == "hello AND world"
            )
            assert fts_query(search_repository).prepare_search_term("cat OR dog") == "cat OR dog"
            assert (
                fts_query(search_repository).prepare_search_term("project NOT meeting")
                == "project NOT meeting"
            )
            assert (
                fts_query(search_repository).prepare_search_term("(hello AND world) OR test")
                == "(hello AND world) OR test"
            )

    def test_hyphenated_terms_with_boolean_operators(self, search_repository):
        """Hyphenated terms with Boolean operators should be properly quoted."""
        if is_postgres_backend(search_repository):
            pytest.skip("This test is for SQLite FTS5-specific quoting behavior")

        # Test the specific case from the GitHub issue
        result = fts_query(search_repository).prepare_search_term("tier1-test AND unicode")
        assert result == '"tier1-test" AND unicode'

        # Test other hyphenated Boolean combinations
        assert (
            fts_query(search_repository).prepare_search_term("multi-word OR single")
            == '"multi-word" OR single'
        )
        assert (
            fts_query(search_repository).prepare_search_term("well-formed NOT badly-formed")
            == '"well-formed" NOT "badly-formed"'
        )
        assert (
            fts_query(search_repository).prepare_search_term("test-case AND (hello OR world)")
            == '"test-case" AND (hello OR world)'
        )

        # Test mixed special characters with Boolean operators
        assert (
            fts_query(search_repository).prepare_search_term("config.json AND test-file")
            == '"config.json" AND "test-file"'
        )
        assert (
            fts_query(search_repository).prepare_search_term("C++ OR python-script")
            == '"C++" OR "python-script"'
        )

    def test_programming_terms_should_work(self, search_repository):
        """Programming-related terms with special chars should be searchable."""
        if is_postgres_backend(search_repository):
            pytest.skip("This test is for SQLite FTS5-specific behavior")

        # These should be quoted to handle special characters safely
        assert fts_query(search_repository).prepare_search_term("C++") == '"C++"*'
        assert fts_query(search_repository).prepare_search_term("function()") == '"function()"*'
        assert (
            fts_query(search_repository).prepare_search_term("email@domain.com")
            == '"email@domain.com"*'
        )
        assert fts_query(search_repository).prepare_search_term("array[index]") == '"array[index]"*'
        assert fts_query(search_repository).prepare_search_term("config.json") == '"config.json"*'

    def test_malformed_fts5_syntax_quoted(self, search_repository):
        """Malformed FTS5 syntax should be quoted to prevent errors."""
        if is_postgres_backend(search_repository):
            pytest.skip("This test is for SQLite FTS5-specific behavior")

        # Multiple operators without proper syntax
        assert (
            fts_query(search_repository).prepare_search_term("+++invalid+++") == '"+++invalid+++"*'
        )
        assert fts_query(search_repository).prepare_search_term("!!!error!!!") == '"!!!error!!!"*'
        assert fts_query(search_repository).prepare_search_term("@#$%^&*()") == '"@#$%^&*()"*'

    def test_quoted_strings_handled_properly(self, search_repository):
        """Strings with quotes should have quotes escaped."""
        if is_postgres_backend(search_repository):
            pytest.skip("This test is for SQLite FTS5-specific behavior")

        # A caller-quoted word stays a phrase; the other words are AND-joined.
        assert (
            fts_query(search_repository).prepare_search_term('say "hello"') == 'say* AND "hello"*'
        )
        # An apostrophe needs quoting, but only for its own word.
        assert (
            fts_query(search_repository).prepare_search_term("it's working")
            == '"it\'s"* AND working*'
        )

    def test_file_paths_no_prefix_wildcard(self, search_repository):
        """File paths should not get prefix wildcards."""
        if is_postgres_backend(search_repository):
            pytest.skip("This test is for SQLite FTS5-specific behavior")

        assert (
            fts_query(search_repository).prepare_search_term("config.json", is_prefix=False)
            == '"config.json"'
        )
        assert (
            fts_query(search_repository).prepare_search_term("docs/readme.md", is_prefix=False)
            == '"docs/readme.md"'
        )

    def test_spaces_handled_correctly(self, search_repository):
        """Terms with spaces should use boolean AND for word order independence."""
        if is_postgres_backend(search_repository):
            pytest.skip("This test is for SQLite FTS5-specific behavior")

        assert (
            fts_query(search_repository).prepare_search_term("hello world") == "hello* AND world*"
        )
        assert (
            fts_query(search_repository).prepare_search_term("project planning")
            == "project* AND planning*"
        )

    def test_version_strings_with_dots_handled_correctly(self, search_repository):
        """Version strings with dots should be quoted to prevent FTS5 syntax errors."""
        if is_postgres_backend(search_repository):
            pytest.skip("This test is for SQLite FTS5-specific behavior")

        # This reproduces the bug where "Basic Memory v0.13.0b2" becomes "Basic* AND Memory* AND v0.13.0b2*"
        # which causes FTS5 syntax errors because v0.13.0b2* is not valid FTS5 syntax
        result = fts_query(search_repository).prepare_search_term("Basic Memory v0.13.0b2")
        # Only the dotted token is quoted; quoting the whole query as one phrase would
        # require the words to be adjacent in the text.
        assert result == 'Basic* AND Memory* AND "v0.13.0b2"*'

    def test_mixed_special_characters_in_multi_word_queries(self, search_repository):
        """Each word with special characters is quoted on its own; the rest stay bare."""
        if is_postgres_backend(search_repository):
            pytest.skip("This test is for SQLite FTS5-specific behavior")

        assert (
            fts_query(search_repository).prepare_search_term("config.json file")
            == '"config.json"* AND file*'
        )
        assert (
            fts_query(search_repository).prepare_search_term("user@email.com account")
            == '"user@email.com"* AND account*'
        )
        assert (
            fts_query(search_repository).prepare_search_term("node.js and react")
            == '"node.js"* AND and* AND react*'
        )

    def test_punctuated_identifiers_with_other_terms(self, search_repository):
        """Ticket ids, flags and colon tokens next to plain words must not collapse the
        query into one exact phrase, which returns nothing (#1657)."""
        if is_postgres_backend(search_repository):
            pytest.skip("This test is for SQLite FTS5-specific behavior")

        prepare = fts_query(search_repository).prepare_search_term
        assert prepare("IT-644 cacheability") == '"IT-644"* AND cacheability*'
        assert prepare("#344 #336 Dev bundle") == '"#344"* AND "#336"* AND Dev* AND bundle*'
        assert prepare("cim --diff acli") == 'cim* AND "--diff"* AND acli*'
        assert prepare("queue:run") == '"queue:run"*'
        # A caller-quoted multi-word phrase survives as one phrase.
        assert prepare('"Monday never bumps" updated_at') == '"Monday never bumps"* AND updated_at*'
        # A single caller-quoted term is not quoted a second time.
        assert prepare('"mirror-image"') == '"mirror-image"*'
        # A file path inside a multi-word query keeps its exact match.
        assert prepare("notes/plan.md draft") == '"notes/plan.md" AND draft*'
        # A word with no letters or digits has no tokens; as an empty phrase it would
        # make the whole AND match nothing.
        assert prepare("Note & Symbols") == "Note* AND Symbols*"
        # A caller's trailing wildcard is kept once, never doubled into "cache**".
        assert prepare("IT-644 cache*") == '"IT-644"* AND cache*'
        assert prepare("IT-6* cacheability") == '"IT-6"* AND cacheability*'
        # A leading wildcard is not FTS5 syntax, so the word is quoted as text.
        assert prepare("IT-644 *cache") == '"IT-644"* AND "*cache"*'

    @pytest.mark.asyncio
    async def test_punctuated_word_matches_when_the_words_are_not_adjacent(
        self, search_repository, search_entity
    ):
        """End to end: both words occur in the note, in different sentences (#1657)."""
        await search_repository.index_item(
            SearchIndexRow(
                id=search_entity.id,
                type=SearchItemType.ENTITY.value,
                title="CDN rollout",
                content_stems="cdn rollout",
                content_snippet=(
                    "Ticket IT-644 tracks the CDN rollout.\n\n"
                    "Later we measured cacheability of static assets."
                ),
                permalink=search_entity.permalink,
                file_path=search_entity.file_path,
                entity_id=search_entity.id,
                metadata={"note_type": search_entity.note_type},
                created_at=search_entity.created_at,
                updated_at=search_entity.updated_at,
                project_id=search_repository.project_id,
            )
        )

        for query in ("IT-644 cacheability", "IT-644 cache*", "IT-644 *cacheability"):
            results = await search_repository.search(search_text=query)
            assert search_entity.id in [result.id for result in results], query

    @pytest.mark.asyncio
    async def test_search_with_special_characters_returns_results(self, search_repository):
        """Integration test: search with special characters should work gracefully."""
        # This test ensures the search doesn't crash with FTS5 syntax errors

        # These should all return empty results gracefully, not crash
        results1 = await search_repository.search(search_text="C++")
        assert isinstance(results1, list)  # Should not crash

        results2 = await search_repository.search(search_text="function()")
        assert isinstance(results2, list)  # Should not crash

        results3 = await search_repository.search(search_text="+++malformed+++")
        assert isinstance(results3, list)  # Should not crash, return empty results

        results4 = await search_repository.search(search_text="email@domain.com")
        assert isinstance(results4, list)  # Should not crash

    @pytest.mark.asyncio
    async def test_boolean_search_still_works(self, search_repository):
        """Boolean search operations should continue to work."""
        # These should not crash and should respect boolean logic
        results1 = await search_repository.search(search_text="hello AND world")
        assert isinstance(results1, list)

        results2 = await search_repository.search(search_text="cat OR dog")
        assert isinstance(results2, list)

        results3 = await search_repository.search(search_text="project NOT meeting")
        assert isinstance(results3, list)

    @pytest.mark.asyncio
    async def test_permalink_match_exact_with_slash(self, search_repository):
        """Test exact permalink matching with slash (line 249 coverage)."""
        # This tests the exact match path: if "/" in permalink_text:
        results = await search_repository.search(permalink_match="test/path")
        assert isinstance(results, list)
        # Should use exact equality matching for paths with slashes

    @pytest.mark.asyncio
    async def test_permalink_match_simple_term(self, search_repository):
        """Test permalink matching with simple term (no slash)."""
        # This tests the simple term path that goes through _prepare_search_term
        results = await search_repository.search(permalink_match="simpleterm")
        assert isinstance(results, list)
        # Should use FTS5 MATCH for simple terms

    @pytest.mark.asyncio
    async def test_fts5_error_handling_database_error(self, search_repository):
        """Test that non-FTS5 database errors are properly re-raised."""
        # Force a real database error (not an FTS5 syntax error) by removing the search index.
        # The repository should re-raise the error rather than returning an empty list.
        async with db.scoped_session(search_repository.session_maker) as session:
            if is_postgres_backend(search_repository):
                await session.execute(text("DROP TABLE IF EXISTS search_index_fts_chunks"))
            await session.execute(text("DROP TABLE IF EXISTS search_index"))
            await session.commit()

        try:
            with pytest.raises(Exception):
                await search_repository.search(search_text="test")
        finally:
            # Restore index so later tests in this module keep working.
            await search_repository.init_search_index()

    @pytest.mark.asyncio
    async def test_version_string_search_integration(self, search_repository, search_entity):
        """Integration test: searching for version strings should work without FTS5 errors."""
        # Index an entity with version information
        search_row = SearchIndexRow(
            id=search_entity.id,
            type=SearchItemType.ENTITY.value,
            title="Basic Memory v0.13.0b2 Release",
            content_stems="basic memory version 0.13.0b2 beta release notes features",
            content_snippet="Basic Memory v0.13.0b2 is a beta release with new features",
            permalink=search_entity.permalink,
            file_path=search_entity.file_path,
            entity_id=search_entity.id,
            metadata={"note_type": search_entity.note_type},
            created_at=search_entity.created_at,
            updated_at=search_entity.updated_at,
            project_id=search_repository.project_id,
        )

        await search_repository.index_item(search_row)

        # This should not cause FTS5 syntax errors and should find the entity
        results = await search_repository.search(search_text="Basic Memory v0.13.0b2")
        assert len(results) == 1
        assert results[0].title == "Basic Memory v0.13.0b2 Release"

        # Test other version-like patterns
        results2 = await search_repository.search(search_text="v0.13.0b2")
        assert len(results2) == 1  # Should still find it due to content_stems

        # Test with other problematic patterns
        results3 = await search_repository.search(search_text="node.js version")
        assert isinstance(results3, list)  # Should not crash

    @pytest.mark.asyncio
    async def test_wildcard_only_search(self, search_repository, search_entity):
        """Test that wildcard-only search '*' doesn't cause FTS5 errors (line 243 coverage)."""
        # Index an entity for testing
        search_row = SearchIndexRow(
            id=search_entity.id,
            type=SearchItemType.ENTITY.value,
            title="Test Entity",
            content_stems="test entity content",
            content_snippet="This is a test entity",
            permalink=search_entity.permalink,
            file_path=search_entity.file_path,
            entity_id=search_entity.id,
            metadata={"note_type": search_entity.note_type},
            created_at=search_entity.created_at,
            updated_at=search_entity.updated_at,
            project_id=search_repository.project_id,
        )

        await search_repository.index_item(search_row)

        # Test wildcard-only search - should not crash and should return results
        results = await search_repository.search(search_text="*")
        assert isinstance(results, list)  # Should not crash
        assert len(results) >= 1  # Should return all results, including our test entity

        # Test empty string search - should also not crash
        results_empty = await search_repository.search(search_text="")
        assert isinstance(results_empty, list)  # Should not crash

        # Test whitespace-only search
        results_whitespace = await search_repository.search(search_text="   ")
        assert isinstance(results_whitespace, list)  # Should not crash

    def test_boolean_query_empty_parts_coverage(self, search_repository):
        """Test Boolean query parsing with empty parts (line 143 coverage)."""
        # Create queries that will result in empty parts after splitting
        result1 = fts_query(search_repository).prepare_boolean_query(
            "hello AND  AND world"
        )  # Double operator
        assert "hello" in result1 and "world" in result1

        result2 = fts_query(search_repository).prepare_boolean_query(
            "  OR test"
        )  # Leading operator
        assert "test" in result2

        result3 = fts_query(search_repository).prepare_boolean_query(
            "test OR  "
        )  # Trailing operator
        assert "test" in result3

    def test_quoted_boolean_keywords_stay_intact(self, search_repository):
        """Uppercase AND/OR/NOT inside double quotes must not be split as Boolean operators (#2437)."""
        if is_postgres_backend(search_repository):
            pytest.skip("This test is for SQLite FTS5-specific behavior")

        query_mod = fts_query(search_repository)
        assert query_mod.prepare_search_term('"do NOT forget"') == '"do NOT forget"*'
        assert query_mod.prepare_search_term('"bread AND butter"') == '"bread AND butter"*'
        assert (
            query_mod.prepare_search_term('"do NOT forget" AND milk') == '"do NOT forget" AND milk'
        )
        assert (
            query_mod.prepare_search_term('("do NOT forget" OR "bread AND butter") AND milk')
            == '("do NOT forget" OR "bread AND butter") AND milk'
        )
        assert (
            query_mod.prepare_search_term('"bread AND butter" OR(milk)')
            == '"bread AND butter" OR (milk)'
        )
        assert (
            query_mod.prepare_search_term('"bread AND butter"\tOR\nmilk')
            == '"bread AND butter" OR milk'
        )
        assert (
            query_mod.prepare_search_term('"foo (AND) bar" AND milk') == '"foo (AND) bar" AND milk'
        )
        assert (
            query_mod.prepare_search_term('("foo (AND) bar" OR "bread AND butter") AND milk')
            == '("foo (AND) bar" OR "bread AND butter") AND milk'
        )
        assert (
            query_mod.prepare_search_term('"do NOT forget" AND "foo (1)"')
            == '"do NOT forget" AND "foo (1)"'
        )
        assert (
            query_mod.prepare_search_term('"bread AND butter"OR milk')
            == '"bread AND butter" OR milk'
        )
        assert (
            query_mod.prepare_search_term('milk OR"bread AND butter"')
            == 'milk OR "bread AND butter"'
        )
        assert (
            query_mod.prepare_search_term('"bread AND butter"OR(milk)')
            == '"bread AND butter" OR (milk)'
        )
        assert (
            query_mod.prepare_search_term('"bread AND butter" OR"milk"')
            == '"bread AND butter" OR "milk"'
        )
        assert (
            query_mod.prepare_search_term('"bread AND butter"AND milk')
            == '"bread AND butter" AND milk'
        )
        assert (
            query_mod.prepare_search_term('milk NOT"bread AND butter"')
            == 'milk NOT "bread AND butter"'
        )
        assert (
            query_mod.prepare_search_term('("bread AND butter"OR milk) AND fresh')
            == '("bread AND butter" OR milk) AND fresh'
        )
        assert (
            query_mod.prepare_search_term('(milk)OR"bread AND butter"')
            == '(milk) OR "bread AND butter"'
        )
        assert (
            query_mod.prepare_search_term('"bread AND butter"AND(milk)')
            == '"bread AND butter" AND (milk)'
        )
        assert query_mod.prepare_search_term('"AND milk') == '"""AND"* AND milk*'
        assert query_mod.prepare_search_term('"unclosed AND milk') == '"""unclosed" AND milk'

    def test_parenthetical_term_quote_escaping(self, search_repository):
        """Test quote escaping in parenthetical terms (lines 190-191 coverage)."""
        if is_postgres_backend(search_repository):
            pytest.skip("This test is for SQLite FTS5-specific behavior")

        # Test term with quotes that needs escaping
        result = fts_query(search_repository).prepare_parenthetical_term('(say "hello" world)')
        # Should escape quotes by doubling them
        assert '""hello""' in result

        # Test term with single quotes
        result2 = fts_query(search_repository).prepare_parenthetical_term("(it's working)")
        assert "it's working" in result2

    def test_needs_quoting_empty_input(self, search_repository):
        """Test _needs_quoting with empty inputs (line 207 coverage)."""
        if is_postgres_backend(search_repository):
            pytest.skip("This test is for SQLite FTS5-specific behavior")

        # Test empty string
        assert not fts_query(search_repository).needs_quoting("")

        # Test whitespace-only string
        assert not fts_query(search_repository).needs_quoting("   ")

        # Test None-like cases
        assert not fts_query(search_repository).needs_quoting("\t")

    def test_prepare_single_term_empty_input(self, search_repository):
        """Test _prepare_single_term with empty inputs (line 227 coverage)."""
        # Test empty string
        result1 = fts_query(search_repository).prepare_single_term("")
        assert result1 == ""

        # Test whitespace-only string
        result2 = fts_query(search_repository).prepare_single_term("   ")
        assert result2 == "   "  # Should return as-is

        # Test string that becomes empty after strip
        result3 = fts_query(search_repository).prepare_single_term("\t\n")
        assert result3 == "\t\n"  # Should return original


async def _index_entity_with_metadata(search_repository, session_maker, title, entity_metadata):
    slug = "-".join(title.lower().split())
    file_path = f"test/{slug}.md"
    permalink = f"test/{slug}"
    now = datetime.now(timezone.utc)

    async with db.scoped_session(session_maker) as session:
        entity = Entity(
            project_id=search_repository.project_id,
            title=title,
            note_type="note",
            permalink=permalink,
            file_path=file_path,
            content_type="text/markdown",
            entity_metadata=entity_metadata,
            created_at=now,
            updated_at=now,
        )
        session.add(entity)
        await session.flush()

    search_row = SearchIndexRow(
        id=entity.id,
        type=SearchItemType.ENTITY.value,
        title=entity.title,
        content_stems="metadata filter test",
        content_snippet="metadata filter test",
        permalink=entity.permalink,
        file_path=entity.file_path,
        entity_id=entity.id,
        metadata={"note_type": entity.note_type},
        created_at=entity.created_at,
        updated_at=entity.updated_at,
        project_id=search_repository.project_id,
    )
    await search_repository.index_item(search_row)
    return entity


@pytest.mark.asyncio
async def test_search_metadata_filters_eq_and_in(search_repository, session_maker):
    entity_match = await _index_entity_with_metadata(
        search_repository,
        session_maker,
        "Metadata Match",
        {"status": "in-progress", "priority": "high"},
    )
    await _index_entity_with_metadata(
        search_repository,
        session_maker,
        "Metadata Miss",
        {"status": "done", "priority": "low"},
    )

    results = await search_repository.search(metadata_filters={"status": "in-progress"})
    assert {result.id for result in results} == {entity_match.id}

    results = await search_repository.search(
        metadata_filters={"priority": {"$in": ["high", "critical"]}}
    )
    assert {result.id for result in results} == {entity_match.id}


@pytest.mark.asyncio
async def test_search_metadata_filters_contains_tags(search_repository, session_maker):
    entity_match = await _index_entity_with_metadata(
        search_repository,
        session_maker,
        "Tag Match",
        {"tags": ["security", "oauth", "architecture"]},
    )
    await _index_entity_with_metadata(
        search_repository,
        session_maker,
        "Tag Miss",
        {"tags": ["security"]},
    )

    results = await search_repository.search(metadata_filters={"tags": ["security", "oauth"]})
    assert {result.id for result in results} == {entity_match.id}


@pytest.mark.asyncio
async def test_search_metadata_filters_numeric_comparisons(search_repository, session_maker):
    entity_high = await _index_entity_with_metadata(
        search_repository,
        session_maker,
        "Confidence High",
        {"schema": {"confidence": 0.8}},
    )
    entity_low = await _index_entity_with_metadata(
        search_repository,
        session_maker,
        "Confidence Low",
        {"schema": {"confidence": 0.4}},
    )

    results = await search_repository.search(metadata_filters={"schema.confidence": {"$gt": 0.7}})
    assert {result.id for result in results} == {entity_high.id}

    results = await search_repository.search(
        metadata_filters={"schema.confidence": {"$between": [0.3, 0.6]}}
    )
    assert {result.id for result in results} == {entity_low.id}


# --- SQL injection safety tests ---
# These tests verify that user-supplied filter values are parameterized and cannot
# alter query structure. Each test passes a malicious payload and asserts the query
# completes safely (returning empty results) rather than causing a SQL error or
# data exfiltration.


@pytest.mark.asyncio
async def test_note_types_sql_injection_returns_empty(search_repository):
    """note_types with SQL injection payload must not alter query structure."""
    malicious_payloads = [
        "note' OR '1'='1",
        "note'; DROP TABLE search_index;--",
        'note" OR 1=1--',
        "note') UNION SELECT * FROM entity--",
    ]
    for payload in malicious_payloads:
        results = await search_repository.search(note_types=[payload])
        # Injection should be treated as a literal string value, not executed as SQL
        assert results == [], f"Injection payload should not match: {payload}"


@pytest.mark.asyncio
async def test_search_item_types_parameterized(search_repository):
    """search_item_types enum values are parameterized, not interpolated."""
    # Normal enum usage still works
    results = await search_repository.search(search_item_types=[SearchItemType.ENTITY])
    # Should not raise — parameterized query handles enum values safely
    assert isinstance(results, list)


async def _index_observation(
    search_repository,
    *,
    row_id: int,
    entity_id: int,
    category: str,
    content: str,
) -> None:
    """Index a single observation row with an explicit category for filter tests."""
    now = datetime.now(timezone.utc)
    search_row = SearchIndexRow(
        id=row_id,
        type=SearchItemType.OBSERVATION.value,
        content_stems=content,
        content_snippet=content,
        permalink=f"test/obs/{category}/{row_id}",
        file_path="test/obs.md",
        entity_id=entity_id,
        category=category,
        metadata={"note_type": "note"},
        created_at=now,
        updated_at=now,
        project_id=search_repository.project_id,
    )
    await search_repository.index_item(search_row)


@pytest.mark.asyncio
async def test_search_categories_exact_match(search_repository, search_entity):
    """categories must match the observation category exactly, not by text.

    Regression for #430: searching observations for "requirement" used to also
    return a [decision] observation that merely mentions the word. The categories
    filter scopes results to the exact indexed category.
    """
    await _index_observation(
        search_repository,
        row_id=70001,
        entity_id=search_entity.id,
        category="requirement",
        content="The auth requirement must be enforced on every call",
    )
    # A decision observation whose text mentions "requirement" but whose category
    # is NOT requirement — it must be excluded by an exact-category filter.
    await _index_observation(
        search_repository,
        row_id=70002,
        entity_id=search_entity.id,
        category="decision",
        content="We deferred the auth requirement to next sprint",
    )

    # Without the category filter, a text search for "requirement" matches both.
    text_results = await search_repository.search(
        search_text="requirement",
        search_item_types=[SearchItemType.OBSERVATION],
    )
    assert {r.id for r in text_results} == {70001, 70002}

    # With categories=["requirement"], only the requirement observation survives.
    filtered = await search_repository.search(
        search_text="requirement",
        search_item_types=[SearchItemType.OBSERVATION],
        categories=["requirement"],
    )
    assert {r.id for r in filtered} == {70001}
    assert filtered[0].category == "requirement"

    # categories also works as a standalone filter (no text query).
    filtered_only = await search_repository.search(categories=["requirement"])
    assert {r.id for r in filtered_only} == {70001}

    # count mirrors the filtered search.

    # Multiple categories union: both observations come back.
    multi = await search_repository.search(categories=["requirement", "decision"])
    assert {r.id for r in multi} == {70001, 70002}


@pytest.mark.asyncio
async def test_question_punctuation_does_not_phrase_quote(search_repository):
    """Sentence punctuation must not force exact-phrase matching (#hybrid-fts).

    'When did Melanie paint a sunrise?' previously became the FTS5 phrase
    '"When did Melanie paint a sunrise?"*' — zero rows for any corpus — which
    silently disabled the FTS half of hybrid search for question queries.
    """
    prepared = fts_query(search_repository).prepare_single_term("When did Melanie paint a sunrise?")
    assert '"' not in prepared
    # Prefix syntax differs by backend: FTS5 uses '*', tsquery uses ':*'.
    if is_postgres_backend(search_repository):
        assert "sunrise:*" in prepared
    else:
        assert "sunrise*" in prepared


@pytest.mark.asyncio
async def test_relaxed_query_drops_stopwords(search_repository):
    """Relaxation keys on content-bearing terms in each backend's syntax."""
    if is_postgres_backend(search_repository):
        relaxed = postgres_search_query.relaxed_tsquery_text("When did Melanie paint a sunrise?")
        assert relaxed == "melanie:* | paint:* | sunrise:*"
    else:
        relaxed = sqlite_search_query.relaxed_fts_text("When did Melanie paint a sunrise?")
        assert relaxed == "melanie* OR paint* OR sunrise*"


@pytest.mark.asyncio
async def test_relaxed_query_preserves_punctuated_ascii_token_pieces(search_repository):
    """Hyphenated and slashed ASCII terms should relax using their regex token pieces."""
    if is_postgres_backend(search_repository):
        relaxed = postgres_search_query.relaxed_tsquery_text("client-side state management")
        assert relaxed == "client:* | side:* | state:* | management:*"
        slashed = postgres_search_query.relaxed_tsquery_text("foo/bar baz qux")
        assert slashed == "foo:* | bar:* | baz:* | qux:*"
    else:
        relaxed = sqlite_search_query.relaxed_fts_text("client-side state management")
        assert relaxed == "client* OR side* OR state* OR management*"
        slashed = sqlite_search_query.relaxed_fts_text("foo/bar baz qux")
        assert slashed == "foo* OR bar* OR baz* OR qux*"


@pytest.mark.asyncio
async def test_relaxed_query_supports_whitespace_separated_cjk_terms(search_repository):
    """CJK terms separated by spaces should relax even when ASCII tokenization finds none."""
    if is_postgres_backend(search_repository):
        relaxed = postgres_search_query.relaxed_tsquery_text("季度 报告")
        assert relaxed == "季度:* | 报告:*"
    else:
        relaxed = sqlite_search_query.relaxed_fts_text("季度 报告")
        assert relaxed == "季度* OR 报告*"


@pytest.mark.asyncio
async def test_relaxed_query_respects_user_intent(search_repository):
    # Eligibility matches the service-level relaxation (both backends): quoted,
    # boolean, short (<3 tokens), and numeric-identifier queries are not relaxed.
    relaxer = (
        postgres_search_query.relaxed_tsquery_text
        if is_postgres_backend(search_repository)
        else sqlite_search_query.relaxed_fts_text
    )
    assert relaxer("alpha AND beta") is None
    assert relaxer('"exact phrase"') is None
    assert relaxer("single") is None  # < 3 tokens
    assert relaxer("New Feature") is None  # < 3 tokens (link title)
    assert relaxer("root note 1") is None  # numeric identifier token
    assert relaxer("SPEC 16 design") is None  # numeric token
    assert relaxer(None) is None


@pytest.mark.asyncio
async def test_multiword_query_relaxes_to_or_when_strict_misses(search_repository, search_entity):
    """A question sharing only SOME words with a doc still surfaces it."""
    from basic_memory.repository.search_index_row import SearchIndexRow
    from basic_memory.schemas.search import SearchItemType

    row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=search_entity.id,
        type=SearchItemType.ENTITY.value,
        title="Trip plans",
        content_snippet="Melanie painted a sunrise over the lake last year.",
        content_stems="melanie painted a sunrise over the lake last year",
        permalink=search_entity.permalink,
        file_path=search_entity.file_path,
        entity_id=search_entity.id,
        metadata={"note_type": search_entity.note_type},
        created_at=search_entity.created_at,
        updated_at=search_entity.updated_at,
    )
    await search_repository.index_item(row)

    # "hiking" is absent from the doc, so strict all-terms-AND misses on both
    # backends (Postgres's stopword stripping can't rescue it either).
    strict = await search_repository.search(search_text="Did Melanie go hiking at sunrise?")
    assert strict == []

    # The hybrid FTS branch opts in; OR-relaxation surfaces the partial match.
    results = await search_repository.search(
        search_text="Did Melanie go hiking at sunrise?", allow_relaxed=True
    )
    assert any(r.entity_id == search_entity.id for r in results)


@pytest.mark.asyncio
async def test_cjk_compound_query_matches_with_or_without_relaxation(
    search_repository, search_entity
):
    """Script n-grams make whitespace-separated CJK terms strict matches."""
    row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=search_entity.id,
        type=SearchItemType.ENTITY.value,
        title="季度报告总结",
        content_snippet="季度报告总结已经完成。",
        content_stems="季度报告总结已经完成",
        permalink=search_entity.permalink,
        file_path=search_entity.file_path,
        entity_id=search_entity.id,
        metadata={"note_type": search_entity.note_type},
        created_at=search_entity.created_at,
        updated_at=search_entity.updated_at,
    )
    await search_repository.index_item(row)

    strict = await search_repository.search(search_text="季度 报告")
    assert any(r.entity_id == search_entity.id for r in strict)

    results = await search_repository.search(search_text="季度 报告", allow_relaxed=True)
    assert any(r.entity_id == search_entity.id for r in results)


# --- Row-kind uniqueness (#1437) ---

# One address, two kinds. A relation's permalink is `from/type/to` with the relation type
# authored by the user, so the note
#
#     - [decision] redis
#     - observations [[decision/redis]]
#
# gives its observation and its relation this identical string.
_SHARED_ADDRESS = "test/search-test-entity/observations/decision/redis"


def _row_at_shared_address(search_repository, search_entity, *, row_id: int, item_type: str):
    """Build one indexable row occupying the address both kinds can spell."""
    return SearchIndexRow(
        project_id=search_repository.project_id,
        id=row_id,
        type=item_type,
        title=f"{item_type} at the shared address",
        content_stems=f"{item_type} stems",
        content_snippet=f"{item_type} body",
        permalink=_SHARED_ADDRESS,
        file_path=search_entity.file_path,
        entity_id=search_entity.id,
        created_at=search_entity.created_at,
        updated_at=search_entity.updated_at,
    )


async def _rows_at_shared_address(session_maker, search_repository):
    """Return (type, id) for every stored row holding the shared address."""
    async with db.scoped_session(session_maker) as session:
        result = await session.execute(
            text(
                "SELECT type, id FROM search_index "
                "WHERE permalink = :permalink AND project_id = :project_id"
            ),
            {"permalink": _SHARED_ADDRESS, "project_id": search_repository.project_id},
        )
        return sorted((row[0], row[1]) for row in result.fetchall())


@pytest.mark.asyncio
async def test_observation_and_relation_sharing_an_address_keep_separate_rows(
    search_repository, search_entity, session_maker
):
    """An observation and a relation at one address are two rows, not one.

    Keyed on the permalink alone this destroyed data in two different ways: Postgres
    upserted the relation into the observation's row and then broke the FTS-chunk
    foreign key still pointing at the kind it had overwritten, and SQLite -- whose
    FTS5 table has no unique index to object -- silently dropped the observation.
    """
    await search_repository.index_item(
        _row_at_shared_address(
            search_repository,
            search_entity,
            row_id=11,
            item_type=SearchItemType.OBSERVATION.value,
        )
    )
    await search_repository.index_item(
        _row_at_shared_address(
            search_repository,
            search_entity,
            row_id=22,
            item_type=SearchItemType.RELATION.value,
        )
    )

    assert await _rows_at_shared_address(session_maker, search_repository) == [
        (SearchItemType.OBSERVATION.value, 11),
        (SearchItemType.RELATION.value, 22),
    ]

    found = await search_repository.search(permalink=_SHARED_ADDRESS)
    assert sorted((row.type, row.id) for row in found) == [
        (SearchItemType.OBSERVATION.value, 11),
        (SearchItemType.RELATION.value, 22),
    ]


@pytest.mark.asyncio
async def test_reindexing_one_kind_replaces_only_its_own_row(
    search_repository, search_entity, session_maker
):
    """Uniqueness still binds *within* a kind: a second write replaces, never duplicates."""
    await search_repository.index_item(
        _row_at_shared_address(
            search_repository,
            search_entity,
            row_id=11,
            item_type=SearchItemType.OBSERVATION.value,
        )
    )
    await search_repository.index_item(
        _row_at_shared_address(
            search_repository,
            search_entity,
            row_id=22,
            item_type=SearchItemType.RELATION.value,
        )
    )

    # Re-index the observation under a new row id, as a re-parse of the note does.
    await search_repository.index_item(
        _row_at_shared_address(
            search_repository,
            search_entity,
            row_id=33,
            item_type=SearchItemType.OBSERVATION.value,
        )
    )

    assert await _rows_at_shared_address(session_maker, search_repository) == [
        (SearchItemType.OBSERVATION.value, 33),
        (SearchItemType.RELATION.value, 22),
    ]


@pytest.mark.asyncio
async def test_delete_by_permalink_leaves_the_other_kind_at_that_address(
    search_repository, search_entity, session_maker
):
    """Deleting one note's relation row must not take another note's observation row.

    Nothing rebuilds a projection whose source row still exists -- the orphan sweep only
    removes -- so an over-broad delete here does not converge.
    """
    await search_repository.index_item(
        _row_at_shared_address(
            search_repository,
            search_entity,
            row_id=11,
            item_type=SearchItemType.OBSERVATION.value,
        )
    )
    await search_repository.index_item(
        _row_at_shared_address(
            search_repository,
            search_entity,
            row_id=22,
            item_type=SearchItemType.RELATION.value,
        )
    )

    await search_repository.delete_by_permalink(_SHARED_ADDRESS, SearchItemType.RELATION)

    assert await _rows_at_shared_address(session_maker, search_repository) == [
        (SearchItemType.OBSERVATION.value, 11),
    ]


@pytest.mark.asyncio
async def test_title_search_ranks_exact_title_first(search_repository, session_maker, test_project):
    """The note titled exactly the query outranks longer titles containing it (#1956).

    bm25 normalizes by the whole row, so on SQLite the shorter body used to win, and a
    Postgres title-only search has no rank at all. The exact-title note is created
    second with the longer body, so neither the score nor the id tie-break favors it.
    """
    hub_body = "Status update on milestones, owners, budget and open risks. " * 30
    memo_body = "Agenda and talking points before the review meeting. " * 8
    notes = [
        ("Project Atlas meeting notes 2026-10-02", memo_body),
        ("project atlas", hub_body),
    ]
    async with db.scoped_session(session_maker) as session:
        entities = [
            Entity(
                project_id=test_project.id,
                title=title,
                note_type="note",
                permalink=f"projects/{title.lower().replace(' ', '-')}",
                file_path=f"projects/{title}.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
            for title, _ in notes
        ]
        session.add_all(entities)
        await session.flush()

    for entity, (title, body) in zip(entities, notes, strict=True):
        await search_repository.index_item(
            SearchIndexRow(
                project_id=search_repository.project_id,
                id=entity.id,
                type=SearchItemType.ENTITY.value,
                title=title,
                content_snippet=body,
                content_stems=body.lower(),
                permalink=entity.permalink,
                file_path=entity.file_path,
                entity_id=entity.id,
                metadata={"note_type": entity.note_type},
                created_at=entity.created_at,
                updated_at=entity.updated_at,
            )
        )

    results = await search_repository.search(title="Project Atlas")

    assert [r.title for r in results] == ["project atlas", "Project Atlas meeting notes 2026-10-02"]


@pytest.mark.asyncio
async def test_and_not_excludes_the_negated_term(search_repository, session_maker, test_project):
    """``a AND NOT b`` means ``a NOT b`` on both backends.

    FTS5's NOT is binary, so SQLite read ``AND NOT`` as a syntax error and answered with
    no rows; live testing found ``espresso AND NOT french`` empty while
    ``espresso NOT french`` matched.
    """
    notes = [
        ("Espresso Notes", "espresso is brewed under pressure"),
        ("French Espresso", "espresso from a french press"),
    ]
    async with db.scoped_session(session_maker) as session:
        entities = [
            Entity(
                project_id=test_project.id,
                title=title,
                note_type="note",
                permalink=f"coffee/{title.lower().replace(' ', '-')}",
                file_path=f"coffee/{title}.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
            for title, _ in notes
        ]
        session.add_all(entities)
        await session.flush()

    for entity, (title, body) in zip(entities, notes, strict=True):
        await search_repository.index_item(
            SearchIndexRow(
                project_id=search_repository.project_id,
                id=entity.id,
                type=SearchItemType.ENTITY.value,
                title=title,
                content_snippet=body,
                content_stems=body.lower(),
                permalink=entity.permalink,
                file_path=entity.file_path,
                entity_id=entity.id,
                metadata={"note_type": entity.note_type},
                created_at=entity.created_at,
                updated_at=entity.updated_at,
            )
        )

    for query in ("espresso AND NOT french", "espresso NOT french"):
        results = await search_repository.search(search_text=query)
        assert [result.title for result in results] == ["Espresso Notes"], query


@pytest.mark.asyncio
async def test_quoted_boolean_and_parenthetical_queries_execute_in_fts5(
    search_repository, session_maker, test_project
):
    """Quoted phrases with Boolean keywords or parentheses execute cleanly in FTS5 (#2437)."""
    if is_postgres_backend(search_repository):
        pytest.skip("This test is for SQLite FTS5-specific behavior")

    notes = [
        ("Milk Note", "fresh milk from the farm"),
        ("Foo Bar Milk", "foo (AND) bar goes with milk"),
        ("Do Not Forget", "do NOT forget to check foo (1)"),
    ]
    async with db.scoped_session(session_maker) as session:
        entities = [
            Entity(
                project_id=test_project.id,
                title=title,
                note_type="note",
                permalink=f"quoted/{title.lower().replace(' ', '-')}",
                file_path=f"quoted/{title}.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
            for title, _ in notes
        ]
        session.add_all(entities)
        await session.flush()

    for entity, (title, body) in zip(entities, notes, strict=True):
        await search_repository.index_item(
            SearchIndexRow(
                project_id=search_repository.project_id,
                id=entity.id,
                type=SearchItemType.ENTITY.value,
                title=title,
                content_snippet=body,
                content_stems=body.lower(),
                permalink=entity.permalink,
                file_path=entity.file_path,
                entity_id=entity.id,
                metadata={"note_type": entity.note_type},
                created_at=entity.created_at,
                updated_at=entity.updated_at,
            )
        )

    assert sorted(
        r.title for r in await search_repository.search(search_text='"bread AND butter" OR(milk)')
    ) == ["Foo Bar Milk", "Milk Note"]
    assert [
        r.title for r in await search_repository.search(search_text='"foo (AND) bar" AND milk')
    ] == ["Foo Bar Milk"]
    assert [
        r.title
        for r in await search_repository.search(
            search_text='("foo (AND) bar" OR "bread AND butter") AND milk'
        )
    ] == ["Foo Bar Milk"]
    assert [
        r.title for r in await search_repository.search(search_text='"do NOT forget" AND "foo (1)"')
    ] == ["Do Not Forget"]


@pytest.mark.asyncio
async def test_quote_adjacent_boolean_operators_execute_in_fts5(
    search_repository, session_maker, test_project
):
    """Unquoted operators touching a double quote split cleanly in FTS5 (#2451)."""
    if is_postgres_backend(search_repository):
        pytest.skip("This test is for SQLite FTS5-specific behavior")

    notes = [
        ("Milk Note", "fresh milk from the farm"),
        ("Bread Milk Note", "fresh bread AND butter with milk"),
        ("Only Bread", "fresh bread AND butter only"),
        ("Plain Note", "fresh apples"),
    ]
    async with db.scoped_session(session_maker) as session:
        entities = [
            Entity(
                project_id=test_project.id,
                title=title,
                note_type="note",
                permalink=f"adjacent/{title.lower().replace(' ', '-')}",
                file_path=f"adjacent/{title}.md",
                content_type="text/markdown",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
            for title, _ in notes
        ]
        session.add_all(entities)
        await session.flush()

    for entity, (title, body) in zip(entities, notes, strict=True):
        await search_repository.index_item(
            SearchIndexRow(
                project_id=search_repository.project_id,
                id=entity.id,
                type=SearchItemType.ENTITY.value,
                title=title,
                content_snippet=body,
                content_stems=body.lower(),
                permalink=entity.permalink,
                file_path=entity.file_path,
                entity_id=entity.id,
                metadata={"note_type": entity.note_type},
                created_at=entity.created_at,
                updated_at=entity.updated_at,
            )
        )

    for query, expected in [
        ('"bread AND butter"OR milk', ["Bread Milk Note", "Milk Note", "Only Bread"]),
        ('milk OR"bread AND butter"', ["Bread Milk Note", "Milk Note", "Only Bread"]),
        ('"bread AND butter"OR(milk)', ["Bread Milk Note", "Milk Note", "Only Bread"]),
        ('"bread AND butter" OR"milk"', ["Bread Milk Note", "Milk Note", "Only Bread"]),
        ('"bread AND butter"AND milk', ["Bread Milk Note"]),
        ('milk NOT"bread AND butter"', ["Milk Note"]),
        ('("bread AND butter"OR milk) AND fresh', ["Bread Milk Note", "Milk Note", "Only Bread"]),
        ('(milk)OR"bread AND butter"', ["Bread Milk Note", "Milk Note", "Only Bread"]),
        ('"bread AND butter"AND(milk)', ["Bread Milk Note"]),
    ]:
        actual = sorted(r.title for r in await search_repository.search(search_text=query))
        assert actual == expected, query
