"""The generation-fenced refresh load reads linear rows from one pinned snapshot."""

import sqlite3
from collections.abc import AsyncGenerator, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import and_, event, func, select
from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.models import Entity, NoteContent, Observation, Relation, RelationSearchRefresh
from basic_memory.repository.project_repository import ProjectRepository
from basic_memory.repository.relation_repository import RelationRepository
from sqlite_test_schema import restore_sqlite_schema

OBSERVATION_COUNT = 24
RELATION_COUNT = 24
MARKER_COUNT = 2


@dataclass(frozen=True)
class SeededGeneration:
    """The accepted generation-1 note the loader is asked to refresh."""

    project_id: int
    entity_id: int
    target_id: int
    observation_ids: tuple[int, ...]
    relation_ids: tuple[int, ...]
    refresh_ids: tuple[int, ...]


@dataclass(frozen=True)
class WalDatabase:
    """A real file-backed WAL database owning one project row."""

    path: Path
    engine: AsyncEngine
    session_maker: async_sessionmaker[AsyncSession]
    project_id: int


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


@contextmanager
def racing_commit_on_first(
    engine: AsyncEngine, statement_fragment: str, commit: Callable[[], None]
) -> Iterator[list[str]]:
    """Run ``commit`` from inside the driver hook of the first matching statement."""
    sync_engine = engine.sync_engine
    raced: list[str] = []

    def race(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if raced or statement_fragment not in statement:
            return
        raced.append(statement)
        commit()

    event.listen(sync_engine, "before_cursor_execute", race)
    try:
        yield raced
    finally:
        event.remove(sync_engine, "before_cursor_execute", race)


def _entity(project_id: int, *, title: str) -> Entity:
    now = datetime.now(timezone.utc)
    return Entity(
        project_id=project_id,
        title=title,
        note_type="note",
        permalink=f"notes/{title.lower().replace(' ', '-')}",
        file_path=f"notes/{title}.md",
        content_type="text/markdown",
        created_at=now,
        updated_at=now,
    )


async def _seed_generation_one(
    session_maker: async_sessionmaker[AsyncSession],
    project_id: int,
) -> SeededGeneration:
    """Write one accepted generation-1 note with its observations, relations and markers."""
    async with db.scoped_session(session_maker) as session:
        source = _entity(project_id, title="Generation Source")
        target = _entity(project_id, title="Generation Target")
        session.add_all([source, target])
        await session.flush()

        session.add(
            NoteContent(
                entity_id=source.id,
                project_id=project_id,
                external_id=source.external_id,
                file_path=source.file_path,
                markdown_content="# Generation 1\n",
                db_version=1,
                db_checksum="checksum-1",
                file_write_status="synced",
            )
        )
        observations = [
            Observation(
                project_id=project_id,
                entity_id=source.id,
                content=f"generation one observation {index}",
                category="note",
            )
            for index in range(OBSERVATION_COUNT)
        ]
        relations = [
            Relation(
                project_id=project_id,
                from_id=source.id,
                to_id=target.id,
                to_name=target.title,
                relation_type=f"links_{index}",
                generation=1,
            )
            for index in range(RELATION_COUNT)
        ]
        session.add_all([*observations, *relations])
        await session.flush()

        markers = [
            RelationSearchRefresh(project_id=project_id, entity_id=source.id)
            for _ in range(MARKER_COUNT)
        ]
        session.add_all(markers)
        await session.flush()

        return SeededGeneration(
            project_id=project_id,
            entity_id=source.id,
            target_id=target.id,
            observation_ids=tuple(sorted(observation.id for observation in observations)),
            relation_ids=tuple(sorted(relation.id for relation in relations)),
            refresh_ids=tuple(sorted(marker.id for marker in markers)),
        )


def _load_statements(statements: list[str]) -> list[str]:
    """Drop the connection-setup PRAGMAs the session scope issues before the load."""
    return [
        statement for statement in statements if not statement.lstrip().upper().startswith("PRAGMA")
    ]


def _committed_generation_two(db_path: Path, seeded: SeededGeneration) -> None:
    """Commit an accepted generation 2 on its own connection, as a concurrent writer would."""
    connection = sqlite3.connect(db_path, isolation_level=None)
    try:
        connection.execute("PRAGMA busy_timeout=10000")
        connection.execute("BEGIN")
        connection.execute(
            "UPDATE note_content SET db_version = 2, markdown_content = ?, db_checksum = ? "
            "WHERE entity_id = ? AND project_id = ?",
            ("# Generation 2\n", "checksum-2", seeded.entity_id, seeded.project_id),
        )
        connection.execute("DELETE FROM observation WHERE entity_id = ?", (seeded.entity_id,))
        connection.execute(
            "INSERT INTO observation (project_id, entity_id, content, category) "
            "VALUES (?, ?, ?, ?)",
            (seeded.project_id, seeded.entity_id, "generation two observation", "note"),
        )
        connection.execute("DELETE FROM relation WHERE from_id = ?", (seeded.entity_id,))
        connection.execute(
            "INSERT INTO relation (project_id, from_id, to_id, to_name, relation_type, generation) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                seeded.project_id,
                seeded.entity_id,
                seeded.target_id,
                "Generation Target",
                "generation_two_link",
                2,
            ),
        )
        connection.execute("COMMIT")
    finally:
        connection.close()


