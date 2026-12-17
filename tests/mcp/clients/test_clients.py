"""Tests for typed API clients."""

import json
from unittest.mock import MagicMock

import httpx
import pytest
from fastmcp.exceptions import ToolError

from basic_memory.mcp.clients import (
    KnowledgeClient,
    SearchClient,
    MemoryClient,
    DirectoryClient,
    ResourceClient,
    ProjectClient,
)
from basic_memory.schemas.search import SearchRetrievalMode


class TestKnowledgeClient:
    """Tests for KnowledgeClient."""

    @pytest.mark.asyncio
    async def test_create_entity(self, monkeypatch):
        """Test create_entity calls correct endpoint."""

        mock_response = MagicMock()
        # The entity routes return EntityResponseV2, which always carries these ids.
        mock_response.json.return_value = {
            "id": 1,
            "external_id": "entity-uuid-123",
            "db_checksum": "d" * 64,
            "permalink": "test",
            "title": "Test",
            "file_path": "test.md",
            "note_type": "note",
            "content_type": "text/markdown",
            "observations": [],
            "relations": [],
            "created_at": "2024-01-01T00:00:00",
            "updated_at": "2024-01-01T00:00:00",
        }

        async def mock_call_post(client, url, **kwargs):
            assert "/v2/projects/proj-123/knowledge/entities" in url
            assert kwargs.get("params") is None
            return mock_response

        monkeypatch.setattr("basic_memory.mcp.api_calls.call_post", mock_call_post)

        mock_http = MagicMock()
        client = KnowledgeClient(mock_http, "proj-123")
        result = await client.create_entity({"title": "Test"})
        assert result.title == "Test"
        assert result.db_checksum == "d" * 64

    @pytest.mark.asyncio
    async def test_update_entity(self, monkeypatch):
        """Test update_entity calls correct endpoint without fast query params."""

        mock_response = MagicMock()
        # The entity routes return EntityResponseV2, which always carries these ids.
        mock_response.json.return_value = {
            "id": 1,
            "external_id": "entity-uuid-123",
            "db_checksum": "d" * 64,
            "permalink": "test",
            "title": "Test",
            "file_path": "test.md",
            "note_type": "note",
            "content_type": "text/markdown",
            "observations": [],
            "relations": [],
            "created_at": "2024-01-01T00:00:00",
            "updated_at": "2024-01-01T00:00:00",
        }

        async def mock_call_put(client, url, **kwargs):
            assert "/v2/projects/proj-123/knowledge/entities/entity-123" in url
            assert kwargs.get("params") is None
            return mock_response

        monkeypatch.setattr("basic_memory.mcp.api_calls.call_put", mock_call_put)

        mock_http = MagicMock()
        client = KnowledgeClient(mock_http, "proj-123")
        result = await client.update_entity("entity-123", {"title": "Test"})
        assert result.title == "Test"
        assert result.db_checksum == "d" * 64

    @pytest.mark.asyncio
    async def test_patch_entity(self, monkeypatch):
        """Test patch_entity calls correct endpoint without fast query params."""

        mock_response = MagicMock()
        # The entity routes return EntityResponseV2, which always carries these ids.
        mock_response.json.return_value = {
            "id": 1,
            "external_id": "entity-uuid-123",
            "db_checksum": "d" * 64,
            "permalink": "test",
            "title": "Test",
            "file_path": "test.md",
            "note_type": "note",
            "content_type": "text/markdown",
            "observations": [],
            "relations": [],
            "created_at": "2024-01-01T00:00:00",
            "updated_at": "2024-01-01T00:00:00",
        }

        async def mock_call_patch(client, url, **kwargs):
            assert "/v2/projects/proj-123/knowledge/entities/entity-123" in url
            assert kwargs.get("params") is None
            return mock_response

        monkeypatch.setattr("basic_memory.mcp.api_calls.call_patch", mock_call_patch)

        mock_http = MagicMock()
        client = KnowledgeClient(mock_http, "proj-123")
        result = await client.patch_entity("entity-123", {"operation": "append"})
        assert result.title == "Test"
        assert result.db_checksum == "d" * 64

    @pytest.mark.asyncio
    async def test_resolve_entity(self, monkeypatch):
        """Test resolve_entity returns external_id."""

        mock_response = MagicMock()
        mock_response.json.return_value = {"external_id": "entity-uuid-123"}

        async def mock_call_query(client, url, **kwargs):
            assert "/v2/projects/proj-123/knowledge/resolve" in url
            return mock_response

        monkeypatch.setattr("basic_memory.mcp.api_calls.call_query", mock_call_query)

        mock_http = MagicMock()
        client = KnowledgeClient(mock_http, "proj-123")
        result = await client.resolve_entity("my-note")
        assert result == "entity-uuid-123"

    @pytest.mark.asyncio
    async def test_resolve_entity_response_preserves_project_metadata(self, monkeypatch):
        """Complete resolution responses retain the owning project external ID."""
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "external_id": "entity-uuid-123",
            "entity_id": 42,
            "project_external_id": "project-uuid-456",
            "permalink": "other-project/notes/my-note",
            "file_path": "notes/My Note.md",
            "title": "My Note",
            "resolution_method": "permalink",
        }

        async def mock_call_query(client, url, **kwargs):
            assert "/v2/projects/proj-123/knowledge/resolve" in url
            assert kwargs["json"] == {"identifier": "my-note", "strict": True}
            return mock_response

        monkeypatch.setattr("basic_memory.mcp.api_calls.call_query", mock_call_query)

        client = KnowledgeClient(MagicMock(), "proj-123")
        result = await client.resolve_entity_response("my-note", strict=True)

        assert result.external_id == "entity-uuid-123"
        assert result.project_external_id == "project-uuid-456"

    @pytest.mark.asyncio
    async def test_index_file(self, monkeypatch):
        """Test index_file posts the file path to the index-file endpoint."""

        mock_response = MagicMock()
        mock_response.json.return_value = {
            "permalink": "notes/disk-note",
            "title": "Disk Note",
            "file_path": "notes/disk-note.md",
            "note_type": "note",
            "content_type": "text/markdown",
            "observations": [],
            "relations": [],
            "created_at": "2024-01-01T00:00:00",
            "updated_at": "2024-01-01T00:00:00",
        }

        async def mock_call_post(client, url, **kwargs):
            assert "/v2/projects/proj-123/knowledge/index-file" in url
            assert kwargs.get("json") == {"file_path": "notes/disk-note.md"}
            return mock_response

        monkeypatch.setattr("basic_memory.mcp.api_calls.call_post", mock_call_post)

        mock_http = MagicMock()
        client = KnowledgeClient(mock_http, "proj-123")
        result = await client.index_file("notes/disk-note.md")
        assert result.file_path == "notes/disk-note.md"

    @pytest.mark.asyncio
    async def test_get_orphans_validates_response(self, monkeypatch):
        """Orphan responses are validated into GraphNode objects."""
        from basic_memory.schemas.v2.graph import GraphNode

        mock_response = MagicMock()
        mock_response.json.return_value = {
            "entities": [
                {
                    "external_id": "entity-uuid-123",
                    "title": "Orphan Note",
                    "file_path": "notes/orphan.md",
                    "note_type": "note",
                }
            ],
            "total": 1,
        }

        async def mock_call_get(client, url, **kwargs):
            assert "/v2/projects/proj-123/knowledge/orphans" in url
            return mock_response

        monkeypatch.setattr("basic_memory.mcp.api_calls.call_get", mock_call_get)

        mock_http = MagicMock()
        client = KnowledgeClient(mock_http, "proj-123")
        result = await client.get_orphans()

        assert len(result) == 1
        assert isinstance(result[0], GraphNode)
        assert result[0].title == "Orphan Note"


