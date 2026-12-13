"""Literal and canonical permalink searches through MCP, HTTP and the real index.

The read-only cases share one indexed fixture per group: building `permalink_projects`
(two projects, six notes, two index passes) costs far more than the query it answers,
so each contract is a table of cases looped inside one test instead of one test per
case. Every case keeps its label and its assertions; a failure names the case that
broke it.
"""

from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from fastmcp import Client
from httpx import ASGITransport, AsyncClient

from basic_memory.mcp.clients.project import ProjectClient
from basic_memory.workspace_context import workspace_permalink_context


@pytest_asyncio.fixture
async def permalink_projects(client, test_project, tmp_path_factory):
    """Index coexisting identities and identical decoys in another project."""
    projects = ProjectClient(client)
    await projects.create_project(
        {"name": "neighbor", "path": str(tmp_path_factory.mktemp("neighbor")), "set_default": False}
    )
    neighbor = await projects.resolve_project("neighbor")
    permalinks = ["notes/shared", f"{test_project.permalink}/notes/shared", "other/notes/foreign"]
    for project in (test_project, neighbor):
        directory = Path(project.path) / "notes"
        directory.mkdir(exist_ok=True)
        for index, permalink in enumerate(permalinks):
            (directory / f"note-{index}.md").write_text(
                f"---\ntitle: Shared {index}\npermalink: {permalink}\n"
                "type: note\nstatus: active\ntags: [retained]\nembed: false\n---\n\nSearchable content.\n",
                encoding="utf-8",
            )
        await projects.index(project.external_id, run_in_background=False)
    return permalinks


async def _assert_mcp_union_pages(
    mcp: Any,
    test_project: Any,
    permalinks: list[str],
    query: str,
    matching_indexes: list[int],
) -> None:
    """Union before pagination/count, even when the two patterns overlap."""
    expected = {permalinks[index] for index in matching_indexes}
    pages = []
    for page in range(1, len(expected) + 2):
        result = await mcp.call_tool(
            "bm_search",
            {
                "project": test_project.name,
                "query": query,
                "mode": "permalink",
                "page": page,
                "page_size": 1,
                "output_format": "json",
            },
        )
        payload = result.data
        context = (query, page, payload)
        # total counts results through this page, a lower bound (#2063).
        assert payload["total"] == (page if page <= len(expected) else 0), context
        assert payload["total_is_exact"] is False, context
        assert payload["has_more"] is (page < len(expected)), context
        assert len(payload["results"]) == (1 if page <= len(expected) else 0), context
        assert all(row["project_id"] == test_project.id for row in payload["results"]), context
        pages.extend(row["permalink"] for row in payload["results"])
    repeated = await mcp.call_tool(
        "bm_search",
        {
            "project": test_project.name,
            "query": query,
            "mode": "permalink",
            "page_size": 1,
            "output_format": "json",
        },
    )
    context = (query, pages)
    assert set(pages) == expected, context
    assert len(pages) == len(set(pages)), context
    assert repeated.data["results"][0]["permalink"] == pages[0], context


@pytest.mark.asyncio
async def test_mcp_permalink_union_pages(mcp_server, client, test_project, permalink_projects):
    """Union before pagination/count through MCP, even when two patterns overlap."""
    cases = [
        ("notes/shared", [0, 1]),
        ("memory://notes/shared", [0, 1]),
        (" notes/shared ", [0, 1]),
        ("notes/shared tag:retained", [0, 1]),
        ("notes/*", [0, 1]),
        ("*shared", [0, 1]),
        ("*", [0, 1, 2]),
        ("other/notes/foreign", [2]),
        ("other/notes/*", [2]),
    ]
    async with Client(mcp_server) as mcp:
        for query, matching_indexes in cases:
            await _assert_mcp_union_pages(
                mcp, test_project, permalink_projects, query, matching_indexes
            )


@pytest.mark.asyncio
async def test_single_segment_permalink_is_exact(
    mcp_server, client, test_project, permalink_projects
):
    """A bare name matches its two identities, not other paths with the same suffix."""
    expected = {"shared", f"{test_project.permalink}/shared"}
    for index, permalink in enumerate(sorted(expected)):
        (Path(test_project.path) / f"single-{index}.md").write_text(
            f"---\ntitle: Single {index}\npermalink: {permalink}\nembed: false\n---\nBody\n",
            encoding="utf-8",
        )
    await ProjectClient(client).index(test_project.external_id, run_in_background=False)
    async with Client(mcp_server) as mcp:
        response = await mcp.call_tool(
            "bm_search",
            {
                "project": test_project.name,
                "query": "shared",
                "mode": "permalink",
                "output_format": "json",
            },
        )
    payload = response.data
    assert {row["permalink"] for row in payload["results"]} == expected
    assert len(payload["results"]) == payload["total"] == 2
    assert payload["total_is_exact"] is False
    assert payload["has_more"] is False


