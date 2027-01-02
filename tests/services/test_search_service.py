"""Tests for search service."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from basic_memory import db
from basic_memory.repository.search_index_row import SearchIndexRow
from basic_memory.repository.search_repository import create_search_repository
from basic_memory.schemas.search import SearchQuery, SearchItemType, SearchRetrievalMode
from basic_memory.services.search_service import _strip_nul
from typing import Any


async def _create_entity(session_maker, entity_repo, data):
    async with db.scoped_session(session_maker) as session:
        return await entity_repo.create(session, data)


async def _create_observation(session_maker, obs_repo, data):
    async with db.scoped_session(session_maker) as session:
        return await obs_repo.create(session, data)


async def _get_entity_by_permalink(session_maker, entity_repo, permalink):
    async with db.scoped_session(session_maker) as session:
        return await entity_repo.get_by_permalink(session, permalink)


@pytest.mark.asyncio
async def test_search_permalink(search_service, test_graph):
    """Exact permalink"""
    results = await search_service.search(SearchQuery(permalink="test-project/test/root"))
    assert len(results) == 1

    for r in results:
        assert "test-project/test/root" in r.permalink


@pytest.mark.asyncio
async def test_search_limit_offset(search_service, test_graph):
    """Exact permalink"""
    results = await search_service.search(SearchQuery(permalink_match="test-project/test/*"))
    assert len(results) > 1

    results = await search_service.search(
        SearchQuery(permalink_match="test-project/test/*"), limit=1
    )
    assert len(results) == 1

    results = await search_service.search(
        SearchQuery(permalink_match="test-project/test/*"), limit=100
    )
    num_results = len(results)

    # assert offset
    offset_results = await search_service.search(
        SearchQuery(permalink_match="test-project/test/*"), limit=100, offset=1
    )
    assert len(offset_results) == num_results - 1


@pytest.mark.asyncio
async def test_search_permalink_observations_wildcard(search_service, test_graph):
    """Pattern matching"""
    results = await search_service.search(
        SearchQuery(permalink_match="test-project/test/root/observations/*")
    )
    assert len(results) == 2
    permalinks = {r.permalink for r in results}
    assert "test-project/test/root/observations/note/root-note-1" in permalinks
    assert "test-project/test/root/observations/tech/root-tech-note" in permalinks


@pytest.mark.asyncio
async def test_search_permalink_relation_wildcard(search_service, test_graph):
    """Pattern matching"""
    results = await search_service.search(
        SearchQuery(permalink_match="test-project/test/root/connects-to/*")
    )
    assert len(results) == 1
    permalinks = {r.permalink for r in results}
    assert "test-project/test/root/connects-to/test-project/test/connected-entity-1" in permalinks


@pytest.mark.asyncio
async def test_search_permalink_wildcard2(search_service, test_graph):
    """Pattern matching"""
    results = await search_service.search(
        SearchQuery(
            permalink_match="test-project/test/connected*",
        )
    )
    assert len(results) >= 2
    permalinks = {r.permalink for r in results}
    assert "test-project/test/connected-entity-1" in permalinks
    assert "test-project/test/connected-entity-2" in permalinks


@pytest.mark.asyncio
async def test_search_text(search_service, test_graph):
    """Full-text search"""
    results = await search_service.search(
        SearchQuery(text="Root Entity", entity_types=[SearchItemType.ENTITY])
    )
    assert len(results) >= 1
    assert results[0].permalink == "test-project/test/root"


@pytest.mark.asyncio
async def test_search_title(search_service, test_graph):
    """Title only search"""
    results = await search_service.search(
        SearchQuery(title="Root", entity_types=[SearchItemType.ENTITY])
    )
    assert len(results) >= 1
    assert results[0].permalink == "test-project/test/root"


@pytest.mark.asyncio
async def test_text_search_case_insensitive(search_service, test_graph):
    """Test text search functionality."""
    # Case insensitive
    results = await search_service.search(SearchQuery(text="ENTITY"))
    assert any("test-project/test/root" in r.permalink for r in results)


@pytest.mark.asyncio
async def test_text_search_content_word_match(search_service, test_graph):
    """Test text search functionality."""

    # content word match
    results = await search_service.search(SearchQuery(text="Connected"))
    assert len(results) > 0
    assert any(r.file_path == "test/Connected Entity 2.md" for r in results)


@pytest.mark.asyncio
async def test_text_search_multiple_terms(search_service, test_graph):
    """Test text search functionality."""

    # Multiple terms
    results = await search_service.search(SearchQuery(text="root note"))
    assert any("test-project/test/root" in r.permalink for r in results)


@pytest.mark.asyncio
async def test_pattern_matching(search_service, test_graph):
    """Test pattern matching with various wildcards."""
    # Test wildcards
    results = await search_service.search(SearchQuery(permalink_match="test-project/test/*"))
    for r in results:
        assert "test-project/test/" in r.permalink

    # Test start wildcards
    results = await search_service.search(SearchQuery(permalink_match="*/observations"))
    for r in results:
        assert "/observations" in r.permalink

    # Test permalink partial match
    results = await search_service.search(SearchQuery(permalink_match="test-project/test"))
    for r in results:
        assert "test-project/test/" in r.permalink


@pytest.mark.asyncio
async def test_filters(search_service, test_graph):
    """Test search filters."""
    # Combined filters
    results = await search_service.search(
        SearchQuery(text="Deep", entity_types=[SearchItemType.ENTITY], note_types=["deep"])
    )
    assert len(results) == 1
    for r in results:
        assert r.type == SearchItemType.ENTITY
        assert r.metadata.get("note_type") == "deep"


@pytest.mark.asyncio
async def test_after_date(search_service, test_graph):
    """Test search filters."""

    # Should find with past date
    past_date = datetime(2020, 1, 1).astimezone()
    results = await search_service.search(
        SearchQuery(
            text="entity",
            after_date=past_date.isoformat(),
        )
    )
    for r in results:
        # Handle both string (SQLite) and datetime (Postgres) formats
        updated_at = (
            r.updated_at
            if isinstance(r.updated_at, datetime)
            else datetime.fromisoformat(r.updated_at)
        )
        assert updated_at > past_date

    # Should not find with future date
    future_date = datetime(2030, 1, 1).astimezone()
    results = await search_service.search(
        SearchQuery(
            text="entity",
            after_date=future_date.isoformat(),
        )
    )
    assert len(results) == 0


@pytest.mark.asyncio
async def test_after_date_uses_updated_at(search_service):
    """Regression: after_date should filter on updated_at, not created_at.

    An entity created before the timeframe but updated within it must appear
    in recent-activity results. A stale entity (updated_at also old) must not.
    """
    cutoff = datetime(2020, 1, 1, tzinfo=timezone.utc)
    old_created = datetime(2015, 6, 1, tzinfo=timezone.utc)
    recently_updated = datetime(2023, 3, 15, tzinfo=timezone.utc)
    stale_updated = datetime(2018, 6, 1, tzinfo=timezone.utc)

    project_id = search_service.repository.project_id

    # Leave metadata at its None default — SearchIndexRow.to_insert only
    # JSON-serializes truthy metadata, so passing {} would slip an
    # un-serialized dict into the SQLite bind and raise ProgrammingError.
    recently_updated_row = SearchIndexRow(
        project_id=project_id,
        id=99001,
        type="entity",
        file_path="test/recently_updated.md",
        title="Recently Updated Entity",
        content_snippet="recently updated content",
        permalink="test/recently-updated-entity",
        created_at=old_created,
        updated_at=recently_updated,
    )
    stale_row = SearchIndexRow(
        project_id=project_id,
        id=99002,
        type="entity",
        file_path="test/stale.md",
        title="Stale Entity",
        content_snippet="stale content",
        permalink="test/stale-entity",
        created_at=old_created,
        updated_at=stale_updated,
    )

    await search_service.repository.index_item(recently_updated_row)
    await search_service.repository.index_item(stale_row)

    results = await search_service.search(SearchQuery(after_date=cutoff.isoformat()))

    permalinks = {r.permalink for r in results}
    # recently-updated entity must appear despite old created_at
    assert "test/recently-updated-entity" in permalinks
    # stale entity must not appear (updated_at is before cutoff)
    assert "test/stale-entity" not in permalinks

    # results should be ordered newest updated_at first
    updated_ats = []
    for r in results:
        ua = (
            r.updated_at
            if isinstance(r.updated_at, datetime)
            else datetime.fromisoformat(r.updated_at)
        )
        updated_ats.append(ua.replace(tzinfo=timezone.utc) if ua.tzinfo is None else ua)
    assert updated_ats == sorted(updated_ats, reverse=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("after_date", "expected"),
    [
        ("today", {"now", "90 minutes", "20 hours"}),
        ("1 hour ago", {"now"}),
        ("last 7 days", {"now", "90 minutes", "20 hours", "26 hours"}),
    ],
)
async def test_after_date_phrases_compare_as_instants(search_service, after_date, expected):
    """A phrase selects the same notes whatever the host's UTC offset (#2425)."""
    ages = {
        "now": timedelta(0),
        "90 minutes": timedelta(minutes=90),
        "20 hours": timedelta(hours=20),
        "26 hours": timedelta(hours=26),
        "8 days": timedelta(days=8),
    }
    now = datetime.now(timezone.utc)
    for row_id, (title, age) in enumerate(ages.items(), start=99101):
        await search_service.repository.index_item(
            SearchIndexRow(
                project_id=search_service.repository.project_id,
                id=row_id,
                type="entity",
                file_path=f"test/{row_id}.md",
                title=title,
                content_snippet="cutoff content",
                permalink=f"test/{row_id}",
                created_at=now - age,
                updated_at=now - age,
            )
        )

    results = await search_service.search(SearchQuery(after_date=after_date))

    assert {row.title for row in results} == expected


