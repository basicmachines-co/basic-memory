"""Direct unit tests for resolve_project_path_route (#1415, #1421).

The resolver is the single routing seam for the posix tools: a supplied project
settles the call and the whole path is inside it, an omitted project routes by
first segment, and unqualified input refuses instead of defaulting whenever more
than one project is addressable. The local-config tests drive the function
branch-by-branch against configs written through the test ConfigManager; no API
client is involved there because local-config matching never leaves the
process. The cloud section at the bottom stands up a factory-mode session,
where the project list comes from the tenant instead.
"""

import re
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import AsyncIterator, Optional

import pytest
from fastmcp.exceptions import ToolError

import basic_memory.mcp.async_client as async_client
import basic_memory.mcp.project_context as project_context
from basic_memory.config import ConfigManager
from basic_memory.config_models import ProjectEntry
from basic_memory.mcp.project_context import (
    AddressableProject,
    addressable_projects,
    DetectedProjectRoute,
    ProjectPathRoute,
    AmbiguousMountError,
    OTHER_WORKSPACES_HINT,
    UnqualifiedPathRefusedError,
    detect_project_from_identifier_prefix,
    invalidate_project_caches,
    resolve_project_parameter,
    resolve_project_path_route,
    resolve_workspace_project_identifier,
    resolve_workspace_qualified_identifier,
    resolve_workspace_qualified_memory_url,
)
from basic_memory.project_constraint import ProjectConstraintError
from basic_memory.mcp.project_context_identifiers import (
    split_project_permalink_prefix,
)
from basic_memory.mcp.workspace_project_index import (
    FailedWorkspace,
    ProjectNotFound,
    WorkspaceNotFound,
    WorkspaceProjectEntry,
    WorkspaceProjectIndex,
    WorkspaceProjectLookupMiss,
    build_workspace_project_index,
    resolve_workspace_project_from_index,
)
from basic_memory.schemas.cloud import WorkspaceInfo
from basic_memory.schemas.project_info import ProjectItem, ProjectList
from basic_memory.utils import generate_permalink
from tests.mcp.conftest import ContextState, ctx


@pytest.fixture(autouse=True)
def clean_project_env(monkeypatch):
    """The env constraint acts as an explicit project; clear it by default."""
    monkeypatch.delenv("BASIC_MEMORY_MCP_PROJECT", raising=False)


@pytest.fixture
def multi_project_config(config_manager, tmp_path_factory):
    """Three local projects, one with a spaced display name for permalink tests.

    No local default preference is configured, so unqualified input still has to
    refuse here; the preference has its own section below.
    """
    config = config_manager.load_config()
    config.projects["second-project"] = ProjectEntry(
        path=str(tmp_path_factory.mktemp("second-project-config"))
    )
    config.projects["My Research"] = ProjectEntry(
        path=str(tmp_path_factory.mktemp("my-research-config"))
    )
    config.default_project = None
    config_manager.save_config(config)
    return config_manager


@pytest.fixture
def empty_project_config(config_manager):
    """A config with no projects at all (cloud-only local client)."""
    config = config_manager.load_config()
    config.projects = {}
    config_manager.save_config(config)
    return config_manager


# --- project_id passthrough ---


@pytest.mark.asyncio
async def test_project_id_bypasses_prefix_parsing(multi_project_config):
    """project_id routes by external UUID, so even a conflicting-looking prefix
    is never examined — documented limitation, mirroring read_note. The route
    echoes the caller's id so tool call sites can pass the route alone."""
    route = await resolve_project_path_route(
        "second-project/notes/foo",
        project="test-project",
        project_id="11111111-1111-1111-1111-111111111111",
    )

    assert route == ProjectPathRoute(
        project="test-project",
        path="second-project/notes/foo",
        stripped=False,
        project_id="11111111-1111-1111-1111-111111111111",
    )


# --- rule 1: first-segment routing ---


@pytest.mark.asyncio
async def test_first_segment_routes_with_remainder(multi_project_config):
    route = await resolve_project_path_route(
        "second-project/notes/foo", project=None, project_id=None
    )

    assert route == ProjectPathRoute(project="second-project", path="notes/foo", stripped=True)


@pytest.mark.asyncio
async def test_single_segment_project_names_project_root(multi_project_config):
    """A bare project name routes with an empty remainder — ls 'second-project'
    lists that project's root."""
    route = await resolve_project_path_route("second-project", project=None, project_id=None)

    assert route == ProjectPathRoute(project="second-project", path="", stripped=True)


@pytest.mark.asyncio
async def test_extension_bearing_project_name_names_project_root(config_manager, tmp_path_factory):
    """An exact display name remains a project-root escape hatch even when its
    extension would be stripped from the project's permalink."""
    config = config_manager.load_config()
    config.projects["docs.txt"] = ProjectEntry(
        path=str(tmp_path_factory.mktemp("extension-project"))
    )
    config_manager.save_config(config)

    route = await resolve_project_path_route("docs.txt", project=None, project_id=None)

    assert route == ProjectPathRoute(project="docs.txt", path="", stripped=True)


@pytest.mark.asyncio
async def test_extension_bearing_project_name_root_accepts_normalized_spelling(
    config_manager, tmp_path_factory
):
    config = config_manager.load_config()
    config.projects["My Docs.txt"] = ProjectEntry(path=str(tmp_path_factory.mktemp("my-docs-txt")))
    config.projects["Research"] = ProjectEntry(path=str(tmp_path_factory.mktemp("research")))
    config_manager.save_config(config)

    route = await resolve_project_path_route("my-docs.txt", project=None, project_id=None)

    assert route == ProjectPathRoute(project="My Docs.txt", path="", stripped=True)


@pytest.mark.asyncio
async def test_memory_url_prefix_routes(multi_project_config):
    route = await resolve_project_path_route(
        "memory://second-project/notes/foo", project=None, project_id=None
    )

    assert route == ProjectPathRoute(project="second-project", path="notes/foo", stripped=True)


@pytest.mark.asyncio
async def test_namespace_syntax_routes(multi_project_config):
    """'project::note' normalizes to path syntax before prefix detection."""
    route = await resolve_project_path_route(
        "second-project::notes/foo", project=None, project_id=None
    )

    assert route == ProjectPathRoute(project="second-project", path="notes/foo", stripped=True)


@pytest.mark.asyncio
async def test_display_name_matches_by_permalink(multi_project_config):
    """The permalink form routes to the canonical config name, spaces and all."""
    route = await resolve_project_path_route("my-research/notes/foo", project=None, project_id=None)

    assert route == ProjectPathRoute(project="My Research", path="notes/foo", stripped=True)


@pytest.mark.asyncio
async def test_multi_segment_project_permalink_routes(config_manager, tmp_path_factory):
    """Project names may contain '/', and generate_permalink keeps it, so a
    mount's permalink can span several segments. Comparing only the first
    segment advertised '/research/2026' at the root and then could not enter it;
    the longest matching permalink wins, so the nested name beats its own
    prefix."""
    config = config_manager.load_config()
    config.projects["Research"] = ProjectEntry(path=str(tmp_path_factory.mktemp("research")))
    config.projects["Research/2026"] = ProjectEntry(
        path=str(tmp_path_factory.mktemp("research-2026"))
    )
    config_manager.save_config(config)

    root = await resolve_project_path_route("research/2026", project=None, project_id=None)
    assert root == ProjectPathRoute(project="Research/2026", path="", stripped=True)

    nested = await resolve_project_path_route(
        "research/2026/notes/x", project=None, project_id=None
    )
    assert nested == ProjectPathRoute(project="Research/2026", path="notes/x", stripped=True)

    # The one-segment mount still claims paths its longer sibling does not.
    shallow = await resolve_project_path_route("research/notes/x", project=None, project_id=None)
    assert shallow == ProjectPathRoute(project="Research", path="notes/x", stripped=True)


@pytest.mark.asyncio
async def test_multi_segment_mount_agrees_with_explicit_workspace_spelling(
    config_manager, tmp_path_factory
):
    """The explicit-workspace escape hatch has to survive slash-bearing names.

    With mount 'Research/2026' detected and project='acme/Research/2026' passed,
    inferring qualification from the first slash read the detected mount as
    workspace 'Research' plus project '2026', so two agreeing spellings were
    rejected as a conflict. Segment count settles it without guessing.
    """
    config = config_manager.load_config()
    config.projects["Research/2026"] = ProjectEntry(
        path=str(tmp_path_factory.mktemp("research-2026-agree"))
    )
    config_manager.save_config(config)

    route = await resolve_project_path_route(
        "research/2026/notes/x", project="acme/Research/2026", project_id=None
    )

    # The explicit spelling is used as given and the path stays inside it.
    assert route == ProjectPathRoute(
        project="acme/Research/2026", path="research/2026/notes/x", stripped=False
    )


@pytest.mark.asyncio
async def test_colliding_mount_permalinks_refuse_rather_than_pick(config_manager, tmp_path_factory):
    """Two names that normalize to one permalink are one address for two
    projects, and the resolver must not choose.

    add_project refuses this now, so only a config written before that check or
    edited by hand can reach it — but silently keeping whichever sorted last
    read that project's content under the other's name, which is worse than a
    loud failure naming both.
    """
    config = config_manager.load_config()
    config.projects["My Docs"] = ProjectEntry(path=str(tmp_path_factory.mktemp("my-docs-a")))
    config.projects["my-docs"] = ProjectEntry(path=str(tmp_path_factory.mktemp("my-docs-b")))
    config_manager.save_config(config)

    with pytest.raises(AmbiguousMountError) as excinfo:
        await resolve_project_path_route("my-docs/notes", project=None, project_id=None)

    assert "My Docs" in str(excinfo.value)
    assert "my-docs" in str(excinfo.value)


@pytest.mark.asyncio
async def test_colliding_mounts_only_fail_the_paths_that_name_them(
    config_manager, tmp_path_factory
):
    """An ambiguity fails the calls that depend on it, and no others.

    Raising while building the lookup table rejected every non-empty path in the
    session, so an unrelated project became unreachable and the exact-name
    escape hatch the error itself recommends did not work — that call never goes
    through the ambiguous lookup at all.
    """
    config = config_manager.load_config()
    config.projects["My Docs"] = ProjectEntry(path=str(tmp_path_factory.mktemp("dup-a")))
    config.projects["my-docs"] = ProjectEntry(path=str(tmp_path_factory.mktemp("dup-b")))
    config.projects["Other"] = ProjectEntry(path=str(tmp_path_factory.mktemp("dup-other")))
    config_manager.save_config(config)

    # A path claimed by an unrelated mount is unaffected.
    unrelated = await resolve_project_path_route("other/note", project=None, project_id=None)
    assert unrelated == ProjectPathRoute(project="Other", path="note", stripped=True)

    # So is the escape hatch, for the unrelated project...
    hatch = await resolve_project_path_route("note", project="Other", project_id=None)
    assert hatch == ProjectPathRoute(project="Other", path="note", stripped=False)

    # ...and for either side of the collision, which naming exactly must reach.
    for name in ("My Docs", "my-docs"):
        route = await resolve_project_path_route("note", project=name, project_id=None)
        assert route == ProjectPathRoute(project=name, path="note", stripped=False)

    # The path that genuinely names both still refuses, naming both.
    with pytest.raises(AmbiguousMountError) as excinfo:
        await resolve_project_path_route("my-docs/note", project=None, project_id=None)
    assert "My Docs" in str(excinfo.value)
    assert "my-docs" in str(excinfo.value)


@pytest.mark.asyncio
async def test_colliding_mount_exact_root_prefers_raw_display_name(
    config_manager, tmp_path_factory
):
    """An exact raw name remains the root escape hatch when normalized names collide."""
    config = config_manager.load_config()
    config.projects["My Docs"] = ProjectEntry(path=str(tmp_path_factory.mktemp("root-dup-a")))
    config.projects["my-docs"] = ProjectEntry(path=str(tmp_path_factory.mktemp("root-dup-b")))
    config_manager.save_config(config)

    route = await resolve_project_path_route("my-docs", project=None, project_id=None)

    assert route == ProjectPathRoute(project="my-docs", path="", stripped=True)


@pytest.mark.asyncio
async def test_glob_first_segment_never_routes(multi_project_config):
    """split_project_prefix's '*' guard: a glob first segment is search input,
    not a mount — it falls through to the multi-project refusal."""
    with pytest.raises(UnqualifiedPathRefusedError, match=re.escape("no project 'second-*'")):
        await resolve_project_path_route("second-*/notes/foo", project=None, project_id=None)