async def _assert_alternatives_and_scalar_controls(
    client: AsyncClient,
    test_project: Any,
    permalinks: list[str],
) -> None:
    """HTTP alternatives include both rows, while scalars retain exact path matching."""
    url = f"/v2/projects/{test_project.external_id}/search/"
    for field in ("permalink", "permalink_match"):
        values: list[str] = permalinks[:2]
        if field == "permalink_match":
            values = ["notes/*", f"{test_project.permalink}/notes/*", "*shared"]
        for value, expected in [
            (values, set(permalinks[:2])),
            ("notes/shared", {"notes/shared"}),
        ]:
            rows = []
            for page in range(1, len(expected) + 2):
                response = await client.request(
                    "QUERY",
                    url,
                    json={field: value, "entity_types": ["entity"]},
                    params={"page": page, "page_size": 1},
                )
                context = (field, value, page, response.text)
                assert response.status_code == 200, context
                payload = response.json()
                # total counts results through this page, a lower bound (#2063).
                assert payload["total"] == (page if page <= len(expected) else 0), context
                assert payload["total_is_exact"] is False, context
                assert payload["has_more"] is (page < len(expected)), context
                assert len(payload["results"]) == (1 if page <= len(expected) else 0), context
                assert all(row["project_id"] == test_project.id for row in payload["results"]), (
                    context
                )
                rows.extend(row["permalink"] for row in payload["results"])
            assert set(rows) == expected, (field, value, rows)
            assert len(rows) == len(expected), (field, value, rows)


async def _assert_mixed_pattern_alternatives_with_filters(
    client: AsyncClient,
    test_project: Any,
    permalinks: list[str],
) -> None:
    """A bare FTS term can join path/glob alternatives without invalid MATCH context."""
    for ranking in ({}, {"text": "searchable"}, {"title": "Shared"}):
        for exact in (None, "notes/shared", ["notes/shared", "missing"]):
            query: dict[str, Any] = {
                "permalink_match": ["shared", "other/notes/foreign", "notes/*"],
                "metadata_filters": {"status": "active"},
                "file_path_prefix": "notes",
                "entity_types": ["entity"],
                **ranking,
            }
            if exact is not None:
                query["permalink"] = exact
            # PostgreSQL bare patterns use equality; SQLite bare patterns use FTS.
            # Include the canonical path explicitly so this checks the union on both.
            query["permalink_match"].append(permalinks[1])
            expected = {"notes/shared"} if exact is not None else set(permalinks)
            response = await client.request(
                "QUERY", f"/v2/projects/{test_project.external_id}/search/", json=query
            )
            context = (ranking, exact, response.text)
            assert response.status_code == 200, context
            payload = response.json()
            assert {row["permalink"] for row in payload["results"]} == expected, context
            assert payload["total"] == len(expected), context
            assert payload["total_is_exact"] is False, context
            assert payload["has_more"] is False, context
            assert all(row["project_id"] == test_project.id for row in payload["results"]), context
            if ranking:
                assert all(row["score"] != 0 for row in payload["results"]), context


async def _assert_qualified_memory_url(
    mcp_server: Any,
    test_project: Any,
    *,
    workspace: bool,
    pattern: bool,
) -> None:
    """A qualified URL must not widen into the bare row or rewrite a legacy prefix."""
    prefix = "personal/" if workspace else ""
    permalink = f"{prefix}{test_project.permalink}/notes/shared"
    query = permalink.replace("/shared", "/*") if pattern else permalink
    with workspace_permalink_context(workspace_slug="personal", workspace_type="personal"):
        async with Client(mcp_server) as mcp:
            response = await mcp.call_tool(
                "bm_search",
                {
                    "project": test_project.name,
                    "query": f"memory://{query}",
                    "output_format": "json",
                },
            )
    context = (workspace, pattern, response.data)
    assert [row["permalink"] for row in response.data["results"]] == [permalink], context
    assert response.data["total"] == 1, context