@pytest.mark.asyncio
async def test_text_mode_quoted_cjk_substring(search_service):
    """A quoted all-script phrase finds a contiguous substring in text mode.

    The word channel reads an unsegmented run as one token, so the quote only matched a
    run that started with the phrase; the script channel answers the substring mid-run.
    """
    project_id = search_service.repository.project_id
    now = datetime.now(timezone.utc)
    row = SearchIndexRow(
        project_id=project_id,
        id=99003,
        type="entity",
        file_path="test/quoted-cjk.md",
        title="進化ノート",
        content_stems="演化適者生存理論",
        content_snippet="演化適者生存理論",
        permalink="test/quoted-cjk",
        created_at=now,
        updated_at=now,
    )
    await search_service.repository.index_item(row)

    results = await search_service.search(
        SearchQuery(text='"適者生存"', retrieval_mode=SearchRetrievalMode.FTS)
    )

    assert [result.permalink for result in results] == ["test/quoted-cjk"]


@pytest.mark.asyncio
async def test_search_type(search_service, test_graph):
    """`note_types` scopes results to notes of a type, not to entity rows.

    This test used to assert every result was an ENTITY row, which recorded a defect
    rather than an intention: a note's type lives in its frontmatter, so only its entity
    row carried it, and reading the type off each row dropped every observation and
    relation belonging to the very same note. That is what made `note_types` unsatisfiable
    together with a valid-time filter, since authored time lives on observation rows
    (SPEC-82) -- the two predicates could not both be true of any row.

    Restricting *which kind* of row may match is `entity_types`' job, pinned by the test
    directly below. The two axes are independent, and a query that sets neither returns
    all three row kinds, so scoping by note type must not silently change the kinds.
    """
    results = await search_service.search(SearchQuery(note_types=["test"]))
    assert len(results) > 0

    # The three notes the fixture gives `note_type="test"`; "deep" and "deeper" differ.
    typed_entity_ids = {
        test_graph["root"].id,
        test_graph["connected1"].id,
        test_graph["connected2"].id,
    }
    # Every row belongs to a note of the requested type, whatever kind of row it is.
    assert {r.entity_id for r in results} <= typed_entity_ids
    # And rows other than the notes' own now survive the filter, which is the fix.
    assert {r.type for r in results} - {SearchItemType.ENTITY}


@pytest.mark.asyncio
async def test_search_entity_type(search_service, test_graph):
    """Test search filters."""

    # Should find only type
    results = await search_service.search(SearchQuery(entity_types=[SearchItemType.ENTITY]))
    assert len(results) > 0
    for r in results:
        assert r.type == SearchItemType.ENTITY


@pytest.mark.asyncio
async def test_search_categories_filter(search_service, test_graph):
    """categories propagates through prepare_query/has_criteria to scope results.

    The test_graph fixture indexes observations with categories "note" and "tech".
    A categories filter must return only matching observation categories.
    """
    # categories alone is enough criteria to run a query (has_criteria True).
    note_results = await search_service.search(SearchQuery(categories=["note"]))
    assert len(note_results) > 0
    assert all(r.type == SearchItemType.OBSERVATION for r in note_results)
    assert all(r.category == "note" for r in note_results)

    # A different category yields a disjoint, non-empty result set.
    tech_results = await search_service.search(SearchQuery(categories=["tech"]))
    assert len(tech_results) > 0
    assert all(r.category == "tech" for r in tech_results)

    note_ids = {r.id for r in note_results}
    tech_ids = {r.id for r in tech_results}
    assert note_ids.isdisjoint(tech_ids)

    # count() must agree with the filtered search via the same prepared query.


@pytest.mark.asyncio
async def test_search_categories_only_is_not_no_criteria():
    """A SearchQuery carrying only categories must not be treated as empty."""
    assert SearchQuery(categories=["requirement"]).no_criteria() is False
    assert SearchQuery().no_criteria() is True


@pytest.mark.asyncio
async def test_file_path_prefix_only_is_not_no_criteria():
    """A subtree scope is criteria; a root spelling of it is not.

    The scope normalizes at the schema boundary, so "/" cannot look like a
    filter that the query then fails to apply.
    """
    assert SearchQuery(file_path_prefix="specs").no_criteria() is False
    assert SearchQuery(file_path_prefix="/").no_criteria() is True
    assert SearchQuery(file_path_prefix="/specs/").file_path_prefix == "specs"


@pytest.mark.asyncio
async def test_search_by_file_path_prefix_alone_runs_a_scoped_query(search_service, test_graph):
    """A scope-only query executes instead of short-circuiting as criteria-free.

    test_graph seeds every note under test/, so the matching scope must return
    rows and a non-matching one must return none — the second half proving the
    predicate really ran rather than the scope being dropped.
    """
    scoped = await search_service.search(SearchQuery(file_path_prefix="test"), limit=100)
    elsewhere = await search_service.search(SearchQuery(file_path_prefix="nowhere"), limit=100)

    assert len(scoped) > 0
    assert all(row.file_path.startswith("test/") for row in scoped)
    assert elsewhere == []


@pytest.mark.asyncio
async def test_extract_entity_tags_exception_handling(search_service):
    """Test the _extract_entity_tags method exception handling (lines 147-151)."""
    from basic_memory.models.knowledge import Entity

    # Create entity with string tags that will cause parsing to fail and fall back to single tag
    entity_with_invalid_tags = Entity(
        title="Test Entity",
        note_type="test",
        entity_metadata={"tags": "just a string"},  # This will fail ast.literal_eval
        content_type="text/markdown",
        file_path="test/test-entity.md",
        project_id=1,
    )

    # This should trigger the except block on lines 147-149
    result = search_service._extract_entity_tags(entity_with_invalid_tags)
    assert result == ["just a string"]

    # Test with empty string (should return empty list) - covers line 149
    entity_with_empty_tags = Entity(
        title="Test Entity Empty",
        note_type="test",
        entity_metadata={"tags": ""},
        content_type="text/markdown",
        file_path="test/test-entity-empty.md",
        project_id=1,
    )

    result = search_service._extract_entity_tags(entity_with_empty_tags)
    assert result == []


@pytest.mark.asyncio
async def test_delete_entity_without_permalink(search_service, sample_entity):
    """Test deleting an entity that has no permalink (edge case)."""

    # Set the entity permalink to None to trigger the else branch on line 355
    sample_entity.permalink = None

    # This should trigger the delete_by_entity_id path (line 355) in handle_delete
    await search_service.handle_delete(sample_entity)


@pytest.mark.asyncio
async def test_handle_delete_clears_entity_vectors(search_service, sample_entity, monkeypatch):
    """Regression guard for #764: handle_delete must drive vector-row cleanup
    so deleting an entity doesn't leave orphaned rows in `search_vector_chunks`
    or `search_vector_embeddings`.

    Verified by spying on the repository's `delete_entity_vector_rows`. The
    short-circuit path inside `_clear_entity_vectors` (semantic disabled) is
    bypassed by forcing `_semantic_enabled=True` so we exercise the real
    delegation, not the no-op branch.
    """
    calls: list[int] = []

    async def spy_delete_entity_vector_rows(entity_id: int) -> None:
        calls.append(entity_id)

    # Force the cleanup path even if the test repo is configured without
    # semantic enabled — we're asserting the wiring, not embedding behavior.
    monkeypatch.setattr(search_service.repository, "_semantic_enabled", True)
    monkeypatch.setattr(
        search_service.repository,
        "delete_entity_vector_rows",
        spy_delete_entity_vector_rows,
    )

    await search_service.handle_delete(sample_entity)

    assert calls == [sample_entity.id], (
        f"handle_delete must call delete_entity_vector_rows({sample_entity.id}); got calls={calls}"
    )


@pytest.mark.asyncio
async def test_no_criteria(search_service, test_graph):
    """Test search with no criteria returns empty list."""
    results = await search_service.search(SearchQuery())
    assert len(results) == 0


