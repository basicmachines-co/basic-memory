"""Tests for project context utilities (no standard-library mock usage).

These functions are config/env driven, so we use the real ConfigManager-backed
test config file and pytest monkeypatch for environment variables.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, cast

import httpx
import pytest
import pytest_asyncio

from basic_memory import db
from basic_memory.mcp.project_context import DetectedProjectRoute, resolve_project_and_path
from basic_memory.schemas.cloud import WorkspaceInfo
from basic_memory.workspace_context import workspace_permalink_context
from tests.mcp.conftest import ContextState, ctx


def _workspace(
    *,
    tenant_id: str,
    workspace_type: str,
    name: str,
    role: str,
    slug: str | None = None,
    is_default: bool = False,
):
    from basic_memory.schemas.cloud import WorkspaceInfo

    return WorkspaceInfo(
        tenant_id=tenant_id,
        workspace_type=workspace_type,
        slug=slug or name.casefold().replace(" ", "-"),
        name=name,
        role=role,
        is_default=is_default,
    )


def _project(
    name: str,
    *,
    id: int = 1,
    external_id: str = "11111111-1111-1111-1111-111111111111",
    is_default: bool = False,
):
    from basic_memory.schemas.project_info import ProjectItem

    return ProjectItem(
        id=id,
        external_id=external_id,
        name=name,
        path=f"/{name}",
        is_default=is_default,
    )


def _session_listing(*projects):
    """Fake the session's own project listing — what ``get_client()`` answers.

    In a hosted session the project-less client IS the session's tenant route,
    so this listing is exactly the projects of the workspace the session is
    bound to. That is what makes ``addressable_projects`` able to answer "the
    session's own workspace" at all, which the account-wide workspace index
    cannot (#1432).
    """
    from basic_memory.schemas.project_info import ProjectList

    async def fake_session_project_list(context=None):
        return ProjectList(
            projects=list(projects),
            default_project=projects[0].name if projects else None,
        )

    return fake_session_project_list


@pytest.mark.asyncio
async def test_returns_none_when_no_default_and_no_project(config_manager, monkeypatch):
    from basic_memory.mcp.project_context import resolve_project_parameter

    cfg = config_manager.load_config()
    cfg.default_project = None
    config_manager.save_config(cfg)

    monkeypatch.delenv("BASIC_MEMORY_MCP_PROJECT", raising=False)

    # Prevent API fallback from returning a project via stale dependency overrides
    async def _no_api_fallback():
        return None

    monkeypatch.setattr(
        "basic_memory.mcp.project_context._resolve_default_project_from_api",
        _no_api_fallback,
    )
    assert await resolve_project_parameter(project=None) is None


@pytest.mark.asyncio
async def test_returns_project_when_specified(config_manager):
    from basic_memory.mcp.project_context import resolve_project_parameter

    cfg = config_manager.load_config()
    config_manager.save_config(cfg)

    assert await resolve_project_parameter(project="my-project") == "my-project"


@pytest.mark.asyncio
async def test_uses_env_var_priority(config_manager, monkeypatch):
    from basic_memory.mcp.project_context import resolve_project_parameter

    cfg = config_manager.load_config()
    config_manager.save_config(cfg)

    monkeypatch.setenv("BASIC_MEMORY_MCP_PROJECT", "env-project")
    assert await resolve_project_parameter(project="explicit-project") == "env-project"


@pytest.mark.asyncio
async def test_uses_explicit_project_when_no_env(config_manager, monkeypatch):
    from basic_memory.mcp.project_context import resolve_project_parameter

    cfg = config_manager.load_config()
    config_manager.save_config(cfg)

    monkeypatch.delenv("BASIC_MEMORY_MCP_PROJECT", raising=False)
    assert await resolve_project_parameter(project="explicit-project") == "explicit-project"


@pytest.mark.asyncio
async def test_canonicalizes_case_insensitive_project_reference(
    config_manager, config_home, monkeypatch
):
    from basic_memory.config import ProjectEntry
    from basic_memory.mcp.project_context import resolve_project_parameter

    cfg = config_manager.load_config()
    project_name = "Personal-Project"
    project_path = config_home / "personal-project"
    project_path.mkdir(parents=True, exist_ok=True)
    cfg.projects[project_name] = ProjectEntry(path=str(project_path))
    config_manager.save_config(cfg)

    monkeypatch.delenv("BASIC_MEMORY_MCP_PROJECT", raising=False)

    assert await resolve_project_parameter(project="personal-project") == project_name
    assert await resolve_project_parameter(project="PERSONAL-PROJECT") == project_name


@pytest.mark.asyncio
async def test_uses_default_project(config_manager, config_home, monkeypatch):
    from basic_memory.mcp.project_context import resolve_project_parameter
    from basic_memory.config import ProjectEntry

    cfg = config_manager.load_config()
    (config_home / "default-project").mkdir(parents=True, exist_ok=True)
    cfg.projects["default-project"] = ProjectEntry(path=str(config_home / "default-project"))
    cfg.default_project = "default-project"
    config_manager.save_config(cfg)

    monkeypatch.delenv("BASIC_MEMORY_MCP_PROJECT", raising=False)
    assert await resolve_project_parameter(project=None) == "default-project"


@pytest.mark.asyncio
async def test_returns_none_when_no_default(config_manager, monkeypatch):
    from basic_memory.mcp.project_context import resolve_project_parameter

    cfg = config_manager.load_config()
    cfg.default_project = None
    config_manager.save_config(cfg)

    monkeypatch.delenv("BASIC_MEMORY_MCP_PROJECT", raising=False)

    # Prevent API fallback from returning a project via stale dependency overrides
    async def _no_api_fallback():
        return None

    monkeypatch.setattr(
        "basic_memory.mcp.project_context._resolve_default_project_from_api",
        _no_api_fallback,
    )
    assert await resolve_project_parameter(project=None) is None


@pytest.mark.asyncio
async def test_env_constraint_overrides_default(config_manager, config_home, monkeypatch):
    from basic_memory.mcp.project_context import resolve_project_parameter
    from basic_memory.config import ProjectEntry

    cfg = config_manager.load_config()
    (config_home / "default-project").mkdir(parents=True, exist_ok=True)
    cfg.projects["default-project"] = ProjectEntry(path=str(config_home / "default-project"))
    cfg.default_project = "default-project"
    config_manager.save_config(cfg)

    monkeypatch.setenv("BASIC_MEMORY_MCP_PROJECT", "env-project")
    assert await resolve_project_parameter(project=None) == "env-project"


@pytest.mark.asyncio
async def test_workspace_auto_selects_single_and_caches(monkeypatch):
    from basic_memory.mcp.project_context import resolve_workspace_parameter

    context = ContextState()
    only_workspace = _workspace(
        tenant_id="11111111-1111-1111-1111-111111111111",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )

    async def fake_get_available_workspaces(context=None, *, identity=None):
        return [only_workspace]

    monkeypatch.setattr(
        "basic_memory.mcp.project_context.get_available_workspaces",
        fake_get_available_workspaces,
    )

    resolved = await resolve_workspace_parameter(context=ctx(context))
    assert resolved.tenant_id == only_workspace.tenant_id
    assert await context.get_state("active_workspace") == only_workspace.model_dump()


@pytest.mark.asyncio
async def test_workspace_requires_user_choice_when_multiple(monkeypatch):
    from basic_memory.mcp.project_context import resolve_workspace_parameter

    workspaces = [
        _workspace(
            tenant_id="11111111-1111-1111-1111-111111111111",
            workspace_type="personal",
            slug="personal",
            name="Personal",
            role="owner",
            is_default=True,
        ),
        _workspace(
            tenant_id="22222222-2222-2222-2222-222222222222",
            workspace_type="organization",
            slug="team",
            name="Team",
            role="editor",
        ),
    ]

    async def fake_get_available_workspaces(context=None, *, identity=None):
        return workspaces

    monkeypatch.setattr(
        "basic_memory.mcp.project_context.get_available_workspaces",
        fake_get_available_workspaces,
    )

    with pytest.raises(ValueError, match="Multiple workspaces are available"):
        await resolve_workspace_parameter(context=ctx(ContextState()))


@pytest.mark.asyncio
async def test_workspace_explicit_selection_by_tenant_id_or_name(monkeypatch):
    from basic_memory.mcp.project_context import resolve_workspace_parameter

    team_workspace = _workspace(
        tenant_id="22222222-2222-2222-2222-222222222222",
        workspace_type="organization",
        slug="team",
        name="Team",
        role="editor",
    )
    workspaces = [
        _workspace(
            tenant_id="11111111-1111-1111-1111-111111111111",
            workspace_type="personal",
            slug="personal",
            name="Personal",
            role="owner",
            is_default=True,
        ),
        team_workspace,
    ]

    async def fake_get_available_workspaces(context=None, *, identity=None):
        return workspaces

    monkeypatch.setattr(
        "basic_memory.mcp.project_context.get_available_workspaces",
        fake_get_available_workspaces,
    )

    resolved_by_id = await resolve_workspace_parameter(workspace=team_workspace.tenant_id)
    assert resolved_by_id.tenant_id == team_workspace.tenant_id

    resolved_by_name = await resolve_workspace_parameter(workspace="team")
    assert resolved_by_name.tenant_id == team_workspace.tenant_id


@pytest.mark.asyncio
async def test_workspace_invalid_selection_lists_choices(monkeypatch):
    from basic_memory.mcp.project_context import resolve_workspace_parameter

    workspaces = [
        _workspace(
            tenant_id="11111111-1111-1111-1111-111111111111",
            workspace_type="personal",
            slug="personal",
            name="Personal",
            role="owner",
            is_default=True,
        )
    ]

    async def fake_get_available_workspaces(context=None, *, identity=None):
        return workspaces

    monkeypatch.setattr(
        "basic_memory.mcp.project_context.get_available_workspaces",
        fake_get_available_workspaces,
    )

    with pytest.raises(ValueError, match="Workspace 'missing-workspace' was not found"):
        await resolve_workspace_parameter(workspace="missing-workspace")


@pytest.mark.asyncio
async def test_workspace_ambiguous_type_selection_lists_matching_choices(monkeypatch):
    from basic_memory.mcp.project_context import resolve_workspace_parameter

    workspaces = [
        _workspace(
            tenant_id="11111111-1111-1111-1111-111111111111",
            workspace_type="personal",
            slug="personal",
            name="Personal",
            role="owner",
            is_default=True,
        ),
        _workspace(
            tenant_id="22222222-2222-2222-2222-222222222222",
            workspace_type="organization",
            slug="team-alpha",
            name="Team Alpha",
            role="editor",
        ),
        _workspace(
            tenant_id="33333333-3333-3333-3333-333333333333",
            workspace_type="organization",
            slug="team-beta",
            name="Team Beta",
            role="owner",
        ),
    ]

    async def fake_get_available_workspaces(context=None, *, identity=None):
        return workspaces

    monkeypatch.setattr(
        "basic_memory.mcp.project_context.get_available_workspaces",
        fake_get_available_workspaces,
    )

    with pytest.raises(ValueError) as exc_info:
        await resolve_workspace_parameter(workspace="organization")

    message = str(exc_info.value)
    assert "Workspace 'organization' matches multiple workspaces" in message
    assert "workspace: team-alpha" in message
    assert "workspace: team-beta" in message
    assert "workspace: personal" not in message


@pytest.mark.asyncio
async def test_workspace_type_selection_ignores_cached_workspace_for_ambiguity(monkeypatch):
    from basic_memory.mcp.project_context import resolve_workspace_parameter

    cached_workspace = _workspace(
        tenant_id="22222222-2222-2222-2222-222222222222",
        workspace_type="organization",
        slug="team-alpha",
        name="Team Alpha",
        role="editor",
    )
    workspaces = [
        _workspace(
            tenant_id="11111111-1111-1111-1111-111111111111",
            workspace_type="personal",
            slug="personal",
            name="Personal",
            role="owner",
            is_default=True,
        ),
        cached_workspace,
        _workspace(
            tenant_id="33333333-3333-3333-3333-333333333333",
            workspace_type="organization",
            slug="team-beta",
            name="Team Beta",
            role="owner",
        ),
    ]
    context = ContextState()
    await context.set_state("active_workspace", cached_workspace.model_dump())
    fetches = 0

    async def fake_get_available_workspaces(context=None, *, identity=None):
        nonlocal fetches
        fetches += 1
        return workspaces

    monkeypatch.setattr(
        "basic_memory.mcp.project_context.get_available_workspaces",
        fake_get_available_workspaces,
    )

    with pytest.raises(ValueError) as exc_info:
        await resolve_workspace_parameter(workspace="organization", context=ctx(context))

    message = str(exc_info.value)
    assert fetches == 1
    assert "Workspace 'organization' matches multiple workspaces" in message
    assert "workspace: team-alpha" in message
    assert "workspace: team-beta" in message


@pytest.mark.asyncio
async def test_workspace_uses_cached_workspace_without_fetch(monkeypatch):
    from basic_memory.mcp.project_context import resolve_workspace_parameter

    cached_workspace = _workspace(
        tenant_id="11111111-1111-1111-1111-111111111111",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )
    context = ContextState()
    await context.set_state("active_workspace", cached_workspace.model_dump())

    async def fail_if_called(context=None):  # pragma: no cover
        raise AssertionError("Workspace fetch should not run when cache is available")

    monkeypatch.setattr(
        "basic_memory.mcp.project_context.get_available_workspaces",
        fail_if_called,
    )

    resolved = await resolve_workspace_parameter(context=ctx(context))
    assert resolved.tenant_id == cached_workspace.tenant_id


@pytest.mark.asyncio
async def test_workspace_project_index_caches_and_invalidates(monkeypatch):
    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        _ensure_workspace_project_index,
        invalidate_workspace_project_index,
    )

    context = ContextState()
    personal = _workspace(
        tenant_id="personal-tenant",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )
    acme = _workspace(
        tenant_id="acme-tenant",
        workspace_type="organization",
        slug="acme",
        name="Acme",
        role="editor",
    )
    calls: list[str] = []

    async def fake_get_available_workspaces(context=None, *, identity=None):
        return [personal, acme]

    async def fake_fetch_workspace_project_entries(workspace, context=None, *, identity=None):
        calls.append(workspace.slug)
        project = _project(
            f"{workspace.slug}-notes",
            id=len(calls),
            external_id=f"{workspace.slug}-project-id",
        )
        return (WorkspaceProjectEntry(workspace=workspace, project=project),)

    monkeypatch.setattr(project_context, "get_available_workspaces", fake_get_available_workspaces)
    monkeypatch.setattr(
        project_context,
        "_fetch_workspace_project_entries",
        fake_fetch_workspace_project_entries,
    )

    first = await _ensure_workspace_project_index(context=ctx(context))
    second = await _ensure_workspace_project_index(context=ctx(context))

    assert [entry.qualified_name for entry in first.entries] == [
        "personal/personal-notes",
        "acme/acme-notes",
    ]
    assert second.entries == first.entries
    assert calls == ["personal", "acme"]

    await invalidate_workspace_project_index(ctx(context))
    await _ensure_workspace_project_index(context=ctx(context))
    assert calls == ["personal", "acme", "personal", "acme"]


@pytest.mark.asyncio
async def test_workspace_project_index_keeps_successes_when_workspace_fetch_fails(
    monkeypatch,
):
    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        _ensure_workspace_project_index,
        resolve_workspace_project_identifier,
    )

    context = ContextState()
    personal = _workspace(
        tenant_id="personal-tenant",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )
    acme = _workspace(
        tenant_id="acme-tenant",
        workspace_type="organization",
        slug="acme",
        name="Acme",
        role="editor",
    )
    project = _project("Meeting Notes", id=7, external_id="personal-meeting-notes")

    async def fake_get_available_workspaces(context=None, *, identity=None):
        return [personal, acme]

    async def fake_fetch_workspace_project_entries(workspace, context=None, *, identity=None):
        if workspace.slug == "acme":
            raise RuntimeError("acme unavailable")
        return (WorkspaceProjectEntry(workspace=workspace, project=project),)

    monkeypatch.setattr(project_context, "get_available_workspaces", fake_get_available_workspaces)
    monkeypatch.setattr(
        project_context,
        "_fetch_workspace_project_entries",
        fake_fetch_workspace_project_entries,
    )

    index = await _ensure_workspace_project_index(context=ctx(context))

    assert [entry.qualified_name for entry in index.entries] == ["personal/meeting-notes"]
    assert [failed.summary for failed in index.failed_workspaces] == ["acme: acme unavailable"]

    resolved = await resolve_workspace_project_identifier(
        "personal/meeting-notes",
        context=ctx(context),
    )
    assert resolved.project.external_id == "personal-meeting-notes"

    with pytest.raises(ValueError, match="Use 'personal/meeting-notes'"):
        await resolve_workspace_project_identifier(
            "meeting-notes",
            context=ctx(context),
        )


@pytest.mark.asyncio
async def test_workspace_project_index_raises_when_all_workspace_fetches_fail(
    monkeypatch,
):
    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.project_context import _ensure_workspace_project_index

    personal = _workspace(
        tenant_id="personal-tenant",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )

    async def fake_get_available_workspaces(context=None, *, identity=None):
        return [personal]

    async def fake_fetch_workspace_project_entries(workspace, context=None, *, identity=None):
        raise RuntimeError("tenant unavailable")

    monkeypatch.setattr(project_context, "get_available_workspaces", fake_get_available_workspaces)
    monkeypatch.setattr(
        project_context,
        "_fetch_workspace_project_entries",
        fake_fetch_workspace_project_entries,
    )

    # Discovery is stubbed end to end, so nothing needs a credential; the run's
    # cache identity is the one piece the stubs do not supply.
    async def fake_cache_identity(config):
        return {"host": "https://cloud.test", "credential": "stubbed"}

    monkeypatch.setattr(project_context, "cache_identity", fake_cache_identity)

    with pytest.raises(ValueError, match="Unable to discover projects"):
        await _ensure_workspace_project_index()


@pytest.mark.asyncio
async def test_workspace_discovery_failure_keeps_the_servers_reason(monkeypatch):
    """A cloud workspace at its spending limit answers 402; the user must see why.

    The cloud gateway is external, so an httpx transport stands in for it; the
    project client, error mapping and index build are the real code.
    """
    import httpx

    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.clients import ProjectClient
    from basic_memory.mcp.project_context import _ensure_workspace_project_index

    limit_message = (
        "This workspace reached its spending limit for the current billing period. "
        "Raise the spending limit, or wait for the next billing period, to keep using it."
    )

    def gateway(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            402,
            json={"detail": {"error": "spending_limit_reached", "message": limit_message}},
        )

    team = _workspace(
        tenant_id="team-tenant",
        workspace_type="organization",
        slug="team",
        name="Team",
        role="owner",
        is_default=True,
    )

    async def fake_get_available_workspaces(context=None, *, identity=None):
        return [team]

    async def fetch_through_gateway(workspace, context=None, *, identity=None):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(gateway), base_url="http://cloud"
        ) as client:
            await ProjectClient(client).list_projects()
        return ()

    monkeypatch.setattr(project_context, "get_available_workspaces", fake_get_available_workspaces)
    monkeypatch.setattr(project_context, "_fetch_workspace_project_entries", fetch_through_gateway)

    # Discovery is stubbed; the run's cache identity is the one input left over.
    async def fake_cache_identity(config):
        return {"host": "https://cloud.test", "credential": "stubbed"}

    monkeypatch.setattr(project_context, "cache_identity", fake_cache_identity)

    with pytest.raises(ValueError) as error:
        await _ensure_workspace_project_index()

    assert f"team: {limit_message}" in str(error.value)


@pytest.mark.asyncio
async def test_a_partly_failed_index_keeps_each_reason_through_the_session_cache(monkeypatch):
    """One workspace loads, the other is at its spending limit: lookups say why."""
    from fastmcp.exceptions import ToolError

    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.project_context import (
        _ensure_workspace_project_index,
        resolve_workspace_project_identifier,
    )
    from basic_memory.mcp.workspace_project_index import WorkspaceProjectEntry

    context = ContextState()
    personal = _workspace(
        tenant_id="personal-tenant",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )
    team = _workspace(
        tenant_id="team-tenant",
        workspace_type="organization",
        slug="team",
        name="Team",
        role="editor",
    )
    project = _project("Meeting Notes", id=7, external_id="personal-meeting-notes")

    async def fake_get_available_workspaces(context=None, *, identity=None):
        return [personal, team]

    async def fake_fetch_workspace_project_entries(workspace, context=None, *, identity=None):
        if workspace.slug == "team":
            raise ToolError("This workspace reached its spending limit.")
        return (WorkspaceProjectEntry(workspace=workspace, project=project),)

    monkeypatch.setattr(project_context, "get_available_workspaces", fake_get_available_workspaces)
    monkeypatch.setattr(
        project_context, "_fetch_workspace_project_entries", fake_fetch_workspace_project_entries
    )
    await _ensure_workspace_project_index(context=ctx(context))

    # Both lookups read the index back from the session cache.
    with pytest.raises(
        ValueError, match="could not be loaded: This workspace reached its spending limit"
    ):
        await resolve_workspace_project_identifier("team/research", context=ctx(context))
    with pytest.raises(ValueError, match="team: This workspace reached its spending limit"):
        await resolve_workspace_project_identifier("research", context=ctx(context))


def test_an_index_cached_before_failures_had_reasons_is_rebuilt():
    from basic_memory.mcp.workspace_project_index import workspace_project_index_from_state

    team = _workspace(
        tenant_id="team-tenant",
        workspace_type="organization",
        slug="team",
        name="Team",
        role="editor",
    )
    cached = {
        "workspaces": [team.model_dump()],
        "entries": [],
        "failed_workspaces": [team.model_dump()],
    }

    assert workspace_project_index_from_state(cached) is None


@pytest.mark.asyncio
async def test_fetch_workspace_project_entries_copies_default_project(monkeypatch):
    import basic_memory.mcp.async_client as async_client
    from basic_memory.mcp.project_context import _fetch_workspace_project_entries
    from basic_memory.schemas.project_info import ProjectList

    workspace = _workspace(
        tenant_id="personal-tenant",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )
    project = _project("Default Notes", id=3, external_id="default-notes-id")
    project_list = ProjectList(projects=[project], default_project="Default Notes")

    @asynccontextmanager
    async def fake_get_client(*args, **kwargs) -> AsyncIterator[object]:
        yield object()

    async def fake_list_projects(self):
        return project_list

    monkeypatch.setattr(async_client, "is_factory_mode", lambda: True)
    monkeypatch.setattr(async_client, "get_client", fake_get_client)
    monkeypatch.setattr(
        "basic_memory.mcp.clients.project.ProjectClient.list_projects",
        fake_list_projects,
    )

    entries = await _fetch_workspace_project_entries(workspace)

    assert project.is_default is False
    assert entries[0].project is not project
    assert entries[0].project.is_default is True


@pytest.mark.asyncio
async def test_resolve_workspace_project_identifier_handles_qualified_and_collisions(monkeypatch):
    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        _build_workspace_project_index,
        resolve_workspace_project_identifier,
    )

    personal = _workspace(
        tenant_id="personal-tenant",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )
    acme = _workspace(
        tenant_id="acme-tenant",
        workspace_type="organization",
        slug="acme",
        name="Acme",
        role="editor",
    )
    entries = (
        WorkspaceProjectEntry(
            workspace=personal,
            project=_project("Meeting Notes", id=1, external_id="personal-project-id"),
        ),
        WorkspaceProjectEntry(
            workspace=acme,
            project=_project("Meeting Notes", id=2, external_id="acme-project-id"),
        ),
    )
    index = _build_workspace_project_index((personal, acme), entries)

    async def fake_index(context=None, force_refresh=False, workspace_scope=None):
        return index

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fake_index)

    resolved = await resolve_workspace_project_identifier("acme/meeting-notes")
    assert resolved.workspace.slug == "acme"
    assert resolved.project.external_id == "acme-project-id"

    # Ambiguous name resolves to the default workspace (personal)
    resolved = await resolve_workspace_project_identifier("meeting-notes")
    assert resolved.workspace.slug == "personal"
    assert resolved.project.external_id == "personal-project-id"


def _patch_index(monkeypatch, workspaces, entries):
    """Install a fake workspace/project index for resolver tests."""
    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.project_context import _build_workspace_project_index

    index = _build_workspace_project_index(workspaces, entries)

    async def fake_index(context=None, force_refresh=False, workspace_scope=None):
        return index

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fake_index)


def _patch_refreshable_index(monkeypatch, stale, fresh):
    """Install a stale cached index plus the index one force_refresh build returns.

    Returns the recorded force_refresh values, so a test can tell a lookup that
    refreshed from one that answered the stale snapshot.
    """
    import basic_memory.mcp.project_context as project_context

    builds: list[bool] = []

    async def fake_index(context=None, force_refresh=False, workspace_scope=None):
        builds.append(force_refresh)
        return fresh if force_refresh else stale

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fake_index)
    return builds


@pytest.mark.asyncio
@pytest.mark.parametrize("identifier", ["Notes (local)", "personal/Notes (local)"])
async def test_a_newly_created_labelled_project_refreshes_before_stripping(monkeypatch, identifier):
    """A labelled project created after the session started resolves as itself.

    The stale snapshot only knows 'Notes', so stripping ' (local)' answers that
    sibling and never refreshes (#8791). The literal spelling has to be tried
    again against the refreshed index first.
    """
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        _build_workspace_project_index,
        resolve_workspace_project_identifier,
    )

    personal = _workspace(
        tenant_id="personal-tenant",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )
    notes = _project("Notes", id=1, external_id="bbbbbbbb-1111-1111-1111-111111111111")
    labelled = _project("Notes (local)", id=2, external_id="cccccccc-1111-1111-1111-111111111111")
    stale = _build_workspace_project_index(
        (personal,), (WorkspaceProjectEntry(workspace=personal, project=notes),)
    )
    fresh = _build_workspace_project_index(
        (personal,),
        (
            WorkspaceProjectEntry(workspace=personal, project=notes),
            WorkspaceProjectEntry(workspace=personal, project=labelled),
        ),
    )
    builds = _patch_refreshable_index(monkeypatch, stale, fresh)

    resolved = await resolve_workspace_project_identifier(identifier)

    assert resolved.project.external_id == "cccccccc-1111-1111-1111-111111111111"
    assert builds == [False, True]


@pytest.mark.asyncio
async def test_an_exact_labelled_project_does_not_refresh(monkeypatch):
    """The literal spelling is authoritative: a hit needs no rebuild."""
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        _build_workspace_project_index,
        resolve_workspace_project_identifier,
    )

    personal = _workspace(
        tenant_id="personal-tenant",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )
    notes = _project("Notes", id=1, external_id="bbbbbbbb-1111-1111-1111-111111111111")
    labelled = _project("Notes (local)", id=2, external_id="cccccccc-1111-1111-1111-111111111111")
    index = _build_workspace_project_index(
        (personal,),
        (
            WorkspaceProjectEntry(workspace=personal, project=notes),
            WorkspaceProjectEntry(workspace=personal, project=labelled),
        ),
    )
    builds = _patch_refreshable_index(monkeypatch, index, index)

    resolved = await resolve_workspace_project_identifier("Notes (local)")

    assert resolved.project.external_id == "cccccccc-1111-1111-1111-111111111111"
    assert True not in builds


@pytest.mark.asyncio
async def test_resolve_workspace_identifier_by_slug_tenant_id_and_name(monkeypatch):
    """Qualified routes resolve the workspace segment by slug, tenant_id, or display name."""
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        resolve_workspace_project_identifier,
    )

    acme = _workspace(
        tenant_id="acme-tenant-uuid",
        workspace_type="organization",
        slug="acme-slug",
        name="Acme Corp",
        role="editor",
    )
    entries = (
        WorkspaceProjectEntry(
            workspace=acme,
            project=_project("Meeting Notes", id=1, external_id="acme-project-id"),
        ),
    )
    _patch_index(monkeypatch, (acme,), entries)

    # slug (existing behavior, stays green)
    by_slug = await resolve_workspace_project_identifier("acme-slug/meeting-notes")
    assert by_slug.project.external_id == "acme-project-id"

    # tenant_id (exact, opaque id)
    by_tenant = await resolve_workspace_project_identifier("acme-tenant-uuid/meeting-notes")
    assert by_tenant.project.external_id == "acme-project-id"

    # display name, case-insensitive
    by_name = await resolve_workspace_project_identifier("ACME corp/meeting-notes")
    assert by_name.project.external_id == "acme-project-id"


@pytest.mark.asyncio
async def test_resolve_workspace_identifier_ambiguous_name_lists_candidates(monkeypatch):
    """A display name shared by multiple workspaces fails fast naming the candidate slugs."""
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        resolve_workspace_project_identifier,
    )

    alpha = _workspace(
        tenant_id="alpha-tenant",
        workspace_type="organization",
        slug="research-alpha",
        name="Research",
        role="editor",
    )
    beta = _workspace(
        tenant_id="beta-tenant",
        workspace_type="organization",
        slug="research-beta",
        name="Research",
        role="editor",
    )
    entries = (
        WorkspaceProjectEntry(
            workspace=alpha,
            project=_project("Notes", id=1, external_id="alpha-project-id"),
        ),
        WorkspaceProjectEntry(
            workspace=beta,
            project=_project("Notes", id=2, external_id="beta-project-id"),
        ),
    )
    _patch_index(monkeypatch, (alpha, beta), entries)

    with pytest.raises(ValueError) as exc_info:
        await resolve_workspace_project_identifier("Research/notes")

    message = str(exc_info.value)
    assert "matched multiple workspaces" in message
    assert "research-alpha" in message
    assert "research-beta" in message
    assert "slug or tenant_id" in message


@pytest.mark.asyncio
async def test_resolve_workspace_identifier_unknown_lists_tried_forms(monkeypatch):
    """An unknown workspace identifier reports the slug/tenant_id/name forms that were tried."""
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        resolve_workspace_project_identifier,
    )

    acme = _workspace(
        tenant_id="acme-tenant",
        workspace_type="organization",
        slug="acme",
        name="Acme",
        role="editor",
    )
    entries = (
        WorkspaceProjectEntry(
            workspace=acme,
            project=_project("Notes", id=1, external_id="acme-project-id"),
        ),
    )
    _patch_index(monkeypatch, (acme,), entries)

    with pytest.raises(ValueError) as exc_info:
        await resolve_workspace_project_identifier("nonexistent/notes")

    message = str(exc_info.value)
    assert "was not found by slug, tenant_id, or name" in message
    assert "acme" in message


@pytest.mark.asyncio
async def test_resolve_workspace_identifier_slug_wins_over_name_collision(monkeypatch):
    """A name that equals another workspace's slug resolves to the slug owner."""
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        resolve_workspace_project_identifier,
    )

    # slug_owner.slug == "shared"; name_owner.name == "shared" — the slug owner must win.
    slug_owner = _workspace(
        tenant_id="slug-owner-tenant",
        workspace_type="organization",
        slug="shared",
        name="Slug Owner",
        role="editor",
    )
    name_owner = _workspace(
        tenant_id="name-owner-tenant",
        workspace_type="organization",
        slug="name-owner-slug",
        name="shared",
        role="editor",
    )
    entries = (
        WorkspaceProjectEntry(
            workspace=slug_owner,
            project=_project("Notes", id=1, external_id="slug-owner-project-id"),
        ),
        WorkspaceProjectEntry(
            workspace=name_owner,
            project=_project("Notes", id=2, external_id="name-owner-project-id"),
        ),
    )
    _patch_index(monkeypatch, (slug_owner, name_owner), entries)

    resolved = await resolve_workspace_project_identifier("shared/notes")
    assert resolved.workspace.slug == "shared"
    assert resolved.project.external_id == "slug-owner-project-id"


@pytest.mark.asyncio
async def test_detect_project_from_memory_url_prefix_resolves_workspace_slug(monkeypatch):
    import basic_memory.mcp.project_context as project_context
    from basic_memory.config import BasicMemoryConfig
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        _build_workspace_project_index,
        detect_project_from_memory_url_prefix,
    )

    personal = _workspace(
        tenant_id="personal-tenant",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )
    team = _workspace(
        tenant_id="team-tenant",
        workspace_type="organization",
        slug="team-paul",
        name="Team Paul",
        role="editor",
    )
    entries = (
        WorkspaceProjectEntry(
            workspace=personal,
            project=_project("main", id=1, external_id="personal-main-id"),
        ),
        WorkspaceProjectEntry(
            workspace=team,
            project=_project("main", id=2, external_id="team-main-id"),
        ),
    )
    index = _build_workspace_project_index((personal, team), entries)

    async def fake_index(context=None, force_refresh=False, workspace_scope=None):
        return index

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fake_index)
    # The session's own route lists no project named 'team-paul', so the mount
    # table declines and the workspace-qualified reading is the one left.
    monkeypatch.setattr(project_context, "_session_project_list", _session_listing())
    monkeypatch.setattr("basic_memory.mcp.async_client.is_factory_mode", lambda: True)

    resolved = await detect_project_from_memory_url_prefix(
        "memory://team-paul/main/notes/foo",
        BasicMemoryConfig(projects={}),
    )

    # The id pins the route to the workspace that answered for it: 'main' names
    # a project in BOTH workspaces here, so the qualified name alone would be
    # re-resolved and could land on the other one (#1432).
    assert resolved == DetectedProjectRoute(project="team-paul/main", project_id="team-main-id")