@pytest.mark.asyncio
async def test_qualified_memory_url_keeps_stored_identity(
    mcp_server, client, test_project, permalink_projects
):
    """A qualified URL must not widen into the bare row or rewrite a legacy prefix."""
    await _assert_qualified_memory_url(mcp_server, test_project, workspace=False, pattern=False)
    await _assert_qualified_memory_url(mcp_server, test_project, workspace=False, pattern=True)
    note = Path(test_project.path) / "notes/workspace.md"
    note.write_text(
        f"---\ntitle: Workspace\npermalink: personal/{test_project.permalink}/notes/shared\n"
        "embed: false\n---\nBody\n"
    )
    await ProjectClient(client).index(test_project.external_id, run_in_background=False)
    await _assert_qualified_memory_url(mcp_server, test_project, workspace=True, pattern=False)
    await _assert_qualified_memory_url(mcp_server, test_project, workspace=True, pattern=True)


@pytest.mark.asyncio
async def test_prefix_disabled_keeps_literal_search(
    mcp_server, client, test_project, permalink_projects, app_config, config_manager
):
    """Disabling prefix generation keeps the existing literal-only search contract."""
    app_config.permalinks_include_project = False
    config_manager.save_config(app_config)
    async with Client(mcp_server) as mcp:
        response = await mcp.call_tool(
            "bm_search",
            {
                "project": test_project.name,
                "query": "notes/shared",
                "mode": "permalink",
                "output_format": "json",
            },
        )
    assert [row["permalink"] for row in response.data["results"]] == ["notes/shared"]
    assert response.data["total"] == 1


async def _assert_exact_alternatives_intersect_other_filters(
    client: AsyncClient,
    test_project: Any,
    permalinks: list[str],
) -> None:
    """Neither an OR branch nor a shared bind can bypass an independent filter."""
    url = f"/v2/projects/{test_project.external_id}/search/"
    for filters in (
        {"metadata_filters": {"status": "draft"}},
        {"file_path_prefix": "archive"},
        {"entity_types": ["observation"]},
        {"permalink_match": "other/notes/*"},
        {"permalink_match": ["other/notes/*", "absent"]},
    ):
        response = await client.request(
            "QUERY",
            url,
            json={"permalink": permalinks[:2], **filters},
        )
        assert response.status_code == 200, (filters, response.text)
        payload = response.json()
        assert payload["results"] == [], (filters, payload)
        assert payload["total"] == 0, (filters, payload)
        assert payload["has_more"] is False, (filters, payload)


async def _assert_unsafe_alternatives_rejected(
    app_client: AsyncClient,
    test_project: Any,
) -> None:
    """Both public routes reject unsafe lists instead of losing matches or returning 500."""
    alternatives_cases = [
        (["notes/shared", ""], "empty-element"),
        (["notes/shared", " \t\n"], "whitespace-element"),
        ([], "empty-list"),
        ([f"notes/{index}" for index in range(101)], "above-limit"),
        ([f"notes/{index}" for index in range(1001)], "depth-overflow"),
    ]
    for scoped in (False, True):
        url = "/v2/search/" if scoped else f"/v2/projects/{test_project.external_id}/search/"
        scope = {"project_ids": [test_project.id]} if scoped else {}
        for field in ("permalink", "permalink_match"):
            control = await app_client.request(
                "QUERY", url, json={field: ["notes/shared"], **scope}
            )
            assert control.status_code == 200, (scoped, field, control.text)
            assert [row["permalink"] for row in control.json()["results"]] == ["notes/shared"], (
                scoped,
                field,
                control.json(),
            )
            for alternatives, label in alternatives_cases:
                response = await app_client.request(
                    "QUERY", url, json={field: alternatives, **scope}
                )
                context = (scoped, field, label, response.text)
                assert response.status_code == 422, context
                assert any(field in error["loc"] for error in response.json()["detail"]), context


