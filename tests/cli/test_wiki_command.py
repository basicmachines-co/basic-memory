"""CLI contract for local Wiki projection commands."""

import json
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from basic_memory import db
from basic_memory.cli.app import app
from basic_memory.cli.commands.command_utils import run_with_cleanup
from basic_memory.cli.commands.wiki import (
    WikiCommandReport,
    WikiProjectReport,
    _require_matching_project_root,
    _require_successful_index,
    _selected_local_project_names,
)
from basic_memory.cli.main import app as cli_app
from basic_memory.config import BasicMemoryConfig, ProjectEntry
from basic_memory.indexing.models import IndexFileBatchJobResult
from basic_memory.indexing.project_index_coordinator import ProjectIndexCoordinatorResult
import basic_memory.cli.commands.wiki as wiki_command

runner = CliRunner()


def _configure_cli(monkeypatch, captured: list[dict[str, object]]) -> None:
    app_config = SimpleNamespace()
    monkeypatch.setattr("basic_memory.cli.app.init_cli_logging", lambda: None)
    monkeypatch.setattr("basic_memory.cli.app.maybe_show_init_line", lambda *_args: None)
    monkeypatch.setattr("basic_memory.cli.app.maybe_show_cloud_promo", lambda *_args: None)
    monkeypatch.setattr("basic_memory.cli.app.maybe_run_periodic_auto_update", lambda *_args: None)
    monkeypatch.setattr(
        "basic_memory.cli.app.CliContainer.create",
        lambda: SimpleNamespace(config=app_config, mode=SimpleNamespace(is_cloud=False)),
    )
    monkeypatch.setattr("basic_memory.db.maybe_install_uvloop", lambda _config: None)
    monkeypatch.setattr(
        wiki_command,
        "ConfigManager",
        lambda: SimpleNamespace(config=app_config),
    )

    async def fake_execute(
        config,
        *,
        command,
        project_name,
        all_projects,
        dry_run,
    ):
        captured.append(
            {
                "config": config,
                "command": command,
                "project_name": project_name,
                "all_projects": all_projects,
                "dry_run": dry_run,
            }
        )
        return WikiCommandReport(
            command=command,
            dry_run=dry_run,
            success=True,
            projects=[
                WikiProjectReport(
                    project=project_name or "main",
                    path="/tmp/main",
                    state="current",
                    created=0,
                    updated=0,
                    deleted=0,
                    unchanged=2,
                )
            ],
        )

    monkeypatch.setattr(wiki_command, "_execute_wiki_command", fake_execute)


def test_wiki_rebuild_aliases_have_identical_semantics(monkeypatch):
    captured: list[dict[str, object]] = []
    _configure_cli(monkeypatch, captured)

    for alias in ("rebuild", "init", "update"):
        result = runner.invoke(
            app,
            ["wiki", alias, "--project", "research", "--dry-run", "--json"],
        )
        assert result.exit_code == 0, result.stdout
        assert '"command":"rebuild"' in result.stdout

    assert [entry["command"] for entry in captured] == ["rebuild", "rebuild", "rebuild"]
    assert all(entry["project_name"] == "research" for entry in captured)
    assert all(entry["dry_run"] is True for entry in captured)


def test_wiki_validate_exits_nonzero_when_rebuild_is_needed(monkeypatch):
    captured: list[dict[str, object]] = []
    _configure_cli(monkeypatch, captured)

    async def fake_validate(*_args, **_kwargs):
        return WikiCommandReport(
            command="validate",
            success=False,
            projects=[
                WikiProjectReport(
                    project="main",
                    path="/tmp/main",
                    state="outdated",
                    created=0,
                    updated=1,
                    deleted=0,
                    unchanged=1,
                    writes=["index.md"],
                )
            ],
        )

    monkeypatch.setattr(wiki_command, "_execute_wiki_command", fake_validate)

    result = runner.invoke(app, ["wiki", "validate", "--json"])

    assert result.exit_code == 1
    assert '"state":"outdated"' in result.stdout


def test_wiki_rejects_project_and_all_together(monkeypatch):
    captured: list[dict[str, object]] = []
    _configure_cli(monkeypatch, captured)

    result = runner.invoke(app, ["wiki", "status", "--project", "main", "--all"])

    assert result.exit_code == 1
    assert "either --project or --all" in result.stdout
    assert captured == []


def test_wiki_rejects_relative_local_project_root():
    app_config = BasicMemoryConfig(
        projects={"unsafe": ProjectEntry(path="relative-root")},
        default_project="unsafe",
    )

    with pytest.raises(ValueError, match="must have an absolute path"):
        _selected_local_project_names(
            app_config,
            project_name="unsafe",
            all_projects=False,
        )


def test_wiki_all_rejects_relative_local_project_root(tmp_path):
    app_config = BasicMemoryConfig(
        projects={
            "safe": ProjectEntry(path=str(tmp_path / "safe")),
            "unsafe": ProjectEntry(path="relative-root"),
        }
    )

    with pytest.raises(ValueError, match="paths must be absolute: unsafe"):
        _selected_local_project_names(
            app_config,
            project_name=None,
            all_projects=True,
        )


def test_wiki_rejects_persisted_root_that_differs_from_config(tmp_path):
    with pytest.raises(ValueError, match="differs between config and the project database"):
        _require_matching_project_root(
            project_name="main",
            configured_path=str(tmp_path / "configured"),
            persisted_path=str(tmp_path / "stale-database-root"),
        )


