import os
from asyncio import AbstractEventLoop, Lock, get_running_loop
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import RLock
from collections.abc import Sequence
from typing import TYPE_CHECKING, Annotated, Any, AsyncIterator, Callable, Optional, override

from httpx import ASGITransport, AsyncClient, Request, Response, Timeout
from loguru import logger

import logfire
from basic_memory.user_agent import BASIC_MEMORY_USER_AGENT
from basic_memory.config import (
    BasicMemoryConfig,
    ConfigManager,
    ProjectMode,
    has_cloud_credentials,
)

if TYPE_CHECKING:
    # FastAPI is only needed when a request routes through the local ASGI
    # transport; importing it at module level costs ~0.1s on every CLI start (#886).
    from basic_memory.schemas.project_info import ProjectItem
    from fastapi import FastAPI
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

LocalDatabaseState = tuple["AsyncEngine", "async_sessionmaker[AsyncSession]"]
_MISSING_STATE_VALUE = object()


class LocalASGIClient(AsyncClient):
    """An API client whose project files belong to this local process.

    Hosted factories also use ASGI, so transport alone cannot establish that
    project paths are local. Only the local composition path creates this client.
    """


def local_project_path(client: AsyncClient, project: "ProjectItem") -> Path | None:
    """Return a filesystem root only when routing selected the local API."""
    return project.home if isinstance(client, LocalASGIClient) else None


@dataclass
class _PreparedLocalAsgiDatabase:
    active_count: int
    previous_engine: object
    previous_session_maker: object
    # The database dependency and, outside an MCP or API host, the standalone
    # read cache; the last client to exit closes both.
    resources: AsyncExitStack


_prepared_local_asgi_database_lock = RLock()
# One prepare lock per app, for the loop it was made on. An asyncio lock binds to the
# first loop that waits on it, and a process can run several loops (repeated
# asyncio.run calls, one loop per test).
_prepared_local_asgi_database_prepare_locks: dict["FastAPI", tuple[AbstractEventLoop, Lock]] = {}
_prepared_local_asgi_databases: dict["FastAPI", _PreparedLocalAsgiDatabase] = {}


def _force_local_mode() -> bool:
    """Check if local mode is forced via environment variable."""
    return os.environ.get("BASIC_MEMORY_FORCE_LOCAL", "").lower() in ("true", "1", "yes")


def _force_cloud_mode() -> bool:
    """Check if cloud mode is forced via environment variable."""
    return os.environ.get("BASIC_MEMORY_FORCE_CLOUD", "").lower() in ("true", "1", "yes")


def _explicit_routing() -> bool:
    """Check if CLI --local/--cloud flag was explicitly passed."""
    return os.environ.get("BASIC_MEMORY_EXPLICIT_ROUTING", "").lower() in ("true", "1", "yes")


def _build_timeout() -> Timeout:
    """Create a standard timeout config used across all clients."""
    return Timeout(
        connect=10.0,
        read=30.0,
        write=30.0,
        pool=30.0,
    )


def build_discovery_timeout() -> Timeout:
    """Timeout for cloud discovery: listing workspaces and their projects.

    A local MCP server runs discovery whenever cloud credentials exist, and a project
    list falls back to local projects when it fails. Under the standard 10s connect
    budget, one slow connect stalled a local project list for 12.5s (#1810), so
    discovery gives up on connecting sooner. Reads keep the standard budget: once
    connected, a slow listing is still worth waiting for.
    """
    return Timeout(
        connect=3.0,
        read=30.0,
        write=30.0,
        pool=30.0,
    )


class _UncancelledASGITransport(ASGITransport):
    """Finishes a started API request when its MCP caller is cancelled.

    Trigger: a client aborts or drops a tool call, and the MCP server cancels it.
    Why: anyio cancels every await in the scope, the database cleanup included.
    The pool then loses the connection with its page cache, and a cancelled write
    keeps SQLite's write lock ("database is locked" for every later writer).
    Outcome: the request ends as it does behind a real HTTP server, which does not
    stop a handler when its client leaves. The cancellation applies right after it,
    so a tool that makes several requests does not start the next one.
    """

    @override
    async def handle_async_request(self, request: Request) -> Response:
        import anyio
        from anyio.lowlevel import checkpoint_if_cancelled

        # The shield hides a pending cancellation, and a buffered ASGI response has
        # no await of its own that would deliver it.
        await checkpoint_if_cancelled()
        with anyio.CancelScope(shield=True):
            response = await super().handle_async_request(request)
        await checkpoint_if_cancelled()
        return response


