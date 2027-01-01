"""Tests for `bm reindex` CLI wiring."""

import asyncio
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import override
from unittest.mock import AsyncMock

import pytest
import typer
from sqlalchemy import text
from typer.testing import CliRunner

from basic_memory import db
from basic_memory.cli.app import app
from basic_memory.config import DatabaseBackend, ProjectEntry, ProjectMode
from basic_memory.indexing.models import (
    IndexFileBatchJobResult,
    IndexFileJobResult,
    IndexFileJobStatus,
)
from basic_memory.indexing.project_index_coordinator import ProjectIndexCoordinatorResult
from basic_memory.repository.semantic_errors import VectorDimensionsMismatchError
import basic_memory.cli.commands.db as db_cmd  # noqa: F401


runner = CliRunner()


def _vector_stats(
    *,
    total_entities: int,
    embedded: int,
    skipped: int,
    errors: int,
    deferred: int = 0,
    sample_errors: tuple[str, ...] = (),
    search_rows_restored: int = 0,
) -> dict[str, object]:
    return {
        "total_entities": total_entities,
        "embedded": embedded,
        "skipped": skipped,
        "errors": errors,
        "deferred": deferred,
        "sample_errors": sample_errors,
        "vector_index": "milvus",
        "embedding_model": "FastEmbedEmbeddingProvider:BAAI/bge-small-en-v1.5",
        "search_rows_restored": search_rows_restored,
    }


def _stub_app_config() -> SimpleNamespace:
    """Build the minimal config surface the CLI reindex path expects."""
    return SimpleNamespace(
        database_path=Path("/tmp/basic-memory.db"),
        get_project_mode=lambda project_name: None,
        # app_callback reads this to decide whether to install the uvloop policy.
        database_backend=DatabaseBackend.SQLITE,
    )


def _configure_reindex_cli(monkeypatch, app_config: SimpleNamespace) -> None:
    """Keep CLI tests focused on reindex wiring instead of full app startup."""
    monkeypatch.setattr("basic_memory.cli.app.init_cli_logging", lambda: None)
    monkeypatch.setattr("basic_memory.cli.app.maybe_show_init_line", lambda *_args: None)
    monkeypatch.setattr("basic_memory.cli.app.maybe_show_cloud_promo", lambda *_args: None)
    monkeypatch.setattr("basic_memory.cli.app.maybe_run_periodic_auto_update", lambda *_args: None)
    monkeypatch.setattr(
        "basic_memory.cli.app.CliContainer.create",
        lambda: SimpleNamespace(config=app_config, mode=SimpleNamespace(is_cloud=False)),
    )
    monkeypatch.setattr(
        db_cmd,
        "ConfigManager",
        lambda: SimpleNamespace(config=app_config),
    )


def _configure_embedding_runtime(
    monkeypatch,
    session_maker,
    stats: Mapping[str, object],
    *,
    reindex_error: Exception | None = None,
    reindex_calls: list[dict[str, object]] | None = None,
) -> tuple[SimpleNamespace, AsyncMock, list[str]]:
    """Install the runtime boundaries needed to exercise the real reindex command."""
    app_config = _stub_app_config()
    project = SimpleNamespace(id=1, name="foo", permalink="foo", path="/tmp/foo")
    printed_lines: list[str] = []
    project_index = AsyncMock(
        return_value=ProjectIndexCoordinatorResult(
            total_files=1,
            enqueued_files=1,
            enqueued_batches=1,
            deleted_files=0,
        )
    )

    class StubProjectRepository:
        async def get_active_projects(self, session):
            return [project]

    class StubSearchService:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def reindex_vectors(
            self,
            *,
            progress_callback=None,
            force_full: bool = False,
            allow_shared_storage_rebuild: bool = False,
        ):
            if reindex_calls is not None:
                reindex_calls.append(
                    {
                        "force_full": force_full,
                        "allow_shared_storage_rebuild": allow_shared_storage_rebuild,
                    }
                )
            if reindex_error is not None:
                raise reindex_error
            return dict(stats)

    class SilentProgress:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args) -> bool:
            return False

        def add_task(self, *args, **kwargs) -> int:
            return 1

        def update(self, *args, **kwargs) -> None:
            pass

    _configure_reindex_cli(monkeypatch, app_config)
    monkeypatch.setattr(db_cmd, "run_with_cleanup", lambda coro: asyncio.run(coro))
    monkeypatch.setattr(
        "basic_memory.services.initialization.reconcile_projects_with_config",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "basic_memory.services.initialization.recover_project_materializations",
        AsyncMock(),
    )
    monkeypatch.setattr(
        "basic_memory.db.get_or_create_db",
        AsyncMock(return_value=(None, session_maker)),
    )
    monkeypatch.setattr("basic_memory.db.shutdown_db", AsyncMock())
    monkeypatch.setattr("basic_memory.repository.ProjectRepository", StubProjectRepository)
    monkeypatch.setattr(
        "basic_memory.index.local_project.run_local_project_index_for_project",
        project_index,
    )
    monkeypatch.setattr(
        "basic_memory.repository.search_repository.create_search_repository",
        lambda *args, **kwargs: object(),
    )
    monkeypatch.setattr("basic_memory.repository.EntityRepository", lambda *a, **k: object())
    monkeypatch.setattr(
        "basic_memory.markdown.entity_parser.EntityParser",
        lambda *a, **k: object(),
    )
    monkeypatch.setattr(
        "basic_memory.markdown.markdown_processor.MarkdownProcessor",
        lambda *a, **k: object(),
    )
    monkeypatch.setattr(
        "basic_memory.services.file_service.FileService",
        lambda *a, **k: object(),
    )
    monkeypatch.setattr("basic_memory.services.search_service.SearchService", StubSearchService)
    monkeypatch.setattr(db_cmd, "Progress", SilentProgress)
    monkeypatch.setattr(
        db_cmd.console,
        "print",
        lambda message="", *args, **kwargs: printed_lines.append(str(message)),
    )
    return app_config, project_index, printed_lines


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        # Bare `reindex` refreshes search and embeddings incrementally.
        ([], {"search": True, "embeddings": True, "full": False, "project": None}),
        # `--full` widens the same default pair to a full rebuild.
        (["--full"], {"search": True, "embeddings": True, "full": True, "project": None}),
        # `--search` narrows a full rebuild to search rows only.
        (
            ["--full", "--search"],
            {"search": True, "embeddings": False, "full": True, "project": None},
        ),
        # `--embeddings` narrows to embeddings without leaving incremental mode.
        (["--embeddings"], {"search": False, "embeddings": True, "full": False, "project": None}),
    ],
)
def test_reindex_maps_flags_to_reindex_options(
    monkeypatch, argv: list[str], expected: dict[str, object]
) -> None:
    app_config = _stub_app_config()
    _configure_reindex_cli(monkeypatch, app_config)
    captured: dict[str, object] = {}

    async def _stub_reindex(app_config, *, search: bool, embeddings: bool, full: bool, project):
        captured.update(
            {
                "app_config": app_config,
                "search": search,
                "embeddings": embeddings,
                "full": full,
                "project": project,
            }
        )

    monkeypatch.setattr(db_cmd, "_reindex", _stub_reindex)
    monkeypatch.setattr(db_cmd, "run_with_cleanup", lambda coro: asyncio.run(coro))

    result = runner.invoke(app, ["reindex", *argv])

    assert result.exit_code == 0
    assert captured == {"app_config": app_config, **expected}


