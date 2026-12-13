"""Tests for --json output across CLI commands.

Each test verifies:
- Exit code 0 (or 1 for strict mode)
- Output is valid json.loads()-able
- Expected keys present in the parsed data
"""

import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest
from typer.testing import CliRunner

from basic_memory.cli.main import app as cli_app
from basic_memory.mcp.clients.project import ProjectClient
from basic_memory.schemas.project_info import ProjectList
from basic_memory.schemas.project_index import (
    ProjectIndexObservedFileResponse,
    ProjectIndexStatusResponse,
)

# Importing registers subcommands on the shared app instance.
import basic_memory.cli.commands.project as project_cmd  # noqa: F401
import basic_memory.cli.commands.status as status_cmd
from tests.cli.conftest import make_readiness
from typing import Any

runner = CliRunner()


def _parse_json_output(output: str) -> dict[str, Any]:
    """Extract and parse the JSON object from CLI output.

    The CliRunner may capture log lines before the JSON payload.
    We find the first '{' and parse from there.
    """
    start = output.index("{")
    return json.loads(output[start:])


# ---------------------------------------------------------------------------
# Shared mock helpers
# ---------------------------------------------------------------------------


def _mock_config_manager():
    """Create a mock ConfigManager that avoids reading real config."""
    mock_cm = MagicMock()
    mock_cm.config = MagicMock()
    mock_cm.default_project = "test-project"
    mock_cm.get_project.return_value = ("test-project", "/tmp/test")
    return mock_cm


PROJECT_INDEX_STATUS_WITH_FILES = ProjectIndexStatusResponse(
    total_files=2,
    observed_files=(
        ProjectIndexObservedFileResponse(
            path="notes/new-file.md",
            checksum="abc12345",
            size=123,
        ),
        ProjectIndexObservedFileResponse(
            path="notes/existing.md",
            checksum="def67890",
            size=456,
        ),
    ),
    readiness=make_readiness(files_on_disk=2, indexed_entities=2, files_total=2),
)

PROJECT_INDEX_STATUS_EMPTY = ProjectIndexStatusResponse(
    total_files=0,
    observed_files=(),
    readiness=make_readiness(),
)

# ---------------------------------------------------------------------------
# Status --json
# ---------------------------------------------------------------------------

_MOCK_PROJECT_ITEM = MagicMock()
_MOCK_PROJECT_ITEM.name = "test-project"
_MOCK_PROJECT_ITEM.external_id = "11111111-1111-1111-1111-111111111111"


@pytest.fixture
def status_cli(monkeypatch: pytest.MonkeyPatch):
    """Wire `bm status` to a fake config and a stubbed project client.

    Every status test replaces the same collaborators, so install them once and
    hand back a callable that sets the payload the index status call reports.
    """
    monkeypatch.setattr(status_cmd, "ConfigManager", lambda: _mock_config_manager())
    monkeypatch.setattr(
        status_cmd, "get_active_project", AsyncMock(return_value=_MOCK_PROJECT_ITEM)
    )

    @asynccontextmanager
    async def fake_get_client(project_name=None):
        yield MagicMock()

    monkeypatch.setattr(status_cmd, "get_client", fake_get_client)

    def _install(status: ProjectIndexStatusResponse) -> AsyncMock:
        get_status = AsyncMock(return_value=status)
        monkeypatch.setattr(ProjectClient, "get_status", get_status)
        return get_status

    return _install


def test_status_json_outputs_project_index_status(status_cli) -> None:
    """bm status --json outputs a valid JSON project-index observation."""
    status_cli(PROJECT_INDEX_STATUS_WITH_FILES)

    result = runner.invoke(cli_app, ["status", "--json"])

    assert result.exit_code == 0, f"CLI failed: {result.output}"
    data = _parse_json_output(result.output)
    assert data["total_files"] == 2
    assert data["observed_files"][0]["path"] == "notes/new-file.md"
    assert "new" not in data


def test_status_json_no_changes(status_cli) -> None:
    """bm status --json with no observed files outputs total_files: 0."""
    status_cli(PROJECT_INDEX_STATUS_EMPTY)

    result = runner.invoke(cli_app, ["status", "--json"])

    assert result.exit_code == 0, f"CLI failed: {result.output}"
    data = _parse_json_output(result.output)
    assert data["total_files"] == 0
    assert data["observed_files"] == []


# ---------------------------------------------------------------------------
# Status --wait
#
# The event-index status endpoint reports current observed files, not a pending
# change count, so --wait is a compatibility flag and does not poll.
# ---------------------------------------------------------------------------


