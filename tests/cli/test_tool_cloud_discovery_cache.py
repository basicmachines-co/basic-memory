"""A repeated `bm tool` cloud run reuses the on-disk discovery cache (#2251).

`bm tool` calls a tool with `context=None` (`cli/commands/tool.py`), so cloud
discovery has no FastMCP session state to live in. These tests drive the CLI's
own `call_tool` — the same routing/flags/cleanup wrapper the shell command uses,
with the same `context=None` — twice, and count what the mocked cloud was asked.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import basic_memory.mcp.async_client as async_client
import basic_memory.mcp.tools.read as read_tools
from basic_memory.cli.commands.tool import call_tool
from basic_memory.config import ConfigManager
from basic_memory.mcp.discovery_cache import discovery_cache_path
from basic_memory.mcp.tools import bm_read
from basic_memory.schemas.cloud import WorkspaceInfo, WorkspaceListResponse
from basic_memory.schemas.project_info import ProjectItem, ProjectList

_NOTE_EXTERNAL_ID = "33333333-3333-3333-3333-333333333333"


class _Cloud:
    """Two workspaces, plus the requests the mocked cloud received."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.paths: list[str] = []
        self.project_listings: list[str | None] = []
        self.entity_calls: list[tuple[str, bool]] = []
        self.workspaces = (
            WorkspaceInfo(
                tenant_id="ws-tenant",
                workspace_type="organization",
                slug="ws",
                name="Ws",
                role="owner",
                is_default=False,
            ),
            WorkspaceInfo(
                tenant_id="personal-tenant",
                workspace_type="personal",
                slug="personal",
                name="Personal",
                role="owner",
                is_default=True,
            ),
        )
        self.projects: dict[str, list[ProjectItem]] = {
            "ws-tenant": [
                ProjectItem(
                    id=1,
                    external_id="11111111-1111-1111-1111-111111111111",
                    name="main",
                    path="/main",
                    is_default=True,
                )
            ],
            "personal-tenant": [
                ProjectItem(
                    id=2,
                    external_id="22222222-2222-2222-2222-222222222222",
                    name="notes",
                    path="/notes",
                    is_default=False,
                )
            ],
        }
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

        config = ConfigManager().load_config()
        config.cloud_api_key = "bmc_test123"
        config.cloud_host = "https://cloud.test"
        ConfigManager().save_config(config)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/proxy"):
            path = path.removeprefix("/proxy") or "/"
        self.paths.append(path)
        tenant = request.headers.get("X-Workspace-ID")

        if path == "/workspaces/":
            listing = WorkspaceListResponse(
                workspaces=list(self.workspaces), count=len(self.workspaces)
            )
            return httpx.Response(200, json=listing.model_dump(mode="json"))

        if path == "/v2/projects/":
            self.project_listings.append(tenant)
            projects = self.projects.get(tenant or "", [])
            default_project = next((item.name for item in projects if item.is_default), None)
            listing = ProjectList(projects=projects, default_project=default_project)
            return httpx.Response(200, json=listing.model_dump(mode="json"))

        return httpx.Response(404, json={"detail": f"unexpected path {path}"})


def _read_without_the_note_fetch(
    monkeypatch: pytest.MonkeyPatch, entity_calls: list[tuple[str, bool]]
) -> None:
    """Answer the note itself, so the test measures discovery only."""

    async def fake_resolve_note(*args, **kwargs):
        return SimpleNamespace(
            external_id=_NOTE_EXTERNAL_ID,
            file_path="todo.md",
            title="todo",
        )

    class FakeKnowledgeClient:
        def __init__(self, client, project_external_id) -> None:
            self.__dict__["client"] = client

        async def get_entity(
            self, external_id: str, *, include_content: bool = True
        ) -> SimpleNamespace:
            entity_calls.append((external_id, include_content))
            return SimpleNamespace(
                external_id=external_id,
                title="todo",
                permalink="todo",
                file_path="todo.md",
                db_checksum="abc123",
                updated_at=datetime(2026, 1, 1, tzinfo=UTC),
            )

    monkeypatch.setattr(read_tools, "resolve_note", fake_resolve_note)
    monkeypatch.setattr(read_tools, "KnowledgeClient", FakeKnowledgeClient)


def _read(project: str) -> str:
    return call_tool(
        bm_read,
        project=project,
        output_format="text",
        local=False,
        cloud=True,
        default_to_config_project=False,
        identifier="todo",
        include_content=False,
    )


@pytest.fixture
def cloud(isolated_home, monkeypatch):
    cloud = _Cloud(monkeypatch)
    _read_without_the_note_fetch(monkeypatch, cloud.entity_calls)
    return cloud


def test_two_cloud_tool_runs_share_one_discovery(cloud) -> None:
    """The warm run — the one that used to repeat the whole fan-out — is free."""
    # The cache lives with the isolated config, never in a real data dir.
    assert discovery_cache_path().parent.parent == Path.home() / ".basic-memory"

    first = _read("ws/main")
    assert "todo" in first
    # Metadata only: one entity read per run, never the note body.
    assert cloud.entity_calls == [(_NOTE_EXTERNAL_ID, False)]
    assert cloud.paths.count("/workspaces/") == 1
    assert cloud.project_listings == ["ws-tenant"]

    second = _read("ws/main")
    assert "todo" in second
    assert cloud.entity_calls == [(_NOTE_EXTERNAL_ID, False)] * 2
    # No workspace listing, no project listing: both came off the disk cache.
    assert cloud.paths.count("/workspaces/") == 1
    assert cloud.project_listings == ["ws-tenant"]
    assert cloud.paths.count("/v2/projects/resolve") == 0