@pytest.mark.asyncio
async def test_detect_project_from_memory_url_prefix_prefers_local_project_prefix(
    monkeypatch,
):
    import basic_memory.mcp.project_context as project_context
    from basic_memory.config import BasicMemoryConfig, ProjectEntry
    from basic_memory.mcp.project_context import detect_project_from_memory_url_prefix

    async def fail_if_called(context=None):  # pragma: no cover
        raise AssertionError("Local project-prefixed memory URLs must not discover workspaces")

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fail_if_called)

    resolved = await detect_project_from_memory_url_prefix(
        "memory://main/notes/foo",
        BasicMemoryConfig(
            projects={"main": ProjectEntry(path="/tmp/main")},
            cloud_api_key="bmc_test123",
        ),
    )

    # A locally routed session's config holds no UUIDs and has no second
    # workspace to be confused with, so the name is the whole identity.
    assert resolved == DetectedProjectRoute(project="main")


@pytest.mark.asyncio
async def test_detect_project_from_memory_url_prefix_skips_workspace_discovery_for_local_config(
    monkeypatch,
):
    import basic_memory.mcp.project_context as project_context
    from basic_memory.config import BasicMemoryConfig, ProjectEntry
    from basic_memory.mcp.project_context import detect_project_from_memory_url_prefix

    async def fail_if_called(context=None):  # pragma: no cover
        raise AssertionError("Saved cloud credentials must not force local workspace discovery")

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fail_if_called)

    # Keep this at two path segments. Three-segment memory URLs are valid
    # workspace-qualified candidates in mixed local+cloud mode, so they should
    # attempt workspace discovery even when a local project is configured.
    resolved = await detect_project_from_memory_url_prefix(
        "memory://notes/foo",
        BasicMemoryConfig(
            projects={"main": ProjectEntry(path="/tmp/main")},
            cloud_api_key="bmc_test123",
        ),
    )

    assert resolved is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("identifier", "message"),
    [
        ("memory://docs/topic/note", "No accessible workspaces found for this account."),
        (
            "docs/topic/note",
            "Unable to discover projects in any accessible workspace. Failed workspaces: personal",
        ),
    ],
)
async def test_detect_project_from_identifier_prefix_ignores_workspace_discovery_failures(
    monkeypatch,
    identifier,
    message,
):
    import basic_memory.mcp.project_context as project_context
    from basic_memory.config import BasicMemoryConfig, ProjectEntry
    from basic_memory.mcp.project_context import detect_project_from_identifier_prefix

    async def fail_workspace_index(context=None):
        raise ValueError(message)

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fail_workspace_index)

    resolved = await detect_project_from_identifier_prefix(
        identifier,
        BasicMemoryConfig(
            projects={"main": ProjectEntry(path="/tmp/main")},
            cloud_api_key="bmc_test123",
        ),
    )

    assert resolved is None