@pytest.mark.asyncio
async def test_init_search_index(search_service, session_maker, app_config):
    """Test search index initialization."""
    from basic_memory.config import DatabaseBackend

    async with db.scoped_session(session_maker) as session:
        # Use database-specific query to check table existence
        if app_config.database_backend == DatabaseBackend.POSTGRES:
            result = await session.execute(
                text("SELECT tablename FROM pg_catalog.pg_tables WHERE tablename='search_index';")
            )
        else:
            result = await session.execute(
                text("SELECT name FROM sqlite_master WHERE type='table' AND name='search_index';")
            )
        assert result.scalar() == "search_index"


@pytest.mark.asyncio
async def test_update_index(search_service, full_entity):
    """Test updating indexed content."""
    await search_service.index_entity(full_entity)

    # Update entity
    full_entity.title = "OMG I AM UPDATED"
    await search_service.index_entity(full_entity)

    # Search for new title
    results = await search_service.search(SearchQuery(text="OMG I AM UPDATED"))
    assert len(results) > 1


@pytest.mark.asyncio
async def test_boolean_and_search(search_service, test_graph):
    """Test boolean AND search."""
    # Create an entity with specific terms for testing
    # This assumes the test_graph fixture already has entities with relevant terms

    # Test AND operator - both terms must be present
    results = await search_service.search(SearchQuery(text="Root AND Entity"))
    assert len(results) >= 1

    # Verify the result contains both terms
    found = False
    for result in results:
        if (result.title and "Root" in result.title and "Entity" in result.title) or (
            result.content_snippet
            and "Root" in result.content_snippet
            and "Entity" in result.content_snippet
        ):
            found = True
            break
    assert found, "Boolean AND search failed to find items containing both terms"

    # Verify that items with only one term are not returned
    results = await search_service.search(SearchQuery(text="NonexistentTerm AND Root"))
    assert len(results) == 0, "Boolean AND search returned results when it shouldn't have"


@pytest.mark.asyncio
async def test_boolean_or_search(search_service, test_graph):
    """Test boolean OR search."""
    # Test OR operator - either term can be present
    results = await search_service.search(SearchQuery(text="Root OR Connected"))

    # Should find both "Root Entity" and "Connected Entity"
    assert len(results) >= 2

    # Verify we find items with either term
    root_found = False
    connected_found = False

    for result in results:
        if result.permalink == "test-project/test/root":
            root_found = True
        elif "connected" in result.permalink.lower():
            connected_found = True

    assert root_found, "Boolean OR search failed to find 'Root' term"
    assert connected_found, "Boolean OR search failed to find 'Connected' term"


@pytest.mark.asyncio
async def test_boolean_not_search(search_service, test_graph):
    """Test boolean NOT search."""
    # Test NOT operator - exclude certain terms
    results = await search_service.search(SearchQuery(text="Entity NOT Connected"))

    # Should find "Root Entity" but not "Connected Entity"
    for result in results:
        assert "connected" not in result.permalink.lower(), (
            "Boolean NOT search returned excluded term"
        )


@pytest.mark.asyncio
async def test_boolean_group_search(search_service, test_graph):
    """Test boolean grouping with parentheses."""
    # Test grouping - (A OR B) AND C
    results = await search_service.search(SearchQuery(title="(Root OR Connected) AND Entity"))

    # Should find both entities that contain "Entity" and either "Root" or "Connected"
    assert len(results) >= 2

    for result in results:
        # Each result should contain "Entity" and either "Root" or "Connected"
        contains_entity = "entity" in result.title.lower()
        contains_root_or_connected = (
            "root" in result.title.lower() or "connected" in result.title.lower()
        )

        assert contains_entity and contains_root_or_connected, (
            "Boolean grouped search returned incorrect results"
        )


@pytest.mark.asyncio
async def test_boolean_operators_detection(search_service):
    """Test detection of boolean operators in query."""
    # Test various queries that should be detected as boolean
    boolean_queries = [
        "term1 AND term2",
        "term1 OR term2",
        "term1 NOT term2",
        "(term1 OR term2) AND term3",
        "complex (nested OR grouping) AND term",
    ]

    for query_text in boolean_queries:
        query = SearchQuery(text=query_text)
        assert query.has_boolean_operators(), f"Failed to detect boolean operators in: {query_text}"

    # Test queries that should not be detected as boolean
    non_boolean_queries = [
        "normal search query",
        "brand name",  # Should not detect "AND" within "brand"
        "understand this concept",  # Should not detect "AND" within "understand"
        "command line",
        "sandbox testing",
    ]

    for query_text in non_boolean_queries:
        query = SearchQuery(text=query_text)
        assert not query.has_boolean_operators(), (
            f"Incorrectly detected boolean operators in: {query_text}"
        )


@pytest.mark.asyncio
async def test_plain_multiterm_fts_enables_repository_relaxed_fallback(search_service, monkeypatch):
    """Plain multi-term FTS should let the repository render relaxed backend syntax."""
    calls: list[dict[str, Any]] = []

    now = datetime.now().astimezone()
    fallback_row = SearchIndexRow(
        project_id=1,
        id=1,
        type=SearchItemType.ENTITY.value,
        file_path="test/fallback.md",
        created_at=now,
        updated_at=now,
        permalink="test/fallback",
        metadata={"note_type": "note"},
        title="Fallback Match",
        score=1.0,
    )

    async def fake_search(**kwargs):
        calls.append(kwargs)
        return [fallback_row] if kwargs.get("allow_relaxed") else []

    monkeypatch.setattr(search_service.repository, "search", fake_search)

    results = await search_service.search(
        SearchQuery(text="fundraising venture capital", retrieval_mode=SearchRetrievalMode.FTS)
    )

    assert len(results) == 1
    assert len(calls) == 1
    assert calls[0]["search_text"] == "fundraising venture capital"
    assert calls[0]["allow_relaxed"] is True


@pytest.mark.asyncio
async def test_plain_cjk_multiterm_fts_enables_repository_relaxed_fallback(
    search_service, monkeypatch
):
    """Whitespace-separated CJK terms need backend prefix relaxed rendering."""
    calls: list[dict[str, Any]] = []

    now = datetime.now().astimezone()
    fallback_row = SearchIndexRow(
        project_id=1,
        id=1,
        type=SearchItemType.ENTITY.value,
        file_path="test/cjk-fallback.md",
        created_at=now,
        updated_at=now,
        permalink="test/cjk-fallback",
        metadata={"note_type": "note"},
        title="CJK Fallback Match",
        score=1.0,
    )

    async def fake_search(**kwargs):
        calls.append(kwargs)
        return [fallback_row] if kwargs.get("allow_relaxed") else []

    monkeypatch.setattr(search_service.repository, "search", fake_search)

    results = await search_service.search(
        SearchQuery(text="季度 报告", retrieval_mode=SearchRetrievalMode.FTS)
    )

    assert len(results) == 1
    assert len(calls) == 1
    assert calls[0]["search_text"] == "季度 报告"
    assert calls[0]["allow_relaxed"] is True


@pytest.mark.asyncio
async def test_no_relax_for_explicit_boolean_query(search_service, monkeypatch):
    """Explicit boolean query should remain strict and avoid fallback retries."""
    call_texts: list[str | None] = []

    async def fake_search(**kwargs):
        call_texts.append(kwargs.get("search_text"))
        return []

    monkeypatch.setattr(search_service.repository, "search", fake_search)

    await search_service.search(
        SearchQuery(text="term1 AND term2", retrieval_mode=SearchRetrievalMode.FTS)
    )

    assert call_texts == ["term1 AND term2"]


@pytest.mark.asyncio
async def test_no_relax_for_quoted_phrase_query(search_service, monkeypatch):
    """Quoted phrase query should remain strict and avoid fallback retries."""
    call_texts: list[str | None] = []

    async def fake_search(**kwargs):
        call_texts.append(kwargs.get("search_text"))
        return []

    monkeypatch.setattr(search_service.repository, "search", fake_search)

    await search_service.search(
        SearchQuery(text='"weekly standup"', retrieval_mode=SearchRetrievalMode.FTS)
    )

    assert call_texts == ['"weekly standup"']


@pytest.mark.asyncio
async def test_no_relax_for_two_term_query(search_service, monkeypatch):
    """Two-term queries should remain strict to avoid short-query false positives."""
    call_texts: list[str | None] = []

    async def fake_search(**kwargs):
        call_texts.append(kwargs.get("search_text"))
        return []

    monkeypatch.setattr(search_service.repository, "search", fake_search)

    await search_service.search(
        SearchQuery(text="new feature", retrieval_mode=SearchRetrievalMode.FTS)
    )

    assert call_texts == ["new feature"]


