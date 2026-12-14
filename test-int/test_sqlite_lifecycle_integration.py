"""Real file-backed SQLite contention and CLI-exit probes for #1430/#1322.

No platform simulation: Windows CI selects the production Windows engine path.
The CLI probe uses real FastEmbed inference to cover semantic reindex shutdown.
"""

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest
from sqlalchemy import event, text
from sqlalchemy.pool import QueuePool

from basic_memory.config import BasicMemoryConfig, DatabaseBackend, ProjectEntry
from basic_memory.db import DatabaseType, _create_sqlite_engine

WRITERS_PER_ROUND = 64
ROUNDS = 40


@pytest.mark.asyncio
async def test_file_sqlite_concurrent_writes_commit_and_dispose(tmp_path: Path) -> None:
    # An explicit config keeps the developer's home config from choosing the backend.
    app_config = BasicMemoryConfig(
        env="test",
        projects={"test-project": ProjectEntry(path=str(tmp_path))},
        default_project="test-project",
        database_backend=DatabaseBackend.SQLITE,
    )
    engine = _create_sqlite_engine(
        DatabaseType.get_db_url(tmp_path / "contention.db", DatabaseType.FILESYSTEM, app_config),
        DatabaseType.FILESYSTEM,
        app_config,
    )
    connections = 0

    @event.listens_for(engine.sync_engine, "connect")
    def count_connection(connection: object, record: object) -> None:
        nonlocal connections
        connections += 1

    in_flight = 0
    peak_in_flight = 0
    slowest_wave = 0.0

    started = time.monotonic()
    try:
        async with engine.begin() as connection:
            assert (await connection.execute(text("PRAGMA journal_mode"))).scalar() == "wal"
            assert (await connection.execute(text("PRAGMA busy_timeout"))).scalar() == 10000
            await connection.execute(text("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)"))
            await connection.execute(text("CREATE VIRTUAL TABLE notes_fts USING fts5(body)"))

        async def write_note(note_id: int, ready: asyncio.Barrier) -> None:
            nonlocal in_flight, peak_in_flight
            # Every writer of the wave is ready before any of them starts, so the wave
            # is exactly one burst on SQLite's single write lock, never a trickle.
            await ready.wait()
            async with engine.begin() as connection:
                in_flight += 1
                peak_in_flight = max(peak_in_flight, in_flight)
                try:
                    await connection.execute(
                        text("INSERT INTO notes VALUES (:id, :body)"),
                        {"id": note_id, "body": "searchable note"},
                    )
                    await connection.execute(
                        text("INSERT INTO notes_fts(rowid, body) VALUES (:id, :body)"),
                        {"id": note_id, "body": "searchable note"},
                    )
                    assert (
                        await connection.execute(
                            text("SELECT body FROM notes WHERE id = :id"), {"id": note_id}
                        )
                    ).scalar_one() == "searchable note"
                finally:
                    in_flight -= 1

        # Trigger: WRITERS_PER_ROUND logical writers share the pool's connections, and
        #   every round every one of them wants SQLite's single write lock.
        # Why: SQLite's busy handler polls with growing sleeps (up to 100 ms) instead of
        #   queueing waiters, and it promises no fairness. When each round queued all 64
        #   writers on the pool at once, one waiter could lose every race for as long as
        #   other writers kept taking the lock, and on a slow Windows runner a whole
        #   64-writer round can outlast the 10 s busy budget. Measured locally: one
        #   INSERT waited 0.53 s in the busy handler while 63 transactions committed
        #   ahead of it, and at a shortened 150 ms busy_timeout the same shape failed 2
        #   of 2560 writes with "database is locked" while the other 2558 committed -
        #   starvation, never a deadlock. Native Windows CI then spent the full 10 s
        #   budget in round 24 of 40 (elapsed=23.30 s), so "a round is well under a
        #   second" was an assumption this probe does not get to make (#1955).
        # Outcome: each round runs in waves of one writer per pooled connection,
        #   released together by a barrier. Every wave still drives every pooled
        #   connection into the file at once (asserted below), but no waiter can queue
        #   behind more than one wave, so its busy wait is bounded by pool_width - 1
        #   transactions instead of 63.
        pool = engine.pool
        assert isinstance(pool, QueuePool), f"expected a queue pool, got {type(pool).__name__}"
        pool_width = pool.size()
        async with asyncio.timeout(90):
            for index in range(ROUNDS):
                for first in range(0, WRITERS_PER_ROUND, pool_width):
                    ready = asyncio.Barrier(min(pool_width, WRITERS_PER_ROUND - first))
                    wave_started = time.monotonic()
                    async with asyncio.TaskGroup() as writers:
                        for writer in range(first, min(first + pool_width, WRITERS_PER_ROUND)):
                            writers.create_task(write_note(writer * ROUNDS + index, ready))
                    slowest_wave = max(slowest_wave, time.monotonic() - wave_started)
        # A wave that did not put every pooled connection into SQLite at once would pass
        # this probe without ever contending on the write lock.
        assert peak_in_flight == pool_width, (
            f"writers must contend on all {pool_width} pooled connections at once, "
            f"peak was {peak_in_flight}"
        )
        async with engine.connect() as connection:
            assert (
                await connection.execute(text("SELECT count(*) FROM notes"))
            ).scalar() == WRITERS_PER_ROUND * ROUNDS
            assert (
                await connection.execute(
                    text("SELECT count(*) FROM notes_fts WHERE notes_fts MATCH 'searchable'")
                )
            ).scalar() == WRITERS_PER_ROUND * ROUNDS
            assert (await connection.execute(text("PRAGMA integrity_check"))).scalar() == "ok"
    finally:
        await asyncio.wait_for(engine.dispose(), 15)
        print(
            f"pool={type(engine.pool).__name__} connections={connections} "
            f"writers={WRITERS_PER_ROUND} rounds={ROUNDS} peak_in_flight={peak_in_flight} "
            f"slowest_wave={slowest_wave:.2f}s elapsed={time.monotonic() - started:.2f}s"
        )