@pytest.mark.asyncio
async def test_detect_project_from_identifier_prefix_resolves_workspace_with_local_config(
    monkeypatch,
):
    import basic_memory.mcp.project_context as project_context
    from basic_memory.config import BasicMemoryConfig, ProjectEntry
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        _build_workspace_project_index,
        detect_project_from_identifier_prefix,
    )

    personal = _workspace(
        tenant_id="personal-tenant",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )
    index = _build_workspace_project_index(
        (personal,),
        (
            WorkspaceProjectEntry(
                workspace=personal,
                project=_project("main", id=1, external_id="personal-main-id"),
            ),
        ),
    )

    async def fake_index(context=None, force_refresh=False, workspace_scope=None):
        return index

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fake_index)
    monkeypatch.setattr("basic_memory.mcp.async_client.is_factory_mode", lambda: False)
    monkeypatch.setattr("basic_memory.mcp.async_client._explicit_routing", lambda: False)
    monkeypatch.setattr("basic_memory.mcp.async_client._force_local_mode", lambda: False)

    config = BasicMemoryConfig(
        projects={"hermes-memory": ProjectEntry(path="/tmp/hermes-memory")},
        cloud_api_key="bmc_test123",
    )

    expected = DetectedProjectRoute(project="personal/main", project_id="personal-main-id")
    assert (
        await detect_project_from_identifier_prefix(
            "memory://personal/main/main-to-do-list",
            config,
        )
        == expected
    )
    assert (
        await detect_project_from_identifier_prefix(
            "personal/main/main-to-do-list",
            config,
        )
        == expected
    )


@pytest.mark.asyncio
async def test_detect_project_prefix_stays_inside_the_sessions_own_workspace(monkeypatch):
    """A bare first segment never reaches a project in another workspace (#1432).

    The deleted fallback searched the account-wide index for the segment and
    answered with whichever workspace held that permalink — preferring the
    is_default one — so an ordinary project-relative path in a session bound to
    'beta' read 'acme's same-named project instead. The session's own mount
    table is now the only set consulted, and it names no 'notes', so the
    identifier stays unrouted and the caller's active project applies.
    """
    import basic_memory.mcp.project_context as project_context
    from basic_memory.config import BasicMemoryConfig
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        _build_workspace_project_index,
        detect_project_from_identifier_prefix,
    )

    beta = _workspace(
        tenant_id="beta-tenant",
        workspace_type="organization",
        slug="beta",
        name="Beta",
        role="editor",
    )
    acme = _workspace(
        tenant_id="acme-tenant",
        workspace_type="personal",
        slug="acme",
        name="Acme",
        role="owner",
        is_default=True,
    )
    session_project = _project("research", id=1, external_id="beta-research-id")
    other_project = _project("notes", id=2, external_id="acme-notes-id")
    index = _build_workspace_project_index(
        (beta, acme),
        (
            WorkspaceProjectEntry(workspace=beta, project=session_project),
            WorkspaceProjectEntry(workspace=acme, project=other_project),
        ),
    )

    async def fake_index(context=None, force_refresh=False, workspace_scope=None):
        return index

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fake_index)
    monkeypatch.setattr(project_context, "_session_project_list", _session_listing(session_project))
    monkeypatch.setattr("basic_memory.mcp.async_client.is_factory_mode", lambda: True)

    # BasicMemoryConfig always materializes a placeholder 'main' entry, so an
    # empty projects dict is what a hosted session's config really looks like.
    config = BasicMemoryConfig(projects={}, cloud_api_key="bmc_test123")
    context = ContextState()

    assert (
        await detect_project_from_identifier_prefix("notes/foo", config, context=ctx(context))
        is None
    )

    # The session's own mount still routes, and carries the id that pins it.
    assert await detect_project_from_identifier_prefix(
        "research/foo", config, context=ctx(context)
    ) == DetectedProjectRoute(project="research", project_id="beta-research-id")

    # The addressable spelling reaches the other workspace, as it always did.
    assert await detect_project_from_identifier_prefix(
        "acme/notes/foo", config, context=ctx(context)
    ) == DetectedProjectRoute(project="acme/notes", project_id="acme-notes-id")


@pytest.mark.asyncio
async def test_detect_project_prefix_prefers_a_mount_over_a_same_named_workspace(monkeypatch):
    """A name the session mounts addresses that mount, not a workspace slug.

    ``resolve_project_path_route`` settled this precedence for the posix verbs:
    only one reading of '<name>/...' can win, and a name ``ls /`` advertises has
    to address that mount or the advertised address resolves somewhere else.
    Reading the workspace first here is what made `ls team/docs/x` and
    `read_note("team/docs/x")` disagree about what 'team' named.
    """
    import basic_memory.mcp.project_context as project_context
    from basic_memory.config import BasicMemoryConfig
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        _build_workspace_project_index,
        detect_project_from_identifier_prefix,
    )

    beta = _workspace(
        tenant_id="beta-tenant",
        workspace_type="organization",
        slug="beta",
        name="Beta",
        role="editor",
    )
    team = _workspace(
        tenant_id="team-tenant",
        workspace_type="organization",
        slug="team",
        name="Team",
        role="editor",
    )
    mount = _project("team", id=1, external_id="beta-team-id")
    other = _project("docs", id=2, external_id="team-docs-id")
    index = _build_workspace_project_index(
        (beta, team),
        (
            WorkspaceProjectEntry(workspace=beta, project=mount),
            WorkspaceProjectEntry(workspace=team, project=other),
        ),
    )

    async def fake_index(context=None, force_refresh=False, workspace_scope=None):
        raise AssertionError("a mount hit must not build the account-wide workspace index")

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fake_index)
    monkeypatch.setattr(project_context, "_session_project_list", _session_listing(mount))
    monkeypatch.setattr("basic_memory.mcp.async_client.is_factory_mode", lambda: True)

    config = BasicMemoryConfig(projects={}, cloud_api_key="bmc_test123")
    context = ContextState()

    assert await detect_project_from_identifier_prefix(
        "team/docs/x", config, context=ctx(context)
    ) == DetectedProjectRoute(project="team", project_id="beta-team-id")
    assert index.entries  # the index exists; the mount hit simply never asked for it


@pytest.mark.asyncio
async def test_detect_project_prefix_claims_a_multi_segment_project(monkeypatch):
    """A project whose permalink spans several segments is addressable (#1432).

    ``split_project_permalink_prefix`` claims as many leading segments as the
    known project actually spans, so 'Research/2026' consumes two. The deleted
    fallback split exactly one segment off and looked up 'research', which named
    no project and left the identifier unrouted.
    """
    import basic_memory.mcp.project_context as project_context
    from basic_memory.config import BasicMemoryConfig
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        _build_workspace_project_index,
        detect_project_from_identifier_prefix,
    )

    beta = _workspace(
        tenant_id="beta-tenant",
        workspace_type="organization",
        slug="beta",
        name="Beta",
        role="editor",
    )
    nested = _project("Research/2026", id=1, external_id="beta-research-2026-id")
    index = _build_workspace_project_index(
        (beta,), (WorkspaceProjectEntry(workspace=beta, project=nested),)
    )

    async def fake_index(context=None, force_refresh=False, workspace_scope=None):
        return index

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fake_index)
    monkeypatch.setattr(project_context, "_session_project_list", _session_listing(nested))
    monkeypatch.setattr("basic_memory.mcp.async_client.is_factory_mode", lambda: True)

    config = BasicMemoryConfig(projects={}, cloud_api_key="bmc_test123")
    context = ContextState()

    assert await detect_project_from_identifier_prefix(
        "research/2026/notes/x", config, context=ctx(context)
    ) == DetectedProjectRoute(project="Research/2026", project_id="beta-research-2026-id")

    # The project's own name is a title to look up, not a route: a claim with no
    # remainder leaves the identifier unrouted, exactly as the local set does.
    assert (
        await detect_project_from_identifier_prefix("research/2026", config, context=ctx(context))
        is None
    )


@pytest_asyncio.fixture
async def shadowed_nested_projects(config_manager, engine_factory, tmp_path_factory):
    """Two projects whose permalinks prefix one another: 'research', 'research/2026'.

    The pair is what makes the single-segment guess visibly wrong rather than
    merely lossy — the shorter name is a real project, so splitting one segment
    off 'research/2026/notes/x' resolves, and resolves to the wrong one.
    """
    from basic_memory.config_models import ProjectEntry
    from basic_memory.repository.project_repository import ProjectRepository

    _, session_maker = engine_factory
    created = []
    for name in ("research", "Research/2026"):
        path = tmp_path_factory.mktemp("nested-project-home")
        async with db.scoped_session(session_maker) as session:
            created.append(
                await ProjectRepository().create(
                    session,
                    {
                        "name": name,
                        "description": name,
                        "path": str(path),
                        "is_active": True,
                        "is_default": False,
                    },
                )
            )
        config = config_manager.load_config()
        config.projects[name] = ProjectEntry(path=str(path))
        config_manager.save_config(config)
    return created


@pytest.mark.asyncio
async def test_memory_url_prefix_is_claimed_by_the_routed_projects_own_permalink(
    client, test_project, shadowed_nested_projects, monkeypatch
):
    """A memory URL routes to the project its prefix names, however many segments
    that project spans (#1432).

    The prefix split guessed one segment, so 'memory://research/2026/notes/x'
    offered 'research' to /v2/projects/resolve — a real, different project —
    which then came back as the active project and was cached over the project
    the client had been opened for. The identity is already in hand here, so the
    routed project claims its own permalink instead and no lookup runs at all.
    """
    monkeypatch.delenv("BASIC_MEMORY_MCP_PROJECT", raising=False)
    from basic_memory.config import ConfigManager
    from basic_memory.mcp.project_context import (
        detect_project_from_identifier_prefix,
        get_project_client,
        resolve_project_and_path,
    )

    identifier = "memory://research/2026/notes/x"
    detected = await detect_project_from_identifier_prefix(identifier, ConfigManager().config)
    assert detected == DetectedProjectRoute(project="Research/2026")

    context = ContextState()
    async with get_project_client(
        detected.project, ctx(context), project_id=detected.project_id
    ) as (routed_client, active_project):
        resolved_project, entity_path, is_memory_url = await resolve_project_and_path(
            routed_client, identifier, active_project.name, ctx(context)
        )

    assert is_memory_url
    # The project the URL names, not the one a single leading segment spells.
    assert resolved_project.name == "Research/2026"
    assert entity_path == "research/2026/notes/x"
    # ...and the request's cached active project still points at it, rather than
    # at the shorter project the resolve round trip used to substitute.
    cached = await context.get_state("active_project")
    assert cached["name"] == "Research/2026"


@pytest.mark.asyncio
async def test_resolve_workspace_qualified_memory_url_ignores_workspace_project_miss(
    monkeypatch,
):
    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        _build_workspace_project_index,
        resolve_workspace_qualified_memory_url,
    )

    workspace = _workspace(
        tenant_id="main-tenant",
        workspace_type="organization",
        slug="main",
        name="Main Workspace",
        role="editor",
    )
    entries = (
        WorkspaceProjectEntry(
            workspace=workspace,
            project=_project("research", id=1, external_id="research-project-id"),
        ),
    )
    index = _build_workspace_project_index((workspace,), entries)

    async def fake_index(context=None, force_refresh=False, workspace_scope=None):
        return index

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fake_index)

    resolved = await resolve_workspace_qualified_memory_url("memory://main/notes/foo")

    assert resolved is None


@pytest.mark.asyncio
async def test_resolve_workspace_qualified_memory_url_fails_on_duplicate_project_permalink(
    monkeypatch,
):
    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        _build_workspace_project_index,
        resolve_workspace_qualified_memory_url,
    )

    team = _workspace(
        tenant_id="team-tenant",
        workspace_type="organization",
        slug="team-paul",
        name="Team Paul",
        role="editor",
    )
    entries = (
        WorkspaceProjectEntry(
            workspace=team,
            project=_project("main", id=1, external_id="team-main-id-1"),
        ),
        WorkspaceProjectEntry(
            workspace=team,
            project=_project("Main", id=2, external_id="team-main-id-2"),
        ),
    )
    index = _build_workspace_project_index((team,), entries)

    async def fake_index(context=None, force_refresh=False, workspace_scope=None):
        return index

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fake_index)

    with pytest.raises(ValueError, match="matched multiple projects"):
        await resolve_workspace_qualified_memory_url("memory://team-paul/main/notes/foo")


@pytest.mark.asyncio
async def test_resolve_workspace_qualified_memory_url_uses_personal_canonical_path(
    config_manager,
    monkeypatch,
):
    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        _build_workspace_project_index,
        resolve_workspace_qualified_memory_url,
    )

    config = config_manager.load_config()
    config.permalinks_include_project = True
    config_manager.save_config(config)

    personal = _workspace(
        tenant_id="personal-tenant",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )
    entries = (
        WorkspaceProjectEntry(
            workspace=personal,
            project=_project("main", id=1, external_id="personal-main-id"),
        ),
    )
    index = _build_workspace_project_index((personal,), entries)

    async def fake_index(context=None, force_refresh=False, workspace_scope=None):
        return index

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fake_index)

    resolved = await resolve_workspace_qualified_memory_url("memory://personal/main/notes/foo")

    assert resolved is not None
    assert resolved.canonical_path == "personal/main/notes/foo"


@pytest.mark.asyncio
async def test_resolve_workspace_qualified_memory_url_keeps_org_canonical_path_without_project_prefix(
    config_manager,
    monkeypatch,
):
    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        _build_workspace_project_index,
        resolve_workspace_qualified_memory_url,
    )

    config = config_manager.load_config()
    config.permalinks_include_project = False
    config_manager.save_config(config)

    team = _workspace(
        tenant_id="team-tenant",
        workspace_type="organization",
        slug="team-paul",
        name="Team Paul",
        role="editor",
    )
    entries = (
        WorkspaceProjectEntry(
            workspace=team,
            project=_project("main", id=1, external_id="team-main-id"),
        ),
    )
    index = _build_workspace_project_index((team,), entries)

    async def fake_index(context=None, force_refresh=False, workspace_scope=None):
        return index

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fake_index)

    resolved = await resolve_workspace_qualified_memory_url("memory://team-paul/main/notes/foo")

    assert resolved is not None
    assert resolved.canonical_path == "team-paul/main/notes/foo"


@pytest.mark.asyncio
async def test_get_project_client_routes_duplicate_project_through_workspace_slug(
    config_manager,
    monkeypatch,
):
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        get_project_client,
    )

    config = config_manager.load_config()
    config.projects = {}
    config.cloud_api_key = "bmc_test123"
    config_manager.save_config(config)

    _workspace(
        tenant_id="personal-tenant",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )
    team = _workspace(
        tenant_id="team-tenant",
        workspace_type="organization",
        slug="team-paul",
        name="Team Paul",
        role="editor",
    )
    team_project = _project("main", id=2, external_id="team-main-id")
    seen: dict[str, object] = {}

    async def fake_resolve_workspace_project_identifier(project_name, context=None):
        assert project_name == "team-paul/main"
        return WorkspaceProjectEntry(workspace=team, project=team_project)

    @asynccontextmanager
    async def fake_get_client(project_name=None, workspace=None):
        seen["project_name"] = project_name
        seen["workspace"] = workspace
        yield object()

    async def fake_get_active_project(client, project_name, context=None, headers=None):
        return _project(project_name, id=team_project.id, external_id=team_project.external_id)

    monkeypatch.setattr(
        "basic_memory.mcp.project_context.resolve_workspace_project_identifier",
        fake_resolve_workspace_project_identifier,
    )
    monkeypatch.setattr("basic_memory.mcp.async_client.get_client", fake_get_client)
    monkeypatch.setattr("basic_memory.mcp.async_client.is_factory_mode", lambda: True)
    monkeypatch.setattr(
        "basic_memory.mcp.project_context.get_active_project",
        fake_get_active_project,
    )

    async with get_project_client(project="team-paul/main") as (_client, active_project):
        assert active_project.external_id == "team-main-id"

    assert seen == {"project_name": None, "workspace": "team-tenant"}


@pytest.mark.asyncio
async def test_get_project_client_keeps_a_literal_cloud_project_name(config_manager, monkeypatch):
    """'Notes (local)' reaches cloud discovery verbatim, so it is not read as 'Notes'.

    Two cloud projects may legitimately be named 'Notes' and 'Notes (local)'. Only
    the workspace index can tell them apart, so stripping the label before the
    lookup routed the caller to the wrong project (#8791).
    """
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        get_project_client,
    )

    config = config_manager.load_config()
    config.projects = {}
    config.cloud_api_key = "bmc_test123"
    config_manager.save_config(config)

    personal = _workspace(
        tenant_id="personal-tenant",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )
    notes = _project("Notes", id=1, external_id="bbbbbbbb-1111-1111-1111-111111111111")
    labelled = _project("Notes (local)", id=2, external_id="cccccccc-1111-1111-1111-111111111111")
    _patch_index(
        monkeypatch,
        (personal,),
        (
            WorkspaceProjectEntry(workspace=personal, project=notes),
            WorkspaceProjectEntry(workspace=personal, project=labelled),
        ),
    )

    received: list[str] = []
    seen: dict[str, object] = {}

    async def fake_resolve_workspace_project_identifier(project_name, context=None):
        received.append(project_name)
        return WorkspaceProjectEntry(workspace=personal, project=labelled)

    @asynccontextmanager
    async def fake_get_client(project_name=None, workspace=None):
        seen["project_name"] = project_name
        seen["workspace"] = workspace
        yield object()

    async def fake_get_active_project(client, project_name, context=None, headers=None):
        return _project(project_name, id=labelled.id, external_id=labelled.external_id)

    monkeypatch.setattr(
        "basic_memory.mcp.project_context.resolve_workspace_project_identifier",
        fake_resolve_workspace_project_identifier,
    )
    monkeypatch.setattr("basic_memory.mcp.async_client.get_client", fake_get_client)
    monkeypatch.setattr("basic_memory.mcp.async_client.is_factory_mode", lambda: True)
    monkeypatch.setattr(
        "basic_memory.mcp.project_context.get_active_project",
        fake_get_active_project,
    )

    async with get_project_client(project="Notes (local)") as (_client, active_project):
        assert active_project.external_id == "cccccccc-1111-1111-1111-111111111111"

    assert received == ["Notes (local)"]
    assert seen == {"project_name": None, "workspace": "personal-tenant"}


