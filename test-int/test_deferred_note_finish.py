"""A save returns at its commit; its search row, graph and cache retire follow it.

A note save hands its post-commit work (the hot search row, the relation publication,
the linked-note read and the cached reads they make stale) to a finish scheduler. These
tests hold that work, reorder it, drop it and run it late, against a real database and
the production mutation dependencies. They pin what makes deferring it safe: the save
does not wait for it, a newer save wins, the materialization index's rows survive a late
hot refresh, a dropped item is repaired by the materialization index, one-shot clients
drain it before they exit, and a server's shutdown waits for it only so long.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import nullcontext
from dataclasses import dataclass, field

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.config import BasicMemoryConfig
from basic_memory.deps import services as services_deps
from basic_memory.index import note_content_materialization
from basic_memory.index.local_notes import LocalAcceptedNotePreparerFactory
from basic_memory.index.note_content_materialization import (
    InProcessNoteFinishScheduler,
    drain_pending_materializations,
    shut_down_note_finishes,
)
from basic_memory.indexing.accepted_note_mutation_runner import (
    AcceptedNoteMutationDependencies,
    AcceptedNoteMutationMovePolicy,
)
from basic_memory.indexing.relation_persistence import RelationGenerationPublication
from basic_memory.models import (
    Entity,
    NoteSection,
    Observation,
    Project,
    Relation,
    RelationSearchRefresh,
)
from basic_memory.read_cache import ReadCacheChange, ReadCacheInvalidationStatus
from basic_memory.repository import ProjectRepository
from basic_memory.repository.accepted_note_repositories import AcceptedNoteRepositories
from basic_memory.repository.search_repository import create_search_repository
from basic_memory.schemas.base import Entity as EntitySchema
from basic_memory.schemas.request import EditEntityRequest
from basic_memory.services import note_content_writes
from basic_memory.services.note_content_writes import (
    AcceptedNoteChange,
    DeferredNoteFinish,
    NoteContentMutationService,
    NoteFinishKey,
    NoteFinishScheduler,
)

type SessionMaker = async_sessionmaker[AsyncSession]

FIRST_DRAFT = """# Draft

## Facts

- [fact] alphaword holds
- relates_to [[First Target]]
"""

SECOND_DRAFT = """# Draft

## Findings

- [finding] betaword holds
- builds_on [[Second Target]]
"""


# --- Fixtures ---


@pytest.fixture
def session_maker(engine_factory: tuple[AsyncEngine, SessionMaker]) -> SessionMaker:
    return engine_factory[1]


@pytest.fixture
def dependencies(
    session_maker: SessionMaker,
    app_config: BasicMemoryConfig,
) -> AcceptedNoteMutationDependencies:
    """The same dependency graph the local API builds for its note routes."""
    repositories = AcceptedNoteRepositories(
        external_vector_cleaner_factory=lambda project_id: create_search_repository(
            session_maker=session_maker,
            project_id=project_id,
            app_config=app_config,
        )
    )
    return AcceptedNoteMutationDependencies(
        project_repository=ProjectRepository(),
        lookup_repositories=repositories,
        preparer_factory=LocalAcceptedNotePreparerFactory(
            session_maker=session_maker,
            app_config=app_config,
        ),
        write_repositories=repositories,
        move_policy=AcceptedNoteMutationMovePolicy(
            update_permalinks_on_move=app_config.update_permalinks_on_move,
        ),
        verify_storage_absent_on_create=True,
    )


@pytest_asyncio.fixture
async def finish_pool(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """Give the test its own finish pool, so no worker outlives the test's event loop."""
    pool = note_content_materialization._MaterializationWorkerPool(
        failure_message="Deferred note finish failed"
    )
    monkeypatch.setattr(note_content_materialization, "_note_finish_pool", pool)
    yield
    await pool.aclose()