# --- rule 2: a supplied project settles the route ---
# One rule for a name, 'workspace/project' and a UUID: the whole path is inside
# the selected project, so a leading folder is always a folder — even when it
# spells that project or another project's name (#2219).


@pytest.mark.asyncio
async def test_explicit_project_canonicalized_when_no_prefix(multi_project_config):
    """A relative path passes through untouched and the explicit project is
    canonicalized to its config spelling."""
    route = await resolve_project_path_route("notes/foo", project="my-research", project_id=None)

    assert route == ProjectPathRoute(project="My Research", path="notes/foo", stripped=False)


@pytest.mark.asyncio
async def test_explicit_project_keeps_a_matching_prefix_as_a_folder(multi_project_config):
    """project='My Research' with 'my-research/notes/foo' reads a folder named
    my-research inside the project; nothing is stripped."""
    route = await resolve_project_path_route(
        "my-research/notes/foo", project="My Research", project_id=None
    )

    assert route == ProjectPathRoute(
        project="My Research", path="my-research/notes/foo", stripped=False
    )


@pytest.mark.asyncio
async def test_explicit_project_keeps_another_projects_prefix_as_a_folder(multi_project_config):
    """A leading segment naming a different project is that folder, not a conflict."""
    route = await resolve_project_path_route(
        "second-project/notes/foo", project="My Research", project_id=None
    )

    assert route == ProjectPathRoute(
        project="My Research", path="second-project/notes/foo", stripped=False
    )


@pytest.mark.asyncio
async def test_explicit_project_keeps_a_folder_named_after_a_sibling_project(
    config_manager, tmp_path_factory
):
    """'docs' and 'team/docs' are two projects; inside 'docs', 'team/docs/note'
    is the literal nested path and the sibling mount is never consulted."""
    config = config_manager.load_config()
    config.projects["docs"] = ProjectEntry(path=str(tmp_path_factory.mktemp("docs-sibling")))
    config.projects["team/docs"] = ProjectEntry(
        path=str(tmp_path_factory.mktemp("team-docs-sibling"))
    )
    config_manager.save_config(config)

    route = await resolve_project_path_route("team/docs/note", project="docs", project_id=None)

    assert route == ProjectPathRoute(project="docs", path="team/docs/note", stripped=False)

    # The sibling is still reachable by naming it, with its own relative path.
    sibling = await resolve_project_path_route("note", project="team/docs", project_id=None)
    assert sibling == ProjectPathRoute(project="team/docs", path="note", stripped=False)


@pytest.mark.asyncio
async def test_explicit_project_never_consults_the_mount_table(multi_project_config, monkeypatch):
    """A selected project settles routing without any mount listing: no claim,
    no workspace discovery, no agreement, no conflict."""

    async def _boom(*args, **kwargs):
        raise AssertionError("a supplied project must not consult addressable_projects")

    monkeypatch.setattr(project_context, "addressable_projects", _boom)

    route = await resolve_project_path_route(
        "second-project/notes/foo", project="My Research", project_id=None
    )

    assert route == ProjectPathRoute(
        project="My Research", path="second-project/notes/foo", stripped=False
    )


@pytest.mark.asyncio
async def test_explicit_workspace_qualified_project_keeps_its_path(multi_project_config):
    """An explicit '<workspace>/<project>' param is used as given and its path
    stays inside it, even when a local project shadows the bare name."""
    route = await resolve_project_path_route(
        "second-project/notes/foo", project="other/second-project", project_id=None
    )

    assert route == ProjectPathRoute(
        project="other/second-project", path="second-project/notes/foo", stripped=False
    )


# --- workspace-qualified spellings ---
# These tests drive the permalink splitter directly: it is the one place a path
# becomes (project, project-relative path), and it only runs on an
# omitted-project route now.


def test_split_project_permalink_prefix_matches_whole_permalinks_longest_first():
    """The one place a path becomes (project, project-relative path). It takes
    the candidate set precisely because how many segments a project consumes is
    a fact about the known projects, not about the string."""
    permalinks = ["research", "research/2026"]

    assert split_project_permalink_prefix("research/2026/notes", permalinks) == (
        "research/2026",
        "notes",
    )
    assert split_project_permalink_prefix("research/notes", permalinks) == ("research", "notes")
    assert split_project_permalink_prefix("research/2026", permalinks) == ("research/2026", "")
    assert split_project_permalink_prefix("engineering/notes", permalinks) is None
    # Spelling is normalized per segment, so display names match their permalink.
    assert split_project_permalink_prefix("My Research/notes", ["my-research"]) == (
        "my-research",
        "notes",
    )


def test_split_project_permalink_prefix_does_not_swallow_a_same_named_note():
    """A note whose file stem equals its project's name must not be misread as
    the project itself with no remainder (#1458). Extension-stripping is only
    safe when a remainder still follows the claimed segments; a match that
    would leave nothing after it must spell the permalink exactly, extension
    included, or it is a note living at the project's root, not the project."""
    permalinks = ["moby-dick"]

    assert split_project_permalink_prefix("moby-dick.txt", permalinks) is None
    # A real path under the project still strips the extension-free segment.
    assert split_project_permalink_prefix("moby-dick/moby-dick.txt", permalinks) == (
        "moby-dick",
        "moby-dick.txt",
    )
    # The bare project name (no extension to mistakenly drop) still claims the
    # whole path with an empty remainder.
    assert split_project_permalink_prefix("moby-dick", permalinks) == ("moby-dick", "")


@pytest.mark.asyncio
async def test_workspace_resolvers_reject_non_routes_without_discovery():
    """Both entry points refuse shapes that cannot be a workspace route before
    touching discovery — no workspace index is built for a plain memory URL or a
    single-segment identifier, which is what keeps read_note and search off the
    cloud round trip."""
    assert await resolve_workspace_qualified_memory_url("second-project/notes/x") is None
    assert await resolve_workspace_qualified_identifier("single-segment") is None


@pytest.mark.asyncio
async def test_unqualified_path_refusal_lists_projects_sorted(multi_project_config):
    with pytest.raises(UnqualifiedPathRefusedError) as excinfo:
        await resolve_project_path_route("notes/foo", project=None, project_id=None)

    assert str(excinfo.value) == (
        "no project 'notes' — active projects: my-research/, second-project/, test-project/"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["", "/"])
async def test_empty_input_refuses_with_no_project_specified(multi_project_config, path):
    """grep/tail (no path) and a bare root land here in multi-project configs."""
    with pytest.raises(UnqualifiedPathRefusedError) as excinfo:
        await resolve_project_path_route(path, project=None, project_id=None)

    assert str(excinfo.value) == (
        "no project specified — active projects: my-research/, second-project/, test-project/"
    )


# --- the local default preference (rule 5) ---


@pytest.fixture
def second_project_default(multi_project_config):
    """The multi-project config with 'second-project' as the local preference."""
    config = multi_project_config.load_config()
    config.default_project = "second-project"
    multi_project_config.save_config(config)
    return multi_project_config


@pytest.mark.asyncio
async def test_unqualified_path_uses_the_local_default_preference(second_project_default):
    """An omitted project lands in the preference the user wrote locally."""
    route = await resolve_project_path_route("Plans/Next.md", project=None, project_id=None)

    assert route == ProjectPathRoute(project="second-project", path="Plans/Next.md", stripped=False)


@pytest.mark.asyncio
async def test_mount_prefix_outranks_the_local_default_preference(second_project_default):
    """A path that names a project still routes there, not to the preference."""
    route = await resolve_project_path_route("test-project/Next.md", project=None, project_id=None)

    assert route == ProjectPathRoute(project="test-project", path="Next.md", stripped=True)


@pytest.mark.asyncio
async def test_explicit_project_outranks_the_local_default_preference(second_project_default):
    """An explicit selector settles the route; the whole path stays inside it."""
    route = await resolve_project_path_route(
        "test-project/Next.md", project="second-project", project_id=None
    )

    assert route == ProjectPathRoute(
        project="second-project", path="test-project/Next.md", stripped=False
    )


@pytest.mark.asyncio
async def test_stale_local_default_preference_does_not_redirect(multi_project_config):
    """A preference naming a project this config no longer lists is ignored."""
    config = multi_project_config.load_config()
    config.default_project = "Gone"
    multi_project_config.save_config(config)

    with pytest.raises(UnqualifiedPathRefusedError) as excinfo:
        await resolve_project_path_route("notes/foo", project=None, project_id=None)

    assert str(excinfo.value) == (
        "no project 'notes' — active projects: my-research/, second-project/, test-project/"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("preference", [None, "", "   "])
async def test_no_local_default_preference_still_refuses(multi_project_config, preference):
    """Missing or blank preferences never answer an unqualified call."""
    config = multi_project_config.load_config()
    config.default_project = preference
    multi_project_config.save_config(config)

    with pytest.raises(UnqualifiedPathRefusedError):
        await resolve_project_path_route("notes/foo", project=None, project_id=None)


# --- single-project and empty-config passthrough ---


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["notes/foo", "test/root", "", "some-title"])
async def test_single_project_input_passes_through_unchanged(config_manager, path):
    """One configured project, no preference: nothing to disambiguate, so the
    path passes through and 'test' is not falsely stripped as a prefix of
    'test-project' (permalink comparison)."""
    config = config_manager.load_config()
    config.default_project = None
    config_manager.save_config(config)

    route = await resolve_project_path_route(path, project=None, project_id=None)

    assert route == ProjectPathRoute(project=None, path=path, stripped=False)


@pytest.mark.asyncio
async def test_empty_config_passes_through(empty_project_config):
    """An emptied config stays empty: nothing is seeded on load any more, so the
    path has nothing to disambiguate and passes through unchanged."""
    assert list(empty_project_config.config.projects) == []

    route = await resolve_project_path_route("anything/x", project=None, project_id=None)

    assert route == ProjectPathRoute(project=None, path="anything/x", stripped=False)


# --- env constraint as effective explicit project ---


@pytest.mark.asyncio
async def test_env_constraint_keeps_paths_relative(multi_project_config, monkeypatch):
    """The constraint is an explicit project, so one rule applies: its own
    permalink in the path is a folder like any other."""
    monkeypatch.setenv("BASIC_MEMORY_MCP_PROJECT", "second-project")

    route = await resolve_project_path_route(
        "second-project/notes/foo", project=None, project_id=None
    )

    assert route == ProjectPathRoute(
        project="second-project", path="second-project/notes/foo", stripped=False
    )


@pytest.mark.asyncio
async def test_env_constraint_prevents_refusal_for_empty_input(multi_project_config, monkeypatch):
    """The constraint is an explicit project: grep/tail-style empty input routes
    to it instead of refusing."""
    monkeypatch.setenv("BASIC_MEMORY_MCP_PROJECT", "second-project")

    route = await resolve_project_path_route("", project=None, project_id=None)

    assert route == ProjectPathRoute(project="second-project", path="", stripped=False)


# --- cloud/factory sessions (#1421) ---
# The hosted MCP server installs a client factory and keeps project state in the
# tenant database, not in config: BasicMemoryConfig always materializes a
# placeholder 'main' entry, so local config proves nothing about a cloud
# session's projects. These tests stand up that shape and pin the invariant
# that ties the mount view to the resolver — everything `ls "/"` advertises must
# be addressable — plus the refusal that keeps an unqualified reference from
# landing on whichever project a teammate last flagged as default.


@dataclass
class _CloudSession:
    """What a stood-up cloud session exposes to a test.

    ``tenant`` is the live listing the fake client serves, so a test can add or
    remove a project the way create_memory_project/delete_project do and then
    assert what the session sees next. ``projects`` is the set it started with.
    """

    projects: tuple[ProjectItem, ...]
    listings: list[ProjectList]
    tenant: list[ProjectItem]


def _routes_to_project(route: ProjectPathRoute, permalink: str) -> bool:
    """True when a route landed on the project the mount view advertises.

    Cloud routes may come back workspace-qualified ('team/research'), so accept
    either the bare permalink or that permalink behind exactly one workspace
    segment — the same rule the resolver uses to compare two spellings.
    """
    assert route.project is not None
    routed = generate_permalink(route.project)
    return routed == permalink or (
        routed.endswith(f"/{permalink}") and routed.count("/") - permalink.count("/") == 1
    )