class TestSearchClient:
    """Tests for SearchClient."""

    @pytest.mark.asyncio
    async def test_search(self, monkeypatch):
        """Test search calls correct endpoint."""

        mock_response = MagicMock()
        mock_response.json.return_value = {
            "results": [],
            "current_page": 1,
            "page_size": 10,
        }

        async def mock_call_query(client, url, **kwargs):
            assert "/v2/projects/proj-123/search/" in url
            assert kwargs.get("params") == {"page": 1, "page_size": 10}
            return mock_response

        monkeypatch.setattr("basic_memory.mcp.api_calls.call_query", mock_call_query)

        mock_http = MagicMock()
        client = SearchClient(mock_http, "proj-123")
        result = await client.search({"text": "query"}, page=1, page_size=10)
        assert result.results == []
        assert result.current_page == 1
        assert result.total_is_exact is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "retrieval_mode",
        [SearchRetrievalMode.VECTOR, SearchRetrievalMode.HYBRID],
    )
    async def test_search_infers_unknown_total_for_legacy_semantic_response(
        self,
        monkeypatch,
        retrieval_mode,
    ):
        """Legacy semantic responses preserve their unknown total semantics."""

        mock_response = MagicMock()
        mock_response.json.return_value = {
            "results": [],
            "current_page": 1,
            "page_size": 10,
            "total": 0,
            "has_more": False,
        }

        async def mock_call_query(client, url, **kwargs):
            return mock_response

        monkeypatch.setattr("basic_memory.mcp.api_calls.call_query", mock_call_query)

        client = SearchClient(MagicMock(), "proj-123")
        result = await client.search({"text": "query", "retrieval_mode": retrieval_mode})

        assert result.total == 0
        assert result.total_is_exact is False

    @pytest.mark.asyncio
    async def test_search_preserves_explicit_total_exactness(self, monkeypatch):
        """Server-provided exactness remains authoritative."""

        mock_response = MagicMock()
        mock_response.json.return_value = {
            "results": [],
            "current_page": 1,
            "page_size": 10,
            "total": 0,
            "total_is_exact": True,
            "has_more": False,
        }

        async def mock_call_query(client, url, **kwargs):
            return mock_response

        monkeypatch.setattr("basic_memory.mcp.api_calls.call_query", mock_call_query)

        client = SearchClient(MagicMock(), "proj-123")
        result = await client.search(
            {"text": "query", "retrieval_mode": SearchRetrievalMode.VECTOR}
        )

        assert result.total_is_exact is True


