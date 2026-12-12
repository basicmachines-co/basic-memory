"""The MCP graph uses the authorized project and includes isolated notes."""

import pytest
from fastmcp import Client, FastMCP
from httpx import AsyncClient

from basic_memory.mcp.tools import bm_graph, bm_write
from basic_memory.models import Project
from basic_memory.schemas.v2.graph import GraphEdge, GraphResponse


@pytest.mark.asyncio
async def test_graph_contains_directed_edges_and_isolated_notes(
    client: AsyncClient, test_project: Project, second_project: Project
) -> None:
    for path, content in (
        ("target.md", "# Target"),
        ("source.md", "# Source\n\n- depends_on [[Target]]\n- depends_on [[Missing]]\n"),
        ("isolated.md", "# Isolated"),
    ):
        await bm_write(identifier=path, content=content, project=test_project.name)
    await bm_write(identifier="other.md", content="# Other", project=second_project.name)

    server = FastMCP("graph-contract")
    server.tool(bm_graph)
    async with Client(server) as mcp_client:
        result = await mcp_client.call_tool("bm_graph", {"project": str(test_project.external_id)})
    assert result.structured_content is not None
    graph = GraphResponse.model_validate(result.structured_content["result"])
    nodes = {node.file_path: node.external_id for node in graph.nodes}
    assert nodes.keys() == {"source.md", "target.md", "isolated.md"}
    assert graph.edges == [
        GraphEdge(from_id=nodes["source.md"], to_id=nodes["target.md"], relation_type="depends_on")
    ]
