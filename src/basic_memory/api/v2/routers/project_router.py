"""V2 Project Router - External ID-based project management operations.

This router provides external_id (UUID) based CRUD operations for projects,
using stable string UUIDs that never change (unlike integer IDs or names).

Key improvements:
- Stable external UUIDs that won't change with renames or database migrations
- Better API ergonomics with consistent string identifiers
- Direct database lookups via unique indexed column
- Consistent with v2 entity operations
"""

from contextlib import AbstractAsyncContextManager, nullcontext
import os
from typing import Literal, Optional, assert_never

from fastapi import APIRouter, HTTPException, Body, Query, Path
import logfire
from loguru import logger

from basic_memory import db
from basic_memory.deps import (
    AppConfigDep,
    ProjectServiceDep,
    ProjectRepositoryDep,
    ProjectConfigV2ExternalDep,
    ProjectIndexCommandDep,
    ProjectIndexObserverDep,
    ProjectReadinessServiceDep,
    ProjectExternalIdPathDep,
    ReadCacheDep,
    SessionDep,
    SessionMakerDep,
)
from basic_memory.index.local_project import ProjectIndexRouteRequest
from basic_memory.read_cache import (
    WORKSPACE_ENTRIES_PROJECT_ID,
    ReadCacheInvalidator,
    ReadCacheOperation,
    invalidate_cache,
)
from basic_memory.read_cache.policy import PROJECT_RESOLVE_READ_CACHE_TTL_SECONDS
from basic_memory.read_cache.routes import (
    ReadCacheRoute,
    cached_read,
    project_group,
    workspace_project,
)
from basic_memory.schemas import ProjectIndexStatusResponse
from basic_memory.models import Project
from basic_memory.schemas.doctor import ProjectDoctorReport
from basic_memory.services.project_doctor import diagnose_project
from basic_memory.repository.project_repository import ProjectRepository
from basic_memory.runtime.project_partition import note_change_actor_labels
from basic_memory.schemas.project_info import (
    ProjectItem,
    ProjectList,
    ProjectInfoRequest,
    ProjectInfoResponse,
    ProjectStatusResponse,
)
from basic_memory.schemas.v2 import (
    CursorAheadOfHeadResponse,
    LegacyProjectLookup,
    ProjectChange,
    ProjectChangesResponse,
    ProjectIndexResponse,
    ProjectLookupKind,
    ProjectResolveRequest,
    ProjectResolveResponse,
    TypedProjectLookup,
)
from basic_memory.utils import normalize_project_path, generate_permalink

# ReadCacheRoute serves the cached project resolve; routes without cached_read run
# unchanged.
router = APIRouter(prefix="/projects", tags=["project_management-v2"], route_class=ReadCacheRoute)
ProjectResolveMethod = Literal["external_id", "name", "permalink"]


def _retire_project_resolve(
    read_cache: ReadCacheInvalidator | None,
) -> AbstractAsyncContextManager[None]:
    """Retire the cached project resolves when the enclosed project change exits.

    Project resolve is cached workspace-wide, so any change to the set of projects,
    their names, paths, status or default makes every cached answer stale.
    """
    if read_cache is None:
        return nullcontext()
    return invalidate_cache(read_cache, WORKSPACE_ENTRIES_PROJECT_ID)


def _split_qualified_project_identifier(identifier: str) -> tuple[str | None, str]:
    """Split ``<workspace>/<project>`` identifiers while preserving plain project names."""
    cleaned = identifier.strip()
    if "/" not in cleaned:
        return None, cleaned

    workspace_identifier, project_identifier = cleaned.split("/", 1)
    if not workspace_identifier or not project_identifier:
        return None, cleaned
    return workspace_identifier, project_identifier


async def _resolve_project_identifier_candidate(
    session: SessionDep,
    project_repository: ProjectRepository,
    identifier: str,
) -> tuple[Project | None, ProjectResolveMethod]:
    """Resolve one project identifier candidate and report the matching method."""
    identifier_permalink = generate_permalink(identifier)

    project = await project_repository.get_by_external_id(session, identifier)
    if project:
        return project, "external_id"

    project = await project_repository.get_by_permalink(session, identifier_permalink)
    if project:
        return project, "permalink"

    project = await project_repository.get_by_name_case_insensitive(session, identifier)
    if project:
        return project, "name"  # pragma: no cover

    return None, "name"