async def _assert_accepted_alternatives_at_boundaries(
    client: AsyncClient,
    test_project: Any,
) -> None:
    """Accepted list limits execute together with ranking and independent predicates."""
    for scoped in (False, True):
        for fields in (
            ("permalink",),
            ("permalink_match",),
            ("permalink", "permalink_match"),
        ):
            for size in (1, 100):
                query: dict[str, object] = {
                    field: [f"missing{index}" for index in range(size - 1)] + ["notes/shared"]
                    for field in fields
                }
                query.update(
                    {
                        "text": "searchable",
                        "title": "Shared",
                        "entity_types": ["entity"],
                        "note_types": ["note"],
                        "file_path_prefix": "notes",
                        "after_date": "2000-01-01",
                        "tags": ["retained"],
                        "status": "active",
                        "metadata_filters": {"title": {"$in": ["Shared 0", "Absent"]}},
                    }
                )
                url = (
                    "/v2/search/" if scoped else f"/v2/projects/{test_project.external_id}/search/"
                )
                if scoped:
                    query["project_ids"] = [test_project.id]
                response = await client.request("QUERY", url, json=query)
                context = (scoped, fields, size, response.text)
                assert response.status_code == 200, context
                payload = response.json()
                assert [row["permalink"] for row in payload["results"]] == ["notes/shared"], context
                assert payload["results"][0]["project_id"] == test_project.id, context
                assert payload["has_more"] is False, context


async def _assert_alternatives_keep_text_normalization(
    client: AsyncClient,
    test_project: Any,
) -> None:
    """Exact values stay literal while pattern values retain lowercase/strip behavior."""
    url = f"/v2/projects/{test_project.external_id}/search/"
    for field, expected in (("permalink", []), ("permalink_match", ["notes/shared"])):
        for value in (" Notes/Shared ", [" Notes/Shared "]):
            response = await client.request("QUERY", url, json={field: value})
            context = (field, value, response.text)
            assert response.status_code == 200, context
            assert [row["permalink"] for row in response.json()["results"]] == expected, context


async def _assert_bare_pattern_backend_semantics(
    client: AsyncClient,
    test_project: Any,
    permalinks: list[str],
    db_backend: str,
) -> None:
    """SQLite bare names keep FTS ranking; PostgreSQL keeps equality semantics."""
    url = f"/v2/projects/{test_project.external_id}/search/"
    scalar = await client.request("QUERY", url, json={"permalink_match": "shared"})
    mixed = await client.request(
        "QUERY", url, json={"permalink_match": ["shared", "other/notes/foreign"]}
    )
    assert scalar.status_code == mixed.status_code == 200
    scalar_payload, mixed_payload = scalar.json(), mixed.json()
    if db_backend == "sqlite":
        assert {row["permalink"] for row in scalar_payload["results"]} == set(permalinks[:2])
        scores = [row["score"] for row in scalar_payload["results"]]
        assert len(scores) == 2
        assert scores[0] < scores[1] < 0
        assert scalar_payload["results"][0]["permalink"] == "notes/shared"
        expected = set(permalinks)
    else:
        assert scalar_payload["results"] == []
        expected = {"other/notes/foreign"}
    assert scalar_payload["total"] == len(scalar_payload["results"])
    assert {row["permalink"] for row in mixed_payload["results"]} == expected
    assert mixed_payload["total"] == len(expected)
    assert all(row["score"] == 0 for row in mixed_payload["results"])


@pytest.mark.asyncio
async def test_api_permalink_alternatives(client, test_project, permalink_projects, db_backend):
    """HTTP alternatives union, intersect filters and honour limits and normalization."""
    await _assert_alternatives_and_scalar_controls(client, test_project, permalink_projects)
    await _assert_mixed_pattern_alternatives_with_filters(client, test_project, permalink_projects)
    await _assert_exact_alternatives_intersect_other_filters(
        client, test_project, permalink_projects
    )
    await _assert_accepted_alternatives_at_boundaries(client, test_project)
    await _assert_alternatives_keep_text_normalization(client, test_project)
    await _assert_bare_pattern_backend_semantics(
        client, test_project, permalink_projects, db_backend
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["permalink", "permalink_match"])
@pytest.mark.parametrize("value", [[], [42], [None]])
async def test_api_rejects_invalid_permalink_alternatives(client, test_project, field, value):
    """An alternative list must contain at least one string."""
    response = await client.request(
        "QUERY", f"/v2/projects/{test_project.external_id}/search/", json={field: value}
    )
    assert response.status_code == 422