@pytest.mark.asyncio
async def test_reindex_project_full_uses_core_project_index_and_reports_summary(
    monkeypatch,
    session_maker,
):
    app_config = _stub_app_config()
    project = SimpleNamespace(id=1, name="foo", permalink="foo", path="/tmp/foo")
    project_index = AsyncMock(
        return_value=ProjectIndexCoordinatorResult(
            total_files=3,
            enqueued_files=2,
            enqueued_batches=1,
            deleted_files=1,
        )
    )
    printed_lines: list[str] = []

    class StubProjectRepository:
        async def get_active_projects(self, session):
            return [project]

    # _reindex imports its database/index dependencies at call time (#886),
    # so stubs target the source modules instead of db_cmd attributes.
    monkeypatch.setattr(
        "basic_memory.services.initialization.reconcile_projects_with_config", AsyncMock()
    )
    monkeypatch.setattr(
        "basic_memory.db.get_or_create_db",
        AsyncMock(return_value=(None, session_maker)),
    )
    monkeypatch.setattr("basic_memory.db.shutdown_db", AsyncMock())
    monkeypatch.setattr("basic_memory.repository.ProjectRepository", StubProjectRepository)
    monkeypatch.setattr(
        "basic_memory.index.local_project.run_local_project_index_for_project",
        project_index,
    )
    monkeypatch.setattr(
        db_cmd.console,
        "print",
        lambda message="", *args, **kwargs: printed_lines.append(str(message)),
    )

    await db_cmd._reindex(
        app_config,
        search=True,
        embeddings=False,
        full=True,
        project="foo",
    )

    project_index.assert_awaited_once()
    index_call = project_index.await_args
    assert index_call is not None
    assert index_call.args[0] == project
    assert index_call.kwargs["force_full"] is True
    # Search-only reindex must not run the embedding provider via the project index.
    assert index_call.kwargs["embeddings"] is False
    assert any("project index" in line for line in printed_lines)
    assert any("3 observed, 2 indexed, 0 failed, 1 deleted" in line for line in printed_lines)


@pytest.mark.asyncio
async def test_reindex_embeddings_only_full_passes_force_full_to_vector_reindex(
    monkeypatch,
    session_maker,
):
    app_config = _stub_app_config()
    project = SimpleNamespace(id=1, name="foo", permalink="foo", path="/tmp/foo")
    printed_lines: list[str] = []
    vector_reindex_calls: list[dict[str, object]] = []

    class StubProjectRepository:
        async def get_active_projects(self, session):
            return [project]

    class StubSearchService:
        def __init__(self, search_repository, entity_repository, file_service, *, session_maker):
            self.search_repository = search_repository
            self.entity_repository = entity_repository
            self.file_service = file_service
            self.session_maker = session_maker

        async def reindex_vectors(
            self,
            *,
            progress_callback=None,
            force_full: bool = False,
            allow_shared_storage_rebuild: bool = False,
        ):
            vector_reindex_calls.append(
                {
                    "progress_callback": progress_callback,
                    "force_full": force_full,
                    "allow_shared_storage_rebuild": allow_shared_storage_rebuild,
                }
            )
            return _vector_stats(total_entities=2, embedded=2, skipped=0, errors=0)

    class SilentProgress:
        def __init__(self, *args, **kwargs):
            self.tasks: dict[int, SimpleNamespace] = {}

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def add_task(self, description, total=None):
            self.tasks[1] = SimpleNamespace(total=total, description=description)
            return 1

        def update(self, task_id, **kwargs):
            if "total" in kwargs:
                self.tasks[task_id].total = kwargs["total"]

    # _reindex imports its database/sync dependencies at call time (#886),
    # so stubs target the source modules instead of db_cmd attributes.
    monkeypatch.setattr(
        "basic_memory.services.initialization.reconcile_projects_with_config", AsyncMock()
    )
    monkeypatch.setattr(
        "basic_memory.db.get_or_create_db",
        AsyncMock(return_value=(None, session_maker)),
    )
    monkeypatch.setattr("basic_memory.db.shutdown_db", AsyncMock())
    monkeypatch.setattr("basic_memory.repository.ProjectRepository", StubProjectRepository)
    monkeypatch.setattr(
        "basic_memory.repository.search_repository.create_search_repository",
        lambda *args, **kwargs: object(),
    )
    monkeypatch.setattr(
        "basic_memory.repository.EntityRepository", lambda *args, **kwargs: object()
    )
    monkeypatch.setattr(
        "basic_memory.markdown.entity_parser.EntityParser",
        lambda *args, **kwargs: object(),
    )
    monkeypatch.setattr(
        "basic_memory.markdown.markdown_processor.MarkdownProcessor",
        lambda *args, **kwargs: object(),
    )
    monkeypatch.setattr(
        "basic_memory.services.file_service.FileService", lambda *args, **kwargs: object()
    )
    monkeypatch.setattr("basic_memory.services.search_service.SearchService", StubSearchService)
    monkeypatch.setattr(db_cmd, "Progress", SilentProgress)
    monkeypatch.setattr(
        db_cmd.console,
        "print",
        lambda message="", *args, **kwargs: printed_lines.append(str(message)),
    )

    await db_cmd._reindex(
        app_config,
        search=False,
        embeddings=True,
        full=True,
        project="foo",
    )

    assert len(vector_reindex_calls) == 1
    assert vector_reindex_calls[0]["force_full"] is True
    # A `--project` run re-embeds one project, so it never consents to recreating the
    # shared vector storage another project may still hold vectors in (#2365).
    assert vector_reindex_calls[0]["allow_shared_storage_rebuild"] is False
    assert callable(vector_reindex_calls[0]["progress_callback"])
    assert any("full rebuild" in line for line in printed_lines)