async def _resolve_project_identifier(
    session: SessionDep,
    project_repository: ProjectRepository,
    identifier: str,
) -> tuple[Project | None, ProjectResolveMethod]:
    """Resolve exact identifiers first, then accepted workspace-qualified forms."""
    project, resolution_method = await _resolve_project_identifier_candidate(
        session,
        project_repository,
        identifier,
    )
    if project:
        return project, resolution_method

    workspace_identifier, project_identifier = _split_qualified_project_identifier(identifier)
    if workspace_identifier is None:
        return None, resolution_method

    # Trigger: an MCP disambiguation error suggested ``workspace/project``.
    # Why: request routing already selected the workspace/tenant; this endpoint
    #   only needs the project segment to validate the active project.
    # Outcome: models can follow the hint verbatim instead of looping on a 404.
    project, resolution_method = await _resolve_project_identifier_candidate(
        session,
        project_repository,
        project_identifier,
    )
    if project:
        return project, resolution_method

    return None, resolution_method


async def _resolve_typed_project(
    session: SessionDep,
    project_repository: ProjectRepository,
    *,
    kind: ProjectLookupKind,
    value: str,
) -> Project | None:
    """Look a project up by exactly the kind the caller named.

    Trigger: the request says which identifier kind its value carries.
    Why: a typed value is the caller's exact identifier, so trying another kind
      would answer with a different project than the one asked for — a
      UUID-shaped value stays a value of the kind named. The name kind matches
      the whole name case-insensitively, with ``%`` and ``_`` read as name
      characters rather than LIKE wildcards, so a typed value can match at most
      one project and a typed miss stays a miss.
    Outcome: one repository lookup; a value that does not match that kind is a
      miss, with no fallback, normalisation or ``/`` splitting.
    """
    match kind:
        case "external_id":
            return await project_repository.get_by_external_id(session, value)
        case "permalink":
            return await project_repository.get_by_permalink(session, value)
        case "name":
            return await project_repository.get_by_name_case_insensitive_literal(session, value)
        case _ as unreachable:  # pragma: no cover - ProjectLookupKind is closed
            assert_never(unreachable)


def _is_configured_default(project: Project | ProjectItem, default_project: str | None) -> bool:
    """Whether this project is the locally configured default.

    The local preference in config is the only authority for "default". A
    per-row ``is_default`` flag is never consulted: it is shared state that one
    client could set for every other client on the machine, and it goes stale as
    soon as the preference changes.
    """
    if default_project is None:
        return False
    return generate_permalink(project.name) == generate_permalink(default_project)


@router.get("/", response_model=ProjectList)
async def list_projects(
    project_service: ProjectServiceDep,
    app_config: AppConfigDep,
) -> ProjectList:
    """List all configured projects.

    Returns:
        A list of all projects with metadata
    """
    projects = await project_service.list_projects()
    # The default is a local, opt-in preference: it is null unless the person
    # configured one, and no project is inferred from a database flag or order.
    default_project = await project_service.get_default_project_name()

    project_items = [
        ProjectItem(
            id=project.id,
            external_id=project.external_id,
            name=project.name,
            path=normalize_project_path(project.path),
            is_default=_is_configured_default(project, default_project),
            require_note_checksum=app_config.require_note_checksum,
        )
        for project in projects
    ]

    return ProjectList(
        projects=project_items,
        default_project=default_project,
    )