async def _assert_labelled_spelling_keeps_its_workspace(config_manager, monkeypatch, *, factory):
    """'Notes (local)' must not inherit the stripped 'Notes' entry's tenant.

    Local config may register a CLOUD project under the unlabelled spelling with
    its own ``workspace_id``, while a literal project 'Notes (local)' lives in a
    different cloud workspace. Reading ``workspace_id`` off the stripped spelling
    routed straight to that tenant and skipped discovery, so the request for the
    labelled project landed on another workspace's 'Notes' (#8912).
    """
    from basic_memory.config import ProjectEntry, ProjectMode
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        get_project_client,
    )

    config = config_manager.load_config()
    config.projects = {}
    config.cloud_api_key = "bmc_test123"
    # The stripped spelling is what the old code keyed on: a configured CLOUD
    # project in workspace B.
    config.projects["Notes"] = ProjectEntry(
        path=str(config_manager.config_dir.parent / "notes"),
        mode=ProjectMode.CLOUD,
        workspace_id="b-tenant",
    )
    config_manager.save_config(config)

    alpha = _workspace(
        tenant_id="a-tenant",
        workspace_type="organization",
        slug="a-ws",
        name="Alpha",
        role="editor",
    )
    beta = _workspace(
        tenant_id="b-tenant",
        workspace_type="organization",
        slug="b-ws",
        name="Beta",
        role="editor",
    )
    labelled = _project("Notes (local)", id=2, external_id="cccccccc-1111-1111-1111-111111111111")
    plain = _project("Notes", id=1, external_id="bbbbbbbb-1111-1111-1111-111111111111")
    alpha_entry = WorkspaceProjectEntry(workspace=alpha, project=labelled)
    _patch_index(
        monkeypatch,
        (alpha, beta),
        (alpha_entry, WorkspaceProjectEntry(workspace=beta, project=plain)),
    )

    received: list[str] = []
    seen: dict[str, object] = {}

    async def fake_resolve_workspace_project_identifier(project_name, context=None):
        received.append(project_name)
        return alpha_entry

    @asynccontextmanager
    async def fake_get_client(project_name=None, workspace=None):
        seen["project_name"] = project_name
        seen["workspace"] = workspace
        yield object()

    monkeypatch.setattr(
        "basic_memory.mcp.project_context.resolve_workspace_project_identifier",
        fake_resolve_workspace_project_identifier,
    )
    monkeypatch.setattr("basic_memory.mcp.async_client.get_client", fake_get_client)
    monkeypatch.setattr("basic_memory.mcp.async_client.is_factory_mode", lambda: factory)
    monkeypatch.setattr("basic_memory.mcp.async_client._explicit_routing", lambda: not factory)
    monkeypatch.setattr("basic_memory.mcp.async_client._force_local_mode", lambda: False)

    async with get_project_client(project="Notes (local)") as (_client, active_project):
        assert active_project.external_id == "cccccccc-1111-1111-1111-111111111111"

    # Discovery saw the spelling as written and routed to workspace A, never to
    # the 'b-tenant' that config holds under the stripped name.
    assert received == ["Notes (local)"]
    assert seen == {"project_name": None, "workspace": "a-tenant"}


@pytest.mark.asyncio
async def test_get_project_client_literal_label_beats_a_stripped_config_workspace_id_factory(
    config_manager, monkeypatch
):
    """Factory mode: the literal spelling, not config's stripped key, picks the tenant."""
    await _assert_labelled_spelling_keeps_its_workspace(config_manager, monkeypatch, factory=True)


@pytest.mark.asyncio
async def test_get_project_client_literal_label_beats_a_stripped_config_workspace_id_explicit_cloud(
    config_manager, monkeypatch
):
    """Explicit cloud routing: config's stripped workspace_id must not win."""
    await _assert_labelled_spelling_keeps_its_workspace(config_manager, monkeypatch, factory=False)


@pytest.mark.asyncio
async def test_resolve_workspace_project_identifier_uses_active_workspace_for_duplicate(
    monkeypatch,
):
    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        _build_workspace_project_index,
        resolve_workspace_project_identifier,
    )

    context = ContextState()
    personal = _workspace(
        tenant_id="personal-tenant",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )
    acme = _workspace(
        tenant_id="acme-tenant",
        workspace_type="organization",
        slug="acme",
        name="Acme",
        role="editor",
    )
    await context.set_state("active_workspace", acme.model_dump())
    entries = (
        WorkspaceProjectEntry(
            workspace=personal,
            project=_project("Meeting Notes", id=1, external_id="personal-project-id"),
        ),
        WorkspaceProjectEntry(
            workspace=acme,
            project=_project("Meeting Notes", id=2, external_id="acme-project-id"),
        ),
    )
    index = _build_workspace_project_index((personal, acme), entries)

    async def fake_index(context=None, force_refresh=False, workspace_scope=None):
        return index

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fake_index)

    resolved = await resolve_workspace_project_identifier(
        "meeting-notes",
        context=ctx(context),
    )
    assert resolved.workspace.slug == "acme"
    assert resolved.project.external_id == "acme-project-id"


@pytest.mark.asyncio
async def test_resolve_workspace_project_identifier_resolves_by_external_id(monkeypatch):
    """Direct lookup by external_id (UUID) bypasses name/permalink resolution."""
    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        _build_workspace_project_index,
        resolve_workspace_project_identifier,
    )

    personal = _workspace(
        tenant_id="personal-tenant",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )
    acme = _workspace(
        tenant_id="acme-tenant",
        workspace_type="organization",
        slug="acme",
        name="Acme",
        role="editor",
    )
    # Same project name in two workspaces — UUID lookup must pick the right one
    # without falling back to default-workspace ambiguity handling.
    entries = (
        WorkspaceProjectEntry(
            workspace=personal,
            project=_project(
                "Meeting Notes", id=1, external_id="11111111-1111-1111-1111-111111111111"
            ),
        ),
        WorkspaceProjectEntry(
            workspace=acme,
            project=_project(
                "Meeting Notes", id=2, external_id="22222222-2222-2222-2222-222222222222"
            ),
        ),
    )
    index = _build_workspace_project_index((personal, acme), entries)

    async def fake_index(context=None, force_refresh=False, workspace_scope=None):
        return index

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fake_index)

    resolved = await resolve_workspace_project_identifier("22222222-2222-2222-2222-222222222222")
    assert resolved.workspace.slug == "acme"
    assert resolved.project.external_id == "22222222-2222-2222-2222-222222222222"


@pytest.mark.asyncio
async def test_resolve_workspace_project_identifier_normalizes_uuid_forms(monkeypatch):
    """Uppercase, brace-wrapped, and urn:uuid forms canonicalize before lookup."""
    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        _build_workspace_project_index,
        resolve_workspace_project_identifier,
    )

    workspace = _workspace(
        tenant_id="personal-tenant",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )
    canonical_uuid = "33333333-3333-3333-3333-333333333333"
    entries = (
        WorkspaceProjectEntry(
            workspace=workspace,
            project=_project("Meeting Notes", id=1, external_id=canonical_uuid),
        ),
    )
    index = _build_workspace_project_index((workspace,), entries)

    async def fake_index(context=None, force_refresh=False, workspace_scope=None):
        return index

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fake_index)

    # Each variant should canonicalize to the same lowercase-hyphenated form
    for variant in (
        canonical_uuid.upper(),
        f"{{{canonical_uuid}}}",
        f"urn:uuid:{canonical_uuid}",
        canonical_uuid.replace("-", ""),
    ):
        resolved = await resolve_workspace_project_identifier(variant)
        assert resolved.project.external_id == canonical_uuid, (
            f"variant {variant!r} did not resolve to canonical UUID"
        )


@pytest.mark.asyncio
async def test_get_project_client_with_project_id_routes_locally_without_cloud(
    config_manager, monkeypatch
):
    """A UUID project_id in pure local mode must not trigger cloud routing.

    Regression: get_project_mode() defaults unknown identifiers to CLOUD because the
    local config keys by name. UUIDs are never registered locally, so without the
    fix below, passing project_id would falsely route through the cloud client and
    error out for users with no cloud credentials.
    """
    import basic_memory.mcp.project_context as project_context

    # Pure local mode: no cloud creds, no factory mode, no explicit cloud routing
    config = config_manager.load_config()
    config.cloud_api_key = None
    config_manager.save_config(config)

    monkeypatch.setattr(project_context, "has_cloud_credentials", lambda _config: False)

    captured: dict[str, object] = {}

    @asynccontextmanager
    async def fake_get_client(**kwargs) -> AsyncIterator[object]:
        captured["get_client_kwargs"] = kwargs
        yield object()

    async def fake_get_active_project(client, project, context, headers=None):
        captured["validated_project"] = project
        return _project("Local Project", id=99, external_id=project)

    monkeypatch.setattr("basic_memory.mcp.async_client.get_client", fake_get_client)
    monkeypatch.setattr("basic_memory.mcp.async_client.is_factory_mode", lambda: False)
    monkeypatch.setattr("basic_memory.mcp.async_client._explicit_routing", lambda: False)
    monkeypatch.setattr("basic_memory.mcp.async_client._force_local_mode", lambda: False)
    monkeypatch.setattr(project_context, "get_active_project", fake_get_active_project)

    canonical_uuid = "55555555-5555-5555-5555-555555555555"
    async with project_context.get_project_client(project_id=canonical_uuid) as (_, active):
        assert active.external_id == canonical_uuid

    # When project_id is set, get_client must be called WITHOUT project_name so the
    # ASGI fallback is selected (not the per-project cloud-by-default path).
    assert captured["get_client_kwargs"] == {}
    assert captured["validated_project"] == canonical_uuid


@pytest.mark.asyncio
async def test_get_project_client_with_local_project_id_routes_locally_with_cloud_credentials(
    config_manager, monkeypatch
):
    """A local-only project_id should resolve locally before cloud workspace discovery."""
    import basic_memory.mcp.project_context as project_context
    from basic_memory.config import ProjectEntry

    config = config_manager.load_config()
    config.projects["hermes-memory"] = ProjectEntry(
        path=str(config_manager.config_dir.parent / "hermes-memory")
    )
    config.cloud_api_key = "bmc_test123"
    config_manager.save_config(config)

    async def fail_index(context=None):  # pragma: no cover
        raise AssertionError("local project_id should not require cloud discovery")

    captured: dict[str, object] = {}

    @asynccontextmanager
    async def fake_get_client(**kwargs) -> AsyncIterator[object]:
        captured["get_client_kwargs"] = kwargs
        yield object()

    async def fake_get_active_project(client, project, context=None, headers=None):
        captured["validated_project"] = project
        return _project("Hermes Memory", id=99, external_id=project)

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fail_index)
    monkeypatch.setattr(project_context, "has_cloud_credentials", lambda _config: True)
    monkeypatch.setattr("basic_memory.mcp.async_client.get_client", fake_get_client)
    monkeypatch.setattr("basic_memory.mcp.async_client.is_factory_mode", lambda: False)
    monkeypatch.setattr("basic_memory.mcp.async_client._explicit_routing", lambda: False)
    monkeypatch.setattr("basic_memory.mcp.async_client._force_local_mode", lambda: False)
    monkeypatch.setattr(project_context, "get_active_project", fake_get_active_project)

    local_uuid = "55555555-5555-5555-5555-555555555555"
    async with project_context.get_project_client(project_id=local_uuid) as (_, active):
        assert active.external_id == local_uuid

    assert captured["get_client_kwargs"] == {}
    assert captured["validated_project"] == local_uuid


@pytest.mark.asyncio
async def test_get_project_client_with_local_project_id_clears_cached_workspace(
    config_manager, monkeypatch
):
    """Local project_id routing must not inherit a previous cloud workspace context."""
    import basic_memory.mcp.project_context as project_context
    from basic_memory.config import ProjectEntry

    config = config_manager.load_config()
    config.projects["hermes-memory"] = ProjectEntry(
        path=str(config_manager.config_dir.parent / "hermes-memory")
    )
    config.cloud_api_key = "bmc_test123"
    config_manager.save_config(config)

    personal = _workspace(
        tenant_id="personal-tenant",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )
    context = ContextState()
    await context.set_state("active_workspace", personal.model_dump())

    async def fail_index(context=None):  # pragma: no cover
        raise AssertionError("local project_id should not require cloud discovery")

    captured: dict[str, object] = {}

    @asynccontextmanager
    async def fake_get_client(**kwargs) -> AsyncIterator[object]:
        captured["get_client_kwargs"] = kwargs
        yield object()

    async def fake_get_active_project(client, project, context=None, headers=None):
        captured["validated_project"] = project
        return _project("Hermes Memory", id=99, external_id=project)

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fail_index)
    monkeypatch.setattr(project_context, "has_cloud_credentials", lambda _config: True)
    monkeypatch.setattr("basic_memory.mcp.async_client.get_client", fake_get_client)
    monkeypatch.setattr("basic_memory.mcp.async_client.is_factory_mode", lambda: False)
    monkeypatch.setattr("basic_memory.mcp.async_client._explicit_routing", lambda: False)
    monkeypatch.setattr("basic_memory.mcp.async_client._force_local_mode", lambda: False)
    monkeypatch.setattr(project_context, "get_active_project", fake_get_active_project)

    local_uuid = "55555555-5555-5555-5555-555555555555"
    async with project_context.get_project_client(
        project_id=local_uuid,
        context=ctx(context),
    ) as (_, active):
        assert active.external_id == local_uuid

    assert captured["get_client_kwargs"] == {}
    assert captured["validated_project"] == local_uuid
    assert await context.get_state("active_workspace") is None


@pytest.mark.asyncio
async def test_get_project_client_with_project_id_respects_env_constraint(
    config_manager, monkeypatch
):
    """BASIC_MEMORY_MCP_PROJECT must remain authoritative when project_id is supplied."""
    import basic_memory.mcp.project_context as project_context
    from basic_memory.config import ProjectEntry

    config = config_manager.load_config()
    config.projects["env-project"] = ProjectEntry(
        path=str(config_manager.config_dir.parent / "env-project")
    )
    config.projects["other-project"] = ProjectEntry(
        path=str(config_manager.config_dir.parent / "other-project")
    )
    config.cloud_api_key = "bmc_test123"
    config_manager.save_config(config)

    monkeypatch.setenv("BASIC_MEMORY_MCP_PROJECT", "env-project")

    async def fail_index(context=None):  # pragma: no cover
        raise AssertionError("env-constrained local project should not use cloud discovery")

    captured: dict[str, object] = {}

    @asynccontextmanager
    async def fake_get_client(**kwargs) -> AsyncIterator[object]:
        captured["get_client_kwargs"] = kwargs
        yield object()

    async def fake_get_active_project(client, project, context=None, headers=None):
        captured["validated_project"] = project
        return _project(str(project), id=99, external_id="env-project-id")

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fail_index)
    monkeypatch.setattr(project_context, "has_cloud_credentials", lambda _config: True)
    monkeypatch.setattr("basic_memory.mcp.async_client.get_client", fake_get_client)
    monkeypatch.setattr("basic_memory.mcp.async_client.is_factory_mode", lambda: False)
    monkeypatch.setattr("basic_memory.mcp.async_client._explicit_routing", lambda: False)
    monkeypatch.setattr("basic_memory.mcp.async_client._force_local_mode", lambda: False)
    monkeypatch.setattr(project_context, "get_active_project", fake_get_active_project)

    requested_uuid = "55555555-5555-5555-5555-555555555555"
    async with project_context.get_project_client(project_id=requested_uuid) as (_, active):
        assert active.name == "env-project"

    assert captured["get_client_kwargs"] == {}
    assert captured["validated_project"] == "env-project"


@pytest.mark.asyncio
async def test_get_project_client_with_cloud_project_id_routes_to_workspace_with_local_config(
    config_manager, monkeypatch
):
    """Cloud project_id routing falls through to the workspace index after a local miss."""
    import basic_memory.mcp.project_context as project_context
    from basic_memory.config import ProjectEntry
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        _build_workspace_project_index,
    )
    from fastmcp.exceptions import ToolError

    config = config_manager.load_config()
    config.projects["hermes-memory"] = ProjectEntry(
        path=str(config_manager.config_dir.parent / "hermes-memory")
    )
    config.cloud_api_key = "bmc_test123"
    config_manager.save_config(config)

    cloud_uuid = "22222222-2222-2222-2222-222222222222"
    personal = _workspace(
        tenant_id="personal-tenant",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )
    cloud_project = _project("main", id=2, external_id=cloud_uuid)
    index = _build_workspace_project_index(
        (personal,),
        (WorkspaceProjectEntry(workspace=personal, project=cloud_project),),
    )

    async def fake_index(context=None, force_refresh=False, workspace_scope=None):
        return index

    get_client_calls: list[dict[str, str | None]] = []
    validated_projects: list[str] = []

    @asynccontextmanager
    async def fake_get_client(project_name=None, workspace=None):
        get_client_calls.append({"project_name": project_name, "workspace": workspace})
        yield workspace or "local"

    async def fake_get_active_project(client, project, context=None, headers=None):
        validated_projects.append(project)
        # The local app does not know the cloud project; its own workspace does.
        if client == "local":
            raise ToolError("project not found")
        return cloud_project

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fake_index)
    monkeypatch.setattr(project_context, "has_cloud_credentials", lambda _config: True)
    monkeypatch.setattr("basic_memory.mcp.async_client.get_client", fake_get_client)
    monkeypatch.setattr("basic_memory.mcp.async_client.is_factory_mode", lambda: False)
    monkeypatch.setattr("basic_memory.mcp.async_client._explicit_routing", lambda: False)
    monkeypatch.setattr("basic_memory.mcp.async_client._force_local_mode", lambda: False)
    monkeypatch.setattr(project_context, "get_active_project", fake_get_active_project)

    async with project_context.get_project_client(project_id=cloud_uuid) as (_, active):
        assert active.external_id == cloud_uuid

    assert get_client_calls == [
        {"project_name": None, "workspace": None},
        {"project_name": None, "workspace": "personal-tenant"},
    ]
    # The entry discovery returned already carries the project, so the workspace
    # route does not pay a `QUERY /v2/projects/resolve` to re-ask for it (#2251).
    assert validated_projects == [cloud_uuid]


