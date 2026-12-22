"""Concurrency coverage for one note's `search_vector_chunks` sync.

Two syncs of the same entity used to take chunk-row locks in inconsistent statement
order and let PostgreSQL kill one with `deadlock detected` (#2454). These tests pin
the fix: the entity advisory lock is held across a sync's chunk writes, two syncs of
one note finish without a deadlock, and SQLite never issues the lock.
"""

from __future__ import annotations

import asyncio
import hashlib
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine

from basic_memory import db
from basic_memory.models import Entity, Project
from basic_memory.repository.entity_repository import EntityRepository
from basic_memory.repository.search_repository import create_search_repository
from basic_memory.repository.sqlite_search_repository import SQLiteSearchRepository
from basic_memory.repository.vector_chunk_locks import entity_vector_chunk_lock_key


@contextmanager
def recorded_statements(engine: AsyncEngine) -> Iterator[list[str]]:
    """Record every SQL statement an engine sends while the block runs."""
    sync_engine = engine.sync_engine
    statements: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        statements.append(statement)

    event.listen(sync_engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(sync_engine, "before_cursor_execute", record)


async def create_indexed_note(
    search_service,
    session_maker,
    project: Project,
    *,
    title: str,
    body: str,
) -> Entity:
    """Write one note generation, index its text, and return its entity."""
    path = Path(project.path) / "notes" / f"{title}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")

    now = datetime.now(tz=UTC)
    entity_repository = EntityRepository(project_id=project.id)
    async with db.scoped_session(session_maker) as session:
        entity = await entity_repository.create(
            session,
            {
                "project_id": project.id,
                "title": title,
                "note_type": "note",
                "permalink": f"notes/{title.lower().replace(' ', '-')}",
                "file_path": f"notes/{title}.md",
                "content_type": "text/markdown",
                "checksum": hashlib.sha256(body.encode("utf-8")).hexdigest(),
                "created_at": now,
                "updated_at": now,
            },
        )
    await search_service.index_entity(entity)
    return entity


async def update_note_body(
    search_service,
    session_maker,
    project: Project,
    entity: Entity,
    *,
    body: str,
) -> None:
    """Write a newer note generation and re-index it, leaving vectors behind."""
    path = Path(project.path) / entity.file_path
    path.write_text(body, encoding="utf-8")
    checksum = hashlib.sha256(body.encode("utf-8")).hexdigest()
    async with db.scoped_session(session_maker) as session:
        await session.execute(
            text("UPDATE entity SET checksum = :checksum, updated_at = :updated_at WHERE id = :id"),
            {
                "checksum": checksum,
                "updated_at": datetime.now(tz=UTC),
                "id": entity.id,
            },
        )
    await search_service.index_entity(entity)


@pytest.mark.asyncio
async def test_a_sync_holds_the_entity_lock_across_its_chunk_writes(
    engine_factory,
    search_service,
    test_project,
    monkeypatch,
) -> None:
    """Another transaction cannot take the entity lock while a sync is mid-write."""
    engine, session_maker = engine_factory
    if engine.dialect.name != "postgresql":
        pytest.skip("advisory lock regression requires PostgreSQL")

    entity = await create_indexed_note(
        search_service,
        session_maker,
        test_project,
        title="Locked note",
        body="# Locked note\n\nA note whose vector chunks are written under the entity lock.\n",
    )
    repository = search_service.repository

    acquired = asyncio.Event()
    release = asyncio.Event()
    original_lock = repository._lock_vector_chunk_entities

    async def paused_lock(session, entity_ids) -> None:
        await original_lock(session, entity_ids)
        acquired.set()
        await asyncio.wait_for(release.wait(), timeout=10)

    monkeypatch.setattr(repository, "_lock_vector_chunk_entities", paused_lock)

    sync_task = asyncio.create_task(repository.sync_entity_vectors_batch([entity.id]))
    await asyncio.wait_for(acquired.wait(), timeout=10)

    # A second, independent transaction must not be able to take the same entity lock.
    async with db.scoped_session(session_maker) as probe_session:
        probe = await probe_session.execute(
            text("SELECT pg_try_advisory_xact_lock(:lock_key)"),
            {"lock_key": entity_vector_chunk_lock_key(test_project.id, entity.id)},
        )
        assert probe.scalar() is False

    release.set()
    result = await asyncio.wait_for(sync_task, timeout=10)

    assert result.entities_synced == 1
    assert result.entities_failed == 0
    manifest = await repository.get_entity_chunk_manifest(entity.id)
    assert manifest
    assert {row.embedding_status for row in manifest} == {"ready"}