@router.post("/", response_model=ProjectStatusResponse, status_code=201)
async def add_project(
    project_data: ProjectInfoRequest,
    project_service: ProjectServiceDep,
    read_cache: ReadCacheDep,
) -> ProjectStatusResponse:
    """Add a new project to configuration and database.

    Args:
        project_data: The project name and path, with option to set as default

    Returns:
        Response confirming the project was added
    """
    # Check if project already exists before attempting to add
    existing_project = await project_service.get_project(project_data.name)
    default_project = await project_service.get_default_project_name()
    if existing_project:
        # Project exists - check if paths match for true idempotency
        # Normalize paths for comparison (resolve symlinks, etc.)
        requested_path = os.path.abspath(os.path.expanduser(project_data.path))
        existing_path = os.path.abspath(os.path.expanduser(existing_project.path))

        if requested_path == existing_path:
            # Same name, same path - return 200 OK (idempotent)
            return ProjectStatusResponse(  # pyright: ignore [reportCallIssue]
                message=f"Project '{project_data.name}' already exists",
                status="success",
                default=_is_configured_default(existing_project, default_project),
                new_project=ProjectItem(
                    id=existing_project.id,
                    external_id=existing_project.external_id,
                    name=existing_project.name,
                    path=existing_project.path,
                    is_default=_is_configured_default(existing_project, default_project),
                ),
            )
        else:
            # Same name, different path - this is an error
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Project '{project_data.name}' already exists with different path. "
                    f"Existing: {existing_project.path}, Requested: {project_data.path}"
                ),
            )

    try:  # pragma: no cover
        # The service layer handles cloud mode validation and path sanitization
        async with _retire_project_resolve(read_cache):
            await project_service.add_project(
                project_data.name, project_data.path, set_default=project_data.set_default
            )

        # Fetch the newly created project to get its ID
        new_project = await project_service.get_project(project_data.name)
        if not new_project:
            raise HTTPException(status_code=500, detail="Failed to retrieve newly created project")

        # Read the preference after the add: the service writes it only once the
        # database transaction has committed.
        default_project = await project_service.get_default_project_name()

        return ProjectStatusResponse(  # pyright: ignore [reportCallIssue]
            message=f"Project '{new_project.name}' added successfully",
            status="success",
            default=_is_configured_default(new_project, default_project),
            new_project=ProjectItem(
                id=new_project.id,
                external_id=new_project.external_id,
                name=new_project.name,
                path=new_project.path,
                is_default=_is_configured_default(new_project, default_project),
            ),
        )
    except ValueError as e:  # pragma: no cover
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/config/sync", response_model=ProjectStatusResponse)
async def synchronize_projects(
    project_service: ProjectServiceDep,
    read_cache: ReadCacheDep,
) -> ProjectStatusResponse:
    """Synchronize projects between configuration file and database."""
    try:  # pragma: no cover
        async with _retire_project_resolve(read_cache):
            await project_service.synchronize_projects()

        return ProjectStatusResponse(  # pyright: ignore [reportCallIssue]
            message="Projects synchronized successfully between configuration and database",
            status="success",
            default=False,
        )
    except ValueError as e:  # pragma: no cover
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/{project_id}/index", response_model=ProjectIndexResponse)
async def index_project(
    project_index_command: ProjectIndexCommandDep,
    project_config: ProjectConfigV2ExternalDep,
    project_internal_id: ProjectExternalIdPathDep,
    force_full: bool = Query(False, description="Request a full project index run"),
    run_in_background: bool = Query(True, description="Run in background"),
) -> ProjectIndexResponse:
    """Run project-wide indexing through the event-index coordinator."""
    return await project_index_command.index_project(
        ProjectIndexRouteRequest(
            project_id=project_internal_id,
            project_name=project_config.name,
            force_full=force_full,
            run_in_background=run_in_background,
        )
    )


# Doctor only reads, so it is a GET for the same reason as status below: read-only
# gates (viewers, read-only API keys) treat POSTs as writes.
@router.get("/{project_id}/doctor", response_model=ProjectDoctorReport)
async def get_project_doctor_report(
    project_config: ProjectConfigV2ExternalDep,
    project_index_observer: ProjectIndexObserverDep,
    project_readiness: ProjectReadinessServiceDep,
    project_internal_id: ProjectExternalIdPathDep,
    session_maker: SessionMakerDep,
) -> ProjectDoctorReport:
    """Report a project's problems and their repairs without indexing or repairing."""
    return await diagnose_project(
        project_id=project_internal_id,
        project_path=project_config.home,
        session_maker=session_maker,
        index_observer=project_index_observer,
        readiness_service=project_readiness,
    )


# Status only reads: it walks the project files and reports index readiness. It was a
# POST when it ran a sync scan; read-only gates (viewers, read-only API keys) treat
# POSTs as writes, so empty-result guidance that calls it failed for them.
@router.get("/{project_id}/status", response_model=ProjectIndexStatusResponse)
async def get_project_status(
    project_index_observer: ProjectIndexObserverDep,
    project_readiness: ProjectReadinessServiceDep,
    project_internal_id: ProjectExternalIdPathDep,
    project_id: str = Path(..., description="Project external ID (UUID)"),
) -> ProjectIndexStatusResponse:
    """Observe current project-index files and readiness for a project."""
    logger.debug(f"API v2 request: get_project_status for project_id={project_id}")
    observation = await project_index_observer.observe_project(project_internal_id)
    # The observation is handed to the readiness reader rather than re-derived:
    # it already cost a full project walk, and a waiter polls this route.
    readiness = await project_readiness.readiness_for_project_id(
        project_internal_id,
        observation.observed_files,
    )
    return ProjectIndexStatusResponse.from_observation(observation, readiness)