@pytest.fixture
def cloud_session(monkeypatch, config_manager):
    """Build a factory-mode session whose workspace holds the named projects.

    Both the mount view and workspace discovery read the same project listing
    the tenant serves, exactly as they do in production: the injected factory
    client answers `get_client()` for the mount view and `get_client(workspace=)`
    for the workspace index. Every listing call is recorded so tests can pin how
    often routing pays for it.
    """

    def build(*names: str, default: Optional[str] = None) -> _CloudSession:
        config = config_manager.load_config()
        # The cloud nulls its config cache so default_project reads as None;
        # projects={} still round-trips back as the placeholder 'main' entry.
        config.projects = {}
        config.default_project = None
        config_manager.save_config(config)

        projects = tuple(
            ProjectItem(
                id=index + 1,
                external_id=f"{generate_permalink(name)}-external-id",
                name=name,
                path=f"/app/data/{generate_permalink(name)}",
                is_default=name == default,
            )
            for index, name in enumerate(names)
        )
        tenant = list(projects)
        workspace = WorkspaceInfo(
            tenant_id="team-tenant",
            workspace_type="organization",
            slug="team",
            name="Team",
            role="editor",
            is_default=True,
        )

        listings: list[ProjectList] = []

        @asynccontextmanager
        async def fake_get_client(*args, **kwargs) -> AsyncIterator[object]:
            yield object()

        async def fake_list_projects(self) -> ProjectList:
            project_list = ProjectList(projects=list(tenant), default_project=default)
            listings.append(project_list)
            return project_list

        async def fake_get_available_workspaces(
            context=None, *, identity=None
        ) -> list[WorkspaceInfo]:
            return [workspace]

        monkeypatch.setattr(async_client, "is_factory_mode", lambda: True)
        monkeypatch.setattr(async_client, "get_client", fake_get_client)
        monkeypatch.setattr(
            "basic_memory.mcp.clients.project.ProjectClient.list_projects",
            fake_list_projects,
        )
        monkeypatch.setattr(
            project_context,
            "get_available_workspaces",
            fake_get_available_workspaces,
        )
        return _CloudSession(projects=projects, listings=listings, tenant=tenant)

    return build


# --- project lifecycle inside one session ---
# The session's project listing is memoized per MCP request, and a hosted
# session's request can outlive a project lifecycle change: an agent calls
# `ls "/"`, then create_memory_project, then addresses the new project. That
# snapshot decides which first segment names a project, so it has to be part of
# what "a project changed" invalidates (#1432 review).


# --- out-of-band project changes ---
# Invalidation covers what this session did; the age bound covers what it did
# not. `session_project_list` is session state — fastmcp keys set_state by
# session id and persists it across tool calls — so without a bound a project a
# teammate or the CLI created stayed invisible until the session ended.


async def _age_out_session_project_list(context: ContextState) -> None:
    """Make the stored snapshot older than the bound, without touching clocks.

    The bound is read off a stored fetch time, so moving that timestamp is the
    honest way to simulate elapsed time: it exercises the real comparison rather
    than a patched clock.
    """
    await context.set_state(
        project_context._SESSION_PROJECT_LIST_FETCHED_AT_STATE_KEY,
        time.time() - project_context._SESSION_PROJECT_LIST_MAX_AGE_SECONDS - 1,
    )


@pytest.mark.asyncio
async def test_out_of_band_project_becomes_addressable_when_the_snapshot_ages_out(
    cloud_session,
):
    """A project this session did not create is reachable without a restart.

    Nothing calls invalidate_project_caches here — that is the point. The
    snapshot simply ages out, and the mount view, the posix resolver and
    identifier detection all pick the project up together, because the bound
    lives in the loader they share.
    """
    session = cloud_session("research", default="research")
    context = ContextState()
    config = ConfigManager().config

    assert {project.name for project in await addressable_projects(context=ctx(context))} == {
        "research"
    }

    session.tenant.append(
        ProjectItem(
            id=len(session.tenant) + 1,
            external_id="new-project-external-id",
            name="new-project",
            path="/app/data/new-project",
            is_default=False,
        )
    )

    # Still inside the bound: the snapshot is authoritative and nothing refetches.
    assert (
        await detect_project_from_identifier_prefix(
            "new-project/notes/x", config, context=ctx(context)
        )
        is None
    )

    await _age_out_session_project_list(context)

    assert {project.name for project in await addressable_projects(context=ctx(context))} == {
        "new-project",
        "research",
    }
    assert await detect_project_from_identifier_prefix(
        "new-project/notes/x", config, context=ctx(context)
    ) == DetectedProjectRoute(project="new-project", project_id="new-project-external-id")
    route = await resolve_project_path_route(
        "new-project/notes/x", project=None, project_id=None, context=ctx(context)
    )
    assert route.project == "new-project"


@pytest.mark.asyncio
async def test_a_non_project_identifier_costs_one_listing_per_interval(cloud_session):
    """The bound the age gate buys: misses cannot drive the refetch rate.

    A miss is the ordinary answer for a path-shaped identifier that is not a
    project reference, so a refresh triggered by misses would spend a listing
    per lookup on the hottest path in the tool surface. Age cannot be influenced
    by what the caller asks for: five identical misses across an expired
    snapshot cost exactly one refetch.
    """
    session = cloud_session("research", default="research")
    context = ContextState()
    config = ConfigManager().config

    # Warm both snapshots, so what is counted below is the session listing only
    # and not the workspace index the rule-3 fall-through builds once.
    assert (
        await detect_project_from_identifier_prefix(
            "specs/search-spec", config, context=ctx(context)
        )
        is None
    )
    session.listings.clear()

    await _age_out_session_project_list(context)
    for _ in range(5):
        assert (
            await detect_project_from_identifier_prefix(
                "specs/search-spec", config, context=ctx(context)
            )
            is None
        )

    assert len(session.listings) == 1


@pytest.mark.asyncio
async def test_project_created_mid_session_is_addressable_without_a_restart(cloud_session):
    """A project created after the mount snapshot is addressable immediately.

    invalidate_project_caches cleared the active project and the workspace
    index, but not the session listing, so `ls "/"` kept advertising the old
    mount table and a plain '<new-project>/path' prefix went undetected —
    falling through to the default project instead.
    """
    session = cloud_session("research", default="research")
    context = ContextState()
    config = ConfigManager().config

    assert {project.name for project in await addressable_projects(context=ctx(context))} == {
        "research"
    }

    # What create_memory_project does: the tenant serves the new project, and
    # the tool invalidates this session's project caches.
    session.tenant.append(
        ProjectItem(
            id=len(session.tenant) + 1,
            external_id="new-project-external-id",
            name="new-project",
            path="/app/data/new-project",
            is_default=False,
        )
    )
    await invalidate_project_caches(ctx(context))

    assert {project.name for project in await addressable_projects(context=ctx(context))} == {
        "new-project",
        "research",
    }

    route = await resolve_project_path_route(
        "new-project/notes/x", project=None, project_id=None, context=ctx(context)
    )
    assert route == ProjectPathRoute(
        project="new-project",
        path="notes/x",
        stripped=True,
        project_id="new-project-external-id",
    )

    detected = await detect_project_from_identifier_prefix(
        "new-project/notes/x", config, context=ctx(context)
    )
    assert detected == DetectedProjectRoute(
        project="new-project", project_id="new-project-external-id"
    )


@pytest.mark.asyncio
async def test_project_deleted_mid_session_stops_resolving(cloud_session):
    """A deleted project stops being a route rather than keeping its dead id.

    The stale snapshot kept answering with the removed project's external_id,
    so a plain prefix routed to a UUID the tenant no longer serves.
    """
    session = cloud_session("research", "doomed", default="research")
    context = ContextState()
    config = ConfigManager().config

    assert await detect_project_from_identifier_prefix(
        "doomed/notes/x", config, context=ctx(context)
    ) == DetectedProjectRoute(project="doomed", project_id="doomed-external-id")

    session.tenant[:] = [item for item in session.tenant if item.name != "doomed"]
    await invalidate_project_caches(ctx(context))

    assert (
        await detect_project_from_identifier_prefix("doomed/notes/x", config, context=ctx(context))
        is None
    )
    assert {project.name for project in await addressable_projects(context=ctx(context))} == {
        "research"
    }


@pytest.mark.asyncio
async def test_workspace_metadata_survives_a_project_lifecycle_change(cloud_session):
    """Only project-shaped caches are cleared.

    ``active_workspace`` and ``available_workspaces`` hold tenant id, slug and
    type — which no project create or delete changes, and which no MCP tool can
    change at all, since none creates or deletes a workspace. Dropping them
    would cost a control-plane round trip per project change for nothing.
    """
    cloud_session("research", default="research")
    context = ContextState()
    workspace = WorkspaceInfo(
        tenant_id="team-tenant",
        workspace_type="organization",
        slug="team",
        name="Team",
        role="editor",
        is_default=True,
    )
    await context.set_state("active_workspace", workspace.model_dump())
    await context.set_state("available_workspaces", [workspace.model_dump()])

    await invalidate_project_caches(ctx(context))

    assert await context.get_state("active_workspace") == workspace.model_dump()
    assert await context.get_state("available_workspaces") == [workspace.model_dump()]
    # ...while every cache that holds projects is gone.
    assert await context.get_state("active_project") is None
    assert await context.get_state("default_project_name") is None
    assert await context.get_state("workspace_project_index") is None
    assert await context.get_state("session_project_list") is None


@pytest.mark.asyncio
async def test_cloud_workspace_refuses_unqualified_path(cloud_session):
    """The reported failure (#1421): with only a placeholder config entry to
    enumerate, an unqualified path used to route to a default project. It now
    refuses, naming every addressable project in copyable prefix form."""
    cloud_session("research", "engineering", "personal-notes")

    with pytest.raises(UnqualifiedPathRefusedError) as excinfo:
        await resolve_project_path_route("notes/foo", project=None, project_id=None)

    assert str(excinfo.value) == (
        "no project 'notes' — active projects: engineering/, personal-notes/, research/"
    )


@pytest.mark.asyncio
async def test_cloud_workspace_refuses_pathless_route(cloud_session):
    """A pathless call has nothing to qualify, so the refusal is the answer:
    a silent search of one project out of several is the bug being removed."""
    cloud_session("research", "engineering")

    with pytest.raises(UnqualifiedPathRefusedError) as excinfo:
        await resolve_project_path_route("", project=None, project_id=None)

    assert str(excinfo.value) == ("no project specified — active projects: engineering/, research/")


@pytest.mark.asyncio
async def test_cloud_session_ignores_a_local_default_preference(
    cloud_session, config_manager, tmp_path_factory
):
    """A hosted session serves other users, so a preference written on this
    machine must never answer its unqualified calls."""
    cloud_session("research", "engineering")

    config = config_manager.load_config()
    config.projects = {
        "Alpha": ProjectEntry(path=str(tmp_path_factory.mktemp("alpha-config"))),
        "Beta": ProjectEntry(path=str(tmp_path_factory.mktemp("beta-config"))),
    }
    config.default_project = "Beta"
    config_manager.save_config(config)

    with pytest.raises(UnqualifiedPathRefusedError) as excinfo:
        await resolve_project_path_route("notes/foo", project=None, project_id=None)

    assert str(excinfo.value) == ("no project 'notes' — active projects: engineering/, research/")


@pytest.mark.asyncio
async def test_cloud_qualified_path_routes_to_that_project(cloud_session):
    """A qualified '<project>/notes/x' routes to that exact project by the mount
    name the root advertises, with the remainder as the project-relative path.

    The mount table is already scoped to this session's own route, so it is the
    authority on that first segment; `ls "research"` has always routed by the
    bare name, and the path form now agrees with it instead of qualifying the
    tenant only when a slash happened to be present.
    """
    cloud_session("research", "engineering", "personal-notes")

    route = await resolve_project_path_route("research/notes/x", project=None, project_id=None)

    assert route == ProjectPathRoute(
        project="research",
        path="notes/x",
        stripped=True,
        project_id="research-external-id",
    )
    assert _routes_to_project(route, "research")


