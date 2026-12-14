"""Tests for v2 search router endpoints."""

from datetime import datetime, timezone

import asyncpg
import pytest
from httpx import AsyncClient
from sqlalchemy.exc import DBAPIError
from pathlib import Path

from basic_memory import db
from basic_memory.api.v2.utils import SEARCH_TIMEOUT_DETAIL
from basic_memory.deps.services import get_search_service_v2_external
from basic_memory.models import Project
from basic_memory.repository.search_index_row import SearchIndexRow
from basic_memory.repository.semantic_errors import (
    RerankProviderContractError,
    RerankTransientError,
    SemanticEmbeddingTransientError,
    SemanticDependenciesMissingError,
    SemanticSearchDisabledError,
)
from basic_memory.services.scoped_search_service import ScopedSearchService


async def create_test_entity(
    test_project, entity_data, entity_repository, search_service, file_service
):
    """Helper to create an entity with file and index it."""
    # Create file
    test_content = f"# {entity_data['title']}\n\nTest content"
    file_path = Path(test_project.path) / entity_data["file_path"]
    file_path.parent.mkdir(parents=True, exist_ok=True)
    await file_service.write_file(file_path, test_content)

    # Create entity
    async with db.scoped_session(search_service.session_maker) as session:
        entity = await entity_repository.create(session, entity_data)

    # Index for search
    await search_service.index_entity(entity)

    return entity


@pytest.mark.asyncio
async def test_search_entities(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_repository,
    search_service,
    file_service,
):
    """Test searching for entities."""
    # Create a test entity
    entity_data = {
        "title": "Searchable Entity",
        "note_type": "note",
        "content_type": "text/markdown",
        "file_path": "searchable.md",
        "checksum": "search123",
    }
    await create_test_entity(
        test_project, entity_data, entity_repository, search_service, file_service
    )

    # Search for the entity
    response = await client.request(
        "QUERY", f"{v2_project_url}/search/", json={"text": "Searchable"}
    )

    assert response.status_code == 200
    data = response.json()

    # Verify response structure
    assert "results" in data
    assert "current_page" in data
    assert "page_size" in data


@pytest.mark.asyncio
async def test_search_is_query_only_and_advertises_media_type(
    client: AsyncClient,
    app,
    v2_project_url: str,
):
    """QUERY is the only search method; OpenAPI cannot describe it, so it is unlisted."""
    response = await client.request(
        "QUERY",
        f"{v2_project_url}/search/",
        json={"text": "safe search"},
    )
    posted = await client.post(f"{v2_project_url}/search/", json={"text": "safe search"})

    assert response.status_code == 200
    assert response.headers["Accept-Query"] == "application/json"
    assert posted.status_code == 405
    assert "/v2/projects/{project_id}/search/" not in app.openapi()["paths"]