# Older clients still POST here (their own core version, e.g. a local `bm` in cloud
# mode). Kept out of the schema; remove once those clients have upgraded.
router.add_api_route(
    "/{project_id}/status",
    get_project_status,
    methods=["POST"],
    response_model=ProjectIndexStatusResponse,
    include_in_schema=False,
    deprecated=True,
)


MAX_PROJECT_CHANGES_PAGE_SIZE = 1000
DEFAULT_PROJECT_CHANGES_PAGE_SIZE = 200


# No cached_read dependency: a cached page would hide changes accepted after it was
# stored, and the whole point of this route is to show them.
@router.get(
    "/{project_id}/changes",
    response_model=ProjectChangesResponse,
    summary="List a project's accepted note changes after a journal position",
    responses={
        409: {
            "model": CursorAheadOfHeadResponse,
            "description": (
                "after is greater than the project's head. The client's cursor came "
                "from a journal that no longer exists, for example from before the "
                "project database was restored from a backup. Discard the cursor, "
                "reload the project from scratch, and continue from the head in this "
                "response."
            ),
        },
    },
)
async def list_project_changes(
    session_maker: SessionMakerDep,
    project_repository: ProjectRepositoryDep,
    project_internal_id: ProjectExternalIdPathDep,
    project_id: str = Path(..., description="Project external ID (UUID)"),
    after: int = Query(
        0,
        ge=0,
        description=(
            "Return changes after this journal position. Pass 0 for the whole "
            "journal, then next_after from the previous response."
        ),
    ),
    limit: int = Query(
        DEFAULT_PROJECT_CHANGES_PAGE_SIZE,
        ge=1,
        le=MAX_PROJECT_CHANGES_PAGE_SIZE,
        description="The most changes to return in one page.",
    ),
) -> ProjectChangesResponse:
    """Answer "what changed in this project since position N" in one call.

    Each project keeps an ordered journal of accepted note changes. Every accepted
    create, update, move or delete of a note takes the next position, so positions
    start at 1 and increase by exactly one per change, with no gaps.

    How to read it:

    - `head` is the project's latest journal position when the request was read.
      Every change at or below `head` is committed; later changes wait for the
      next request.
    - `changes` holds the changes with `after < position <= head`, in position
      order, at most `limit` of them.
    - `next_after` is the position of the last change returned, or `after` when
      none are. It never exceeds `head`. Pass it as `after` on the next request.
    - `has_more` is true while `next_after < head`. Keep reading until it is false.
    - A request with `after` equal to `head` returns no changes.
    - A request with `after` greater than `head` returns HTTP 409 with
      `detail.code = "cursor_ahead_of_head"` and the current `detail.head`. That
      happens when a cursor outlives the journal it came from, for example after
      the project database is restored from a backup. Discard the cursor and
      resync the project from scratch.

    The journal records changes to Markdown notes, however they arrive. `source`
    says how:

    - A write through this API's note routes carries the route's name, such as
      `create_note` or `delete_note`.
    - Each note removed by deleting a whole folder is a `deleted` change with
      source `delete_directory`.
    - A note created, edited, renamed or deleted straight in storage (WebDAV,
      sync tools, direct uploads, a local editor) carries source `storage`. It
      appears when the project index picks the change up, not when the file is
      written. A rename that keeps the note's content is one `moved` change.
      A rename that also changes the content is a `deleted` change for the old
      path and a `created` change for the new one.
    - Generated Wiki pages (`index.md` and `log.md`) appear too: with source
      `wiki_projector`, or `storage` when a local rebuild wrote them to disk.

    Files that are not Markdown notes, such as images and PDFs, are not recorded
    yet. A client that must see those still needs a full reload.

    Each change names the signed-in person behind it, when there is one, as
    `user_id` and `author`: a stable user id and the display label the note's
    `updated_by` frontmatter carries. `author` is null for local writes, storage
    changes, system writes, and every change recorded before the journal kept it;
    it is never derived from `user_id`. `actor_kind` is `user` for a signed-in
    person with no agent or connector origin, which keeps `agent` and
    `mcp_client` origins intact with `author` beside them.
    """
    logger.debug(
        f"API v2 request: list_project_changes for project_id={project_id} "
        f"after={after} limit={limit}"
    )
    # Read head first, then cap the rows at head. A writer claims a position by
    # updating the project row and commits its journal row in the same transaction,
    # so every position at or below a committed head is already visible. Rows
    # committed after head was read wait for the next page, which keeps next_after
    # from ever passing head.
    async with db.scoped_session(session_maker) as session:
        head = await project_repository.get_partition_position(session, project_internal_id)
        if head is None:  # pragma: no cover - the path dependency just found the project
            raise HTTPException(
                status_code=404, detail=f"Project with external_id '{project_id}' not found."
            )
        if after > head:
            raise HTTPException(
                status_code=409,
                detail={"code": "cursor_ahead_of_head", "head": head},
            )

        rows = await project_repository.list_accepted_note_changes(
            session,
            project_internal_id,
            after_position=after,
            through_position=head,
            limit=limit,
        )
    # model_validate checks the stored operation string against the published set. The
    # actor labels come from the row's trusted author when no origin is recorded.
    changes: list[ProjectChange] = []
    for row in rows:
        actor_kind, actor_name = note_change_actor_labels(row)
        changes.append(
            ProjectChange.model_validate(
                {
                    "position": row.partition_position,
                    "operation": row.operation,
                    "note_external_id": row.note_external_id,
                    "permalink": row.permalink,
                    "title": row.title,
                    "note_type": row.note_type,
                    "file_path": row.file_path,
                    "previous_file_path": row.previous_file_path,
                    "accepted_at": row.accepted_at,
                    "source": row.source,
                    "db_version": row.db_version,
                    "db_checksum": row.db_checksum,
                    "actor_kind": actor_kind,
                    "actor_name": actor_name,
                    "author": row.author,
                    "user_id": row.actor_user_profile_id,
                }
            )
        )
    next_after = changes[-1].position if changes else after
    return ProjectChangesResponse(
        head=head,
        after=after,
        next_after=next_after,
        has_more=next_after < head,
        changes=changes,
    )