@pytest.mark.asyncio
async def test_cloud_workspace_qualified_path_without_mount_collision_still_routes(cloud_session):
    """No project is named 'team', so the workspace slug is free to claim the
    first segment: '<workspace>/<project>/<path>' resolves through workspace
    discovery, qualified name and all. Mount precedence takes nothing away from
    the spellings that address other workspaces."""
    cloud_session("research", "engineering")

    route = await resolve_project_path_route("team/research/notes/x", project=None, project_id=None)

    # The route carries the resolved entry's id, so nothing re-resolves the
    # qualified name against a workspace that did not answer it.
    assert route == ProjectPathRoute(
        project="team/research",
        path="notes/x",
        stripped=True,
        project_id="research-external-id",
    )


@pytest.mark.asyncio
async def test_local_cloud_session_lists_a_workspace_project_root(
    multi_project_config, monkeypatch
):
    """The pathless root gets the same discovery permission as the path form.

    In a locally routed session holding cloud credentials, 'acme/docs/note'
    resolved through workspace discovery while 'acme/docs' — that same project's
    root, and the thing `ls` needs to enter it — refused. The stricter
    three-segment gate belongs to identifier detection (read_note, search),
    which has no mount table to decline first and no refusal rule behind it.
    """
    workspace = WorkspaceInfo(
        tenant_id="acme-tenant",
        workspace_type="organization",
        slug="acme",
        name="Acme",
        role="editor",
        is_default=True,
    )

    async def fake_workspaces(context=None, *, identity=None) -> list[WorkspaceInfo]:
        return [workspace]

    async def fake_entries(ws, context=None, *, identity=None):
        return (
            WorkspaceProjectEntry(
                workspace=ws,
                project=ProjectItem(
                    id=1,
                    external_id="99999999-9999-9999-9999-999999999999",
                    name="docs",
                    path="/app/data/docs",
                ),
            ),
        )

    async def fake_cache_identity(config):
        return {"host": "https://cloud.test", "credential": "stubbed"}

    monkeypatch.setattr(project_context, "get_available_workspaces", fake_workspaces)
    monkeypatch.setattr(project_context, "_fetch_workspace_project_entries", fake_entries)
    monkeypatch.setattr(project_context, "cache_identity", fake_cache_identity)
    monkeypatch.setattr(project_context, "has_cloud_credentials", lambda config: True)

    root = await resolve_project_path_route("acme/docs", project=None, project_id=None)
    nested = await resolve_project_path_route("acme/docs/note", project=None, project_id=None)

    assert root == ProjectPathRoute(
        project="acme/docs",
        path="",
        stripped=True,
        project_id="99999999-9999-9999-9999-999999999999",
    )
    assert nested.project == "acme/docs"
    assert nested.path == "note"


@pytest.mark.asyncio
async def test_cloud_workspace_qualified_project_root_routes(cloud_session):
    """'<workspace>/<project>' with no path names that project's root, exactly as
    a bare mount name does. Only the three-segment form used to resolve, so a
    cross-workspace project could be listed into ('acme/docs/notes') but its own
    root ('acme/docs') had no spelling at all — it fell through to the
    multi-project refusal."""
    cloud_session("research", "engineering")

    route = await resolve_project_path_route("team/research", project=None, project_id=None)

    assert route == ProjectPathRoute(
        project="team/research", path="", stripped=True, project_id="research-external-id"
    )


@pytest.mark.asyncio
async def test_cross_workspace_extension_bearing_project_name_routes_root(cloud_session):
    """Workspace discovery preserves exact display names whose extension is
    absent from the stored permalink."""
    cloud_session("research", "engineering", "docs.txt")

    route = await resolve_project_path_route("team/docs.txt", project=None, project_id=None)

    assert route == ProjectPathRoute(
        project="team/docs", path="", stripped=True, project_id="docs-external-id"
    )


@pytest.mark.asyncio
async def test_cross_workspace_extension_project_root_accepts_normalized_spelling(cloud_session):
    """Workspace display-name matching retains the usual case and spacing normalization."""
    cloud_session("research", "engineering", "My Docs.txt")

    route = await resolve_project_path_route("team/my-docs.txt", project=None, project_id=None)

    assert route == ProjectPathRoute(
        project="team/my-docs", path="", stripped=True, project_id="my-docs-external-id"
    )


@pytest.mark.asyncio
async def test_explicit_cross_workspace_extension_project_name_routes_root(cloud_session):
    """An explicit qualified display name makes its extension-bearing root unambiguous."""
    cloud_session("research", "engineering", "docs.txt")

    route = await resolve_project_path_route("", project="team/docs.txt", project_id=None)

    assert route == ProjectPathRoute(project="team/docs.txt", path="", stripped=False)


@pytest.mark.asyncio
async def test_cloud_workspace_route_matches_multi_segment_project_permalink(cloud_session):
    """A workspace route splits project from path by matching that workspace's
    project permalinks, not by taking one segment. The mount table learned this
    first; the workspace parser rediscovered the same wrong assumption, so both
    now go through split_project_permalink_prefix and neither can drift."""
    cloud_session("Research/2026", "research")

    nested = await resolve_project_path_route(
        "team/research/2026/notes", project=None, project_id=None
    )
    assert nested == ProjectPathRoute(
        project="team/research/2026",
        path="notes",
        stripped=True,
        project_id="research/2026-external-id",
    )

    root = await resolve_project_path_route("team/research/2026", project=None, project_id=None)
    assert root == ProjectPathRoute(
        project="team/research/2026",
        path="",
        stripped=True,
        project_id="research/2026-external-id",
    )

    # The shorter sibling still claims its own paths — longest match, not first.
    sibling = await resolve_project_path_route("team/research/notes", project=None, project_id=None)
    assert sibling == ProjectPathRoute(
        project="team/research",
        path="notes",
        stripped=True,
        project_id="research-external-id",
    )


@pytest.mark.asyncio
async def test_cloud_workspace_project_root_falls_through_without_workspaces(
    cloud_session, monkeypatch
):
    """Workspace discovery stays best-effort for prefix detection: with no
    reachable workspace, '<workspace>/<project>' is simply not a route and lands
    on the ordinary refusal. Input that shaped like a workspace route may never
    have meant one, so a discovery failure must not become the caller's error."""
    cloud_session("research", "engineering")

    async def no_workspaces(context=None, *, identity=None) -> list[WorkspaceInfo]:
        return []

    monkeypatch.setattr(project_context, "get_available_workspaces", no_workspaces)

    with pytest.raises(UnqualifiedPathRefusedError) as excinfo:
        await resolve_project_path_route("acme/docs", project=None, project_id=None)

    assert str(excinfo.value) == "no project 'acme' — active projects: engineering/, research/"


@pytest.mark.asyncio
async def test_cloud_slash_bearing_project_resolves_by_its_own_name(cloud_session):
    """Resolving a project identifier tries the whole name before reading its
    first segment as a workspace.

    'Research/2026' and 'acme/docs' are the same shape, so a slash-bearing
    project name used to be unroutable — the lookup took 'Research' for a
    workspace and failed with "Workspace 'Research' was not found". The v2
    project router already resolved exact-first for this reason; the index now
    matches it.
    """
    cloud_session("Research/2026", "engineering")

    entry = await resolve_workspace_project_identifier("Research/2026")

    assert entry.project.name == "Research/2026"
    assert entry.qualified_name == "team/research/2026"

    # The workspace-qualified spelling still resolves through the split.
    qualified = await resolve_workspace_project_identifier("team/Research/2026")
    assert qualified.project.name == "Research/2026"


@pytest.mark.asyncio
async def test_cloud_mount_wins_over_colliding_workspace_slug(cloud_session):
    """The collision: 'team' is both an advertised mount and this workspace's
    slug, and that workspace also holds a project 'docs'. The mount wins the
    first segment, so 'team/docs/x' is project 'team', path 'docs/x' — never
    project 'docs' in workspace 'team'. Attempting workspace-qualified parsing
    first served another project's data under an advertised name."""
    cloud_session("team", "docs")

    route = await resolve_project_path_route("team/docs/x", project=None, project_id=None)

    assert route == ProjectPathRoute(
        project="team", path="docs/x", stripped=True, project_id="team-external-id"
    )


@pytest.mark.asyncio
async def test_cloud_slug_collision_shadowed_project_stays_addressable(cloud_session):
    """The documented cost of mount-wins, pinned: while a mount named 'team'
    exists, project 'docs' in workspace 'team' loses its qualified *path*
    spelling. It stays addressable through the project param — project-relative,
    or with an agreeing prefix — and the shadowed spelling conflicts loudly
    rather than resolving either way."""
    cloud_session("team", "docs")

    relative = await resolve_project_path_route("x", project="team/docs", project_id=None)
    assert relative == ProjectPathRoute(project="team/docs", path="x", stripped=False)

    # The shadowed spelling is an ordinary folder inside the named project.
    literal = await resolve_project_path_route("team/docs/x", project="team/docs", project_id=None)
    assert literal == ProjectPathRoute(project="team/docs", path="team/docs/x", stripped=False)


@pytest.mark.asyncio
async def test_cloud_every_advertised_mount_is_addressable_under_slug_collision(cloud_session):
    """The round-trip invariant survives the collision, which is the point of
    mount precedence: a mount named after the workspace slug still routes to
    itself, and so does every other mount beside it."""
    cloud_session("team", "docs")

    mounts = await addressable_projects(context=None)

    assert [project.name for project in mounts] == ["docs", "team"]
    for project in mounts:
        permalink = project.permalink

        external_id = f"{permalink}-external-id"

        root_route = await resolve_project_path_route(permalink, project=None, project_id=None)
        assert root_route == ProjectPathRoute(
            project=project.name, path="", stripped=True, project_id=external_id
        )

        path_route = await resolve_project_path_route(
            f"{permalink}/notes/x", project=None, project_id=None
        )
        assert path_route == ProjectPathRoute(
            project=project.name, path="notes/x", stripped=True, project_id=external_id
        )


@pytest.mark.asyncio
async def test_cloud_every_advertised_mount_is_addressable(cloud_session):
    """Round trip over the mount set: every addressable project routes — as a bare mount name
    and as a path under it. A mount that listed but did not route is exactly
    the mismatch #1421 reported."""
    cloud_session("research", "engineering", "personal-notes")

    mounts = await addressable_projects(context=None)

    assert [project.name for project in mounts] == [
        "engineering",
        "personal-notes",
        "research",
    ]
    for project in mounts:
        permalink = project.permalink

        root_route = await resolve_project_path_route(permalink, project=None, project_id=None)
        assert root_route.stripped is True
        assert root_route.path == ""
        assert _routes_to_project(root_route, permalink)

        path_route = await resolve_project_path_route(
            f"{permalink}/notes/x", project=None, project_id=None
        )
        assert path_route.stripped is True
        assert path_route.path == "notes/x"
        assert _routes_to_project(path_route, permalink)


@pytest.mark.asyncio
async def test_cloud_single_project_workspace_resolves_unqualified(cloud_session):
    """One project in the workspace means no ambiguity to protect against, so
    unqualified references keep resolving unchanged."""
    cloud_session("research")

    route = await resolve_project_path_route("notes/foo", project=None, project_id=None)

    assert route == ProjectPathRoute(project=None, path="notes/foo", stripped=False)


@pytest.mark.asyncio
async def test_cloud_refusal_does_not_consult_the_default_flag(cloud_session):
    """is_default is one shared mutable flag in a team workspace, so it must not
    decide where an unqualified call lands: a workspace whose default points at
    'alpha' still refuses while 'beta' and 'gamma' exist."""
    session = cloud_session("alpha", "beta", "gamma", default="alpha")

    assert [project.name for project in session.projects if project.is_default] == ["alpha"]

    with pytest.raises(UnqualifiedPathRefusedError) as excinfo:
        await resolve_project_path_route("", project=None, project_id=None)

    # The flagged project is listed as one choice among equals, never selected.
    assert str(excinfo.value) == "no project specified — active projects: alpha/, beta/, gamma/"

    # And it hijacks nothing that named a project: qualified input still routes
    # where the caller said, not to whatever carries the flag.
    route = await resolve_project_path_route("beta/notes/x", project=None, project_id=None)

    assert _routes_to_project(route, "beta")


