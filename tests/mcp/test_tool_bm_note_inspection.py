"""Note inspection can read past the recent-context window."""

from datetime import UTC, datetime

import pytest
from fastmcp import Client, FastMCP
from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from basic_memory.mcp.tools import bm_context, bm_write
from basic_memory.models import Entity, Project


@pytest.mark.asyncio
async def test_inspector_context_includes_old_relations_without_changing_recent_default(
    client: AsyncClient, test_project: Project, session_maker: async_sessionmaker[AsyncSession]
) -> None:
    await bm_write(
        identifier="target.md",
        content="# Target\n\n- [decision] Keep this.\n",
        project=test_project.name,
    )
    await bm_write(
        identifier="source.md",
        content="# Source\n\n- depends_on [[Target]]\n",
        project=test_project.name,
    )
    old = datetime(2020, 1, 1, tzinfo=UTC)
    async with session_maker.begin() as session:
        await session.execute(
            update(Entity)
            .where(Entity.project_id == test_project.id)
            .values(created_at=old, updated_at=old)
        )

    server = FastMCP("note-inspection")
    server.tool(bm_context)
    args = {"project": test_project.name, "identifier": "target", "output_format": "json"}
    async with Client(server) as mcp_client:
        recent = await mcp_client.call_tool("bm_context", args)
        full = await mcp_client.call_tool("bm_context", {**args, "all_time": True})

    assert recent.structured_content is not None
    assert full.structured_content is not None
    recent_payload = recent.structured_content["result"]
    full_payload = full.structured_content["result"]
    assert recent_payload["metadata"]["total_relations"] == 0
    assert full_payload["metadata"]["timeframe"] is None
    [result] = full_payload["results"]
    assert any(item["category"] == "decision" for item in result["observations"])
    assert any(item.get("relation_type") == "depends_on" for item in result["related_results"])