# Trigger: #1266 needs evidence of who still sends the legacy body before it can
# be retired.
# Why: the labels are the two fixed request forms plus the three fixed lookup
#   kinds, never the value or identifier (user-chosen names and paths); and an
#   answer replayed by ReadCacheRoute is served before this route runs, so this
#   counter sees only resolves that reach it — read_cache.lookups still sees the
#   total traffic.
# Outcome: a small fixed-label count of legacy versus typed resolves.
_project_resolve_requests = logfire.metric_counter(
    "project_resolve.requests",
    unit="1",
    description="Project resolve requests by request form and lookup kind",
)


# QUERY only: resolution is a safe, cacheable read with a body (RFC 9110 draft), so
# it is cached like note resolve. Every cloud-mode tool call starts here. Hosts that
# still receive released clients' POST rewrite it to QUERY. OpenAPI cannot describe
# QUERY, so the route stays out of the schema.
@router.api_route(
    "/resolve",
    methods=["QUERY"],
    response_model=ProjectResolveResponse,
    include_in_schema=False,
    dependencies=[
        cached_read(
            ReadCacheOperation.project_resolve,
            group=project_group,
            project=workspace_project,
            ttl_seconds=PROJECT_RESOLVE_READ_CACHE_TTL_SECONDS,
        )
    ],
)
async def resolve_project_identifier(
    data: ProjectResolveRequest,
    session: SessionDep,
    project_repository: ProjectRepositoryDep,
    project_service: ProjectServiceDep,
) -> ProjectResolveResponse:
    """Resolve a project to its project info, by inferred or explicit kind.

    Two request bodies, never mixed:

    - Legacy ``{"identifier": "..."}``: the server tries external id, then
      permalink, then case-insensitive name, then the project segment of a
      ``workspace/project`` form.
    - Typed ``{"kind": "external_id"|"permalink"|"name", "value": "..."}``: only
      the named kind is looked up, and ``resolution_method`` reports it.

    Args:
        data: Request naming the identifier to resolve

    Returns:
        Project information including the external_id (UUID)

    Raises:
        HTTPException: 404 if project not found, 422 for a mixed or partial body

    Example:
        QUERY /v2/projects/resolve
        {"identifier": "my-project"}

        QUERY /v2/projects/resolve
        {"kind": "name", "value": "my-project"}

        Returns:
        {
            "external_id": "550e8400-e29b-41d4-a716-446655440000",
            "project_id": 1,
            "name": "my-project",
            "permalink": "my-project",
            "path": "/path/to/project",
            "is_active": true,
            "is_default": false,
            "resolution_method": "name"
        }
    """
    lookup = data.lookup()
    logger.debug("API v2 request: resolve_project_identifier for {!r}", lookup.value)

    resolution_method: ProjectLookupKind
    match lookup:
        # Counted before the lookup so a miss is counted too.
        case LegacyProjectLookup(value=identifier):
            _project_resolve_requests.add(1, {"form": "legacy", "kind": "none"})
            project, resolution_method = await _resolve_project_identifier(
                session,
                project_repository,
                identifier,
            )
        case TypedProjectLookup(kind=kind, value=value):
            _project_resolve_requests.add(1, {"form": "typed", "kind": kind})
            resolution_method = kind
            project = await _resolve_typed_project(
                session,
                project_repository,
                kind=kind,
                value=value,
            )
        case _ as unreachable:  # pragma: no cover - ProjectLookup is closed
            assert_never(unreachable)

    if not project:
        detail = f"Project not found: '{lookup.value}'"
        # Trigger: resolution missed and the projects table is empty.
        # Why: a fresh install bootstraps config.json's default project before any
        #      reconciliation has created database rows (the one-shot CLI never runs
        #      the server lifespan), so the first read fails on the configured
        #      default and the bare not-found message reads as a broken install
        #      rather than a missing first-run step (#974 follow-up).
        # Outcome: the error names the setup command instead.
        if not await project_repository.find_all(session, limit=1, use_load_options=False):
            detail = (
                f"{detail}. No projects are set up yet — run "
                "'basic-memory project add <name> <path>' to create one."
            )
        raise HTTPException(status_code=404, detail=detail)

    # Trigger: this answer reports whether the project is the default.
    # Why: AppConfigDep is the config snapshot the lifespan built once at startup
    #   and never re-reads, so a `bm project default` run against a live server
    #   would leave it stale. The service follows config.json through
    #   ConfigManager's mtime cache and has no database fallback.
    # Outcome: the answer tracks the on-disk preference inside one process.
    default_project = await project_service.get_default_project_name()
    return ProjectResolveResponse(
        external_id=project.external_id,
        project_id=project.id,
        name=project.name,
        permalink=generate_permalink(project.name),
        path=normalize_project_path(project.path),
        is_active=project.is_active if hasattr(project, "is_active") else True,
        is_default=_is_configured_default(project, default_project),
        resolution_method=resolution_method,
    )