def _build_asgi_client(app: "FastAPI", timeout: Timeout) -> AsyncClient:
    """Create a local ASGI client for an already-prepared FastAPI app."""
    from basic_memory.workspace_context import workspace_permalink_headers

    return LocalASGIClient(
        transport=_UncancelledASGITransport(app=app),
        base_url="http://test",
        timeout=timeout,
        # Local ASGI calls still cross the HTTP boundary, so request handlers need
        # the same workspace permalink metadata that cloud proxy calls receive.
        headers=workspace_permalink_headers(),
    )


def _get_prepared_local_asgi_database_prepare_lock(app: "FastAPI") -> Lock:
    """Get the async lock that serializes first-time DB preparation for an app."""
    loop = get_running_loop()
    with _prepared_local_asgi_database_lock:
        held = _prepared_local_asgi_database_prepare_locks.get(app)
        # Trigger: no lock yet, or the one held was made on another event loop.
        # Why: waiting on a lock bound to another loop raises RuntimeError.
        # Outcome: this loop gets a fresh lock; the old loop's lock is dropped.
        if held is None or held[0] is not loop:
            held = (loop, Lock())
            _prepared_local_asgi_database_prepare_locks[app] = held
        return held[1]


@asynccontextmanager
async def _resolve_local_asgi_database(app: "FastAPI") -> AsyncIterator[LocalDatabaseState]:
    """Resolve database state for a local ASGI request."""
    # Imported on first local-ASGI use so CLI startup never pays for FastAPI (#886).
    from fastapi import Depends, Request
    from fastapi.dependencies.utils import get_dependant, solve_dependencies

    from basic_memory.deps import get_engine_factory

    async def resolve_database_state(
        database_state: Annotated[LocalDatabaseState, Depends(get_engine_factory)],
    ) -> LocalDatabaseState:
        return database_state

    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "method": "GET",
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "root_path": "",
        "query_string": b"",
        "headers": [],
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
        "app": app,
        "path_params": {},
    }

    async with AsyncExitStack() as request_stack, AsyncExitStack() as function_stack:
        scope["fastapi_inner_astack"] = request_stack
        scope["fastapi_function_astack"] = function_stack
        request = Request(scope)
        dependant = get_dependant(path="/", call=resolve_database_state)
        solved = await solve_dependencies(
            request=request,
            dependant=dependant,
            dependency_overrides_provider=app,
            async_exit_stack=request_stack,
            embed_body_fields=False,
        )
        if solved.errors:
            raise RuntimeError(f"Failed to resolve local ASGI database dependency: {solved.errors}")

        yield await resolve_database_state(**solved.values)


def _retain_prepared_local_asgi_database(app: "FastAPI") -> bool:
    """Retain an active local ASGI database preparation if one exists."""
    with _prepared_local_asgi_database_lock:
        active = _prepared_local_asgi_databases.get(app)
        if active is None:
            return False

        active.active_count += 1
        return True


def _install_prepared_local_asgi_database(
    app: "FastAPI",
    database_state: LocalDatabaseState,
    resources: AsyncExitStack,
) -> None:
    """Install local ASGI database state after dependency resolution."""
    with _prepared_local_asgi_database_lock:
        active = _prepared_local_asgi_databases.get(app)
        if active is not None:
            raise RuntimeError("Local ASGI database state installed while another state is active")

        previous_engine = getattr(app.state, "engine", _MISSING_STATE_VALUE)
        previous_session_maker = getattr(app.state, "session_maker", _MISSING_STATE_VALUE)
        engine, session_maker = database_state

        app.state.engine = engine
        app.state.session_maker = session_maker
        _prepared_local_asgi_databases[app] = _PreparedLocalAsgiDatabase(
            active_count=1,
            previous_engine=previous_engine,
            previous_session_maker=previous_session_maker,
            resources=resources,
        )