@pytest.mark.asyncio
async def test_no_relax_for_numeric_identifier_query(search_service, monkeypatch):
    """Queries with numeric identifiers should remain strict to avoid OR over-broadening."""
    call_texts: list[str | None] = []

    async def fake_search(**kwargs):
        call_texts.append(kwargs.get("search_text"))
        return []

    monkeypatch.setattr(search_service.repository, "search", fake_search)

    await search_service.search(
        SearchQuery(text="root note 1", retrieval_mode=SearchRetrievalMode.FTS)
    )

    assert call_texts == ["root note 1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("retrieval_mode", [SearchRetrievalMode.VECTOR, SearchRetrievalMode.HYBRID])
async def test_no_relax_for_vector_or_hybrid_modes(search_service, monkeypatch, retrieval_mode):
    """Vector and hybrid modes should never run the FTS fallback retry path."""
    call_texts: list[str | None] = []

    async def fake_search(**kwargs):
        call_texts.append(kwargs.get("search_text"))
        return []

    monkeypatch.setattr(search_service.repository, "search", fake_search)

    await search_service.search(
        SearchQuery(text="who are our competitors", retrieval_mode=retrieval_mode)
    )

    assert call_texts == ["who are our competitors"]


# Tests for frontmatter tag search functionality


@pytest.mark.asyncio
async def test_extract_entity_tags_list_format(search_service, session_maker):
    """Test tag extraction from list format in entity metadata."""
    from basic_memory.models import Entity

    entity = Entity(
        title="Test Entity",
        note_type="note",
        entity_metadata={"tags": ["business", "strategy", "planning"]},
        content_type="text/markdown",
        file_path="test/business-strategy.md",
        project_id=1,
    )

    tags = search_service._extract_entity_tags(entity)
    assert tags == ["business", "strategy", "planning"]


@pytest.mark.asyncio
async def test_extract_entity_tags_string_format(search_service, session_maker):
    """Test tag extraction from string format in entity metadata."""
    from basic_memory.models import Entity

    entity = Entity(
        title="Test Entity",
        note_type="note",
        entity_metadata={"tags": "['documentation', 'tools', 'best-practices']"},
        content_type="text/markdown",
        file_path="test/docs.md",
        project_id=1,
    )

    tags = search_service._extract_entity_tags(entity)
    assert tags == ["documentation", "tools", "best-practices"]


@pytest.mark.asyncio
async def test_extract_entity_tags_empty_list(search_service, session_maker):
    """Test tag extraction from empty list in entity metadata."""
    from basic_memory.models import Entity

    entity = Entity(
        title="Test Entity",
        note_type="note",
        entity_metadata={"tags": []},
        content_type="text/markdown",
        file_path="test/empty-tags.md",
        project_id=1,
    )

    tags = search_service._extract_entity_tags(entity)
    assert tags == []


@pytest.mark.asyncio
async def test_extract_entity_tags_empty_string(search_service, session_maker):
    """Test tag extraction from empty string in entity metadata."""
    from basic_memory.models import Entity

    entity = Entity(
        title="Test Entity",
        note_type="note",
        entity_metadata={"tags": "[]"},
        content_type="text/markdown",
        file_path="test/empty-string-tags.md",
        project_id=1,
    )

    tags = search_service._extract_entity_tags(entity)
    assert tags == []


@pytest.mark.asyncio
async def test_extract_entity_tags_no_metadata(search_service, session_maker):
    """Test tag extraction when entity has no metadata."""
    from basic_memory.models import Entity

    entity = Entity(
        title="Test Entity",
        note_type="note",
        entity_metadata=None,
        content_type="text/markdown",
        file_path="test/no-metadata.md",
        project_id=1,
    )

    tags = search_service._extract_entity_tags(entity)
    assert tags == []


@pytest.mark.asyncio
async def test_extract_entity_tags_no_tags_key(search_service, session_maker):
    """Test tag extraction when metadata exists but has no tags key."""
    from basic_memory.models import Entity

    entity = Entity(
        title="Test Entity",
        note_type="note",
        entity_metadata={"title": "Some Title", "type": "note"},
        content_type="text/markdown",
        file_path="test/no-tags-key.md",
        project_id=1,
    )

    tags = search_service._extract_entity_tags(entity)
    assert tags == []


@pytest.mark.asyncio
async def test_search_tag_prefix_maps_to_tags_filter(search_service, entity_service):
    """`tag:foo` prefix should translate to tags filter and return tagged entities."""
    from basic_memory.schemas import Entity as EntitySchema

    tagged_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Tagged Note Missing",
            directory="tags",
            note_type="note",
            content="# Tagged Note",
            entity_metadata={"tags": ["tier1", "alpha"]},
        )
    )

    await search_service.index_entity(tagged_entity)

    results = await search_service.search(SearchQuery(text="tag:tier1"))

    assert any(r.permalink == tagged_entity.permalink for r in results)


@pytest.mark.asyncio
async def test_search_tag_prefix_with_nonexistent_tag_returns_empty(search_service, entity_service):
    """`tag:missing` should return no results when tags do not match."""
    from basic_memory.schemas import Entity as EntitySchema

    tagged_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Tagged Note",
            directory="tags",
            note_type="note",
            content="# Tagged Note",
            entity_metadata={"tags": ["tier1", "alpha"]},
        )
    )

    await search_service.index_entity(tagged_entity)

    results = await search_service.search(SearchQuery(text="tag:missing"))

    assert not results


@pytest.mark.asyncio
async def test_search_tag_prefix_multiple_tags_requires_all(search_service, entity_service):
    """`tag:tier1,alpha` should match entities containing all listed tags."""
    from basic_memory.schemas import Entity as EntitySchema

    tagged_entity, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Multi Tagged Note",
            directory="tags/multi",
            note_type="note",
            content="# Tagged Note",
            entity_metadata={"tags": ["tier1", "alpha"]},
        )
    )

    await search_service.index_entity(tagged_entity)

    results = await search_service.search(SearchQuery(text="tag:tier1,alpha"))

    assert any(r.permalink == tagged_entity.permalink for r in results)


@pytest.mark.asyncio
async def test_search_by_frontmatter_tags(search_service, session_maker, test_project):
    """Test that entities can be found by searching for their frontmatter tags."""
    from basic_memory.repository import EntityRepository

    entity_repo = EntityRepository(project_id=test_project.id)

    # Create entity with tags
    from datetime import datetime

    entity_data = {
        "title": "Business Strategy Guide",
        "note_type": "note",
        "entity_metadata": {"tags": ["business", "strategy", "planning", "organization"]},
        "content_type": "text/markdown",
        "file_path": "guides/business-strategy.md",
        "permalink": "guides/business-strategy",
        "project_id": test_project.id,
        "created_at": datetime.now(),
        "updated_at": datetime.now(),
    }

    entity = await _create_entity(session_maker, entity_repo, entity_data)

    await search_service.index_entity(entity, content="")

    # Search for entities by tag
    results = await search_service.search(SearchQuery(text="business"))
    assert len(results) >= 1

    # Check that our entity is in the results
    entity_found = False
    for result in results:
        if result.title == "Business Strategy Guide":
            entity_found = True
            break
    assert entity_found, "Entity with 'business' tag should be found in search results"

    # Test searching by another tag
    results = await search_service.search(SearchQuery(text="planning"))
    assert len(results) >= 1

    entity_found = False
    for result in results:
        if result.title == "Business Strategy Guide":
            entity_found = True
            break
    assert entity_found, "Entity with 'planning' tag should be found in search results"


@pytest.mark.asyncio
async def test_search_by_frontmatter_tags_string_format(
    search_service, session_maker, test_project
):
    """Test that entities with string format tags can be found in search."""
    from basic_memory.repository import EntityRepository

    entity_repo = EntityRepository(project_id=test_project.id)

    # Create entity with tags in string format
    from datetime import datetime

    entity_data = {
        "title": "Documentation Guidelines",
        "note_type": "note",
        "entity_metadata": {"tags": "['documentation', 'tools', 'best-practices']"},
        "content_type": "text/markdown",
        "file_path": "guides/documentation.md",
        "permalink": "guides/documentation",
        "project_id": test_project.id,
        "created_at": datetime.now(),
        "updated_at": datetime.now(),
    }

    entity = await _create_entity(session_maker, entity_repo, entity_data)

    await search_service.index_entity(entity, content="")

    # Search for entities by tag
    results = await search_service.search(SearchQuery(text="documentation"))
    assert len(results) >= 1

    # Check that our entity is in the results
    entity_found = False
    for result in results:
        if result.title == "Documentation Guidelines":
            entity_found = True
            break
    assert entity_found, "Entity with 'documentation' tag should be found in search results"


@pytest.mark.asyncio
async def test_search_special_characters_in_title(search_service, session_maker, test_project):
    """Test that entities with special characters in titles can be searched without FTS5 syntax errors."""
    from basic_memory.repository import EntityRepository

    entity_repo = EntityRepository(project_id=test_project.id)

    # Create entities with special characters that could cause FTS5 syntax errors
    special_titles = [
        "Note with spaces",
        "Note-with-dashes",
        "Note_with_underscores",
        "Note (with parentheses)",  # This is the problematic one
        "Note & Symbols!",
        "Note [with brackets]",
        "Note {with braces}",
        'Note "with quotes"',
        "Note 'with apostrophes'",
    ]

    entities = []
    for i, title in enumerate(special_titles):
        from datetime import datetime

        entity_data = {
            "title": title,
            "note_type": "note",
            "entity_metadata": {"tags": ["special", "characters"]},
            "content_type": "text/markdown",
            "file_path": f"special/{title}.md",
            "permalink": f"special/note-{i}",
            "project_id": test_project.id,
            "created_at": datetime.now(),
            "updated_at": datetime.now(),
        }

        entity = await _create_entity(session_maker, entity_repo, entity_data)
        entities.append(entity)

    # Index all entities
    for entity in entities:
        await search_service.index_entity(entity, content="")

    # Test searching for each title - this should not cause FTS5 syntax errors
    for title in special_titles:
        results = await search_service.search(SearchQuery(title=title))

        # Should find the entity without throwing FTS5 syntax errors
        entity_found = False
        for result in results:
            if result.title == title:
                entity_found = True
                break

        assert entity_found, f"Entity with title '{title}' should be found in search results"