@pytest.mark.asyncio
async def test_reindex_embeddings_only_warns_when_project_has_no_indexed_entities(
    monkeypatch,
    session_maker,
):
    """Embeddings-only mode explains that it cannot discover project files."""
    app_config = _stub_app_config()
    project = SimpleNamespace(id=1, name="foo", permalink="foo", path="/tmp/foo")
    printed_lines: list[str] = []

    class StubProjectRepository:
        async def get_active_projects(self, session):
            return [project]

    class StubSearchService:
        def __init__(self, search_repository, entity_repository, file_service, *, session_maker):
            pass

        async def reindex_vectors(
            self,
            *,
            progress_callback=None,
            force_full: bool = False,
            allow_shared_storage_rebuild: bool = False,
        ):
            return _vector_stats(total_entities=0, embedded=0, skipped=0, errors=0)

    class SilentProgress:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def add_task(self, description, total=None):
            return 1

        def update(self, task_id, **kwargs):
            pass

    monkeypatch.setattr(
        "basic_memory.services.initialization.reconcile_projects_with_config", AsyncMock()
    )
    monkeypatch.setattr(
        "basic_memory.db.get_or_create_db",
        AsyncMock(return_value=(None, session_maker)),
    )
    monkeypatch.setattr("basic_memory.db.shutdown_db", AsyncMock())
    monkeypatch.setattr("basic_memory.repository.ProjectRepository", StubProjectRepository)
    monkeypatch.setattr(
        "basic_memory.repository.search_repository.create_search_repository",
        lambda *args, **kwargs: object(),
    )
    monkeypatch.setattr(
        "basic_memory.repository.EntityRepository", lambda *args, **kwargs: object()
    )
    monkeypatch.setattr(
        "basic_memory.markdown.entity_parser.EntityParser",
        lambda *args, **kwargs: object(),
    )
    monkeypatch.setattr(
        "basic_memory.markdown.markdown_processor.MarkdownProcessor",
        lambda *args, **kwargs: object(),
    )
    monkeypatch.setattr(
        "basic_memory.services.file_service.FileService", lambda *args, **kwargs: object()
    )
    monkeypatch.setattr("basic_memory.services.search_service.SearchService", StubSearchService)
    monkeypatch.setattr(db_cmd, "Progress", SilentProgress)
    monkeypatch.setattr(
        db_cmd.console,
        "print",
        lambda message="", *args, **kwargs: printed_lines.append(str(message)),
    )

    await db_cmd._reindex(
        app_config,
        search=False,
        embeddings=True,
        full=False,
        project="foo",
    )

    output = "\n".join(printed_lines)
    assert "0 entities embedded" in output
    assert "No indexed entities found" in output
    assert "--embeddings" in output
    assert "bm reindex" in output


@pytest.mark.asyncio
async def test_reindex_recovers_stuck_materializations_before_scan(monkeypatch, session_maker):
    """The scan reconciles deletes against the filesystem, so a note whose accepted
    file write a crash left stuck ('writing'/'pending'/'failed') would be destroyed
    as a missing file. Recovery must re-drive stuck rows before each project scan."""
    app_config = _stub_app_config()
    projects = [
        SimpleNamespace(id=1, name="foo", permalink="foo", path="/tmp/foo"),
        SimpleNamespace(id=2, name="bar", permalink="bar", path="/tmp/bar"),
    ]
    call_order: list[str] = []

    class StubProjectRepository:
        async def get_active_projects(self, session):
            return projects

    async def record_recover(project, session_maker_arg):
        assert session_maker_arg is session_maker
        call_order.append(f"recover:{project.name}")

    async def record_project_index(project, *, runtime_factory, force_full, embeddings):
        call_order.append(f"index:{project.name}")
        return ProjectIndexCoordinatorResult(
            total_files=0, enqueued_files=0, enqueued_batches=0, deleted_files=0
        )

    # _reindex imports its database/index dependencies at call time (#886),
    # so stubs target the source modules instead of db_cmd attributes.
    monkeypatch.setattr(
        "basic_memory.services.initialization.reconcile_projects_with_config", AsyncMock()
    )
    monkeypatch.setattr(
        "basic_memory.services.initialization.recover_project_materializations",
        record_recover,
    )
    monkeypatch.setattr(
        "basic_memory.db.get_or_create_db",
        AsyncMock(return_value=(None, session_maker)),
    )
    monkeypatch.setattr("basic_memory.db.shutdown_db", AsyncMock())
    monkeypatch.setattr("basic_memory.repository.ProjectRepository", StubProjectRepository)
    monkeypatch.setattr(
        "basic_memory.index.local_project.run_local_project_index_for_project",
        record_project_index,
    )
    monkeypatch.setattr(db_cmd.console, "print", lambda *args, **kwargs: None)

    await db_cmd._reindex(app_config, search=True, embeddings=False, full=False, project=None)

    # Recovery runs before the delete-reconciling scan, per project.
    assert call_order == ["recover:foo", "index:foo", "recover:bar", "index:bar"]


@pytest.mark.asyncio
async def test_reindex_search_converges_seeded_db_fts_divergence(
    monkeypatch,
    session_maker,
    app_config,
    test_project,
    test_graph,
):
    """An unchanged file's orphaned FTS row converges through reindex --search alone."""
    printed_lines: list[str] = []

    async with db.scoped_session(session_maker) as session:
        orphaned_observation_id = await session.scalar(
            text(
                "SELECT id FROM search_index "
                "WHERE project_id = :project_id AND type = 'observation' "
                "ORDER BY id LIMIT 1"
            ),
            {"project_id": test_project.id},
        )
        assert orphaned_observation_id is not None
        await session.execute(
            text("DELETE FROM observation WHERE project_id = :project_id AND id = :row_id"),
            {"project_id": test_project.id, "row_id": orphaned_observation_id},
        )

    class StubProjectRepository:
        async def get_active_projects(self, session):
            return [test_project]

    project_index = AsyncMock(
        return_value=ProjectIndexCoordinatorResult(
            total_files=0,
            enqueued_files=0,
            enqueued_batches=0,
            deleted_files=0,
        )
    )
    monkeypatch.setattr(
        "basic_memory.services.initialization.reconcile_projects_with_config", AsyncMock()
    )
    monkeypatch.setattr(
        "basic_memory.services.initialization.recover_project_materializations", AsyncMock()
    )
    monkeypatch.setattr(
        "basic_memory.db.get_or_create_db",
        AsyncMock(return_value=(None, session_maker)),
    )
    monkeypatch.setattr("basic_memory.db.shutdown_db", AsyncMock())
    monkeypatch.setattr("basic_memory.repository.ProjectRepository", StubProjectRepository)
    monkeypatch.setattr(
        "basic_memory.index.local_project.run_local_project_index_for_project",
        project_index,
    )
    monkeypatch.setattr(
        db_cmd.console,
        "print",
        lambda message="", *args, **kwargs: printed_lines.append(str(message)),
    )

    await db_cmd._reindex(
        app_config,
        search=True,
        embeddings=False,
        full=False,
        project=test_project.name,
    )

    project_index.assert_awaited_once()
    async with db.scoped_session(session_maker) as session:
        orphaned_search_row_count = await session.scalar(
            text(
                "SELECT COUNT(*) FROM search_index "
                "WHERE project_id = :project_id AND type = 'observation' AND id = :row_id"
            ),
            {"project_id": test_project.id, "row_id": orphaned_observation_id},
        )
    assert orphaned_search_row_count == 0
    assert any("1 stale search rows purged" in line for line in printed_lines)


