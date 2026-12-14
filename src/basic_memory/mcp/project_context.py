"""Project context utilities for Basic Memory MCP server.

Provides project lookup utilities for MCP tools.
Handles project validation and context management in one place.

Note: This module uses ProjectResolver for unified project resolution.
The resolve_project_parameter function is a thin wrapper for backwards
compatibility with existing MCP tools.
"""

# PEP 563 lazy annotations keep `Context` usable in signatures without importing
# fastmcp at module load — the fastmcp/mcp stack costs ~0.5s of CLI startup (#886).
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from typing import (
    TYPE_CHECKING,
    AsyncIterator,
    Awaitable,
    Callable,
    List,
    Optional,
    Tuple,
)
from uuid import UUID

from httpx import AsyncClient
from httpx._types import (
    HeaderTypes,
)
from loguru import logger

import logfire
from basic_memory.config import BasicMemoryConfig, ConfigManager, ProjectMode, has_cloud_credentials
from basic_memory.project_constraint import (
    ProjectConstraintError,
    ambiguous_constraint_message,
    canonical_pin_name,
    claimant_is_the_pin,
    constrained_project,
    project_aliases,
    project_constraint_message,
    project_uuid,
    selector_names_bound_project,
    spelling_claimants,
    strict_project_selection,
)
from basic_memory.project_resolver import ProjectResolver
from basic_memory.schemas.cloud import (
    WorkspaceInfo,
    WorkspaceListResponse,
    format_workspace_choices,
    format_workspace_selection_choices,
    workspace_matches_exact_identifier,
    workspace_matches_identifier,
)
from basic_memory.schemas.project_info import ProjectItem, ProjectList
from basic_memory.schemas.v2 import ProjectResolveResponse
from basic_memory.schemas.memory import memory_url_path
from basic_memory.telemetry import debug_span
from basic_memory.utils import generate_permalink, normalize_project_reference
from basic_memory.workspace_context import (
    current_workspace_permalink_context,
    workspace_permalink_context,
)
from basic_memory.mcp.project_context_identifiers import (
    WorkspaceMemoryUrlResolution,
    canonical_memory_path_for_active_route as _canonical_memory_path_for_active_route,
    canonical_memory_path_for_workspace as _canonical_memory_path_for_workspace,
    canonicalize_project_name as _canonicalize_project_name,
    detect_project_from_url_prefix,
    identifier_path as _identifier_path,
    project_matches_identifier as _project_matches_identifier,
    split_project_prefix as _split_project_prefix,
    is_workspace_route_shaped as _is_workspace_route_shaped,
    split_project_permalink_prefix as _split_project_permalink_prefix,
    split_qualified_project_identifier as _split_qualified_project_identifier_impl,
    split_workspace_slug_prefix as _split_workspace_slug_prefix,
)
from basic_memory.mcp.discovery_cache import (
    cache_identity,
    clear_cached_workspaces,
    clear_discovery_cache,
    read_cached_projects,
    read_cached_workspaces,
    write_cached_projects,
    write_cached_workspaces,
)
from basic_memory.mcp.workspace_project_index import (
    WORKSPACE_PROJECT_INDEX_STATE_KEY as _WORKSPACE_PROJECT_INDEX_STATE_KEY,
    FailedWorkspace,
    WorkspaceProjectEntry,
    WorkspaceProjectIndex,
    WorkspaceProjectLookupMiss,
    build_workspace_project_index as _build_workspace_project_index,
    clear_cached_active_project as _clear_cached_active_project,
    clear_cached_active_workspace_for_local_route as _clear_cached_active_workspace_for_local_route,
    find_workspace_identifier as _find_workspace_identifier,
    format_qualified_choices as _format_qualified_choices_impl,
    get_cached_active_project as _get_cached_active_project,
    get_cached_active_workspace as _get_cached_active_workspace,
    get_cached_default_project as _get_cached_default_project,
    match_workspace_identifier as _match_workspace_identifier_impl,
    resolve_workspace_project_from_index as _resolve_workspace_project_from_index,
    set_cached_active_project as _set_cached_active_project,
    set_cached_active_workspace as _set_cached_active_workspace,
    workspace_project_index_from_state as _workspace_project_index_from_state,
    workspace_project_index_to_state as _workspace_project_index_to_state,
    workspace_not_loaded_message,
)

# Keep the original module's helper surface intact for callers and tests while
# the implementations live in focused, dependency-light modules.
_format_qualified_choices = _format_qualified_choices_impl
_match_workspace_identifier = _match_workspace_identifier_impl
_split_qualified_project_identifier = _split_qualified_project_identifier_impl

if TYPE_CHECKING:
    from fastmcp import Context

# --- Workspace provider injection ---
# Mirrors the set_client_factory() pattern in async_client.py.
# The cloud MCP server sets a provider that queries its own database directly,
# avoiding the control-plane HTTP round-trip that requires local credentials.
_workspace_provider: Optional[Callable[[], Awaitable[list[WorkspaceInfo]]]] = None


def set_workspace_provider(provider: Callable[[], Awaitable[list[WorkspaceInfo]]]) -> None:
    """Override workspace discovery (for cloud app, testing, etc)."""
    global _workspace_provider
    _workspace_provider = provider


async def _resolve_default_project_from_api() -> Optional[str]:
    """Query the projects API for the default project.

    Used as a fallback when ConfigManager has no local config (cloud mode).
    """
    from basic_memory.mcp.async_client import get_client

    try:
        async with get_client() as client:
            response = await client.get("/v2/projects/")
            if response.status_code == 200:
                project_list = ProjectList.model_validate(response.json())
                if project_list.default_project:
                    return project_list.default_project
                # Fallback: find project with is_default=True
                for p in project_list.projects:
                    if p.is_default:
                        return p.name
    except Exception:
        pass
    return None


async def resolve_project_parameter(
    project: Optional[str] = None,
    context: Optional[Context] = None,
) -> Optional[str]:
    """Resolve project parameter using unified linear priority chain.

    This is a thin wrapper around ProjectResolver for backwards compatibility.
    New code should consider using ProjectResolver directly for more detailed
    resolution information.

    Resolution order:
    1. ENV_CONSTRAINT: BASIC_MEMORY_MCP_PROJECT env var (highest priority)
    2. EXPLICIT: project parameter passed directly
    3. DEFAULT: default_project from config (if set)
    4. Fallback: NONE

    Args:
        project: Optional explicit project parameter
        context: Optional FastMCP context that caches the active and default project

    Returns:
        Resolved project name or None if no resolution possible
    """
    with debug_span("routing.resolve_project", requested_project=project):
        # Strict selection refuses a selector that is provably not the pin
        # before the resolver applies the pin over it (#2215).
        await enforce_project_constraint(project, context=context)
        config = ConfigManager().config

        # Trigger: a project constraint pins every call to one project.
        # Why: the resolver applies the pin over any candidate, so neither the
        #   cached project nor the configured default can change the answer — and
        #   the API default fallback would query with no project at all, outside
        #   the pin's configured route.
        # Outcome: no default discovery, so a pinned server's first request is
        #   the pin's own.
        pinned = constrained_project() is not None

        # Trigger: project already resolved earlier in the same MCP request
        # Why: the active project is request-constant, so re-discovering the
        #   default project via /v2/projects/ just repeats work
        # Outcome: reuse the cached project name as the explicit candidate
        if project is None and not pinned:
            cached_project = await _get_cached_active_project(context)
            if cached_project is not None:
                project = cached_project.name

        # Trigger: there is no explicit project after env/context normalization
        # Why: default-project discovery is only needed as a fallback; doing it
        #   for explicit requests adds an avoidable /v2/projects/ round-trip
        # Outcome: skip default lookup when the active project is already known
        default_project: Optional[str] = None
        if project is None and not pinned:
            # ConfigManager reads from the local config file, which doesn't exist in cloud mode.
            # When it returns None, fall back to querying the projects API for the is_default flag.
            default_project = config.default_project

            if default_project is None:
                default_project = await _get_cached_default_project(context)

            if default_project is None:
                default_project = await _resolve_default_project_from_api()
                if default_project and context:
                    await context.set_state("default_project_name", default_project)

        # Create resolver with configuration and resolve
        resolver = ProjectResolver.from_env(
            default_project=default_project,
        )
        result = resolver.resolve(project=project)
        return _canonicalize_project_name(result.project, config)


async def get_project_names(client: AsyncClient, headers: HeaderTypes | None = None) -> List[str]:
    # Deferred import to avoid circular dependency with tools
    from basic_memory.mcp.api_calls import call_get

    response = await call_get(client, "/v2/projects/", headers=headers)
    project_list = ProjectList.model_validate(response.json())
    return [project.name for project in project_list.projects]


def _cloud_workspace_discovery_available(config: BasicMemoryConfig) -> bool:
    """Return True when workspace discovery can be used without forcing local routing."""
    from basic_memory.mcp.async_client import (
        _explicit_routing,
        _force_local_mode,
        is_factory_mode,
    )

    if _explicit_routing() and _force_local_mode():
        return False

    # Trigger: local project config is present even though cloud credentials are saved.
    # Why: existing local `memory://...` URLs must not depend on workspace discovery.
    # Outcome: only factory, explicit cloud, or cloud-only sessions attempt discovery here.
    return (
        is_factory_mode()
        or (_explicit_routing() and not _force_local_mode())
        or (not config.projects and has_cloud_credentials(config))
    )


def _workspace_identifier_discovery_available(
    identifier: str,
    config: BasicMemoryConfig,
) -> bool:
    """Return True when an identifier is allowed to consult workspace discovery."""
    if _cloud_workspace_discovery_available(config):
        return True

    # Identifier detection serves memory:// note resources, which have no mount
    # table and no refusal rule, so only the unmistakable three-segment form may
    # reach for the network here.
    return _local_cloud_discovery_allowed(config) and _is_workspace_route_shaped(identifier)


def _local_cloud_discovery_allowed(config: BasicMemoryConfig) -> bool:
    """Return True when a locally routed session may still consult cloud discovery."""
    from basic_memory.mcp.async_client import (
        _explicit_routing,
        _force_local_mode,
    )

    if _explicit_routing() and _force_local_mode():
        return False

    return has_cloud_credentials(config)


async def resolve_workspace_qualified_memory_url(
    identifier: str,
    context: Optional[Context] = None,
) -> WorkspaceMemoryUrlResolution | None:
    """Resolve a workspace-qualified memory URL against accessible workspaces."""
    if not identifier.strip().startswith("memory://"):
        return None
    return await resolve_workspace_qualified_identifier(identifier, context=context)


async def resolve_workspace_qualified_identifier(
    identifier: str,
    context: Optional[Context] = None,
) -> WorkspaceMemoryUrlResolution | None:
    """Resolve a workspace-qualified permalink or memory URL against accessible workspaces.

    A path is required after the project. That is what keeps
    'memory://main/notes' readable as project 'main' with note 'notes': a
    workspace route has to name something *inside* the project, or the same
    string would have two readings and the project-prefix resolver would lose
    the ones it has always owned. The path resolver takes the pathless form
    (a project root is a legitimate thing to list) and says so at its own call
    site.
    """
    resolved = await _resolve_workspace_route(identifier, context=context)
    if resolved is None or not resolved[1]:
        return None
    return resolved[0]