@pytest.mark.asyncio
async def test_search_title_with_parentheses_specific(search_service, session_maker, test_project):
    """Test searching specifically for title with parentheses to reproduce FTS5 error."""
    from basic_memory.repository import EntityRepository

    entity_repo = EntityRepository(project_id=test_project.id)

    # Create the problematic entity
    from datetime import datetime

    entity_data = {
        "title": "Note (with parentheses)",
        "note_type": "note",
        "entity_metadata": {"tags": ["test"]},
        "content_type": "text/markdown",
        "file_path": "special/Note (with parentheses).md",
        "permalink": "special/note-with-parentheses",
        "project_id": test_project.id,
        "created_at": datetime.now(),
        "updated_at": datetime.now(),
    }

    entity = await _create_entity(session_maker, entity_repo, entity_data)

    # Index the entity
    await search_service.index_entity(entity, content="")

    # Test searching for the title - this should not cause FTS5 syntax errors
    search_query = SearchQuery(title="Note (with parentheses)")
    results = await search_service.search(search_query)

    # Should find the entity without throwing FTS5 syntax errors
    assert len(results) >= 1
    assert any(result.title == "Note (with parentheses)" for result in results)


@pytest.mark.asyncio
async def test_search_title_via_repository_direct(search_service, session_maker, test_project):
    """Test searching via search repository directly to isolate the FTS5 error."""
    from basic_memory.repository import EntityRepository

    entity_repo = EntityRepository(project_id=test_project.id)

    # Create the problematic entity
    from datetime import datetime

    entity_data = {
        "title": "Note (with parentheses)",
        "note_type": "note",
        "entity_metadata": {"tags": ["test"]},
        "content_type": "text/markdown",
        "file_path": "special/Note (with parentheses).md",
        "permalink": "special/note-with-parentheses",
        "project_id": test_project.id,
        "created_at": datetime.now(),
        "updated_at": datetime.now(),
    }

    entity = await _create_entity(session_maker, entity_repo, entity_data)

    # Index the entity
    await search_service.index_entity(entity, content="")

    # Test searching via repository directly - this reproduces the error path
    results = await search_service.repository.search(
        title="Note (with parentheses)",
        limit=10,
        offset=0,
    )

    # Should find the entity without throwing FTS5 syntax errors
    assert len(results) >= 1
    assert any(result.title == "Note (with parentheses)" for result in results)


# Tests for duplicate observation permalink deduplication


@pytest.mark.asyncio
async def test_index_entity_with_duplicate_observations(
    search_service, session_maker, test_project
):
    """Test that indexing an entity with duplicate observations doesn't cause unique constraint violations.

    Two observations with the same category and content generate identical permalinks,
    which would violate the unique constraint on the search_index table.
    """
    from basic_memory.repository import EntityRepository, ObservationRepository
    from datetime import datetime

    entity_repo = EntityRepository(project_id=test_project.id)
    obs_repo = ObservationRepository(project_id=test_project.id)

    # Create entity
    entity_data = {
        "title": "Entity With Duplicate Observations",
        "note_type": "note",
        "entity_metadata": {},
        "content_type": "text/markdown",
        "file_path": "test/duplicate-obs.md",
        "permalink": "test/duplicate-obs",
        "project_id": test_project.id,
        "created_at": datetime.now(),
        "updated_at": datetime.now(),
    }

    entity = await _create_entity(session_maker, entity_repo, entity_data)

    # Create duplicate observations - same category and content
    duplicate_content = "This is a duplicated observation"
    await _create_observation(
        session_maker,
        obs_repo,
        {"entity_id": entity.id, "category": "note", "content": duplicate_content},
    )
    await _create_observation(
        session_maker,
        obs_repo,
        {"entity_id": entity.id, "category": "note", "content": duplicate_content},
    )

    # Reload entity with observations (get_by_permalink eagerly loads observations)
    entity = await _get_entity_by_permalink(session_maker, entity_repo, "test/duplicate-obs")
    assert entity is not None

    # Verify we have duplicate observations
    assert len(entity.observations) == 2
    assert entity.observations[0].permalink == entity.observations[1].permalink

    # This should not raise a unique constraint violation
    await search_service.index_entity(entity, content="")

    # Verify entity is searchable
    results = await search_service.search(SearchQuery(text="Duplicate Observations"))
    assert len(results) >= 1
    assert any(r.title == "Entity With Duplicate Observations" for r in results)


@pytest.mark.asyncio
async def test_index_entity_dedupes_observations_by_permalink(
    search_service, session_maker, test_project
):
    """Test that only unique observation permalinks are indexed.

    When an entity has observations with identical permalinks, only the first one
    should be indexed to avoid unique constraint violations.
    """
    from basic_memory.repository import EntityRepository, ObservationRepository
    from datetime import datetime

    entity_repo = EntityRepository(project_id=test_project.id)
    obs_repo = ObservationRepository(project_id=test_project.id)

    # Create entity
    entity_data = {
        "title": "Dedupe Test Entity",
        "note_type": "note",
        "entity_metadata": {},
        "content_type": "text/markdown",
        "file_path": "test/dedupe-test.md",
        "permalink": "test/dedupe-test",
        "project_id": test_project.id,
        "created_at": datetime.now(),
        "updated_at": datetime.now(),
    }

    entity = await _create_entity(session_maker, entity_repo, entity_data)

    # Create three observations: two duplicates and one unique
    duplicate_content = "Duplicate observation content"
    unique_content = "Unique observation content"

    await _create_observation(
        session_maker,
        obs_repo,
        {"entity_id": entity.id, "category": "note", "content": duplicate_content},
    )
    await _create_observation(
        session_maker,
        obs_repo,
        {"entity_id": entity.id, "category": "note", "content": duplicate_content},
    )
    await _create_observation(
        session_maker,
        obs_repo,
        {"entity_id": entity.id, "category": "note", "content": unique_content},
    )

    # Reload entity with observations (get_by_permalink eagerly loads observations)
    entity = await _get_entity_by_permalink(session_maker, entity_repo, "test/dedupe-test")
    assert entity is not None
    assert len(entity.observations) == 3

    # Index the entity
    await search_service.index_entity(entity, content="")

    # Search for the unique observation - should find it
    results = await search_service.search(SearchQuery(text="Unique observation"))
    assert len(results) >= 1

    # Search for duplicate observation - should find it (only one indexed)
    results = await search_service.search(SearchQuery(text="Duplicate observation"))
    assert len(results) >= 1


@pytest.mark.asyncio
async def test_index_entity_multiple_categories_same_content(
    search_service, session_maker, test_project
):
    """Test that observations with same content but different categories are not deduped.

    The permalink includes the category, so observations with different categories
    but same content should have different permalinks and both be indexed.
    """
    from basic_memory.repository import EntityRepository, ObservationRepository
    from datetime import datetime

    entity_repo = EntityRepository(project_id=test_project.id)
    obs_repo = ObservationRepository(project_id=test_project.id)

    # Create entity
    entity_data = {
        "title": "Multi Category Entity",
        "note_type": "note",
        "entity_metadata": {},
        "content_type": "text/markdown",
        "file_path": "test/multi-category.md",
        "permalink": "test/multi-category",
        "project_id": test_project.id,
        "created_at": datetime.now(),
        "updated_at": datetime.now(),
    }

    entity = await _create_entity(session_maker, entity_repo, entity_data)

    # Create observations with same content but different categories
    shared_content = "Shared content across categories"
    await _create_observation(
        session_maker,
        obs_repo,
        {"entity_id": entity.id, "category": "tech", "content": shared_content},
    )
    await _create_observation(
        session_maker,
        obs_repo,
        {"entity_id": entity.id, "category": "design", "content": shared_content},
    )

    # Reload entity with observations (get_by_permalink eagerly loads observations)
    entity = await _get_entity_by_permalink(session_maker, entity_repo, "test/multi-category")
    assert entity is not None
    assert len(entity.observations) == 2

    # Verify permalinks are different due to different categories
    permalinks = {obs.permalink for obs in entity.observations}
    assert len(permalinks) == 2  # Should be 2 unique permalinks

    # Index the entity - both should be indexed since permalinks differ
    await search_service.index_entity(entity, content="")

    # Search for the shared content - should find both observations
    results = await search_service.search(SearchQuery(text="Shared content"))
    assert len(results) >= 2


