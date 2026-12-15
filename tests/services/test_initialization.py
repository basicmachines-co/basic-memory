"""Integration-style tests for the initialization service.

Goal: avoid brittle deep mocking; assert real behavior using the existing
test config + dual-backend fixtures.
"""

from __future__ import annotations

import asyncio

import pytest
from loguru import logger

from basic_memory import db
from basic_memory.config import BasicMemoryConfig, DatabaseBackend
from basic_memory.indexing.project_index_coordinator import ProjectIndexCoordinatorResult
from basic_memory.index.local_runtime import LocalWatchEventIndexRuntimeFactory
from basic_memory.index.local_schedulers import BackgroundEmbeddingRuntimeFactory
from basic_memory.models import Project
from basic_memory.repository.project_repository import ProjectRepository
from basic_memory.services.initialization import (
    ensure_initialization,
    initialize_database,
    initialize_file_indexing,
    reconcile_projects_with_config,
)
from typing import override


@pytest.mark.asyncio
async def test_initialize_database_creates_engine_and_allows_queries(app_config: BasicMemoryConfig):
    await db.shutdown_db()
    try:
        await initialize_database(app_config)

        engine, session_maker = await db.get_or_create_db(app_config.database_path)
        assert engine is not None
        assert session_maker is not None

        # Smoke query on the initialized DB
        async with db.scoped_session(session_maker) as session:
            result = await session.execute(db.text("SELECT 1"))
            assert result.scalar() == 1
    finally:
        await db.shutdown_db()


@pytest.mark.asyncio
async def test_initialize_database_raises_on_invalid_postgres_config(
    app_config: BasicMemoryConfig, config_manager
):
    """If config selects Postgres but has no DATABASE_URL, initialization should fail."""
    await db.shutdown_db()
    try:
        bad_config = app_config.model_copy(
            update={"database_backend": DatabaseBackend.POSTGRES, "database_url": None}
        )
        config_manager.save_config(bad_config)

        with pytest.raises(ValueError):
            await initialize_database(bad_config)
    finally:
        await db.shutdown_db()


@pytest.mark.asyncio
async def test_reconcile_projects_with_config_creates_projects_without_a_db_default(
    app_config: BasicMemoryConfig, config_manager, config_home
):
    await db.shutdown_db()
    try:
        # Ensure the configured paths exist
        proj_a = config_home / "proj-a"
        proj_b = config_home / "proj-b"
        proj_a.mkdir(parents=True, exist_ok=True)
        proj_b.mkdir(parents=True, exist_ok=True)

        from basic_memory.config import ProjectEntry

        updated = app_config.model_copy(
            update={
                "projects": {
                    "proj-a": ProjectEntry(path=str(proj_a)),
                    "proj-b": ProjectEntry(path=str(proj_b)),
                },
                "default_project": "proj-b",
            }
        )
        config_manager.save_config(updated)

        # Real DB init + reconcile
        await initialize_database(updated)
        await reconcile_projects_with_config(updated)

        _, session_maker = await db.get_or_create_db(
            updated.database_path, db_type=db.DatabaseType.FILESYSTEM
        )
        repo = ProjectRepository()

        async with db.scoped_session(session_maker) as session:
            active = await repo.get_active_projects(session)
            names = {p.name for p in active}
            assert names.issuperset({"proj-a", "proj-b"})

            # The default is a local preference: reconciliation creates the
            # projects but never mirrors the preference into the database.
            assert await repo.get_default_project(session) is None
    finally:
        await db.shutdown_db()


@pytest.mark.asyncio
async def test_reconcile_projects_with_config_swallow_errors(
    monkeypatch, app_config: BasicMemoryConfig
):
    """reconcile_projects_with_config should not raise if ProjectService sync fails."""
    await db.shutdown_db()
    try:
        await initialize_database(app_config)

        async def boom(self):  # noqa: ANN001
            raise ValueError("Project synchronization error")

        monkeypatch.setattr(
            "basic_memory.services.project_service.ProjectService.synchronize_projects",
            boom,
        )

        # Should not raise
        await reconcile_projects_with_config(app_config)
    finally:
        await db.shutdown_db()