@pytest.mark.asyncio
async def test_reindex_search_wires_stale_row_purge(
    monkeypatch,
    session_maker,
    app_config,
    test_project,
):
    """The search-only CLI path calls the lightweight repository reconciliation seam."""
    printed_lines: list[str] = []

    class StubProjectRepository:
        async def get_active_projects(self, session):
            return [test_project]

    project_index = AsyncMock(
        return_value=ProjectIndexCoordinatorResult(
            total_files=0,
            enqueued_files=0,
            enqueued_batches=0,
            deleted_files=0,
        )
    )
    purge_stale_rows = AsyncMock(return_value=3)
    monkeypatch.setattr(
        "basic_memory.services.initialization.reconcile_projects_with_config", AsyncMock()
    )
    monkeypatch.setattr(
        "basic_memory.services.initialization.recover_project_materializations", AsyncMock()
    )
    monkeypatch.setattr(
        "basic_memory.db.get_or_create_db",
        AsyncMock(return_value=(None, session_maker)),
    )
    monkeypatch.setattr("basic_memory.db.shutdown_db", AsyncMock())
    monkeypatch.setattr("basic_memory.repository.ProjectRepository", StubProjectRepository)
    monkeypatch.setattr(
        "basic_memory.index.local_project.run_local_project_index_for_project",
        project_index,
    )
    monkeypatch.setattr(
        "basic_memory.repository.search_repository_base.purge_stale_search_index_rows",
        purge_stale_rows,
    )
    monkeypatch.setattr(
        db_cmd.console,
        "print",
        lambda message="", *args, **kwargs: printed_lines.append(str(message)),
    )

    await db_cmd._reindex(
        app_config,
        search=True,
        embeddings=False,
        full=False,
        project=test_project.name,
    )

    purge_stale_rows.assert_awaited_once_with(session_maker, test_project.id)
    assert any("3 stale search rows purged" in line for line in printed_lines)


@pytest.mark.asyncio
async def test_reindex_search_purges_deleted_text_after_stale_row_sweep(
    monkeypatch,
    session_maker,
    app_config,
    test_project,
):
    """reindex --search follows a non-empty stale-row sweep with a deleted-text purge (#2405)."""
    printed_lines: list[str] = []

    class StubProjectRepository:
        async def get_active_projects(self, session):
            return [test_project]

    project_index = AsyncMock(
        return_value=ProjectIndexCoordinatorResult(
            total_files=0,
            enqueued_files=0,
            enqueued_batches=0,
            deleted_files=0,
        )
    )
    purge_stale_rows = AsyncMock(return_value=1)
    purge_deleted_text = AsyncMock()
    monkeypatch.setattr(
        "basic_memory.services.initialization.reconcile_projects_with_config", AsyncMock()
    )
    monkeypatch.setattr(
        "basic_memory.services.initialization.recover_project_materializations", AsyncMock()
    )
    monkeypatch.setattr(
        "basic_memory.db.get_or_create_db",
        AsyncMock(return_value=(None, session_maker)),
    )
    monkeypatch.setattr("basic_memory.db.shutdown_db", AsyncMock())
    monkeypatch.setattr("basic_memory.repository.ProjectRepository", StubProjectRepository)
    monkeypatch.setattr(
        "basic_memory.index.local_project.run_local_project_index_for_project",
        project_index,
    )
    monkeypatch.setattr(
        "basic_memory.repository.search_repository_base.purge_stale_search_index_rows",
        purge_stale_rows,
    )
    monkeypatch.setattr(
        "basic_memory.repository.sqlite_search_repository.purge_deleted_search_text",
        purge_deleted_text,
    )
    monkeypatch.setattr(
        db_cmd.console,
        "print",
        lambda message="", *args, **kwargs: printed_lines.append(str(message)),
    )

    await db_cmd._reindex(
        app_config,
        search=True,
        embeddings=False,
        full=False,
        project=test_project.name,
    )

    purge_deleted_text.assert_awaited_once_with(
        session_maker, secure_delete_enabled=app_config.sqlite_secure_delete
    )


@pytest.mark.asyncio
async def test_reindex_full_does_not_double_embed(monkeypatch, session_maker):
    """A full reindex (search + embeddings) must embed once: the FTS rebuild runs
    with embeddings=False so only the explicit vector phase calls the provider."""
    app_config = _stub_app_config()
    project = SimpleNamespace(id=1, name="foo", permalink="foo", path="/tmp/foo")
    vector_reindex_calls: list[dict[str, object]] = []
    project_index = AsyncMock(
        return_value=ProjectIndexCoordinatorResult(
            total_files=1, enqueued_files=1, enqueued_batches=1, deleted_files=0
        )
    )

    class StubProjectRepository:
        async def get_active_projects(self, session):
            return [project]

    class StubSearchService:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def reindex_vectors(
            self,
            *,
            progress_callback=None,
            force_full: bool = False,
            allow_shared_storage_rebuild: bool = False,
        ):
            vector_reindex_calls.append(
                {
                    "force_full": force_full,
                    "allow_shared_storage_rebuild": allow_shared_storage_rebuild,
                }
            )
            return _vector_stats(total_entities=1, embedded=1, skipped=0, errors=0)

    class SilentProgress:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args) -> bool:
            return False

        def add_task(self, *args, **kwargs) -> int:
            return 1

        def update(self, *args, **kwargs) -> None:
            pass

    monkeypatch.setattr(
        "basic_memory.services.initialization.reconcile_projects_with_config", AsyncMock()
    )
    monkeypatch.setattr(
        "basic_memory.db.get_or_create_db", AsyncMock(return_value=(None, session_maker))
    )
    monkeypatch.setattr("basic_memory.db.shutdown_db", AsyncMock())
    monkeypatch.setattr("basic_memory.repository.ProjectRepository", StubProjectRepository)
    monkeypatch.setattr(
        "basic_memory.index.local_project.run_local_project_index_for_project", project_index
    )
    monkeypatch.setattr(
        "basic_memory.repository.search_repository.create_search_repository",
        lambda *args, **kwargs: object(),
    )
    monkeypatch.setattr("basic_memory.repository.EntityRepository", lambda *a, **k: object())
    monkeypatch.setattr(
        "basic_memory.markdown.entity_parser.EntityParser", lambda *a, **k: object()
    )
    monkeypatch.setattr(
        "basic_memory.markdown.markdown_processor.MarkdownProcessor", lambda *a, **k: object()
    )
    monkeypatch.setattr("basic_memory.services.file_service.FileService", lambda *a, **k: object())
    monkeypatch.setattr("basic_memory.services.search_service.SearchService", StubSearchService)
    monkeypatch.setattr(db_cmd, "Progress", SilentProgress)
    monkeypatch.setattr(db_cmd.console, "print", lambda message="", *a, **k: None)

    await db_cmd._reindex(app_config, search=True, embeddings=True, full=True, project="foo")

    # FTS rebuild ran without embeddings; only the explicit phase embedded (once).
    project_index.assert_awaited_once()
    index_call = project_index.await_args
    assert index_call is not None
    assert index_call.kwargs["embeddings"] is False
    assert len(vector_reindex_calls) == 1
    assert vector_reindex_calls[0]["force_full"] is True
    # `--project foo` re-embeds one project, so the shared vector table is not its to drop.
    assert vector_reindex_calls[0]["allow_shared_storage_rebuild"] is False