async def _resolve_workspace_route(
    identifier: str,
    context: Optional[Context] = None,
) -> tuple[WorkspaceMemoryUrlResolution, str] | None:
    """Resolve '<workspace>/<project>[/<path>]' to its project and remaining path.

    The project half is matched by ``split_project_permalink_prefix`` against
    the projects of *that* workspace, so a project whose permalink spans
    several segments ('Research/2026') is reachable and the remainder always
    comes from the same match that chose the project — the two can never
    disagree about how many segments were consumed.
    """
    slug_split = _split_workspace_slug_prefix(identifier)
    if slug_split is None:
        return None
    workspace_slug, rest = slug_split

    index = await _ensure_workspace_project_index(context=context)
    workspace = next(
        (item for item in index.workspaces if item.slug.casefold() == workspace_slug.casefold()),
        None,
    )
    if workspace is None:
        return None

    entries_by_permalink: dict[str, WorkspaceProjectEntry] = {}
    for entry in index.entries:
        if entry.workspace.tenant_id != workspace.tenant_id:
            continue
        collision = entries_by_permalink.setdefault(entry.project.permalink, entry)
        if collision is not entry:
            details = ", ".join(
                f"{item.qualified_name} ({item.project.external_id})" for item in (collision, entry)
            )
            raise ValueError(
                f"Project '{entry.project.permalink}' matched multiple projects in workspace "
                f"'{workspace.name}' ({workspace.slug}). Project permalinks must be unique. "
                f"Matches: {details}"
            )

    # Trigger: the whole project half exactly spells a display name whose
    #   extension is absent from its stored permalink (for example `docs.txt`
    #   and `docs`).
    # Why: the permalink-only parser must preserve that extension to keep a
    #   same-named note from becoming a project-root claim; this workspace set
    #   carries the identity needed to distinguish the real project case.
    # Outcome: retain the exact display-name route to that project root, while
    #   every non-exact spelling continues through the note-safe parser.
    normalized_rest = generate_permalink(rest, split_extension=False)
    exact_entry = next(
        (
            entry
            for entry in entries_by_permalink.values()
            if generate_permalink(entry.project.name, split_extension=False) == normalized_rest
        ),
        None,
    )
    claimed = (
        (exact_entry.project.permalink, "")
        if exact_entry is not None
        else _split_project_permalink_prefix(rest, entries_by_permalink)
    )
    if claimed is None:
        if (failed := index.failure_for(workspace)) is not None:
            raise ValueError(workspace_not_loaded_message(failed))

        # Trigger: first segment matches a workspace slug but nothing after it
        #   matches a project in that workspace.
        # Why: workspace-qualified routes require both halves to match; otherwise
        #   existing project-prefixed URLs like `memory://main/notes/foo` can collide
        #   with a workspace slug named `main`.
        # Outcome: treat this as not workspace-qualified and let the caller use
        #   the existing project-prefix/default-project resolver.
        return None

    project_permalink, remainder = claimed
    entry = entries_by_permalink[project_permalink]
    canonical_path = _canonical_memory_path_for_workspace(
        workspace_slug=entry.workspace.slug,
        workspace_type=entry.workspace.workspace_type,
        project_permalink=entry.project.permalink,
        remainder=remainder,
    )
    return WorkspaceMemoryUrlResolution(entry=entry, canonical_path=canonical_path), remainder


async def get_available_workspaces(
    context: Optional[Context] = None, *, identity: dict[str, str] | None = None
) -> list[WorkspaceInfo]:
    """Load available cloud workspaces for the current authenticated user.

    ``identity`` is the discovery run's already-derived cache identity; a caller
    that has one passes it so the on-disk cache is keyed without re-deriving the
    credential fingerprint. Omitted, each cache call derives its own.
    """
    if context:
        cached_raw = await context.get_state("available_workspaces")
        if isinstance(cached_raw, list):
            return [WorkspaceInfo.model_validate(item) for item in cached_raw]

    # Trigger: workspace provider was injected (e.g., by cloud MCP server)
    # Why: the cloud server IS the cloud — it can query its own database
    #   directly instead of making an HTTP round-trip that requires local credentials
    # Outcome: use provider result, cache in context, skip control-plane client
    if _workspace_provider is not None:
        workspaces = await _workspace_provider()
        if context:
            await context.set_state(
                "available_workspaces",
                [ws.model_dump() for ws in workspaces],
            )
        return workspaces

    from basic_memory.mcp.async_client import (
        build_discovery_timeout,
        get_cloud_control_plane_client,
        is_factory_mode,
    )
    from basic_memory.mcp.api_calls import call_get

    config = ConfigManager().config
    # Trigger: a contextless CLI run (`bm tool` calls tools with context=None).
    # Why: with no session state every invocation started cold, re-running
    #   workspace discovery before it could route the project it was given (#2251).
    # Outcome: a fresh on-disk discovery answers with no HTTP call; a miss falls
    #   through to the control plane and is written back for the next run.
    use_disk_cache = context is None and not is_factory_mode()
    if use_disk_cache:
        cached_workspaces = await read_cached_workspaces(config, identity=identity)
        if cached_workspaces is not None:
            return cached_workspaces

    async with get_cloud_control_plane_client(timeout=build_discovery_timeout()) as client:
        response = await call_get(client, "/workspaces/")
        workspace_list = WorkspaceListResponse.model_validate(response.json())

    if context:
        await context.set_state(
            "available_workspaces",
            [ws.model_dump() for ws in workspace_list.workspaces],
        )
    elif use_disk_cache:
        await write_cached_workspaces(config, workspace_list.workspaces, identity=identity)

    return workspace_list.workspaces


async def _workspaces_for_qualified_scope(
    context: Optional[Context] = None,
    *,
    identity: dict[str, str] | None,
    workspace_scope: Optional[str],
) -> tuple[WorkspaceInfo, ...]:
    """The account's workspaces, re-listed once when the cache lacks the named one.

    A contextless run answers discovery from ``cloud-discovery.json`` (#2251), and
    that file can predate the workspace a qualified name points at: a workspace
    created, or access granted, from another machine. Trusting it would sweep every
    workspace for a name that should have scoped, or report the name as absent,
    until the file ages out (#2305 review). The cached list still answers the
    common case, where the workspace it named is in it.
    """
    config = ConfigManager().config
    # Trigger: a contextless qualified read — the only shape whose cached workspace
    #   list can be missing the workspace the name just picked.
    # Why: probe before the fetch below, never after it. A cold run writes the
    #   section it fetches, so a later probe would read that fresh write back as
    #   "the cache answered" and re-list for nothing.
    # Outcome: None means the cache did not answer, which leaves a cold run on
    #   exactly the request count it had.
    cached_workspaces = (
        await read_cached_workspaces(config, identity=identity)
        if identity is not None and workspace_scope is not None
        else None
    )

    workspaces = tuple(await get_available_workspaces(context=context, identity=identity))

    # Trigger: the cache answered for a qualified name, and nothing in it is the
    #   workspace that name names — an empty cached list included.
    # Why: a still-absent workspace falls back to the widening sweep and its
    #   errors anyway, so the refresh only has to make a gain visible; a name that
    #   matches more than one cached workspace matches, and must keep raising its
    #   ambiguity rather than be "refreshed" away.
    # Outcome: drop the workspace section and list once more. The project listings
    #   survive, a refresh happens at most once per run, and a second miss is
    #   authoritative.
    if (
        cached_workspaces is not None
        and workspace_scope is not None
        and not any(
            workspace_matches_exact_identifier(workspace, workspace_scope)
            for workspace in cached_workspaces
        )
    ):
        await clear_cached_workspaces(config, identity=identity)
        return tuple(await get_available_workspaces(context=context, identity=identity))

    return workspaces


async def invalidate_workspace_project_index(context: Optional[Context] = None) -> None:
    """Invalidate the cached cloud workspace/project lookup index.

    Both copies go: the session state a hosted run keeps, and the on-disk
    discovery a contextless CLI run reads — so a project created or deleted by
    one `bm tool` call is addressable (or gone) on the next one instead of
    waiting out the cache TTL. Clearing an absent file is a no-op, which is
    what a hosted runtime always has.
    """
    if context:
        await context.set_state(_WORKSPACE_PROJECT_INDEX_STATE_KEY, None)
    await clear_discovery_cache()


async def invalidate_project_caches(context: Optional[Context] = None) -> None:
    """Invalidate project identity caches after a project lifecycle change.

    The one place that answers "a project changed in this session", so every
    session-scoped cache whose contents are *projects* is cleared here — a
    fourth one belongs on this list too. Today that is three: the active
    project (with the default-project name it carries), the account-wide
    workspace/project index, and the session's own project listing.

    The session listing is the one that decides which first path segment names a
    project (``addressable_projects``), so leaving it behind made a project
    created mid-session unaddressable by name and a deleted one keep routing to
    its dead external_id in identifier detection, which reads the same mount
    table (#1432 review).

    Deliberately NOT cleared: ``active_workspace`` and ``available_workspaces``
    hold workspace metadata — tenant id, slug, type — which no project
    lifecycle change touches, and no MCP tool creates or deletes a workspace.
    """
    await _clear_cached_active_project(context)
    await invalidate_workspace_project_index(context)
    # Defined beside the cache it clears, in the project-qualified routing
    # section below.
    await invalidate_session_project_list(context)


async def _fetch_workspace_project_entries(
    workspace: WorkspaceInfo,
    context: Optional[Context] = None,
    *,
    identity: dict[str, str] | None = None,
) -> tuple[WorkspaceProjectEntry, ...]:
    """Fetch projects for one workspace and tag each project with workspace metadata.

    ``identity`` is the discovery run's already-derived cache identity, so a
    fan-out over several workspaces shares one slow credential derivation.
    """
    from basic_memory.mcp.async_client import (
        build_discovery_timeout,
        get_client,
        get_cloud_proxy_client,
        is_factory_mode,
    )
    from basic_memory.mcp.clients import ProjectClient

    config = ConfigManager().config
    # Trigger: a contextless CLI run routing a project in this workspace.
    # Why: one `GET /v2/projects/` per workspace per invocation is the fan-out
    #   #2251 measured; the listing changes rarely, and the TTL bounds how long
    #   a new project stays invisible.
    # Outcome: a fresh cached listing answers with no HTTP call.
    use_disk_cache = context is None and not is_factory_mode()
    if use_disk_cache:
        cached_projects = await read_cached_projects(config, workspace.tenant_id, identity=identity)
        if cached_projects is not None:
            return tuple(
                WorkspaceProjectEntry(workspace=workspace, project=project)
                for project in cached_projects
            )

    client_context = (
        get_client(workspace=workspace.tenant_id)
        if is_factory_mode()
        else get_cloud_proxy_client(
            workspace=workspace.tenant_id, timeout=build_discovery_timeout()
        )
    )

    async with client_context as client:
        project_list = await ProjectClient(client).list_projects()

    default_permalink = (
        generate_permalink(project_list.default_project) if project_list.default_project else None
    )
    entries: list[WorkspaceProjectEntry] = []
    for project in project_list.projects:
        entry_project = project
        if default_permalink and project.permalink == default_permalink and not project.is_default:
            entry_project = project.model_copy(update={"is_default": True})
        entries.append(WorkspaceProjectEntry(workspace=workspace, project=entry_project))

    if use_disk_cache:
        # The default-project correction above is part of what a warm run has to
        # see, so cache the corrected entries rather than the raw listing.
        await write_cached_projects(
            config, workspace.tenant_id, [entry.project for entry in entries], identity=identity
        )

    if context:  # pragma: no cover
        await context.info(
            f"Discovered {len(entries)} cloud projects in workspace {workspace.slug}"
        )

    return tuple(entries)