@router.get("/{project_id}", response_model=ProjectItem)
async def get_project_by_id(
    session: SessionDep,
    project_repository: ProjectRepositoryDep,
    project_service: ProjectServiceDep,
    app_config: AppConfigDep,
    project_id: str = Path(..., description="Project external ID (UUID)"),
) -> ProjectItem:
    """Get project by its external ID (UUID).

    This is the primary project retrieval method in v2, using stable UUID
    identifiers that won't change with project renames.

    Args:
        project_id: External ID (UUID string)

    Returns:
        Project information including external_id

    Raises:
        HTTPException: 404 if project not found

    Example:
        GET /v2/projects/550e8400-e29b-41d4-a716-446655440000
    """
    logger.debug(f"API v2 request: get_project_by_id for project_id={project_id}")

    project = await project_repository.get_by_external_id(session, project_id)
    if not project:
        raise HTTPException(
            status_code=404, detail=f"Project with external_id '{project_id}' not found"
        )

    # Same reason as resolve: the lifespan's config snapshot never re-reads, so the
    # preference is read here from config.json (mtime-cached, no database fallback).
    default_project = await project_service.get_default_project_name()
    return ProjectItem(
        id=project.id,
        external_id=project.external_id,
        name=project.name,
        path=normalize_project_path(project.path),
        is_default=_is_configured_default(project, default_project),
        require_note_checksum=app_config.require_note_checksum,
    )


@router.get("/{project_id}/info", response_model=ProjectInfoResponse)
async def get_project_info_by_id(
    project_service: ProjectServiceDep,
    session_maker: SessionMakerDep,
    project_repository: ProjectRepositoryDep,
    project_id: str = Path(..., description="Project external ID (UUID)"),
) -> ProjectInfoResponse:
    """Get detailed project information by external ID."""
    logger.debug(f"API v2 request: get_project_info_by_id for project_id={project_id}")
    async with db.scoped_session(session_maker) as session:
        project = await project_repository.get_by_external_id(session, project_id)
    if not project:
        raise HTTPException(
            status_code=404, detail=f"Project with external_id '{project_id}' not found"
        )
    return await project_service.get_project_info(project.name)