class TestMemoryClient:
    """Tests for MemoryClient."""

    @pytest.mark.asyncio
    async def test_build_context(self, monkeypatch):
        """Test build_context calls correct endpoint."""
        from datetime import datetime

        mock_response = MagicMock()
        mock_response.json.return_value = {
            "results": [],
            "metadata": {
                "depth": 1,
                "generated_at": datetime.now().isoformat(),
            },
        }

        async def mock_call_get(client, url, **kwargs):
            assert "/v2/projects/proj-123/memory/specs/search" in url
            return mock_response

        monkeypatch.setattr("basic_memory.mcp.api_calls.call_get", mock_call_get)

        mock_http = MagicMock()
        client = MemoryClient(mock_http, "proj-123")
        result = await client.build_context("specs/search")
        assert result.results == []

    @pytest.mark.asyncio
    async def test_recent(self, monkeypatch):
        """Test recent calls correct endpoint."""
        from datetime import datetime

        mock_response = MagicMock()
        mock_response.json.return_value = {
            "results": [],
            "metadata": {
                "depth": 2,
                "generated_at": datetime.now().isoformat(),
            },
        }

        async def mock_call_get(client, url, **kwargs):
            assert "/v2/projects/proj-123/memory/recent" in url
            params = kwargs.get("params", {})
            assert params.get("timeframe") == "7d"
            assert params.get("depth") == 2
            return mock_response

        monkeypatch.setattr("basic_memory.mcp.api_calls.call_get", mock_call_get)

        mock_http = MagicMock()
        client = MemoryClient(mock_http, "proj-123")
        result = await client.recent(timeframe="7d", depth=2)
        assert result.results == []
        assert result.metadata.depth == 2

    @pytest.mark.asyncio
    async def test_recent_with_types(self, monkeypatch):
        """Test recent with types filter."""
        from datetime import datetime

        mock_response = MagicMock()
        mock_response.json.return_value = {
            "results": [],
            "metadata": {
                "depth": 1,
                "generated_at": datetime.now().isoformat(),
            },
        }

        async def mock_call_get(client, url, **kwargs):
            assert "/v2/projects/proj-123/memory/recent" in url
            params = kwargs.get("params", {})
            assert params.get("type") == "note,spec"
            return mock_response

        monkeypatch.setattr("basic_memory.mcp.api_calls.call_get", mock_call_get)

        mock_http = MagicMock()
        client = MemoryClient(mock_http, "proj-123")
        result = await client.recent(types=["note", "spec"])
        assert result.results == []


