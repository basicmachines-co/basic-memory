"""The MCP `initialize` handshake must report Basic Memory, not the FastMCP framework (#2294)."""

import basic_memory
import fastmcp
import pytest
from fastmcp import Client

from basic_memory.mcp.server import (
    BASIC_MEMORY_SERVER_DESCRIPTION,
    BASIC_MEMORY_SERVER_NAME,
    BASIC_MEMORY_SERVER_TITLE,
    BASIC_MEMORY_SERVER_WEBSITE_URL,
    mcp,
)


@pytest.mark.asyncio
async def test_initialize_reports_basic_memory_identity(config_manager):
    """A client's `serverInfo` names Basic Memory, its version, and its home page.

    `mode="legacy"` is required: the modern protocol's `server/discover` result carries
    capabilities and instructions but no identity, so it cannot show what the handshake
    advertises.
    """
    async with Client(mcp, mode="legacy") as client:
        info = client.server_info
        handshake = client.initialize_result

    assert info is not None
    assert info.name == BASIC_MEMORY_SERVER_NAME
    assert info.title == BASIC_MEMORY_SERVER_TITLE
    assert info.description == BASIC_MEMORY_SERVER_DESCRIPTION
    assert info.website_url == BASIC_MEMORY_SERVER_WEBSITE_URL
    assert info.version == basic_memory.__version__
    # FastMCP substitutes its own version when none is given; that must never leak.
    assert info.version != fastmcp.__version__
    # No first-party hosted icon exists, so the handshake advertises none.
    assert not info.icons

    # The raw `initialize` payload carries the same identity, so no field is merely
    # synthesized by the client's convenience view.
    assert handshake is not None
    assert handshake.server_info.title == BASIC_MEMORY_SERVER_TITLE
    assert handshake.server_info.description == BASIC_MEMORY_SERVER_DESCRIPTION
    assert handshake.server_info.website_url == BASIC_MEMORY_SERVER_WEBSITE_URL