@pytest.mark.asyncio
async def test_cloud_project_listing_is_fetched_once_per_request(cloud_session):
    """The cost of knowing the workspace's projects: one listing per MCP
    request, memoized in context state, no matter how many resolutions the
    request makes. Without a context (CLI calls) each resolution pays."""
    session = cloud_session("research", "engineering")
    context = ContextState()

    first = await resolve_project_path_route(
        "research", project=None, project_id=None, context=ctx(context)
    )
    assert first.stripped is True
    assert len(session.listings) == 1

    session.listings.clear()
    second = await resolve_project_path_route(
        "engineering", project=None, project_id=None, context=ctx(context)
    )

    assert second.stripped is True
    assert session.listings == []


# --- mounts stay bound to the workspace that advertised them (#1421) ---
# A hosted session's own route is one tenant, but workspace discovery reaches
# every workspace the account can see, and project names are unique only inside
# one of them. These tests stand up that shape: two accessible workspaces, the
# session bound to the non-default one, and the same project permalink in both.

_SESSION_DOCS_ID = "11111111-1111-1111-1111-111111111111"
_DEFAULT_DOCS_ID = "22222222-2222-2222-2222-222222222222"
_SESSION_RESEARCH_ID = "33333333-3333-3333-3333-333333333333"
_SESSION_ENGINEERING_ID = "44444444-4444-4444-4444-444444444444"
_DEFAULT_NOTES_ID = "55555555-5555-5555-5555-555555555555"
_DEFAULT_RESEARCH_ID = "66666666-6666-6666-6666-666666666666"
_DEFAULT_RESEARCH_2026_ID = "77777777-7777-7777-7777-777777777777"
_SESSION_ACME_ID = "88888888-8888-8888-8888-888888888888"

# Every (workspace, project) pair gets its own id: the same project name living
# in two workspaces is the whole point of this section, and the id is what pins
# a mount to the workspace that advertised it. UUID-shaped because the index
# looks an external_id up as a UUID before falling back to a name search.
_WORKSPACE_PROJECT_IDS = {
    ("session-tenant", "docs"): _SESSION_DOCS_ID,
    ("session-tenant", "research"): _SESSION_RESEARCH_ID,
    ("session-tenant", "engineering"): _SESSION_ENGINEERING_ID,
    ("session-tenant", "acme"): _SESSION_ACME_ID,
    ("default-tenant", "docs"): _DEFAULT_DOCS_ID,
    ("default-tenant", "notes"): _DEFAULT_NOTES_ID,
    ("default-tenant", "Research"): _DEFAULT_RESEARCH_ID,
    ("default-tenant", "Research/2026"): _DEFAULT_RESEARCH_2026_ID,
}


@dataclass
class _FakeHttpClient:
    """Stands in for the routed client, carrying only the workspace selector."""

    workspace: Optional[str]


def _tenant_listing(tenant_id: str, names: tuple[str, ...]) -> ProjectList:
    """Build one tenant's project listing, the first name carrying is_default."""
    return ProjectList(
        projects=[
            ProjectItem(
                id=index + 1,
                external_id=_WORKSPACE_PROJECT_IDS[(tenant_id, name)],
                name=name,
                path=f"/app/data/{generate_permalink(name)}",
                is_default=index == 0,
            )
            for index, name in enumerate(names)
        ],
        default_project=names[0],
    )


@pytest.fixture
def cross_workspace_session(monkeypatch, config_manager):
    """Build a factory session on a non-default workspace beside the default one.

    ``get_client()`` with no selector is the session's own tenant — what the
    hosted server hands a call that names no workspace, and therefore what the
    mount view lists. ``get_client(workspace=...)`` is how the workspace index
    reaches each accessible tenant, so the two answer with different projects.
    """

    def build(
        *,
        failed_tenant: Optional[str] = None,
        session_projects: tuple[str, ...] = ("docs",),
        default_projects: tuple[str, ...] = ("docs",),
    ) -> tuple[WorkspaceInfo, WorkspaceInfo]:
        config = config_manager.load_config()
        config.projects = {}
        config.default_project = None
        config_manager.save_config(config)

        session_workspace = WorkspaceInfo(
            tenant_id="session-tenant",
            workspace_type="organization",
            slug="beta",
            name="Beta",
            role="editor",
            is_default=False,
        )
        default_workspace = WorkspaceInfo(
            tenant_id="default-tenant",
            workspace_type="personal",
            slug="acme",
            name="Acme",
            role="owner",
            is_default=True,
        )
        listings = {
            "session-tenant": _tenant_listing("session-tenant", session_projects),
            "default-tenant": _tenant_listing("default-tenant", default_projects),
        }

        @asynccontextmanager
        async def fake_get_client(*args, **kwargs) -> AsyncIterator[object]:
            yield _FakeHttpClient(workspace=kwargs.get("workspace"))

        async def fake_list_projects(self) -> ProjectList:
            tenant = self.http_client.workspace or session_workspace.tenant_id
            if tenant == failed_tenant:
                raise RuntimeError(f"tenant {tenant} is unavailable")
            return listings[tenant]

        async def fake_get_available_workspaces(
            context=None, *, identity=None
        ) -> list[WorkspaceInfo]:
            return [session_workspace, default_workspace]

        monkeypatch.setattr(async_client, "is_factory_mode", lambda: True)
        monkeypatch.setattr(async_client, "get_client", fake_get_client)
        monkeypatch.setattr(
            "basic_memory.mcp.clients.project.ProjectClient.list_projects",
            fake_list_projects,
        )
        monkeypatch.setattr(
            project_context,
            "get_available_workspaces",
            fake_get_available_workspaces,
        )
        return session_workspace, default_workspace

    return build


@pytest.mark.asyncio
async def test_cloud_mount_routes_by_the_id_that_names_its_workspace(cross_workspace_session):
    """The mount view lists this session's own tenant, so a mount it advertises
    has to route there. Carrying only the bare name let the cross-workspace
    index re-resolve 'docs' by the is_default flag: on a first call — before any
    workspace is cached — `cat("docs/x")` read the default workspace's 'docs'
    under a name the session workspace advertised."""
    session_workspace, default_workspace = cross_workspace_session()

    route = await resolve_project_path_route("docs/x", project=None, project_id=None)

    assert route == ProjectPathRoute(
        project="docs", path="x", stripped=True, project_id=_SESSION_DOCS_ID
    )

    # The id is what the shared index consumes, and it is the half that decides:
    # by id the route lands in the session's workspace, while the bare name
    # still falls through to whichever workspace carries the default flag.
    by_id = await resolve_workspace_project_identifier(route.project_id or "")
    by_name = await resolve_workspace_project_identifier("docs")

    assert by_id.workspace.tenant_id == session_workspace.tenant_id
    assert by_name.workspace.tenant_id == default_workspace.tenant_id


@pytest.mark.asyncio
async def test_emitted_cross_workspace_path_replays_with_one_mount(cross_workspace_session):
    """A path this layer emits must route back through the same session.

    `ls("docs", project="acme/docs")` strips the agreeing prefix and requalifies
    its children as 'acme/docs/...'. Replaying one without the project argument
    used to hit the mount-count gate, skip workspace parsing, and read the sole
    mount's same-named path in the *other* tenant — a navigation path returned
    for one workspace silently reading another.
    """
    cross_workspace_session(session_projects=("docs",), default_projects=("docs",))

    original = await resolve_project_path_route("docs", project="acme/docs", project_id=None)
    assert original.project == "acme/docs"

    replay = await resolve_project_path_route("acme/docs/notes", project=None, project_id=None)

    assert replay == ProjectPathRoute(
        project="acme/docs", path="notes", stripped=True, project_id=_DEFAULT_DOCS_ID
    )


@pytest.mark.asyncio
async def test_workspace_shaped_path_routes_even_with_one_mount(cross_workspace_session):
    """Route versus path, decided by the precedence order rather than a parse.

    An unqualified path whose leading segments name a real accessible workspace
    and a real project inside it is read as a route, whatever the session
    mounts. This briefly depended on the mount count, to keep a coincidentally
    workspace-shaped relative path at home in a one-mount session — but that
    made the qualified paths this layer itself emits unroutable there, and both
    readings are a silent wrong-project read. The tie breaks on whose string it
    is: the emitted canonical form is ours and must route back; a user-typed
    collision has the explicit fix asserted in the test below.
    """
    cross_workspace_session(session_projects=("research",), default_projects=("docs",))

    route = await resolve_project_path_route("acme/docs/foo", project=None, project_id=None)

    assert route == ProjectPathRoute(
        project="acme/docs", path="foo", stripped=True, project_id=_DEFAULT_DOCS_ID
    )

    # A path that only looks workspace-shaped matches no workspace and stays put.
    coincidence = await resolve_project_path_route("notes/2026/foo", project=None, project_id=None)
    assert coincidence == ProjectPathRoute(project=None, path="notes/2026/foo", stripped=False)


@pytest.mark.asyncio
async def test_named_project_keeps_its_qualified_prefix_in_the_path(cross_workspace_session):
    """A supplied project settles the route, so the qualified spelling it was
    given stays part of the path — the folder 'acme/docs' inside it.

    Nothing reroutes, agrees or strips: reading 'acme/docs/foo' as 'foo' would
    silently change which note a write lands on.
    """
    cross_workspace_session(session_projects=("research",), default_projects=("docs",))

    route = await resolve_project_path_route("acme/docs/foo", project="acme/docs", project_id=None)

    assert route == ProjectPathRoute(project="acme/docs", path="acme/docs/foo", stripped=False)

    # A prefix that is NOT the named project stays part of the path too.
    unrelated = await resolve_project_path_route(
        "acme/docs/foo", project="research", project_id=None
    )
    assert unrelated.path == "acme/docs/foo"


@pytest.mark.asyncio
async def test_named_project_keeps_the_rest_of_the_path_inside_it(cross_workspace_session):
    """An explicit project settles route-versus-path: the caller said which
    project they mean, so the remaining path is inside it and nothing reroutes.

    This spelling previously raised a prefix conflict, which left the reported
    bug with no workaround at all — the path could neither stay home on its own
    nor be pinned there.
    """
    cross_workspace_session(session_projects=("research",), default_projects=("docs",))

    route = await resolve_project_path_route("acme/docs/foo", project="research", project_id=None)

    assert route == ProjectPathRoute(project="research", path="acme/docs/foo", stripped=False)


@pytest.mark.asyncio
async def test_workspace_route_still_wins_when_the_path_could_not_resolve(
    cross_workspace_session,
):
    """The other half of the order: with several projects mounted, an
    unqualified path refuses anyway, so reading the leading segments as a route
    is the only way the input can mean anything. Cross-workspace addressing must
    not be lost to the fix above."""
    cross_workspace_session(
        session_projects=("research", "engineering"), default_projects=("docs",)
    )

    route = await resolve_project_path_route("acme/docs/foo", project=None, project_id=None)

    assert route == ProjectPathRoute(
        project="acme/docs", path="foo", stripped=True, project_id=_DEFAULT_DOCS_ID
    )

    # And an unaddressable name still refuses rather than defaulting.
    with pytest.raises(UnqualifiedPathRefusedError):
        await resolve_project_path_route("nope/nothing/x", project=None, project_id=None)


@pytest.mark.asyncio
async def test_cloud_explicit_qualified_project_takes_no_mount_id(cross_workspace_session):
    """An explicit '<workspace>/<project>' names a workspace of its own, so it
    must not inherit a mount's id and be routed back to this session's tenant;
    its path is inside it, untouched."""
    cross_workspace_session()

    route = await resolve_project_path_route("docs/x", project="acme/docs", project_id=None)

    assert route == ProjectPathRoute(
        project="acme/docs", path="docs/x", stripped=False, project_id=None
    )


@pytest.mark.asyncio
async def test_cloud_workspace_project_root_surfaces_a_failed_workspace(cross_workspace_session):
    """A '<workspace>/<project>' root whose workspace could not be listed is a
    real failure, not an unrecognized path: it must say so rather than fall
    through to a refusal that claims the project does not exist.

    Two mounted projects, because workspace routes are only parsed when an
    unqualified path could not resolve anyway — see the precedence order.
    """
    cross_workspace_session(
        failed_tenant="default-tenant",
        session_projects=("research", "engineering"),
    )

    with pytest.raises(ValueError, match="could not be loaded"):
        await resolve_project_path_route("acme/docs", project=None, project_id=None)


# --- an unqualified first segment never leaves this session's workspace (#1421) ---
# The companion to mount-id binding above. That one covers a name present in
# both workspaces; these cover a name present only in the *other* one, where
# there is no mount to claim the segment and the workspace fallback used to
# resolve the bare name across every accessible workspace.