@pytest.mark.asyncio
async def test_get_project_client_clears_stale_cached_project_for_workspace_route(
    config_manager, monkeypatch
):
    """Workspace routes must not reuse a same-name project with a different UUID."""
    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.project_context import WorkspaceProjectEntry
    from basic_memory.schemas.project_info import ProjectItem

    config = config_manager.load_config()
    config.cloud_api_key = "bmc_test123"
    config_manager.save_config(config)

    personal = _workspace(
        tenant_id="personal-tenant",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )
    expected_uuid = "22222222-2222-2222-2222-222222222222"
    expected_project = _project("main", id=2, external_id=expected_uuid)
    stale_project = ProjectItem(
        id=99,
        external_id="33333333-3333-3333-3333-333333333333",
        name="main",
        path="/tmp/stale-main",
        is_default=False,
    )
    context = ContextState()
    await context.set_state("active_workspace", personal.model_dump())
    await context.set_state("active_project", stale_project.model_dump())

    async def fake_resolve_workspace_project_identifier(project_name, context=None):
        assert project_name == "personal/main"
        return WorkspaceProjectEntry(workspace=personal, project=expected_project)

    @asynccontextmanager
    async def fake_get_client(project_name=None, workspace=None):
        assert project_name is None
        assert workspace == "personal-tenant"
        yield object()

    class FakeResponse:
        def json(self):
            return {
                "external_id": expected_uuid,
                "project_id": expected_project.id,
                "name": expected_project.name,
                "permalink": expected_project.permalink,
                "path": expected_project.path,
                "is_active": True,
                "is_default": False,
                "resolution_method": "permalink",
            }

    calls = {"count": 0}

    async def fake_call_query(*args, **kwargs):
        calls["count"] += 1
        return FakeResponse()

    monkeypatch.setattr(
        project_context,
        "resolve_workspace_project_identifier",
        fake_resolve_workspace_project_identifier,
    )
    monkeypatch.setattr(project_context, "has_cloud_credentials", lambda _config: True)
    monkeypatch.setattr("basic_memory.mcp.async_client.get_client", fake_get_client)
    monkeypatch.setattr("basic_memory.mcp.async_client.is_factory_mode", lambda: False)
    monkeypatch.setattr("basic_memory.mcp.async_client._explicit_routing", lambda: False)
    monkeypatch.setattr("basic_memory.mcp.async_client._force_local_mode", lambda: False)
    monkeypatch.setattr("basic_memory.mcp.api_calls.call_query", fake_call_query)

    async with project_context.get_project_client(
        project="personal/main",
        context=ctx(context),
    ) as (_, active):
        assert active.external_id == expected_uuid

    cached_project = await context.get_state("active_project")
    assert isinstance(cached_project, dict)
    assert cached_project["external_id"] == expected_uuid
    # The stale cached project is replaced by the entry's own, and no resolve
    # round-trip is spent asking the API for a project discovery just returned.
    assert calls["count"] == 0


@pytest.mark.asyncio
async def test_get_project_client_prefers_project_id_over_project_name(monkeypatch):
    """When both project and project_id are passed, the UUID takes precedence."""
    import basic_memory.mcp.project_context as project_context

    # Capture which identifier flows into resolution, then short-circuit before
    # the rest of the routing chain runs (avoids real network calls).
    captured: dict[str, str | None] = {}
    sentinel = RuntimeError("stop after resolution")

    async def fake_resolve(project=None, *, context=None):
        captured["project"] = project
        raise sentinel

    monkeypatch.setattr(project_context, "resolve_project_parameter", fake_resolve)

    canonical_uuid = "44444444-4444-4444-4444-444444444444"
    with pytest.raises(RuntimeError, match="stop after resolution"):
        async with project_context.get_project_client(
            project="ambiguous-name",
            project_id=canonical_uuid,
        ):
            pass

    assert captured["project"] == canonical_uuid


@pytest.mark.asyncio
async def test_resolve_project_parameter_uses_cached_active_project_before_api_default_lookup(
    config_manager, monkeypatch
):
    from basic_memory.mcp.project_context import resolve_project_parameter
    from basic_memory.schemas.project_info import ProjectItem

    config = config_manager.load_config()
    config.default_project = None
    config_manager.save_config(config)

    context = ContextState()
    cached_project = ProjectItem(
        id=1,
        external_id="11111111-1111-1111-1111-111111111111",
        name="Cached Project",
        path="/tmp/cached-project",
        is_default=True,
    )
    await context.set_state("active_project", cached_project.model_dump())

    async def fail_if_called():  # pragma: no cover
        raise AssertionError("Default project API lookup should not run when project is cached")

    monkeypatch.setattr(
        "basic_memory.mcp.project_context._resolve_default_project_from_api",
        fail_if_called,
    )

    resolved = await resolve_project_parameter(project=None, context=ctx(context))
    assert resolved == cached_project.name


@pytest.mark.asyncio
async def test_resolve_project_parameter_caches_api_default_project_name(
    config_manager, monkeypatch
):
    from basic_memory.mcp.project_context import resolve_project_parameter

    config = config_manager.load_config()
    config.default_project = None
    config_manager.save_config(config)

    context = ContextState()
    api_calls = {"count": 0}

    async def fake_default_lookup():
        api_calls["count"] += 1
        return "cloud-default"

    monkeypatch.setattr(
        "basic_memory.mcp.project_context._resolve_default_project_from_api",
        fake_default_lookup,
    )

    first = await resolve_project_parameter(project=None, context=ctx(context))
    second = await resolve_project_parameter(project=None, context=ctx(context))

    assert first == "cloud-default"
    assert second == "cloud-default"
    assert api_calls["count"] == 1


@pytest.mark.asyncio
async def test_get_active_project_uses_cached_project_before_resolution(monkeypatch):
    from basic_memory.mcp.project_context import get_active_project
    from basic_memory.schemas.project_info import ProjectItem

    context = ContextState()
    cached_project = ProjectItem(
        id=1,
        external_id="11111111-1111-1111-1111-111111111111",
        name="Cached Project",
        path="/tmp/cached-project",
        is_default=True,
    )
    await context.set_state("active_project", cached_project.model_dump())

    async def fail_if_called(*args, **kwargs):  # pragma: no cover
        raise AssertionError("Project resolution should not run when cache matches")

    monkeypatch.setattr(
        "basic_memory.mcp.project_context.resolve_project_parameter",
        fail_if_called,
    )

    resolved = await get_active_project(client=cast(Any, None), context=ctx(context))
    assert resolved == cached_project


@pytest.mark.asyncio
async def test_get_active_project_uses_cached_project_for_explicit_permalink(monkeypatch):
    from basic_memory.mcp.project_context import get_active_project
    from basic_memory.schemas.project_info import ProjectItem

    context = ContextState()
    cached_project = ProjectItem(
        id=1,
        external_id="11111111-1111-1111-1111-111111111111",
        name="My Research",
        path="/tmp/my-research",
        is_default=False,
    )
    await context.set_state("active_project", cached_project.model_dump())

    async def fail_if_called(*args, **kwargs):  # pragma: no cover
        raise AssertionError(
            "Project resolution should not run when explicit project matches cache"
        )

    monkeypatch.setattr(
        "basic_memory.mcp.project_context.resolve_project_parameter",
        fail_if_called,
    )

    resolved = await get_active_project(
        client=cast(Any, None), project="my-research", context=ctx(context)
    )
    assert resolved == cached_project


@pytest.mark.asyncio
async def test_resolve_project_and_path_uses_cached_project_for_memory_url_prefix(
    config_manager, monkeypatch
):
    from basic_memory.mcp.project_context import resolve_project_and_path
    from basic_memory.schemas.project_info import ProjectItem

    config = config_manager.load_config()
    config.permalinks_include_project = False
    config_manager.save_config(config)

    context = ContextState()
    cached_project = ProjectItem(
        id=1,
        external_id="11111111-1111-1111-1111-111111111111",
        name="My Research",
        path="/tmp/my-research",
        is_default=False,
    )
    await context.set_state("active_project", cached_project.model_dump())

    async def fail_if_called(*args, **kwargs):  # pragma: no cover
        raise AssertionError("Project resolve API should not run when memory URL matches cache")

    async def fake_resolve_project_parameter(project=None, **kwargs):
        return cached_project.name if project else cached_project.name

    monkeypatch.setattr("basic_memory.mcp.api_calls.call_query", fail_if_called)
    monkeypatch.setattr(
        "basic_memory.mcp.project_context.resolve_project_parameter",
        fake_resolve_project_parameter,
    )

    active_project, resolved_path, is_memory_url = await resolve_project_and_path(
        client=cast(Any, None),
        identifier="memory://my-research/notes/roadmap.md",
        context=ctx(context),
    )

    assert active_project == cached_project
    assert resolved_path == "notes/roadmap.md"
    assert is_memory_url is True


@pytest.mark.asyncio
async def test_resolve_project_and_path_keeps_workspace_qualified_canonical_path(
    config_manager,
    monkeypatch,
):
    from fastmcp.exceptions import ToolError

    from basic_memory.mcp.project_context import resolve_project_and_path
    from basic_memory.schemas.project_info import ProjectItem

    config = config_manager.load_config()
    config.permalinks_include_project = True
    config_manager.save_config(config)

    context = ContextState()
    cached_project = ProjectItem(
        id=1,
        external_id="11111111-1111-1111-1111-111111111111",
        name="main",
        path="/tmp/main",
        is_default=False,
    )
    team_workspace = _workspace(
        tenant_id="team-tenant",
        workspace_type="organization",
        slug="team-paul",
        name="Team Paul",
        role="editor",
    )
    await context.set_state("active_project", cached_project.model_dump())
    await context.set_state("active_workspace", team_workspace.model_dump())

    async def fake_call_query(*args, **kwargs):
        raise ToolError("project not found")

    monkeypatch.setattr("basic_memory.mcp.api_calls.call_query", fake_call_query)

    active_project, resolved_path, is_memory_url = await resolve_project_and_path(
        client=cast(Any, None),
        identifier="memory://team-paul/main/notes/foo",
        context=ctx(context),
    )

    assert active_project == cached_project
    assert resolved_path == "team-paul/main/notes/foo"
    assert is_memory_url is True


@pytest.mark.asyncio
async def test_resolve_project_and_path_preserves_personal_workspace_prefix(
    config_manager,
    monkeypatch,
):
    from fastmcp.exceptions import ToolError

    from basic_memory.mcp.project_context import resolve_project_and_path
    from basic_memory.schemas.project_info import ProjectItem

    config = config_manager.load_config()
    config.permalinks_include_project = True
    config_manager.save_config(config)

    context = ContextState()
    cached_project = ProjectItem(
        id=1,
        external_id="11111111-1111-1111-1111-111111111111",
        name="main",
        path="/tmp/main",
        is_default=False,
    )
    personal_workspace = _workspace(
        tenant_id="personal-tenant",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )
    await context.set_state("active_project", cached_project.model_dump())
    await context.set_state("active_workspace", personal_workspace.model_dump())

    async def fake_call_query(*args, **kwargs):
        raise ToolError("project not found")

    monkeypatch.setattr("basic_memory.mcp.api_calls.call_query", fake_call_query)

    active_project, resolved_path, is_memory_url = await resolve_project_and_path(
        client=cast(Any, None),
        identifier="memory://personal/main/notes/foo",
        context=ctx(context),
    )

    assert active_project == cached_project
    assert resolved_path == "personal/main/notes/foo"
    assert is_memory_url is True


@pytest.mark.asyncio
async def test_resolve_project_and_path_preserves_existing_project_prefixed_memory_url(
    config_manager,
):
    from basic_memory.mcp.project_context import resolve_project_and_path
    from basic_memory.schemas.project_info import ProjectItem

    config = config_manager.load_config()
    config.permalinks_include_project = True
    config_manager.save_config(config)

    context = ContextState()
    cached_project = ProjectItem(
        id=1,
        external_id="11111111-1111-1111-1111-111111111111",
        name="main",
        path="/tmp/main",
        is_default=False,
    )
    await context.set_state("active_project", cached_project.model_dump())

    active_project, resolved_path, is_memory_url = await resolve_project_and_path(
        client=cast(Any, None),
        identifier="memory://main/notes/foo",
        context=ctx(context),
    )

    assert active_project == cached_project
    assert resolved_path == "main/notes/foo"
    assert is_memory_url is True


@pytest.mark.asyncio
async def test_resolve_project_and_path_uses_cached_workspace_for_active_route(
    config_manager,
    monkeypatch,
):
    from fastmcp.exceptions import ToolError

    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.project_context import resolve_project_and_path
    from basic_memory.schemas.project_info import ProjectItem

    config = config_manager.load_config()
    config.permalinks_include_project = True
    config_manager.save_config(config)

    context = ContextState()
    cached_project = ProjectItem(
        id=1,
        external_id="11111111-1111-1111-1111-111111111111",
        name="main",
        path="/tmp/main",
        is_default=False,
    )
    team_workspace = _workspace(
        tenant_id="team-tenant",
        workspace_type="organization",
        slug="team-paul",
        name="Team Paul",
        role="editor",
    )
    await context.set_state("active_project", cached_project.model_dump())
    await context.set_state("active_workspace", team_workspace.model_dump())

    async def fake_call_query(*args, **kwargs):
        raise ToolError("project not found")

    async def fake_get_active_project(*args, **kwargs):
        return cached_project

    monkeypatch.setattr("basic_memory.mcp.api_calls.call_query", fake_call_query)
    monkeypatch.setattr(project_context, "get_active_project", fake_get_active_project)

    active_project, resolved_path, is_memory_url = await resolve_project_and_path(
        client=cast(Any, None),
        identifier="memory://notes/foo",
        project="main",
        context=ctx(context),
    )

    assert active_project == cached_project
    assert resolved_path == "team-paul/main/notes/foo"
    assert is_memory_url is True

    active_project, resolved_path, is_memory_url = await resolve_project_and_path(
        client=cast(Any, None),
        identifier="memory://main",
        project="main",
        context=ctx(context),
    )

    assert active_project == cached_project
    assert resolved_path == "team-paul/main"
    assert is_memory_url is True


@pytest.mark.asyncio
async def test_resolve_project_and_path_uses_workspace_context_for_project_root(
    config_manager,
    monkeypatch,
):
    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.project_context import resolve_project_and_path
    from basic_memory.schemas.project_info import ProjectItem
    from basic_memory.workspace_context import workspace_permalink_context

    config = config_manager.load_config()
    config.permalinks_include_project = True
    config_manager.save_config(config)

    active = ProjectItem(
        id=1,
        external_id="11111111-1111-1111-1111-111111111111",
        name="main",
        path="/tmp/main",
        is_default=False,
    )

    async def fake_get_active_project(*args, **kwargs):
        return active

    monkeypatch.setattr(project_context, "get_active_project", fake_get_active_project)

    with workspace_permalink_context(workspace_slug="team-paul", workspace_type="organization"):
        active_project, resolved_path, is_memory_url = await resolve_project_and_path(
            client=cast(Any, None),
            identifier="memory://main",
            project="main",
            context=ctx(ContextState()),
        )

    assert active_project == active
    assert resolved_path == "team-paul/main"
    assert is_memory_url is True


@pytest.mark.asyncio
async def test_resolve_project_and_path_uses_cached_workspace_for_cached_project_prefix(
    config_manager,
    monkeypatch,
):
    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.project_context import resolve_project_and_path
    from basic_memory.schemas.project_info import ProjectItem

    config = config_manager.load_config()
    config.permalinks_include_project = True
    config_manager.save_config(config)

    context = ContextState()
    cached_project = ProjectItem(
        id=1,
        external_id="11111111-1111-1111-1111-111111111111",
        name="main",
        path="/tmp/main",
        is_default=False,
    )
    team_workspace = _workspace(
        tenant_id="team-tenant",
        workspace_type="organization",
        slug="team-paul",
        name="Team Paul",
        role="editor",
    )
    await context.set_state("active_project", cached_project.model_dump())
    await context.set_state("active_workspace", team_workspace.model_dump())

    async def fail_call_query(*args, **kwargs):  # pragma: no cover
        raise AssertionError("Cached project prefix should not call project resolve API")

    async def fake_resolve_project_parameter(project=None, **kwargs):
        return cached_project.name if project else cached_project.name

    monkeypatch.setattr("basic_memory.mcp.api_calls.call_query", fail_call_query)
    monkeypatch.setattr(
        project_context,
        "resolve_project_parameter",
        fake_resolve_project_parameter,
    )

    active_project, resolved_path, is_memory_url = await resolve_project_and_path(
        client=cast(Any, None),
        identifier="memory://main/notes/foo",
        context=ctx(context),
    )

    assert active_project == cached_project
    assert resolved_path == "team-paul/main/notes/foo"
    assert is_memory_url is True


@pytest.mark.asyncio
async def test_resolve_project_and_path_uses_cached_workspace_for_resolved_project_prefix(
    config_manager,
    monkeypatch,
):
    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.project_context import resolve_project_and_path

    config = config_manager.load_config()
    config.permalinks_include_project = True
    config_manager.save_config(config)

    context = ContextState()
    team_workspace = _workspace(
        tenant_id="team-tenant",
        workspace_type="organization",
        slug="team-paul",
        name="Team Paul",
        role="editor",
    )
    await context.set_state("active_workspace", team_workspace.model_dump())

    class FakeResponse:
        def json(self):
            return {
                "external_id": "22222222-2222-2222-2222-222222222222",
                "project_id": 2,
                "name": "Research",
                "permalink": "research",
                "path": "/tmp/research",
                "is_active": True,
                "is_default": False,
                "resolution_method": "permalink",
            }

    async def fake_call_query(*args, **kwargs):
        return FakeResponse()

    async def fake_resolve_project_parameter(project=None, **kwargs):
        return "Research" if project else "Research"

    monkeypatch.setattr("basic_memory.mcp.api_calls.call_query", fake_call_query)
    monkeypatch.setattr(
        project_context,
        "resolve_project_parameter",
        fake_resolve_project_parameter,
    )

    active_project, resolved_path, is_memory_url = await resolve_project_and_path(
        client=cast(Any, None),
        identifier="memory://research/notes/foo",
        context=ctx(context),
    )

    assert active_project.name == "Research"
    assert resolved_path == "team-paul/research/notes/foo"
    assert is_memory_url is True