def test_wiki_rebuild_rejects_recorded_index_failures():
    result = ProjectIndexCoordinatorResult(
        total_files=2,
        enqueued_files=2,
        enqueued_batches=1,
        deleted_files=0,
        batch_results=(
            IndexFileBatchJobResult(
                total_files=2,
                processed_files=0,
                missing_files=0,
                failed_files=2,
                file_results=(),
                vector_targets=(),
            ),
        ),
    )

    with pytest.raises(ValueError, match="indexing failed for 2 project files"):
        _require_successful_index(result)


# The CLI opens its own sessions; reset shared Postgres state before it reads projects.
@pytest.mark.usefixtures("engine_factory")
def test_wiki_rebuild_builds_local_navigation(config_home, config_manager):
    # Each CLI invocation closes its engine. Start with the persistent database,
    # rather than the SQLite fixture's in-memory engine that the first call would lose.
    run_with_cleanup(db.shutdown_db())
    note = config_home / "guides" / "start.md"
    note.parent.mkdir()
    note.write_text(
        "---\ntitle: Start Here\npermalink: guides/start\n---\n\n# Start\n",
        encoding="utf-8",
    )

    result = runner.invoke(
        cli_app,
        ["wiki", "rebuild", "--project", "test-project", "--json"],
        env={"BASIC_MEMORY_NO_PROMOS": "1"},
    )

    assert result.exit_code == 0, result.stdout
    report = json.loads(result.stdout)
    assert report["success"] is True
    assert report["projects"][0]["state"] == "current"
    assert (config_home / "index.md").is_file()
    assert (config_home / "guides" / "index.md").is_file()
    assert "[[guides/index|Guides]]" in (config_home / "index.md").read_text(encoding="utf-8")
    initial_index = (config_home / "index.md").read_bytes()

    status = runner.invoke(
        cli_app,
        ["wiki", "status", "--project", "test-project", "--json"],
        env={"BASIC_MEMORY_NO_PROMOS": "1"},
    )

    assert status.exit_code == 0, status.stdout
    status_report = json.loads(status.stdout)
    assert status_report["projects"][0]["state"] == "current"
    assert status_report["projects"][0]["writes"] == []
    assert (config_home / "index.md").read_bytes() == initial_index


@pytest.mark.usefixtures("engine_factory")
def test_wiki_rebuild_preserves_identity_conflict_in_cli_status(config_home, config_manager):
    """Safe outputs apply, but rebuild/status/validate must never claim full currency."""
    run_with_cleanup(db.shutdown_db())
    source = config_home / "topic.md"
    source_bytes = b"---\ntitle: Topic\npermalink: log\n---\n\n# Source bytes\n"
    source.write_bytes(source_bytes)
    runner_args = ["--project", "test-project", "--json"]

    rebuilt = runner.invoke(
        cli_app, ["wiki", "rebuild", *runner_args], env={"BASIC_MEMORY_NO_PROMOS": "1"}
    )

    assert rebuilt.exit_code == 1, rebuilt.stdout
    report = json.loads(rebuilt.stdout)
    assert report["success"] is False
    assert report["projects"][0]["state"] == "conflicted"
    assert "log.md" in report["projects"][0]["conflicts"][0]
    assert (config_home / "index.md").is_file()
    assert not (config_home / "log.md").exists()
    assert source.read_bytes() == source_bytes
    index_bytes = (config_home / "index.md").read_bytes()

    status = runner.invoke(
        cli_app, ["wiki", "status", *runner_args], env={"BASIC_MEMORY_NO_PROMOS": "1"}
    )
    assert status.exit_code == 0, status.stdout
    assert json.loads(status.stdout)["projects"][0]["state"] == "conflicted"
    validated = runner.invoke(
        cli_app, ["wiki", "validate", *runner_args], env={"BASIC_MEMORY_NO_PROMOS": "1"}
    )
    assert validated.exit_code == 1, validated.stdout
    assert json.loads(validated.stdout)["projects"][0]["state"] == "conflicted"
    assert (config_home / "index.md").read_bytes() == index_bytes
    assert source.read_bytes() == source_bytes


@pytest.mark.usefixtures("engine_factory")
def test_wiki_rebuild_removes_a_folder_after_its_generated_page_is_deleted(
    config_home, config_manager
):
    """A real file delete, picked up by indexing, removes the emptied folder (#2345)."""
    run_with_cleanup(db.shutdown_db())
    env = {"BASIC_MEMORY_NO_PROMOS": "1"}
    args = ["--project", "test-project", "--json"]
    (config_home / "overview.md").write_text("# Overview\n", encoding="utf-8")
    folder = config_home / "projects"
    folder.mkdir()
    (folder / "plan.md").write_text("# Plan\n", encoding="utf-8")
    assert runner.invoke(cli_app, ["wiki", "rebuild", *args], env=env).exit_code == 0
    (folder / "plan.md").rename(config_home / "plan.md")
    assert runner.invoke(cli_app, ["wiki", "rebuild", *args], env=env).exit_code == 0
    assert (folder / "log.md").is_file()

    (folder / "index.md").unlink()
    rebuilt = runner.invoke(cli_app, ["wiki", "rebuild", *args], env=env)

    assert rebuilt.exit_code == 0, rebuilt.stdout
    report = json.loads(rebuilt.stdout)["projects"][0]
    assert report["deletes"] == ["projects/log.md"]
    assert report["deleted"] == 1
    assert not folder.exists()
    root_index = (config_home / "index.md").read_text(encoding="utf-8")
    assert "[[projects/index|Projects]]" not in root_index
    status = runner.invoke(cli_app, ["wiki", "status", *args], env=env)
    status_report = json.loads(status.stdout)["projects"][0]
    assert status_report["state"] == "current"
    assert status_report["writes"] == [] and status_report["deletes"] == []