def test_status_wait_succeeds_after_polling(status_cli) -> None:
    """bm status --wait returns the current observation without polling."""
    get_status = status_cli(PROJECT_INDEX_STATUS_WITH_FILES)

    result = runner.invoke(cli_app, ["status", "--wait"])

    assert result.exit_code == 0, f"CLI failed: {result.output}"
    assert get_status.await_count == 1


def test_status_wait_times_out(status_cli) -> None:
    """bm status --wait no longer times out on a pending-change counter."""
    status_cli(PROJECT_INDEX_STATUS_WITH_FILES)

    # timeout=0 makes the deadline immediate: poll once, then time out.
    result = runner.invoke(cli_app, ["status", "--wait", "--timeout", "0"])

    assert result.exit_code == 0
    assert "observed files" in result.output


def test_status_wait_negative_timeout_is_rejected():
    """A negative --timeout fails fast with a usage error instead of a confusing
    'Timed out after -5s' message. The guard runs before any client I/O, no mocks needed."""
    result = runner.invoke(cli_app, ["status", "--wait", "--timeout", "-5"])

    assert result.exit_code != 0
    # Typer colorizes the flag name with ANSI codes (so the literal "--timeout" is split),
    # but the message body renders clean — assert on that.
    assert "must be >= 0" in result.output


@pytest.mark.parametrize(
    ("status", "expected_total"),
    [
        # --json reports the observation as-is; --timeout only bounds --wait polling.
        (PROJECT_INDEX_STATUS_EMPTY, 0),
        (PROJECT_INDEX_STATUS_WITH_FILES, 2),
    ],
)
def test_status_wait_json_reports_the_current_observation(
    status_cli, status: ProjectIndexStatusResponse, expected_total: int
) -> None:
    """bm status --wait --json emits the current project-index observation."""
    status_cli(status)

    result = runner.invoke(cli_app, ["status", "--wait", "--timeout", "0", "--json"])

    assert result.exit_code == 0, f"CLI failed: {result.output}"
    data = _parse_json_output(result.output)
    assert data["total_files"] == expected_total


# ---------------------------------------------------------------------------
# Project list --json
# ---------------------------------------------------------------------------


@pytest.fixture
def write_config(tmp_path, monkeypatch):
    """Write config.json under a temporary HOME and return the file path."""

    def _write(config_data: dict[str, Any]):
        from basic_memory import config as config_module

        config_module._CONFIG_CACHE = None
        config_module._CONFIG_MTIME = None
        config_module._CONFIG_SIZE = None

        config_dir = tmp_path / ".basic-memory"
        config_dir.mkdir(parents=True, exist_ok=True)
        config_file = config_dir / "config.json"
        config_file.write_text(json.dumps(config_data, indent=2))
        monkeypatch.setenv("HOME", str(tmp_path))
        return config_file

    return _write


@pytest.fixture
def mock_client(monkeypatch):
    """Mock get_client with a no-op async context manager."""

    @asynccontextmanager
    async def fake_get_client(workspace=None):
        yield object()

    monkeypatch.setattr(project_cmd, "get_client", fake_get_client)


def test_project_list_json_outputs_projects(write_config, mock_client, tmp_path, monkeypatch):
    """project list --json --local outputs structured JSON with project data."""
    alpha_local = (tmp_path / "alpha-local").as_posix()

    write_config(
        {
            "env": "dev",
            "projects": {
                "alpha": {"path": alpha_local, "mode": "local"},
            },
            "default_project": "alpha",
        }
    )

    local_payload = {
        "projects": [
            {
                "id": 1,
                "external_id": "11111111-1111-1111-1111-111111111111",
                "name": "alpha",
                "path": alpha_local,
                "is_default": True,
            }
        ],
        "default_project": "alpha",
    }

    async def fake_list_projects(self):
        return ProjectList.model_validate(local_payload)

    monkeypatch.setattr(ProjectClient, "list_projects", fake_list_projects)

    result = runner.invoke(cli_app, ["project", "list", "--json", "--local"])

    assert result.exit_code == 0, f"CLI failed: {result.output}"
    data = _parse_json_output(result.output)
    assert "projects" in data
    assert len(data["projects"]) == 1
    proj = data["projects"][0]
    assert proj["name"] == "alpha"
    assert proj["is_default"] is True
    assert "local_path" in proj
    assert "cli_route" in proj
    assert "mcp_stdio" in proj