async def _assert_bare_pattern_alternatives_preserve_ranked_match(
    app_client: AsyncClient,
    test_project: Any,
    permalinks: list[str],
    db_backend: str,
) -> None:
    """Bare alternatives retain MATCH context, scores and pagination without metadata."""
    for scoped in (False, True):
        url = "/v2/search/" if scoped else f"/v2/projects/{test_project.external_id}/search/"
        for ranking in (
            {"title": "Shared"},
            {"text": "searchable"},
            {"text": "searchable", "title": "Shared"},
        ):
            for patterns, label in (
                (["shared", "missing"], "union"),
                (["shared", "shared"], "overlap"),
                ([f"missing{index}" for index in range(99)] + ["shared"], "accepted-limit"),
            ):
                query: dict[str, Any] = {"entity_types": ["entity"], **ranking}
                if scoped:
                    query["project_ids"] = [test_project.id]
                # All fixture notes are active. This control uses the existing metadata
                # isolation so it can rank combined text/title predicates on SQLite.
                control = await app_client.request(
                    "QUERY", url, json={**query, "metadata_filters": {"status": "active"}}
                )
                context = (scoped, ranking, label, control.text)
                assert control.status_code == 200, context
                control_rows = control.json()["results"]
                assert len(control_rows) == 3, context
                expected_rows = (
                    [row for row in control_rows if row["permalink"] in permalinks[:2]]
                    if db_backend == "sqlite"
                    else []
                )
                query["permalink_match"] = patterns
                rows = []
                for page in range(1, len(expected_rows) + 2):
                    response = await app_client.request(
                        "QUERY", url, json=query, params={"page": page, "page_size": 1}
                    )
                    page_context = (*context[:3], page, response.text)
                    assert response.status_code == 200, page_context
                    payload = response.json()
                    assert payload["has_more"] is (page < len(expected_rows)), page_context
                    assert payload["total_is_exact"] is False, page_context
                    rows.extend(payload["results"])
                assert [row["permalink"] for row in rows] == [
                    row["permalink"] for row in expected_rows
                ], context
                assert [row["score"] for row in rows] == [row["score"] for row in expected_rows], (
                    context
                )
                assert all(row["score"] != 0 for row in rows), context
                assert all(row["project_id"] == test_project.id for row in rows), context


@pytest.mark.asyncio
async def test_api_permalink_alternative_limits_and_ranking(
    app, test_project, permalink_projects, db_backend
):
    """Both public routes reject unsafe lists and keep bare-pattern ranking intact."""
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as app_client:
        await _assert_unsafe_alternatives_rejected(app_client, test_project)
        await _assert_bare_pattern_alternatives_preserve_ranked_match(
            app_client, test_project, permalink_projects, db_backend
        )


@pytest.mark.asyncio
async def test_prefix_disabled_memory_url_finds_the_short_permalink(
    mcp_server, client, test_project, app_config, config_manager
):
    """A project-prefixed memory:// URL resolves the short spelling when prefixes are off (#2293).

    The stored permalink is the bare remainder, so the URL's project prefix must not be
    put back as the only spelling to search.
    """
    app_config.permalinks_include_project = False
    config_manager.save_config(app_config)
    async with Client(mcp_server) as mcp:
        await mcp.call_tool(
            "bm_write",
            {
                "project": test_project.name,
                "identifier": "notes/shared.md",
                "content": "# Shared\n\nThe shared note.",
            },
        )
        response = await mcp.call_tool(
            "bm_search",
            {
                "project": test_project.name,
                "query": f"memory://{test_project.permalink}/notes/shared",
                "output_format": "json",
            },
        )

    assert [row["permalink"] for row in response.data["results"]] == ["notes/shared"]
    assert response.data["total"] == 1


@pytest.mark.asyncio
async def test_slash_bearing_project_permalink_memory_url_resolves(
    mcp_server, client, test_project, tmp_path_factory
):
    """A project permalink can carry '/': 'team/docs' is one project, not a workspace (#2293).

    The memory URL's prefix is the whole project permalink, so no segment of it may be
    read as a workspace slug -- that would search 'team/team/docs/notes/x' and miss the
    note whose stored permalink is 'team/docs/notes/x'.
    """
    home = tmp_path_factory.mktemp("team-docs")
    async with Client(mcp_server) as mcp:
        await mcp.call_tool("bm_project_create", {"name": "team/docs", "path": str(home)})
        await mcp.call_tool(
            "bm_write",
            {
                "project": "team/docs",
                "identifier": "notes/x.md",
                "content": "# X\n\nA note in a slash-bearing project.",
            },
        )
        response = await mcp.call_tool(
            "bm_search",
            {
                "project": "team/docs",
                "query": "memory://team/docs/notes/x",
                "output_format": "json",
            },
        )

    assert [row["permalink"] for row in response.data["results"]] == ["team/docs/notes/x"]
    assert response.data["total"] == 1