@pytest.mark.asyncio
async def test_two_syncs_of_one_note_finish_without_a_deadlock(
    engine_factory,
    search_service,
    test_project,
) -> None:
    """Concurrent syncs of one entity serialize instead of deadlocking."""
    engine, session_maker = engine_factory
    if engine.dialect.name != "postgresql":
        pytest.skip("advisory lock regression requires PostgreSQL")

    entity = await create_indexed_note(
        search_service,
        session_maker,
        test_project,
        title="Contended note",
        body="# Contended note\n\nFirst generation of the contended note.\n",
    )
    repository = search_service.repository
    await asyncio.wait_for(repository.sync_entity_vectors_batch([entity.id]), timeout=10)

    await update_note_body(
        search_service,
        session_maker,
        test_project,
        entity,
        body="# Contended note\n\nSecond generation of the contended note, with new text.\n",
    )

    first, second = await asyncio.wait_for(
        asyncio.gather(
            repository.sync_entity_vectors_batch([entity.id]),
            repository.sync_entity_vectors_batch([entity.id]),
        ),
        timeout=10,
    )

    assert first.entities_failed == 0
    assert second.entities_failed == 0

    # The final manifest is exactly the current generation: no stale ready chunk.
    manifest = await repository.get_entity_chunk_manifest(entity.id)
    assert manifest
    assert {row.embedding_status for row in manifest} == {"ready"}
    async with db.scoped_session(session_maker) as session:
        source_rows = await repository._fetch_prepare_window_source_rows(session, [entity.id])
    current_keys = {
        str(record["chunk_key"])
        for record in repository._build_chunk_records(source_rows.get(entity.id, []))
    }
    assert current_keys
    assert {row.chunk_key for row in manifest} == current_keys


@pytest.mark.asyncio
async def test_sqlite_sync_issues_no_advisory_lock(
    engine_factory,
    search_service,
    test_project,
) -> None:
    """SQLite keeps its single-writer behavior: the entity lock never runs there."""
    engine, session_maker = engine_factory
    if engine.dialect.name != "sqlite":
        pytest.skip("SQLite-only check that the advisory lock is not issued")

    entity = await create_indexed_note(
        search_service,
        session_maker,
        test_project,
        title="SQLite note",
        body="# SQLite note\n\nA note synced without any advisory lock statement.\n",
    )

    with recorded_statements(engine) as statements:
        result = await search_service.sync_entity_vectors(entity.id)

    assert result.entities_synced == 1
    assert not any("pg_advisory_xact_lock" in statement for statement in statements)


@pytest.mark.semantic
@pytest.mark.asyncio
async def test_independent_sqlite_repositories_sync_the_same_note(
    engine_factory, search_service, test_project, app_config
) -> None:
    """Concurrent requests must not leave a ready note flagged for another pass."""
    engine, session_maker = engine_factory
    if engine.dialect.name != "sqlite":
        pytest.skip("SQLite writer contention")

    first = search_service.repository
    second = create_search_repository(
        session_maker, project_id=test_project.id, app_config=app_config
    )
    # Finish one-time setup before the two requests race on the first chunk.
    await second.init_search_index()
    for repository in (first, second):
        assert isinstance(repository, SQLiteSearchRepository)
        assert await repository.semantic_effectively_enabled()
        await repository._ensure_vector_tables()

    assert __doc__
    entity = await create_indexed_note(
        search_service,
        session_maker,
        test_project,
        title="Vector sync concurrency",
        body=__doc__,
    )
    with recorded_statements(engine) as statements:
        results = await asyncio.gather(
            first.sync_entity_vectors(entity.id),
            second.sync_entity_vectors(entity.id),
        )
    # The race may serialize by chance. Both writers must reserve SQLite's writer
    # slot before the second read, even when the scheduler happens to be kind.
    assert statements.count("BEGIN IMMEDIATE") >= 2
    assert all(result.entities_synced == 1 for result in results)
    manifest = await first.get_entity_chunk_manifest(entity.id)
    assert {row.embedding_status for row in manifest} == {"ready"}
    async with db.scoped_session(session_maker) as session:
        saved = await session.get(Entity, entity.id)
        assert saved is not None
        assert saved.vector_sync_deferred_at is None
        assert saved.embedded_checksum == entity.checksum