async def _ensure_workspace_project_index(
    context: Optional[Context] = None,
    *,
    force_refresh: bool = False,
    workspace_scope: Optional[str] = None,
) -> WorkspaceProjectIndex:
    """Build or load the session-local workspace/project lookup index.

    force_refresh bypasses the cached index and rebuilds from discovery —
    used by resolve_workspace_project_identifier when a lookup misses (#956).
    For a contextless run it drops the on-disk discovery too: with no session
    state to bypass, the file would otherwise answer the retry with the same
    stale payload.

    workspace_scope is the workspace half of a '<workspace>/<project>' spelling.
    When it names a workspace, discovery lists that workspace's projects and no
    other's, which is the fan-out #2251 reported. The result is then a partial
    index, marked scoped_workspace: it is never stored in session state, where a
    later unqualified lookup would see one workspace and silently misroute, and
    it refuses a reading that needs every workspace to decide (the
    whole-permalink fallback), so the caller widens once before accepting it.
    """
    if force_refresh and context is None:
        # Trigger: a contextless lookup missed, so the caller retried with force_refresh.
        # Why: the on-disk discovery is what answered the first attempt, and there
        #   is no session state whose bypass would reach the network.
        # Outcome: clear the file; the fetch below re-lists and the write restores it.
        await clear_discovery_cache()

    if context and not force_refresh:
        cached_raw = await context.get_state(_WORKSPACE_PROJECT_INDEX_STATE_KEY)
        cached_index = _workspace_project_index_from_state(cached_raw)
        if cached_index is not None:
            return cached_index

    # Trigger: a contextless CLI run, where one index build reads and writes the
    #   discovery cache up to four times (both sections, read and write).
    # Why: the credential fingerprint is a deliberately slow PBKDF2 derivation,
    #   and holding it in a module-level memo would keep the raw token alive
    #   for the process; deriving it here costs one derivation per run.
    # Outcome: the derived identity is threaded into every cache call below. A
    #   hosted run (context) or a factory-mode client keeps session state and
    #   resolves its own credentials, so it never derives eagerly.
    from basic_memory.mcp.async_client import is_factory_mode

    identity = (
        await cache_identity(ConfigManager().config)
        if context is None and not is_factory_mode()
        else None
    )

    workspaces = await _workspaces_for_qualified_scope(
        context, identity=identity, workspace_scope=workspace_scope
    )
    if not workspaces:
        raise ValueError(
            "No accessible workspaces found for this account. "
            "Ensure you have an active subscription and tenant access."
        )

    # Trigger: the identifier named a workspace ('<workspace>/<project>').
    # Why: the workspace half is checked against the list just fetched, so the
    #   scoped sweep costs no extra discovery call; a segment that matches no
    #   workspace (or an ambiguous display name) has to fall back, because
    #   'acme/docs' may equally be a project whose own name contains '/'.
    # Outcome: only that workspace's projects are listed, or, on a fallback, all.
    scoped_workspace = (
        _match_workspace_scope(workspaces, workspace_scope) if workspace_scope is not None else None
    )

    fetch_targets = (scoped_workspace,) if scoped_workspace is not None else workspaces
    fetched_results = await asyncio.gather(
        *[
            _fetch_workspace_project_entries(workspace, context=context, identity=identity)
            for workspace in fetch_targets
        ],
        return_exceptions=True,
    )
    entries_list: list[WorkspaceProjectEntry] = []
    failed_workspaces: list[FailedWorkspace] = []
    successful_fetches = 0
    for workspace, result in zip(fetch_targets, fetched_results, strict=True):
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            # Trigger: one workspace project listing failed during a multi-workspace index.
            # Why: a transient or unauthorized tenant should not break qualified routing for
            #   healthy workspaces, but unqualified routing still needs to know the index is partial.
            # Outcome: keep successful workspace entries and record the failed workspace,
            #   with the server's reason so later errors can say what to do.
            failed_workspaces.append(
                FailedWorkspace(workspace=workspace, reason=str(result) or type(result).__name__)
            )
            logger.warning(
                f"Cloud project discovery failed for workspace {workspace.slug} "
                f"({workspace.tenant_id}): {result}"
            )
            if context:  # pragma: no cover
                await context.info(
                    f"Cloud project discovery failed for workspace {workspace.slug}; "
                    "continuing with other workspaces"
                )
            continue

        workspace_entries = result
        successful_fetches += 1
        entries_list.extend(workspace_entries)

    entries = tuple(entries_list)
    index = _build_workspace_project_index(
        workspaces,
        entries,
        failed_workspaces=tuple(failed_workspaces),
        scoped_workspace=scoped_workspace,
    )
    if failed_workspaces and successful_fetches == 0 and scoped_workspace is None:
        # Trigger: every workspace in a full sweep failed. A scoped sweep asks one
        #   workspace, so its failure stays in the index instead: the lookup reports
        #   it as a miss with the workspace's own reason, and the retry widens to
        #   the full index, which is what decides the error the caller finally sees.
        raise ValueError(
            "Unable to discover projects in any accessible workspace. "
            f"Failed workspaces: {index.failure_summary}"
        )

    # Trigger: discovery covered only the scoped workspace.
    # Why: this index is a partial view; caching it would make a later unqualified
    #   lookup, or the default-project search, see one workspace and misroute.
    # Outcome: only a full index is stored in session state.
    if context and scoped_workspace is None:
        await context.set_state(
            _WORKSPACE_PROJECT_INDEX_STATE_KEY,
            _workspace_project_index_to_state(index),
        )

    return index


async def ensure_workspace_project_index(
    context: Optional[Context] = None,
) -> WorkspaceProjectIndex:
    """Public wrapper for loading the session-local workspace/project lookup index."""
    return await _ensure_workspace_project_index(context=context)


def _match_workspace_scope(
    workspaces: tuple[WorkspaceInfo, ...],
    workspace_identifier: str,
) -> Optional[WorkspaceInfo]:
    """The workspace a qualified identifier names, or None when it names none.

    None also covers an ambiguous display name: the scoped read cannot pick one,
    and guessing would run the call against a tenant the caller did not single
    out, so the full index answers instead — its lookup raises the ambiguity.
    """
    try:
        return _find_workspace_identifier(workspaces, workspace_identifier)
    except ValueError:
        return None


async def resolve_workspace_project_identifier(
    project: str,
    context: Optional[Context] = None,
) -> WorkspaceProjectEntry:
    """Resolve a project by external_id (UUID), qualified name, or unqualified name.

    A '<workspace>/<project>' spelling names its workspace, so discovery lists that
    workspace alone: no other workspace can hold the project it names (#2251).
    Everything else — a UUID, a bare name — still sweeps every workspace, because
    only the sweep can say where it lives.

    A miss is retried once against the full index. That pays for the fan-out only
    when the first reading was wrong, and it is what keeps a project literally
    named 'acme/docs' reachable: it lives in whichever workspace holds it, which
    the qualified reading never looked at. A scoped index is partial, so a
    reading that needs every workspace to decide — the whole-permalink fallback,
    where 'ws/main' may be a project of that name in any workspace — reports a
    miss there and is only accepted on the widened, full index.
    """
    workspace_identifier, _project_identifier = _split_qualified_project_identifier(project)
    if workspace_identifier is None:
        index = await _ensure_workspace_project_index(context=context)
    else:
        index = await _ensure_workspace_project_index(
            context=context, workspace_scope=workspace_identifier
        )
    try:
        return await _resolve_workspace_project_from_index(index, project, context)
    except WorkspaceProjectLookupMiss:
        # Trigger: the lookup missed the session-cached index.
        # Why: a miss is exactly the signal the cache may be stale — projects
        #   created out-of-band (CLI, a teammate in a shared workspace) post-date
        #   the index built at session start (#956).
        # Outcome: rebuild the index once and retry; a second miss is authoritative
        #   and its error (with the refreshed project list) propagates.
        logger.info(
            f"Workspace project lookup missed for '{project}'; refreshing index and retrying"
        )
        refreshed = await _ensure_workspace_project_index(context=context, force_refresh=True)
        return await _resolve_workspace_project_from_index(refreshed, project, context)


async def _default_workspace_project_entry(
    context: Optional[Context] = None,
) -> WorkspaceProjectEntry | None:
    """Return the default project from the default cloud workspace, when available."""
    index = await _ensure_workspace_project_index(context=context)
    default_workspace = next(
        (workspace for workspace in index.workspaces if workspace.is_default),
        None,
    )
    if default_workspace is None:
        return None

    default_entries = [
        entry
        for entry in index.entries
        if entry.workspace.tenant_id == default_workspace.tenant_id and entry.project.is_default
    ]
    return default_entries[0] if default_entries else None


async def _workspace_metadata_by_tenant_id(
    tenant_id: str,
    context: Optional[Context] = None,
) -> WorkspaceInfo | None:
    """Return non-index workspace metadata for a configured tenant id."""
    cached_workspace = await _get_cached_active_workspace(context)
    if cached_workspace and cached_workspace.tenant_id == tenant_id:
        return cached_workspace

    if cached_workspace and context:
        # Trigger: the configured workspace_id differs from cached workspace metadata.
        # Why: tenant_id routes the request, but stale workspace slug/type would corrupt
        #   memory URL normalization and canonical permalink headers.
        # Outcome: drop stale metadata and route without permalink decoration.
        await context.set_state("active_workspace", None)

    if context:
        cached_raw = await context.get_state("available_workspaces")
        if isinstance(cached_raw, list):
            for item in cached_raw:
                if not isinstance(item, dict):
                    continue
                workspace = WorkspaceInfo.model_validate(item)
                if workspace.tenant_id == tenant_id:
                    return workspace

    if _workspace_provider is not None:
        # Trigger: the hosting runtime can provide workspace metadata directly.
        # Why: configured workspace_id is already sufficient for tenant routing, but
        #   canonical organization permalinks also need slug/type context.
        # Outcome: use the injected runtime seam without loading the workspace project index.
        workspace = next(
            (
                workspace
                for workspace in await get_available_workspaces(context=context)
                if workspace.tenant_id == tenant_id
            ),
            None,
        )
        if workspace is None:
            raise ValueError(
                f"Configured workspace_id '{tenant_id}' was not returned by the workspace "
                "metadata provider. Reconfigure the project workspace or retry after "
                "workspace metadata recovers."
            )
        return workspace

    return None


async def resolve_workspace_parameter(
    workspace: Optional[str] = None,
    context: Optional[Context] = None,
) -> WorkspaceInfo:
    """Resolve workspace using explicit input, session cache, and cloud discovery."""
    with logfire.span(
        "routing.resolve_workspace",
        workspace_requested=workspace is not None,
        has_context=context is not None,
    ):
        if context:
            cached_raw = await context.get_state("active_workspace")
            if isinstance(cached_raw, dict):
                cached_workspace = WorkspaceInfo.model_validate(cached_raw)
                if workspace is None or workspace_matches_exact_identifier(
                    cached_workspace, workspace
                ):
                    logger.debug(
                        f"Using cached workspace from context: {cached_workspace.tenant_id}"
                    )
                    return cached_workspace

        workspaces = await get_available_workspaces(context=context)
        if not workspaces:
            raise ValueError(
                "No accessible workspaces found for this account. "
                "Ensure you have an active subscription and tenant access."
            )

        selected_workspace: WorkspaceInfo | None = None

        if workspace:
            matches = [item for item in workspaces if workspace_matches_identifier(item, workspace)]
            if not matches:
                raise ValueError(
                    f"Workspace '{workspace}' was not found.\n"
                    f"Available workspaces:\n{format_workspace_choices(workspaces)}"
                )
            if len(matches) > 1:
                raise ValueError(
                    f"Workspace '{workspace}' matches multiple workspaces. "
                    "Choose one of these matching workspaces by slug or tenant_id:\n"
                    f"{format_workspace_selection_choices(matches)}"
                )
            selected_workspace = matches[0]
        elif len(workspaces) == 1:
            selected_workspace = workspaces[0]
        else:
            raise ValueError(
                "Multiple workspaces are available. Ask the user which workspace to use, then retry "
                "with the 'workspace' argument set to the tenant_id or unique name/slug/type.\n"
                f"Available workspaces:\n{format_workspace_choices(workspaces)}"
            )

        await _set_cached_active_workspace(context, selected_workspace)
        if context:
            logger.debug(f"Cached workspace in context: {selected_workspace.tenant_id}")

        return selected_workspace


async def get_active_project(
    client: AsyncClient,
    project: Optional[str] = None,
    context: Optional[Context] = None,
    headers: HeaderTypes | None = None,
) -> ProjectItem:
    """Get and validate project, setting it in context if available.

    Args:
        client: HTTP client for API calls
        project: Optional project name (resolved using hierarchy)
        context: Optional FastMCP context to cache the result

    Returns:
        The validated project item

    Raises:
        ValueError: If no project can be resolved
        HTTPError: If project doesn't exist or is inaccessible
    """
    with debug_span(
        "routing.validate_project",
        requested_project=project,
        has_context=context is not None,
    ):
        # Deferred import to avoid circular dependency with tools
        from basic_memory.mcp.api_calls import call_query

        cached_project = await _get_cached_active_project(context)
        if cached_project and _project_matches_identifier(cached_project, project):
            logger.debug(f"Using cached project from context: {cached_project.name}")
            return cached_project

        resolved_project = await resolve_project_parameter(project, context=context)
        if not resolved_project:
            project_names = await get_project_names(client, headers)
            raise ValueError(
                "No project specified. "
                "Either set 'default_project' in config, or use 'project' argument.\n"
                f"Available projects: {project_names}"
            )

        project = resolved_project

        if cached_project and _project_matches_identifier(cached_project, project):
            logger.debug(f"Using cached project from context: {cached_project.name}")
            return cached_project

        # Validate project exists by calling API
        logger.debug(f"Validating project: {project}")
        response = await call_query(
            client,
            "/v2/projects/resolve",
            json={"identifier": project},
            headers=headers,
        )
        resolved = ProjectResolveResponse.model_validate(response.json())
        active_project = ProjectItem(
            id=resolved.project_id,
            external_id=resolved.external_id,
            name=resolved.name,
            path=resolved.path,
            is_default=resolved.is_default,
        )

        # Cache in context if available
        await _set_cached_active_project(context, active_project)
        if context:
            logger.debug(f"Cached project in context: {project}")

        logger.debug(f"Validated project: {active_project.name}")
        return active_project


