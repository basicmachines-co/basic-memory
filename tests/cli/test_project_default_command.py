"""Tests for `bm project default`, which writes only this machine's config.

The default is a local preference. Cloud owns its own default (and denies the
API's set-default endpoint), so the command must never call it — not even for a
project configured in cloud mode.
"""

import json

import pytest
from typer.testing import CliRunner

from basic_memory.cli.app import app
from basic_memory.mcp.clients import ProjectClient

# Importing the commands module registers the project subcommands with the app
import basic_memory.cli.commands.project  # noqa: F401


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def local_config(tmp_path, monkeypatch):
    """A config with a local project, a cloud-mode alias, and a current default."""
    from basic_memory import config as config_module

    config_module._CONFIG_CACHE = None
    config_module._CONFIG_MTIME = None
    config_module._CONFIG_SIZE = None

    config_dir = tmp_path / ".basic-memory"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_file = config_dir / "config.json"

    config_data = {
        "env": "dev",
        "projects": {
            "main": {"path": str(tmp_path / "main")},
            "research": {
                "path": str(tmp_path / "research"),
                "mode": "cloud",
                "workspace_id": "ws-1",
            },
        },
        "default_project": "main",
        "cloud_api_key": "bmc_test_key_123",
    }
    config_file.write_text(json.dumps(config_data, indent=2))

    monkeypatch.setenv("HOME", str(tmp_path))

    yield config_file


def test_set_default_writes_config_without_calling_the_api(runner, local_config, monkeypatch):
    """A configured cloud-mode alias is a local preference, never a Cloud API call."""

    async def fail_set_default(self, project_external_id):
        raise AssertionError("bm project default must not call the Cloud default endpoint")

    monkeypatch.setattr(ProjectClient, "set_default", fail_set_default)

    result = runner.invoke(app, ["project", "default", "research"])

    assert result.exit_code == 0, result.output
    assert "local default" in result.output.lower()
    assert json.loads(local_config.read_text())["default_project"] == "research"


def test_set_default_rejects_an_unconfigured_name(runner, local_config):
    """A stale preference can never redirect, so the name must already be configured."""
    result = runner.invoke(app, ["project", "default", "ghost"])

    assert result.exit_code == 1
    assert "not configured" in result.output
    assert "main" in result.output
    assert "bm project add" in result.output
    assert json.loads(local_config.read_text())["default_project"] == "main"


def test_set_default_still_accepts_the_local_flag(runner, local_config):
    """--local is accepted for compatibility; the write is local either way."""
    result = runner.invoke(app, ["project", "default", "research", "--local"])

    assert result.exit_code == 0, result.output
    assert json.loads(local_config.read_text())["default_project"] == "research"