class TestDirectoryClient:
    """Tests for DirectoryClient."""

    @pytest.mark.asyncio
    async def test_list(self, monkeypatch):
        """Test list calls correct endpoint."""

        mock_response = MagicMock()
        mock_response.json.return_value = {
            "nodes": [
                {
                    "name": "folder",
                    "directory_path": "/folder",
                    "type": "directory",
                }
            ],
            "page": 2,
            "page_size": 4,
            "total": 5,
            "has_more": False,
        }

        async def mock_call_get(client, url, **kwargs):
            assert "/v2/projects/proj-123/directory/list" in url
            assert kwargs["params"] == {
                "dir_name": "/",
                "depth": 2,
                "page": 2,
                "page_size": 4,
                "file_name_glob": "*.md",
                "sort": "updated_desc",
            }
            return mock_response

        monkeypatch.setattr("basic_memory.mcp.api_calls.call_get", mock_call_get)

        mock_http = MagicMock()
        client = DirectoryClient(mock_http, "proj-123")
        result = await client.list(
            "/",
            depth=2,
            file_name_glob="*.md",
            sort="updated_desc",
            page=2,
            page_size=4,
        )
        assert len(result.nodes) == 1
        assert result.nodes[0].name == "folder"
        assert result.page == 2
        assert result.total == 5

    @pytest.mark.asyncio
    async def test_list_omits_optional_sort_by_default(self, monkeypatch):
        """Legacy callers do not acquire an implicit explicit-sort behavior."""
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "nodes": [],
            "page": 1,
            "page_size": 10,
            "total": 0,
            "has_more": False,
        }

        async def mock_call_get(client, url, **kwargs):
            assert "sort" not in kwargs["params"]
            return mock_response

        monkeypatch.setattr("basic_memory.mcp.api_calls.call_get", mock_call_get)

        client = DirectoryClient(MagicMock(), "proj-123")
        await client.list()


class TestResourceClient:
    """Tests for ResourceClient."""

    @pytest.mark.asyncio
    async def test_read(self, monkeypatch):
        """Test read calls correct endpoint."""

        mock_response = MagicMock()
        mock_response.text = "# Note content"

        async def mock_call_get(client, url, **kwargs):
            assert "/v2/projects/proj-123/resource/entity-123" in url
            return mock_response

        monkeypatch.setattr("basic_memory.mcp.api_calls.call_get", mock_call_get)

        mock_http = MagicMock()
        client = ResourceClient(mock_http, "proj-123")
        result = await client.read("entity-123")
        assert result.text == "# Note content"


def _project_resolve_body(resolution_method: str = "name") -> dict[str, object]:
    """A ProjectResolveResponse body as the API sends it."""
    return {
        "external_id": "project-uuid-123",
        "project_id": 1,
        "name": "test-project",
        "permalink": "test-project",
        "path": "/path/to/project",
        "is_active": True,
        "is_default": False,
        "resolution_method": resolution_method,
    }