async def _active_project_for_workspace_entry(
    entry: WorkspaceProjectEntry,
    context: Optional[Context] = None,
) -> ProjectItem:
    """Return the project a workspace-index entry already names.

    The discovery listing the entry came from carries the whole ``ProjectItem``,
    so asking ``QUERY /v2/projects/resolve`` for it only re-answers what the
    caller holds — a third discovery round-trip for a call that already has the
    answer (#2251). A cached project counts only when its external id is the
    entry's, so a same-named project cached earlier in the session is never
    reused.
    """
    cached_project = await _get_cached_active_project(context)
    if cached_project is not None and cached_project.external_id == entry.project.external_id:
        return cached_project
    await _set_cached_active_project(context, entry.project)
    return entry.project


async def resolve_project_and_path(
    client: AsyncClient,
    identifier: str,
    project: Optional[str] = None,
    context: Optional[Context] = None,
    headers: HeaderTypes | None = None,
) -> tuple[ProjectItem, str, bool]:
    """Resolve project and normalized path for memory:// identifiers.

    Returns:
        Tuple of (active_project, normalized_path, is_memory_url)
    """
    is_memory_url = identifier.strip().startswith("memory://")
    config = ConfigManager().config
    include_project = config.permalinks_include_project if is_memory_url else None
    with logfire.span(
        "routing.resolve_memory_url",
        is_memory_url=is_memory_url,
        requested_project=project,
        include_project_prefix=include_project,
    ):
        if not is_memory_url:
            active_project = await get_active_project(client, project, context, headers)
            return active_project, identifier, False

        normalized_path = normalize_project_reference(memory_url_path(identifier))
        cached_project = await _get_cached_active_project(context)
        cached_workspace = await _get_cached_active_workspace(context)
        if cached_project and cached_workspace:
            workspace_prefix = generate_permalink(cached_workspace.slug)
            qualified_prefix = f"{workspace_prefix}/{cached_project.permalink}"
            if normalized_path == qualified_prefix or normalized_path.startswith(
                f"{qualified_prefix}/"
            ):
                remainder = (
                    ""
                    if normalized_path == qualified_prefix
                    else normalized_path.removeprefix(f"{qualified_prefix}/")
                )
                resolved_path = _canonical_memory_path_for_workspace(
                    workspace_slug=cached_workspace.slug,
                    workspace_type=cached_workspace.workspace_type,
                    project_permalink=cached_project.permalink,
                    remainder=remainder,
                )
                return cached_project, resolved_path, True

        workspace_context = current_workspace_permalink_context()
        if workspace_context and project:
            workspace_prefix = generate_permalink(workspace_context.workspace_slug)
            # Strip only this workspace's own slug. Guessing that the first
            # segment of `project` is a workspace mangles a project whose name
            # contains '/' ('Research/2026' -> '2026'), and the workspace here
            # is known, so nothing has to be inferred.
            project_permalink = generate_permalink(project).removeprefix(f"{workspace_prefix}/")
            qualified_prefix = f"{workspace_prefix}/{project_permalink}"
            if normalized_path == qualified_prefix or normalized_path.startswith(
                f"{qualified_prefix}/"
            ):
                active_project = await get_active_project(client, project, context, headers)
                remainder = (
                    ""
                    if normalized_path == qualified_prefix
                    else normalized_path.removeprefix(f"{qualified_prefix}/")
                )
                resolved_path = _canonical_memory_path_for_workspace(
                    workspace_slug=workspace_context.workspace_slug,
                    workspace_type=workspace_context.workspace_type,
                    project_permalink=project_permalink,
                    remainder=remainder,
                )
                return active_project, resolved_path, True

        include_project = config.permalinks_include_project

        # --- The routed project claims its own prefix, with no lookup at all ---
        # Trigger: the URL's leading segments spell the project this call is
        #   already routed to.
        # Why: a project name may contain '/', so how many segments its prefix
        #   spans is a fact about that project, not about the string.
        #   _split_project_prefix guesses one segment, so
        #   'memory://research/2026/notes/x' offered 'research' to the resolver
        #   below — which, in a config that also holds a project named
        #   'research', answered with that one, returned it as the active
        #   project, and cached it over the project the client was opened for
        #   (#1432). The identity needed to settle this is already in hand, so
        #   claim it with the same splitter every other project set uses.
        # Outcome: the remainder is what is left after the segments the project
        #   really spans, and no /v2/projects/resolve round trip is spent.
        if cached_project is not None:
            claimed = _split_project_permalink_prefix(
                normalized_path,
                # Both spellings _project_matches_identifier accepted, so the
                # widening is in how many segments match, not in which names do.
                (generate_permalink(cached_project.name), cached_project.permalink),
            )
            # A prefix with no remainder names the project itself, not a path in
            # it: 'memory://main' stays a note called 'main' in the active
            # project, exactly as _split_project_prefix's shape check required.
            if claimed is not None and claimed[1]:
                claimed_prefix, remainder = claimed
                resolved_project = await resolve_project_parameter(claimed_prefix, context=context)
                if resolved_project and generate_permalink(resolved_project) != claimed_prefix:
                    raise ValueError(
                        f"Project is constrained to '{resolved_project}', cannot use '{claimed_prefix}'."
                    )

                resolved_path = _canonical_memory_path_for_active_route(
                    cached_project,
                    remainder,
                    include_project=include_project,
                    cached_workspace=cached_workspace,
                )
                return cached_project, resolved_path, True

        project_prefix, remainder = _split_project_prefix(normalized_path)
        # Trigger: memory URL begins with a potential project segment that is not
        #   the routed project's own.
        # Why: allow project-scoped memory URLs without requiring a separate project parameter
        # Outcome: attempt to resolve the prefix as a project and route to it.
        #   No set in hand names this project, so this branch resolves a *name*
        #   through the API and keeps the single-segment guess: a project whose
        #   permalink spans several segments is reachable through every caller
        #   that detects its prefix first (all of them do), and buying the
        #   multi-segment reading here too would mean a project-list fetch on
        #   every cross-project memory:// read, on top of the resolve it already
        #   costs.
        if project_prefix:
            # Deferred: ToolError lives in FastMCP's runtime, which must not load at CLI startup (#886).
            from fastmcp.exceptions import ToolError

            try:
                from basic_memory.mcp.api_calls import call_query

                response = await call_query(
                    client,
                    "/v2/projects/resolve",
                    json={"identifier": project_prefix},
                    headers=headers,
                )
                resolved = ProjectResolveResponse.model_validate(response.json())
            except ToolError as exc:
                error_message = str(exc).lower()
                project_route_missing = "project not found" in error_message
                project_route_hidden_by_scope = (
                    "does not have access to this project" in error_message
                    and cached_project is not None
                    and _project_matches_identifier(cached_project, project)
                )
                if not project_route_missing and not project_route_hidden_by_scope:
                    raise
            else:
                resolved_project = await resolve_project_parameter(project_prefix, context=context)
                if resolved_project and generate_permalink(resolved_project) != generate_permalink(
                    project_prefix
                ):
                    raise ValueError(
                        f"Project is constrained to '{resolved_project}', cannot use '{project_prefix}'."
                    )

                active_project = ProjectItem(
                    id=resolved.project_id,
                    external_id=resolved.external_id,
                    name=resolved.name,
                    path=resolved.path,
                    is_default=resolved.is_default,
                )
                await _set_cached_active_project(context, active_project)

                resolved_path = _canonical_memory_path_for_active_route(
                    active_project,
                    remainder,
                    include_project=include_project,
                    cached_workspace=cached_workspace,
                )
                return active_project, resolved_path, True

        # Trigger: memory URL has no resolvable project route segment
        # Why: preserve active-project behavior while honoring workspace paths
        # Outcome: normalize against the already-selected local/cloud route
        active_project = await get_active_project(client, project, context, headers)
        resolved_path = _canonical_memory_path_for_active_route(
            active_project,
            normalized_path,
            include_project=include_project,
            cached_workspace=cached_workspace,
        )
        return active_project, resolved_path, True


@dataclass(frozen=True)
class DetectedProjectRoute:
    """The project an identifier's leading segments name, plus the id that pins it.

    ``project`` is the routing identifier callers hand to ``get_project_client``;
    ``project_id`` is the external_id of the exact project that claimed the
    segments, or None for a locally routed session, whose config holds no UUIDs
    and which has no second workspace to be confused with. Callers pass both,
    the way path routing passes ``ProjectPathRoute``'s pair: a project name is
    unique only inside one workspace, so handing on the name alone lets it be
    re-resolved against a different accessible workspace that happens to hold
    the same permalink (#1432).
    """

    project: str
    project_id: Optional[str] = None


async def detect_project_from_memory_url_prefix(
    identifier: str,
    config: BasicMemoryConfig,
    context: Optional[Context] = None,
) -> Optional[DetectedProjectRoute]:
    """Resolve a project from a memory URL prefix, including workspace-qualified URLs."""
    if not identifier.strip().startswith("memory://"):
        return None

    return await detect_project_from_identifier_prefix(identifier, config, context=context)


# Workspace discovery is best-effort for prefix detection: an identifier that
# names no reachable workspace/project simply stays unrouted, because it may not
# have meant a workspace at all. Anything outside this set is a real failure and
# propagates.
_WORKSPACE_DISCOVERY_FALLBACK_ERRORS = (
    "not found",
    "no accessible workspaces",
    "unable to discover",
)


async def detect_project_from_identifier_prefix(
    identifier: str,
    config: BasicMemoryConfig,
    context: Optional[Context] = None,
) -> Optional[DetectedProjectRoute]:
    """Resolve a project from a plain permalink, memory URL, or workspace route prefix.

    Detection, not resolution. A leading segment that names no project is the
    normal case on this surface — 'specs/search-spec' is an ordinary permalink,
    and a search query is arbitrary text — so the answer for it is None and the
    caller's active/default project applies. That is why these tools do not
    adopt path routing's refusal rule (#1421): there a first segment naming
    nothing is an error, here it is the common input.

    What they do adopt is the *set*, and its precedence. A path-shaped
    identifier names a project only when a project set the session already holds
    claims its leading segments, and every set is claimed by the same
    ``split_project_permalink_prefix``, so how many segments a project spans
    stays a fact about the known projects rather than a guess about the string:

    1. the local config (``detect_project_from_url_prefix``), free to read;
    2. ``addressable_projects`` — the session's own projects, the same set
       ``resolve_project_path_route`` routes by. In a
       hosted session that listing comes from the session's own tenant route, so
       it is exactly the projects of the workspace this session is bound to;
    3. then, and only then, an explicitly workspace-qualified
       '<workspace>/<project>/<path>' route, for projects in workspaces this
       session's own route does not list.

    Addressable projects before workspace routes is
    ``resolve_project_path_route``'s order, for its reason: only one reading of
    '<name>/...' can win, and a project prefix that tool output emits must
    address that project, or a returned path resolves somewhere else. Reading it
    the other way here meant `bm_list("team/docs")` and
    `bm_read("team/docs/x")` disagreed about what 'team' named. It is also
    the cheaper order — a mount hit never builds the account-wide workspace
    index at all.

    Nothing is resolved by *searching* for a name. The deleted fallback did: it
    split one leading segment off and handed it to the account-wide workspace
    index, which answered with a project in whichever accessible workspace held
    that permalink — preferring the ``is_default`` workspace when several did.
    An ordinary project-relative path therefore read another workspace's
    same-named project, silently (#1432), and a project whose permalink spans
    two segments ('Research/2026') was unreachable, because one segment was all
    the split ever offered.
    """
    local_project = detect_project_from_url_prefix(identifier, config)
    if local_project is not None:
        return DetectedProjectRoute(project=local_project)

    normalized_identifier = normalize_project_reference(_identifier_path(identifier)).strip("/")
    if "/" not in normalized_identifier:
        # Trigger: plain text search query or single-segment title/permalink.
        # Why: cloud project discovery can build a workspace index; only path-shaped
        #   identifiers carry enough structure to justify that cost.
        # Outcome: keep unqualified search/title input on the active/default project route.
        return None

    # --- Rule 2: the session's own mount table, when it is not the local config ---
    # Trigger: this session's own project-less route is a tenant, so its mounts
    #   live in that tenant's project listing rather than in local config.
    # Why: a locally routed session's mount table IS ``config.projects``, which
    #   rule 1 just claimed against with this same splitter, so asking again
    #   there is provably the same answer for no reason. A cloud session's local
    #   config holds at most a placeholder, so rule 1 saw nothing and this is the
    #   first set that can speak for it.
    # Outcome: leading segments naming an addressable project route there, with
    #   the mount's id so the name is never re-resolved elsewhere. One
    #   per-request memoized listing, and no workspace discovery at all.
    # ``addressable_projects``/``_claim_mount_prefix`` are defined in the
    # project-qualified routing section below; one mount table serves both.
    if _session_routes_to_cloud():
        claimed = _claim_mount_prefix(
            normalized_identifier,
            await addressable_projects(context=context),
        )
        # A claim with no remainder names the project itself, not a path in it —
        # a bare project name is a title to look up, not a route.
        # ``detect_project_from_url_prefix`` holds the same line for rule 1.
        if claimed is not None and claimed[1]:
            mount, _ = claimed
            return DetectedProjectRoute(project=mount.name, project_id=mount.external_id)

    # --- Rule 3: an explicitly workspace-qualified route ---
    if not _workspace_identifier_discovery_available(identifier, config):
        return None

    try:
        workspace_resolution = await resolve_workspace_qualified_identifier(
            identifier,
            context=context,
        )
    except ValueError as exc:
        message = str(exc).lower()
        if any(error in message for error in _WORKSPACE_DISCOVERY_FALLBACK_ERRORS):
            return None
        raise

    if workspace_resolution is None:
        return None
    # The entry is already in hand, so the external_id rides along for the same
    # reason the mount table's does: the qualified *name* alone could be
    # re-resolved against a workspace holding a project literally named
    # '<workspace>/<project>'.
    return DetectedProjectRoute(
        project=workspace_resolution.project_identifier,
        project_id=workspace_resolution.entry.project.external_id,
    )