@pytest.mark.asyncio
async def test_sqlite_generation_load_is_linear_not_cartesian(
    relation_repository: RelationRepository,
    session_maker: async_sessionmaker[AsyncSession],
    test_project,
    engine_factory,
    db_backend,
) -> None:
    """A 24 x 24 x 2 note reads M + O + R rows, not the joinedload fan-out (#2208)."""
    if db_backend != "sqlite":
        pytest.skip("the selectinload split is a SQLite-only fix")
    engine, _ = engine_factory
    seeded = await _seed_generation_one(session_maker, test_project.id)

    with recorded_statements(engine) as statements:
        async with db.scoped_session(session_maker) as session:
            refresh = await relation_repository.load_search_refresh_for_generation(
                session, entity_id=seeded.entity_id, generation=1
            )

    assert refresh is not None
    load_statements = _load_statements(statements)

    # One deferred BEGIN pins the snapshot the three eager-load statements share.
    assert [statement for statement in load_statements if statement.startswith("BEGIN")] == [
        "BEGIN"
    ]

    # The primary statement carries the entity, the generation fence and the markers.
    primary_statements = [statement for statement in load_statements if "note_content" in statement]
    assert len(primary_statements) == 1
    assert "observation" not in primary_statements[0]
    assert "FROM relation" not in primary_statements[0]

    # Each collection is loaded by its own statement: no statement fans one out
    # across the other, which is the shape that materialized O * R * M rows.
    assert len([s for s in load_statements if "FROM observation" in s]) == 1
    assert len([s for s in load_statements if "FROM relation" in s]) == 1
    assert not [s for s in load_statements if "JOIN observation" in s and "FROM relation" in s]

    # Payload: the eager loads are complete, so nothing here lazy-loads after the
    # session closed.
    entity = refresh.entity
    assert entity.id == seeded.entity_id
    assert tuple(sorted(o.id for o in entity.observations)) == seeded.observation_ids
    assert "observations" not in inspect(entity).unloaded
    assert "outgoing_relations" not in inspect(entity).unloaded

    assert tuple(sorted(r.id for r in entity.outgoing_relations)) == seeded.relation_ids
    for relation in entity.outgoing_relations:
        assert relation.from_entity.id == seeded.entity_id
        assert relation.to_entity.id == seeded.target_id
        assert "from_entity" not in inspect(relation).unloaded
        assert "to_entity" not in inspect(relation).unloaded
    assert refresh.refresh_ids == seeded.refresh_ids

    # What the previous joinedload shape materialized before unique() deduplicated it.
    entity_table = Entity.__table__
    note_content_table = NoteContent.__table__
    marker_table = RelationSearchRefresh.__table__
    observation_table = Observation.__table__
    relation_table = Relation.__table__
    old_fan_out = (
        entity_table.join(
            note_content_table,
            and_(
                note_content_table.c.project_id == entity_table.c.project_id,
                note_content_table.c.entity_id == entity_table.c.id,
            ),
        )
        .outerjoin(
            marker_table,
            and_(
                marker_table.c.project_id == entity_table.c.project_id,
                marker_table.c.entity_id == entity_table.c.id,
                marker_table.c.publication_generation.is_(None),
            ),
        )
        .join(observation_table, observation_table.c.entity_id == entity_table.c.id)
        .join(relation_table, relation_table.c.from_id == entity_table.c.id)
    )
    async with db.scoped_session(session_maker) as session:
        old_row_count = await session.scalar(
            select(func.count())
            .select_from(old_fan_out)
            .where(entity_table.c.project_id == seeded.project_id)
        )
    assert old_row_count == OBSERVATION_COUNT * RELATION_COUNT * MARKER_COUNT

    # The fence still refuses a generation that is no longer accepted.
    async with db.scoped_session(session_maker) as session:
        assert (
            await relation_repository.load_search_refresh_for_generation(
                session, entity_id=seeded.entity_id, generation=2
            )
            is None
        )


@pytest.mark.asyncio
async def test_postgres_generation_load_keeps_one_statement(
    relation_repository: RelationRepository,
    session_maker: async_sessionmaker[AsyncSession],
    test_project,
    engine_factory,
    db_backend,
) -> None:
    """Postgres keeps its unchanged single fanned-out statement and its payload."""
    if db_backend != "postgres":
        pytest.skip("Postgres intentionally keeps the joinedload statement")
    engine, _ = engine_factory
    seeded = await _seed_generation_one(session_maker, test_project.id)

    with recorded_statements(engine) as statements:
        async with db.scoped_session(session_maker) as session:
            refresh = await relation_repository.load_search_refresh_for_generation(
                session, entity_id=seeded.entity_id, generation=1
            )

    assert refresh is not None
    load_statements = _load_statements(statements)
    assert len(load_statements) == 1
    assert "JOIN observation" in load_statements[0]
    assert "relation" in load_statements[0]
    assert not [statement for statement in load_statements if statement.startswith("BEGIN")]

    entity = refresh.entity
    assert tuple(sorted(o.id for o in entity.observations)) == seeded.observation_ids
    assert tuple(sorted(r.id for r in entity.outgoing_relations)) == seeded.relation_ids
    assert {relation.to_entity.id for relation in entity.outgoing_relations} == {seeded.target_id}
    assert refresh.refresh_ids == seeded.refresh_ids