class TestProjectClient:
    """Tests for ProjectClient."""

    @pytest.mark.asyncio
    async def test_list_projects(self, monkeypatch):
        """Test list_projects calls correct endpoint."""

        mock_response = MagicMock()
        mock_response.json.return_value = {
            "projects": [
                {
                    "id": 1,
                    "external_id": "uuid-123",
                    "name": "test-project",
                    "path": "/path/to/project",
                    "is_default": True,
                }
            ],
            "default_project": "test-project",
        }

        async def mock_call_get(client, url, **kwargs):
            assert "/v2/projects" in url
            return mock_response

        monkeypatch.setattr("basic_memory.mcp.api_calls.call_get", mock_call_get)

        mock_http = MagicMock()
        client = ProjectClient(mock_http)
        result = await client.list_projects()
        assert len(result.projects) == 1
        assert result.projects[0].name == "test-project"
        assert result.default_project == "test-project"

    @pytest.mark.asyncio
    async def test_resolve_project_sends_only_the_legacy_body(self, monkeypatch):
        """Released servers know only {"identifier": ...}, so it stays the default."""

        mock_response = MagicMock()
        mock_response.json.return_value = _project_resolve_body()
        seen: list[dict[str, object]] = []

        async def mock_call_query(client, url, **kwargs):
            assert url == "/v2/projects/resolve"
            seen.append(kwargs["json"])
            return mock_response

        monkeypatch.setattr("basic_memory.mcp.api_calls.call_query", mock_call_query)

        result = await ProjectClient(MagicMock()).resolve_project("x")

        assert seen == [{"identifier": "x"}]
        assert result.external_id == "project-uuid-123"
        assert result.resolution_method == "name"

    @pytest.mark.asyncio
    async def test_resolve_project_by_kind_sends_the_typed_body(self, monkeypatch):
        """A caller that knows the kind sends only that kind and value."""

        mock_response = MagicMock()
        mock_response.json.return_value = _project_resolve_body(resolution_method="permalink")
        seen: list[dict[str, object]] = []

        async def mock_call_query(client, url, **kwargs):
            assert url == "/v2/projects/resolve"
            seen.append(kwargs["json"])
            return mock_response

        monkeypatch.setattr("basic_memory.mcp.api_calls.call_query", mock_call_query)

        result = await ProjectClient(MagicMock()).resolve_project_by_kind("permalink", "x")

        assert seen == [{"kind": "permalink", "value": "x"}]
        assert result.external_id == "project-uuid-123"
        assert result.resolution_method == "permalink"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (
            200,
            {
                "external_id": "entity-123",
                "entity_id": 7,
                "target_project_external_id": "project-123",
                "permalink": "proj/reference/x",
                "file_path": "reference/X.md",
                "title": "X",
                "resolution_method": "path",
            },
            "entity-123",
        ),
        # A link to a note that does not exist yet is an answer, not a failure.
        (404, {"detail": "Link target not found: 'Later'"}, None),
    ],
)
async def test_knowledge_client_resolve_link(status, body, expected):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v2/projects/project-123/knowledge/links/resolve"
        assert json.loads(request.content) == {
            "identifier": "[[x]]",
            "source_path": "notes/New.md",
        }
        return httpx.Response(status, json=body)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://example.test"
    ) as http_client:
        resolved = await KnowledgeClient(http_client, "project-123").resolve_link(
            "[[x]]", source_path="notes/New.md"
        )

    assert (resolved.external_id if resolved else None) == expected


@pytest.mark.asyncio
async def test_knowledge_client_resolve_link_raises_other_failures():
    """Only a 404 means "names no note"; any other refusal is still a failure."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"detail": "boom"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://example.test"
    ) as http_client:
        with pytest.raises(ToolError):
            await KnowledgeClient(http_client, "project-123").resolve_link(
                "[[x]]", source_path="notes/New.md"
            )


@pytest.mark.asyncio
async def test_knowledge_client_get_entity_opts_into_metadata_only():
    """include_content=false travels as a query param; the default request is unchanged.

    An older server ignores the undeclared param and answers the full body, which the
    client still validates, so the metadata read keeps its compatibility story.
    """
    full_body = {
        "id": 7,
        "external_id": "entity-uuid-123",
        "title": "Plan",
        "permalink": "notes/plan",
        "file_path": "notes/Plan.md",
        "note_type": "note",
        "content_type": "text/markdown",
        "content": "# Plan\n\nbody\n",
        "db_checksum": "d" * 64,
        "observations": [],
        "relations": [],
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
    }
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(200, json=full_body)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="https://example.test"
    ) as http_client:
        client = KnowledgeClient(http_client, "project-123")
        metadata = await client.get_entity("entity-uuid-123", include_content=False)
        await client.get_entity("entity-uuid-123")

    assert seen[0] == {"include_content": "false"}
    assert seen[1] == {}
    assert metadata.content == "# Plan\n\nbody\n"