# --- Project-qualified path routing (#1415) ---
# Projects are mount points: '<project>/path' inputs route to that project so
# tool inputs accept exactly the prefixed identifiers tool outputs and stored
# permalinks produce. One resolver serves the bm_* tools (through
# open_project_target) and, through them, the CLI verbs.
#
# The set a prefix is matched against is one set (addressable_projects), so
# every project a tool names in its output is reachable by name, and an
# unqualified reference in a many-project workspace refuses instead of picking a
# default (#1421).
#
# Precedence: addressable projects win the leading path segments, ahead of
# workspace-qualified '<workspace>/<project>/<path>' parsing. A project permalink
# can also be an accessible workspace's slug, and only one reading of '<name>/...'
# can win. Mount-wins keeps the paths tools emit honest — a project prefix in
# tool output must address that project, or a returned path resolves somewhere
# else, which is worse than not routing it at all. "Segments", plural: a project
# name may contain '/', so its permalink can span more than one.
#
# Route versus path is inherently ambiguous, so the answer is a precedence
# order, not a parser. 'acme/docs/foo' is a well-formed workspace route AND a
# well-formed folder path inside the caller's own project; no analysis of the
# string, and no amount of knowing which projects exist, recovers which the
# caller meant. One question settles it: does the call already say which project
# it means?
#
#   1. An explicit project (param, env constraint, or project_id) says so. The
#      whole path is inside that project and nothing reroutes, strips or refuses
#      it: a leading folder is always a folder, even when it spells that project
#      or another project's name (#2219). The caller already resolved the
#      ambiguity, so there is nothing left to infer or agree about.
#   2. Otherwise the leading segments are read as a route, but only when they
#      name an accessible workspace AND a project inside it. A path that merely
#      looks workspace-shaped ('notes/2026/foo') matches nothing and stays
#      relative on its own.
#
# Rule 2 deliberately does not depend on how many projects the session mounts.
# It did briefly, to keep a coincidentally workspace-shaped relative path at
# home in a one-mount session; that made the qualified paths this layer *itself*
# emits unroutable there, since replaying one without the project argument read
# the sole mount's same-named path instead. Both readings are a silent
# wrong-project read, so the tie breaks on whose string it is: the emitted
# canonical form is ours and must route back, while a user-typed path that
# collides with a real workspace and project has an explicit, documented fix in
# rule 1. Coincidence loses to the address we published.
#
# Rule 3 (mounts) sits above all of this: an addressable project's permalink
# always addresses that project.
#
# The cost of that choice, stated plainly: when a project's permalink equals an
# accessible workspace's slug, that workspace's OTHER projects lose their
# qualified path spelling. With 'team' an addressable project, 'team/docs/x' is
# project 'team', path 'docs/x' — never workspace 'team', project 'docs'. Those
# projects stay addressable through the project param (project='team/docs' with
# the project-relative path 'x'), so nothing becomes unreachable — only
# differently spelled.


@dataclass(frozen=True)
class ProjectPathRoute:
    """Effective routing for one tool call: project params + project-relative path.

    ``stripped=False`` means the input carried no recognized project prefix:
    ``path`` is the caller's input byte-for-byte and ``project`` is the
    explicit value that was passed (or None, meaning the existing default
    resolution chain applies — only reachable when the session addresses at
    most one project; several addressable projects refuse instead). A supplied
    project always lands here, so a caller that named its project gets its path
    back untouched.
    ``stripped=True`` means a project prefix was recognized on an
    omitted-project route: ``project``
    is the canonical config name (or workspace-qualified name) and ``path`` is
    the remainder with no leading slash, "" meaning the project root.

    ``project_id`` is the effective external_id for the call — the caller's own
    when they passed one, otherwise the id of the addressable project that
    claimed the prefix. Callers pass both fields to ``get_project_client``
    verbatim; the id is what keeps a mount bound to the workspace that listed it,
    since a
    bare project name can name a different project in another accessible
    workspace (#1421).
    """

    project: Optional[str]
    path: str
    stripped: bool
    project_id: Optional[str] = None


class UnqualifiedPathRefusedError(ValueError):
    """Unqualified input matched no project in a workspace that addresses several."""


class AmbiguousMountError(ValueError):
    """Two addressable projects share one permalink, so a path names both."""


@dataclass(frozen=True)
class AddressableProject:
    """One project this session can route to by name.

    ``name`` is the routing identifier handed to ``get_project_client`` and
    ``permalink`` is the path prefix agents copy out of tool output. A cloud
    session also carries ``external_id``: project names are unique only inside
    one workspace, so the UUID is the only identifier that pins a mount to the
    workspace whose listing returned it. A locally routed session reads its
    mounts from config, which holds no UUIDs, and has no second workspace to be
    confused with, so ``external_id`` is None there.
    """

    name: str
    permalink: str
    external_id: Optional[str] = None


# The session's own project listing. Path routing and identifier detection ask
# the same question, so it is memoized — but in *session* state, which fastmcp keys by
# session id and persists across tool calls, not for one request as this comment
# used to claim. That is the whole finding: a project created out of band — by a
# teammate, or by the CLI — stayed invisible for the life of the session,
# because in-session invalidation only covers changes this session caused.
_SESSION_PROJECT_LIST_STATE_KEY = "session_project_list"
# Written whenever the listing above is fetched, so its age is a fact rather
# than an assumption. A separate key on purpose: folding a timestamp into the
# stored ProjectList would break a live session whose state was written by the
# previous deploy.
_SESSION_PROJECT_LIST_FETCHED_AT_STATE_KEY = "session_project_list_fetched_at"

# How long a session may answer from that snapshot before a read refetches it.
#
# Age is the trigger, deliberately, and not a lookup miss. The sibling snapshot
# does refresh on a miss (resolve_workspace_project_identifier, #956) because
# its miss is terminal: an explicitly named project that must resolve or raise,
# so the retry costs one listing per *failing* call. A miss against the mount
# table is the ordinary answer instead — most path-shaped identifiers
# ('specs/search-spec') are not project references at all, which is exactly why
# detection returns None for them rather than refusing — so a miss-triggered
# refresh would put a fetch on the hottest path in the tool surface and let one
# non-existent identifier drive a listing per lookup.
#
# An age bound cannot be influenced by what the caller asks for. Whatever
# arrives, a session spends at most one extra project listing per interval, and
# a session that never reads spends none. It is also strictly less than this
# code path used to cost: before #1432 an unqualified prefix rebuilt the whole
# account-wide workspace index — a control-plane call plus one listing per
# accessible workspace — on *every* miss.
#
# Applied in the loader rather than at a call site, so identifier detection and
# the path resolver get the same freshness from one place.
_SESSION_PROJECT_LIST_MAX_AGE_SECONDS = 60.0


def _session_routes_to_cloud() -> bool:
    """Return True when this session's project-less client is a tenant route.

    Mirrors ``get_client()``'s own decision for a call that names no project:
    factory injection first (the hosted MCP server), then an explicit --cloud
    flag. Everything else is the local ASGI app, whose mount table is the local
    config. The distinction matters because BasicMemoryConfig always
    materializes a placeholder 'main' project, so a non-empty ``config.projects``
    proves nothing about a cloud session's real projects.
    """
    from basic_memory.mcp.async_client import (
        _explicit_routing,
        _force_local_mode,
        is_factory_mode,
    )

    return is_factory_mode() or (_explicit_routing() and not _force_local_mode())


async def invalidate_session_project_list(context: Optional[Context] = None) -> None:
    """Invalidate the cached listing of this session's own reachable projects.

    Lives beside the cache it clears, and is called from
    ``invalidate_project_caches`` — the one function that answers "a project
    changed in this session". Invalidation covers the changes this session
    caused; the age bound below covers the ones it did not.
    """
    if context:
        await context.set_state(_SESSION_PROJECT_LIST_STATE_KEY, None)
        await context.set_state(_SESSION_PROJECT_LIST_FETCHED_AT_STATE_KEY, None)


def _session_project_list_is_fresh(fetched_at: object) -> bool:
    """True when a stored fetch time is present and inside the age bound.

    A missing or non-numeric timestamp reads as stale: state written before this
    bound existed carries none, and one listing is the right price for not
    trusting a snapshot of unknown age. A timestamp in the future reads as stale
    too — hosted workers do not share a clock, and skew must expire a snapshot
    early rather than pin it forever.
    """
    if not isinstance(fetched_at, (int, float)):
        return False
    age = time.time() - fetched_at
    return 0 <= age <= _SESSION_PROJECT_LIST_MAX_AGE_SECONDS


async def _session_project_list(context: Optional[Context] = None) -> ProjectList:
    """List the projects reachable through this session's own route.

    Answers from session state while the snapshot is inside
    ``_SESSION_PROJECT_LIST_MAX_AGE_SECONDS``, and refetches once it is not, so
    every consumer of ``addressable_projects`` inherits the same bounded
    freshness without any of them holding a retry of its own.
    """
    if context:
        cached_raw = await context.get_state(_SESSION_PROJECT_LIST_STATE_KEY)
        fetched_at = await context.get_state(_SESSION_PROJECT_LIST_FETCHED_AT_STATE_KEY)
        if isinstance(cached_raw, dict) and _session_project_list_is_fresh(fetched_at):
            return ProjectList.model_validate(cached_raw)

    # Deferred imports to avoid circular dependency with the client modules.
    from basic_memory.mcp.async_client import get_client
    from basic_memory.mcp.clients import ProjectClient

    async with get_client() as client:
        project_list = await ProjectClient(client).list_projects()

    if context:
        await context.set_state(_SESSION_PROJECT_LIST_STATE_KEY, project_list.model_dump())
        # Stamped on every fetch, including a refetch that found nothing changed,
        # so a run of misses against a genuinely absent project costs one listing
        # per interval rather than one per lookup.
        await context.set_state(_SESSION_PROJECT_LIST_FETCHED_AT_STATE_KEY, time.time())
    return project_list


async def addressable_projects(
    context: Optional[Context] = None,
) -> tuple[AddressableProject, ...]:
    """Return every project this session can address, sorted by name.

    One source answers which first path segment names a project, for both the
    path resolver and identifier detection, so the two never disagree. When a
    cloud session's sources differed, it could list ``research`` and then fail
    to recognize ``research/notes/x``, silently routing it to a default project
    instead (#1421).

    A locally routed session's config IS its project set, so it answers with no
    network call. A cloud session's projects live in the tenant database and
    its local config holds only the placeholder 'main' entry, so the session's
    own project listing answers instead.
    """
    if _session_routes_to_cloud():
        project_list = await _session_project_list(context=context)
        projects = (
            AddressableProject(
                name=item.name,
                permalink=item.permalink,
                external_id=item.external_id,
            )
            for item in project_list.projects
        )
    else:
        projects = (
            AddressableProject(name=name, permalink=generate_permalink(name))
            for name in ConfigManager().config.projects
        )
    return tuple(sorted(projects, key=lambda project: project.name))