@pytest.mark.asyncio
async def test_index_entity_long_observations_shared_prefix_both_searchable(
    search_service, session_maker, test_project
):
    """Regression test for issue #909: truncated permalink collisions drop observations.

    Observation permalinks truncate content to 200 chars (PostgreSQL btree limit),
    so two distinct observations of the same category sharing a 200-char prefix
    collided on the same synthetic permalink and the second was silently skipped
    during indexing. Both must be independently searchable.
    """
    from basic_memory.repository import EntityRepository, ObservationRepository
    from datetime import datetime

    entity_repo = EntityRepository(project_id=test_project.id)
    obs_repo = ObservationRepository(project_id=test_project.id)

    entity_data = {
        "title": "Long Observation Collision Entity",
        "note_type": "note",
        "entity_metadata": {},
        "content_type": "text/markdown",
        "file_path": "test/long-obs-collision.md",
        "permalink": "test/long-obs-collision",
        "project_id": test_project.id,
        "created_at": datetime.now(),
        "updated_at": datetime.now(),
    }
    entity = await _create_entity(session_maker, entity_repo, entity_data)

    # Identical for the first 210 chars (beyond the 200-char truncation point),
    # differing only in the trailing unique marker
    shared_prefix = "x" * 210
    await _create_observation(
        session_maker,
        obs_repo,
        {
            "entity_id": entity.id,
            "category": "note",
            "content": f"{shared_prefix} ALPHA_UNIQUE_MARKER",
        },
    )
    await _create_observation(
        session_maker,
        obs_repo,
        {
            "entity_id": entity.id,
            "category": "note",
            "content": f"{shared_prefix} BETA_UNIQUE_MARKER",
        },
    )

    # Reload entity with observations (get_by_permalink eagerly loads observations)
    entity = await _get_entity_by_permalink(session_maker, entity_repo, "test/long-obs-collision")
    assert entity is not None
    assert len(entity.observations) == 2

    # Distinct content must produce distinct permalinks despite the shared prefix
    permalinks = {obs.permalink for obs in entity.observations}
    assert len(permalinks) == 2

    await search_service.index_entity(entity, content="")

    # The second observation must be findable by its own unique marker
    results = await search_service.search(
        SearchQuery(text="BETA_UNIQUE_MARKER", entity_types=[SearchItemType.OBSERVATION])
    )
    assert any("BETA_UNIQUE_MARKER" in (r.content_snippet or "") for r in results)

    # The first observation must remain findable as well
    results = await search_service.search(
        SearchQuery(text="ALPHA_UNIQUE_MARKER", entity_types=[SearchItemType.OBSERVATION])
    )
    assert any("ALPHA_UNIQUE_MARKER" in (r.content_snippet or "") for r in results)


# Tests for NUL byte stripping


def test_strip_nul_removes_nul_bytes():
    """_strip_nul removes \\x00 from strings."""
    assert _strip_nul("hello\x00world") == "helloworld"
    assert _strip_nul("\x00\x00\x00") == ""
    assert _strip_nul("clean string") == "clean string"


@pytest.mark.asyncio
async def test_index_entity_markdown_strips_nul_bytes(search_service, session_maker, test_project):
    """Content with NUL bytes should be stripped before indexing.

    rclone preallocation on virtual filesystems (e.g. Google Drive File Stream)
    can pad files with \\x00 bytes, causing PostgreSQL CharacterNotInRepertoireError.

    Note: NUL bytes arrive via file content read from disk, not from the database.
    Postgres rejects \\x00 in text columns at the ORM level, so we only test
    the content path (passed to index_entity) rather than observation creation.
    """
    from basic_memory.repository import EntityRepository
    from basic_memory.repository.search_repository import SearchRepository

    entity_repo = EntityRepository(project_id=test_project.id)

    entity_data = {
        "title": "NUL Test Entity",
        "note_type": "note",
        "entity_metadata": {},
        "content_type": "text/markdown",
        "file_path": "test/nul-test.md",
        "permalink": "test/nul-test",
        "project_id": test_project.id,
        "created_at": datetime.now(),
        "updated_at": datetime.now(),
    }
    entity = await _create_entity(session_maker, entity_repo, entity_data)
    entity = await _get_entity_by_permalink(session_maker, entity_repo, "test/nul-test")
    assert entity is not None

    # Index with NUL-containing content (simulates rclone-preallocated file)
    nul_content = "# NUL Test\x00\x00\nSome content\x00here"
    await search_service.index_entity(entity, content=nul_content)

    # Verify no NUL bytes in stored search index rows
    search_repo: SearchRepository = search_service.repository
    results = await search_repo.search(permalink_match="test/nul-test*")
    for row in results:
        if row.content_snippet:
            assert "\x00" not in row.content_snippet, (
                f"NUL found in content_snippet for {row.permalink}"
            )


@pytest.mark.asyncio
async def test_purge_stale_search_rows_removes_db_orphaned_rows(
    search_service,
    session_maker,
    test_graph,
    test_project,
    project_repository,
    tmp_path,
):
    """The reconciliation sweep removes DB-only graph divergence without crossing projects."""
    from basic_memory.repository.search_repository_base import purge_stale_search_index_rows

    async with db.scoped_session(session_maker) as session:
        indexed_rows = (
            (
                await session.execute(
                    text(
                        "SELECT id, type, permalink, entity_id FROM search_index "
                        "WHERE project_id = :project_id ORDER BY type, id"
                    ),
                    {"project_id": test_project.id},
                )
            )
            .mappings()
            .all()
        )

        orphaned_observation = next(
            row for row in indexed_rows if row["type"] == SearchItemType.OBSERVATION.value
        )
        orphaned_relation = next(
            row for row in indexed_rows if row["type"] == SearchItemType.RELATION.value
        )
        surviving_rows = [
            next(row for row in indexed_rows if row["type"] == SearchItemType.ENTITY.value),
            next(
                row
                for row in indexed_rows
                if row["type"] == SearchItemType.OBSERVATION.value
                and row["id"] != orphaned_observation["id"]
            ),
            next(
                row
                for row in indexed_rows
                if row["type"] == SearchItemType.RELATION.value
                and row["id"] != orphaned_relation["id"]
            ),
        ]

        other_project = await project_repository.create(
            session,
            {
                "name": "search-purge-isolation",
                "description": "Project isolation for stale search reconciliation",
                "path": str(tmp_path / "search-purge-isolation"),
                "is_active": True,
                "is_default": False,
            },
        )
        other_project_id = other_project.id
        isolated_search_row_id = 9_000_001
        await session.execute(
            text(
                "INSERT INTO search_index "
                "(id, title, content_stems, content_snippet, permalink, file_path, "
                "type, entity_id, project_id) "
                "VALUES (:id, 'isolation canary', 'isolation canary', 'isolation canary', "
                "'isolation-canary', 'isolation-canary.md', 'observation', "
                ":entity_id, :project_id)"
            ),
            {
                "id": isolated_search_row_id,
                "entity_id": surviving_rows[0]["entity_id"],
                "project_id": other_project_id,
            },
        )
        await session.execute(
            text("DELETE FROM observation WHERE project_id = :project_id AND id = :row_id"),
            {"project_id": test_project.id, "row_id": orphaned_observation["id"]},
        )
        await session.execute(
            text("DELETE FROM relation WHERE project_id = :project_id AND id = :row_id"),
            {"project_id": test_project.id, "row_id": orphaned_relation["id"]},
        )

    purged = await purge_stale_search_index_rows(session_maker, test_project.id)

    assert purged == 2
    assert not await search_service.search(SearchQuery(permalink=orphaned_observation["permalink"]))
    assert not await search_service.search(SearchQuery(permalink=orphaned_relation["permalink"]))
    for surviving_row in surviving_rows:
        results = await search_service.search(SearchQuery(permalink=surviving_row["permalink"]))
        assert {(result.type, result.id) for result in results} == {
            (surviving_row["type"], surviving_row["id"])
        }

    async with db.scoped_session(session_maker) as session:
        isolated_row_count = await session.scalar(
            text(
                "SELECT COUNT(*) FROM search_index WHERE project_id = :project_id AND id = :row_id"
            ),
            {"project_id": other_project_id, "row_id": isolated_search_row_id},
        )
    assert isolated_row_count == 1


@pytest.mark.asyncio
async def test_purge_stale_search_rows_purges_deleted_text_when_rows_removed(
    search_service, monkeypatch
):
    """A sweep that deleted stale FTS rows ends with a deleted-text purge (#2405)."""
    calls: list[str] = []

    async def _purge_stale_search_rows() -> int:
        calls.append("sweep")
        return 3

    async def _delete_stale_vector_rows() -> None:
        return None

    async def _purge_deleted_text() -> None:
        calls.append("purge")

    monkeypatch.setattr(
        search_service.repository, "purge_stale_search_rows", _purge_stale_search_rows
    )
    # raising=False: delete_stale_vector_rows is SQLite-only; on Postgres this
    # just attaches an unused attribute (same pattern as test_reindex_vectors).
    monkeypatch.setattr(
        search_service.repository,
        "delete_stale_vector_rows",
        _delete_stale_vector_rows,
        raising=False,
    )
    monkeypatch.setattr(search_service.repository, "purge_deleted_text", _purge_deleted_text)

    await search_service._purge_stale_search_rows()

    assert calls == ["sweep", "purge"]


