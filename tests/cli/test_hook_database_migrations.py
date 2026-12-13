"""Harness lifecycle hooks must not migrate or seed the database they borrow (#2276).

The Claude Code plugin's hook launchers resolve their own ``basic-memory`` runtime
from a PEP 723 dependency floor, so that runtime can be newer than the server the
user installed. Both runtimes share one database and one ``alembic_version`` row:
a hook-driven ``upgrade head`` moves the revision past an older server's migration
chain and that server then dies with ``Can't locate revision identified by ...``.

These tests drive the real local-ASGI path (no patches of ``_search_notes`` or
``bm_write``), so skipping the guard in ``db.get_or_create_db`` or in
``deps.db.get_engine_factory`` fails them.
"""

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from alembic import command
from starlette.requests import Request
from typer.testing import CliRunner

import basic_memory.config as config_module
from basic_memory import db
from basic_memory.cli.main import app as cli_app
from basic_memory.config import ConfigManager
from basic_memory.deps import get_engine_factory
from tests.test_note_content_migration import sqlite_alembic_config

runner = CliRunner()

# A schema revision older than this checkout's head: what an installed server
# that predates a plugin release would have.
OLDER_REVISION = "0044"


@pytest.fixture
def notes(tmp_path: Path) -> Path:
    """The project's notes directory, which config.json points at."""
    path = tmp_path / "notes"
    path.mkdir()
    return path


@pytest.fixture
def state(tmp_path: Path, notes: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An isolated data dir holding config.json and memory.db, never a real HOME."""
    home = tmp_path / "home"
    home.mkdir()
    config_dir = tmp_path / "state"
    config_dir.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("BASIC_MEMORY_CONFIG_DIR", str(config_dir))
    # ConfigManager caches by mtime/size; a config from another test's dir must
    # not answer for this one.
    monkeypatch.setattr(config_module, "_CONFIG_CACHE", None)
    monkeypatch.setattr(config_module, "_CONFIG_MTIME", None)
    monkeypatch.setattr(config_module, "_CONFIG_SIZE", None)
    (config_dir / "config.json").write_text(
        json.dumps({"projects": {"demo": {"path": str(notes)}}, "default_project": "demo"}),
        encoding="utf-8",
    )
    return config_dir


@pytest.fixture
def project_dir(tmp_path: Path) -> Path:
    """A Claude project directory mapping to the ``demo`` project."""
    project = tmp_path / "proj"
    (project / ".claude").mkdir(parents=True)
    (project / ".claude" / "settings.json").write_text(
        json.dumps({"basicMemory": {"primaryProject": "demo", "captureEvents": False}}),
        encoding="utf-8",
    )
    return project


@pytest.fixture
def transcript(tmp_path: Path) -> Path:
    """A Claude transcript with one real human turn."""
    path = tmp_path / "transcript.jsonl"
    lines: list[dict[str, Any]] = [
        {"message": {"role": "user", "content": "Fix the login bug"}, "type": "user"},
        {
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "Found the null check issue"}],
            },
            "type": "assistant",
        },
    ]
    path.write_text("\n".join(json.dumps(line) for line in lines), encoding="utf-8")
    return path


def _database_path(state: Path) -> Path:
    return state / "memory.db"


def _snapshot(database_path: Path) -> tuple[str, dict[str, int]]:
    """The schema revision and every regular table's row count.

    Whole-file comparison would be wrong: opening the database configures WAL.
    Virtual tables (the FTS index, ``vec0``) are skipped because a plain sqlite3
    connection cannot always select from them.
    """
    connection = sqlite3.connect(database_path)
    try:
        revision = connection.execute("select version_num from alembic_version").fetchone()[0]
        tables = [
            row[0]
            for row in connection.execute(
                "select name from sqlite_master where type = 'table'"
                " and name not like 'sqlite_%'"
                " and (sql is null or sql not like 'CREATE VIRTUAL TABLE%')"
            ).fetchall()
        ]
        counts = {
            table: connection.execute(f'select count(*) from "{table}"').fetchone()[0]
            for table in tables
        }
    finally:
        connection.close()
    return revision, counts


def _prepare_owned_database(database_path: Path) -> None:
    """Build the database the way an owning runtime leaves it.

    A server that has run here migrated the schema and initialized the search
    index; the hook must then still read the graph and write checkpoints.
    """
    command.upgrade(sqlite_alembic_config(database_path), "head")
    asyncio.run(db.run_migrations(ConfigManager().config, db.DatabaseType.FILESYSTEM))


def _seed_project_row(database_path: Path, notes: Path) -> None:
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "insert into project (external_id, name, permalink, path, is_active,"
            " is_default, created_at, updated_at, partition_position)"
            " values (?, ?, ?, ?, 1, 1, ?, ?, 0)",
            (
                "8c1e6d2a-0000-7000-8000-000000000001",
                "demo",
                "demo",
                str(notes),
                "2026-01-01 00:00:00",
                "2026-01-01 00:00:00",
            ),
        )
        connection.commit()
    finally:
        connection.close()


def _invoke(verb: str, project_dir: Path, **payload: Any):
    return runner.invoke(
        cli_app,
        ["hook", verb, "--harness", "claude", "--project-dir", str(project_dir)],
        input=json.dumps({"session_id": "s-4833", "cwd": str(project_dir), **payload}),
    )


def _cli_request() -> Request:
    """A request outside any API app, as the CLI's local-ASGI fallback resolves one."""
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [],
            "app": SimpleNamespace(state=SimpleNamespace()),
        }
    )