class TestDetectProjectFromUrlPrefix:
    """Test detect_project_from_url_prefix for URL-based project detection."""

    def test_detects_project_from_memory_url(self, config_manager):
        from basic_memory.mcp.project_context import detect_project_from_url_prefix

        config = config_manager.load_config()
        # The config has "test-project" from the conftest fixture
        result = detect_project_from_url_prefix("memory://test-project/some-note", config)
        assert result == "test-project"

    def test_detects_project_from_plain_path(self, config_manager):
        from basic_memory.mcp.project_context import detect_project_from_url_prefix

        config = config_manager.load_config()
        result = detect_project_from_url_prefix("test-project/some-note", config)
        assert result == "test-project"

    def test_returns_none_for_unknown_prefix(self, config_manager):
        from basic_memory.mcp.project_context import detect_project_from_url_prefix

        config = config_manager.load_config()
        result = detect_project_from_url_prefix("memory://unknown-project/note", config)
        assert result is None

    def test_returns_none_for_no_slash(self, config_manager):
        from basic_memory.mcp.project_context import detect_project_from_url_prefix

        config = config_manager.load_config()
        result = detect_project_from_url_prefix("memory://single-segment", config)
        assert result is None

    def test_returns_none_for_wildcard_prefix(self, config_manager):
        from basic_memory.mcp.project_context import detect_project_from_url_prefix

        config = config_manager.load_config()
        result = detect_project_from_url_prefix("memory://*/notes", config)
        assert result is None

    def test_matches_case_insensitive_via_permalink(self, config_manager):
        from basic_memory.mcp.project_context import detect_project_from_url_prefix
        from basic_memory.config import ProjectEntry

        config = config_manager.load_config()
        (config_manager.config_dir.parent / "My Research").mkdir(parents=True, exist_ok=True)
        config.projects["My Research"] = ProjectEntry(
            path=str(config_manager.config_dir.parent / "My Research")
        )
        config_manager.save_config(config)

        result = detect_project_from_url_prefix("memory://my-research/notes", config)
        assert result == "My Research"


@pytest.mark.asyncio
async def test_detect_project_from_memory_url_prefix_ignores_plain_paths(monkeypatch):
    import basic_memory.mcp.project_context as project_context
    from basic_memory.config import BasicMemoryConfig
    from basic_memory.mcp.project_context import detect_project_from_memory_url_prefix

    async def fail_if_called(context=None):  # pragma: no cover
        raise AssertionError("Plain paths must not trigger workspace discovery")

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fail_if_called)

    resolved = await detect_project_from_memory_url_prefix(
        "team-paul/main/notes/foo",
        BasicMemoryConfig(projects={}),
    )

    assert resolved is None


class TestGetProjectClientRoutingOrder:
    """Test that get_project_client respects explicit routing before workspace resolution."""

    @pytest.mark.asyncio
    async def test_local_flag_skips_workspace_resolution(self, config_manager, monkeypatch):
        """--local flag should never trigger workspace resolution, even for cloud projects."""
        import httpx

        import basic_memory.mcp.project_context as project_context
        from basic_memory.mcp.project_context import get_project_client
        from basic_memory.config import ProjectEntry, ProjectMode

        config = config_manager.load_config()
        config.projects["cloud-proj"] = ProjectEntry(
            path=str(config_manager.config_dir.parent / "cloud-proj"),
            mode=ProjectMode.CLOUD,
        )
        config_manager.save_config(config)

        # Set explicit local routing
        monkeypatch.setenv("BASIC_MEMORY_EXPLICIT_ROUTING", "true")
        monkeypatch.setenv("BASIC_MEMORY_FORCE_LOCAL", "true")
        monkeypatch.delenv("BASIC_MEMORY_FORCE_CLOUD", raising=False)

        # Any workspace lookup is the failure being guarded against.
        async def fail_on_workspace_lookup(*args, **kwargs):
            raise AssertionError("--local must not resolve workspaces")

        monkeypatch.setattr(project_context, "get_available_workspaces", fail_on_workspace_lookup)

        # This entry is the legacy cloud-with-local-path shape, so the local ASGI
        # client seeds it into the database (#1334) and validation succeeds on the
        # local route; any workspace lookup would have tripped the guard above.
        async with get_project_client(project="cloud-proj") as (client, active_project):
            assert isinstance(client._transport, httpx.ASGITransport)  # pyright: ignore[reportPrivateUsage]
            assert active_project.name == "cloud-proj"

    @pytest.mark.asyncio
    async def test_project_source_label_resolves_to_the_named_project(
        self, config_manager, monkeypatch
    ):
        """A project pasted from bm_project_list ('cloud-proj (local)') still routes to it.

        The label is display metadata, not part of the name, and the config lookup
        happens before any routing decision.
        """
        import httpx

        import basic_memory.mcp.project_context as project_context
        from basic_memory.mcp.project_context import get_project_client
        from basic_memory.config import ProjectEntry, ProjectMode

        config = config_manager.load_config()
        config.projects["cloud-proj"] = ProjectEntry(
            path=str(config_manager.config_dir.parent / "cloud-proj"),
            mode=ProjectMode.CLOUD,
        )
        config_manager.save_config(config)

        monkeypatch.setenv("BASIC_MEMORY_EXPLICIT_ROUTING", "true")
        monkeypatch.setenv("BASIC_MEMORY_FORCE_LOCAL", "true")
        monkeypatch.delenv("BASIC_MEMORY_FORCE_CLOUD", raising=False)

        async def fail_on_workspace_lookup(*args, **kwargs):
            raise AssertionError("--local must not resolve workspaces")

        monkeypatch.setattr(project_context, "get_available_workspaces", fail_on_workspace_lookup)

        async with get_project_client(project="cloud-proj (local)") as (client, active_project):
            assert isinstance(client._transport, httpx.ASGITransport)  # pyright: ignore[reportPrivateUsage]
            assert active_project.name == "cloud-proj"

    @pytest.mark.asyncio
    async def test_local_route_clears_stale_cached_workspace(self, config_manager, monkeypatch):
        """A previous cloud workspace must not decorate later local memory URLs."""
        from contextlib import asynccontextmanager

        from fastmcp.exceptions import ToolError

        import basic_memory.mcp.project_context as project_context
        from basic_memory.config import ProjectEntry
        from basic_memory.mcp.project_context import get_project_client, resolve_project_and_path
        from basic_memory.schemas.project_info import ProjectItem
        from basic_memory.workspace_context import current_workspace_permalink_context

        config = config_manager.load_config()
        config.permalinks_include_project = True
        config.projects["local-proj"] = ProjectEntry(
            path=str(config_manager.config_dir.parent / "local-proj")
        )
        config_manager.save_config(config)

        context = ContextState()
        stale_workspace = _workspace(
            tenant_id="team-tenant",
            workspace_type="organization",
            slug="team-paul",
            name="Team Paul",
            role="editor",
        )
        await context.set_state("active_workspace", stale_workspace.model_dump())

        seen: dict[str, object] = {}
        active = ProjectItem(
            id=1,
            external_id="local-project-id",
            name="local-proj",
            path="/local-proj",
            is_default=False,
        )

        async def fail_ensure_workspace_project_index(context=None):  # pragma: no cover
            raise AssertionError("Local routing must not discover cloud workspaces")

        @asynccontextmanager
        async def fake_get_client(project_name=None, workspace=None):
            seen["project_name"] = project_name
            seen["workspace"] = workspace
            seen["permalink_context"] = current_workspace_permalink_context()
            yield object()

        async def fake_get_active_project(client, project_name, context=None, headers=None):
            assert project_name == "local-proj"
            return active

        async def fake_call_query(*args, **kwargs):
            raise ToolError("project not found")

        monkeypatch.setattr(
            project_context,
            "_ensure_workspace_project_index",
            fail_ensure_workspace_project_index,
        )
        monkeypatch.setattr("basic_memory.mcp.async_client.get_client", fake_get_client)
        monkeypatch.setattr(project_context, "get_active_project", fake_get_active_project)
        monkeypatch.setattr("basic_memory.mcp.api_calls.call_query", fake_call_query)

        async with get_project_client(
            project="local-proj",
            context=ctx(context),
        ) as (client, active_project):
            _, resolved_path, is_memory_url = await resolve_project_and_path(
                client=cast(Any, client),
                identifier="memory://notes/foo",
                project="local-proj",
                context=ctx(context),
            )

        assert active_project == active
        assert seen == {
            "project_name": "local-proj",
            "workspace": None,
            "permalink_context": None,
        }
        assert resolved_path == "local-proj/notes/foo"
        assert is_memory_url is True
        assert await context.get_state("active_workspace") is None

    @pytest.mark.asyncio
    async def test_cloud_project_uses_per_project_workspace_id(self, config_manager, monkeypatch):
        """Cloud project with workspace_id uses cached workspace permalink context."""
        from basic_memory.mcp.project_context import get_project_client
        from basic_memory.config import ProjectEntry, ProjectMode
        from basic_memory.workspace_context import (
            WorkspacePermalinkContext,
            current_workspace_permalink_context,
        )

        config = config_manager.load_config()
        config.projects["cloud-proj"] = ProjectEntry(
            path=str(config_manager.config_dir.parent / "cloud-proj"),
            mode=ProjectMode.CLOUD,
            workspace_id="per-project-tenant-id",
        )
        config.cloud_api_key = "bmc_test123"
        config_manager.save_config(config)

        from basic_memory.schemas.project_info import ProjectItem

        seen: dict[str, object] = {}
        workspace = _workspace(
            tenant_id="per-project-tenant-id",
            workspace_type="organization",
            slug="team-paul",
            name="Team Paul",
            role="editor",
        )
        context = ContextState()
        await context.set_state("active_workspace", workspace.model_dump())

        async def fail_resolve_workspace_parameter(workspace=None, context=None):
            raise AssertionError(
                "Configured workspace_id should not prompt for workspace selection"
            )

        async def fail_ensure_workspace_project_index(context=None):  # pragma: no cover
            raise AssertionError("Configured workspace_id should not require workspace discovery")

        monkeypatch.setattr(
            "basic_memory.mcp.project_context.resolve_workspace_parameter",
            fail_resolve_workspace_parameter,
        )
        monkeypatch.setattr(
            "basic_memory.mcp.project_context._ensure_workspace_project_index",
            fail_ensure_workspace_project_index,
        )

        @asynccontextmanager
        async def fake_get_client(project_name=None, workspace=None):
            seen["project_name"] = project_name
            seen["workspace"] = workspace
            seen["permalink_context"] = current_workspace_permalink_context()
            yield object()

        async def fake_get_active_project(client, project_name, context=None, headers=None):
            return ProjectItem(
                id=1,
                external_id="cloud-project-id",
                name=project_name,
                path="/cloud-proj",
                is_default=False,
            )

        monkeypatch.setattr("basic_memory.mcp.async_client.get_client", fake_get_client)
        monkeypatch.setattr(
            "basic_memory.mcp.project_context.get_active_project",
            fake_get_active_project,
        )

        async with get_project_client(
            project="cloud-proj",
            context=ctx(context),
        ) as (_client, active_project):
            assert active_project.external_id == "cloud-project-id"

        assert seen["project_name"] == "cloud-proj"
        assert seen["workspace"] == "per-project-tenant-id"
        permalink_context = cast(WorkspacePermalinkContext | None, seen["permalink_context"])
        assert permalink_context is not None
        assert permalink_context.workspace_slug == "team-paul"
        assert permalink_context.workspace_type == "organization"

    @pytest.mark.asyncio
    async def test_cloud_project_workspace_id_uses_workspace_provider_for_permalink_context(
        self, config_manager, monkeypatch
    ):
        """Injected workspace metadata supplies slug/type without project index discovery."""
        from contextlib import asynccontextmanager

        import basic_memory.mcp.project_context as project_context
        from basic_memory.mcp.project_context import get_project_client
        from basic_memory.config import ProjectEntry, ProjectMode
        from basic_memory.schemas.project_info import ProjectItem
        from basic_memory.workspace_context import (
            WorkspacePermalinkContext,
            current_workspace_permalink_context,
        )

        config = config_manager.load_config()
        config.projects["cloud-proj"] = ProjectEntry(
            path=str(config_manager.config_dir.parent / "cloud-proj"),
            mode=ProjectMode.CLOUD,
            workspace_id="per-project-tenant-id",
        )
        config.cloud_api_key = "bmc_test123"
        config_manager.save_config(config)

        workspace = _workspace(
            tenant_id="per-project-tenant-id",
            workspace_type="organization",
            slug="team-paul",
            name="Team Paul",
            role="editor",
        )

        async def fake_workspace_provider():
            return [workspace]

        async def fail_ensure_workspace_project_index(context=None):  # pragma: no cover
            raise AssertionError("Configured workspace_id should not require project discovery")

        monkeypatch.setattr(project_context, "_workspace_provider", fake_workspace_provider)
        monkeypatch.setattr(
            project_context,
            "_ensure_workspace_project_index",
            fail_ensure_workspace_project_index,
        )

        seen: dict[str, object] = {}

        @asynccontextmanager
        async def fake_get_client(project_name=None, workspace=None):
            seen["project_name"] = project_name
            seen["workspace"] = workspace
            seen["permalink_context"] = current_workspace_permalink_context()
            yield object()

        async def fake_get_active_project(client, project_name, context=None, headers=None):
            return ProjectItem(
                id=1,
                external_id="cloud-project-id",
                name=project_name,
                path="/cloud-proj",
                is_default=False,
            )

        monkeypatch.setattr("basic_memory.mcp.async_client.get_client", fake_get_client)
        monkeypatch.setattr(project_context, "get_active_project", fake_get_active_project)

        async with get_project_client(project="cloud-proj") as (_client, active_project):
            assert active_project.external_id == "cloud-project-id"

        assert seen["project_name"] == "cloud-proj"
        assert seen["workspace"] == "per-project-tenant-id"
        permalink_context = cast(WorkspacePermalinkContext | None, seen["permalink_context"])
        assert permalink_context is not None
        assert permalink_context.workspace_slug == "team-paul"
        assert permalink_context.workspace_type == "organization"

    @pytest.mark.asyncio
    async def test_cloud_project_workspace_id_uses_cached_available_workspaces_for_permalink_context(
        self, config_manager, monkeypatch
    ):
        """Cached workspace metadata supplies slug/type before the provider is consulted."""
        from contextlib import asynccontextmanager

        import basic_memory.mcp.project_context as project_context
        from basic_memory.mcp.project_context import get_project_client
        from basic_memory.config import ProjectEntry, ProjectMode
        from basic_memory.schemas.project_info import ProjectItem
        from basic_memory.workspace_context import (
            WorkspacePermalinkContext,
            current_workspace_permalink_context,
        )

        config = config_manager.load_config()
        config.projects["cloud-proj"] = ProjectEntry(
            path=str(config_manager.config_dir.parent / "cloud-proj"),
            mode=ProjectMode.CLOUD,
            workspace_id="per-project-tenant-id",
        )
        config.cloud_api_key = "bmc_test123"
        config_manager.save_config(config)

        workspace = _workspace(
            tenant_id="per-project-tenant-id",
            workspace_type="organization",
            slug="team-paul",
            name="Team Paul",
            role="editor",
        )
        context = ContextState()
        await context.set_state("available_workspaces", ["ignored", workspace.model_dump()])

        async def fail_workspace_provider():  # pragma: no cover
            raise AssertionError("Cached workspace metadata should be used before provider")

        async def fail_ensure_workspace_project_index(context=None):  # pragma: no cover
            raise AssertionError("Configured workspace_id should not require project discovery")

        monkeypatch.setattr(project_context, "_workspace_provider", fail_workspace_provider)
        monkeypatch.setattr(
            project_context,
            "_ensure_workspace_project_index",
            fail_ensure_workspace_project_index,
        )

        seen: dict[str, object] = {}

        @asynccontextmanager
        async def fake_get_client(project_name=None, workspace=None):
            seen["project_name"] = project_name
            seen["workspace"] = workspace
            seen["permalink_context"] = current_workspace_permalink_context()
            yield object()

        async def fake_get_active_project(client, project_name, context=None, headers=None):
            return ProjectItem(
                id=1,
                external_id="cloud-project-id",
                name=project_name,
                path="/cloud-proj",
                is_default=False,
            )

        monkeypatch.setattr("basic_memory.mcp.async_client.get_client", fake_get_client)
        monkeypatch.setattr(project_context, "get_active_project", fake_get_active_project)

        async with get_project_client(
            project="cloud-proj",
            context=ctx(context),
        ) as (_client, active_project):
            assert active_project.external_id == "cloud-project-id"

        assert seen["project_name"] == "cloud-proj"
        assert seen["workspace"] == "per-project-tenant-id"
        permalink_context = cast(WorkspacePermalinkContext | None, seen["permalink_context"])
        assert permalink_context is not None
        assert permalink_context.workspace_slug == "team-paul"
        assert permalink_context.workspace_type == "organization"

    @pytest.mark.asyncio
    async def test_cloud_project_workspace_id_errors_when_provider_omits_workspace(
        self, config_manager, monkeypatch
    ):
        """Provider metadata must include the configured tenant before slug/type forwarding."""
        import basic_memory.mcp.project_context as project_context
        from basic_memory.mcp.project_context import get_project_client
        from basic_memory.config import ProjectEntry, ProjectMode

        config = config_manager.load_config()
        config.projects["cloud-proj"] = ProjectEntry(
            path=str(config_manager.config_dir.parent / "cloud-proj"),
            mode=ProjectMode.CLOUD,
            workspace_id="per-project-tenant-id",
        )
        config.cloud_api_key = "bmc_test123"
        config_manager.save_config(config)

        async def fake_workspace_provider():
            return [
                _workspace(
                    tenant_id="other-tenant-id",
                    workspace_type="organization",
                    slug="other-team",
                    name="Other Team",
                    role="editor",
                )
            ]

        async def fail_ensure_workspace_project_index(context=None):  # pragma: no cover
            raise AssertionError("Configured workspace_id should not require project discovery")

        monkeypatch.setattr(project_context, "_workspace_provider", fake_workspace_provider)
        monkeypatch.setattr(
            project_context,
            "_ensure_workspace_project_index",
            fail_ensure_workspace_project_index,
        )

        with pytest.raises(
            ValueError,
            match="Configured workspace_id 'per-project-tenant-id' was not returned",
        ):
            async with get_project_client(project="cloud-proj"):
                pass

    @pytest.mark.asyncio
    async def test_cloud_project_workspace_id_routes_without_discovery(
        self, config_manager, monkeypatch
    ):
        """Configured workspace_id should route even when workspace metadata is unavailable."""
        from contextlib import asynccontextmanager

        import basic_memory.mcp.project_context as project_context
        from basic_memory.mcp.project_context import get_project_client
        from basic_memory.config import ProjectEntry, ProjectMode
        from basic_memory.schemas.project_info import ProjectItem
        from basic_memory.workspace_context import current_workspace_permalink_context

        config = config_manager.load_config()
        config.projects["cloud-proj"] = ProjectEntry(
            path=str(config_manager.config_dir.parent / "cloud-proj"),
            mode=ProjectMode.CLOUD,
            workspace_id="per-project-tenant-id",
        )
        config.cloud_api_key = "bmc_test123"
        config_manager.save_config(config)

        async def fail_ensure_workspace_project_index(context=None):  # pragma: no cover
            raise AssertionError("Configured workspace_id should not require workspace discovery")

        monkeypatch.setattr(
            project_context,
            "_ensure_workspace_project_index",
            fail_ensure_workspace_project_index,
        )

        seen: dict[str, object] = {}

        @asynccontextmanager
        async def fake_get_client(project_name=None, workspace=None):
            seen["project_name"] = project_name
            seen["workspace"] = workspace
            seen["permalink_context"] = current_workspace_permalink_context()
            yield object()

        async def fake_get_active_project(client, project_name, context=None, headers=None):
            return ProjectItem(
                id=1,
                external_id="cloud-project-id",
                name=project_name,
                path="/cloud-proj",
                is_default=False,
            )

        monkeypatch.setattr("basic_memory.mcp.async_client.get_client", fake_get_client)
        monkeypatch.setattr(
            project_context,
            "get_active_project",
            fake_get_active_project,
        )

        async with get_project_client(project="cloud-proj") as (_client, active_project):
            assert active_project.external_id == "cloud-project-id"

        assert seen["project_name"] == "cloud-proj"
        assert seen["workspace"] == "per-project-tenant-id"
        assert seen["permalink_context"] is None

    @pytest.mark.asyncio
    async def test_cloud_project_workspace_id_clears_stale_cached_workspace(
        self, config_manager, monkeypatch
    ):
        """Configured workspace_id must not reuse slug/type from another tenant."""
        from contextlib import asynccontextmanager

        import basic_memory.mcp.project_context as project_context
        from basic_memory.mcp.project_context import get_project_client
        from basic_memory.config import ProjectEntry, ProjectMode
        from basic_memory.schemas.project_info import ProjectItem
        from basic_memory.workspace_context import current_workspace_permalink_context

        config = config_manager.load_config()
        config.projects["cloud-proj"] = ProjectEntry(
            path=str(config_manager.config_dir.parent / "cloud-proj"),
            mode=ProjectMode.CLOUD,
            workspace_id="per-project-tenant-id",
        )
        config.cloud_api_key = "bmc_test123"
        config_manager.save_config(config)

        context = ContextState()
        stale_workspace = _workspace(
            tenant_id="other-tenant-id",
            workspace_type="organization",
            slug="other-team",
            name="Other Team",
            role="editor",
        )
        await context.set_state("active_workspace", stale_workspace.model_dump())

        async def fail_ensure_workspace_project_index(context=None):  # pragma: no cover
            raise AssertionError("Configured workspace_id should not require workspace discovery")

        monkeypatch.setattr(
            project_context,
            "_ensure_workspace_project_index",
            fail_ensure_workspace_project_index,
        )

        seen: dict[str, object] = {}

        @asynccontextmanager
        async def fake_get_client(project_name=None, workspace=None):
            seen["workspace"] = workspace
            seen["permalink_context"] = current_workspace_permalink_context()
            yield object()

        async def fake_get_active_project(client, project_name, context=None, headers=None):
            return ProjectItem(
                id=1,
                external_id="cloud-project-id",
                name=project_name,
                path="/cloud-proj",
                is_default=False,
            )

        monkeypatch.setattr("basic_memory.mcp.async_client.get_client", fake_get_client)
        monkeypatch.setattr(project_context, "get_active_project", fake_get_active_project)

        async with get_project_client(
            project="cloud-proj",
            context=ctx(context),
        ) as (_client, active_project):
            assert active_project.external_id == "cloud-project-id"

        assert seen["workspace"] == "per-project-tenant-id"
        assert seen["permalink_context"] is None
        assert await context.get_state("active_workspace") is None

    @pytest.mark.asyncio
    async def test_cloud_project_uses_workspace_project_index(self, config_manager, monkeypatch):
        """Cloud project without workspace_id resolves its workspace from the project index."""
        from contextlib import asynccontextmanager

        from basic_memory.mcp.project_context import get_project_client
        from basic_memory.config import ProjectEntry, ProjectMode
        from basic_memory.schemas.project_info import ProjectItem

        config = config_manager.load_config()
        config.projects["cloud-proj"] = ProjectEntry(
            path=str(config_manager.config_dir.parent / "cloud-proj"),
            mode=ProjectMode.CLOUD,
        )
        config.cloud_api_key = "bmc_test123"
        config_manager.save_config(config)

        workspace = _workspace(
            tenant_id="acme-tenant",
            workspace_type="organization",
            slug="acme",
            name="Acme",
            role="editor",
        )
        project = _project("Cloud Proj", id=42, external_id="cloud-project-id")
        seen: dict[str, object] = {}

        async def fake_resolve_workspace_project_identifier(project_name, context=None):
            from basic_memory.mcp.project_context import WorkspaceProjectEntry

            assert project_name == "cloud-proj"
            return WorkspaceProjectEntry(workspace=workspace, project=project)

        @asynccontextmanager
        async def fake_get_client(project_name=None, workspace=None):
            seen["project_name"] = project_name
            seen["workspace"] = workspace
            yield object()

        async def fake_get_active_project(client, project_name, context=None, headers=None):
            assert project_name == "cloud-project-id"
            return ProjectItem(
                id=project.id,
                external_id=project.external_id,
                name=project.name,
                path=project.path,
                is_default=False,
            )

        monkeypatch.setattr(
            "basic_memory.mcp.project_context.resolve_workspace_project_identifier",
            fake_resolve_workspace_project_identifier,
        )
        monkeypatch.setattr("basic_memory.mcp.async_client.get_client", fake_get_client)
        monkeypatch.setattr(
            "basic_memory.mcp.project_context.get_active_project", fake_get_active_project
        )

        async with get_project_client(project="cloud-proj") as (_client, active_project):
            assert active_project.external_id == "cloud-project-id"

        assert seen == {"project_name": None, "workspace": "acme-tenant"}

    @pytest.mark.asyncio
    async def test_cloud_only_project_routes_to_cloud(self, config_manager, monkeypatch):
        """Project NOT in local config should route to cloud (not default to LOCAL).

        Cloud-only projects aren't registered in local config. The routing logic
        should detect this and resolve the owning workspace from the cloud index.
        """
        from contextlib import asynccontextmanager

        from basic_memory.mcp.project_context import get_project_client
        from basic_memory.schemas.project_info import ProjectItem

        config = config_manager.load_config()
        # Do NOT add "cloud-only-proj" to config.projects — it's cloud-only
        config.cloud_api_key = "bmc_test123"
        config_manager.save_config(config)

        workspace = _workspace(
            tenant_id="personal-tenant",
            workspace_type="personal",
            slug="personal",
            name="Personal",
            role="owner",
            is_default=True,
        )
        project = _project("Cloud Only Proj", id=5, external_id="cloud-only-id")
        seen: dict[str, object] = {}

        async def fake_resolve_workspace_project_identifier(project_name, context=None):
            from basic_memory.mcp.project_context import WorkspaceProjectEntry

            assert project_name == "cloud-only-proj"
            return WorkspaceProjectEntry(workspace=workspace, project=project)

        @asynccontextmanager
        async def fake_get_client(project_name=None, workspace=None):
            seen["project_name"] = project_name
            seen["workspace"] = workspace
            yield object()

        async def fake_get_active_project(client, project_name, context=None, headers=None):
            return ProjectItem(
                id=project.id,
                external_id=project.external_id,
                name=project.name,
                path=project.path,
                is_default=False,
            )

        monkeypatch.setattr(
            "basic_memory.mcp.project_context.resolve_workspace_project_identifier",
            fake_resolve_workspace_project_identifier,
        )
        monkeypatch.setattr("basic_memory.mcp.async_client.get_client", fake_get_client)
        monkeypatch.setattr(
            "basic_memory.mcp.project_context.get_active_project",
            fake_get_active_project,
        )

        async with get_project_client(project="cloud-only-proj") as (_client, active_project):
            assert active_project.external_id == "cloud-only-id"

        assert seen == {"project_name": None, "workspace": "personal-tenant"}

    @pytest.mark.asyncio
    async def test_factory_mode_uses_workspace_index_without_control_plane(
        self, config_manager, monkeypatch
    ):
        """Factory mode resolves workspace locally and avoids control-plane HTTP.

        The cloud MCP server calls set_client_factory() so that get_client() routes
        requests through TenantASGITransport. Workspace discovery comes from the
        injected provider/index path, not from the production control-plane API.
        """
        from contextlib import asynccontextmanager

        from basic_memory.mcp import async_client
        from basic_memory.mcp.project_context import get_project_client
        from basic_memory.config import ProjectEntry, ProjectMode
        from basic_memory.schemas.project_info import ProjectItem

        config = config_manager.load_config()
        config.projects["cloud-proj"] = ProjectEntry(
            path=str(config_manager.config_dir.parent / "cloud-proj"),
            mode=ProjectMode.CLOUD,
        )
        config_manager.save_config(config)

        workspace = _workspace(
            tenant_id="team-tenant",
            workspace_type="organization",
            slug="team",
            name="Team",
            role="editor",
        )
        project = _project("Cloud Proj", id=9, external_id="factory-project-id")

        # Set up a factory (simulates what cloud MCP server does)
        @asynccontextmanager
        async def fake_factory(workspace: Any = None) -> AsyncIterator[Any]:
            assert workspace == "team-tenant"
            yield object()

        original_factory = async_client._client_factory
        async_client.set_client_factory(fake_factory)

        async def fake_resolve_workspace_project_identifier(project_name, context=None):
            from basic_memory.mcp.project_context import WorkspaceProjectEntry

            assert project_name == "cloud-proj"
            return WorkspaceProjectEntry(workspace=workspace, project=project)

        async def fake_get_active_project(client, project_name, context=None, headers=None):
            assert project_name == "factory-project-id"
            return ProjectItem(
                id=project.id,
                external_id=project.external_id,
                name=project.name,
                path=project.path,
                is_default=False,
            )

        monkeypatch.setattr(
            "basic_memory.mcp.project_context.resolve_workspace_project_identifier",
            fake_resolve_workspace_project_identifier,
        )
        monkeypatch.setattr(
            "basic_memory.mcp.project_context.get_active_project",
            fake_get_active_project,
        )

        # Patch get_cloud_control_plane_client to fail if called
        @asynccontextmanager
        async def fail_control_plane() -> AsyncIterator[Any]:  # pragma: no cover
            raise AssertionError(
                "get_cloud_control_plane_client must not be called in factory mode"
            )
            yield

        monkeypatch.setattr(
            "basic_memory.mcp.async_client.get_cloud_control_plane_client",
            fail_control_plane,
        )

        try:
            async with get_project_client(project="cloud-proj") as (_client, active_project):
                assert active_project.external_id == "factory-project-id"
        finally:
            # Restore original factory to avoid polluting other tests
            async_client._client_factory = original_factory


