"""Tests for the pure workspace project index lookups (no app or DB fixtures).

The spellings here are the ones production callers paste straight out of
`bm_project_list` and the workspace list: a trailing provenance label on the
project, and a workspace display name whose slug spells differently.
"""

from __future__ import annotations

import pytest

from basic_memory.mcp.workspace_project_index import (
    WorkspaceProjectEntry,
    WorkspaceProjectIndex,
    WorkspaceProjectLookupMiss,
    build_workspace_project_index,
    find_workspace_identifier,
    match_workspace_identifier,
    resolve_workspace_project_from_index,
    strip_project_source_label,
)
from basic_memory.schemas.cloud import WorkspaceInfo
from basic_memory.schemas.project_info import ProjectItem


def _workspace(
    tenant_id: str,
    slug: str,
    name: str,
    *,
    workspace_type: str = "organization",
    is_default: bool = False,
) -> WorkspaceInfo:
    return WorkspaceInfo(
        tenant_id=tenant_id,
        workspace_type=workspace_type,
        slug=slug,
        name=name,
        role="editor",
        is_default=is_default,
    )


def _project(
    name: str,
    *,
    id: int = 1,
    external_id: str = "11111111-1111-1111-1111-111111111111",
    is_default: bool = False,
) -> ProjectItem:
    return ProjectItem(
        id=id,
        external_id=external_id,
        name=name,
        path=f"/{name}",
        is_default=is_default,
    )


def _index(*entries: WorkspaceProjectEntry) -> WorkspaceProjectIndex:
    workspaces = tuple({entry.workspace.tenant_id: entry.workspace for entry in entries}.values())
    return build_workspace_project_index(workspaces, entries)


def _entry(workspace: WorkspaceInfo, project: ProjectItem) -> WorkspaceProjectEntry:
    return WorkspaceProjectEntry(workspace=workspace, project=project)


# --- strip_project_source_label ---


@pytest.mark.parametrize(
    ("identifier", "expected"),
    [
        ("Orion Central (cloud)", "Orion Central"),
        ("main (local)", "main"),
        ("main (LOCAL)", "main"),
        ("main (local+cloud)", "main"),
        ("  main (cloud)  ", "main"),
        ("main", "main"),
        # A string that is only a label is not a project name at all.
        ("(cloud)", "(cloud)"),
    ],
)
def test_strip_project_source_label(identifier: str, expected: str):
    assert strip_project_source_label(identifier) == expected


# --- resolve_workspace_project_from_index ---


@pytest.mark.asyncio
async def test_cloud_label_resolves_the_production_miss():
    """`Orion Central (cloud)` is pasted from `bm_project_list` output."""
    workspace = _workspace("team-orion", "neo-coordination", "Neo Coordination")
    orion = _project("Orion Central", external_id="aaaaaaaa-1111-1111-1111-111111111111")
    index = _index(_entry(workspace, orion))

    entry = await resolve_workspace_project_from_index(index, "Orion Central (cloud)")

    assert entry.qualified_name == "neo-coordination/orion-central"
    assert entry.project.permalink == "orion-central"


@pytest.mark.asyncio
async def test_local_label_resolves():
    workspace = _workspace("tenant-main", "main", "Main", workspace_type="personal")
    project = _project("main", external_id="bbbbbbbb-1111-1111-1111-111111111111")
    index = _index(_entry(workspace, project))

    entry = await resolve_workspace_project_from_index(index, "main (local)")

    assert entry.project.name == "main"


@pytest.mark.asyncio
async def test_unlabelled_display_name_resolves():
    """Name matching already normalizes case and spaces against the permalink."""
    workspace = _workspace("team-orion", "neo-coordination", "Neo Coordination")
    orion = _project("Orion Central", external_id="aaaaaaaa-1111-1111-1111-111111111111")
    index = _index(_entry(workspace, orion))

    entry = await resolve_workspace_project_from_index(index, "Orion Central")

    assert entry.project.permalink == "orion-central"


@pytest.mark.asyncio
async def test_qualified_spelling_with_a_label_resolves():
    workspace = _workspace("team-orion", "neo-coordination", "Neo Coordination")
    orion = _project("Orion Central", external_id="aaaaaaaa-1111-1111-1111-111111111111")
    index = _index(_entry(workspace, orion))

    entry = await resolve_workspace_project_from_index(
        index, "neo-coordination/Orion Central (cloud)"
    )

    assert entry.qualified_name == "neo-coordination/orion-central"