@pytest_asyncio.fixture
async def wal_database(tmp_path: Path, sqlite_schema_script) -> AsyncGenerator[WalDatabase, None]:
    """A file-backed WAL database with one project row, and its engine kept alive."""
    db_path = tmp_path / "race.db"
    async with db.engine_session_factory(db_path=db_path, db_type=db.DatabaseType.FILESYSTEM) as (
        engine,
        session_maker,
    ):
        await restore_sqlite_schema(engine, sqlite_schema_script)
        async with db.scoped_session(session_maker) as session:
            project = await ProjectRepository().create(
                session,
                {
                    "name": "relation-refresh-race",
                    "description": "File-backed WAL database for the pinned-read test",
                    "path": str(tmp_path),
                    "is_active": True,
                },
            )
        yield WalDatabase(
            path=db_path,
            engine=engine,
            session_maker=session_maker,
            project_id=project.id,
        )


@pytest.mark.asyncio
async def test_sqlite_read_snapshot_survives_a_concurrent_generation_commit(
    wal_database: WalDatabase,
    db_backend,
) -> None:
    """A generation-2 commit mid-load cannot leak into the generation-1 refresh."""
    if db_backend != "sqlite":
        pytest.skip("the pinned read snapshot is a SQLite-only fix")
    relation_repository = RelationRepository(project_id=wal_database.project_id)

    # The premise of the test is a real WAL database; the in-memory test backend
    # cannot reproduce a second reader/writer connection at all.
    async with wal_database.engine.connect() as connection:
        journal_mode = (await connection.exec_driver_sql("PRAGMA journal_mode")).scalar_one()
    assert journal_mode == "wal"

    seeded = await _seed_generation_one(wal_database.session_maker, wal_database.project_id)

    # Trigger: the loader's own transaction is pinned and has read the fenced row,
    # and its first eager-load statement is about to run.
    # Why: that is the exact window a concurrent accepted generation could split,
    # because pysqlite takes a fresh snapshot per SELECT without the pin.
    # Outcome: the generation-2 rows committed here must stay invisible to this load.
    with racing_commit_on_first(
        wal_database.engine,
        "FROM observation",
        lambda: _committed_generation_two(wal_database.path, seeded),
    ) as raced:
        async with db.scoped_session(wal_database.session_maker) as session:
            refresh = await relation_repository.load_search_refresh_for_generation(
                session, entity_id=seeded.entity_id, generation=1
            )

    assert raced, "the generation-2 commit never ran inside the load"
    assert refresh is not None
    assert tuple(sorted(o.id for o in refresh.entity.observations)) == seeded.observation_ids
    assert {observation.content for observation in refresh.entity.observations} == {
        f"generation one observation {index}" for index in range(OBSERVATION_COUNT)
    }
    assert tuple(sorted(r.id for r in refresh.entity.outgoing_relations)) == seeded.relation_ids
    assert {relation.relation_type for relation in refresh.entity.outgoing_relations} == {
        f"links_{index}" for index in range(RELATION_COUNT)
    }
    assert refresh.refresh_ids == seeded.refresh_ids

    # The generation-2 commit won, so generation 1 is now a stale fence.
    async with db.scoped_session(wal_database.session_maker) as session:
        assert (
            await relation_repository.load_search_refresh_for_generation(
                session, entity_id=seeded.entity_id, generation=1
            )
            is None
        )


@pytest.mark.asyncio
async def test_pin_defers_to_a_caller_transaction_already_open(
    relation_repository: RelationRepository,
    session_maker: async_sessionmaker[AsyncSession],
    test_project,
    engine_factory,
    db_backend,
) -> None:
    """A session that already wrote holds a driver transaction and is not re-pinned."""
    if db_backend != "sqlite":
        pytest.skip("the pinned read snapshot is a SQLite-only fix")
    engine, _ = engine_factory
    seeded = await _seed_generation_one(session_maker, test_project.id)

    with recorded_statements(engine) as statements:
        async with db.scoped_session(session_maker) as session:
            session.add(
                RelationSearchRefresh(project_id=test_project.id, entity_id=seeded.entity_id)
            )
            await session.flush()
            refresh = await relation_repository.load_search_refresh_for_generation(
                session, entity_id=seeded.entity_id, generation=1
            )

    assert refresh is not None
    load_statements = _load_statements(statements)
    assert not [statement for statement in load_statements if statement.startswith("BEGIN")]
    assert len(refresh.refresh_ids) == MARKER_COUNT + 1
    assert tuple(sorted(o.id for o in refresh.entity.observations)) == (seeded.observation_ids)