@pytest.mark.asyncio
async def test_cloud_unqualified_first_segment_never_reaches_another_workspace(
    cross_workspace_session,
):
    """The leak: this session's workspace has no 'notes', another accessible
    workspace does, and `cat("notes/foo")` is an ordinary project-relative path.
    Resolving the bare first segment against every accessible workspace found
    the other tenant's 'notes' and read it. It must refuse instead (#1421).

    The refusal still teaches the way there (#1778): it names the workspace that
    holds 'notes' and the two spellings that reach it on purpose. It never offers
    the bare 'notes/' prefix, which is the spelling that just refused."""
    cross_workspace_session(
        session_projects=("research", "engineering"),
        default_projects=("notes",),
    )

    with pytest.raises(UnqualifiedPathRefusedError) as excinfo:
        await resolve_project_path_route("notes/foo", project=None, project_id=None)

    assert str(excinfo.value) == (
        "no project 'notes' — active projects: engineering/, research/. "
        "project 'notes' is in workspace 'acme' — use 'acme/notes/foo' or "
        f"project_id='{_DEFAULT_NOTES_ID}'"
    )


@pytest.mark.asyncio
async def test_cloud_hinted_spellings_reach_the_other_workspace_project(cross_workspace_session):
    """Both spellings the refusal teaches have to route to the project it named,
    or the hint would trade one dead end for another (#1778)."""
    cross_workspace_session(
        session_projects=("research", "engineering"),
        default_projects=("notes",),
    )

    qualified = await resolve_project_path_route("acme/notes/foo", project=None, project_id=None)
    by_id = await resolve_project_path_route("foo", project=None, project_id=_DEFAULT_NOTES_ID)

    assert qualified.project_id == _DEFAULT_NOTES_ID
    assert qualified.path == "foo"
    assert by_id.project_id == _DEFAULT_NOTES_ID


@pytest.mark.asyncio
async def test_cloud_refusal_names_the_longest_matching_project(cross_workspace_session):
    """Routing takes the longest project permalink, so the hint must too: with
    'Research' beside 'Research/2026', 'research/2026/foo' names 'Research/2026'.
    Pointing at 'Research' would teach a route into the wrong project (#1780 review)."""
    cross_workspace_session(
        session_projects=("docs", "engineering"),
        default_projects=("Research", "Research/2026"),
    )

    with pytest.raises(UnqualifiedPathRefusedError) as excinfo:
        await resolve_project_path_route("research/2026/foo", project=None, project_id=None)

    assert str(excinfo.value).endswith(
        "project 'Research/2026' is in workspace 'acme' — use 'acme/research/2026/foo' or "
        f"project_id='{_DEFAULT_RESEARCH_2026_ID}'"
    )


@pytest.mark.asyncio
async def test_cloud_refusal_omits_a_qualified_spelling_a_mount_would_claim(
    cross_workspace_session,
):
    """A mount named like the other workspace's slug claims the qualified spelling
    first: 'acme/notes/foo' reads 'notes/foo' inside mount 'acme'. The hint then
    offers only the project_id, which no mount can shadow (#1780 review)."""
    cross_workspace_session(
        session_projects=("acme", "engineering"),
        default_projects=("notes",),
    )

    with pytest.raises(UnqualifiedPathRefusedError) as excinfo:
        await resolve_project_path_route("notes/foo", project=None, project_id=None)

    assert str(excinfo.value).endswith(
        f"project 'notes' is in workspace 'acme' — use project_id='{_DEFAULT_NOTES_ID}' "
        "with path 'foo'"
    )
    by_id = await resolve_project_path_route("foo", project=None, project_id=_DEFAULT_NOTES_ID)
    assert by_id.project_id == _DEFAULT_NOTES_ID


@pytest.mark.asyncio
async def test_cloud_refusal_survives_failed_workspace_discovery(
    cross_workspace_session, monkeypatch
):
    """The hint only enriches the refusal; a control-plane failure must still
    refuse with this session's mounts, not surface an unrelated error (#1780 review).
    A single segment never reaches the workspace-qualified rule, so the hint is
    its only discovery call."""
    cross_workspace_session(
        session_projects=("research", "engineering"),
        default_projects=("notes",),
    )

    async def failing_workspaces(context=None, *, identity=None):
        raise ToolError("control plane unavailable")

    monkeypatch.setattr(project_context, "get_available_workspaces", failing_workspaces)

    with pytest.raises(UnqualifiedPathRefusedError) as excinfo:
        await resolve_project_path_route("notes", project=None, project_id=None)

    assert str(excinfo.value) == "no project 'notes' — active projects: engineering/, research/"


@pytest.mark.asyncio
async def test_cloud_refusal_points_to_other_workspaces_when_no_project_matches(
    cross_workspace_session,
):
    """A first segment that names no project anywhere still learns that other
    workspaces exist and how to address them, since the mounts listed are only
    this workspace's (#1778)."""
    cross_workspace_session(
        session_projects=("research", "engineering"),
        default_projects=("notes",),
    )

    with pytest.raises(UnqualifiedPathRefusedError) as excinfo:
        await resolve_project_path_route("My Workspace/notes/foo", project=None, project_id=None)

    assert str(excinfo.value) == (
        "no project 'My Workspace' — active projects: engineering/, research/. "
        + OTHER_WORKSPACES_HINT
    )


@pytest.mark.asyncio
async def test_cloud_single_workspace_refusal_adds_no_hint(cloud_session):
    """With one workspace there is nowhere else to point, so the refusal reads as
    it always has."""
    cloud_session("research", "engineering")

    with pytest.raises(UnqualifiedPathRefusedError) as excinfo:
        await resolve_project_path_route("notes/foo", project=None, project_id=None)

    assert str(excinfo.value) == "no project 'notes' — active projects: engineering/, research/"


@pytest.mark.asyncio
async def test_cloud_unqualified_first_segment_stays_local_in_a_single_project_workspace(
    cross_workspace_session,
):
    """Same shape, one project in this workspace: rule 5 has no ambiguity to
    refuse, so the path stays unstripped for the ordinary default resolution.
    The point is where it does *not* go — a lone mount must not make the
    cross-workspace name lookup the tiebreaker."""
    cross_workspace_session(session_projects=("research",), default_projects=("notes",))

    route = await resolve_project_path_route("notes/foo", project=None, project_id=None)

    assert route == ProjectPathRoute(project=None, path="notes/foo", stripped=False)


@pytest.mark.asyncio
async def test_cloud_empty_route_segment_is_not_a_workspace_route(cross_workspace_session):
    """An empty segment names nothing, so 'acme//notes' is not the qualified
    spelling of anything even though 'acme' is a real workspace slug. It refuses
    rather than being repaired into a route the caller did not write."""
    cross_workspace_session(
        session_projects=("research", "engineering"),
        default_projects=("notes",),
    )

    with pytest.raises(UnqualifiedPathRefusedError) as excinfo:
        await resolve_project_path_route("acme//notes", project=None, project_id=None)

    assert str(excinfo.value) == (
        "no project 'acme' — active projects: engineering/, research/. " + OTHER_WORKSPACES_HINT
    )


@pytest.mark.asyncio
async def test_cloud_other_workspace_stays_reachable_when_qualified(cross_workspace_session):
    """Refuse-don't-default takes no address away: naming the workspace is how a
    caller reaches it deliberately, as a path and through the project param, and
    both spellings still land on the other tenant's project."""
    cross_workspace_session(
        session_projects=("research", "engineering"),
        default_projects=("notes",),
    )

    qualified_path = await resolve_project_path_route(
        "acme/notes/foo", project=None, project_id=None
    )
    assert qualified_path == ProjectPathRoute(
        project="acme/notes", path="foo", stripped=True, project_id=_DEFAULT_NOTES_ID
    )

    root = await resolve_project_path_route("acme/notes", project=None, project_id=None)
    assert root == ProjectPathRoute(
        project="acme/notes", path="", stripped=True, project_id=_DEFAULT_NOTES_ID
    )

    explicit = await resolve_project_path_route("foo", project="acme/notes", project_id=None)
    assert explicit == ProjectPathRoute(project="acme/notes", path="foo", stripped=False)


# --- a qualified name must reach the workspace it names (#1421) ---


def _index_with(*entries: tuple[WorkspaceInfo, str, str]) -> WorkspaceProjectIndex:
    """Build a workspace index from (workspace, project name, external_id) rows."""
    by_tenant: dict[str, WorkspaceInfo] = {}
    for workspace, _, _ in entries:
        by_tenant.setdefault(workspace.tenant_id, workspace)
    workspaces = tuple(by_tenant.values())
    return build_workspace_project_index(
        workspaces,
        tuple(
            WorkspaceProjectEntry(
                workspace=workspace,
                project=ProjectItem(
                    id=index + 1,
                    external_id=external_id,
                    name=name,
                    path=f"/app/data/{generate_permalink(name)}",
                ),
            )
            for index, (workspace, name, external_id) in enumerate(entries)
        ),
    )


@pytest.mark.asyncio
async def test_slug_precedence_survives_the_whole_permalink_probe():
    """One workspace's display name must not shadow another's slug.

    match_workspace_identifier gives slugs global precedence. The probe that
    decides whether the qualified reading resolves had its own inline matcher
    that took the first field to hit in iteration order, so a display-name
    workspace won, the qualified reading looked like a miss, and the request
    fell through to an unrelated whole-permalink project in a third workspace —
    a cross-workspace read from a route that named a real slug.
    """
    named_foo = WorkspaceInfo(
        tenant_id="t1",
        workspace_type="organization",
        slug="wsone",
        name="foo",
        role="editor",
        is_default=False,
    )
    slug_foo = WorkspaceInfo(
        tenant_id="t2",
        workspace_type="organization",
        slug="foo",
        name="Second",
        role="editor",
        is_default=False,
    )
    third = WorkspaceInfo(
        tenant_id="t3",
        workspace_type="organization",
        slug="third",
        name="Third",
        role="editor",
        is_default=False,
    )
    index = build_workspace_project_index(
        (named_foo, slug_foo, third),
        (
            WorkspaceProjectEntry(
                workspace=slug_foo,
                project=ProjectItem(
                    id=1,
                    external_id="11111111-1111-1111-1111-111111111111",
                    name="docs",
                    path="/app/docs",
                ),
            ),
            WorkspaceProjectEntry(
                workspace=third,
                project=ProjectItem(
                    id=2,
                    external_id="22222222-2222-2222-2222-222222222222",
                    name="foo/docs",
                    path="/app/foo-docs",
                ),
            ),
        ),
    )

    entry = await resolve_workspace_project_from_index(index, "foo/docs")

    assert entry.workspace.slug == "foo"
    assert entry.project.name == "docs"


@pytest.mark.asyncio
async def test_qualified_name_beats_a_colliding_whole_permalink():
    """'<workspace>/<project>' and a project literally named 'acme/docs' are the
    same shape, so the index tries both readings — qualified first.

    Preferring the whole permalink sent a route that explicitly named workspace
    'acme' to a *different* tenant that happened to hold a project called
    'acme/docs'. The fallback still exists: it is what makes a slash-bearing
    name routable when its first segment names no workspace at all.
    """
    acme = WorkspaceInfo(
        tenant_id="acme-tenant",
        workspace_type="organization",
        slug="acme",
        name="Acme",
        role="editor",
        is_default=True,
    )
    beta = WorkspaceInfo(
        tenant_id="beta-tenant",
        workspace_type="organization",
        slug="beta",
        name="Beta",
        role="editor",
        is_default=False,
    )
    index = _index_with(
        (acme, "docs", "11111111-1111-1111-1111-111111111111"),
        (beta, "acme/docs", "22222222-2222-2222-2222-222222222222"),
        (beta, "Research/2026", "33333333-3333-3333-3333-333333333333"),
    )

    qualified = await resolve_workspace_project_from_index(index, "acme/docs")
    assert qualified.workspace.slug == "acme"
    assert qualified.project.name == "docs"

    # The fallback: no workspace is named 'Research', so the whole permalink wins.
    slash_bearing = await resolve_workspace_project_from_index(index, "Research/2026")
    assert slash_bearing.workspace.slug == "beta"
    assert slash_bearing.project.name == "Research/2026"

    # And the collided project is still reachable by the id that names it exactly.
    by_id = await resolve_workspace_project_from_index(
        index, "22222222-2222-2222-2222-222222222222"
    )
    assert by_id.project.name == "acme/docs"