def test_reindex_unscoped_full_consents_to_recreating_shared_storage(monkeypatch, session_maker):
    """An un-scoped `--full` rebuild walks every project, so it owns the shared storage.

    sqlite-vec storage is one table typed by a single size for every project in the
    database, so only a run that re-embeds them all may recreate it (#2365).
    """
    reindex_calls: list[dict[str, object]] = []
    _configure_embedding_runtime(
        monkeypatch,
        session_maker,
        _vector_stats(total_entities=1, embedded=1, skipped=0, errors=0),
        reindex_calls=reindex_calls,
    )

    result = runner.invoke(app, ["reindex", "--full"])

    assert result.exit_code == 0, result.output
    assert reindex_calls == [{"force_full": True, "allow_shared_storage_rebuild": True}]


def test_reindex_refuses_a_project_scoped_mismatch_rebuild(monkeypatch, session_maker):
    """The repository's refusal is printed with both sizes and exits 1 (#2365).

    A project-scoped full embedding rebuild cannot recreate a vector table another
    project still holds vectors in, so the CLI reports the refusal and how to rebuild
    instead of failing with a traceback.
    """
    refusal = VectorDimensionsMismatchError(
        "SQLite vector storage holds 1024-dimensional vectors, but the configured "
        "embedding model produces 384. Nothing was deleted: this database's vector table "
        "is shared, and these other projects still hold vectors in it: neighbour-project. "
        "Rebuild every project with `bm reindex --embeddings --full` (no `--project`), or "
        "restore the embedding model that produced 1024-dimensional vectors."
    )
    reindex_calls: list[dict[str, object]] = []
    _app_config, _project_index, printed_lines = _configure_embedding_runtime(
        monkeypatch,
        session_maker,
        _vector_stats(total_entities=1, embedded=0, skipped=0, errors=0),
        reindex_error=refusal,
        reindex_calls=reindex_calls,
    )

    result = runner.invoke(app, ["reindex", "--embeddings", "--full", "--project", "foo"])

    assert result.exit_code == 1
    output = "\n".join(printed_lines)
    assert "refused" in output
    assert "holds 1024-dimensional vectors" in output
    assert "produces 384" in output
    assert "neighbour-project" in output
    assert "bm reindex --embeddings --full" in output
    assert "Reindex complete!" not in output
    assert reindex_calls == [{"force_full": True, "allow_shared_storage_rebuild": False}]


def test_reindex_total_embedding_failure_surfaces_error_and_exits_one(
    monkeypatch,
    session_maker,
):
    representative_error = "first line\nsecond line " + ("x" * 300)
    stats = _vector_stats(
        total_entities=3,
        embedded=0,
        skipped=0,
        errors=3,
        sample_errors=(representative_error,),
    )
    _app_config, project_index, printed_lines = _configure_embedding_runtime(
        monkeypatch,
        session_maker,
        stats,
    )

    result = runner.invoke(app, ["reindex"])

    assert result.exit_code == 1
    project_index.assert_awaited_once()
    output = "\n".join(printed_lines)
    assert (
        "Embeddings complete ([cyan]index=milvus[/cyan], "
        "[cyan]model=FastEmbedEmbeddingProvider:BAAI/bge-small-en-v1.5[/cyan]): "
        "0 entities embedded, 0 skipped, 3 errors"
    ) in output
    representative_line = next(line for line in printed_lines if "Representative error:" in line)
    assert "first line second line" in representative_line
    assert representative_line.endswith("...")
    assert "Reindex failed: all vector embedding attempts failed." in output
    assert "Reindex complete!" not in output


def test_reindex_partial_embedding_failure_surfaces_error_and_exits_zero(
    monkeypatch,
    session_maker,
):
    stats = _vector_stats(
        total_entities=3,
        embedded=2,
        skipped=0,
        errors=1,
        sample_errors=("Milvus is unavailable",),
    )
    _app_config, _project_index, printed_lines = _configure_embedding_runtime(
        monkeypatch,
        session_maker,
        stats,
    )

    result = runner.invoke(app, ["reindex", "--embeddings"])

    assert result.exit_code == 0
    output = "\n".join(printed_lines)
    assert "2 entities embedded, 0 skipped, 1 errors" in output
    assert "Representative error:[/yellow] Milvus is unavailable" in output
    assert "Reindex complete!" in output


def test_reindex_embedding_success_reports_index_and_model_and_exits_zero(
    monkeypatch,
    session_maker,
):
    stats = _vector_stats(total_entities=2, embedded=2, skipped=0, errors=0)
    _app_config, _project_index, printed_lines = _configure_embedding_runtime(
        monkeypatch,
        session_maker,
        stats,
    )

    result = runner.invoke(app, ["reindex", "--embeddings"])

    assert result.exit_code == 0
    output = "\n".join(printed_lines)
    assert (
        "Embeddings complete ([cyan]index=milvus[/cyan], "
        "[cyan]model=FastEmbedEmbeddingProvider:BAAI/bge-small-en-v1.5[/cyan]): "
        "2 entities embedded, 0 skipped, 0 errors"
    ) in output
    assert "Representative error:" not in output
    assert "Reindex complete!" in output


def test_reindex_reports_restored_search_rows(monkeypatch, session_maker):
    # Entities that had no search rows are rebuilt by both phases and named (#1826).
    stats = _vector_stats(total_entities=2, embedded=2, skipped=0, errors=0, search_rows_restored=2)
    _app_config, project_index, printed_lines = _configure_embedding_runtime(
        monkeypatch,
        session_maker,
        stats,
    )
    project_index.return_value = ProjectIndexCoordinatorResult(
        total_files=1,
        enqueued_files=0,
        enqueued_batches=0,
        deleted_files=0,
        restored_search_entities=3,
    )

    result = runner.invoke(app, ["reindex"])

    assert result.exit_code == 0, result.output
    output = "\n".join(printed_lines)
    assert "3 entities had no search rows; restored" in output
    assert "2 entities had no search rows; restored before embedding" in output


