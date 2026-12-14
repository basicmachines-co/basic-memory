"""MCP tools for Basic Memory.

This package provides the complete set of tools for interacting with
Basic Memory through the MCP protocol. Importing this module registers
all tools with the MCP server.
"""

# 1.0 tool surface (SPEC-35.2, #1827).
from basic_memory.mcp.tools.observations import bm_observations
from basic_memory.mcp.tools.changes import bm_changes
from basic_memory.mcp.tools.context import bm_context
from basic_memory.mcp.tools.delete import bm_delete
from basic_memory.mcp.tools.edit import bm_edit
from basic_memory.mcp.tools.find_files import bm_find
from basic_memory.mcp.tools.graph import bm_graph
from basic_memory.mcp.tools.listing import bm_list
from basic_memory.mcp.tools.manual import bm_man
from basic_memory.mcp.tools.move import bm_move
from basic_memory.mcp.tools.note_schemas import (
    bm_schema_diff,
    bm_schema_infer,
    bm_schema_validate,
)

from basic_memory.mcp.tools.projects import (
    bm_project_create,
    bm_project_delete,
    bm_project_list,
    bm_recent,
)
from basic_memory.mcp.tools.ranked_search import bm_search
from basic_memory.mcp.tools.read import bm_read
from basic_memory.mcp.tools.write import bm_write

__all__ = [
    "bm_changes",
    "bm_observations",
    "bm_context",
    "bm_delete",
    "bm_edit",
    "bm_find",
    "bm_graph",
    "bm_list",
    "bm_man",
    "bm_move",
    "bm_project_create",
    "bm_project_delete",
    "bm_project_list",
    "bm_read",
    "bm_recent",
    "bm_schema_diff",
    "bm_schema_infer",
    "bm_schema_validate",
    "bm_search",
    "bm_write",
]