@dataclass
class HeldNoteFinishes:
    """A finish scheduler that holds each save's work until the test runs or drops it."""

    session_maker: SessionMaker
    held: list[tuple[NoteFinishKey, DeferredNoteFinish]] = field(default_factory=list)

    async def schedule_note_finish(self, work: DeferredNoteFinish, *, key: NoteFinishKey) -> None:
        self.held.append((key, work))

    async def run(self, index: int) -> None:
        _, work = self.held.pop(index)
        await work(self.session_maker)


@dataclass
class RecordingReadCache:
    """Record every change a save asks the read cache to retire, in order."""

    changes: list[ReadCacheChange] = field(default_factory=list)

    async def invalidate(
        self, project_id: str, change: ReadCacheChange
    ) -> ReadCacheInvalidationStatus:
        self.changes.append(change)
        return ReadCacheInvalidationStatus.invalidated

    async def invalidate_project(self, project_id: str) -> ReadCacheInvalidationStatus:
        self.changes.append(ReadCacheChange.whole_project())
        return ReadCacheInvalidationStatus.invalidated


def pooled_scheduler(session_maker: SessionMaker) -> InProcessNoteFinishScheduler:
    return InProcessNoteFinishScheduler(
        session_scope=lambda: nullcontext(session_maker),
        workers=2,
    )


def mutation_service(
    session_maker: SessionMaker,
    dependencies: AcceptedNoteMutationDependencies,
    *,
    finish_scheduler: NoteFinishScheduler | None,
    read_cache: RecordingReadCache | None = None,
) -> NoteContentMutationService:
    return NoteContentMutationService(
        session_maker=session_maker,
        mutation_dependencies=dependencies,
        read_cache=read_cache,
        finish_scheduler=finish_scheduler,
    )


# --- Saves and State ---


async def create(
    service: NoteContentMutationService,
    project: Project,
    *,
    title: str = "Draft",
    directory: str = "notes",
    content: str = FIRST_DRAFT,
) -> AcceptedNoteChange:
    return await service.create_note(
        project_external_id=project.external_id,
        data=EntitySchema(title=title, directory=directory, content=content),
        user_profile_id=None,
        source="api",
    )


async def update(
    service: NoteContentMutationService,
    project: Project,
    note_external_id: str,
    *,
    title: str = "Draft",
    directory: str = "notes",
    content: str = SECOND_DRAFT,
) -> AcceptedNoteChange:
    return await service.update_note(
        project_external_id=project.external_id,
        entity_external_id=note_external_id,
        data=EntitySchema(title=title, directory=directory, content=content),
        user_profile_id=None,
        source="api",
    )


def note_ids(change: AcceptedNoteChange) -> tuple[str, int]:
    """The saved note's external id and entity id."""
    project_change = change.project_change
    assert project_change is not None
    return project_change.note_external_id, project_change.entity_id


@dataclass(frozen=True)
class PublishedGraph:
    observations: list[tuple[str, str]]
    relations: list[tuple[str, str]]
    sections: list[tuple[str, int]]


async def published_graph(session_maker: SessionMaker, entity_id: int) -> PublishedGraph:
    async with db.scoped_session(session_maker) as session:
        observations = await session.execute(
            select(Observation.category, Observation.content).where(
                Observation.entity_id == entity_id
            )
        )
        relations = await session.execute(
            select(Relation.relation_type, Relation.to_name).where(Relation.from_id == entity_id)
        )
        sections = await session.execute(
            select(NoteSection.heading, NoteSection.level).where(NoteSection.entity_id == entity_id)
        )
        return PublishedGraph(
            observations=sorted(observations.tuples().all()),
            relations=sorted(relations.tuples().all()),
            sections=sorted(sections.tuples().all()),
        )


async def search_rows(session_maker: SessionMaker, entity_id: int) -> list[tuple[str, str]]:
    """Each search row of the note, as (type, content snippet)."""
    async with db.scoped_session(session_maker) as session:
        rows = await session.execute(
            text("SELECT type, content_snippet FROM search_index WHERE entity_id = :entity_id"),
            {"entity_id": entity_id},
        )
        return sorted((row_type, snippet or "") for row_type, snippet in rows.tuples().all())