@pytest.mark.semantic
def test_semantic_reindex_subprocess_exits_after_full_and_incremental_runs(tmp_path: Path) -> None:
    project = tmp_path / "notes"
    project.mkdir()
    for index in range(15):
        (project / f"note-{index}.md").write_text(
            f"# Note {index}\n\n- [fact] searchable lifecycle probe\n", encoding="utf-8"
        )
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "config.json").write_text(
        json.dumps(
            {
                "projects": {"probe": {"path": str(project), "mode": "local"}},
                "default_project": "probe",
                "semantic_embedding_provider": "fastembed",
                "semantic_embedding_model": "BAAI/bge-small-en-v1.5",
                "auto_update": False,
            }
        ),
        encoding="utf-8",
    )
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("BASIC_MEMORY_") and key != "PYTEST_CURRENT_TEST"
    }
    environment["BASIC_MEMORY_CONFIG_DIR"] = str(config_dir)
    environment["PYTHONUTF8"] = "1"
    # Native thread stacks survive in the CI artifact if the child wedges.
    entrypoint = (
        "import faulthandler; faulthandler.dump_traceback_later(60); "
        "from basic_memory.cli.main import app; app()"
    )
    for arguments in (["reindex", "--full"], ["reindex"]):
        try:
            result = subprocess.run(
                [sys.executable, "-c", entrypoint, *arguments],
                env=environment,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=90,
            )
        except subprocess.TimeoutExpired as error:
            pytest.fail(f"CLI did not exit: {arguments}\n{error.stdout}\n{error.stderr}")
        print(result.stdout)
        print(result.stderr)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Embeddings complete" in result.stdout
        assert "BAAI/bge-small-en-v1.5" in result.stdout
        assert "index=sqlite-vec" in result.stdout
        assert "0 errors" in result.stdout
        # The CLI's embedded total includes unchanged entities; skipped tells
        # us whether the incremental run actually had new inference to do.
        summary = " ".join(result.stdout.split())
        assert "15 entities embedded" in summary
        expected_skipped = 0 if "--full" in arguments else 14
        assert f" {expected_skipped} skipped" in summary
        assert "Reindex complete!" in result.stdout
        # Make incremental reindex perform inference too, rather than passing
        # by skipping every unchanged note without loading the ONNX model.
        if "--full" in arguments:
            (project / "note-0.md").write_text(
                "# Note 0\n\n- [fact] updated semantic lifecycle probe\n", encoding="utf-8"
            )