@pytest.mark.asyncio
async def test_resolver_refreshes_index_on_miss(monkeypatch):
    """A stale index miss triggers one rebuild and the retry resolves (#956).

    Mirrors the field failure: a teammate (or the CLI) creates a project after
    the session index was built; project_id routing must find it without a
    session restart.
    """
    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        WorkspaceProjectLookupMiss,
        _build_workspace_project_index,
        resolve_workspace_project_identifier,
    )

    team = _workspace(
        tenant_id="team-tenant",
        workspace_type="organization",
        slug="team",
        name="Team",
        role="owner",
        is_default=True,
    )
    old_entry = WorkspaceProjectEntry(
        workspace=team,
        project=_project("Existing", id=1, external_id="11111111-1111-4111-8111-111111111111"),
    )
    new_entry = WorkspaceProjectEntry(
        workspace=team,
        project=_project("Manual", id=2, external_id="22222222-2222-4222-8222-222222222222"),
    )
    stale = _build_workspace_project_index((team,), (old_entry,))
    fresh = _build_workspace_project_index((team,), (old_entry, new_entry))

    calls = []

    async def fake_index(context=None, force_refresh=False, workspace_scope=None):
        calls.append(force_refresh)
        return fresh if force_refresh else stale

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", fake_index)

    # By external_id (the project_id routing path that failed in the field)
    resolved = await resolve_workspace_project_identifier("22222222-2222-4222-8222-222222222222")
    assert resolved.project.permalink == "manual"
    assert calls == [False, True]

    # By name, same refresh-and-retry
    calls.clear()
    resolved = await resolve_workspace_project_identifier("manual")
    assert resolved.project.permalink == "manual"
    assert calls == [False, True]

    # A project absent from the fresh index too: exactly one refresh, then the
    # authoritative miss propagates
    calls.clear()
    with pytest.raises(WorkspaceProjectLookupMiss):
        await resolve_workspace_project_identifier("never-existed")
    assert calls == [False, True]

    # A hit on the cached index never triggers a rebuild
    calls.clear()
    resolved = await resolve_workspace_project_identifier("existing")
    assert resolved.project.permalink == "existing"
    assert calls == [False]


@pytest.mark.asyncio
async def test_resolve_project_and_path_keeps_patterns_project_qualified(
    config_manager,
    monkeypatch,
):
    """Glob patterns are qualified with the project prefix only, never the workspace (#957).

    The search index stores project-qualified permalinks (manual/man3/...), so a
    workspace-qualified pattern (<ws>/manual/man3*) can never match anything.
    Direct URLs keep workspace qualification (the link resolver handles them);
    patterns have no resolver fallback and must match the index form.
    """
    from fastmcp.exceptions import ToolError

    from basic_memory.mcp.project_context import resolve_project_and_path
    from basic_memory.schemas.project_info import ProjectItem

    config = config_manager.load_config()
    config.permalinks_include_project = True
    config_manager.save_config(config)

    context = ContextState()
    cached_project = ProjectItem(
        id=1,
        external_id="11111111-1111-1111-1111-111111111111",
        name="manual",
        path="/tmp/manual",
        is_default=False,
    )
    team_workspace = _workspace(
        tenant_id="team-tenant",
        workspace_type="organization",
        slug="team-paul",
        name="Team Paul",
        role="editor",
    )
    await context.set_state("active_project", cached_project.model_dump())
    await context.set_state("active_workspace", team_workspace.model_dump())

    async def fake_call_query(*args, **kwargs):
        raise ToolError("project not found")

    monkeypatch.setattr("basic_memory.mcp.api_calls.call_query", fake_call_query)

    # Bare pattern: project prefix only — no workspace slug
    _, resolved_path, _ = await resolve_project_and_path(
        client=cast(Any, None),
        identifier="memory://man3/*",
        context=ctx(context),
    )
    assert resolved_path == "manual/man3/*"

    # Workspace-qualified pattern URL: workspace stripped down to index form
    _, resolved_path, _ = await resolve_project_and_path(
        client=cast(Any, None),
        identifier="memory://team-paul/manual/man3/*",
        context=ctx(context),
    )
    assert resolved_path == "manual/man3/*"

    # Direct URLs keep the full workspace-qualified canonical path
    _, resolved_path, _ = await resolve_project_and_path(
        client=cast(Any, None),
        identifier="memory://man3/write-note-3",
        context=ctx(context),
    )
    assert resolved_path == "team-paul/manual/man3/write-note-3"


@pytest.mark.asyncio
async def test_resolve_project_and_path_reads_this_workspaces_qualified_route(client, test_project):
    """Inside a workspace, 'memory://<workspace>/<project>/...' keeps its full canonical path."""
    url = f"memory://team-paul/{test_project.permalink}/team/note"

    with workspace_permalink_context(workspace_slug="team-paul", workspace_type="organization"):
        active_project, resolved_path, is_memory_url = await resolve_project_and_path(
            client, url, project=test_project.name
        )

    assert active_project.external_id == test_project.external_id
    assert resolved_path == f"team-paul/{test_project.permalink}/team/note"
    assert is_memory_url is True


@pytest.mark.asyncio
async def test_unknown_project_with_cloud_credentials_lists_local_and_cloud(
    monkeypatch, app_config, config_manager
):
    """A name in neither local config nor cloud lists local projects too (#1809).

    The lookup started from local config, but the miss came from cloud discovery
    and listed only cloud projects, hiding the local ones the caller can use.
    The cloud diagnostic itself is kept whole.
    """
    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.project_context import (
        WorkspaceProjectEntry,
        WorkspaceProjectLookupMiss,
        _build_workspace_project_index,
        get_project_client,
    )

    personal = _workspace(
        tenant_id="personal-tenant",
        workspace_type="personal",
        slug="personal",
        name="Personal",
        role="owner",
        is_default=True,
    )
    index = _build_workspace_project_index(
        (personal,),
        (
            WorkspaceProjectEntry(
                workspace=personal,
                project=_project("research", id=1, external_id="personal-research-id"),
            ),
        ),
    )

    # Cloud discovery is the network boundary; everything above it runs for real.
    async def cloud_index(context=None, force_refresh=False, workspace_scope=None):
        return index

    monkeypatch.setattr(project_context, "_ensure_workspace_project_index", cloud_index)
    app_config.cloud_api_key = "bmc_test123"
    config_manager.save_config(app_config)

    with pytest.raises(WorkspaceProjectLookupMiss) as exc:
        async with get_project_client("no-such-project"):
            pass  # pragma: no cover

    message = str(exc.value)
    assert "Project 'no-such-project' was not found in indexed cloud workspaces." in message
    assert "Available projects: personal/research." in message
    assert "Local projects: test-project." in message

    # A qualified typo keeps its workspace's project list rather than losing it.
    with pytest.raises(WorkspaceProjectLookupMiss) as exc:
        async with get_project_client("personal/no-such-project"):
            pass  # pragma: no cover

    message = str(exc.value)
    assert "research" in message
    assert "Local projects: test-project." in message


# --- Cloud discovery: call counts and the on-disk cache (#2251) ---
# A `bm tool` run has no FastMCP context, so `context=None` is the CLI shape.
# These tests count the requests the cloud actually sees: a qualified
# `<workspace>/<project>` must list one workspace's projects, and a second
# contextless run must get its discovery from the disk cache.


class _DiscoveryCalls:
    """What the mocked cloud was asked for, in order."""

    def __init__(self) -> None:
        self.paths: list[str] = []
        self.project_listings: list[str | None] = []

    def count(self, path: str) -> int:
        return self.paths.count(path)


