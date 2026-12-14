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
# How long one connection holds the write lock while another writer waits for it, and
# the native busy_timeout the wait must stay inside. Sized to prove the wait without
# coming anywhere near the budget.
HELD_LOCK_SECONDS = 0.5
BUSY_TIMEOUT_SECONDS = 10
# The two sides meet before the wait starts: the holder takes the write lock and inserts,
# then says so; the waiter starts its clock and says it is at its INSERT; only then does
# the holder begin its hold. Both waits are bounded, so a missing lock or a wedged side
# fails the probe instead of hanging until the outer timeout.
HANDSHAKE_TIMEOUT_SECONDS = 10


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
    pool = engine.pool
    assert isinstance(pool, QueuePool), f"expected a queue pool, got {type(pool).__name__}"
    pool_width = pool.size()
    bursts = -(-WRITERS_PER_ROUND // pool_width)

    connections = 0

    @event.listens_for(engine.sync_engine, "connect")
    def count_connection(connection: object, record: object) -> None:
        nonlocal connections
        connections += 1

    in_flight = 0
    peak_in_flight = 0
    pool_waiters = 0
    peak_pool_waiters = 0
    slowest_burst = 0.0
    waited_for_lock = 0.0
    checkouts = 0

    started = time.monotonic()
    try:
        async with engine.begin() as connection:
            assert (await connection.execute(text("PRAGMA journal_mode"))).scalar() == "wal"
            assert (
                await connection.execute(text("PRAGMA busy_timeout"))
            ).scalar() == BUSY_TIMEOUT_SECONDS * 1000
            await connection.execute(text("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)"))
            await connection.execute(text("CREATE VIRTUAL TABLE notes_fts USING fts5(body)"))

        insert_note = text("INSERT INTO notes VALUES (:id, :body)")
        insert_note_fts = text("INSERT INTO notes_fts(rowid, body) VALUES (:id, :body)")
        read_note = text("SELECT body FROM notes WHERE id = :id")

        async def write_note(
            note_id: int,
            burst_starts: list[asyncio.Event],
            burst_remaining: list[int],
        ) -> None:
            nonlocal checkouts, in_flight, peak_in_flight, pool_waiters, peak_pool_waiters
            nonlocal slowest_burst
            # Queueing here, before the checkout, is what waits on the bounded pool.
            pool_waiters += 1
            peak_pool_waiters = max(peak_pool_waiters, pool_waiters)
            async with engine.begin() as connection:
                pool_waiters -= 1
                # Trigger: this writer just took a connection from the pool.
                # Why: a burst must be assigned in the order connections are actually
                #   handed out, never from the writer's creation index. A writer-indexed
                #   burst lets a later group hold every pooled connection while it waits
                #   on an earlier group that still needs one, which wedges: with one
                #   round, delaying note 0 by 100 ms before its checkout was a watchdog
                #   timeout (#7943). Both lines stay synchronous, with no await between
                #   the checkout and the assignment, so no other task can slip in.
                # Outcome: checkouts rise monotonically, so burst k only exists once
                #   bursts 0..k-1 have been handed their connections.
                burst = checkouts // pool_width
                checkouts += 1
                # A burst opens only after the previous one has committed, so the only
                # writers that can take the lock while this one waits are its peers.
                await burst_starts[burst].wait()
                in_flight += 1
                peak_in_flight = max(peak_in_flight, in_flight)
                burst_started = time.monotonic()
                try:
                    await connection.execute(
                        insert_note, {"id": note_id, "body": "searchable note"}
                    )
                    await connection.execute(
                        insert_note_fts, {"id": note_id, "body": "searchable note"}
                    )
                    assert (
                        await connection.execute(read_note, {"id": note_id})
                    ).scalar_one() == "searchable note"
                finally:
                    slowest_burst = max(slowest_burst, time.monotonic() - burst_started)
                    in_flight -= 1
            burst_remaining[burst] -= 1
            if not burst_remaining[burst] and burst + 1 < len(burst_starts):
                burst_starts[burst + 1].set()

        # Trigger: all WRITERS_PER_ROUND logical writers exist at once every round, the
        #   pool hands out its connections to the first few, and the rest queue.
        # Why: SQLite's busy handler polls with growing sleeps (up to 100 ms) instead of
        #   queueing waiters, and it promises no fairness. With all 64 racing, a writer
        #   holding a connection can lose every race for the rest of the round to writers
        #   that take the lock next, so its wait is bounded only by the round's wall time,
        #   which is unbounded on a slow runner. Measured locally: one INSERT waited
        #   0.30-0.53 s while 63 transactions committed ahead of it, and at a shortened 150 ms
        #   busy_timeout that shape failed 2 of 2560 writes with "database is locked"
        #   while the other 2558 committed (starvation, not deadlock). Native Windows CI
        #   then spent the full 10 s budget in round 24 of 40 (elapsed=23.30 s, #1955).
        # Outcome: writers still race for the same single write lock, pool_width at a
        #   time, but bursts are sealed: the next burst opens only once the current one
        #   has committed, so a waiter's peers are the only writers that can take the
        #   lock from it and its wait is bounded by pool_width - 1 transactions. Burst
        #   membership follows checkout order, not creation order, so a delayed writer
        #   cannot make a later burst hold the pool while an earlier one still waits
        #   (#7943). The native busy budget keeps its own sized probe below.
        async with asyncio.timeout(90):
            for index in range(ROUNDS):
                checkouts = 0
                burst_starts = [asyncio.Event() for _ in range(bursts)]
                burst_starts[0].set()
                burst_remaining = [
                    min(pool_width, WRITERS_PER_ROUND - first)
                    for first in range(0, WRITERS_PER_ROUND, pool_width)
                ]
                async with asyncio.TaskGroup() as writers:
                    for writer in range(WRITERS_PER_ROUND):
                        writers.create_task(
                            write_note(writer * ROUNDS + index, burst_starts, burst_remaining)
                        )
                assert checkouts == WRITERS_PER_ROUND, (
                    f"every writer must check out once per round, saw {checkouts}"
                )

        # Trigger: the probe is worthless if its writers stop contending.
        # Why: 2560 serialized single-connection writes still commit every row, so the
        #   assertions below are what make contention and its bound load-bearing.
        # Outcome: a redesign that serializes writers, or a pool narrowed to one
        #   connection, turns this red instead of passing quietly.
        assert peak_in_flight >= 2, (
            f"writers must hold more than one connection at a time, peak was {peak_in_flight}"
        )
        assert peak_pool_waiters >= WRITERS_PER_ROUND // 2, (
            f"writers must queue on the bounded pool, peak waiters was {peak_pool_waiters}"
        )
        assert slowest_burst < BUSY_TIMEOUT_SECONDS, (
            f"a burst of {pool_width} writes must stay well inside the busy budget, "
            f"slowest was {slowest_burst:.2f}s"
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

        # --- Busy budget ---
        # Trigger: one connection holds the write lock for a measured interval while
        #   another writer's INSERT waits for it.
        # Why: sealed bursts keep every writer's wait shorter than one burst, so the
        #   native busy_timeout needs its own sized probe. The busy handler is the only
        #   thing between a contended write and SQLITE_BUSY, and a budget shorter than
        #   the hold has to fail here rather than pass silently.
        # Outcome: the writer waits out the hold and commits, and its measured wait must
        #   cover the hold and stay inside the budget, so shrinking busy_timeout below
        #   HELD_LOCK_SECONDS turns this red. Ordering is a two-way handshake, never a
        #   sleep: the holder signals after it has taken the lock and inserted, the waiter
        #   starts its clock and signals at its own INSERT, and the hold starts only after
        #   that second signal, so the measurement is the lock wait and not either side's
        #   start-up latency. Measured race this replaces: with a single signal and a
        #   0.15 s waiter start-up sleep, delaying the holder 350 ms before BEGIN IMMEDIATE
        #   let it commit in 0.00025 s after the waiter's clock had already started, so the
        #   wait measured 0.00 s and failed the lower bound without spending any budget.

        async def insert_after_hold(
            note_id: int, holder_ready: asyncio.Event, waiter_ready: asyncio.Event
        ) -> None:
            nonlocal waited_for_lock
            # Trigger: the holder has the write lock and its INSERT is in.
            # Why: starting the clock before that lets a slow holder be measured as a
            #   zero-length wait, which is the race this handshake removes.
            # Outcome: the clock below can only start once there is a lock to wait for.
            await asyncio.wait_for(holder_ready.wait(), HANDSHAKE_TIMEOUT_SECONDS)
            async with engine.begin() as connection:
                # Timed from here, so the measurement covers the wait for the write lock
                # alone: a holder that never takes it leaves this near zero.
                lock_wait_started = time.monotonic()
                waiter_ready.set()
                try:
                    await connection.execute(
                        insert_note, {"id": note_id, "body": "searchable note"}
                    )
                finally:
                    # Recorded even when the budget runs out, so a "database is locked"
                    # failure still prints the wait it spent instead of 0.00s.
                    waited_for_lock = time.monotonic() - lock_wait_started

        async def hold_write_lock(holder_ready: asyncio.Event, waiter_ready: asyncio.Event) -> None:
            async with engine.connect() as holder:
                await holder.exec_driver_sql("BEGIN IMMEDIATE")
                await holder.execute(insert_note, {"id": 10_000, "body": "searchable note"})
                holder_ready.set()
                # The hold is timed from the waiter's own signal, so the interval the
                # writer waits cannot start before the waiter is at its INSERT.
                await asyncio.wait_for(waiter_ready.wait(), HANDSHAKE_TIMEOUT_SECONDS)
                await asyncio.sleep(HELD_LOCK_SECONDS)
                await holder.commit()

        # Trigger: either side of the probe fails.
        # Why: the pair only means something together, so a missing lock or a busy
        #   failure must fail the test instead of hanging or leaving a task behind.
        # Outcome: TaskGroup re-raises the real exception and cancels and rolls back the
        #   sibling, so the failure is the writer's own "database is locked".
        holder_ready = asyncio.Event()
        waiter_ready = asyncio.Event()
        async with asyncio.TaskGroup() as probe:
            probe.create_task(hold_write_lock(holder_ready, waiter_ready))
            probe.create_task(insert_after_hold(10_001, holder_ready, waiter_ready))
        assert waited_for_lock >= HELD_LOCK_SECONDS, (
            f"the writer never waited for the write lock, only {waited_for_lock:.2f}s"
        )
        assert waited_for_lock < BUSY_TIMEOUT_SECONDS, (
            f"the writer waited {waited_for_lock:.2f}s, at the busy budget instead of through it"
        )

        async with engine.connect() as connection:
            assert (
                await connection.execute(text("SELECT count(*) FROM notes"))
            ).scalar() == WRITERS_PER_ROUND * ROUNDS + 2
            assert (await connection.execute(text("PRAGMA integrity_check"))).scalar() == "ok"
    finally:
        await asyncio.wait_for(engine.dispose(), 15)
        print(
            f"pool={type(engine.pool).__name__} connections={connections} "
            f"pool_width={pool_width} writers={WRITERS_PER_ROUND} rounds={ROUNDS} "
            f"peak_in_flight={peak_in_flight} peak_pool_waiters={peak_pool_waiters} "
            f"checkouts={checkouts} slowest_burst={slowest_burst:.2f}s "
            f"waited_for_lock={waited_for_lock:.2f}s "
            f"elapsed={time.monotonic() - started:.2f}s"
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