def test_ensure_initialization_runs_and_cleans_up(app_config: BasicMemoryConfig, config_manager):
    # ensure_initialization uses asyncio.run; keep this test synchronous.
    ensure_initialization(app_config)

    # Must be cleaned up to avoid hanging processes.
    assert db._engine is None  # pyright: ignore [reportPrivateUsage]
    assert db._session_maker is None  # pyright: ignore [reportPrivateUsage]


class _FakeWatchService:
    """Captures init kwargs so tests can assert what the real service receives."""

    last_kwargs: dict[str, object] = {}

    def __init__(self, **kwargs):
        _FakeWatchService.last_kwargs = kwargs

    async def run(self):
        return None


def _disable_test_env_short_circuit(monkeypatch) -> None:
    """Bypass ``is_test_env`` so ``initialize_file_indexing`` actually runs.

    ``is_test_env`` returns True whenever pytest is running, which would cause
    ``initialize_file_indexing`` to return before constructing a WatchService.
    """
    monkeypatch.setattr(BasicMemoryConfig, "is_test_env", property(lambda self: False))


@pytest.mark.asyncio
async def test_initialize_file_indexing_passes_constrained_project_to_watch_service(
    app_config: BasicMemoryConfig, monkeypatch
):
    """``BASIC_MEMORY_MCP_PROJECT`` must reach the watch service, not just the
    one-shot background indexing. Otherwise multiple ``basic-memory mcp --project X``
    processes each spawn a watcher over every project and race on file writes.
    """
    _disable_test_env_short_circuit(monkeypatch)
    monkeypatch.setenv("BASIC_MEMORY_MCP_PROJECT", "target-project")
    monkeypatch.setattr("basic_memory.index.watch_service.WatchService", _FakeWatchService)
    _FakeWatchService.last_kwargs = {}

    await initialize_file_indexing(app_config, quiet=True)

    assert _FakeWatchService.last_kwargs.get("constrained_project") == "target-project"


@pytest.mark.asyncio
async def test_initialize_file_indexing_no_constraint_when_env_unset(
    app_config: BasicMemoryConfig, monkeypatch
):
    """With no env var set, the watch service is unconstrained."""
    _disable_test_env_short_circuit(monkeypatch)
    monkeypatch.delenv("BASIC_MEMORY_MCP_PROJECT", raising=False)
    monkeypatch.setattr("basic_memory.index.watch_service.WatchService", _FakeWatchService)
    _FakeWatchService.last_kwargs = {}

    await initialize_file_indexing(app_config, quiet=True)

    assert _FakeWatchService.last_kwargs.get("constrained_project") is None