def _restore_local_asgi_state_attribute(app: "FastAPI", name: str, previous_value: object) -> None:
    """Restore a FastAPI app.state attribute captured before local ASGI preparation."""
    if previous_value is _MISSING_STATE_VALUE:
        if hasattr(app.state, name):
            delattr(app.state, name)
    else:
        setattr(app.state, name, previous_value)


def _release_prepared_local_asgi_database(
    app: "FastAPI",
) -> AsyncExitStack | None:
    """Release local ASGI database state after a client context exits."""
    with _prepared_local_asgi_database_lock:
        active = _prepared_local_asgi_databases.get(app)
        if active is None:
            raise RuntimeError("Local ASGI database state released without a matching retain")

        active.active_count -= 1
        if active.active_count > 0:
            return None

        del _prepared_local_asgi_databases[app]
        _restore_local_asgi_state_attribute(app, "engine", active.previous_engine)
        _restore_local_asgi_state_attribute(
            app,
            "session_maker",
            active.previous_session_maker,
        )
        return active.resources


async def _open_standalone_read_cache(resources: AsyncExitStack) -> None:
    """Share the configured standalone read cache with a CLI process's requests.

    An MCP or API host installs its own container, which already carries its
    cache. A plain CLI process has none, so without this its writes and project
    deletes would leave entries a running MCP server keeps serving.
    """
    # Imported on first local-ASGI use so CLI startup never pays for Redis or
    # SQLAlchemy: the neutral container imports ``basic_memory.db``, and every CLI
    # command module imports this module at import time (#886).
    from basic_memory.read_cache.lifecycle import open_redis_read_cache
    from basic_memory.runtime.api_container import (
        ApiContainer,
        has_installed_container,
        installed_container,
    )

    if has_installed_container():
        return
    host = ApiContainer.create()
    redis_url = None if host.mode.is_cloud else host.config.redis_url
    read_cache = await resources.enter_async_context(
        open_redis_read_cache(redis_url, max_connections=host.config.redis_max_connections)
    )
    if read_cache is None:
        return
    resources.enter_context(
        installed_container(ApiContainer(config=host.config, mode=host.mode, read_cache=read_cache))
    )


@asynccontextmanager
async def _prepared_local_asgi_database(app: "FastAPI") -> AsyncIterator[None]:
    """Initialize local ASGI database state before the first request."""
    prepare_lock = _get_prepared_local_asgi_database_prepare_lock(app)
    async with prepare_lock:
        if not _retain_prepared_local_asgi_database(app):
            resources = AsyncExitStack()
            try:
                database_state = await resources.enter_async_context(
                    _resolve_local_asgi_database(app)
                )
                await _open_standalone_read_cache(resources)
                _install_prepared_local_asgi_database(app, database_state, resources)
            except BaseException:
                await resources.aclose()
                raise

    try:
        yield
    finally:
        resources = _release_prepared_local_asgi_database(app)
        if resources is not None:
            await resources.aclose()


@asynccontextmanager
async def _asgi_client(timeout: Timeout) -> AsyncIterator[AsyncClient]:
    """Create a local ASGI client."""
    # Import on first local-client use so CLI help/version paths can import
    # routing helpers without constructing the full FastAPI router graph.
    from basic_memory.api.app import app as fastapi_app

    # Trigger: local ASGITransport does not execute FastAPI lifespan startup.
    # Why: letting request dependencies initialize Postgres can run asyncpg DDL
    # under Starlette's request loop and trigger CPython's empty-ready-queue race.
    # Outcome: request handling sees the same app.state database objects as API
    # lifespan startup would have provided.
    async with _prepared_local_asgi_database(fastapi_app):
        async with _build_asgi_client(fastapi_app, timeout) as client:
            yield client


async def _resolve_cloud_token(config) -> str:
    """Resolve cloud token with API key preferred, OAuth fallback."""
    with logfire.span(
        "routing.resolve_cloud_credentials",
        has_api_key=bool(config.cloud_api_key),
    ):
        token = config.cloud_api_key
        if token:
            return token

        from basic_memory.cli.auth import CLIAuth

        auth = CLIAuth(client_id=config.cloud_client_id, authkit_domain=config.cloud_domain)
        token = await auth.get_valid_token()
        if token:
            return token

        logger.error("Cloud routing requested but no credentials were available")
        raise RuntimeError(
            "Cloud routing requested but no credentials found. "
            "Run 'bm cloud api-key save <key>' or 'bm cloud login' first."
        )