async def body_snippets(session_maker: SessionMaker, entity_id: int) -> list[str]:
    return [
        snippet
        for row_type, snippet in await search_rows(session_maker, entity_id)
        if row_type == "entity"
    ]


async def pending_generations(session_maker: SessionMaker, entity_id: int) -> list[int]:
    """Generations whose graph is accepted but not yet published."""
    async with db.scoped_session(session_maker) as session:
        generations = await session.scalars(
            select(RelationSearchRefresh.publication_generation)
            .where(
                RelationSearchRefresh.entity_id == entity_id,
                RelationSearchRefresh.publication_generation.is_not(None),
            )
            .order_by(RelationSearchRefresh.publication_generation)
        )
        return [int(generation) for generation in generations if generation is not None]


async def found_by_search(
    session_maker: SessionMaker,
    app_config: BasicMemoryConfig,
    project: Project,
    word: str,
) -> set[int | None]:
    repository = create_search_repository(
        session_maker=session_maker, project_id=project.id, app_config=app_config
    )
    return {row.entity_id for row in await repository.search(search_text=word)}


# --- The save does not wait ---


async def test_saves_return_while_their_search_refresh_and_publish_are_held(
    monkeypatch: pytest.MonkeyPatch,
    session_maker: SessionMaker,
    dependencies: AcceptedNoteMutationDependencies,
    app_config: BasicMemoryConfig,
    test_project: Project,
    finish_pool: None,
) -> None:
    """Create, update, edit and move all return while their deferred work is held."""
    gate = asyncio.Event()
    refresh = note_content_writes.refresh_accepted_note_search_index
    publish = NoteContentMutationService._publish_relation_generation

    async def held_refresh(*args, **kwargs) -> bool:
        await gate.wait()
        return await refresh(*args, **kwargs)

    async def held_publish(
        self: NoteContentMutationService,
        publication: RelationGenerationPublication | None,
        *,
        session_maker: SessionMaker,
    ) -> frozenset[str]:
        await gate.wait()
        return await publish(self, publication, session_maker=session_maker)

    monkeypatch.setattr(note_content_writes, "refresh_accepted_note_search_index", held_refresh)
    monkeypatch.setattr(NoteContentMutationService, "_publish_relation_generation", held_publish)
    service = mutation_service(
        session_maker, dependencies, finish_scheduler=pooled_scheduler(session_maker)
    )

    # Every save must return while the gate is shut; a save that waited would time out.
    async with asyncio.timeout(10):
        created = await create(service, test_project)
        note_external_id, entity_id = note_ids(created)
        await update(service, test_project, note_external_id)
        await service.edit_note(
            project_external_id=test_project.external_id,
            entity_external_id=note_external_id,
            data=EditEntityRequest(operation="append", content="## Notes\n\ngammaword appended"),
            user_profile_id=None,
            source="api",
        )
        moved = await service.move_note(
            project_external_id=test_project.external_id,
            entity_external_id=note_external_id,
            destination_path="archive/Draft.md",
            user_profile_id=None,
            source="api",
        )
    assert moved.project_change is not None
    assert moved.project_change.db_version == 4

    # No deferred item has finished: no hot search row, and every accepted generation's
    # graph is still pending publication.
    assert await body_snippets(session_maker, entity_id) == []
    assert await pending_generations(session_maker, entity_id) == [1, 2, 3, 4]

    gate.set()
    await drain_pending_materializations()

    # The last save's work wins: the older items found a newer version and stood down.
    [body] = await body_snippets(session_maker, entity_id)
    assert "betaword" in body and "gammaword" in body
    assert await found_by_search(session_maker, app_config, test_project, "gammaword") == {
        entity_id
    }
    assert await pending_generations(session_maker, entity_id) == []
    assert await published_graph(session_maker, entity_id) == PublishedGraph(
        observations=[("finding", "betaword holds")],
        relations=[("builds_on", "Second Target")],
        sections=[("Draft", 1), ("Findings", 2), ("Notes", 2)],
    )


