"""Configuration dependency injection for basic-memory.

Config enters the request DI graph from the composition root: the API lifespan
stores its container on ``app.state`` and this provider reads it back. Only
``ApiContainer.create()`` reads ConfigManager. Tests install the config they
built on ``app.state.app_config_override`` instead, so they can mutate it
without a dependency override; see ``tests/app_state_overrides.py``.
"""

from typing import Annotated

from fastapi import Depends, Request

from basic_memory.config import BasicMemoryConfig


async def get_app_config(request: Request) -> BasicMemoryConfig:
    """Resolve the application configuration from the composition root.

    API requests read the container the lifespan stored on ``app.state``.
    Requests served without a lifespan (the CLI/MCP local ASGI flow) fall back
    to the API composition root, which creates a container on demand.

    Declared ``async`` although it never awaits: FastAPI runs *sync* dependencies
    on anyio's worker-thread pool, and an attribute read is not worth a thread
    hop per request — nor the non-daemon worker it leaves parked (#1345).
    """
    # Trigger: a test installed the config it built for this app on ``app.state``.
    # Why: a test that mutates its config (an upload limit, a feature flag) must
    # reach the request without the ``dependency_overrides`` table, which makes
    # FastAPI rebuild every route's Depends graph per request; reading it here is
    # also cheaper than a ConfigManager read per request.
    # Outcome: the test's config object wins over the composition root. This is a
    # test-only seam: no deployment sets ``app_config_override``.
    app_config_override = getattr(request.app.state, "app_config_override", None)
    if app_config_override is not None:
        return app_config_override
    container = getattr(request.app.state, "container", None)
    if container is not None:
        return container.config
    # Deferred import: only the off-lifespan fallback needs the composition root,
    # and importing it here would pull config, database and read-cache wiring into
    # every deps import.
    from basic_memory.runtime.api_container import resolve_container

    return resolve_container().config


AppConfigDep = Annotated[BasicMemoryConfig, Depends(get_app_config)]
