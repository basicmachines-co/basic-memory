"""Note-write relation resolution checks only what the written notes can change.

A project can carry thousands of links to notes that do not exist yet. A job
queued by a note write must not re-check all of them: its cost should follow the
notes written, so a write to such a project costs about what a write to a
project with no dangling links costs.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.config import BasicMemoryConfig
from basic_memory.indexing.job_payloads import ResolveRelationsJobPayload
from basic_memory.indexing.models import RelationTargetRequest
from basic_memory.indexing.relation_resolution import (
    RESOLVE_RELATIONS_NOTE_WRITE_LOOKBACK,
    RepositoryRelationResolutionRuntime,
    ResolveRelationsJobRequest,
    resolve_changed_note_relations,
)
from basic_memory.models import Entity, NoteContent
from basic_memory.repository.entity_repository import EntityRepository
from basic_memory.repository.note_content_repository import NoteContentRepository
from basic_memory.repository.relation_repository import (
    RELATION_GENERATION_WRITE_STATEMENT_SIZE,
    AcceptedRelationWrite,
    RelationRepository,
)
from basic_memory.services.bulk_link_resolver import BulkLinkResolver, LinkTargetIdentity

DANGLING_LINKS = 2_000


@dataclass
class CountingLinkResolver:
    """The real resolver, recording how many links reach the whole-project lookup."""

    resolver: BulkLinkResolver
    full_project_requests: list[RelationTargetRequest] = field(default_factory=list)

    async def resolve_relation_targets(
        self,
        requests: Sequence[RelationTargetRequest],
        *,
        session: AsyncSession,
    ) -> Mapping[RelationTargetRequest, LinkTargetIdentity | None]:
        self.full_project_requests.extend(requests)
        return await self.resolver.resolve_relation_targets(requests, session=session)

    async def resolve_relation_targets_among(
        self,
        requests: Sequence[RelationTargetRequest],
        entities: Sequence[Entity],
        *,
        session: AsyncSession,
    ) -> Mapping[RelationTargetRequest, LinkTargetIdentity | None]:
        return await self.resolver.resolve_relation_targets_among(
            requests, entities, session=session
        )


@dataclass
class RecordingEntityIndexer:
    entity_ids: list[int] = field(default_factory=list)

    async def index_entities(
        self,
        entities: Sequence[Entity],
        *,
        content_by_entity_id: Mapping[int, str],
    ) -> None:
        del content_by_entity_id
        self.entity_ids.extend(entity.id for entity in entities)


@dataclass
class Project:
    session_maker: async_sessionmaker[AsyncSession]
    entity_repository: EntityRepository
    relation_repository: RelationRepository
    link_resolver: CountingLinkResolver
    entity_indexer: RecordingEntityIndexer
    runtime: RepositoryRelationResolutionRuntime

    async def write_note(
        self,
        title: str,
        *,
        updated_at: datetime,
        links: Sequence[str] = (),
    ) -> Entity:
        """Store a synced note and its outgoing links as one accepted generation."""
        project_id = self.entity_repository.project_id
        assert project_id is not None
        slug = title.lower().replace(" ", "-")
        async with db.scoped_session(self.session_maker) as session:
            note = await self.entity_repository.add(
                session,
                Entity(
                    title=title,
                    note_type="note",
                    content_type="text/markdown",
                    file_path=f"{slug}.md",
                    permalink=slug,
                    created_at=updated_at,
                    updated_at=updated_at,
                    project_id=project_id,
                ),
            )
            session.add(
                NoteContent(
                    entity_id=note.id,
                    project_id=project_id,
                    external_id=note.external_id,
                    file_path=note.file_path,
                    markdown_content=f"# {title}\n",
                    db_version=1,
                    db_checksum=f"{slug}-1",
                    file_write_status="synced",
                )
            )
            await session.flush()
            for start in range(0, len(links), RELATION_GENERATION_WRITE_STATEMENT_SIZE):
                result = await self.relation_repository.upsert_relation_generation(
                    session,
                    entity_id=note.id,
                    generation=1,
                    relations=[
                        AcceptedRelationWrite(
                            relation_type="links_to", target_name=link, context=None
                        )
                        for link in links[start : start + RELATION_GENERATION_WRITE_STATEMENT_SIZE]
                    ],
                )
                assert result.generation_is_current
            return note

    async def unresolved_links(self) -> set[str]:
        async with db.scoped_session(self.session_maker) as session:
            return {
                relation.to_name
                for relation in await self.relation_repository.find_unresolved_relations(session)
            }


@pytest.fixture
def project(
    session_maker: async_sessionmaker[AsyncSession],
    entity_repository: EntityRepository,
    app_config: BasicMemoryConfig,
) -> Project:
    project_id = entity_repository.project_id
    assert project_id is not None
    relation_repository = RelationRepository(project_id=project_id)
    link_resolver = CountingLinkResolver(BulkLinkResolver(entity_repository, app_config))
    entity_indexer = RecordingEntityIndexer()
    return Project(
        session_maker=session_maker,
        entity_repository=entity_repository,
        relation_repository=relation_repository,
        link_resolver=link_resolver,
        entity_indexer=entity_indexer,
        runtime=RepositoryRelationResolutionRuntime(
            session_maker=session_maker,
            relation_repository=relation_repository,
            entity_repository=entity_repository,
            note_content_repository=NoteContentRepository(project_id=project_id),
            target_resolver=link_resolver,
            entity_indexer=entity_indexer,
        ),
    )


EARLIER = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
WRITE_JOB_QUEUED = datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc)
LATER = WRITE_JOB_QUEUED + timedelta(seconds=5)


@pytest.mark.asyncio
async def test_note_write_does_not_recheck_links_no_written_note_can_satisfy(
    project: Project,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Thousands of dangling links add no work to a write that cannot resolve them."""
    engine, _ = engine_factory
    await project.write_note(
        "Planning Hub",
        updated_at=EARLIER,
        links=[f"Future Idea {index:05d}" for index in range(DANGLING_LINKS)],
    )
    await project.write_note("Unrelated Note", updated_at=LATER)

    statements = 0

    def count_statement(*_: object) -> None:
        nonlocal statements
        statements += 1

    event.listen(engine.sync_engine, "before_cursor_execute", count_statement)
    try:
        result = await resolve_changed_note_relations(
            project.runtime, changed_since=WRITE_JOB_QUEUED
        )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", count_statement)

    # The written note carries no links and matches none of the 2,000, so none
    # of them reaches the whole-project lookup that loads every note.
    assert project.link_resolver.full_project_requests == []
    assert result.passes == 1
    assert result.unresolved_before == result.remaining == DANGLING_LINKS
    assert result.affected_entity_ids == frozenset()
    # A fixed number of statements, however many links dangle.
    assert statements <= 20