# --- An older database is left exactly as its owner left it ---


def test_session_start_leaves_an_older_database_untouched(
    state: Path, notes: Path, project_dir: Path
) -> None:
    database_path = _database_path(state)
    command.upgrade(sqlite_alembic_config(database_path), OLDER_REVISION)
    before = _snapshot(database_path)

    result = _invoke("session-start", project_dir)

    assert result.exit_code == 0, result.output
    assert _snapshot(database_path) == before
    # The documented fail-open brief: the older schema cannot answer the search,
    # and the hook says so instead of migrating the shared database.
    assert "Couldn't read from `demo`" in result.stdout


def test_pre_compact_leaves_an_older_database_untouched(
    state: Path, notes: Path, project_dir: Path, transcript: Path
) -> None:
    database_path = _database_path(state)
    command.upgrade(sqlite_alembic_config(database_path), OLDER_REVISION)
    before = _snapshot(database_path)

    result = _invoke("pre-compact", project_dir, transcript_path=str(transcript))

    assert result.exit_code == 0, result.output
    assert _snapshot(database_path) == before
    assert not list((notes / "sessions").glob("*.md"))


# --- A database the owning server prepared still works ---


def test_session_start_still_briefs_on_a_compatible_database(
    state: Path, notes: Path, project_dir: Path
) -> None:
    database_path = _database_path(state)
    _prepare_owned_database(database_path)
    _seed_project_row(database_path, notes)
    before = _snapshot(database_path)

    result = _invoke("session-start", project_dir)

    assert result.exit_code == 0, result.output
    assert "# Basic Memory" in result.stdout
    assert "Couldn't read from" not in result.stdout
    assert _snapshot(database_path) == before


def test_pre_compact_still_writes_a_checkpoint_on_a_compatible_database(
    state: Path, notes: Path, project_dir: Path, transcript: Path
) -> None:
    database_path = _database_path(state)
    _prepare_owned_database(database_path)
    _seed_project_row(database_path, notes)

    result = _invoke("pre-compact", project_dir, transcript_path=str(transcript))

    assert result.exit_code == 0, result.output
    checkpoints = list((notes / "sessions").glob("*.md"))
    assert len(checkpoints) == 1
    assert "Fix the login bug" in checkpoints[0].read_text(encoding="utf-8")


# --- The guard itself ---


def test_borrowed_database_scope_skips_migrations_and_seeding(state: Path) -> None:
    """Trigger: the hook verbs run inside this scope. Why/Outcome: see db.borrowed_database."""
    database_path = _database_path(state)
    reconcile_target = "basic_memory.services.initialization.reconcile_projects_with_config_once"

    async def exercise() -> None:
        # The owning path still migrates: the guard is opt-in, not a global change.
        with (
            patch.object(db, "run_migrations", new_callable=AsyncMock) as migrations,
            patch(reconcile_target, new_callable=AsyncMock) as reconcile,
        ):
            assert db.borrowing_database() is False
            await get_engine_factory(_cli_request())
            migrations.assert_awaited_once()
            reconcile.assert_awaited_once()

        await db.shutdown_db()

        with (
            patch.object(db, "run_migrations", new_callable=AsyncMock) as migrations,
            patch(reconcile_target, new_callable=AsyncMock) as reconcile,
        ):
            with db.borrowed_database():
                assert db.borrowing_database() is True
                await db.get_or_create_db(database_path)
                await get_engine_factory(_cli_request())
            migrations.assert_not_awaited()
            reconcile.assert_not_awaited()

        # The scope is left, not leaked.
        assert db.borrowing_database() is False

    asyncio.run(exercise())