def test_reindex_on_keyword_only_host_reports_skipped_embeddings(monkeypatch, session_maker):
    # A host that cannot load sqlite-vec returns no index or model identity (#1743).
    stats = _vector_stats(total_entities=2, embedded=0, skipped=2, errors=0)
    stats["vector_index"] = None
    stats["embedding_model"] = None
    _app_config, _project_index, printed_lines = _configure_embedding_runtime(
        monkeypatch,
        session_maker,
        stats,
    )

    result = runner.invoke(app, ["reindex"])

    assert result.exit_code == 0, result.output
    output = "\n".join(printed_lines)
    assert "Embeddings skipped: semantic search is unavailable on this host" in output
    assert "Embeddings complete" not in output
    assert "Reindex complete!" in output


def _failed_file(path: str) -> IndexFileJobResult:
    return IndexFileJobResult(
        status=IndexFileJobStatus.failed,
        reason=f"file indexing failed: {path}: boom [x]",
    )


def test_reindex_reports_failed_files_and_exits_one(monkeypatch, session_maker):
    stats = _vector_stats(total_entities=1, embedded=1, skipped=0, errors=0)
    _app_config, project_index, printed_lines = _configure_embedding_runtime(
        monkeypatch,
        session_maker,
        stats,
    )
    failed = tuple(_failed_file(f"bad-{index}.md") for index in range(12))
    processed = IndexFileJobResult(status=IndexFileJobStatus.processed, reason="file indexed")
    project_index.return_value = ProjectIndexCoordinatorResult(
        total_files=13,
        enqueued_files=13,
        enqueued_batches=1,
        deleted_files=0,
        batch_results=(
            IndexFileBatchJobResult(
                total_files=13,
                processed_files=1,
                missing_files=0,
                failed_files=12,
                file_results=(processed, *failed),
                vector_targets=(),
            ),
        ),
    )

    result = runner.invoke(app, ["reindex"])

    # Failed files have no entity or search row, so the run is not a success (#1742).
    assert result.exit_code == 1
    output = "\n".join(printed_lines)
    assert "13 observed, 1 indexed, 12 failed, 0 deleted" in output
    assert "[red]failed[/red] file indexing failed: bad-0.md: boom \\[x]" in output
    assert "bad-9.md" in output
    assert "bad-10.md" not in output
    assert "...and 2 more" in output
    assert "12 files could not be indexed" in output
    assert "Reindex incomplete: some files could not be indexed." in output
    assert "Full-text search index rebuilt" in output
    assert "Reindex complete!" not in output


def test_reindex_with_deferred_embeddings_reports_incomplete_and_exits_one(
    monkeypatch,
    session_maker,
):
    """Entities still owed chunks are reported, not claimed as complete (#1726)."""
    stats = _vector_stats(total_entities=5, embedded=3, skipped=0, errors=0, deferred=2)
    _app_config, _project_index, printed_lines = _configure_embedding_runtime(
        monkeypatch,
        session_maker,
        stats,
    )
    progress_updates: list[dict[str, object]] = []

    class RecordingProgress:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args) -> bool:
            return False

        def add_task(self, *args, **kwargs) -> int:
            return 1

        def update(self, task, **kwargs) -> None:
            progress_updates.append(kwargs)

    monkeypatch.setattr(db_cmd, "Progress", RecordingProgress)

    result = runner.invoke(app, ["reindex", "--embeddings"])

    assert result.exit_code == 1
    # The bar stops at the entities that actually finished.
    assert progress_updates[-1] == {"total": 5, "completed": 3}
    output = "\n".join(printed_lines)
    assert "Embeddings incomplete" in output
    assert "Embeddings complete" not in output
    assert "3 entities embedded, 0 skipped, 0 errors, 2 with pending chunks" in output
    assert "Reindex incomplete: some entities still have pending chunks." in output
    assert "bm reindex --embeddings --project foo" in output
    assert "Reindex complete!" not in output


def test_reindex_incomplete_quotes_the_project_in_the_continue_command(
    monkeypatch,
    session_maker,
):
    """A project name with spaces still yields a command that runs as printed."""
    stats = _vector_stats(total_entities=2, embedded=1, skipped=0, errors=0, deferred=1)
    _configure_embedding_runtime(monkeypatch, session_maker, stats)
    printed_lines: list[str] = []
    monkeypatch.setattr(
        db_cmd.console,
        "print",
        lambda message="", *args, **kwargs: printed_lines.append(str(message)),
    )
    spaced = SimpleNamespace(id=1, name="My Notes", permalink="my-notes", path="/tmp/my-notes")

    class SpacedProjectRepository:
        async def get_active_projects(self, session):
            return [spaced]

    monkeypatch.setattr("basic_memory.repository.ProjectRepository", SpacedProjectRepository)

    result = runner.invoke(app, ["reindex", "--embeddings"])

    assert result.exit_code == 1
    assert "bm reindex --embeddings --project 'My Notes'" in "\n".join(printed_lines)


# --- `bm project add` indexing (#1635) ---


@pytest.mark.asyncio
async def test_project_add_indexing_runs_the_reindex_pass_then_reports_readiness(monkeypatch):
    """`project add` reuses the reindex pass, so its embedding phase shows the progress bar.

    The old path made one foreground API request that embedded inline and printed
    nothing until it returned. Semantic search is always on (#1696), so the add
    always runs the embedding pass.
    """
    app_config = _stub_app_config()
    monkeypatch.setattr(db_cmd, "ConfigManager", lambda: SimpleNamespace(config=app_config))
    steps: list[tuple[str, object]] = []

    async def fake_reindex(config, **kwargs):
        assert config is app_config
        steps.append(("reindex", kwargs))

    async def fake_report(project: str) -> None:
        steps.append(("readiness", project))

    monkeypatch.setattr(db_cmd, "_reindex", fake_reindex)
    monkeypatch.setattr(db_cmd, "report_project_readiness", fake_report)

    await db_cmd.index_project_and_report_readiness("research")

    assert steps == [
        (
            "reindex",
            {
                "search": True,
                "embeddings": True,
                "full": False,
                "project": "research",
            },
        ),
        ("readiness", "research"),
    ]


@pytest.mark.asyncio
async def test_reindex_matches_the_project_by_permalink(monkeypatch, session_maker):
    """`new_default` names the project reconciliation stored as `new-default`.

    Exact name equality missed it, so `bm project add new_default` reported its
    own index pass as "Project 'new_default' not found".
    """
    stats = _vector_stats(total_entities=1, embedded=1, skipped=0, errors=0)
    _, project_index, _ = _configure_embedding_runtime(monkeypatch, session_maker, stats)
    stored = SimpleNamespace(id=1, name="new-default", permalink="new-default", path="/tmp/n")

    class NormalizedProjectRepository:
        async def get_active_projects(self, session):
            return [stored]

    monkeypatch.setattr("basic_memory.repository.ProjectRepository", NormalizedProjectRepository)

    await db_cmd._reindex(
        _stub_app_config(),
        search=True,
        embeddings=False,
        full=False,
        project="new_default",
    )

    project_index.assert_awaited_once()
    [indexed_call] = project_index.await_args_list
    assert indexed_call.args[0] is stored