def resolve_configured_workspace(
    *,
    config=None,
    project_name: Optional[str] = None,
    workspace: Optional[str] = None,
) -> Optional[str]:
    """Resolve workspace from explicit input, per-project config, then global default."""
    if workspace is not None:
        return workspace

    if config is None:
        config = ConfigManager().config

    if project_name is not None:
        project_entry = config.project_entry(project_name)
        if project_entry and project_entry.workspace_id:
            return project_entry.workspace_id

    return config.default_workspace


@asynccontextmanager
async def _cloud_client(
    config,
    timeout: Timeout,
    workspace: Optional[str] = None,
) -> AsyncIterator[AsyncClient]:
    """Create a cloud proxy client with resolved credentials."""
    from basic_memory.workspace_context import workspace_permalink_headers

    token = await _resolve_cloud_token(config)
    proxy_base_url = f"{config.cloud_host}/proxy"
    headers = {"Authorization": f"Bearer {token}", "User-Agent": BASIC_MEMORY_USER_AGENT}
    headers.update(workspace_permalink_headers())
    if workspace:
        headers["X-Workspace-ID"] = workspace
    logger.info(f"Creating HTTP client for cloud proxy at: {proxy_base_url}")
    async with AsyncClient(
        base_url=proxy_base_url,
        headers=headers,
        timeout=timeout,
    ) as client:
        yield client


@asynccontextmanager
async def get_cloud_control_plane_client(
    workspace: Optional[str] = None,
    timeout: Timeout | None = None,
) -> AsyncIterator[AsyncClient]:
    """Create a control-plane cloud client for endpoints outside /proxy."""
    config = ConfigManager().config
    timeout = timeout or _build_timeout()
    token = await _resolve_cloud_token(config)
    headers = {"Authorization": f"Bearer {token}", "User-Agent": BASIC_MEMORY_USER_AGENT}
    if workspace:
        headers["X-Workspace-ID"] = workspace
    logger.info(f"Creating HTTP client for cloud control plane at: {config.cloud_host}")
    async with AsyncClient(
        base_url=config.cloud_host,
        headers=headers,
        timeout=timeout,
    ) as client:
        yield client


# Optional factory override for dependency injection.
# The factory accepts an optional workspace keyword argument so that MCP tools
# can route individual requests to a different workspace than the one set at
# connection time.  See basic-memory-cloud main.py tenant_asgi_client_factory.
_client_factory: Optional[Callable[..., AbstractAsyncContextManager[AsyncClient]]] = None


def set_client_factory(factory: Callable[..., AbstractAsyncContextManager[AsyncClient]]) -> None:
    """Override the default client factory (for cloud app, testing, etc)."""
    global _client_factory
    _client_factory = factory


def is_factory_mode() -> bool:
    """Return True when a client factory override is active (e.g., cloud app)."""
    return _client_factory is not None


@asynccontextmanager
async def get_cloud_proxy_client(
    workspace: Optional[str] = None,
    timeout: Timeout | None = None,
) -> AsyncIterator[AsyncClient]:
    """Create a cloud proxy client for project-level operations.

    Used by MCP tools to fetch cloud project lists independently of the
    default get_client() routing, which always goes through the local ASGI
    transport in stdio mode.
    """
    config = ConfigManager().config
    timeout = timeout or _build_timeout()
    async with _cloud_client(config, timeout, workspace=workspace) as client:
        yield client


def routes_off_host(config: BasicMemoryConfig, project_names: Sequence[str]) -> bool:
    """Whether requests for these projects run somewhere other than this process.

    Follows get_client's precedence: an injected factory, then the explicit
    --local/--cloud flags, then each project's routing mode. Callers use it to decide
    what the remote side can do instead of probing the local runtime.
    """
    if _client_factory is not None:
        return True
    if _explicit_routing():
        return _force_cloud_mode()
    return bool(project_names) and all(
        config.get_project_mode(name) == ProjectMode.CLOUD for name in project_names
    )