@router.patch("/{project_id}", response_model=ProjectStatusResponse)
async def update_project_by_id(
    project_service: ProjectServiceDep,
    session_maker: SessionMakerDep,
    project_repository: ProjectRepositoryDep,
    read_cache: ReadCacheDep,
    project_id: str = Path(..., description="Project external ID (UUID)"),
    path: Optional[str] = Body(None, description="New absolute path for the project"),
    is_active: Optional[bool] = Body(None, description="Status of the project (active/inactive)"),
) -> ProjectStatusResponse:
    """Update a project's information by external ID.

    Args:
        project_id: External ID (UUID string)
        path: Optional new absolute path for the project
        is_active: Optional status update for the project

    Returns:
        Response confirming the project was updated

    Raises:
        HTTPException: 400 if validation fails, 404 if project not found

    Example:
        PATCH /v2/projects/550e8400-e29b-41d4-a716-446655440000
        {"path": "/new/path"}
    """
    logger.debug(f"API v2 request: update_project_by_id for project_id={project_id}")

    try:
        # Validate that path is absolute if provided
        if path and not os.path.isabs(path):
            raise HTTPException(status_code=400, detail="Path must be absolute")

        # Get original project info for the response
        async with db.scoped_session(session_maker) as session:
            old_project = await project_repository.get_by_external_id(session, project_id)
        if not old_project:
            raise HTTPException(
                status_code=404, detail=f"Project with external_id '{project_id}' not found"
            )

        # Read the preference before and after the update: another client can run
        # `bm project default` between them, and the response must describe the
        # state on each side. The per-row is_default flag is never echoed — it is
        # shared state that goes stale, and a PATCH assigns no default.
        configured_default_before = await project_service.get_default_project_name()

        old_project_info = ProjectItem(
            id=old_project.id,
            external_id=old_project.external_id,
            name=old_project.name,
            path=old_project.path,
            is_default=_is_configured_default(old_project, configured_default_before),
        )

        # Update using project name (service layer still uses names internally)
        if path:
            # A path update changes the filesystem source behind every
            # resource key while project and entity UUIDs stay stable. The
            # service can update config before its DB follow-up completes,
            # so invalidate on every attempted move completion path.
            invalidation_scope = (
                invalidate_cache(read_cache, project_id)
                if read_cache is not None
                else nullcontext()
            )
            async with invalidation_scope, _retire_project_resolve(read_cache):
                await project_service.move_project(old_project.name, path)
        elif is_active is not None:
            async with _retire_project_resolve(read_cache):
                await project_service.update_project(old_project.name, is_active=is_active)

        # Get updated project info (use the same external_id)
        async with db.scoped_session(session_maker) as session:
            updated_project = await project_repository.get_by_external_id(session, project_id)
        if not updated_project:  # pragma: no cover
            raise HTTPException(
                status_code=404,
                detail=f"Project with external_id '{project_id}' not found after update",
            )

        configured_default_after = await project_service.get_default_project_name()
        is_default_now = _is_configured_default(updated_project, configured_default_after)

        return ProjectStatusResponse(
            message=f"Project '{updated_project.name}' updated successfully",
            status="success",
            default=is_default_now,
            old_project=old_project_info,
            new_project=ProjectItem(
                id=updated_project.id,
                external_id=updated_project.external_id,
                name=updated_project.name,
                path=updated_project.path,
                is_default=is_default_now,
            ),
        )
    except ValueError as e:  # pragma: no cover
        raise HTTPException(status_code=400, detail=str(e))  # pragma: no cover