@pytest.mark.asyncio
async def test_reindex_reports_an_unknown_project_as_not_found(app_config, config_manager, capsys):
    """A mistyped name is "not found", not a cloud project (#2029).

    get_project_mode() treats every name missing from config as CLOUD, so the
    not-found branch was unreachable for a typo.
    """
    with pytest.raises(typer.Exit) as exc:
        await db_cmd._reindex(
            app_config, search=True, embeddings=False, full=False, project="zzzznotreal"
        )

    assert exc.value.exit_code == 1
    output = " ".join(capsys.readouterr().out.split())
    assert "Project 'zzzznotreal' not found." in output
    assert "Local projects: test-project" in output
    assert "cloud" not in output


@pytest.mark.asyncio
async def test_reindex_still_refuses_a_configured_cloud_project(app_config, config_manager, capsys):
    """A config entry marked cloud keeps the server-side indexing hint."""
    app_config.projects["research"] = ProjectEntry(path="/remote/research", mode=ProjectMode.CLOUD)

    with pytest.raises(typer.Exit) as exc:
        await db_cmd._reindex(
            app_config, search=True, embeddings=False, full=False, project="research"
        )

    assert exc.value.exit_code == 1
    assert "Project 'research' is a cloud project." in capsys.readouterr().out


# --- vector storage built for another model survives a reindex (#2365) ---


class _EmbeddingProvider:
    """A 384-dimensional stub: embeds locally, never loads a model, counts the work."""

    model_name = "stub-384"
    dimensions = 384

    def __init__(self) -> None:
        self.embed_calls = 0

    async def embed_query(self, text: str) -> list[float]:
        self.embed_calls += 1
        return [0.1] * self.dimensions

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.embed_calls += len(texts)
        return [[0.1] * self.dimensions for _ in texts]


class _NoEmbeddingProvider(_EmbeddingProvider):
    """The same provider, counting and refusing every embedding.

    Counting matters: the indexing pipeline records a failed chunk instead of
    propagating a provider error, so a count is what proves nothing embedded.
    """

    @override
    async def embed_query(self, text: str) -> list[float]:
        self.embed_calls += 1
        raise AssertionError("a search-only reindex must not embed a query")

    @override
    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.embed_calls += len(texts)
        raise AssertionError("a search-only reindex must not embed documents")


def _patch_embedding_provider(monkeypatch, provider):
    """Make every CLI search repository use ``provider``.

    `create_search_repository` resolves the provider itself and injects it into
    `SQLiteSearchRepository`, so patching the repository's own default factory would
    never take effect. Returns the constructions the CLI made, so a test can show the
    patch was live rather than inert.
    """
    from basic_memory.repository import search_repository

    constructed: list[object] = []

    def create(_config):
        constructed.append(provider)
        return provider

    monkeypatch.setattr(search_repository, "create_embedding_provider", create)
    return constructed


def _write_note(config_home) -> None:
    (config_home / "vectors.md").write_text(
        "---\ntitle: Vectors\n---\n\n# Vectors\n\nWeights stay put.\n",
        encoding="utf-8",
    )


def _open_vector_database(database_path):
    import sqlite3

    import sqlite_vec

    connection = sqlite3.connect(database_path)
    connection.enable_load_extension(True)
    sqlite_vec.load(connection)
    return connection


def _store_vectors_at_dimension(
    config_manager, dimensions: int, *, project_name: str = "test-project"
) -> None:
    """Rewrite vec storage at ``dimensions``, as a model swap leaves it behind."""
    connection = _open_vector_database(config_manager.config.database_path)
    try:
        [project_id] = connection.execute(
            "SELECT id FROM project WHERE name = ?", (project_name,)
        ).fetchone()
        connection.execute("DROP TABLE search_vector_embeddings")
        connection.execute(
            "CREATE VIRTUAL TABLE search_vector_embeddings USING vec0("
            f"project_id integer partition key, embedding float[{dimensions}], +source_hash text)"
        )
        # A ready manifest row and its vector, as an embedding pass would have written.
        connection.execute(
            "INSERT INTO search_vector_chunks (id, entity_id, project_id, chunk_key, chunk_text, "
            "source_hash, source_type, source_row_id, chunk_index, entity_fingerprint, "
            "embedding_model, vector_index, embedding_status) VALUES "
            "(900001, 900001, ?, 'entity:900001:0', 'Vectors', 'embed-hash', 'entity', 900001, 0, "
            "'fingerprint', 'stub-384', 'sqlite-vec', 'ready')",
            (project_id,),
        )
        connection.execute(
            "INSERT INTO search_vector_embeddings (rowid, project_id, embedding, source_hash) "
            "VALUES (900001, ?, ?, 'embed-hash')",
            (project_id, "[" + ",".join(["0.1"] * dimensions) + "]"),
        )
        connection.commit()
    finally:
        connection.close()


def _read_vector_storage(config_manager) -> tuple[str, int, int, int]:
    """Read the stored declaration, its row count, and ready/pending manifest counts."""
    connection = _open_vector_database(config_manager.config.database_path)
    try:
        vector_sql = connection.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type = 'table' AND name = 'search_vector_embeddings'"
        ).fetchone()[0]
        vector_rows = connection.execute(
            "SELECT COUNT(*) FROM search_vector_embeddings"
        ).fetchone()[0]
        manifest = connection.execute(
            "SELECT embedding_status, COUNT(*) FROM search_vector_chunks GROUP BY embedding_status"
        ).fetchall()
    finally:
        connection.close()
    by_status = {str(status): int(count) for status, count in manifest}
    return str(vector_sql), int(vector_rows), by_status.get("ready", 0), by_status.get("pending", 0)


@pytest.mark.usefixtures("engine_factory")
def test_reindex_search_keeps_vectors_built_at_another_dimension(
    monkeypatch, config_home, config_manager
):
    """`bm reindex --search` never embeds, so it must not drop vectors (#2365).

    Startup initializes sqlite-vec storage. Its dimension guard used to recreate the
    table and flip every manifest row to pending whenever the configured model
    differed from the stored one, so a database embedded with a 1024-dimensional
    model lost every vector to a `--search` run under a 384-dimensional model, and
    a search-only run can never rebuild them.
    """
    from basic_memory.cli.commands.command_utils import run_with_cleanup

    provider = _NoEmbeddingProvider()
    constructed = _patch_embedding_provider(monkeypatch, provider)
    _write_note(config_home)
    # The CLI opens its own sessions against the persistent database, not the
    # in-memory engine the SQLite fixtures hand out.
    run_with_cleanup(db.shutdown_db())

    first = runner.invoke(
        app,
        ["reindex", "--search", "--project", "test-project"],
        env={"BASIC_MEMORY_NO_PROMOS": "1"},
    )

    assert first.exit_code == 0, first.output
    assert "Full-text search index rebuilt" in first.output
    _store_vectors_at_dimension(config_manager, 1024)

    second = runner.invoke(
        app,
        ["reindex", "--search", "--project", "test-project"],
        env={"BASIC_MEMORY_NO_PROMOS": "1"},
    )

    assert second.exit_code == 0, second.output
    assert "Full-text search index rebuilt" in second.output
    vector_sql, vector_rows, ready, pending = _read_vector_storage(config_manager)
    assert "float[1024]" in vector_sql
    assert vector_rows == 1
    assert (ready, pending) == (1, 0)
    # The refusing provider really was the one these runs built repositories with, and
    # neither run embedded: a search-only reindex has no embedding pass to rebuild with.
    assert constructed
    assert provider.embed_calls == 0