def _addressable_project_prefixes(projects: tuple[AddressableProject, ...]) -> str:
    """Render addressable projects as copyable '<permalink>/' prefixes."""
    return ", ".join(f"{permalink}/" for permalink in sorted(item.permalink for item in projects))


def _claim_mount_prefix(
    candidate: str,
    projects: tuple[AddressableProject, ...],
) -> tuple[AddressableProject, str] | None:
    """Return the mount whose permalink claims the candidate's leading segments.

    The mount table is one candidate set among several, so permalink matching
    lives in ``split_project_permalink_prefix``. The table also preserves the
    exact display name, which is the only evidence that distinguishes a project
    literally named ``docs.txt`` from a note named ``docs.txt`` in project
    ``docs``.
    """
    # Trigger: the whole candidate exactly spells an addressable display name.
    # Why: generic permalink parsing cannot distinguish an extension-bearing
    #   project name from a same-named note because both normalize to the same
    #   extension-free permalink.
    # Outcome: retain the established exact-name route to that project root;
    #   non-exact names continue through the note-safe permalink matcher.
    exact = next((project for project in projects if project.name == candidate), None)
    if exact is None:
        normalized_candidate = generate_permalink(candidate, split_extension=False)
        normalized_matches = [
            project
            for project in projects
            if generate_permalink(project.name, split_extension=False) == normalized_candidate
        ]
        exact = normalized_matches[0] if len(normalized_matches) == 1 else None
    if exact is not None:
        return exact, ""

    # Two addressable projects can share a permalink ('My Docs' beside
    # 'my-docs'). add_project refuses that now, so only a config written before
    # the check, or edited by hand, still holds one. Record the pair rather than
    # rejecting the table: an ambiguity is only a problem for the paths that
    # actually resolve to it, and failing at build time failed every route in
    # the session — including the exact-name escape hatch the error recommends,
    # which does not go through this lookup at all.
    by_permalink: dict[str, AddressableProject] = {}
    collisions: dict[str, AddressableProject] = {}
    for project in projects:
        first = by_permalink.setdefault(project.permalink, project)
        if first is not project:
            collisions.setdefault(project.permalink, project)

    claimed = _split_project_permalink_prefix(candidate, by_permalink)
    if claimed is None:
        return None
    permalink, remainder = claimed

    # This path names the duplicated permalink, so it genuinely names two
    # projects. Refuse it — silently picking one would read that project's
    # content under the other's name — and name both so the caller can act.
    duplicate = collisions.get(permalink)
    if duplicate is not None:
        raise AmbiguousMountError(
            f"projects '{by_permalink[permalink].name}' and '{duplicate.name}' share the "
            f"permalink '{permalink}', so that path names both. Rename one, or pass "
            "project= with the exact name."
        )

    return by_permalink[permalink], remainder


async def _detect_workspace_qualified_route(
    candidate: str,
    config: BasicMemoryConfig,
    context: Optional[Context] = None,
) -> tuple[str, str, str] | None:
    """Resolve an explicitly qualified '<workspace>/<project>[/<path>]' candidate.

    Returns the qualified project identifier, the project-relative remainder,
    and the resolved project's external_id, or None when the candidate does not
    spell a reachable workspace route.

    Both segments must match — the first an accessible workspace slug, the
    second a project inside *that* workspace — so this never reaches a project
    the caller did not name. Resolving only the first segment and searching
    every accessible workspace for it is what let an ordinary project-relative
    path ('notes/foo', where this session's workspace has no 'notes') route
    into another tenant's same-named project (#1421). An unqualified first
    segment now falls through to the refusal below, which names the mounts this
    session can actually address.

    Workspace-qualified memory URLs require three segments so that
    'memory://main/notes' stays readable as project 'main'. A routed path only
    reaches here after the mount table declined its leading segments, so nothing
    addressable can be meant by it and the two-segment form unambiguously names
    that project's root — without which 'ls acme/docs/notes' resolved while
    'ls acme/docs' (that same project's root) had no spelling at all.
    """
    if _split_workspace_slug_prefix(candidate) is None:
        return None
    # The pathless root gets the same permission as the path form. The
    # three-segment requirement in _workspace_identifier_discovery_available
    # guards *identifier* detection, where a two-segment string is more likely
    # an ordinary relative path than a workspace route. Here that judgement has
    # already been made: the mount table declined these segments, no project was
    # named, and several are addressable, so an unqualified path refuses anyway
    # (see the precedence order). Keeping the stricter gate only made
    # 'acme/docs/note' resolve while 'acme/docs' — that project's own root —
    # refused, in a locally routed session holding cloud credentials.
    if not _cloud_workspace_discovery_available(config) and not _local_cloud_discovery_allowed(
        config
    ):
        return None

    try:
        resolved = await _resolve_workspace_route(candidate, context=context)
    except ValueError as exc:
        if any(error in str(exc).lower() for error in _WORKSPACE_DISCOVERY_FALLBACK_ERRORS):
            return None
        raise

    if resolved is None:
        return None
    # Unlike the memory-URL caller, the pathless form is kept: a project root is
    # a legitimate thing to list. The remainder comes from the same match that
    # chose the project, so the route and the path it leaves behind can never
    # disagree about how many segments were consumed. The external_id rides
    # along for the same reason the mount table's does: this parse already knows
    # the exact entry, and handing on only the qualified *name* would let it be
    # re-resolved against a different workspace that happens to hold a project
    # literally named '<workspace>/<project>'.
    resolution, remainder = resolved
    return resolution.project_identifier, remainder, resolution.entry.project.external_id


OTHER_WORKSPACES_HINT = (
    "projects in other workspaces are addressed as '<workspace-slug>/<project>/<path>' "
    "or by project UUID; bm_project_list() lists them"
)


def _hint_for_other_workspace_project(
    entry: WorkspaceProjectEntry,
    path: str,
    addressable: tuple[AddressableProject, ...],
) -> str:
    """Name the spellings that reach one project in another workspace.

    The qualified spelling is offered only when routing would actually honor it.
    Mounts claim leading segments first, so when a mount's permalink equals the
    workspace slug, 'acme/docs/foo' reads 'docs/foo' inside the mount 'acme' instead
    of project 'docs' in workspace 'acme'. The project_id cannot be shadowed, so it
    is always offered.
    """
    qualified = f"{entry.workspace.slug}/{entry.project.permalink}/{path}"
    try:
        shadowed = _claim_mount_prefix(qualified, addressable) is not None
    except AmbiguousMountError:
        shadowed = True
    by_id = f"project_id='{entry.project.external_id}'"
    where = f"project '{entry.project.name}' is in workspace '{entry.workspace.slug}'"
    if shadowed:
        return f"{where} — use {by_id} with path '{path}'"
    return f"{where} — use '{qualified}' or {by_id}"


async def _other_workspace_hint(
    candidate: str,
    addressable: tuple[AddressableProject, ...],
    config: BasicMemoryConfig,
    context: Optional[Context] = None,
) -> str | None:
    """Teach the spelling that reaches a project the refusal could not route to (#1778).

    The refusal lists this session's mounts, and a project in another accessible
    workspace is never one of them, so an agent retrying from the message alone
    could not find the spelling that works. This names it instead.

    It only reads the workspace index; it never routes. An unqualified first segment
    must not reach another workspace on its own, or an ordinary project-relative
    path reads another workspace's same-named project (#1421). The caller has to
    choose the qualified spelling or the project_id this hint gives.

    Returns None for a session that does not route to the cloud, or for an account
    with a single workspace, so a local refusal reads as it always has. A local
    session holding cloud credentials is left out on purpose: the hint would add a
    control-plane call to its refusal path, and an unreachable control plane would
    then replace the refusal with a network error.
    """
    if not _cloud_workspace_discovery_available(config):
        return None
    # Deferred: ToolError lives in FastMCP's runtime, which must not load at CLI startup (#886).
    from fastmcp.exceptions import ToolError

    try:
        index = await _ensure_workspace_project_index(context=context)
    except ValueError as exc:
        if any(error in str(exc).lower() for error in _WORKSPACE_DISCOVERY_FALLBACK_ERRORS):
            return None
        raise
    except ToolError as exc:
        # Trigger: the control plane timed out or failed while the session's own
        #   project listing already succeeded.
        # Why: the hint only enriches the refusal; losing it must not replace the
        #   refusal with an unrelated tool failure.
        # Outcome: the refusal still lists this session's mounts, without the hint.
        logger.warning(f"Workspace discovery failed; refusing without a hint: {exc}")
        return None

    # Trigger: the refused path's leading segments spell a project in another
    #   accessible workspace.
    # Why: that project is reachable, only not by this spelling. The match uses the
    #   same longest-prefix splitter as routing, so 'research/2026/foo' names
    #   'Research/2026', not a shorter 'Research' beside it. The session's own mounts
    #   are excluded because the mount table already declined these segments.
    # Outcome: name each match with both spellings that reach it.
    own_project_ids = {project.external_id for project in addressable if project.external_id}
    other_entries = {
        permalink: tuple(
            entry for entry in entries if entry.project.external_id not in own_project_ids
        )
        for permalink, entries in index.entries_by_permalink.items()
    }
    claimed = _split_project_permalink_prefix(
        candidate, [permalink for permalink, entries in other_entries.items() if entries]
    )
    if claimed is not None:
        permalink, remainder = claimed
        path = remainder or "<path>"
        return "; ".join(
            _hint_for_other_workspace_project(entry, path, addressable)
            for entry in other_entries[permalink]
        )
    if len(index.workspaces) > 1:
        return OTHER_WORKSPACES_HINT
    return None


# --- Strict project selection (#2215) ---
# BASIC_MEMORY_MCP_PROJECT pins every call to one project, and by default a
# selector naming another project is applied silently: the call reads or writes
# the pin under a name the caller never asked for. --strict-project makes that
# a refusal. A supplied selector must prove it names the pin; when it cannot,
# the call stops before anything is looked up for the project it named.


@dataclass(frozen=True)
class PinnedProjectIdentity:
    """The pinned project as its own route resolves it, so a selector can be proven.

    Resolving the selector to compare would be the lookup strict mode forbids,
    so the only project ever resolved is the pin. ``name`` is the addressable
    name routing hands to ``get_project_client``, ``permalinks`` every spelling
    routing accepts for the pin, ``qualified`` the 'workspace/project' spelling
    this session advertises for it (a cloud route only, where the pin's
    workspace is known), and ``external_id`` the UUID that names it across
    workspaces.
    """

    name: str
    permalinks: frozenset[str]
    qualified: frozenset[str]
    external_id: str

    @property
    def spellings(self) -> frozenset[str]:
        """Every spelling that provably names the pin."""
        return frozenset({self.name, *self.permalinks, *self.qualified})


# One resolve of the pin serves every later strict call in the session, so the
# identity lives in session state beside the pin it was resolved for: a changed
# environment never reads an identity belonging to another project.
_PINNED_IDENTITY_STATE_KEY = "pinned_project_identity"

# Trigger: the pin's own identity is being resolved.
# Why: ``get_project_client`` re-enters ``resolve_project_parameter`` for the
#   pin's canonical name, and comparing claimants there would need the identity
#   that is still being computed — a recursion, not an answer.
# Outcome: a strict check made during that resolve accepts the pin's own
#   spelling instead of resolving the identity a second time.
_RESOLVING_PINNED_IDENTITY: ContextVar[bool] = ContextVar(
    "resolving_pinned_identity", default=False
)


