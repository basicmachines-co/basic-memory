"""The MCP `initialize` handshake must report Basic Memory, not the FastMCP framework (#2294)."""

import basic_memory
import pytest
from fastmcp import Client

from basic_memory.mcp.server import mcp

# Written out rather than imported from `basic_memory.mcp.server`, so the same file fails
# meaningfully against a server that has no identity constants at all.
EXPECTED_NAME = "Basic Memory"
EXPECTED_TITLE = "Basic Memory"
# The `pyproject.toml` description, so the handshake and the package cannot drift apart.
EXPECTED_DESCRIPTION = (
    "Local-first knowledge management combining Zettelkasten with knowledge graphs"
)
EXPECTED_WEBSITE_URL = "https://basicmemory.com"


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
    assert info.name == EXPECTED_NAME
    assert info.title == EXPECTED_TITLE
    assert info.description == EXPECTED_DESCRIPTION
    assert info.website_url == EXPECTED_WEBSITE_URL
    # The product's release constant, never a framework or distribution version.
    assert info.version == basic_memory.__version__

    # The raw `initialize` payload carries the same identity, so no field is merely
    # synthesized by the client's convenience view.
    assert handshake is not None
    assert handshake.server_info.name == EXPECTED_NAME
    assert handshake.server_info.title == EXPECTED_TITLE
    assert handshake.server_info.description == EXPECTED_DESCRIPTION
    assert handshake.server_info.website_url == EXPECTED_WEBSITE_URL
    assert handshake.server_info.version == basic_memory.__version__

    # No first-party hosted icon exists, so the handshake advertises none.
    assert not info.icons