async def test_drained_deferred_work_matches_the_inline_path(
    session_maker: SessionMaker,
    dependencies: AcceptedNoteMutationDependencies,
    test_project: Project,
    finish_pool: None,
) -> None:
    """The same saves leave the same search row and graph, deferred or inline."""
    inline = mutation_service(session_maker, dependencies, finish_scheduler=None)
    deferred = mutation_service(
        session_maker, dependencies, finish_scheduler=pooled_scheduler(session_maker)
    )

    entity_ids: list[int] = []
    for service, directory in ((inline, "inline"), (deferred, "deferred")):
        created = await create(service, test_project, directory=directory)
        note_external_id, entity_id = note_ids(created)
        await update(service, test_project, note_external_id, directory=directory)
        entity_ids.append(entity_id)
    await drain_pending_materializations()

    inline_id, deferred_id = entity_ids
    assert await search_rows(session_maker, deferred_id) == await search_rows(
        session_maker, inline_id
    )
    assert await published_graph(session_maker, deferred_id) == await published_graph(
        session_maker, inline_id
    )
    assert await published_graph(session_maker, deferred_id) == PublishedGraph(
        observations=[("finding", "betaword holds")],
        relations=[("builds_on", "Second Target")],
        sections=[("Draft", 1), ("Findings", 2)],
    )


# --- Ordering invariants ---


async def test_an_earlier_saves_late_work_never_overwrites_a_later_save(
    session_maker: SessionMaker,
    dependencies: AcceptedNoteMutationDependencies,
    test_project: Project,
) -> None:
    """The first save's work runs last and changes nothing the second save published."""
    held = HeldNoteFinishes(session_maker)
    service = mutation_service(session_maker, dependencies, finish_scheduler=held)
    created = await create(service, test_project)
    note_external_id, entity_id = note_ids(created)
    await update(service, test_project, note_external_id)
    assert len(held.held) == 2

    await held.run(1)
    later = (
        await search_rows(session_maker, entity_id),
        await published_graph(session_maker, entity_id),
    )
    [body] = await body_snippets(session_maker, entity_id)
    assert "betaword" in body

    await held.run(0)

    assert (
        await search_rows(session_maker, entity_id),
        await published_graph(session_maker, entity_id),
    ) == later
    assert later[1].observations == [("finding", "betaword holds")]
    assert await pending_generations(session_maker, entity_id) == []


async def test_a_hot_refresh_after_the_materialization_index_keeps_the_index_rows(
    monkeypatch: pytest.MonkeyPatch,
    client: AsyncClient,
    session_maker: SessionMaker,
    test_project: Project,
) -> None:
    """A late hot refresh stands down instead of deleting the index's search rows."""
    held = HeldNoteFinishes(session_maker)
    monkeypatch.setattr(services_deps, "InProcessNoteFinishScheduler", lambda **_: held)

    # In tests the route materializes and indexes the note inline, after the save
    # returned and before its held post-commit work runs.
    response = await client.post(
        f"/v2/projects/{test_project.external_id}/knowledge/entities",
        json={"title": "Indexed First", "directory": "notes", "content": FIRST_DRAFT},
        params={"fast": False},
    )
    assert response.status_code == 202, response.text
    entity_id = response.json()["id"]
    indexed = await search_rows(session_maker, entity_id)
    assert {row_type for row_type, _ in indexed} >= {"entity", "observation", "relation"}

    [_] = held.held
    await held.run(0)

    assert await search_rows(session_maker, entity_id) == indexed


