"""API composition root, re-exported from its neutral home.

The implementation and the one ``_container`` global live in
``basic_memory.runtime.api_container``. This module is only the API package's name
for them: importing ``basic_memory.api`` builds the FastAPI app and every router,
so the MCP server, the deps providers and the read cache import the neutral module
instead (#1731).

Trigger: code that legitimately sits inside the API package still says
``basic_memory.api.container``.
Why: those imports keep their meaning without each caller being rewritten, and
shared state cannot drift because this module defines none of its own.
Outcome: ``basic_memory.api.container.ApiContainer is
basic_memory.runtime.api_container.ApiContainer`` and both names reach the same
``_container``; re-export the functions, never the variable.
"""

from basic_memory.runtime.api_container import (
    ApiContainer,
    get_container,
    has_installed_container,
    installed_container,
    resolve_container,
    set_container,
)

__all__ = [
    "ApiContainer",
    "get_container",
    "has_installed_container",
    "installed_container",
    "resolve_container",
    "set_container",
]