@pytest.mark.asyncio
async def test_unknown_project_raises_project_not_found():
    """A complete index that lacks the named project is a caller-correctable miss."""
    acme = WorkspaceInfo(
        tenant_id="acme-tenant",
        workspace_type="organization",
        slug="acme",
        name="Acme",
        role="editor",
        is_default=True,
    )
    index = _index_with((acme, "docs", "11111111-1111-1111-1111-111111111111"))

    for missing in (
        "no-such-project",
        "acme/no-such-project",
        "99999999-9999-4999-8999-999999999999",
    ):
        with pytest.raises(ProjectNotFound) as exc:
            await resolve_workspace_project_from_index(index, missing)
        assert type(exc.value) is ProjectNotFound


@pytest.mark.asyncio
async def test_bare_workspace_slug_raises_project_not_found_with_workspace_hint():
    """Passing a workspace slug as project says it is a workspace and lists its projects."""
    acme = WorkspaceInfo(
        tenant_id="acme-tenant",
        workspace_type="organization",
        slug="acme",
        name="Acme",
        role="editor",
        is_default=True,
    )
    beta = WorkspaceInfo(
        tenant_id="beta-tenant",
        workspace_type="organization",
        slug="beta",
        name="Beta",
        role="editor",
        is_default=False,
    )
    index = _index_with(
        (acme, "main", "11111111-1111-1111-1111-111111111111"),
        (acme, "docs", "22222222-2222-2222-2222-222222222222"),
        (beta, "other", "33333333-3333-3333-3333-333333333333"),
    )

    with pytest.raises(ProjectNotFound) as exc:
        await resolve_workspace_project_from_index(index, "acme")

    message = str(exc.value)
    assert "'acme' is a workspace; use acme/<project>" in message
    assert "acme/main" in message
    assert "acme/docs" in message
    assert "beta/other" not in message


@pytest.mark.asyncio
async def test_unknown_workspace_raises_workspace_not_found():
    """A qualified route naming an absent workspace is a caller-correctable miss."""
    acme = WorkspaceInfo(
        tenant_id="acme-tenant",
        workspace_type="organization",
        slug="acme",
        name="Acme",
        role="editor",
        is_default=True,
    )
    index = _index_with((acme, "docs", "11111111-1111-1111-1111-111111111111"))

    with pytest.raises(WorkspaceNotFound) as exc:
        await resolve_workspace_project_from_index(index, "no-such-workspace/docs")
    assert type(exc.value) is WorkspaceNotFound


@pytest.mark.asyncio
async def test_failed_discovery_miss_keeps_base_lookup_miss():
    """An incomplete index may still hold the project, so its miss stays a fault."""
    acme = WorkspaceInfo(
        tenant_id="acme-tenant",
        workspace_type="organization",
        slug="acme",
        name="Acme",
        role="editor",
        is_default=True,
    )
    beta = WorkspaceInfo(
        tenant_id="beta-tenant",
        workspace_type="organization",
        slug="beta",
        name="Beta",
        role="editor",
        is_default=False,
    )
    docs = WorkspaceProjectEntry(
        workspace=acme,
        project=ProjectItem(
            id=1,
            external_id="11111111-1111-1111-1111-111111111111",
            name="docs",
            path="/app/data/docs",
        ),
    )
    index = build_workspace_project_index(
        (acme, beta),
        (docs,),
        failed_workspaces=(FailedWorkspace(workspace=beta, reason="projects unavailable"),),
    )

    for missing in ("no-such-project", "acme/no-such-project", "beta/main"):
        with pytest.raises(WorkspaceProjectLookupMiss) as exc:
            await resolve_workspace_project_from_index(index, missing)
        assert type(exc.value) is WorkspaceProjectLookupMiss


def _organization(slug: str, name: str, *, is_default: bool = False) -> WorkspaceInfo:
    return WorkspaceInfo(
        tenant_id=f"{slug}-tenant",
        workspace_type="organization",
        slug=slug,
        name=name,
        role="editor",
        is_default=is_default,
    )


@pytest.mark.asyncio
async def test_a_display_name_shared_by_two_workspaces_is_a_plain_project_miss():
    """An ambiguous workspace name is no hint; the miss must still allow an index refresh."""
    first = _organization("team-one", "Team", is_default=True)
    second = _organization("team-two", "Team")
    index = _index_with(
        (first, "docs", "11111111-1111-1111-1111-111111111111"),
        (second, "notes", "22222222-2222-2222-2222-222222222222"),
    )

    with pytest.raises(ProjectNotFound) as exc:
        await resolve_workspace_project_from_index(index, "Team")

    message = str(exc.value)
    assert "Project 'Team' was not found in indexed cloud workspaces" in message
    assert "is a workspace" not in message


@pytest.mark.asyncio
async def test_bare_workspace_whose_listing_failed_reports_the_failure():
    """A workspace named bare whose projects could not be listed says why, not 'none'."""
    acme = _organization("acme", "Acme", is_default=True)
    beta = _organization("beta", "Beta")
    docs = WorkspaceProjectEntry(
        workspace=acme,
        project=ProjectItem(
            id=1,
            external_id="11111111-1111-1111-1111-111111111111",
            name="docs",
            path="/app/data/docs",
        ),
    )
    index = build_workspace_project_index(
        (acme, beta),
        (docs,),
        failed_workspaces=(FailedWorkspace(workspace=beta, reason="spending limit reached"),),
    )

    with pytest.raises(WorkspaceProjectLookupMiss) as exc:
        await resolve_workspace_project_from_index(index, "beta")

    assert type(exc.value) is WorkspaceProjectLookupMiss
    message = str(exc.value)
    assert "could not be loaded: spending limit reached" in message
    assert "none" not in message


@pytest.mark.asyncio
async def test_bare_workspace_hint_names_the_slug_and_other_failed_workspaces():
    """The hint uses the canonical slug and keeps the note about workspaces that failed."""
    acme = _organization("acme", "Acme Corp", is_default=True)
    beta = _organization("beta", "Beta")
    docs = WorkspaceProjectEntry(
        workspace=acme,
        project=ProjectItem(
            id=1,
            external_id="11111111-1111-1111-1111-111111111111",
            name="docs",
            path="/app/data/docs",
        ),
    )
    index = build_workspace_project_index(
        (acme, beta),
        (docs,),
        failed_workspaces=(FailedWorkspace(workspace=beta, reason="projects unavailable"),),
    )

    with pytest.raises(WorkspaceProjectLookupMiss) as exc:
        await resolve_workspace_project_from_index(index, "Acme Corp")

    message = str(exc.value)
    assert "'Acme Corp' is a workspace; use acme/<project>" in message
    assert "acme/docs" in message
    assert "Project discovery failed for" in message


@pytest.mark.asyncio
async def test_a_scoped_index_does_not_decide_a_whole_permalink_reading():
    """A one-workspace snapshot cannot answer a workspace-agnostic reading.

    'ws/main' resolves to whichever workspace holds a project of that name,
    with the default workspace breaking ties. A scoped index holds only the
    workspace the caller named, so its match is that workspace's project by
    construction — accepting it would route the same command to two different
    tenants depending on which snapshot answered (#2305 review).
    """
    ws = WorkspaceInfo(
        tenant_id="ws-tenant",
        workspace_type="organization",
        slug="ws",
        name="Ws",
        role="editor",
        is_default=False,
    )
    team = WorkspaceInfo(
        tenant_id="team-tenant",
        workspace_type="organization",
        slug="team",
        name="Team",
        role="editor",
        is_default=False,
    )
    ws_main = WorkspaceProjectEntry(
        workspace=ws,
        project=ProjectItem(
            id=2,
            external_id="22222222-2222-2222-2222-222222222222",
            name="ws/main",
            path="/app/data/ws/main",
        ),
    )
    team_main = WorkspaceProjectEntry(
        workspace=team,
        project=ProjectItem(
            id=3,
            external_id="33333333-3333-3333-3333-333333333333",
            name="ws/main",
            path="/app/data/ws/main",
        ),
    )

    scoped = build_workspace_project_index((ws, team), (ws_main,), scoped_workspace=ws)
    with pytest.raises(WorkspaceProjectLookupMiss):
        await resolve_workspace_project_from_index(scoped, "ws/main")

    # The full index is what decides, and with no default workspace it is ambiguous.
    full = build_workspace_project_index((ws, team), (ws_main, team_main))
    with pytest.raises(ValueError, match="exists in multiple workspaces") as raised:
        await resolve_workspace_project_from_index(full, "ws/main")
    assert "ws/ws/main" in str(raised.value)
    assert "team/ws/main" in str(raised.value)


@pytest.mark.asyncio
async def test_empty_session_workspace_still_reaches_a_named_workspace(monkeypatch, config_manager):
    """Route-versus-path protects *exactly* one addressable project, not none.

    A factory session whose connection-time workspace holds no projects has no
    project for a relative path to resolve inside, and an empty mount table
    cannot refuse on the caller's behalf either — so 'acme/docs/note' fell
    through to project=None and tried the empty workspace. With nothing to take
    away, the explicitly named workspace wins.
    """
    config = config_manager.load_config()
    config.projects = {}
    config.default_project = None
    config_manager.save_config(config)

    empty_ws = WorkspaceInfo(
        tenant_id="empty-tenant",
        workspace_type="organization",
        slug="beta",
        name="Beta",
        role="editor",
        is_default=False,
    )
    acme = WorkspaceInfo(
        tenant_id="acme-tenant",
        workspace_type="organization",
        slug="acme",
        name="Acme",
        role="editor",
        is_default=True,
    )

    @asynccontextmanager
    async def fake_get_client(*a, **k):
        yield object()

    async def fake_list_projects(self):
        return ProjectList(projects=[], default_project=None)  # session workspace is EMPTY

    async def fake_workspaces(context=None, *, identity=None):
        return [empty_ws, acme]

    async def fake_entries(ws, context=None, *, identity=None):
        if ws.tenant_id != "acme-tenant":
            return ()
        return (
            WorkspaceProjectEntry(
                workspace=ws,
                project=ProjectItem(
                    id=1,
                    external_id="77777777-7777-7777-7777-777777777777",
                    name="docs",
                    path="/app/docs",
                ),
            ),
        )

    monkeypatch.setattr(async_client, "is_factory_mode", lambda: True)
    monkeypatch.setattr(async_client, "get_client", fake_get_client)
    monkeypatch.setattr(
        "basic_memory.mcp.clients.project.ProjectClient.list_projects", fake_list_projects
    )
    monkeypatch.setattr(project_context, "get_available_workspaces", fake_workspaces)
    monkeypatch.setattr(project_context, "_fetch_workspace_project_entries", fake_entries)

    route = await resolve_project_path_route("acme/docs/note", project=None, project_id=None)

    assert route == ProjectPathRoute(
        project="acme/docs",
        path="note",
        stripped=True,
        project_id="77777777-7777-7777-7777-777777777777",
    )


# --- strict selection on a pinned server (#2215) ---
# BASIC_MEMORY_MCP_PROJECT alone applies the pin over any selector, so a call
# that names another project reads the pin. --strict-project refuses instead,
# and the refusal must come before the id rule and before any lookup.


def _pin(monkeypatch, name: str) -> None:
    monkeypatch.setenv("BASIC_MEMORY_MCP_PROJECT", name)
    monkeypatch.setenv("BASIC_MEMORY_MCP_PROJECT_STRICT", "true")


@pytest.mark.asyncio
async def test_strict_pin_refuses_another_projects_name(multi_project_config, monkeypatch):
    _pin(monkeypatch, "main")

    with pytest.raises(ProjectConstraintError, match="cannot address 'second-project'"):
        await resolve_project_path_route("x.md", project="second-project", project_id=None)


@pytest.mark.asyncio
async def test_strict_pin_refuses_a_name_with_no_lookup(multi_project_config, monkeypatch):
    """A name the session cannot address still refuses, because nothing is looked up."""
    _pin(monkeypatch, "main")

    with pytest.raises(ProjectConstraintError, match="cannot address 'not-a-project'"):
        await resolve_project_path_route("x.md", project="not-a-project", project_id=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [None, "main"])