@pytest.mark.usefixtures("engine_factory")
def test_reindex_embeddings_full_rebuilds_storage_built_at_another_dimension(
    monkeypatch, config_home, config_manager
):
    """The documented recovery command must rebuild mismatched storage (#2365).

    `VectorDimensionsMismatchError` names `bm reindex --embeddings --full` as the
    remedy. The stale-row sweep that a full reindex runs first opens vector storage,
    so the rebuild has to happen before that sweep, not after it.
    """
    from basic_memory.cli.commands.command_utils import run_with_cleanup

    provider = _EmbeddingProvider()
    constructed = _patch_embedding_provider(monkeypatch, provider)
    _write_note(config_home)
    run_with_cleanup(db.shutdown_db())

    first = runner.invoke(
        app,
        ["reindex", "--search", "--project", "test-project"],
        env={"BASIC_MEMORY_NO_PROMOS": "1"},
    )
    assert first.exit_code == 0, first.output
    _store_vectors_at_dimension(config_manager, 1024)

    reembed = runner.invoke(
        app,
        ["reindex", "--embeddings", "--full", "--project", "test-project"],
        env={"BASIC_MEMORY_NO_PROMOS": "1"},
    )

    assert reembed.exit_code == 0, reembed.output
    vector_sql, vector_rows, ready, pending = _read_vector_storage(config_manager)
    assert "float[384]" in vector_sql
    assert vector_rows >= 1
    assert ready >= 1
    assert pending == 0
    # The rebuild re-embedded through the patched provider, not a real model.
    assert constructed
    assert provider.embed_calls >= 1


def _register_neighbour_project(config_manager, config_home) -> str:
    """Add a second local project to config, the source of truth for project rows."""
    neighbour_path = config_home / "neighbour"
    neighbour_path.mkdir(exist_ok=True)
    config = config_manager.load_config()
    config.projects["neighbour-project"] = ProjectEntry(path=str(neighbour_path))
    config_manager.save_config(config)
    return "neighbour-project"


def _store_neighbour_vector(config_manager, dimensions: int, name: str) -> None:
    """Store one ready vector for another local project in the shared vec0 table."""
    connection = _open_vector_database(config_manager.config.database_path)
    try:
        [project_id] = connection.execute(
            "SELECT id FROM project WHERE name = ?", (name,)
        ).fetchone()
        connection.execute(
            "INSERT INTO search_vector_chunks (id, entity_id, project_id, chunk_key, chunk_text, "
            "source_hash, source_type, source_row_id, chunk_index, entity_fingerprint, "
            "embedding_model, vector_index, embedding_status) VALUES "
            "(900002, 900002, ?, 'entity:900002:0', 'Neighbour', 'neighbour-hash', 'entity', "
            "900002, 0, 'fingerprint', 'stub-384', 'sqlite-vec', 'ready')",
            (project_id,),
        )
        connection.execute(
            "INSERT INTO search_vector_embeddings (rowid, project_id, embedding, source_hash) "
            "VALUES (900002, ?, ?, 'neighbour-hash')",
            (project_id, "[" + ",".join(["0.2"] * dimensions) + "]"),
        )
        connection.commit()
    finally:
        connection.close()


def _read_vector_owners(config_manager) -> list[tuple[str, str]]:
    """Read every stored vector's project name and its manifest status."""
    connection = _open_vector_database(config_manager.config.database_path)
    try:
        owners = connection.execute(
            "SELECT p.name, c.embedding_status FROM search_vector_chunks AS c "
            "JOIN project AS p ON p.id = c.project_id ORDER BY c.id"
        ).fetchall()
    finally:
        connection.close()
    return [(str(name), str(status)) for name, status in owners]


@pytest.mark.usefixtures("engine_factory")
def test_reindex_project_full_refuses_while_a_neighbour_holds_vectors(
    monkeypatch, config_home, config_manager
):
    """A project-scoped full rebuild must not drop a neighbour's vectors (#2365).

    The vec0 table is shared by every local project and typed by one vector size, so
    recreating it during `bm reindex --embeddings --full --project test-project` used to
    delete the other project's vectors and flip its manifest rows to pending, even
    though this run only re-embeds `test-project`. The refusal names both sizes and the
    neighbour, and both projects' vectors, identities and statuses survive unchanged.
    """
    from basic_memory.cli.commands.command_utils import run_with_cleanup

    provider = _NoEmbeddingProvider()
    constructed = _patch_embedding_provider(monkeypatch, provider)
    _write_note(config_home)
    run_with_cleanup(db.shutdown_db())

    first = runner.invoke(
        app,
        ["reindex", "--search", "--project", "test-project"],
        env={"BASIC_MEMORY_NO_PROMOS": "1"},
    )
    assert first.exit_code == 0, first.output

    neighbour = _register_neighbour_project(config_manager, config_home)
    # A second search pass reconciles the new config entry into a real project row.
    reconcile = runner.invoke(
        app,
        ["reindex", "--search", "--project", "test-project"],
        env={"BASIC_MEMORY_NO_PROMOS": "1"},
    )
    assert reconcile.exit_code == 0, reconcile.output

    _store_vectors_at_dimension(config_manager, 1024)
    _store_neighbour_vector(config_manager, 1024, neighbour)
    stored_before = (_read_vector_storage(config_manager), _read_vector_owners(config_manager))

    refused = runner.invoke(
        app,
        ["reindex", "--embeddings", "--full", "--project", "test-project"],
        env={"BASIC_MEMORY_NO_PROMOS": "1"},
    )

    assert refused.exit_code == 1
    assert "refused" in refused.output
    assert "holds 1024-dimensional vectors" in refused.output
    assert "produces 384" in refused.output
    assert neighbour in refused.output
    assert "Nothing was deleted" in refused.output
    assert "Reindex complete!" not in refused.output
    # Nothing moved: same declaration, both projects' vectors and statuses, no embedding.
    assert (_read_vector_storage(config_manager), _read_vector_owners(config_manager)) == (
        stored_before
    )
    vector_sql, vector_rows, ready, pending = stored_before[0]
    assert "float[1024]" in vector_sql
    assert (vector_rows, ready, pending) == (2, 2, 0)
    assert stored_before[1] == [("test-project", "ready"), (neighbour, "ready")]
    assert constructed
    assert provider.embed_calls == 0