@pytest.mark.asyncio
async def test_initialize_file_indexing_releases_startup_after_recovery(
    app_config: BasicMemoryConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The watch coordinator barrier is released before long-lived watching starts."""
    _disable_test_env_short_circuit(monkeypatch)
    recovery_complete = asyncio.Event()

    class RecoveryAwareWatchService(_FakeWatchService):
        @override
        async def run(self) -> None:
            assert recovery_complete.is_set()

    monkeypatch.setattr(
        "basic_memory.index.watch_service.WatchService",
        RecoveryAwareWatchService,
    )

    await initialize_file_indexing(
        app_config,
        quiet=True,
        recovery_complete=recovery_complete,
    )

    assert recovery_complete.is_set()


@pytest.mark.asyncio
async def test_initialize_file_indexing_wires_event_index_runtime_by_default(
    app_config: BasicMemoryConfig, monkeypatch
):
    """Watcher event indexing is the default startup path."""
    _disable_test_env_short_circuit(monkeypatch)
    monkeypatch.setattr("basic_memory.index.watch_service.WatchService", _FakeWatchService)
    _FakeWatchService.last_kwargs = {}

    await initialize_file_indexing(app_config, quiet=True)

    assert isinstance(
        _FakeWatchService.last_kwargs.get("event_index_runtime_factory"),
        LocalWatchEventIndexRuntimeFactory,
    )


@pytest.mark.asyncio
async def test_initialize_file_indexing_uses_project_index_runtime_for_initial_sync_by_default(
    app_config: BasicMemoryConfig, config_manager, config_home, monkeypatch
):
    """Default startup indexing uses project fanout instead of the legacy sync scan."""
    await db.shutdown_db()
    try:
        from basic_memory.config import ProjectEntry

        project_dir = config_home / "event-startup"
        project_dir.mkdir(parents=True, exist_ok=True)
        updated = app_config.model_copy(
            update={
                "projects": {"event-startup": ProjectEntry(path=str(project_dir))},
                "default_project": "event-startup",
            }
        )
        config_manager.save_config(updated)

        await initialize_database(updated)
        await reconcile_projects_with_config(updated)

        _disable_test_env_short_circuit(monkeypatch)
        monkeypatch.setattr("basic_memory.index.watch_service.WatchService", _FakeWatchService)
        monkeypatch.setenv("BASIC_MEMORY_MCP_PROJECT", "Event Startup")

        class RecordingProjectIndexRuntimeFactory:
            def __init__(self, *, read_cache: object) -> None:
                self.read_cache = read_cache

            async def runtime_for_project(self, project):  # noqa: ANN001
                return f"runtime:{project.name}"

        project_index_calls: list[tuple[str, str, bool]] = []

        async def run_project_index_for_project(  # noqa: ANN001
            project, *, runtime_factory, force_full=False
        ):
            runtime = await runtime_factory.runtime_for_project(project)
            project_index_calls.append((project.name, runtime, force_full))
            return ProjectIndexCoordinatorResult(
                total_files=0,
                enqueued_files=0,
                enqueued_batches=0,
                deleted_files=0,
            )

        monkeypatch.setattr(
            "basic_memory.index.local_project.LocalProjectIndexRuntimeFactory",
            RecordingProjectIndexRuntimeFactory,
        )
        monkeypatch.setattr(
            "basic_memory.index.local_project.run_local_project_index_for_project",
            run_project_index_for_project,
        )

        # The fake watcher returns at once; initialize_file_indexing still returns only
        # after the startup index it owns has finished.
        await initialize_file_indexing(updated, quiet=True)

        watch_kwargs = _FakeWatchService.last_kwargs
        # The watcher's catch-up embeds in the background around the same runtime (#1979).
        watch_runtime_factory = watch_kwargs["project_index_runtime_factory"]
        assert isinstance(watch_runtime_factory, BackgroundEmbeddingRuntimeFactory)
        assert isinstance(
            watch_runtime_factory.runtime_factory, RecordingProjectIndexRuntimeFactory
        )
        initial_projects = watch_kwargs["initial_projects"]
        assert isinstance(initial_projects, list)
        assert len(initial_projects) == 1
        assert isinstance(initial_projects[0], Project)
        assert initial_projects[0].name == "event-startup"
        assert project_index_calls == [("event-startup", "runtime:event-startup", False)]
    finally:
        await db.shutdown_db()


@pytest.mark.asyncio
async def test_initialize_file_indexing_skips_project_with_non_absolute_path(
    app_config: BasicMemoryConfig, config_manager, config_home, monkeypatch
):
    """Projects without an absolute local path are excluded from background indexing (issue #949).

    A config entry of ``{"path": ""}`` defaults to LOCAL mode and is not
    recognized as cloud, yet Path("") resolves to the process cwd. Indexing it
    would inject frontmatter into unrelated files, so it must be skipped.
    """
    await db.shutdown_db()
    try:
        from basic_memory.config import ProjectEntry

        good = config_home / "good"
        good.mkdir(parents=True, exist_ok=True)

        updated = app_config.model_copy(
            update={
                "projects": {
                    "good": ProjectEntry(path=str(good)),
                    # No mode -> defaults to LOCAL, empty (cwd-relative) path.
                    "empty-path": ProjectEntry(path=""),
                },
                "default_project": "good",
            }
        )
        config_manager.save_config(updated)

        await initialize_database(updated)
        await reconcile_projects_with_config(updated)

        _disable_test_env_short_circuit(monkeypatch)
        monkeypatch.setattr("basic_memory.index.watch_service.WatchService", _FakeWatchService)

        infos: list[str] = []
        monkeypatch.setattr(
            "basic_memory.services.initialization.logger.info",
            lambda message, *args, **kwargs: infos.append(message),
        )

        await initialize_file_indexing(updated, quiet=True)

        skip_logs = [m for m in infos if "not locally indexable" in m]
        assert skip_logs, "expected a skip log for the empty-path project"
        assert "empty-path" in skip_logs[0]
        assert "good" not in skip_logs[0]
    finally:
        await db.shutdown_db()


@pytest.mark.asyncio
async def test_a_failed_startup_index_leaves_the_watcher_running(
    app_config: BasicMemoryConfig, config_manager, config_home, monkeypatch
):
    """One project's failed startup index must not stop file watching for every project.

    The startup indexes and the watcher share one task group, so an index failure that
    escaped its task would cancel the watcher. The index of a project whose root is a
    regular file fails for real; the watcher keeps running until it finishes on its own.
    """
    await db.shutdown_db()
    try:
        from basic_memory.config import ProjectEntry

        watched = config_home / "watched"
        watched.mkdir(parents=True, exist_ok=True)
        not_a_directory = config_home / "not-a-directory"
        not_a_directory.write_text("a file where a project root should be\n")
        updated = app_config.model_copy(
            update={
                "projects": {
                    "watched": ProjectEntry(path=str(watched)),
                    "broken": ProjectEntry(path=str(not_a_directory)),
                },
                "default_project": "watched",
            }
        )
        config_manager.save_config(updated)
        await initialize_database(updated)
        await reconcile_projects_with_config(updated)

        index_failed = asyncio.Event()

        def record_index_failure(message) -> None:  # noqa: ANN001
            if "Error in background project index for project broken" in str(message):
                index_failed.set()

        sink_id = logger.add(record_index_failure, level="ERROR")

        class WatchUntilTheIndexFails(_FakeWatchService):
            finished = False

            @override
            async def run(self) -> None:
                await index_failed.wait()
                # Still running after the failure: the task group did not cancel it.
                WatchUntilTheIndexFails.finished = True

        _disable_test_env_short_circuit(monkeypatch)
        monkeypatch.setattr(
            "basic_memory.index.watch_service.WatchService", WatchUntilTheIndexFails
        )
        try:
            async with asyncio.timeout(60):
                await initialize_file_indexing(updated, quiet=True)
        finally:
            logger.remove(sink_id)

        assert WatchUntilTheIndexFails.finished
    finally:
        await db.shutdown_db()


@pytest.mark.asyncio
async def test_recover_project_materializations_writes_stuck_file(
    session_maker,
    test_project,
    sample_entity,
):
    """Startup recovery re-writes a note whose file write a crash left unfinished."""
    from datetime import UTC, datetime

    from basic_memory.repository.note_content_repository import (
        AcceptedNoteContentWrite,
        NoteContentRepository,
    )
    from basic_memory.services.initialization import recover_project_materializations

    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        await repository.accept_write(
            session,
            AcceptedNoteContentWrite(
                entity_id=sample_entity.id,
                markdown_content="# Recovered on startup\n",
                db_version=1,
                db_checksum="db-checksum-1",
                last_source="api",
                updated_at=datetime.now(UTC),
            ),
        )
        row = await repository.select_by_id(session, sample_entity.id)
        assert row is not None
        row.file_write_status = "writing"
        await session.flush()

    await recover_project_materializations(test_project, session_maker)

    from pathlib import Path

    written = Path(test_project.path) / sample_entity.file_path
    assert written.read_text(encoding="utf-8") == "# Recovered on startup\n"

    async with db.scoped_session(session_maker) as session:
        row = await repository.get_by_entity_id(session, sample_entity.id)
    assert row is not None
    assert row.file_write_status == "synced"