async def enforce_project_constraint(
    selector: Optional[str],
    *,
    project_id: Optional[str] = None,
    context: Optional[Context] = None,
) -> None:
    """Refuse a selector that is not provably the project this server pins.

    Off unless ``BASIC_MEMORY_MCP_PROJECT_STRICT`` sits beside a pin, so a
    default pinned server keeps applying the pin silently and an unpinned one
    is unaffected by the flag.

    A selector is accepted when it spells the pin — its name in any case, either
    permalink spelling, its external id, or the qualified spelling the pin's own
    route advertises for it — and an omitted selector always means the pin.
    Everything else refuses here, before any read or write. Only the pin is ever
    resolved (once per session, cached), never the project the selector named,
    so a refusal cannot touch it.
    """
    pinned = constrained_project()
    if pinned is None or not strict_project_selection():
        return

    spelled = selector.strip() if selector is not None else ""
    if not spelled and project_id is None:
        return
    if _RESOLVING_PINNED_IDENTITY.get():
        return

    permalinks = project_aliases(pinned)
    if spelled and selector_names_bound_project(
        spelled, names={pinned}, permalinks=permalinks, external_ids=()
    ):
        # Trigger: the spelling is the pin's own name or permalink.
        # Why: another addressable project can share it — 'My Docs' and 'my-docs'
        #   normalize to one permalink — and accepting would substitute the pin
        #   for the project the caller named (#2215).
        # Outcome: only a spelling whose claimants are all the pin proceeds.
        await _refuse_spelling_another_project_claims(spelled, pinned, context=context)
        return

    # Trigger: the selector is spelled 'workspace/project'.
    # Why: only the session's own project list knows which project that spelling
    #   reaches, and it may reach two.
    # Outcome: accepted when it provably names the pin, refused otherwise.
    if "/" in spelled:
        await _refuse_unless_qualified_pin(spelled, pinned, context=context)
        return

    # Trigger: a UUID selector, or a project_id, with no name to compare.
    # Why: the pin's external id is the only fact that can prove one, and
    #   resolving the selector to compare would be the lookup this mode forbids.
    # Outcome: one resolve of the pinned project, never of the selector.
    uuid_selector = project_uuid(spelled) if spelled else None
    if spelled and uuid_selector is None:
        # Trigger: a bare name that is not one of the pin's own spellings.
        # Why: a pin written 'workspace/project' is also addressed by its bare
        #   project name, which only the pin's own route can report.
        # Outcome: refused without a lookup unless the pin resolves to that name.
        if "/" not in pinned:
            raise ProjectConstraintError(project_constraint_message(pinned, spelled))
        identity = await _pinned_project_identity(pinned, context=context)
        if spelled == identity.name:
            return
        raise ProjectConstraintError(
            project_constraint_message(pinned, spelled, external_id=identity.external_id)
        )

    identity = await _pinned_project_identity(pinned, context=context)
    for candidate in (uuid_selector, project_id):
        if candidate is not None and candidate != identity.external_id:
            raise ProjectConstraintError(
                project_constraint_message(
                    pinned, spelled or str(candidate), external_id=identity.external_id
                )
            )


async def _refuse_spelling_another_project_claims(
    selector: str,
    pinned: str,
    *,
    context: Optional[Context],
) -> None:
    """Accept a pin spelling only while every project claiming it is the pin.

    The spelling is already the pin's own name or permalink; what is left to
    check is whether this session can address a *different* project by the same
    spelling. The name routing re-supplies for the pin always proceeds; one
    claimant that is not the pin is another project answering to this spelling;
    two claimants are an ambiguity the caller has to settle.
    """
    projects = [
        (project.name, project.permalink) for project in await addressable_projects(context=context)
    ]
    claimants = spelling_claimants(selector, projects=projects)
    if not claimants:
        return
    # Trigger: the selector is the name routing gives the pin — its own, or the
    #   one project sharing a permalink-pin's spelling.
    # Why: routing re-supplies that name internally, so refusing it would break
    #   the pin's own calls rather than catch a caller's mistake.
    # Outcome: accepted before any claimant can refuse it.
    if selector.strip() == canonical_pin_name(pinned, projects):
        return
    if len(claimants) > 1:
        raise ProjectConstraintError(ambiguous_constraint_message(pinned, selector, claimants))
    if claimant_is_the_pin(selector, claimants[0], pinned):
        return
    # Trigger: the sole claimant is not provably the pin by name or permalink.
    # Why: a cloud pin may be listed out of reach of this spelling, and only the
    #   pin's own route reports the name it answers to.
    # Outcome: resolved once per session; accepted only on an exact name match.
    identity = await _pinned_project_identity(pinned, context=context)
    if selector == identity.name:
        return
    raise ProjectConstraintError(
        project_constraint_message(pinned, selector, external_id=identity.external_id)
    )


async def _refuse_unless_qualified_pin(
    selector: str,
    pinned: str,
    *,
    context: Optional[Context],
) -> None:
    """Accept a qualified spelling only when the row it names is provably the pin.

    A project *name* may itself contain '/', so a spelling that merely ends in
    the pin's permalink can name a different project: with a pin named 'docs',
    the addressable project called 'team/docs' is not it. Identity, not the tail
    of the spelling, decides. Two facts prove it: the addressable row the
    spelling names carries the pin's own external id, or the spelling is one the
    pin's own route advertises for it — a cloud session lists its projects by
    bare name, so an advertised 'workspace/project' alias never appears as a row.
    """
    matches = [
        project
        for project in await addressable_projects(context=context)
        if selector in (project.name, project.permalink)
    ]
    if len(matches) > 1:
        raise ProjectConstraintError(
            ambiguous_constraint_message(pinned, selector, [match.name for match in matches])
        )

    identity = await _pinned_project_identity(pinned, context=context)
    if matches:
        claimed = matches[0]
        if claimed.external_id == identity.external_id or selector == identity.name:
            return
    elif selector in identity.spellings:
        return
    raise ProjectConstraintError(
        project_constraint_message(pinned, selector, external_id=identity.external_id)
    )


async def _pinned_project_identity(
    pinned: str, *, context: Optional[Context]
) -> PinnedProjectIdentity:
    """The pinned project's identity, resolved through the pin's own configured route.

    The pin's route is the one ``get_project_client`` picks for it: its cloud
    workspace when it is a cloud project, local ASGI otherwise. That is what
    makes a cloud UUID comparable — a bare client would answer with a same-named
    local project's id, or with nothing. Resolved once per session and cached in
    session state; the selector is never resolved, so a refusal still cannot
    touch the project the caller named.
    """
    if context is not None:
        stored = await context.get_state(_PINNED_IDENTITY_STATE_KEY)
        if isinstance(stored, dict) and stored.get("pinned") == pinned:
            return PinnedProjectIdentity(
                name=stored["name"],
                permalinks=frozenset(stored["permalinks"]),
                qualified=frozenset(stored["qualified"]),
                external_id=stored["external_id"],
            )

    active = await _get_cached_active_project(context)
    if active is None or not selector_names_bound_project(
        active.name, names={pinned}, permalinks=project_aliases(pinned), external_ids=()
    ):
        # Trigger: the session has not resolved the pin yet.
        # Why: an omitted selector is the one form every tool accepts for the
        #   pin, so routing it asks the pin's own configured route — project
        #   mode, workspace and client — instead of assuming a local one.
        # Outcome: the pin is resolved exactly as a normal call resolves it.
        token = _RESOLVING_PINNED_IDENTITY.set(True)
        try:
            async with get_project_client(None, context=context) as (_client, active):
                pass
        finally:
            _RESOLVING_PINNED_IDENTITY.reset(token)

    workspace = await _get_cached_active_workspace(context)
    qualified = (
        frozenset(f"{workspace.slug}/{spelling}" for spelling in project_aliases(active.name))
        if workspace is not None
        else frozenset()
    )
    identity = PinnedProjectIdentity(
        name=active.name,
        permalinks=frozenset(project_aliases(pinned) | project_aliases(active.name)),
        qualified=qualified,
        external_id=active.external_id,
    )
    if context is not None:
        await context.set_state(
            _PINNED_IDENTITY_STATE_KEY,
            {
                "pinned": pinned,
                "name": identity.name,
                "permalinks": sorted(identity.permalinks),
                "qualified": sorted(identity.qualified),
                "external_id": identity.external_id,
            },
        )
    return identity


async def resolve_project_path_route(
    path: str,
    *,
    project: Optional[str],
    project_id: Optional[str],
    context: Optional[Context] = None,
) -> ProjectPathRoute:
    """Resolve a tool's path/identifier into an effective project route.

    Project resolution (#1415), in order:

    1. ``project_id`` (UUID) bypasses parsing entirely — comparing a path
       prefix against a UUID would need an API round-trip.
    2. An explicit project (the ``BASIC_MEMORY_MCP_PROJECT`` constraint, else
       the ``project`` param) settles it: the whole path is inside that project,
       byte-for-byte, and a leading folder is always a folder even when it
       spells this project or another one. Name, 'workspace/project' and UUID
       all follow this one rule (#2219).
    3. Otherwise leading segments naming an addressable project route there
       with the remainder as the project-relative path.
    4. Otherwise an explicitly workspace-qualified '<workspace>/<project>[/<path>]'
       spelling routes to that project in that workspace — those projects belong
       to workspaces this session's own route does not list, so they never appear
       in the mount table rule 3 reads. Both segments must match, so an
       unqualified first segment never reaches another workspace. With no path it
       names that project's root, the same way a bare mount name does.
    5. Otherwise, when the session addresses more than one project, raise
       UnqualifiedPathRefusedError instead of silently defaulting; a session
       that addresses at most one project keeps today's default resolution.

    Rule 2 never strips, so ``stripped=True`` now only ever comes from rule 3 or
    4 — an omitted-project route. Rules 3 and 5 read the set from
    ``addressable_projects``, the session's own projects, so a project the
    session lists can never go unrecognized as a path prefix (#1421). Rule 3
    deliberately precedes rule 4; see the mount-precedence note above this
    section for the collision that ordering resolves and the spelling it costs.
    """
    # --- Strict project selection (#2215) ---
    # Trigger: this server pins a project with BASIC_MEMORY_MCP_PROJECT and
    #   strict selection is on.
    # Why: rule 2 below applies the pin over any selector it is given, so a call
    #   naming another project reads or writes the pin under a name the caller
    #   never asked for. The refusal must precede rule 1 too, so a project_id
    #   never routes on a guess.
    # Outcome: a ProjectConstraintError before any read, write or lookup.
    await enforce_project_constraint(project, project_id=project_id, context=context)

    if project_id is not None:
        return ProjectPathRoute(project=project, path=path, stripped=False, project_id=project_id)

    # --- Rule 2: a supplied project settles the route ---
    # Trigger: a project was named by param, by the BASIC_MEMORY_MCP_PROJECT env
    #   constraint, or by project_id (which returned above).
    # Why: a project selects once and the whole path is inside it — one rule for
    #   a name, 'workspace/project' and a UUID alike, so a leading folder is
    #   always a folder even when it spells this project or another project
    #   (#2219). Inferring, stripping or refusing
    #   a prefix here is the ambiguity the caller already resolved.
    # Outcome: no mount claim, no workspace discovery, no agreement, no
    #   conflict, no strip, and no UUID lookup — the path is untouched.
    constraint = constrained_project()
    explicit = constraint or project
    if explicit is not None:
        config = ConfigManager().config
        return ProjectPathRoute(
            project=_canonicalize_project_name(explicit, config),
            path=path,
            stripped=False,
        )

    config = ConfigManager().config
    candidate = normalize_project_reference(_identifier_path(path)).strip("/")

    detected: Optional[str] = None
    remainder = ""
    mount_project_id: Optional[str] = None
    addressable: tuple[AddressableProject, ...] | None = None

    # --- Rule 3: addressable projects claim the leading segments ---
    # Trigger: the input carries a leading segment at all — a bare project name
    #   ('research') or a path under one.
    # Why: tool output emits these permalinks as path prefixes, and an emitted
    #   name that resolves somewhere else is worse than one never emitted. The workspace
    #   parse below would take '<slug>/<project>/...' first, so a project whose
    #   permalink is also an accessible workspace slug would hand 'team/docs/x'
    #   to project 'docs' in workspace 'team' instead of the mount named 'team'
    #   — reading another project's data under a name tool output emitted.
    # Outcome: a leading segment matching an addressable project routes there
    #   with the remainder as the project-relative path, and workspace discovery
    #   is never consulted for it. A local session pays nothing (its config is
    #   its mount table); a cloud session pays one per-request memoized listing.
    if candidate:
        addressable = await addressable_projects(context=context)
        claimed = _claim_mount_prefix(candidate, addressable)
        if claimed is not None:
            mount, remainder = claimed
            detected = mount.name
            mount_project_id = mount.external_id

    # --- Rule 4: explicitly workspace-qualified spellings for everything else ---
    # Trigger: no addressable project claimed the leading segments, the input has
    #   more than one segment, and no project was named.
    # Why: '<workspace>/<project>[/<path>]' addresses projects in workspaces this
    #   session's own route does not list, so they are absent from the mount
    #   table above and would otherwise be unreachable. But 'acme/docs/foo' is
    #   equally a well-formed folder path inside the caller's own project, and
    #   nothing in the string or the project set recovers which was meant — see
    #   the route-versus-path precedence note above this section for why the
    #   two conditions on this line are the whole answer.
    # Outcome: only a route naming BOTH an accessible workspace and a project
    #   inside it resolves here. An unqualified first segment falls through to
    #   the refusal below instead of being searched for across every accessible
    #   workspace — that search read another tenant's same-named project under
    #   an ordinary project-relative path (#1421).
    if detected is None and "/" in candidate:
        qualified = await _detect_workspace_qualified_route(candidate, config, context=context)
        if qualified is not None:
            detected, remainder, mount_project_id = qualified

    if detected is not None:
        return ProjectPathRoute(
            project=_canonicalize_project_name(detected, config),
            path=remainder,
            stripped=True,
            project_id=mount_project_id,
        )

    # Trigger: no explicit project, no recognized prefix, several addressable projects.
    # Why: the stateless server would otherwise fall back to a default project —
    #   the measured multi-project failure (#1415) this refusal removes. In a
    #   team workspace that default is one shared mutable is_default flag, so a
    #   teammate flipping it silently redirects this call, writes included; the
    #   refusal is what keeps unqualified references from depending on it (#1421).
    # Outcome: a self-teaching error listing every project in copyable prefix form.
    if addressable is None:
        addressable = await addressable_projects(context=context)
    if len(addressable) > 1:
        first_segment = candidate.split("/", 1)[0] if candidate else ""
        subject = f"no project '{first_segment}'" if first_segment else "no project specified"
        message = f"{subject} — active projects: {_addressable_project_prefixes(addressable)}"
        hint = await _other_workspace_hint(candidate, addressable, config, context=context)
        raise UnqualifiedPathRefusedError(f"{message}. {hint}" if hint else message)

    # A session that addresses at most one project has no ambiguity to protect
    # against, so unqualified input keeps today's default resolution.
    return ProjectPathRoute(project=None, path=path, stripped=False)