@pytest.mark.asyncio
async def test_exact_labelled_project_name_wins_over_the_stripped_reading():
    """A project really named `Notes (local)` keeps its own exact resolution."""
    workspace = _workspace("tenant-main", "main", "Main", workspace_type="personal")
    labelled = _project("Notes (local)", external_id="cccccccc-1111-1111-1111-111111111111")
    plain = _project("Notes", id=2, external_id="dddddddd-1111-1111-1111-111111111111")
    index = _index(_entry(workspace, labelled), _entry(workspace, plain))

    entry = await resolve_workspace_project_from_index(index, "Notes (local)")

    assert entry.project.name == "Notes (local)"


@pytest.mark.asyncio
async def test_stripped_retry_miss_propagates_a_lookup_miss():
    workspace = _workspace("team-orion", "neo-coordination", "Neo Coordination")
    orion = _project("Orion Central", external_id="aaaaaaaa-1111-1111-1111-111111111111")
    index = _index(_entry(workspace, orion))

    with pytest.raises(WorkspaceProjectLookupMiss, match="Available projects:"):
        await resolve_workspace_project_from_index(index, "Missing Project (cloud)")


@pytest.mark.asyncio
async def test_ambiguity_is_not_retried_away():
    """A cross-workspace collision still refuses rather than routing silently."""
    first = _workspace("tenant-a", "alpha", "Alpha")
    second = _workspace("tenant-b", "beta", "Beta")
    shared_a = _project("main", external_id="eeeeeeee-1111-1111-1111-111111111111")
    shared_b = _project("main", id=2, external_id="ffffffff-1111-1111-1111-111111111111")
    index = _index(_entry(first, shared_a), _entry(second, shared_b))

    with pytest.raises(ValueError, match="exists in multiple workspaces"):
        await resolve_workspace_project_from_index(index, "main (cloud)")


# --- workspace display-name lookup ---


def test_display_name_resolves_by_its_slug():
    """`Powered Now` names the workspace whose display name is `PoweredNow`."""
    workspace = _workspace("tenant-powered", "powered-now", "PoweredNow")

    assert match_workspace_identifier((workspace,), "Powered Now") is workspace
    assert find_workspace_identifier((workspace,), "Powered Now") is workspace


def test_two_display_names_that_slugify_alike_raise():
    first = _workspace("tenant-a", "a", "PoweredNow")
    second = _workspace("tenant-b", "b", "Powered-Now")

    with pytest.raises(ValueError, match="matched multiple workspaces") as exc_info:
        match_workspace_identifier((first, second), "powered now")

    assert "slugs: a, b" in str(exc_info.value)


def test_exact_slug_still_beats_a_slugified_display_name():
    """The slug tier keeps priority, so a slug-owned workspace is never shadowed."""
    slug_owner = _workspace("tenant-a", "powered-now", "Other Name")
    named = _workspace("tenant-b", "b", "Powered Now")

    assert find_workspace_identifier((named, slug_owner), "powered-now") is slug_owner


def test_a_slugified_input_matches_a_workspace_slug():
    """`Powered Now` names the workspace whose *slug* is `powered-now`, renamed display aside."""
    workspace = _workspace("tenant-powered", "powered-now", "Renamed Org")

    assert find_workspace_identifier((workspace,), "Powered Now") is workspace
    assert match_workspace_identifier((workspace,), "Powered Now") is workspace


@pytest.mark.parametrize("reverse", [False, True], ids=["A,B", "B,A"])
def test_a_slug_and_another_name_that_slugify_alike_are_ambiguous(reverse: bool):
    """A's slug matches; B's display name matches. Neither may win by iteration order."""
    slug_owner = _workspace("tenant-a", "powered-now", "Renamed Org")
    name_owner = _workspace("tenant-b", "different-org", "Powered-Now")
    workspaces = (name_owner, slug_owner) if reverse else (slug_owner, name_owner)

    with pytest.raises(ValueError, match="matched multiple workspaces") as exc_info:
        match_workspace_identifier(workspaces, "Powered Now")

    message = str(exc_info.value)
    assert "powered-now" in message
    assert "different-org" in message

    # find_workspace_identifier raises too: returning None would report "not found"
    # for a spelling that in fact names two workspaces.
    with pytest.raises(ValueError, match="matched multiple workspaces"):
        find_workspace_identifier(workspaces, "Powered Now")


@pytest.mark.parametrize("reverse", [False, True], ids=["A,B", "B,A"])
def test_exact_slug_and_exact_display_name_keep_priority(reverse: bool):
    """The new tier is last: A answers its own slug and its own display name."""
    slug_owner = _workspace("tenant-a", "powered-now", "Renamed Org")
    name_owner = _workspace("tenant-b", "different-org", "Powered-Now")
    workspaces = (name_owner, slug_owner) if reverse else (slug_owner, name_owner)

    assert find_workspace_identifier(workspaces, "powered-now") is slug_owner
    assert find_workspace_identifier(workspaces, "Renamed Org") is slug_owner