@pytest.mark.asyncio
async def test_search_rejects_text_over_length_cap(client: AsyncClient, v2_project_url: str):
    """Oversized hosted queries fail validation instead of reaching the phrase parser."""
    response = await client.request(
        "QUERY",
        f"{v2_project_url}/search/",
        json={"text": '"a" ' * 1_001},
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_search_with_pagination(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_repository,
    search_service,
    file_service,
):
    """Test search with pagination parameters."""
    # Create multiple test entities
    for i in range(5):
        entity_data = {
            "title": f"Search Entity {i}",
            "note_type": "note",
            "content_type": "text/markdown",
            "file_path": f"search_{i}.md",
            "checksum": f"searchsum{i}",
        }
        await create_test_entity(
            test_project, entity_data, entity_repository, search_service, file_service
        )

    # Search with pagination
    response = await client.request(
        "QUERY",
        f"{v2_project_url}/search/",
        json={"text": "Search Entity"},
        params={"page": 1, "page_size": 3},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["current_page"] == 1
    assert data["page_size"] == 3
    # Page one proves three rows; the probe row proves there is a next page.
    assert data["total"] == 3
    assert data["total_is_exact"] is False
    assert data["has_more"] is True

    response = await client.request(
        "QUERY",
        f"{v2_project_url}/search/",
        json={"text": "Search Entity"},
        params={"page": 2, "page_size": 3},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["current_page"] == 2
    assert data["page_size"] == 3
    assert data["total"] == 5
    assert data["total_is_exact"] is False
    assert data["has_more"] is False
    assert len(data["results"]) == 2


@pytest.mark.asyncio
async def test_search_with_item_type_filter_returns_total(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_repository,
    search_service,
    file_service,
):
    """Metadata-only graph searches page the same way as text searches."""
    for i in range(5):
        entity_data = {
            "title": f"Structured Entity {i}",
            "note_type": "note",
            "content_type": "text/markdown",
            "file_path": f"structured_{i}.md",
            "checksum": f"structuredsum{i}",
        }
        await create_test_entity(
            test_project, entity_data, entity_repository, search_service, file_service
        )

    response = await client.request(
        "QUERY",
        f"{v2_project_url}/search/",
        json={"entity_types": ["entity"]},
        params={"page": 1, "page_size": 3},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 3
    assert data["total_is_exact"] is False
    assert data["has_more"] is True
    assert len(data["results"]) == 3


@pytest.mark.asyncio
async def test_search_by_permalink(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_repository,
    search_service,
    file_service,
):
    """Test searching by permalink."""
    # Create a test entity with permalink
    entity_data = {
        "title": "Permalink Search",
        "note_type": "note",
        "content_type": "text/markdown",
        "file_path": "permalink_search.md",
        "checksum": "perm123",
        "permalink": "permalink-search",
    }
    await create_test_entity(
        test_project, entity_data, entity_repository, search_service, file_service
    )

    # Search by permalink
    response = await client.request(
        "QUERY", f"{v2_project_url}/search/", json={"permalink": "permalink-search"}
    )

    assert response.status_code == 200
    data = response.json()
    assert "results" in data


@pytest.mark.asyncio
async def test_search_by_title(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_repository,
    search_service,
    file_service,
):
    """Test searching by title."""
    # Create a test entity
    entity_data = {
        "title": "Unique Title For Search",
        "note_type": "note",
        "content_type": "text/markdown",
        "file_path": "unique_title.md",
        "checksum": "title123",
    }
    await create_test_entity(
        test_project, entity_data, entity_repository, search_service, file_service
    )

    # Search by title
    response = await client.request(
        "QUERY", f"{v2_project_url}/search/", json={"title": "Unique Title"}
    )

    assert response.status_code == 200
    data = response.json()
    assert "results" in data


@pytest.mark.asyncio
async def test_search_with_type_filter(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_repository,
    search_service,
    file_service,
):
    """Test searching with entity type filter."""
    # Create test entities of different types
    for note_type in ["note", "document"]:
        entity_data = {
            "title": f"Type {note_type}",
            "note_type": note_type,
            "content_type": "text/markdown",
            "file_path": f"type_{note_type}.md",
            "checksum": f"type{note_type}",
        }
        await create_test_entity(
            test_project, entity_data, entity_repository, search_service, file_service
        )

    # Search with type filter
    response = await client.request(
        "QUERY", f"{v2_project_url}/search/", json={"text": "Type", "note_types": ["note"]}
    )

    assert response.status_code == 200
    data = response.json()
    assert "results" in data


@pytest.mark.asyncio
async def test_search_with_date_filter(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_repository,
    search_service,
    file_service,
):
    """Test searching with date filter."""
    # Create a test entity
    entity_data = {
        "title": "Date Filtered",
        "note_type": "note",
        "content_type": "text/markdown",
        "file_path": "date_filtered.md",
        "checksum": "date123",
    }
    await create_test_entity(
        test_project, entity_data, entity_repository, search_service, file_service
    )

    # Search with date filter
    response = await client.request(
        "QUERY",
        f"{v2_project_url}/search/",
        json={"text": "Date Filtered", "after_date": "2024-01-01T00:00:00Z"},
    )

    assert response.status_code == 200
    data = response.json()
    assert "results" in data


@pytest.mark.asyncio
async def test_search_empty_query(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
):
    """Test search with empty query."""
    response = await client.request("QUERY", f"{v2_project_url}/search/", json={})

    # Empty query should still be valid (returns all)
    assert response.status_code in [200, 422]


@pytest.mark.asyncio
async def test_search_whitespace_text_is_treated_as_empty(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_repository,
    search_service,
    file_service,
):
    """Whitespace-only text should not become an unfiltered project-wide search."""
    entity_data = {
        "title": "Whitespace Regression Entity",
        "note_type": "note",
        "content_type": "text/markdown",
        "file_path": "whitespace_regression.md",
        "checksum": "whitespace123",
    }
    await create_test_entity(
        test_project, entity_data, entity_repository, search_service, file_service
    )

    response = await client.request("QUERY", f"{v2_project_url}/search/", json={"text": "   "})

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 0
    assert data["total_is_exact"] is False
    assert data["has_more"] is False
    assert data["results"] == []


@pytest.mark.asyncio
async def test_search_invalid_project_id(
    client: AsyncClient,
):
    """Test searching with invalid project ID returns 404."""
    response = await client.request("QUERY", "/v2/projects/999999/search/", json={"text": "test"})

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_reindex(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
):
    """Test reindexing search index."""
    response = await client.post(f"{v2_project_url}/search/reindex")

    assert response.status_code == 200
    data = response.json()

    # Verify response structure
    assert "status" in data
    assert data["status"] == "ok"
    assert "message" in data


@pytest.mark.asyncio
async def test_reindex_invalid_project_id(
    client: AsyncClient,
):
    """Test reindexing with invalid project ID returns 404."""
    response = await client.post("/v2/projects/999999/search/reindex")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_v2_search_endpoints_use_project_id_not_name(
    client: AsyncClient,
    test_project: Project,
):
    """Test that v2 search endpoints reject string project names."""
    # Try to use project name instead of ID - should fail
    response = await client.request(
        "QUERY", f"/v2/{test_project.name}/search/", json={"text": "test"}
    )

    # FastAPI path validation should reject non-integer project_id
    assert response.status_code in [404, 422]


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["review..approved", ".owner", "owner."])
async def test_search_router_returns_400_for_malformed_metadata_key(
    client: AsyncClient, v2_project_url, key: str
):
    """A key outside the dot-path grammar is a client error, not a server fault.

    parse_metadata_filters refuses these deep in the repository, and the
    router's ValueError arm is what keeps the refusal a 400 carrying the
    offending key — an unhandled ValueError here would read as a 500, blaming
    the server for a caller's typo. Runs against the real search service so
    the whole request path is what is being pinned.
    """
    response = await client.request(
        "QUERY",
        f"{v2_project_url}/search/",
        json={"text": "test", "metadata_filters": {key: "x"}},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == f"Unsupported metadata filter key: {key}"


@pytest.mark.asyncio
async def test_search_router_accepts_a_well_formed_nested_metadata_key(
    client: AsyncClient, v2_project_url
):
    """The nested dot path the malformed spellings are typos of still works."""
    response = await client.request(
        "QUERY",
        f"{v2_project_url}/search/",
        json={"text": "test", "metadata_filters": {"review.approved": "True"}},
    )

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_search_router_accepts_bare_and_multi_operator_filters(
    client: AsyncClient, v2_project_url
):
    """The production shapes that used to 400: a bare `gte` and a two-bound range."""
    response = await client.request(
        "QUERY",
        f"{v2_project_url}/search/",
        json={"metadata_filters": {"started": {"gte": "2026-01-01", "$lt": "2026-02-01"}}},
    )

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_search_router_refuses_a_bad_operator_before_running_any_query(
    client: AsyncClient, app, v2_project_url
):
    """A malformed filter answers 400 without running the search.

    Production regression (basic-memory#1675): the queries ran and each failed on
    the same parse.
    """
    calls: list[str] = []

    class RecordingSearchService:
        async def search(self, *args, **kwargs):
            calls.append("search")
            return []

    app.dependency_overrides[get_search_service_v2_external] = lambda: RecordingSearchService()
    try:
        response = await client.request(
            "QUERY",
            f"{v2_project_url}/search/",
            json={"metadata_filters": {"started": {"$ne": "2026-01-01"}}},
        )
    finally:
        app.dependency_overrides.pop(get_search_service_v2_external, None)

    assert response.status_code == 400
    assert "supported operators: $gt, $gte" in response.json()["detail"]
    assert calls == []


@pytest.mark.asyncio
async def test_search_router_returns_400_for_semantic_disabled(
    client: AsyncClient, app, v2_project_url
):
    """SemanticSearchDisabledError should map to HTTP 400 with detail."""

    class RaisingSearchService:
        async def search(self, *args, **kwargs):
            raise SemanticSearchDisabledError("Semantic search is disabled for this project.")

    app.dependency_overrides[get_search_service_v2_external] = lambda: RaisingSearchService()
    try:
        response = await client.request(
            "QUERY",
            f"{v2_project_url}/search/",
            json={"text": "semantic query", "retrieval_mode": "vector"},
        )
    finally:
        app.dependency_overrides.pop(get_search_service_v2_external, None)

    assert response.status_code == 400
    assert "Semantic search is disabled" in response.json()["detail"]


@pytest.mark.asyncio
async def test_search_router_returns_400_for_semantic_missing_deps(
    client: AsyncClient, app, v2_project_url
):
    """SemanticDependenciesMissingError should map to HTTP 400 with detail."""

    class RaisingSearchService:
        async def search(self, *args, **kwargs):
            raise SemanticDependenciesMissingError("Semantic dependencies are missing.")

    app.dependency_overrides[get_search_service_v2_external] = lambda: RaisingSearchService()
    try:
        response = await client.request(
            "QUERY",
            f"{v2_project_url}/search/",
            json={"text": "semantic query", "retrieval_mode": "hybrid"},
        )
    finally:
        app.dependency_overrides.pop(get_search_service_v2_external, None)

    assert response.status_code == 400
    assert "Semantic dependencies are missing" in response.json()["detail"]


@pytest.mark.asyncio
async def test_search_router_returns_503_for_transient_reranker_failure(
    client: AsyncClient, app, v2_project_url
):
    """A transient reranker outage should be retryable, not silently reorder results."""

    class RaisingSearchService:
        async def search(self, *args, **kwargs):
            raise RerankTransientError("Reranker is temporarily unavailable.")

    app.dependency_overrides[get_search_service_v2_external] = lambda: RaisingSearchService()
    try:
        response = await client.request(
            "QUERY",
            f"{v2_project_url}/search/",
            json={"text": "semantic query", "retrieval_mode": "hybrid"},
        )
    finally:
        app.dependency_overrides.pop(get_search_service_v2_external, None)

    assert response.status_code == 503
    assert "temporarily unavailable" in response.json()["detail"]


@pytest.mark.asyncio
async def test_search_router_returns_503_for_transient_embedding_failure(
    client: AsyncClient, app, v2_project_url
):
    """An unreachable embedding provider should be retryable and point at text search."""

    class RaisingSearchService:
        async def search(self, *args, **kwargs):
            raise SemanticEmbeddingTransientError("Embedding provider is temporarily unavailable.")

    app.dependency_overrides[get_search_service_v2_external] = lambda: RaisingSearchService()
    try:
        response = await client.request(
            "QUERY",
            f"{v2_project_url}/search/",
            json={"text": "semantic query", "retrieval_mode": "hybrid"},
        )
    finally:
        app.dependency_overrides.pop(get_search_service_v2_external, None)

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert "temporarily unavailable" in detail
    assert "mode='text'" in detail


@pytest.mark.asyncio
async def test_search_router_returns_502_for_reranker_contract_failure(
    client: AsyncClient, app, v2_project_url
):
    """A malformed upstream reranker response should map to a provider 502."""

    class RaisingSearchService:
        async def search(self, *args, **kwargs):
            raise RerankProviderContractError("Reranker returned malformed scores.")

    app.dependency_overrides[get_search_service_v2_external] = lambda: RaisingSearchService()
    try:
        response = await client.request(
            "QUERY",
            f"{v2_project_url}/search/",
            json={"text": "semantic query", "retrieval_mode": "hybrid"},
        )
    finally:
        app.dependency_overrides.pop(get_search_service_v2_external, None)

    assert response.status_code == 502
    assert response.json()["detail"] == "Reranker returned malformed scores."


@pytest.mark.asyncio
async def test_search_router_returns_400_for_invalid_vector_query(
    client: AsyncClient, app, v2_project_url
):
    """ValueError from repository validation should map to HTTP 400 with detail."""

    class RaisingSearchService:
        async def search(self, *args, **kwargs):
            raise ValueError("Vector retrieval requires a text query.")

    app.dependency_overrides[get_search_service_v2_external] = lambda: RaisingSearchService()
    try:
        response = await client.request(
            "QUERY",
            f"{v2_project_url}/search/",
            json={"title": "Root", "retrieval_mode": "vector"},
        )
    finally:
        app.dependency_overrides.pop(get_search_service_v2_external, None)

    assert response.status_code == 400
    assert "Vector retrieval requires a text query" in response.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("retrieval_mode", ["fts", "vector", "hybrid"])
async def test_search_uses_probe_pagination_without_count(
    client: AsyncClient,
    app,
    v2_project_url: str,
    retrieval_mode: str,
):
    """Every mode pages by fetching one row past the page; no count query runs."""
    now = datetime.now(timezone.utc)
    fake_rows = [
        SearchIndexRow(
            project_id=1,
            id=row_id,
            type="entity",
            file_path=f"notes/semantic-{row_id}.md",
            created_at=now,
            updated_at=now,
            title=f"Semantic Result {row_id}",
            permalink=f"notes/semantic-{row_id}",
            score=1.0 - (row_id / 10),
        )
        for row_id in range(1, 4)
    ]

    class FakeSearchService:
        async def search(self, query, *, limit, offset, display_limit=None):
            assert query.retrieval_mode.value == retrieval_mode
            assert limit == 3
            assert offset == 0
            # The probe row proves has_more; only the page is hydrated.
            assert display_limit == 2
            return fake_rows

    app.dependency_overrides[get_search_service_v2_external] = lambda: FakeSearchService()
    try:
        response = await client.request(
            "QUERY",
            f"{v2_project_url}/search/",
            json={"text": "semantic query", "retrieval_mode": retrieval_mode},
            params={"page": 1, "page_size": 2},
        )
    finally:
        app.dependency_overrides.pop(get_search_service_v2_external, None)

    assert response.status_code == 200
    data = response.json()
    # No count query ran, so total is the rows seen through this page: a lower bound.
    assert data["total"] == 2
    assert data["total_is_exact"] is False
    assert data["has_more"] is True
    assert len(data["results"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("page", "returned", "expected_total"),
    [
        # One row at offset 4 proves the ranking holds at least five rows.
        (3, 1, 5),
        # An empty page past the end proves nothing about the offset it skipped.
        (100, 0, 0),
    ],
)
async def test_semantic_search_total_counts_only_proven_rows(
    client: AsyncClient,
    app,
    v2_project_url: str,
    page: int,
    returned: int,
    expected_total: int,
):
    now = datetime.now(timezone.utc)
    fake_rows = [
        SearchIndexRow(
            project_id=1,
            id=row_id,
            type="entity",
            file_path=f"notes/semantic-{row_id}.md",
            created_at=now,
            updated_at=now,
            title=f"Semantic Result {row_id}",
            permalink=f"notes/semantic-{row_id}",
            score=0.9,
        )
        for row_id in range(1, returned + 1)
    ]

    class FakeSearchService:
        async def search(self, query, *, limit, offset, display_limit=None):
            assert offset == (page - 1) * 2
            assert limit == 3
            assert display_limit == 2
            return fake_rows

    app.dependency_overrides[get_search_service_v2_external] = lambda: FakeSearchService()
    try:
        response = await client.request(
            "QUERY",
            f"{v2_project_url}/search/",
            json={"text": "semantic query", "retrieval_mode": "vector"},
            params={"page": page, "page_size": 2},
        )
    finally:
        app.dependency_overrides.pop(get_search_service_v2_external, None)

    assert response.status_code == 200
    data = response.json()
    assert data["total"] == expected_total
    assert data["total_is_exact"] is False
    assert data["has_more"] is False


@pytest.mark.asyncio
async def test_search_route_reads_the_probe_row_without_hydrating_it(
    client: AsyncClient,
    app,
    v2_project_url: str,
):
    """The route asks for page_size + 1 rows and page_size of them with text.

    The extra row only answers ``has_more`` and is sliced away before results are
    shaped, so hydrating it read a snippet and excerpts nothing returned (#1746).
    Results, total and has_more are the same as before the probe row went unhydrated.
    """
    now = datetime.now(timezone.utc)
    corpus = [
        SearchIndexRow(
            project_id=1,
            id=row_id,
            type="entity",
            file_path=f"notes/probe-{row_id}.md",
            created_at=now,
            updated_at=now,
            title=f"Probe Result {row_id}",
            permalink=f"notes/probe-{row_id}",
            score=1.0 - (row_id / 10),
        )
        for row_id in range(1, 3)
    ]
    calls: list[dict[str, int | None]] = []

    class FakeSearchService:
        async def search(self, query, *, limit, offset, display_limit=None):
            calls.append({"limit": limit, "offset": offset, "display_limit": display_limit})
            return corpus[offset : offset + limit]

    app.dependency_overrides[get_search_service_v2_external] = lambda: FakeSearchService()
    try:
        pages = {}
        for page in (1, 2, 3):
            response = await client.request(
                "QUERY",
                f"{v2_project_url}/search/",
                json={"text": "probe query", "retrieval_mode": "vector"},
                params={"page": page, "page_size": 1},
            )
            assert response.status_code == 200
            pages[page] = response.json()
    finally:
        app.dependency_overrides.pop(get_search_service_v2_external, None)

    # One probe row past every page, and only a page's worth of rows to hydrate.
    assert calls == [
        {"limit": 2, "offset": 0, "display_limit": 1},
        {"limit": 2, "offset": 1, "display_limit": 1},
        {"limit": 2, "offset": 2, "display_limit": 1},
    ]
    # A full page, with a probe row behind it.
    assert [result["permalink"] for result in pages[1]["results"]] == ["notes/probe-1"]
    assert (pages[1]["total"], pages[1]["has_more"]) == (1, True)
    # The final page: the probe row comes back empty, so there is nothing more.
    assert [result["permalink"] for result in pages[2]["results"]] == ["notes/probe-2"]
    assert (pages[2]["total"], pages[2]["has_more"]) == (2, False)
    # An empty page past the end proves nothing about the offset it skipped.
    assert pages[3]["results"] == []
    assert (pages[3]["total"], pages[3]["has_more"]) == (0, False)


@pytest.mark.asyncio
async def test_search_has_more_when_more_results_exist(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_repository,
    search_service,
    file_service,
):
    """has_more should be True when there are more results beyond the current page."""
    # Create enough entities to exceed a small page_size
    for i in range(4):
        entity_data = {
            "title": f"HasMore Entity {i}",
            "note_type": "note",
            "content_type": "text/markdown",
            "file_path": f"hasmore_{i}.md",
            "checksum": f"hasmore{i}",
        }
        await create_test_entity(
            test_project, entity_data, entity_repository, search_service, file_service
        )

    # Request page_size=2 — with 4 entities, has_more should be True
    response = await client.request(
        "QUERY",
        f"{v2_project_url}/search/",
        json={"text": "HasMore Entity"},
        params={"page": 1, "page_size": 2},
    )
    assert response.status_code == 200
    data = response.json()
    assert "has_more" in data
    assert data["has_more"] is True
    assert len(data["results"]) == 2


@pytest.mark.asyncio
async def test_search_has_more_false_on_last_page(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    entity_repository,
    search_service,
    file_service,
):
    """has_more should be False when all results fit on the current page."""
    entity_data = {
        "title": "Solo Search Entity",
        "note_type": "note",
        "content_type": "text/markdown",
        "file_path": "solo_search.md",
        "checksum": "solo123",
    }
    await create_test_entity(
        test_project, entity_data, entity_repository, search_service, file_service
    )

    response = await client.request(
        "QUERY",
        f"{v2_project_url}/search/",
        json={"text": "Solo Search Entity"},
        params={"page": 1, "page_size": 10},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["has_more"] is False


@pytest.mark.asyncio
async def test_search_result_includes_matched_chunk(
    client: AsyncClient,
    app,
    v2_project_url: str,
):
    """matched_chunk field appears in search API JSON when set on SearchIndexRow."""
    now = datetime.now(timezone.utc)
    fake_row = SearchIndexRow(
        project_id=1,
        id=42,
        type="entity",
        file_path="notes/pricing.md",
        created_at=now,
        updated_at=now,
        title="Pricing Notes",
        permalink="notes/pricing",
        content_snippet="# Pricing Notes\n\n- [pricing] Team plan is $9/mo per seat",
        score=0.85,
        matched_chunk_text="- [pricing] Team plan is $9/mo per seat",
    )

    class FakeSearchService:
        async def search(self, *args, **kwargs):
            return [fake_row]

    app.dependency_overrides[get_search_service_v2_external] = lambda: FakeSearchService()
    try:
        response = await client.request(
            "QUERY",
            f"{v2_project_url}/search/",
            json={"text": "pricing"},
        )
    finally:
        app.dependency_overrides.pop(get_search_service_v2_external, None)

    assert response.status_code == 200
    data = response.json()
    assert len(data["results"]) == 1
    result = data["results"][0]
    assert result["matched_chunk"] == "- [pricing] Team plan is $9/mo per seat"


@pytest.mark.asyncio
async def test_search_result_omits_matched_chunk_when_none(
    client: AsyncClient,
    app,
    v2_project_url: str,
):
    """matched_chunk field is null when not set (FTS-only results)."""
    now = datetime.now(timezone.utc)
    fake_row = SearchIndexRow(
        project_id=1,
        id=43,
        type="entity",
        file_path="notes/general.md",
        created_at=now,
        updated_at=now,
        title="General Notes",
        permalink="notes/general",
        content_snippet="# General Notes\n\nSome content here",
        score=0.7,
    )

    class FakeSearchService:
        async def search(self, *args, **kwargs):
            return [fake_row]

    app.dependency_overrides[get_search_service_v2_external] = lambda: FakeSearchService()
    try:
        response = await client.request(
            "QUERY",
            f"{v2_project_url}/search/",
            json={"text": "general"},
        )
    finally:
        app.dependency_overrides.pop(get_search_service_v2_external, None)

    assert response.status_code == 200
    data = response.json()
    assert len(data["results"]) == 1
    result = data["results"][0]
    assert result["matched_chunk"] is None


# --- Statement timeouts (#3365) ---


def _statement_timeout_error() -> DBAPIError:
    """The error SQLAlchemy raises when Postgres cancels a statement at its timeout."""
    canceled = asyncpg.exceptions.QueryCanceledError("canceling statement due to statement timeout")
    adapted = Exception("canceling statement due to statement timeout")
    adapted.__cause__ = canceled
    return DBAPIError("SELECT 1", {}, adapted)


class _RaisingSearchService:
    def __init__(self, error: BaseException) -> None:
        self.error = error

    async def search(self, *args, **kwargs):
        raise self.error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [TimeoutError(), _statement_timeout_error()],
    ids=["client-command-timeout", "server-statement-timeout"],
)
async def test_search_router_returns_504_for_statement_timeout(
    client: AsyncClient, app, v2_project_url, error
):
    """A search that runs out its time limit answers a bounded 504, not a 500."""
    app.dependency_overrides[get_search_service_v2_external] = lambda: _RaisingSearchService(error)
    try:
        response = await client.request(
            "QUERY",
            f"{v2_project_url}/search/",
            json={"text": "slow query", "retrieval_mode": "vector"},
        )
    finally:
        app.dependency_overrides.pop(get_search_service_v2_external, None)

    assert response.status_code == 504
    assert response.json()["detail"] == SEARCH_TIMEOUT_DETAIL


@pytest.mark.asyncio
async def test_search_router_does_not_treat_other_database_errors_as_timeouts(
    client: AsyncClient, app, v2_project_url
):
    """Only a timeout becomes a 504; any other database failure still fails loudly."""
    adapted = Exception('relation "search_index" does not exist')
    adapted.__cause__ = asyncpg.exceptions.UndefinedTableError(
        'relation "search_index" does not exist'
    )
    other = DBAPIError("SELECT 1", {}, adapted)
    app.dependency_overrides[get_search_service_v2_external] = lambda: _RaisingSearchService(other)
    try:
        with pytest.raises(DBAPIError):
            await client.request("QUERY", f"{v2_project_url}/search/", json={"text": "anything"})
    finally:
        app.dependency_overrides.pop(get_search_service_v2_external, None)


@pytest.mark.asyncio
async def test_scoped_search_returns_504_for_statement_timeout(
    client: AsyncClient, test_project: Project, monkeypatch
):
    """The database-scoped route, one query over many projects, maps timeouts the same way."""

    async def timed_out(self, *args, **kwargs):
        raise _statement_timeout_error()

    monkeypatch.setattr(ScopedSearchService, "search", timed_out)

    response = await client.request(
        "QUERY", "/v2/search/", json={"text": "slow query", "project_ids": [test_project.id]}
    )

    assert response.status_code == 504
    assert response.json()["detail"] == SEARCH_TIMEOUT_DETAIL