@pytest.mark.asyncio
async def test_note_write_resolves_links_that_name_the_written_note(project: Project) -> None:
    source = await project.write_note(
        "Reading List",
        updated_at=EARLIER,
        links=["Book Notes", "Unwritten Review"],
    )
    await project.write_note("Book Notes", updated_at=LATER)

    result = await resolve_changed_note_relations(project.runtime, changed_since=WRITE_JOB_QUEUED)

    assert await project.unresolved_links() == {"Unwritten Review"}
    assert result.affected_entity_ids == frozenset({source.id})
    assert project.entity_indexer.entity_ids == [source.id]
    # Only the link the new note matched went to the whole-project lookup.
    assert [request.link_text for request in project.link_resolver.full_project_requests] == [
        "Book Notes"
    ]


@pytest.mark.asyncio
async def test_note_write_resolves_the_written_note_own_links(project: Project) -> None:
    """A written note's links to older notes resolve, even though the targets did not change."""
    await project.write_note("Glossary", updated_at=EARLIER)
    written = await project.write_note("Meeting Notes", updated_at=LATER, links=["Glossary"])

    result = await resolve_changed_note_relations(project.runtime, changed_since=WRITE_JOB_QUEUED)

    assert await project.unresolved_links() == set()
    assert result.affected_entity_ids == frozenset({written.id})


@dataclass
class WriteDuringFirstPass:
    """Lands one more note write after the job's first pass, as a coalesced write would."""

    runtime: RepositoryRelationResolutionRuntime
    late_write: Project
    passes: int = 0

    async def count_unresolved_relations(self) -> int:
        return await self.runtime.count_unresolved_relations()

    async def resolve_relations(self) -> set[int]:
        raise AssertionError("note-write jobs never scan the whole project")

    async def changed_note_versions(self, since: datetime):
        return await self.runtime.changed_note_versions(since)

    async def resolve_relations_for_changed_notes(self, changed_entity_ids) -> set[int]:
        affected = await self.runtime.resolve_relations_for_changed_notes(changed_entity_ids)
        self.passes += 1
        if self.passes == 1:
            await self.late_write.write_note("Late Arrival", updated_at=LATER)
        return affected


@pytest.mark.asyncio
async def test_note_write_job_picks_up_a_write_that_lands_while_it_runs(
    project: Project,
) -> None:
    await project.write_note("Inbox", updated_at=EARLIER, links=["Late Arrival"])
    await project.write_note("First Write", updated_at=LATER)
    runtime = WriteDuringFirstPass(project.runtime, project)

    result = await resolve_changed_note_relations(runtime, changed_since=WRITE_JOB_QUEUED)

    assert await project.unresolved_links() == set()
    assert result.passes == 2


@pytest.mark.asyncio
async def test_note_write_job_stops_after_one_pass_when_nothing_else_was_written(
    project: Project,
) -> None:
    await project.write_note("Inbox", updated_at=EARLIER, links=["Still Missing"])
    await project.write_note("Only Write", updated_at=LATER)

    result = await resolve_changed_note_relations(project.runtime, changed_since=WRITE_JOB_QUEUED)

    assert result.passes == 1
    assert await project.unresolved_links() == {"Still Missing"}


def test_note_write_jobs_dedupe_apart_from_whole_project_jobs() -> None:
    """A queued write job must not swallow a reindex's whole-project request."""
    before = datetime.now(timezone.utc)
    write_job = ResolveRelationsJobRequest.after_note_writes(project_id=7, project_path="main")
    whole_project = ResolveRelationsJobRequest(project_id=7, project_path="main")

    assert write_job.changed_since is not None
    assert before - RESOLVE_RELATIONS_NOTE_WRITE_LOOKBACK <= write_job.changed_since
    assert write_job.changed_since <= datetime.now(timezone.utc) - (
        RESOLVE_RELATIONS_NOTE_WRITE_LOOKBACK
    )
    assert whole_project.dedupe_key() == "resolve-relations:7"
    assert write_job.dedupe_key() == "resolve-relations:7:note-writes"


def test_resolve_relations_payload_keeps_the_write_window_and_reads_old_rows() -> None:
    write_job = ResolveRelationsJobRequest.after_note_writes(project_id=7, project_path="main")
    payload = ResolveRelationsJobPayload.from_runtime_request(write_job)
    decoded = ResolveRelationsJobPayload.model_validate_json(payload.model_dump_json())

    assert decoded.to_runtime_request() == write_job
    # Rows queued before this change carry no window and keep checking the
    # whole project, as they did when queued.
    old_row = ResolveRelationsJobPayload.model_validate_json(
        '{"project_id": 7, "project_path": "main"}'
    )
    assert old_row.to_runtime_request().changed_since is None
