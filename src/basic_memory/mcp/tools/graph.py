"""Read the project graph without loading note bodies."""

from fastmcp import Context

from basic_memory.mcp.clients import KnowledgeClient
from basic_memory.mcp.project_context import get_project_client
from basic_memory.mcp.server import mcp
from basic_memory.mcp.tool_params import ProjectParam, parse_project, routing_arguments
from basic_memory.schemas.v2.graph import GraphResponse


@mcp.tool(
    name="bm_graph",
    title="Read project graph",
    description=(
        "Read every indexed node and resolved directed relation in one Basic Memory project. "
        "Includes isolated nodes but no note bodies. Use for project-level visualization; "
        "use bm_context to explore a particular note with a smaller response."
    ),
    tags={"navigation"},
    annotations={
        "title": "Read project graph",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def bm_graph(*, project: ProjectParam, context: Context | None = None) -> GraphResponse | str:
    """Load the project graph using the same project scope as note reads."""
    project_name, project_id = routing_arguments(parse_project(project))
    async with get_project_client(project_name, context, project_id=project_id) as (client, active):
        return await KnowledgeClient(client, active.external_id).get_graph()