@pytest.mark.asyncio
async def test_purge_stale_search_rows_skips_purge_when_nothing_removed(
    search_service, monkeypatch
):
    """A sweep that removed no rows skips the full-index merge (#2405)."""
    calls: list[str] = []

    async def _purge_stale_search_rows() -> int:
        calls.append("sweep")
        return 0

    async def _delete_stale_vector_rows() -> None:
        return None

    async def _purge_deleted_text() -> None:
        calls.append("purge")

    monkeypatch.setattr(
        search_service.repository, "purge_stale_search_rows", _purge_stale_search_rows
    )
    monkeypatch.setattr(
        search_service.repository,
        "delete_stale_vector_rows",
        _delete_stale_vector_rows,
        raising=False,
    )
    monkeypatch.setattr(search_service.repository, "purge_deleted_text", _purge_deleted_text)

    await search_service._purge_stale_search_rows()

    assert calls == ["sweep"]


@pytest.mark.asyncio
async def test_reindex_all_purges_deleted_text_after_clearing_project_rows(
    search_service, monkeypatch
):
    """A full rebuild purges deleted text after deleting the project's FTS rows (#2405)."""
    calls: list[str] = []

    async def _delete_project_search_rows() -> None:
        calls.append("delete")

    async def _purge_deleted_text() -> None:
        calls.append("purge")

    monkeypatch.setattr(
        search_service.repository, "delete_project_search_rows", _delete_project_search_rows
    )
    monkeypatch.setattr(search_service.repository, "purge_deleted_text", _purge_deleted_text)

    await search_service.reindex_all()

    assert calls == ["delete", "purge"]


@pytest.mark.asyncio
async def test_reindex_vectors(search_service, session_maker, test_project, monkeypatch):
    """Test that reindex_vectors processes all entities and reports stats."""
    from basic_memory.repository import EntityRepository
    from basic_memory.runtime.vector_sync import VectorSyncBatchResult
    from datetime import datetime

    entity_repo = EntityRepository(project_id=test_project.id)

    # Test fixtures disable semantic search, and delete_stale_vector_rows is the one call
    # in this flow that requires the semantic stack — stub it so the test exercises the
    # reindex wiring (id collection, batch call, stats mapping) without embeddings.
    # raising=False: the method is SQLite-only; the Postgres purge path never calls it,
    # so on Postgres this just attaches an unused attribute.
    async def _noop_delete_stale_vector_rows() -> None:
        return None

    monkeypatch.setattr(
        search_service.repository,
        "delete_stale_vector_rows",
        _noop_delete_stale_vector_rows,
        raising=False,
    )

    # Create some entities
    created_entity_ids: list[int] = []
    for i in range(3):
        entity = await _create_entity(
            session_maker,
            entity_repo,
            {
                "title": f"Vector Test Entity {i}",
                "note_type": "note",
                "entity_metadata": {},
                "content_type": "text/markdown",
                "file_path": f"test/vector-test-{i}.md",
                "permalink": f"test/vector-test-{i}",
                "project_id": test_project.id,
                "created_at": datetime.now(),
                "updated_at": datetime.now(),
            },
        )
        created_entity_ids.append(entity.id)
        await search_service.index_entity(entity, content=f"Content for entity {i}")

    async def _stub_sync_entity_vectors_batch(entity_ids: list[int], progress_callback=None):
        assert entity_ids == created_entity_ids
        if progress_callback:
            for i, entity_id in enumerate(entity_ids):
                progress_callback(entity_id, i + 1, len(entity_ids))
        return VectorSyncBatchResult(
            entities_total=len(entity_ids),
            entities_synced=len(entity_ids),
            entities_failed=0,
            failed_entity_ids=(),
            embedding_jobs_total=9,
            embed_seconds_total=1.2,
            write_seconds_total=0.4,
        )

    monkeypatch.setattr(
        search_service.repository,
        "sync_entity_vectors_batch",
        _stub_sync_entity_vectors_batch,
    )

    # Track progress calls
    progress_calls = []

    def on_progress(entity_id, index, total):
        progress_calls.append((entity_id, index, total))

    stats = await search_service.reindex_vectors(progress_callback=on_progress)

    # Should have processed at least 3 entities
    assert stats["total_entities"] >= 3
    # embedded + errors should equal total
    assert stats["embedded"] + stats["errors"] == stats["total_entities"]
    # Should have gotten progress callbacks
    assert len(progress_calls) == stats["total_entities"]
    # Progress indices should be sequential
    for i, (_, index, total) in enumerate(progress_calls):
        assert index == i + 1
        assert total == stats["total_entities"]


@pytest.mark.asyncio
async def test_reindex_vectors_no_callback(
    search_service, session_maker, test_project, monkeypatch
):
    """Test reindex_vectors works without a progress callback."""
    from basic_memory.repository import EntityRepository
    from basic_memory.runtime.vector_sync import VectorSyncBatchResult
    from datetime import datetime

    entity_repo = EntityRepository(project_id=test_project.id)

    # Test fixtures disable semantic search, and delete_stale_vector_rows is the one call
    # in this flow that requires the semantic stack — stub it so the test exercises the
    # reindex wiring without embeddings.
    # raising=False: the method is SQLite-only; the Postgres purge path never calls it,
    # so on Postgres this just attaches an unused attribute.
    async def _noop_delete_stale_vector_rows() -> None:
        return None

    monkeypatch.setattr(
        search_service.repository,
        "delete_stale_vector_rows",
        _noop_delete_stale_vector_rows,
        raising=False,
    )

    entity = await _create_entity(
        session_maker,
        entity_repo,
        {
            "title": "No Callback Entity",
            "note_type": "note",
            "entity_metadata": {},
            "content_type": "text/markdown",
            "file_path": "test/no-callback.md",
            "permalink": "test/no-callback",
            "project_id": test_project.id,
            "created_at": datetime.now(),
            "updated_at": datetime.now(),
        },
    )
    await search_service.index_entity(entity, content="Test content")

    async def _stub_sync_entity_vectors_batch(entity_ids: list[int], progress_callback=None):
        assert progress_callback is None
        return VectorSyncBatchResult(
            entities_total=len(entity_ids),
            entities_synced=len(entity_ids),
            entities_failed=0,
            failed_entity_ids=(),
            embedding_jobs_total=3,
            embed_seconds_total=0.5,
            write_seconds_total=0.1,
        )

    monkeypatch.setattr(
        search_service.repository,
        "sync_entity_vectors_batch",
        _stub_sync_entity_vectors_batch,
    )

    stats = await search_service.reindex_vectors()
    assert stats["total_entities"] >= 1
    assert stats["embedded"] + stats["errors"] == stats["total_entities"]


@pytest.mark.asyncio
async def test_reindex_all_preserves_sibling_project_search_rows(
    search_service,
    session_maker,
    project_repository,
    app_config,
    tmp_path,
):
    """Regression: a per-project reindex must not destroy sibling projects' rows.

    The historical implementation dropped the shared search_index table, wiping
    every project in the database — and on Postgres nothing outside migrations
    recreates that table, so search stayed broken until manual repair.
    """
    async with db.scoped_session(session_maker) as session:
        sibling_project = await project_repository.create(
            session,
            {
                "name": "sibling-project",
                "description": "Second project sharing the same database",
                "path": str(tmp_path / "sibling"),
                "is_active": True,
                "is_default": False,
            },
        )

    sibling_repository = create_search_repository(
        session_maker,
        project_id=sibling_project.id,
        app_config=app_config,
    )
    now = datetime.now(timezone.utc)
    await sibling_repository.index_item(
        SearchIndexRow(
            project_id=sibling_project.id,
            id=77001,
            type="entity",
            title="Sibling Note",
            content_stems="sibling searchable content",
            content_snippet="sibling searchable content",
            permalink="sibling/sibling-note",
            file_path="sibling/sibling_note.md",
            created_at=now,
            updated_at=now,
        )
    )

    # A row in the reindexed project with no backing entity: the rebuild starts
    # from the entity table, so this row must be gone afterwards.
    await search_service.repository.index_item(
        SearchIndexRow(
            project_id=search_service.repository.project_id,
            id=77002,
            type="entity",
            title="Stale Row",
            content_stems="stalemarker content",
            content_snippet="stalemarker content",
            permalink="test/stale-row",
            file_path="test/stale_row.md",
            created_at=now,
            updated_at=now,
        )
    )

    await search_service.reindex_all()

    sibling_results = await sibling_repository.search(search_text="sibling")
    assert [row.permalink for row in sibling_results] == ["sibling/sibling-note"]

    own_results = await search_service.repository.search(search_text="stalemarker")
    assert own_results == []


