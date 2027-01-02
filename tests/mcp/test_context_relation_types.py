"""Relation type selection across the MCP client, API and graph query."""

import pytest
from sqlalchemy import update

from basic_memory import db
from basic_memory.mcp.tools import bm_context, bm_write
from basic_memory.models import Relation


@pytest.mark.asyncio
async def test_context_filters_pending_and_resolved_links(client, test_project, session_maker):
    project = test_project.name
    await bm_write(title="Plan", directory="graph", content="# Plan", project=project)
    await bm_write(
        title="Task", directory="graph", content="- depends_on [[Plan]]", project=project
    )
    selected = ["blocked_by", "depends_on"]
    graph = await bm_context(identifier="graph/plan", project=project, relation_types=selected)
    assert isinstance(graph, dict)
    assert "Task" in {row["title"] for row in graph["results"][0]["related_results"]}
    excluded = await bm_context(identifier="graph/plan", project=project, relation_types=["other"])
    assert isinstance(excluded, dict)
    assert not excluded["results"][0]["related_results"]

    # Recreate the interval between publishing the link and resolving its target.
    async with db.scoped_session(session_maker) as session:
        await session.execute(
            update(Relation).where(Relation.project_id == test_project.id).values(to_id=None)
        )
    for types, expected in [(selected, True), (["other"], False)]:
        graph = await bm_context(identifier="graph/plan", project=project, relation_types=types)
        assert isinstance(graph, dict)
        assert graph["relations_pending"] is expected

    page = await bm_context(
        identifier="graph/*",
        project=project,
        relation_types=selected,
        page_size=1,
        output_format="text",
    )
    assert isinstance(page, str)
    assert "relation_types=['blocked_by', 'depends_on']" in page