@router.delete("/{project_id}", response_model=ProjectStatusResponse)
async def delete_project_by_id(
    project_service: ProjectServiceDep,
    session_maker: SessionMakerDep,
    project_repository: ProjectRepositoryDep,
    read_cache: ReadCacheDep,
    project_id: str = Path(..., description="Project external ID (UUID)"),
    delete_notes: bool = Query(
        False, description="If True, delete project directory from filesystem"
    ),
) -> ProjectStatusResponse:
    """Delete a project by external ID.

    Args:
        project_id: External ID (UUID string)
        delete_notes: If True, delete the project directory from the filesystem

    Returns:
        Response confirming the project was deleted

    Raises:
        HTTPException: 404 if not found

    Example:
        DELETE /v2/projects/550e8400-e29b-41d4-a716-446655440000?delete_notes=false
    """
    logger.debug(
        f"API v2 request: delete_project_by_id for project_id={project_id}, delete_notes={delete_notes}"
    )

    try:
        async with db.scoped_session(session_maker) as session:
            old_project = await project_repository.get_by_external_id(session, project_id)
        if not old_project:
            raise HTTPException(
                status_code=404, detail=f"Project with external_id '{project_id}' not found"
            )

        # Read the preference before the removal: it is the state the project had,
        # and remove_project clears a preference naming it only after the delete
        # commits.
        configured_default = await project_service.get_default_project_name()

        # Cached reads are answered before a route checks that its project exists,
        # so a deleted project's entries must be retired, not left to their TTL. A
        # removal that fails partway retires them too: what it committed is unknown.
        invalidation_scope = (
            invalidate_cache(read_cache, old_project.external_id)
            if read_cache is not None
            else nullcontext()
        )
        async with invalidation_scope, _retire_project_resolve(read_cache):
            # Delete using project name (service layer still uses names internally)
            file_delete_status = await project_service.remove_project(
                old_project.name, delete_notes=delete_notes
            )

        return ProjectStatusResponse(
            message=f"Project '{old_project.name}' removed successfully",
            status="success",
            # A delete appoints no replacement default: when it removed the
            # configured one, the preference is cleared, not reassigned.
            default=False,
            file_delete_status=file_delete_status,
            old_project=ProjectItem(
                id=old_project.id,
                external_id=old_project.external_id,
                name=old_project.name,
                path=old_project.path,
                is_default=_is_configured_default(old_project, configured_default),
            ),
            new_project=None,
        )
    except ValueError as e:  # pragma: no cover
        raise HTTPException(status_code=400, detail=str(e))  # pragma: no cover


@router.put("/{project_id}/default", response_model=ProjectStatusResponse)
async def set_default_project_by_id(
    project_service: ProjectServiceDep,
    session_maker: SessionMakerDep,
    project_repository: ProjectRepositoryDep,
    read_cache: ReadCacheDep,
    project_id: str = Path(..., description="Project external ID (UUID)"),
) -> ProjectStatusResponse:
    """Set a project as the default project by external ID.

    Args:
        project_id: External ID (UUID string) to set as default

    Returns:
        Response confirming the project was set as default

    Raises:
        HTTPException: 404 if project not found

    Example:
        PUT /v2/projects/550e8400-e29b-41d4-a716-446655440000/default
    """
    logger.debug(f"API v2 request: set_default_project_by_id for project_id={project_id}")

    try:
        # The previous default is whatever the local preference names. It may be
        # absent (no configured preference yet) or stale; a per-row flag left by
        # an older version is not a choice, so it is never echoed as one.
        configured_default = await project_service.get_default_project_name()

        async with db.scoped_session(session_maker) as session:
            previous_default = (
                await project_repository.get_by_permalink(
                    session, generate_permalink(configured_default)
                )
                if configured_default is not None
                else None
            )

            # Get the new default project by external_id
            new_default_project = await project_repository.get_by_external_id(session, project_id)
        if not new_default_project:
            raise HTTPException(
                status_code=404, detail=f"Project with external_id '{project_id}' not found"
            )

        # Set as default using project name (service layer still uses names internally)
        async with _retire_project_resolve(read_cache):
            await project_service.set_default_project(new_default_project.name)

        # Trigger: the previous configured preference named a project
        # Why: ProjectStatusResponse.old_project is Optional; the no-preference
        #   case must succeed with old_project=None
        # Outcome: response echoes the prior default only when one was configured
        old_project = (
            ProjectItem(
                id=previous_default.id,
                external_id=previous_default.external_id,
                name=previous_default.name,
                path=previous_default.path,
                is_default=False,
            )
            if previous_default
            else None
        )

        return ProjectStatusResponse(
            message=f"Project '{new_default_project.name}' set as default successfully",
            status="success",
            default=True,
            old_project=old_project,
            new_project=ProjectItem(
                id=new_default_project.id,
                external_id=new_default_project.external_id,
                name=new_default_project.name,
                path=new_default_project.path,
                is_default=True,
            ),
        )
    except ValueError as e:  # pragma: no cover
        raise HTTPException(status_code=400, detail=str(e))  # pragma: no cover