@asynccontextmanager
async def get_project_client(
    project: Optional[str] = None,
    context: Optional[Context] = None,
    project_id: Optional[str] = None,
) -> AsyncIterator[Tuple[AsyncClient, ProjectItem]]:
    """Resolve project, create correctly-routed client, and validate project.

    Solves the bootstrap problem: we need to know the project name to choose
    the right client (local vs cloud), but we need the client to validate
    the project. This helper resolves the project from config first (no
    network), creates the correctly-routed client, then validates via API.

    Routing decision order:
    1. Explicit --local flag → skip workspace, use local routing
    2. Factory/cloud routing → resolve project through workspace/project index
    3. Cloud project mode → resolve project through workspace/project index
    4. Otherwise → local ASGI client

    Args:
        project: Optional explicit project parameter (name or permalink)
        context: Optional FastMCP context for caching
        project_id: Optional project external_id (UUID). When provided, takes
            precedence over ``project`` and disambiguates the project across
            workspaces. Use this when the same project name exists in multiple
            cloud workspaces.

    Yields:
        Tuple of (client, active_project)

    Raises:
        ValueError: If no project can be resolved
        RuntimeError: If cloud project but no API key configured
    """
    # Deferred imports to avoid circular dependency
    from basic_memory.mcp.async_client import (
        _explicit_routing,
        _force_local_mode,
        get_client,
        is_factory_mode,
    )

    # Deferred: ToolError lives in FastMCP's runtime, which must not load at CLI startup (#886).
    from fastmcp.exceptions import ToolError

    # When project_id (UUID) is provided, prefer it as the resolution identifier.
    # external_id is unambiguous across workspaces; project name can collide.
    project_identifier = project_id if project_id else project

    # Step 1: Resolve project name from config (no network call)
    resolved_project = await resolve_project_parameter(project_identifier, context=context)
    config = ConfigManager().config
    factory_mode = is_factory_mode()
    explicit_cloud_routing = _explicit_routing() and not _force_local_mode()
    cloud_default_entry: WorkspaceProjectEntry | None = None

    if (
        resolved_project is None
        and not (_explicit_routing() and _force_local_mode())
        and (
            factory_mode
            or explicit_cloud_routing
            or (not config.projects and has_cloud_credentials(config))
        )
    ):
        cloud_default_entry = await _default_workspace_project_entry(context=context)
        if cloud_default_entry is not None:
            resolved_project = cloud_default_entry.project.name
            await _set_cached_active_workspace(context, cloud_default_entry.workspace)

    if not resolved_project:
        # Fall back to local client to discover projects and raise helpful error
        async with get_client() as client:
            project_names = await get_project_names(client)
            raise ValueError(
                "No project specified. "
                "Either set 'default_project' in config, or use 'project' argument.\n"
                f"Available projects: {project_names}"
            )

    # Step 2: Check explicit routing BEFORE workspace resolution
    # Trigger: CLI passed --local or --cloud
    # Why: explicit flags must be deterministic — skip workspace entirely for --local
    # Outcome: route strictly based on explicit flag, no workspace network calls
    if _explicit_routing() and _force_local_mode():
        route_mode = "explicit_local"
        await _clear_cached_active_workspace_for_local_route(context)
        with debug_span(
            "routing.client_session",
            project_name=resolved_project,
            route_mode=route_mode,
        ):
            logger.debug("Explicit local routing selected for project client")
            async with get_client(project_name=resolved_project) as client:
                active_project = await get_active_project(client, resolved_project, context)
                yield client, active_project
        return

    # Step 3: Determine if cloud routing is needed
    project_entry = config.project_entry(resolved_project)
    project_mode = config.get_project_mode(resolved_project)

    # Trigger: identifier is a UUID (project_id) but local config keys by name only
    # Why: get_project_mode defaults to CLOUD for unknown identifiers; a UUID is
    #   never registered in local config, so it would always falsely route cloud
    # Outcome: in pure local mode, treat UUID identifiers as local routing; cloud
    #   discovery still happens when factory/explicit/credentials are present
    cloud_available = factory_mode or explicit_cloud_routing or has_cloud_credentials(config)
    if project_id and not cloud_available:
        project_mode = ProjectMode.LOCAL

    # Trigger: the name is not in local config and no cloud route is available.
    # Why: get_project_mode treats unknown names as cloud, so a typo or a deleted
    #   project on a local-only install failed with "no credentials found"
    #   instead of naming the missing project (#1632, and man's manual project
    #   in #1628).
    # Outcome: the local API answers, and its "project not found" error lists the
    #   projects that do exist.
    if project_entry is None and not cloud_available:
        project_mode = ProjectMode.LOCAL

    # Trigger: project_id is a local external_id in a mixed local+cloud setup.
    # Why: UUIDs are not local config keys, so get_project_mode() treats them as
    #   cloud projects. A local-first probe avoids making local UUIDs depend on
    #   healthy cloud workspace discovery.
    # Outcome: resolve the effective UUID against local ASGI first; if it is not
    #   local, preserve the existing cloud workspace lookup path.
    if (
        project_id
        and config.projects
        and not factory_mode
        and not explicit_cloud_routing
        and project_mode == ProjectMode.CLOUD
    ):
        try:
            canonical_project_id = str(UUID(resolved_project))
        except ValueError:
            pass
        else:
            with logfire.span(
                "routing.local_project_id_probe",
                project_id=canonical_project_id,
            ):
                async with get_client() as client:
                    try:
                        active_project = await get_active_project(
                            client,
                            canonical_project_id,
                            context,
                        )
                    except ToolError as exc:
                        if "not found" not in str(exc).lower():
                            raise
                    else:
                        route_mode = "local_asgi"
                        await _clear_cached_active_workspace_for_local_route(context)
                        with debug_span(
                            "routing.client_session",
                            project_name=active_project.name,
                            route_mode=route_mode,
                        ):
                            logger.debug("Using local ASGI routing for project_id")
                            yield client, active_project
                        return

    if factory_mode or project_mode == ProjectMode.CLOUD or explicit_cloud_routing:
        route_mode = "factory" if factory_mode else "cloud_proxy"
        active_ws: WorkspaceInfo | None = None
        resolved_entry: WorkspaceProjectEntry | None = None
        workspace_id: str

        if project_entry and project_entry.workspace_id:
            # Per-project config stores the cloud tenant id directly. The
            # identifier came out of config.projects, so it is the project name
            # verbatim — splitting a workspace off it would mangle a name that
            # legitimately contains '/'.
            project_for_api = resolved_project
            workspace_id = project_entry.workspace_id
            active_ws = await _workspace_metadata_by_tenant_id(workspace_id, context=context)
        else:
            resolved_entry = cloud_default_entry
            if resolved_entry is None or not _project_matches_identifier(
                resolved_entry.project, resolved_project
            ):
                try:
                    resolved_entry = await resolve_workspace_project_identifier(
                        resolved_project,
                        context=context,
                    )
                except WorkspaceProjectLookupMiss as exc:
                    # Trigger: a name missing from local config also missed cloud discovery.
                    # Why: the lookup started from local config, so a list of only cloud
                    #   projects hides every local project the caller could use (#1809).
                    # Outcome: keep the cloud diagnostic whole (its project list and any
                    #   discovery failure) and add the local projects; a hosted
                    #   (factory) runtime has no local projects, so its message stands.
                    if factory_mode or explicit_cloud_routing or project_entry is not None:
                        raise
                    local_projects = ", ".join(sorted(config.projects)) or "none"
                    raise WorkspaceProjectLookupMiss(
                        f"{exc} Local projects: {local_projects}."
                    ) from exc
            active_ws = resolved_entry.workspace
            workspace_id = active_ws.tenant_id
            project_for_api = resolved_entry.project.name

        if active_ws is not None:
            await _set_cached_active_workspace(context, active_ws)
        if resolved_entry is not None:
            cached_project = await _get_cached_active_project(context)
            if (
                cached_project is not None
                and cached_project.external_id != resolved_entry.project.external_id
            ):
                await _clear_cached_active_project(context)
        with debug_span(
            "routing.client_session",
            project_name=project_for_api,
            route_mode=route_mode,
            workspace_id=workspace_id,
        ):
            logger.debug("Using resolved workspace for cloud project routing")
            permalink_context = (
                workspace_permalink_context(active_ws.slug, active_ws.workspace_type)
                if active_ws is not None
                else nullcontext()
            )
            with permalink_context:
                if resolved_entry is None:
                    async with get_client(
                        project_name=project_for_api,
                        workspace=workspace_id,
                    ) as client:
                        active_project = await get_active_project(client, project_for_api, context)
                        yield client, active_project
                    return

                # Trigger: the workspace index resolved a qualified name
                #   (<workspace>/<project>) or a cloud external id to one cloud
                #   project.
                # Why: get_client consults per-project mode before the workspace
                #   selector, and that mode is keyed by bare name. Passing the bare
                #   name sent the request to a same-named local project and
                #   dropped the workspace, so reads and writes hit the wrong
                #   project without any error.
                # Outcome: route by the resolved workspace alone; the validated
                #   project is the one discovery already returned for that entry.
                async with get_client(workspace=workspace_id) as client:
                    active_project = await _active_project_for_workspace_entry(
                        resolved_entry, context
                    )
                    yield client, active_project
        return

    # Step 4: Local routing (default)
    route_mode = "local_asgi"
    await _clear_cached_active_workspace_for_local_route(context)
    with debug_span(
        "routing.client_session",
        project_name=resolved_project,
        route_mode=route_mode,
    ):
        logger.debug("Using default local ASGI routing for project client")
        # Trigger: UUID identifiers won't match name-keyed local config entries.
        # Why: get_client(project_name=<uuid>) would consult get_project_mode and
        #   default to CLOUD for unknown identifiers, breaking pure-local routing.
        # Outcome: skip per-project routing for UUIDs — local mode routes every
        #   project through the same ASGI client; the API resolves the UUID below.
        client_kwargs = {} if project_id else {"project_name": resolved_project}
        async with get_client(**client_kwargs) as client:
            active_project = await get_active_project(client, resolved_project, context)
            yield client, active_project