async def test_a_dropped_item_is_repaired_by_the_materialization_index(
    monkeypatch: pytest.MonkeyPatch,
    client: AsyncClient,
    session_maker: SessionMaker,
    test_project: Project,
) -> None:
    """A deferred item that never runs leaves the marker, and the index publishes the graph."""
    pending_when_dropped: list[list[int]] = []

    @dataclass
    class DroppingNoteFinishes:
        """Drop each save's work, as a crash before it ran would, noting the marker."""

        async def schedule_note_finish(
            self, work: DeferredNoteFinish, *, key: NoteFinishKey
        ) -> None:
            _, entity_id = key
            pending_when_dropped.append(await pending_generations(session_maker, entity_id))

    monkeypatch.setattr(
        services_deps, "InProcessNoteFinishScheduler", lambda **_: DroppingNoteFinishes()
    )

    response = await client.post(
        f"/v2/projects/{test_project.external_id}/knowledge/entities",
        json={"title": "Dropped", "directory": "notes", "content": FIRST_DRAFT},
        params={"fast": False},
    )
    assert response.status_code == 202, response.text
    entity_id = response.json()["id"]

    # The accept committed the pending marker, so readers hold graph conclusions.
    assert pending_when_dropped == [[1]]
    # The route's materialization index then published the graph and wrote the rows.
    assert await pending_generations(session_maker, entity_id) == []
    assert await published_graph(session_maker, entity_id) == PublishedGraph(
        observations=[("fact", "alphaword holds")],
        relations=[("relates_to", "First Target")],
        sections=[("Draft", 1), ("Facts", 2)],
    )
    row_types = {row_type for row_type, _ in await search_rows(session_maker, entity_id)}
    assert row_types >= {"entity", "observation", "relation"}


# --- Read cache phases ---


async def test_the_save_retires_its_own_reads_and_the_deferred_work_retires_the_rest(
    session_maker: SessionMaker,
    dependencies: AcceptedNoteMutationDependencies,
    test_project: Project,
) -> None:
    """The note's own reads go before the response; linked notes' go after the publish."""
    held = HeldNoteFinishes(session_maker)
    read_cache = RecordingReadCache()
    service = mutation_service(
        session_maker, dependencies, finish_scheduler=held, read_cache=read_cache
    )
    target = await create(service, test_project, title="Target", content="# Target\n")
    await held.run(0)
    source = await create(
        service, test_project, title="Source", content="# Source\n\n- links_to [[Target]]\n"
    )
    await held.run(0)
    target_external_id, target_entity_id = note_ids(target)
    source_external_id, _ = note_ids(source)
    await resolve_links_to(session_maker, target_entity_id)
    read_cache.changes.clear()

    await service.move_note(
        project_external_id=test_project.external_id,
        entity_external_id=target_external_id,
        destination_path="archive/Target.md",
        user_profile_id=None,
        source="api",
    )
    # Before the response: the moved note's own reads, and nothing about its linkers.
    assert read_cache.changes == [ReadCacheChange.note_identity({target_external_id})]

    await held.run(0)
    assert read_cache.changes[1:] == [
        ReadCacheChange.note_identity({target_external_id, source_external_id})
    ]


async def test_a_failed_deferred_publish_retires_the_whole_project(
    monkeypatch: pytest.MonkeyPatch,
    session_maker: SessionMaker,
    dependencies: AcceptedNoteMutationDependencies,
    test_project: Project,
) -> None:
    held = HeldNoteFinishes(session_maker)
    read_cache = RecordingReadCache()
    service = mutation_service(
        session_maker, dependencies, finish_scheduler=held, read_cache=read_cache
    )

    async def publish_fails(*args, **kwargs) -> frozenset[str]:
        raise OSError("graph publication unavailable")

    monkeypatch.setattr(NoteContentMutationService, "_publish_relation_generation", publish_fails)
    created = await create(service, test_project)
    note_external_id, entity_id = note_ids(created)
    assert read_cache.changes == [ReadCacheChange.note_identity({note_external_id})]

    await held.run(0)

    assert read_cache.changes[1:] == [ReadCacheChange.whole_project()]
    # The marker stays pending, so the materialization index republishes the graph.
    assert await pending_generations(session_maker, entity_id) == [1]