class _FakeCloud:
    """Three workspaces, and a transport that answers discovery for them."""

    def __init__(self, config_manager, monkeypatch) -> None:
        from basic_memory.schemas.project_info import ProjectItem

        self.calls = _DiscoveryCalls()
        self.workspaces: tuple[WorkspaceInfo, ...] = (
            _workspace(
                tenant_id="ws-tenant",
                workspace_type="organization",
                slug="ws",
                name="Ws",
                role="owner",
            ),
            _workspace(
                tenant_id="team-tenant",
                workspace_type="organization",
                slug="team",
                name="Team",
                role="owner",
            ),
            _workspace(
                tenant_id="personal-tenant",
                workspace_type="personal",
                slug="personal",
                name="Personal",
                role="owner",
                is_default=True,
            ),
        )
        self.projects: dict[str, list[ProjectItem]] = {
            "ws-tenant": [_project("main", external_id="11111111-1111-1111-1111-111111111111")],
            "team-tenant": [_project("docs", external_id="22222222-2222-2222-2222-222222222222")],
            "personal-tenant": [
                _project(
                    "notes",
                    external_id="33333333-3333-3333-3333-333333333333",
                    is_default=True,
                )
            ],
        }
        self._install(config_manager, monkeypatch)

    def _install(self, config_manager, monkeypatch) -> None:
        import basic_memory.mcp.async_client as async_client

        transport = httpx.MockTransport(self._handle)

        @asynccontextmanager
        async def control_plane(workspace=None, timeout=None):
            async with httpx.AsyncClient(
                base_url="https://cloud.test", transport=transport
            ) as client:
                yield client

        @asynccontextmanager
        async def proxy(workspace=None, timeout=None):
            headers = {"X-Workspace-ID": workspace} if workspace else {}
            async with httpx.AsyncClient(
                base_url="https://cloud.test/proxy", transport=transport, headers=headers
            ) as client:
                yield client

        monkeypatch.setattr(async_client, "get_cloud_control_plane_client", control_plane)
        monkeypatch.setattr(async_client, "get_cloud_proxy_client", proxy)
        config = config_manager.load_config()
        config.cloud_api_key = "bmc_test123"
        config.cloud_host = "https://cloud.test"
        config_manager.save_config(config)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        from basic_memory.schemas.cloud import WorkspaceListResponse
        from basic_memory.schemas.project_info import ProjectList

        path = request.url.path
        if path.startswith("/proxy"):
            path = path.removeprefix("/proxy") or "/"
        self.calls.paths.append(path)
        tenant = request.headers.get("X-Workspace-ID")

        if path == "/workspaces/":
            response = WorkspaceListResponse(
                workspaces=list(self.workspaces), count=len(self.workspaces)
            )
            return httpx.Response(200, json=response.model_dump(mode="json"))

        if path == "/v2/projects/":
            self.calls.project_listings.append(tenant)
            projects = self.projects.get(tenant or "", [])
            default_project = next((item.name for item in projects if item.is_default), None)
            listing = ProjectList(projects=projects, default_project=default_project)
            return httpx.Response(200, json=listing.model_dump(mode="json"))

        return httpx.Response(404, json={"detail": f"unexpected path {path}"})


@pytest.mark.asyncio
async def test_a_qualified_name_lists_only_its_own_workspace(config_manager, monkeypatch):
    """A three-workspace account pays one project listing, not three (#2251)."""
    import basic_memory.mcp.project_context as project_context

    cloud = _FakeCloud(config_manager, monkeypatch)

    entry = await project_context.resolve_workspace_project_identifier("ws/main")

    assert entry.qualified_name == "ws/main"
    assert cloud.calls.count("/workspaces/") == 1
    assert cloud.calls.project_listings == ["ws-tenant"]
    assert cloud.calls.count("/v2/projects/resolve") == 0


@pytest.mark.asyncio
async def test_a_second_contextless_run_reuses_the_on_disk_discovery(config_manager, monkeypatch):
    """The warm run `bm tool` repeats makes no discovery call at all (#2251)."""
    import basic_memory.mcp.project_context as project_context

    cloud = _FakeCloud(config_manager, monkeypatch)
    await project_context.resolve_workspace_project_identifier("ws/main")
    before = list(cloud.calls.paths)

    entry = await project_context.resolve_workspace_project_identifier("ws/main")

    assert entry.qualified_name == "ws/main"
    assert cloud.calls.paths == before
    assert cloud.calls.count("/workspaces/") == 1
    assert cloud.calls.project_listings == ["ws-tenant"]


@pytest.mark.asyncio
async def test_a_workspace_gained_since_the_cached_list_is_relisted_once(
    config_manager, monkeypatch
):
    """A workspace created between two `bm tool` runs is not 'unknown' (#2305 review)."""
    import basic_memory.mcp.project_context as project_context

    cloud = _FakeCloud(config_manager, monkeypatch)
    await project_context.resolve_workspace_project_identifier("ws/main")
    warmed_listings = list(cloud.calls.project_listings)

    # The account gained a workspace the warm run's cached list cannot know about.
    cloud.workspaces = (
        *cloud.workspaces,
        _workspace(
            tenant_id="new-tenant",
            workspace_type="organization",
            slug="new",
            name="New",
            role="owner",
        ),
    )
    cloud.projects["new-tenant"] = [
        _project("main", id=2, external_id="44444444-4444-4444-4444-444444444444")
    ]

    entry = await project_context.resolve_workspace_project_identifier("new/main")

    assert entry.qualified_name == "new/main"
    # One re-list of the workspaces, and only the gained workspace's projects.
    assert cloud.calls.count("/workspaces/") == 2
    assert cloud.calls.project_listings[len(warmed_listings) :] == ["new-tenant"]
    assert cloud.calls.count("/v2/projects/resolve") == 0

    before = list(cloud.calls.paths)
    again = await project_context.resolve_workspace_project_identifier("new/main")
    assert again.qualified_name == "new/main"
    assert cloud.calls.paths == before


@pytest.mark.asyncio
async def test_a_workspace_missing_from_the_fresh_list_still_widens(config_manager, monkeypatch):
    """A second miss is authoritative: one re-list, then today's widening sweep."""
    import basic_memory.mcp.project_context as project_context

    cloud = _FakeCloud(config_manager, monkeypatch)
    await project_context.resolve_workspace_project_identifier("ws/main")
    warmed_listings = list(cloud.calls.project_listings)

    with pytest.raises(ValueError, match="Workspace 'ghost' was not found"):
        await project_context.resolve_workspace_project_identifier("ghost/main")

    # Exactly one extra `GET /workspaces/` - never a retry loop.
    assert cloud.calls.count("/workspaces/") == 2
    # The sweep widened, and only the workspaces the warm run had not listed paid.
    assert cloud.calls.project_listings[len(warmed_listings) :] == [
        "team-tenant",
        "personal-tenant",
    ]

    before = list(cloud.calls.paths)
    entry = await project_context.resolve_workspace_project_identifier("ws/main")
    assert entry.qualified_name == "ws/main"
    assert cloud.calls.paths == before


@pytest.mark.asyncio
async def test_an_empty_cached_workspace_list_is_refreshed_for_a_qualified_name(
    config_manager, monkeypatch
):
    """An empty cached list is a stale list, not an account without workspaces."""
    import basic_memory.mcp.discovery_cache as discovery_cache
    import basic_memory.mcp.project_context as project_context

    cloud = _FakeCloud(config_manager, monkeypatch)
    await discovery_cache.write_cached_workspaces(config_manager.load_config(), [])

    entry = await project_context.resolve_workspace_project_identifier("ws/main")

    assert entry.qualified_name == "ws/main"
    assert cloud.calls.count("/workspaces/") == 1
    assert cloud.calls.project_listings == ["ws-tenant"]


@pytest.mark.asyncio
async def test_an_ambiguous_workspace_name_is_not_refreshed_away(config_manager, monkeypatch):
    """Two cached workspaces sharing the display name match, so the list stands."""
    import basic_memory.mcp.discovery_cache as discovery_cache
    import basic_memory.mcp.project_context as project_context

    cloud = _FakeCloud(config_manager, monkeypatch)
    # Neither slug is 'ws', so the display name alone has to decide - and it names
    # two workspaces, which the refresh must leave to the lookup's own error.
    cloud.workspaces = (
        _workspace(
            tenant_id="ws-tenant",
            workspace_type="organization",
            slug="ws-one",
            name="Ws",
            role="owner",
        ),
        *cloud.workspaces[1:],
        _workspace(
            tenant_id="ws-two-tenant",
            workspace_type="organization",
            slug="ws-two",
            name="Ws",
            role="owner",
        ),
    )
    cloud.projects["ws-two-tenant"] = [
        _project("main", id=2, external_id="44444444-4444-4444-4444-444444444444")
    ]
    await discovery_cache.write_cached_workspaces(
        config_manager.load_config(), list(cloud.workspaces)
    )

    with pytest.raises(ValueError, match="matched multiple workspaces"):
        await project_context.resolve_workspace_project_identifier("Ws/main")

    assert cloud.calls.count("/workspaces/") == 0


@pytest.mark.asyncio
async def test_a_rotated_key_rediscovers_a_scoped_route(config_manager, monkeypatch):
    """A new credential is a new account: the warm discovery is not served."""
    import basic_memory.mcp.project_context as project_context

    cloud = _FakeCloud(config_manager, monkeypatch)
    await project_context.resolve_workspace_project_identifier("ws/main")
    warm_paths = list(cloud.calls.paths)
    warm_listings = list(cloud.calls.project_listings)

    config = config_manager.load_config()
    config.cloud_api_key = "bmc_rotated"
    config_manager.save_config(config)

    entry = await project_context.resolve_workspace_project_identifier("ws/main")

    assert entry.qualified_name == "ws/main"
    assert cloud.calls.paths[: len(warm_paths)] == warm_paths
    assert cloud.calls.paths != warm_paths
    assert cloud.calls.count("/workspaces/") == 2
    assert cloud.calls.project_listings[len(warm_listings) :] == ["ws-tenant"]


@pytest.mark.asyncio
async def test_a_contextless_run_derives_the_identity_once(config_manager, monkeypatch):
    """One discovery run pays the slow credential derivation once, not per section.

    The identity is derived up front and threaded into all four cache calls; a
    warm run derives once more, because it is a separate process in real life.
    """
    import hashlib

    import basic_memory.mcp.discovery_cache as discovery_cache
    import basic_memory.mcp.project_context as project_context

    _FakeCloud(config_manager, monkeypatch)
    derived: list[str] = []
    real_pbkdf2 = hashlib.pbkdf2_hmac

    def counting(hash_name, password, salt, iterations, dklen=None):
        derived.append(password.decode("utf-8"))
        return real_pbkdf2(hash_name, password, salt, iterations, dklen=dklen)

    monkeypatch.setattr(discovery_cache.hashlib, "pbkdf2_hmac", counting)

    await project_context.resolve_workspace_project_identifier("ws/main")
    assert derived == ["bmc_test123"]

    await project_context.resolve_workspace_project_identifier("ws/main")
    assert derived == ["bmc_test123", "bmc_test123"]


@pytest.mark.asyncio
async def test_an_unqualified_name_still_lists_every_workspace(config_manager, monkeypatch):
    """Only a qualified spelling names its workspace; a bare name cannot."""
    import basic_memory.mcp.project_context as project_context

    cloud = _FakeCloud(config_manager, monkeypatch)

    entry = await project_context.resolve_workspace_project_identifier("main")

    assert entry.qualified_name == "ws/main"
    assert sorted(cloud.calls.project_listings, key=str) == [
        "personal-tenant",
        "team-tenant",
        "ws-tenant",
    ]


@pytest.mark.asyncio
async def test_a_warm_session_index_answers_a_qualified_name_without_http(
    config_manager, monkeypatch
):
    """A session that already holds the full index does not re-fetch one workspace."""
    import basic_memory.mcp.project_context as project_context

    cloud = _FakeCloud(config_manager, monkeypatch)
    context = ctx(ContextState())
    await project_context.resolve_workspace_project_identifier("main", context=context)
    before = list(cloud.calls.paths)

    entry = await project_context.resolve_workspace_project_identifier("ws/main", context=context)

    assert entry.qualified_name == "ws/main"
    assert cloud.calls.paths == before


@pytest.mark.asyncio
async def test_a_scoped_index_is_never_stored_in_session_state(config_manager, monkeypatch):
    """A one-workspace snapshot must not poison a later unqualified lookup."""
    import basic_memory.mcp.project_context as project_context

    _FakeCloud(config_manager, monkeypatch)
    context = ctx(ContextState())

    await project_context.resolve_workspace_project_identifier("ws/main", context=context)

    assert await context.get_state("workspace_project_index") is None


@pytest.mark.asyncio
async def test_a_project_named_like_a_qualified_route_resolves_on_the_wider_retry(
    config_manager, monkeypatch
):
    """'ws/main' is equally a project named 'ws/main' living in another workspace."""
    import basic_memory.mcp.project_context as project_context
    from basic_memory.schemas.project_info import ProjectItem

    cloud = _FakeCloud(config_manager, monkeypatch)
    # Workspace 'ws' has no 'main', so the qualified reading misses and the retry
    # sees the whole-permalink project in 'team'.
    cloud.projects["ws-tenant"] = [
        _project("docs", external_id="44444444-4444-4444-4444-444444444444")
    ]
    cloud.projects["team-tenant"] = [
        ProjectItem(
            id=7,
            external_id="77777777-7777-7777-7777-777777777777",
            name="ws/main",
            path="/ws/main",
            is_default=False,
        )
    ]

    entry = await project_context.resolve_workspace_project_identifier("ws/main")

    assert entry.workspace.slug == "team"
    assert entry.project.name == "ws/main"
    # The first pass read only 'ws'; only the retry widened to every workspace.
    assert cloud.calls.project_listings == [
        "ws-tenant",
        "ws-tenant",
        "team-tenant",
        "personal-tenant",
    ]


@pytest.mark.asyncio
async def test_a_whole_permalink_fallback_widens_before_it_picks_a_workspace(
    config_manager, monkeypatch
):
    """'ws/main' must be decided over every workspace, never on the scoped read.

    A scoped index holds one workspace, so its whole-permalink match is that
    workspace's project by construction. Accepting it would resolve inside 'ws'
    here and jump to the default workspace's same-named project on a full index
    — same command, two tenants, depending on which snapshot answered.
    """
    import basic_memory.mcp.project_context as project_context

    cloud = _FakeCloud(config_manager, monkeypatch)
    cloud.projects["ws-tenant"] = [
        _project("ws/main", id=8, external_id="88888888-8888-8888-8888-888888888888")
    ]
    # 'personal' is the fixture's default workspace; its same-named project wins ties.
    cloud.projects["personal-tenant"] = [
        _project("ws/main", id=9, external_id="99999999-9999-9999-9999-999999999999")
    ]

    entry = await project_context.resolve_workspace_project_identifier("ws/main")

    assert entry.workspace.slug == "personal"
    assert entry.project.external_id == "99999999-9999-9999-9999-999999999999"
    # The scoped read, then the widening retry over every workspace.
    assert cloud.calls.project_listings == [
        "ws-tenant",
        "ws-tenant",
        "team-tenant",
        "personal-tenant",
    ]
    assert cloud.calls.count("/v2/projects/resolve") == 0


@pytest.mark.asyncio
async def test_a_rotated_key_rediscovers_a_whole_permalink_fallback(config_manager, monkeypatch):
    """Rotation on the widening path: the cache cannot answer either pass."""
    import basic_memory.mcp.project_context as project_context

    cloud = _FakeCloud(config_manager, monkeypatch)
    cloud.projects["ws-tenant"] = [
        _project("ws/main", id=8, external_id="88888888-8888-8888-8888-888888888888")
    ]
    cloud.projects["personal-tenant"] = [
        _project("ws/main", id=9, external_id="99999999-9999-9999-9999-999999999999")
    ]

    entry = await project_context.resolve_workspace_project_identifier("ws/main")
    assert entry.workspace.slug == "personal"
    cold_listings = list(cloud.calls.project_listings)
    cold_workspace_calls = cloud.calls.count("/workspaces/")

    config = config_manager.load_config()
    config.cloud_api_key = "bmc_rotated"
    config_manager.save_config(config)

    rotated = await project_context.resolve_workspace_project_identifier("ws/main")

    assert rotated.workspace.slug == "personal"
    assert rotated.project.external_id == "99999999-9999-9999-9999-999999999999"
    # Nothing from the previous credential's cache answered: the rotated run
    # repeats the cold sequence, the scoped read and then the widening retry.
    assert cloud.calls.project_listings[len(cold_listings) :] == cold_listings
    assert cloud.calls.count("/workspaces/") == cold_workspace_calls * 2


@pytest.mark.asyncio
async def test_a_whole_permalink_fallback_widens_and_reports_ambiguity(
    config_manager,
    monkeypatch,
):
    """The widened pass is what decides ambiguity, so the scoped read must not."""
    import basic_memory.mcp.project_context as project_context

    cloud = _FakeCloud(config_manager, monkeypatch)
    cloud.projects["ws-tenant"] = [
        _project("ws/main", id=8, external_id="88888888-8888-8888-8888-888888888888")
    ]
    cloud.projects["team-tenant"] = [
        _project("ws/main", id=9, external_id="99999999-9999-9999-9999-999999999999")
    ]

    with pytest.raises(ValueError, match="exists in multiple workspaces") as raised:
        await project_context.resolve_workspace_project_identifier("ws/main")

    assert "ws/ws/main" in str(raised.value)
    assert "team/ws/main" in str(raised.value)
    assert cloud.calls.project_listings == [
        "ws-tenant",
        "ws-tenant",
        "team-tenant",
        "personal-tenant",
    ]


@pytest.mark.asyncio
async def test_a_forced_refresh_refetches_and_rewrites_the_disk_cache(config_manager, monkeypatch):
    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.discovery_cache import discovery_cache_path

    cloud = _FakeCloud(config_manager, monkeypatch)
    await project_context.resolve_workspace_project_identifier("ws/main")
    before = list(cloud.calls.paths)

    await project_context._ensure_workspace_project_index(force_refresh=True)

    assert cloud.calls.paths != before
    assert cloud.calls.count("/workspaces/") == 2
    assert discovery_cache_path().exists()


@pytest.mark.asyncio
async def test_invalidating_project_caches_drops_the_disk_discovery(config_manager, monkeypatch):
    import basic_memory.mcp.project_context as project_context
    from basic_memory.mcp.discovery_cache import discovery_cache_path

    _FakeCloud(config_manager, monkeypatch)
    await project_context.resolve_workspace_project_identifier("ws/main")
    assert discovery_cache_path().exists()

    await project_context.invalidate_project_caches()

    assert not discovery_cache_path().exists()