@pytest.mark.asyncio
async def test_note_whose_relation_spells_an_observation_address_indexes_both(
    search_service,
    entity_repository,
    session_maker,
    test_project,
):
    """The #1437 reproduction, indexed end to end from one note's own markdown.

    A note containing

        - [decision] redis
        - observations [[decision/redis]]

    gives its observation and its relation the identical permalink, because a relation's
    address is `from/type/to` and the type is the author's text. On `main` this raised an
    IntegrityError on Postgres -- the upsert overwrote the observation row and broke the
    FTS-chunk foreign key still pointing at it -- while SQLite kept both under one address
    with no way to tell them apart.
    """
    from basic_memory.models.knowledge import Entity, Observation, Relation

    now = datetime.now(timezone.utc)
    async with db.scoped_session(session_maker) as session:
        entity = Entity(
            project_id=test_project.id,
            title="Redis Decision",
            note_type="note",
            permalink="test/redis-decision",
            file_path="test/redis_decision.md",
            content_type="text/markdown",
            created_at=now,
            updated_at=now,
        )
        session.add(entity)
        await session.flush()
        session.add(
            Observation(
                project_id=test_project.id,
                entity_id=entity.id,
                category="decision",
                content="redis",
            )
        )
        session.add(
            Relation(
                project_id=test_project.id,
                from_id=entity.id,
                to_id=None,
                to_name="decision/redis",
                relation_type="observations",
            )
        )
        await session.flush()

    async with db.scoped_session(session_maker) as session:
        entity = await entity_repository.get_by_permalink(session, "test/redis-decision")
    assert entity is not None

    shared_address = entity.observations[0].permalink
    assert entity.outgoing_relations[0].permalink == shared_address, (
        "the reproduction requires the two permalinks to actually collide"
    )

    await search_service.index_entity_markdown(entity, content="We chose redis.")

    results = await search_service.search(SearchQuery(permalink=shared_address))
    assert sorted(row.type for row in results) == [
        SearchItemType.OBSERVATION.value,
        SearchItemType.RELATION.value,
    ]


@pytest.mark.asyncio
async def test_vector_sync_skips_entities_when_the_vector_runtime_is_unavailable(
    search_service, full_entity
):
    """A keyword-only host (#711) indexes and writes without vectors instead of failing.

    init_search_index() turns semantic retrieval off on a repository whose host cannot
    load sqlite-vec; project indexing and write follow-ups still call vector sync, which
    must report the entities as skipped rather than raise.
    """
    # Injected: the state init_search_index() leaves when sqlite-vec cannot load.
    search_service.repository._semantic_enabled = False

    batch = await search_service.sync_entity_vectors_batch([full_entity.id])
    single = await search_service.sync_entity_vectors(full_entity.id)

    assert (batch.entities_total, batch.entities_skipped, batch.entities_failed) == (1, 1, 0)
    assert (single.entities_total, single.entities_skipped, single.entities_failed) == (1, 1, 0)


@pytest.mark.asyncio
async def test_reindex_vectors_is_a_noop_when_the_vector_runtime_is_unavailable(
    search_service, full_entity
):
    """`bm reindex --embeddings` on a keyword-only host (#711) reports every entity as
    skipped instead of failing while opening vector tables it cannot load."""
    # Injected: the state init_search_index() leaves when sqlite-vec cannot load.
    search_service.repository._semantic_enabled = False

    stats = await search_service.reindex_vectors()

    assert stats["embedded"] == 0
    assert stats["errors"] == 0
    assert stats["skipped"] == stats["total_entities"] >= 1


@pytest.mark.asyncio
async def test_index_entity_markdown_preserves_metadata_stems_on_long_notes(
    search_service, session_maker, test_project
):
    """Metadata stems (permalink, file_path, tags) must precede body content before truncation."""
    from basic_memory.repository import EntityRepository
    from basic_memory.services.search_service import MAX_CONTENT_STEMS_SIZE

    entity_repo = EntityRepository(project_id=test_project.id)
    now = datetime.now(timezone.utc)
    entity = await _create_entity(
        session_maker,
        entity_repo,
        {
            "title": "Long Spec",
            "note_type": "note",
            "entity_metadata": {"tags": ["unique_tag_token"]},
            "content_type": "text/markdown",
            "file_path": "docs/unique_folder_token/long-spec.md",
            "permalink": "specs/unique_permalink_token",
            "project_id": test_project.id,
            "created_at": now,
            "updated_at": now,
        },
    )
    entity = await _get_entity_by_permalink(
        session_maker, entity_repo, "specs/unique_permalink_token"
    )
    assert entity is not None

    long_body = ("bodyword " * 800) + "TAIL_BODY_TOKEN"
    assert len(long_body) > MAX_CONTENT_STEMS_SIZE

    await search_service.index_entity_markdown(entity, content=long_body)

    async with db.scoped_session(session_maker) as session:
        stored_stems = await session.scalar(
            text(
                "SELECT content_stems FROM search_index "
                "WHERE project_id = :project_id AND id = :entity_id AND type = :row_type"
            ),
            {
                "project_id": test_project.id,
                "entity_id": entity.id,
                "row_type": SearchItemType.ENTITY.value,
            },
        )

    assert stored_stems is not None
    assert len(stored_stems) == MAX_CONTENT_STEMS_SIZE
    assert "specs/unique_permalink_token" in stored_stems
    assert "docs/unique_folder_token/long-spec.md" in stored_stems
    assert "unique_tag_token" in stored_stems
    assert "TAIL_BODY_TOKEN" not in stored_stems

    for token in ("unique_permalink_token", "unique_folder_token", "unique_tag_token"):
        results = await search_service.search(SearchQuery(text=token))
        assert any(r.permalink == "specs/unique_permalink_token" for r in results)


async def test_handle_delete_removes_relation_rows_after_target_entity_is_deleted(
    search_service,
    entity_repository,
    session_maker,
    test_project,
):
    """Deleting a target entity first must not leave orphaned relation rows in search_index.

    When entity A is deleted before entity B, Relation.to_id is set to NULL via
    ON DELETE SET NULL, changing Relation.permalink from `from/type/to_permalink`
    to `from/type/to_name`. Deleting B's search rows by entity_id removes the
    original relation row even after that permalink drift, without touching sibling
    entities.
    """
    from basic_memory.models.knowledge import Entity, Relation

    now = datetime.now(timezone.utc)
    async with db.scoped_session(session_maker) as session:
        target = Entity(
            project_id=test_project.id,
            title="Target Note",
            note_type="note",
            permalink="folder/target-note",
            file_path="folder/target-note.md",
            content_type="text/markdown",
            created_at=now,
            updated_at=now,
        )
        source = Entity(
            project_id=test_project.id,
            title="Source Note",
            note_type="note",
            permalink="folder/source-note",
            file_path="folder/source-note.md",
            content_type="text/markdown",
            created_at=now,
            updated_at=now,
        )
        sibling = Entity(
            project_id=test_project.id,
            title="Sibling Note",
            note_type="note",
            permalink="folder/sibling-note",
            file_path="folder/sibling-note.md",
            content_type="text/markdown",
            created_at=now,
            updated_at=now,
        )
        session.add_all([target, source, sibling])
        await session.flush()
        session.add(
            Relation(
                project_id=test_project.id,
                from_id=source.id,
                to_id=target.id,
                to_name="Target Note",
                relation_type="relates_to",
            )
        )
        await session.flush()
        target_id, source_id, sibling_id = target.id, source.id, sibling.id

    async with db.scoped_session(session_maker) as session:
        target_loaded = await entity_repository.get_by_permalink(session, "folder/target-note")
        source_loaded = await entity_repository.get_by_permalink(session, "folder/source-note")
        sibling_loaded = await entity_repository.get_by_permalink(session, "folder/sibling-note")
    assert target_loaded is not None
    assert source_loaded is not None
    assert sibling_loaded is not None

    await search_service.index_entity_markdown(target_loaded, content="Target body")
    await search_service.index_entity_markdown(source_loaded, content="Source body")
    await search_service.index_entity_markdown(sibling_loaded, content="Sibling body")

    indexed_rows = await search_service.repository.get_entity_search_rows(source_id)
    assert any(row.type == SearchItemType.RELATION.value for row in indexed_rows)

    # Delete target first: ON DELETE SET NULL clears source's relation.to_id.
    async with db.scoped_session(session_maker) as session:
        await entity_repository.delete(session, target_id)
    await search_service.handle_delete(target_loaded)

    # Reload source after target deletion so its relation.to_entity is None.
    async with db.scoped_session(session_maker) as session:
        source_after_target_delete = await entity_repository.get_by_permalink(
            session, "folder/source-note"
        )
        assert source_after_target_delete is not None
        assert source_after_target_delete.outgoing_relations[0].to_entity is None
        await entity_repository.delete(session, source_id)

    await search_service.handle_delete(source_after_target_delete)

    assert await search_service.repository.get_entity_search_rows(source_id) == []
    sibling_rows = await search_service.repository.get_entity_search_rows(sibling_id)
    assert [row.id for row in sibling_rows] == [sibling_id]