async def test_a_raising_deferred_step_retires_the_whole_project(
    monkeypatch: pytest.MonkeyPatch,
    session_maker: SessionMaker,
    dependencies: AcceptedNoteMutationDependencies,
    test_project: Project,
) -> None:
    held = HeldNoteFinishes(session_maker)
    read_cache = RecordingReadCache()
    service = mutation_service(
        session_maker, dependencies, finish_scheduler=held, read_cache=read_cache
    )

    async def linked_read_fails(*args, **kwargs) -> frozenset[str]:
        raise OSError("linked-note read unavailable")

    monkeypatch.setattr(NoteContentMutationService, "_linked_note_ids", linked_read_fails)
    await create(service, test_project)

    with pytest.raises(OSError, match="linked-note read unavailable"):
        await held.run(0)
    assert read_cache.changes[1:] == [ReadCacheChange.whole_project()]


async def resolve_links_to(session_maker: SessionMaker, target_entity_id: int) -> None:
    """Point unresolved links at the target, as the relation resolution pass would."""
    async with db.scoped_session(session_maker) as session:
        target = await session.get(Entity, target_entity_id)
        assert target is not None
        relations = await session.scalars(
            select(Relation).where(Relation.to_name == target.title, Relation.to_id.is_(None))
        )
        for relation in relations:
            relation.to_id = target_entity_id


# --- One-shot clients ---


async def test_the_one_shot_drain_waits_for_deferred_post_commit_work(
    monkeypatch: pytest.MonkeyPatch,
    session_maker: SessionMaker,
    dependencies: AcceptedNoteMutationDependencies,
    test_project: Project,
    finish_pool: None,
) -> None:
    """A one-shot write's hot search row exists once the client's drain returns."""
    gate = asyncio.Event()
    refresh = note_content_writes.refresh_accepted_note_search_index

    async def held_refresh(*args, **kwargs) -> bool:
        await gate.wait()
        return await refresh(*args, **kwargs)

    monkeypatch.setattr(note_content_writes, "refresh_accepted_note_search_index", held_refresh)
    service = mutation_service(
        session_maker, dependencies, finish_scheduler=pooled_scheduler(session_maker)
    )
    created = await create(service, test_project)
    _, entity_id = note_ids(created)
    assert await body_snippets(session_maker, entity_id) == []

    gate.set()
    await drain_pending_materializations()

    [body] = await body_snippets(session_maker, entity_id)
    assert "alphaword" in body


# --- Server shutdown ---


async def test_shutdown_lets_queued_post_commit_work_finish_within_its_timeout(
    session_maker: SessionMaker,
    finish_pool: None,
) -> None:
    finished: list[NoteFinishKey] = []

    def finishing(key: NoteFinishKey) -> DeferredNoteFinish:
        async def work(_session_maker: SessionMaker) -> None:
            await asyncio.sleep(0)
            finished.append(key)

        return work

    scheduler = pooled_scheduler(session_maker)
    for key in [(1, 1), (1, 2), (1, 1)]:
        await scheduler.schedule_note_finish(finishing(key), key=key)

    await shut_down_note_finishes(timeout_seconds=5)

    assert sorted(finished) == [(1, 1), (1, 1), (1, 2)]


async def test_shutdown_cancels_post_commit_work_still_running_at_its_timeout(
    session_maker: SessionMaker,
    finish_pool: None,
) -> None:
    """Work past the timeout is cancelled, so it never runs against a closed engine."""
    started = asyncio.Event()
    cancelled = asyncio.Event()
    ran_after_cancel: list[str] = []

    async def stuck(_session_maker: SessionMaker) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def queued_behind(_session_maker: SessionMaker) -> None:
        ran_after_cancel.append("queued behind")  # pragma: no cover - must never run

    scheduler = pooled_scheduler(session_maker)
    # One note's items share a worker, so the second waits behind the stuck first.
    await scheduler.schedule_note_finish(stuck, key=(1, 1))
    await scheduler.schedule_note_finish(queued_behind, key=(1, 1))
    await started.wait()

    await shut_down_note_finishes(timeout_seconds=0.05)

    assert cancelled.is_set()
    assert ran_after_cancel == []