@asynccontextmanager
async def get_client(
    project_name: Optional[str] = None,
    workspace: Optional[str] = None,
) -> AsyncIterator[AsyncClient]:
    """Get an AsyncClient as a context manager.

    Routing priority:
    1. Factory injection.
    2. Explicit routing flags (--local/--cloud).
    3. Per-project mode routing when project_name is provided.
    4. Cloud routing when a workspace selector is provided.
    5. Local ASGI transport by default.
    """
    if _client_factory:
        async with _client_factory(workspace=workspace) as client:
            yield client
        return

    config = ConfigManager().config
    timeout = _build_timeout()

    # --- Explicit routing override ---
    # Trigger: user passed --local/--cloud.
    # Why: command-level override should be deterministic and bypass project mode.
    # Outcome: route strictly based on explicit flag.
    if _explicit_routing():
        if _force_local_mode():
            logger.debug("Explicit local routing enabled - using ASGI client")
            async with _asgi_client(timeout) as client:
                yield client
            return

        if _force_cloud_mode():
            logger.debug("Explicit cloud routing enabled - using cloud proxy client")
            effective_workspace = resolve_configured_workspace(
                config=config,
                project_name=project_name,
                workspace=workspace,
            )
            async with _cloud_client(config, timeout, workspace=effective_workspace) as client:
                yield client
            return

    # --- Per-project routing ---
    # Trigger: project_name provided without explicit routing override.
    # Why: project mode is the source of truth for project-scoped commands.
    # Outcome: route via project.mode (CLOUD/LOCAL).
    if project_name is not None and not _explicit_routing():
        project_mode = config.get_project_mode(project_name)
        # Trigger: a name local config does not know, with no cloud credentials and
        #   no workspace selector.
        # Why: an unknown name defaults to cloud mode, which can only fail here
        #   with a credentials error that hides the real problem (#1632). A caller
        #   that names a workspace asked for cloud explicitly, so it must still fail
        #   as a cloud request rather than read a same-named local project.
        # Outcome: the local API answers with its "project not found" error.
        if (
            workspace is None
            and config.project_entry(project_name) is None
            and not has_cloud_credentials(config)
        ):
            project_mode = ProjectMode.LOCAL
        if project_mode == ProjectMode.CLOUD:
            logger.debug(f"Project '{project_name}' is cloud mode - using cloud proxy client")
            effective_workspace = resolve_configured_workspace(
                config=config,
                project_name=project_name,
                workspace=workspace,
            )
            try:
                async with _cloud_client(config, timeout, workspace=effective_workspace) as client:
                    yield client
            except RuntimeError as exc:
                raise RuntimeError(
                    f"Project '{project_name}' is set to cloud mode but no credentials found. "
                    "Run 'bm cloud api-key save <key>' or 'bm cloud login' first."
                ) from exc
            return

        logger.debug(f"Project '{project_name}' is local mode - using ASGI client")
        async with _asgi_client(timeout) as client:
            yield client
        return

    # --- Workspace-selector routing ---
    # Trigger: caller passed a cloud workspace selector and nothing above routed.
    # Why: a workspace names a cloud tenant — silently serving the request from
    #   the local ASGI app sent writes to the wrong destination (#954: a cloud
    #   project create either failed on the cloud-style path or landed locally).
    # Outcome: route to the cloud proxy when credentials exist; without
    #   credentials fail fast instead of pretending the operation succeeded.
    if workspace is not None:
        if not has_cloud_credentials(config):
            raise RuntimeError(
                f"A cloud workspace was requested ('{workspace}') but no cloud "
                "credentials were found. Run 'bm cloud login' or "
                "'bm cloud api-key save <key>' first, or omit the workspace selector "
                "for a local operation."
            )
        logger.debug(f"Workspace selector '{workspace}' provided - using cloud proxy client")
        async with _cloud_client(config, timeout, workspace=workspace) as client:
            yield client
        return

    # --- Default fallback ---
    logger.debug("Default routing - using ASGI client for local Basic Memory API")
    async with _asgi_client(timeout) as client:
        yield client
