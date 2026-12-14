"""Workspace project index values, context cache helpers, and pure lookup logic."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, TYPE_CHECKING, Optional, Sequence, cast
from uuid import UUID

from basic_memory.schemas.cloud import WorkspaceInfo
from basic_memory.schemas.project_info import ProjectItem
from basic_memory.utils import generate_permalink

if TYPE_CHECKING:
    from fastmcp import Context

WORKSPACE_PROJECT_INDEX_STATE_KEY = "workspace_project_index"


class WorkspaceProjectLookupMiss(ValueError):
    """A project was absent from the workspace index rather than ambiguous.

    Misses are retried once against a freshly rebuilt index because the session
    cache may predate an out-of-band project creation.
    """


@dataclass(frozen=True)
class WorkspaceProjectEntry:
    """A cloud project resolved together with the workspace that owns it."""

    workspace: WorkspaceInfo
    project: ProjectItem

    @property
    def qualified_name(self) -> str:
        return f"{self.workspace.slug}/{self.project.permalink}"


@dataclass(frozen=True)
class FailedWorkspace:
    """A workspace whose projects could not be listed, and the server's reason.

    The reason is what tells the user what to do, for example that a cloud
    workspace reached its spending limit, so every error about it carries it.
    """

    workspace: WorkspaceInfo
    reason: str

    @property
    def summary(self) -> str:
        return f"{self.workspace.slug}: {self.reason}"


@dataclass(frozen=True)
class WorkspaceProjectIndex:
    """Session-local project lookup keyed by permalink and external_id."""

    workspaces: tuple[WorkspaceInfo, ...]
    entries: tuple[WorkspaceProjectEntry, ...]
    entries_by_permalink: dict[str, tuple[WorkspaceProjectEntry, ...]]
    entries_by_external_id: dict[str, WorkspaceProjectEntry] = field(default_factory=dict)
    failed_workspaces: tuple[FailedWorkspace, ...] = ()
    # The one workspace this snapshot's entries cover when discovery was scoped
    # to a '<workspace>/<project>' spelling. None means the whole account. A
    # scoped snapshot answers workspace-local readings only; see
    # resolve_workspace_project_from_index.
    scoped_workspace: Optional[WorkspaceInfo] = None

    def failure_for(self, workspace: WorkspaceInfo) -> FailedWorkspace | None:
        return next(
            (
                failed
                for failed in self.failed_workspaces
                if failed.workspace.tenant_id == workspace.tenant_id
            ),
            None,
        )

    @property
    def failure_summary(self) -> str:
        return "; ".join(failed.summary for failed in self.failed_workspaces)


def workspace_not_loaded_message(failed: FailedWorkspace) -> str:
    workspace = failed.workspace
    return f"Projects for workspace '{workspace.name}' ({workspace.slug}) could not be loaded: {failed.reason}"


async def get_cached_active_project(context: Optional[Context]) -> Optional[ProjectItem]:
    """Return the cached active project from context when available."""
    if not context:
        return None

    cached_raw = await context.get_state("active_project")
    if isinstance(cached_raw, dict):
        return ProjectItem.model_validate(cached_raw)
    return None


async def set_cached_active_project(
    context: Optional[Context],
    active_project: ProjectItem,
) -> None:
    """Persist the active project and known default-project metadata in context."""
    if not context:
        return

    await context.set_state("active_project", active_project.model_dump())
    if active_project.is_default:
        await context.set_state("default_project_name", active_project.name)


async def clear_cached_active_project(context: Optional[Context]) -> None:
    """Clear cached project metadata that may no longer match the active route."""
    if not context:
        return

    await context.set_state("active_project", None)
    await context.set_state("default_project_name", None)


async def get_cached_active_workspace(context: Optional[Context]) -> Optional[WorkspaceInfo]:
    """Return the cached active workspace from context when available."""
    if not context:
        return None

    cached_raw = await context.get_state("active_workspace")
    if isinstance(cached_raw, dict):
        return WorkspaceInfo.model_validate(cached_raw)
    return None


async def set_cached_active_workspace(
    context: Optional[Context],
    active_workspace: WorkspaceInfo,
) -> None:
    """Persist workspace context and clear project cache when the tenant changes."""
    if not context:
        return

    cached_workspace = await get_cached_active_workspace(context)
    if cached_workspace and cached_workspace.tenant_id != active_workspace.tenant_id:
        # Project names are only unique inside one workspace. A cached project
        # from the previous tenant must not survive a workspace route change.
        await clear_cached_active_project(context)

    await context.set_state("active_workspace", active_workspace.model_dump())


async def clear_cached_active_workspace_for_local_route(
    context: Optional[Context],
) -> None:
    """Drop tenant workspace metadata before routing through a local project."""
    if not context:
        return

    await context.set_state("active_workspace", None)


async def get_cached_default_project(context: Optional[Context]) -> Optional[str]:
    """Return the cached default project name from context when available."""
    if not context:
        return None

    cached_default = await context.get_state("default_project_name")
    if isinstance(cached_default, str):
        return cached_default
    return None


def workspace_project_index_from_state(raw: object) -> WorkspaceProjectIndex | None:
    """Deserialize a cached workspace project index from MCP context state."""
    if not isinstance(raw, dict):
        return None

    raw_mapping = cast(dict[str, object], raw)
    workspaces_raw = raw_mapping.get("workspaces")
    entries_raw = raw_mapping.get("entries")
    if not isinstance(workspaces_raw, list) or not isinstance(entries_raw, list):
        return None

    workspaces = tuple(WorkspaceInfo.model_validate(item) for item in workspaces_raw)
    failed_workspaces_raw = raw_mapping.get("failed_workspaces", [])
    if not isinstance(failed_workspaces_raw, list):
        return None
    failed_workspaces: list[FailedWorkspace] = []
    for item in failed_workspaces_raw:
        if not isinstance(item, dict):
            return None
        failed_mapping = cast(dict[str, object], item)
        reason = failed_mapping.get("reason")
        # A cache written before failures carried reasons is rebuilt, not guessed at.
        if not isinstance(reason, str):
            return None
        failed_workspaces.append(
            FailedWorkspace(
                workspace=WorkspaceInfo.model_validate(failed_mapping.get("workspace")),
                reason=reason,
            )
        )
    entries_list: list[WorkspaceProjectEntry] = []
    for item in entries_raw:
        if not isinstance(item, dict):
            continue
        item_mapping = cast(dict[str, object], item)
        workspace_raw = item_mapping.get("workspace")
        project_raw = item_mapping.get("project")
        if workspace_raw is None or project_raw is None:
            continue
        entries_list.append(
            WorkspaceProjectEntry(
                workspace=WorkspaceInfo.model_validate(workspace_raw),
                project=ProjectItem.model_validate(project_raw),
            )
        )
    return build_workspace_project_index(
        workspaces,
        tuple(entries_list),
        failed_workspaces=tuple(failed_workspaces),
    )


def workspace_project_index_to_state(index: WorkspaceProjectIndex) -> dict[str, Any]:
    """Serialize a workspace project index for MCP context state."""
    return {
        "workspaces": [workspace.model_dump() for workspace in index.workspaces],
        "failed_workspaces": [
            {"workspace": failed.workspace.model_dump(), "reason": failed.reason}
            for failed in index.failed_workspaces
        ],
        "entries": [
            {
                "workspace": entry.workspace.model_dump(),
                "project": entry.project.model_dump(),
            }
            for entry in index.entries
        ],
    }


def build_workspace_project_index(
    workspaces: tuple[WorkspaceInfo, ...],
    entries: tuple[WorkspaceProjectEntry, ...],
    *,
    failed_workspaces: tuple[FailedWorkspace, ...] = (),
    scoped_workspace: Optional[WorkspaceInfo] = None,
) -> WorkspaceProjectIndex:
    """Build permalink and external_id lookup tables for workspace-project entries."""
    grouped: dict[str, list[WorkspaceProjectEntry]] = {}
    by_external_id: dict[str, WorkspaceProjectEntry] = {}
    for entry in entries:
        grouped.setdefault(entry.project.permalink, []).append(entry)
        by_external_id[entry.project.external_id] = entry

    return WorkspaceProjectIndex(
        workspaces=workspaces,
        entries=entries,
        entries_by_permalink={
            permalink: tuple(items)
            for permalink, items in sorted(grouped.items(), key=lambda item: item[0])
        },
        entries_by_external_id=by_external_id,
        failed_workspaces=failed_workspaces,
        scoped_workspace=scoped_workspace,
    )


def format_qualified_choices(entries: Sequence[WorkspaceProjectEntry]) -> str:
    """Format qualified project choices for collision errors."""
    return " or ".join(entry.qualified_name for entry in entries)


# --- Identifier normalization ---

# bm_project_list prints provenance on every line ('- orion-central (cloud) [uuid]')
# and callers paste the line. The suffix is display metadata, not part of the name,
# so lookups must accept it while still trying the literal spelling first.
_PROJECT_SOURCE_LABEL = re.compile(r"\s*\((?:cloud|local|local\+cloud)\)\s*$", re.IGNORECASE)


def strip_project_source_label(identifier: str) -> str:
    """Return the identifier without bm_project_list's trailing source label.

    'Orion Central (cloud)' -> 'Orion Central'; 'main (local)' -> 'main'.
    A string that is only a label is returned unchanged: looking up '' would
    report a miss for a project the caller never named.
    """
    stripped = _PROJECT_SOURCE_LABEL.sub("", identifier).strip()
    return stripped or identifier


def find_workspace_identifier(
    workspaces: tuple[WorkspaceInfo, ...],
    workspace_identifier: str,
) -> WorkspaceInfo | None:
    """Resolve a qualified route segment by slug, tenant_id, then display name.

    A slug or display name whose permalink matches the caller's spelling is also
    matched, last: after exact slug, tenant_id and name, a workspace whose slug
    *or* name permalinks to the same string is the one copied from bm_project_list.

    Returns None when nothing matches, so a caller probing whether a segment
    *is* a workspace can ask without catching. The precedence lives here only:
    slugs win globally over tenant ids, which win over display names, so one
    workspace's display name never shadows another's slug. A second matcher
    that walked the list once and took the first field to hit would decide by
    iteration order instead, and did — it sent a route naming a slug-owned
    workspace to a whole-permalink project in a third workspace entirely.
    """
    slug_matches = [
        workspace
        for workspace in workspaces
        if workspace.slug.casefold() == workspace_identifier.casefold()
    ]
    if slug_matches:
        return slug_matches[0]

    tenant_matches = [
        workspace for workspace in workspaces if workspace.tenant_id == workspace_identifier
    ]
    if tenant_matches:
        return tenant_matches[0]

    name_matches = [
        workspace
        for workspace in workspaces
        if workspace.name.casefold() == workspace_identifier.casefold()
    ]
    if len(name_matches) > 1:
        candidates = ", ".join(workspace.slug for workspace in name_matches)
        raise ValueError(
            f"Workspace name '{workspace_identifier}' matched multiple workspaces "
            f"(slugs: {candidates}). Use the workspace slug or tenant_id to disambiguate."
        )
    if name_matches:
        return name_matches[0]

    # Trigger: the caller wrote a workspace's slug or display name with spaces or
    #   caps the stored spelling does not carry ('Powered Now' beside slug
    #   'powered-now', or beside display name 'Renamed Org').
    # Why: bm_project_list shows names and slugs, so either gets pasted; exact tiers
    #   above keep slug, tenant_id and exact-name priority intact, and both sources
    #   are compared because the slug that matches may belong to a workspace whose
    #   display name does not. Comparing normalized names alone silently chose the
    #   workspace with the matching *name* (B: slug 'different-org', name
    #   'Powered-Now') over the one the caller meant (A: slug 'powered-now'), so the
    #   answer depended on which workspace the caller was shown.
    # Outcome: resolve when exactly one workspace's slug or display name slugifies
    #   to the same permalink, else raise the same disambiguation error names do —
    #   A beside B is ambiguous in either iteration order, never silently B.
    slugified = generate_permalink(workspace_identifier)
    slugified_matches: dict[str, WorkspaceInfo] = {}
    for workspace in workspaces:
        if slugified in (
            generate_permalink(workspace.slug),
            generate_permalink(workspace.name),
        ):
            slugified_matches[workspace.tenant_id] = workspace
    if len(slugified_matches) > 1:
        candidates = ", ".join(workspace.slug for workspace in slugified_matches.values())
        raise ValueError(
            f"Workspace '{workspace_identifier}' matched multiple workspaces "
            f"(slugs: {candidates}). Use the workspace slug or tenant_id to disambiguate."
        )
    if slugified_matches:
        return next(iter(slugified_matches.values()))

    return None


def match_workspace_identifier(
    workspaces: tuple[WorkspaceInfo, ...],
    workspace_identifier: str,
) -> WorkspaceInfo:
    """Resolve a qualified route segment, failing when nothing matches."""
    workspace = find_workspace_identifier(workspaces, workspace_identifier)
    if workspace is not None:
        return workspace

    available = ", ".join(item.slug for item in workspaces)
    raise ValueError(
        f"Workspace '{workspace_identifier}' was not found by slug, tenant_id, or name. "
        f"Available workspace slugs: {available}"
    )


async def _resolve_project_from_index(
    index: WorkspaceProjectIndex,
    project: str,
    context: Optional[Context] = None,
) -> WorkspaceProjectEntry:
    """Resolve a project against one concrete workspace-index snapshot."""
    try:
        canonical_external_id = str(UUID(project))
        entry = index.entries_by_external_id.get(canonical_external_id)
        if entry:
            return entry
    except ValueError:
        pass

    from basic_memory.mcp.project_context_identifiers import split_qualified_project_identifier

    # '<workspace>/<project>' and a project literally named 'acme/docs' are the
    # same shape, and only the index can tell them apart — so try both readings,
    # qualified first. Qualified wins because it is the spelling this module's
    # own disambiguation errors teach, and because it names a workspace
    # explicitly: reading it as some other workspace's whole permalink runs the
    # call against a tenant the caller did not name. The whole-permalink reading
    # is the fallback, which is what makes a slash-bearing project name routable
    # at all rather than failing with "Workspace 'Research' was not found".
    workspace_identifier, project_identifier = split_qualified_project_identifier(project)
    whole_permalink = generate_permalink(project)
    qualified_workspace = (
        find_workspace_identifier(index.workspaces, workspace_identifier)
        if workspace_identifier
        else None
    )
    qualified_hit = qualified_workspace is not None and any(
        entry.workspace.tenant_id == qualified_workspace.tenant_id
        for entry in index.entries_by_permalink.get(generate_permalink(project_identifier), ())
    )
    if not qualified_hit and whole_permalink in index.entries_by_permalink:
        # Trigger: the qualified reading misses, but the whole identifier spells
        #   a project permalink that exists.
        # Why: that reading is workspace-agnostic - it resolves to whichever
        #   workspace holds the project, with the default workspace breaking a
        #   tie - so a one-workspace snapshot cannot decide it. 'ws/main' would
        #   resolve inside 'ws' on a scoped read and jump to the default
        #   workspace's same-named project on a full one, silently, for the same
        #   command (#2305 review).
        # Outcome: report a miss; the caller widens to the full index and only
        #   then accepts the fallback, so default selection and ambiguity are
        #   decided over every workspace.
        if index.scoped_workspace is not None:
            raise WorkspaceProjectLookupMiss(
                f"Project '{project}' may name a whole project permalink, "
                "which needs every workspace to decide."
            )
        workspace_identifier, project_identifier = None, project

    project_permalink = generate_permalink(project_identifier)

    if workspace_identifier:
        workspace = match_workspace_identifier(index.workspaces, workspace_identifier)
        matches = [
            entry
            for entry in index.entries_by_permalink.get(project_permalink, ())
            if entry.workspace.tenant_id == workspace.tenant_id
        ]
        if not matches:
            if (failed := index.failure_for(workspace)) is not None:
                raise WorkspaceProjectLookupMiss(workspace_not_loaded_message(failed))
            available = ", ".join(
                entry.qualified_name
                for entry in index.entries
                if entry.workspace.tenant_id == workspace.tenant_id
            )
            raise WorkspaceProjectLookupMiss(
                f"Project '{project_identifier}' was not found in workspace "
                f"'{workspace.name}' ({workspace.slug}). Available projects: {available}."
            )
        if len(matches) > 1:
            details = ", ".join(
                f"{entry.qualified_name} ({entry.project.external_id})" for entry in matches
            )
            raise ValueError(
                f"Project '{project_identifier}' matched multiple projects in workspace "
                f"'{workspace.name}' ({workspace.slug}). Project permalinks must be unique. "
                f"Matches: {details}"
            )
        return matches[0]

    matches = list(index.entries_by_permalink.get(project_permalink, ()))
    if not matches:
        failed_note = ""
        if index.failed_workspaces:
            failed_note = (
                f" Project discovery failed for {index.failure_summary}. "
                "Use a qualified project from an indexed workspace."
            )
        available = ", ".join(entry.qualified_name for entry in index.entries)
        raise WorkspaceProjectLookupMiss(
            f"Project '{project}' was not found in indexed cloud workspaces. "
            f"Available projects: {available}.{failed_note}"
        )

    cached_workspace = await get_cached_active_workspace(context)
    if cached_workspace:
        cached_matches = [
            entry for entry in matches if entry.workspace.tenant_id == cached_workspace.tenant_id
        ]
        if cached_matches:
            return cached_matches[0]

    if len(matches) > 1:
        default_match = next((entry for entry in matches if entry.workspace.is_default), None)
        if default_match:
            return default_match

        choices = format_qualified_choices(matches)
        details = "\n".join(
            f"- {entry.workspace.name} ({entry.workspace.slug}): {entry.qualified_name}"
            for entry in matches
        )
        raise ValueError(
            f"Project '{project}' exists in multiple workspaces. Use: {choices}\n{details}"
        )

    if index.failed_workspaces:
        qualified_name = matches[0].qualified_name
        raise ValueError(
            f"Project '{project}' was found as {qualified_name}, but project discovery "
            f"failed for {index.failure_summary}. Use '{qualified_name}' to route "
            "explicitly."
        )

    return matches[0]


async def resolve_workspace_project_from_index(
    index: WorkspaceProjectIndex,
    project: str,
    context: Optional[Context] = None,
) -> WorkspaceProjectEntry:
    """Resolve a project against one concrete workspace-index snapshot.

    The spelling is tried exactly first, so a project whose own name ends in
    ' (local)' still resolves as itself. Only a miss retries the same spelling
    without bm_project_list's source label, which callers paste verbatim.

    That retry needs a second look at the same snapshot, which is fine for one
    snapshot. A caller that can rebuild the index should use the literal variant
    next door, refresh on a miss, and strip only after both literal attempts: a
    stale snapshot cannot tell 'Notes' from a 'Notes (local)' created since, so
    stripping first returns the wrong project without ever refreshing (#8791).
    """
    try:
        return await _resolve_project_from_index(index, project, context)
    except WorkspaceProjectLookupMiss:
        unlabelled = strip_project_source_label(project)
        if unlabelled == project:
            raise
        return await _resolve_project_from_index(index, unlabelled, context)


async def resolve_workspace_project_literal(
    index: WorkspaceProjectIndex,
    project: str,
    context: Optional[Context] = None,
) -> WorkspaceProjectEntry:
    """Resolve a project by the spelling exactly as written, never stripping labels.

    A project really named 'Notes (local)' resolves as itself even beside a
    'Notes' sibling, which is what lets a caller with refresh ability keep the
    literal reading authoritative. The label retry deliberately lives one level
    up (resolve_workspace_project_from_index for one-snapshot callers,
    resolve_workspace_project_identifier for routing) because it belongs after
    the refresh: a stale snapshot cannot tell 'Notes' from 'Notes (local)'.
    """
    return await _resolve_project_from_index(index, project, context)