async def test_strict_pin_refuses_another_projects_id(multi_project_config, monkeypatch, name):
    _pin(monkeypatch, "main")
    context = ContextState()
    await context.set_state(
        "active_project",
        ProjectItem(
            id=1,
            external_id="11111111-1111-1111-1111-111111111111",
            name="main",
            path="/tmp/max",
        ).model_dump(),
    )
    other_id = "22222222-2222-2222-2222-222222222222"

    with pytest.raises(ProjectConstraintError, match=f"cannot address '{other_id}'"):
        await resolve_project_path_route(
            "x.md", project=name, project_id=other_id, context=ctx(context)
        )


@pytest.mark.asyncio
async def test_strict_pin_proves_an_id_by_resolving_the_pin_only(multi_project_config, monkeypatch):
    """A UUID is proven against the pin's own external id, never by resolving it."""
    _pin(monkeypatch, "main")
    pinned_id = "33333333-3333-3333-3333-333333333333"
    resolved: list[Optional[str]] = []

    @asynccontextmanager
    async def fake_get_client(*args, **kwargs):
        yield object()

    async def fake_get_active_project(client, project=None, context=None, headers=None):
        resolved.append(project)
        return ProjectItem(id=1, external_id=pinned_id, name="main", path="/tmp/main")

    monkeypatch.setattr(async_client, "get_client", fake_get_client)
    monkeypatch.setattr(project_context, "get_active_project", fake_get_active_project)

    route = await resolve_project_path_route("x.md", project=None, project_id=pinned_id)

    assert route == ProjectPathRoute(
        project=None, path="x.md", stripped=False, project_id=pinned_id
    )
    assert resolved == ["main"]


def _pin_resolver(external_id: str, *, name: str | None = None):
    """A get_active_project stand-in that answers for the pin only."""

    async def resolve(client, project=None, context=None, headers=None):
        return ProjectItem(
            id=1, external_id=external_id, name=name or project or "main", path="/tmp/pin"
        )

    return resolve


@pytest.mark.asyncio
async def test_strict_pin_refuses_a_qualified_name_that_is_another_project(
    cloud_session, monkeypatch
):
    """A project named 'team/docs' is not the pin named 'docs', however the tail looks.

    Project names may contain '/', so only the row's identity proves a qualified
    spelling; a tail match would substitute the pin for a real, different project.
    """
    cloud_session("docs", "team/docs")
    _pin(monkeypatch, "docs")
    monkeypatch.setattr(project_context, "get_active_project", _pin_resolver("docs-external-id"))

    with pytest.raises(ProjectConstraintError, match="cannot address 'team/docs'"):
        await resolve_project_path_route("notes/x.md", project="team/docs", project_id=None)


@pytest.mark.asyncio
async def test_strict_pin_accepts_a_qualified_spelling_that_is_the_pin(config_manager, monkeypatch):
    """The session lists 'team/docs' as this very project, by carrying its external id."""
    config_manager.save_config(config_manager.load_config())

    async def fake_addressable_projects(*, context=None):
        return [
            AddressableProject(
                name="team/docs", permalink="team/docs", external_id="docs-external-id"
            )
        ]

    @asynccontextmanager
    async def fake_get_client(*args, **kwargs):
        yield object()

    monkeypatch.setattr(async_client, "get_client", fake_get_client)
    monkeypatch.setattr(project_context, "addressable_projects", fake_addressable_projects)
    monkeypatch.setattr(project_context, "get_active_project", _pin_resolver("docs-external-id"))
    _pin(monkeypatch, "docs")

    route = await resolve_project_path_route("notes/x.md", project="team/docs", project_id=None)

    assert route == ProjectPathRoute(project="docs", path="notes/x.md", stripped=False)


@pytest.mark.asyncio
async def test_strict_pin_refuses_a_qualified_row_with_no_identity(config_manager, monkeypatch):
    """A locally routed listing carries no UUIDs, so it cannot prove a qualified spelling."""

    async def fake_addressable_projects(*, context=None):
        return [AddressableProject(name="team/docs", permalink="team/docs")]

    @asynccontextmanager
    async def fake_get_client(*args, **kwargs):
        yield object()

    monkeypatch.setattr(async_client, "get_client", fake_get_client)
    monkeypatch.setattr(project_context, "addressable_projects", fake_addressable_projects)
    monkeypatch.setattr(project_context, "get_active_project", _pin_resolver("docs-external-id"))
    _pin(monkeypatch, "docs")

    with pytest.raises(ProjectConstraintError, match="cannot address 'team/docs'"):
        await resolve_project_path_route("notes/x.md", project="team/docs", project_id=None)


@pytest.mark.asyncio
async def test_strict_pin_accepts_the_qualified_alias_its_own_route_advertises(
    cloud_session, monkeypatch
):
    """A cloud session lists projects by bare name, so 'team/main' never appears as a row.

    The pin's own route knows the workspace half of the alias, and that is what
    proves it — never the tail of the spelling.
    """
    cloud_session("main", "other")
    _pin(monkeypatch, "main")
    monkeypatch.setattr(project_context, "get_active_project", _pin_resolver("main-external-id"))
    context = ContextState()

    route = await resolve_project_path_route(
        "notes/x.md", project="team/main", project_id=None, context=ctx(context)
    )

    assert route == ProjectPathRoute(project="main", path="notes/x.md", stripped=False)


@pytest.mark.asyncio
async def test_strict_qualified_pin_accepts_its_bare_project_name(cloud_session, monkeypatch):
    """A pin written 'team/main' is also addressed by the project's own name."""
    cloud_session("main", "other")
    _pin(monkeypatch, "team/main")
    monkeypatch.setattr(project_context, "get_active_project", _pin_resolver("main-external-id"))

    route = await resolve_project_path_route("notes/x.md", project="main", project_id=None)

    assert route == ProjectPathRoute(project="team/main", path="notes/x.md", stripped=False)


@pytest.mark.asyncio
async def test_strict_pin_refuses_a_qualified_spelling_of_another_project(
    cloud_session, monkeypatch
):
    cloud_session("docs", "team/other")
    _pin(monkeypatch, "docs")
    monkeypatch.setattr(project_context, "get_active_project", _pin_resolver("docs-external-id"))

    with pytest.raises(ProjectConstraintError, match="cannot address 'team/other'"):
        await resolve_project_path_route("notes/x.md", project="team/other", project_id=None)


@pytest.mark.asyncio
async def test_strict_pin_refuses_a_qualified_spelling_two_projects_share(
    cloud_session, monkeypatch
):
    """One spelling, two addressable projects: neither may be assumed."""
    cloud_session("Docs/My Notes", "docs/my-notes")
    _pin(monkeypatch, "docs")

    with pytest.raises(ProjectConstraintError, match="names more than one addressable project"):
        await resolve_project_path_route("notes/x.md", project="docs/my-notes", project_id=None)


@pytest.mark.asyncio
async def test_strict_pin_keeps_a_project_like_path_literal(multi_project_config, monkeypatch):
    """Rule 2 is unchanged: under the pin, 'main/docs/x.md' is a nested folder."""
    _pin(monkeypatch, "main")

    route = await resolve_project_path_route("main/docs/x.md", project=None, project_id=None)

    assert route == ProjectPathRoute(project="main", path="main/docs/x.md", stripped=False)


@pytest.mark.asyncio
async def test_strict_pin_leaves_an_omitted_selector_alone(multi_project_config, monkeypatch):
    _pin(monkeypatch, "main")

    assert await resolve_project_parameter(None) == "main"


@pytest.mark.asyncio
async def test_the_pin_without_the_flag_routes_another_project_silently(
    multi_project_config, monkeypatch
):
    """Default behavior is untouched: the pin wins and the caller is not told."""
    monkeypatch.setenv("BASIC_MEMORY_MCP_PROJECT", "main")
    monkeypatch.delenv("BASIC_MEMORY_MCP_PROJECT_STRICT", raising=False)

    route = await resolve_project_path_route("x.md", project="second-project", project_id=None)

    assert route == ProjectPathRoute(project="main", path="x.md", stripped=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", ["my-docs", "MY-DOCS", "My-Docs"])
async def test_strict_pin_refuses_a_bare_name_another_project_claims(
    config_manager, tmp_path_factory, monkeypatch, selector
):
    """The pin's permalink is another project's exact name, so the selector names it.

    'My Docs' and 'my-docs' side by side make 'my-docs' the pin's permalink and a
    second project's name; applying the pin would read the wrong project's data
    under a spelling that provably names the other one (#2215).
    """
    config = config_manager.load_config()
    config.projects["My Docs"] = ProjectEntry(path=str(tmp_path_factory.mktemp("pin-docs-a")))
    config.projects["my-docs"] = ProjectEntry(path=str(tmp_path_factory.mktemp("pin-docs-b")))
    config_manager.save_config(config)
    _pin(monkeypatch, "My Docs")

    with pytest.raises(ProjectConstraintError, match="names more than one addressable project"):
        await resolve_project_path_route("notes/x.md", project=selector, project_id=None)

    # The pin's own exact name has one claimant, so it still routes.
    route = await resolve_project_path_route("notes/x.md", project="My Docs", project_id=None)
    assert route == ProjectPathRoute(project="My Docs", path="notes/x.md", stripped=False)


@pytest.mark.asyncio
async def test_strict_pin_accepts_the_name_a_permalink_pin_canonicalizes_to(
    config_manager, monkeypatch
):
    """A pin written 'my-docs' for the project 'My Docs' answers to that name.

    Routing canonicalizes the pin before it calls a client, so the listing's only
    project claiming the pin's permalink is the project the pin reaches.
    """

    config_manager.save_config(config_manager.load_config())

    async def fake_addressable_projects(*, context=None):
        return [AddressableProject(name="My Docs", permalink="my-docs")]

    monkeypatch.setattr(project_context, "addressable_projects", fake_addressable_projects)
    _pin(monkeypatch, "my-docs")

    route = await resolve_project_path_route("notes/x.md", project="My Docs", project_id=None)

    assert route == ProjectPathRoute(project="my-docs", path="notes/x.md", stripped=False)


@pytest.mark.asyncio
async def test_omitted_project_keeps_the_exact_pin_when_a_permalink_collides(
    config_manager, tmp_path_factory, monkeypatch
):
    config = config_manager.load_config()
    config.projects["My Docs"] = ProjectEntry(path=str(tmp_path_factory.mktemp("docs-display")))
    config.projects["my-docs"] = ProjectEntry(path=str(tmp_path_factory.mktemp("docs-slug")))
    config_manager.save_config(config)
    _pin(monkeypatch, "my-docs")

    route = await resolve_project_path_route("notes/x.md", project=None, project_id=None)
    assert await project_context.resolve_project_parameter(route.project) == "my-docs"
    with pytest.raises(ProjectConstraintError):
        await project_context.resolve_project_parameter("My Docs")


@pytest.mark.asyncio
@pytest.mark.parametrize("pin", ["Research/2026", "11111111-1111-1111-1111-111111111111"])
@pytest.mark.parametrize("selector", ["Research/2026", "research/2026", "RESEARCH/2026"])
async def test_local_slash_pin_accepts_its_own_permalink(
    config_manager, tmp_path, monkeypatch, selector, pin
):
    name = "Research/2026"
    config = config_manager.load_config()
    config.projects[name] = ProjectEntry(path=str(tmp_path))
    config_manager.save_config(config)
    _pin(monkeypatch, pin)

    monkeypatch.setattr(
        project_context,
        "get_active_project",
        _pin_resolver("11111111-1111-1111-1111-111111111111", name=name),
    )
    route = await resolve_project_path_route("notes/x.md", project=selector, project_id=None)
    assert route == ProjectPathRoute(project=pin, path="notes/x.md", stripped=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("selector", ["My Docs", "my-docs", "MY DOCS", "team/my-docs"])
async def test_workspace_pin_accepts_unique_spellings(cloud_session, monkeypatch, selector):
    cloud_session("My Docs")
    _pin(monkeypatch, "team/My Docs")
    route = await resolve_project_path_route("x.md", project=selector, project_id=None)
    assert route.project == "team/My Docs"


@pytest.mark.asyncio
async def test_workspace_pin_refuses_a_shared_bare_alias(cloud_session, monkeypatch):
    cloud_session("My Docs", "my-docs")
    _pin(monkeypatch, "team/My Docs")
    with pytest.raises(ValueError, match="matched multiple projects"):
        await resolve_project_path_route("x.md", project="MY-DOCS", project_id=None)
