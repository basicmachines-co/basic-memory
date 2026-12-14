"""What the local freshen owes a mutation, measured against the file's own bytes.

A local note mutation freshens the note's file first, so a body edited directly on
disk is indexed before accepted content replaces it. That freshen is the only step
that repairs what direct filesystem access breaks: an accepted body the index no
longer matches, rows deleted or rewritten behind the index, and a file whose
metadata moved without its bytes. Skipping the pass when "nothing changed" is
therefore a promise that none of that was broken -- and the evidence a skip can
compare (stored checksums, versions, write status) is silent about all three. The
skip was withdrawn (GH #1774); this module is the regression evidence for that
decision and pins what the one remaining path does, in absolute values:

- accepted edits converge the file, the accepted row, the indexed checksum and the
  derived rows on one revision (unchanged, externally drifted, metadata-only);
- refused edits repair the same defects and still retire the note from the read
  cache, because a refusal is not a promise that the note was current;
- locked, missing, renamed and unsettled notes keep their early returns.

Every expected value is derived from the bytes the test wrote: observations parsed
back out of the file, ``compute_checksum`` over those bytes, stat-derived
timestamps. Nothing is asserted by comparing two code paths, because there is only
one. The SQL statement counts these tests print are baseline evidence, not a
budget; the per-tool budgets live in ``test_tool_query_budget.py``.
The filename is historical: it is the module the withdrawn fast path shipped in.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
import hashlib
import os
import time

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.config import BasicMemoryConfig
from basic_memory.deps.read_cache import get_read_cache
from basic_memory.file_utils import parse_frontmatter
from basic_memory.index.local_dependencies import LocalMarkdownFileIndexer
from basic_memory.index.local_notes import LocalAcceptedNotePreparerFactory
from basic_memory.index.note_content_materialization import drain_pending_materializations
from basic_memory.markdown import entity_parser
from basic_memory.models import (
    Entity,
    NoteContent,
    NoteSection,
    Observation,
    Project,
    Relation,
    RelationSearchRefresh,
)
from basic_memory.models.project import AcceptedProjectNoteChange
from basic_memory.read_cache import ReadCacheChange, ReadCacheInvalidationStatus
from basic_memory.services.file_service import FileService

type SessionMaker = async_sessionmaker[AsyncSession]

FRESHEN_SOURCE = "note-content-mutation-freshen"

NOTE_BODY = """# {title}

- [fact] alphaword holds
- [decision] secondword stays
- relates_to [[First Target]]
"""


# --- Fixtures ---


@pytest.fixture
def session_maker(engine_factory: tuple[AsyncEngine, SessionMaker]) -> SessionMaker:
    return engine_factory[1]


@pytest.fixture
def file_service(
    test_project: Project,
    session_maker: SessionMaker,
    app_config: BasicMemoryConfig,
) -> FileService:
    """The same file service the mutation dependencies write notes through."""
    _, service = LocalAcceptedNotePreparerFactory(
        session_maker=session_maker,
        app_config=app_config,
    )._create_file_service(test_project)
    return service


@pytest.fixture
def freshen_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Record every single-file index pass, with the source that asked for it."""
    calls: list[tuple[str, str]] = []
    original = LocalMarkdownFileIndexer.index_file

    async def spy(
        self: LocalMarkdownFileIndexer,
        file_path: str,
        *,
        source: str,
    ):
        calls.append((Path(file_path).as_posix(), source))
        return await original(self, file_path, source=source)

    monkeypatch.setattr(LocalMarkdownFileIndexer, "index_file", spy)
    return calls


def freshen_calls_for(calls: list[tuple[str, str]], file_path: str) -> list[tuple[str, str]]:
    return [call for call in calls if call == (file_path, FRESHEN_SOURCE)]


@dataclass
class RecordingReadCache:
    """Record every change a mutation asks the read cache to retire, in order."""

    changes: list[ReadCacheChange] = field(default_factory=list)

    async def invalidate(
        self, project_id: str, change: ReadCacheChange
    ) -> ReadCacheInvalidationStatus:
        self.changes.append(change)
        return ReadCacheInvalidationStatus.invalidated

    async def invalidate_project(self, project_id: str) -> ReadCacheInvalidationStatus:
        self.changes.append(ReadCacheChange.whole_project())
        return ReadCacheInvalidationStatus.invalidated


@pytest.fixture
def recording_read_cache(app: FastAPI) -> RecordingReadCache:
    """Install a cache that records what each mutation retires, through the app's seam."""
    cache = RecordingReadCache()
    app.dependency_overrides[get_read_cache] = lambda: cache
    return cache


def retired_union(changes: list[ReadCacheChange]) -> ReadCacheChange:
    """Fold the step-by-step retirements of one edit onto the reads it made stale."""
    union = ReadCacheChange()
    for change in changes:
        union = union | change
    return union


@contextmanager
def counted_statements(engine: AsyncEngine) -> Iterator[list[str]]:
    """Count the SQL the enclosed work sends, ignoring connection PRAGMAs."""
    statements: list[str] = []

    def before_cursor_execute(
        conn: object,
        cursor: object,
        statement: str,
        parameters: object,
        context: object,
        executemany: bool,
    ) -> None:
        if statement.lstrip().upper().startswith("PRAGMA"):
            return
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", before_cursor_execute)
    try:
        yield statements
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", before_cursor_execute)


# --- HTTP helpers ---


def project_url(project: Project) -> str:
    return f"/v2/projects/{project.external_id}/knowledge"


def entity_url(project: Project, external_id: str) -> str:
    return f"{project_url(project)}/entities/{external_id}"


async def create_note(
    client: AsyncClient,
    project: Project,
    *,
    title: str,
    directory: str = "notes",
    body: str = NOTE_BODY,
) -> dict[str, object]:
    response = await client.post(
        f"{project_url(project)}/write",
        json={
            "note": {
                "title": title,
                "directory": directory,
                "content": body.format(title=title),
            }
        },
    )
    assert response.status_code == 200, response.text
    entity = response.json()["entity"]
    assert isinstance(entity, dict)
    return entity


async def find_replace(
    client: AsyncClient,
    project: Project,
    external_id: str,
    find_text: str,
    content: str,
):
    return await client.patch(
        entity_url(project, external_id),
        json={"operation": "find_replace", "find_text": find_text, "content": content},
    )


async def recent_search(
    client: AsyncClient, project: Project, text_query: str
) -> list[dict[str, object]]:
    """Search for notes indexed in the last half hour, the way ``bm_search`` does."""
    after_date = (datetime.now(UTC) - timedelta(minutes=30)).isoformat()
    response = await client.request(
        "QUERY",
        f"/v2/projects/{project.external_id}/search/",
        json={"text": text_query, "after_date": after_date},
    )
    assert response.status_code == 200, response.text
    return response.json()["results"]


# --- State snapshots ---


@dataclass(frozen=True)
class NoteState:
    """Everything one note is observable through, as absolute values."""

    file_bytes: str
    accepted_markdown: str
    db_version: int
    db_checksum: str
    file_version: int | None
    file_checksum: str | None
    file_write_status: str
    entity_checksum: str | None
    entity_mtime: float | None
    entity_updated_at: datetime
    note_content_updated_at: datetime
    note_content_file_updated_at: datetime | None
    title: str
    permalink: str | None
    observations: list[tuple[str, str]]
    sections: list[tuple[str, int]]
    relations: list[tuple[str, str]]
    search_rows: list[tuple[str, str]]
    accepted_changes: int


async def note_state(
    session_maker: SessionMaker,
    project: Project,
    external_id: str,
    file_service: FileService,
) -> NoteState:
    """Read one note's stored, accepted, derived and file state as plain values."""
    await drain_pending_materializations()
    async with db.scoped_session(session_maker) as session:
        entity = await session.scalar(
            select(Entity).where(Entity.project_id == project.id, Entity.external_id == external_id)
        )
        assert entity is not None
        content = await session.scalar(
            select(NoteContent).where(NoteContent.entity_id == entity.id)
        )
        assert content is not None
        observations = await session.execute(
            select(Observation.category, Observation.content).where(
                Observation.entity_id == entity.id
            )
        )
        sections = await session.execute(
            select(NoteSection.heading, NoteSection.level).where(NoteSection.entity_id == entity.id)
        )
        relations = await session.execute(
            select(Relation.relation_type, Relation.to_name).where(Relation.from_id == entity.id)
        )
        search_rows = await session.execute(
            text("SELECT type, content_snippet FROM search_index WHERE entity_id = :entity_id"),
            {"entity_id": entity.id},
        )
        accepted_changes = await session.scalar(
            select(text("count(*)"))
            .select_from(AcceptedProjectNoteChange)
            .where(AcceptedProjectNoteChange.note_external_id == external_id)
        )

    stored = await file_service.read_stored_file(entity.file_path)
    return NoteState(
        file_bytes=stored.content.decode("utf-8"),
        accepted_markdown=content.markdown_content,
        db_version=int(content.db_version),
        db_checksum=content.db_checksum,
        file_version=None if content.file_version is None else int(content.file_version),
        file_checksum=content.file_checksum,
        file_write_status=content.file_write_status,
        entity_checksum=entity.checksum,
        entity_mtime=entity.mtime,
        entity_updated_at=entity.updated_at,
        note_content_updated_at=content.updated_at,
        note_content_file_updated_at=content.file_updated_at,
        title=entity.title,
        permalink=entity.permalink,
        observations=sorted(
            (str(category), str(content)) for category, content in observations.tuples().all()
        ),
        sections=sorted((str(heading), int(level)) for heading, level in sections.tuples().all()),
        relations=sorted(
            (str(relation_type), str(to_name))
            for relation_type, to_name in relations.tuples().all()
        ),
        search_rows=sorted(
            (str(row_type), str(snippet or "")) for row_type, snippet in search_rows.tuples().all()
        ),
        accepted_changes=int(accepted_changes or 0),
    )


def observations_declared_by(text_content: str) -> list[tuple[str, str]]:
    """The observation rows the file's own markdown asks the index to hold."""
    return sorted(
        (observation.category or "", observation.content)
        for observation in entity_parser.parse(text_content).observations
    )


def relations_declared_by(text_content: str) -> list[tuple[str, str]]:
    """The relation rows the file's own markdown asks the index to hold."""
    return sorted(
        (relation.type, relation.target)
        for relation in entity_parser.parse(text_content).relations
        if relation.target != ""
    )


def assert_converged(state: NoteState, *, version: int) -> None:
    """The file, the accepted row and the index name one revision: the file's."""
    assert state.accepted_markdown == state.file_bytes
    # The accepted markdown's checksum is the file's, and so are the materialized
    # file checksum and the entity's indexed checksum.
    expected = checksum_of(state.file_bytes)
    assert state.db_checksum == state.file_checksum == state.entity_checksum == expected
    assert state.db_version == state.file_version == version
    assert state.file_write_status == "synced"


def checksum_of(text_content: str) -> str:
    """The checksum the store keeps for these exact bytes."""
    return hashlib.sha256(text_content.encode("utf-8")).hexdigest()


def retire_note_change(changes: list[ReadCacheChange]) -> ReadCacheChange:
    union = retired_union(changes)
    # Content changed, so the note's content reads (not the whole project and not
    # the name lookups) are the ones the mutation must retire.
    assert (union.project, union.names, union.content) == (False, False, True), union
    return union


# --- Accepted edits ---


async def test_an_unchanged_edit_repairs_and_settles_the_note(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    file_service: FileService,
    engine_factory: tuple[AsyncEngine, SessionMaker],
    freshen_calls: list[tuple[str, str]],
    recording_read_cache: RecordingReadCache,
) -> None:
    """The accepted control: one pass converges bytes, rows, checksums and versions."""
    note = await create_note(client, test_project, title="Unchanged Note")
    await drain_pending_materializations()
    file_path = str(note["file_path"])
    before = await note_state(session_maker, test_project, str(note["external_id"]), file_service)
    assert before.observations == [
        ("decision", "secondword stays"),
        ("fact", "alphaword holds"),
    ]
    assert before.db_version == 1

    freshen_calls.clear()
    recording_read_cache.changes.clear()
    with counted_statements(engine_factory[0]) as statements:
        response = await find_replace(
            client, test_project, str(note["external_id"]), "alphaword", "betaword"
        )

    assert response.status_code == 202, response.text
    assert freshen_calls_for(freshen_calls, file_path) == [(file_path, FRESHEN_SOURCE)]
    # A mutation that changed content retires the edited note's content reads.
    assert str(note["external_id"]) in retire_note_change(recording_read_cache.changes).notes

    state = await note_state(session_maker, test_project, str(note["external_id"]), file_service)
    assert "betaword" in state.file_bytes
    assert "alphaword" not in state.file_bytes
    assert_converged(state, version=2)
    assert state.title == "Unchanged Note"
    assert state.observations == observations_declared_by(state.file_bytes)
    assert state.observations == [
        ("decision", "secondword stays"),
        ("fact", "betaword holds"),
    ]
    assert state.sections == [("Unchanged Note", 1)]
    assert state.relations == relations_declared_by(state.file_bytes)
    assert state.relations == [("relates_to", "First Target")]
    assert state.search_rows
    assert state.accepted_changes == before.accepted_changes + 1
    print(f"unchanged accepted edit statements: {len(statements)}")


async def test_a_refused_edit_repairs_and_still_retires_the_note(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    file_service: FileService,
    engine_factory: tuple[AsyncEngine, SessionMaker],
    freshen_calls: list[tuple[str, str]],
    recording_read_cache: RecordingReadCache,
) -> None:
    """The refused control: a 400 leaves the note as it was, and still retires its reads."""
    note = await create_note(client, test_project, title="Refused Note")
    await drain_pending_materializations()
    file_path = str(note["file_path"])
    before = await note_state(session_maker, test_project, str(note["external_id"]), file_service)

    freshen_calls.clear()
    recording_read_cache.changes.clear()
    with counted_statements(engine_factory[0]) as statements:
        refused = await find_replace(
            client, test_project, str(note["external_id"]), "absentword", "betaword"
        )

    assert refused.status_code == 400, refused.text
    assert freshen_calls_for(freshen_calls, file_path) == [(file_path, FRESHEN_SOURCE)]
    # The freshen may have rewritten the file's metadata; it retired the note's reads
    # because a refusal is not proof the note was current.
    assert str(note["external_id"]) in retire_note_change(recording_read_cache.changes).notes

    after = await note_state(session_maker, test_project, str(note["external_id"]), file_service)
    # Bytes, accepted markdown, versions, checksums and derived rows are untouched.
    assert after.file_bytes == before.file_bytes
    assert after.accepted_markdown == before.accepted_markdown
    for field_name in (
        "db_version",
        "db_checksum",
        "file_version",
        "file_checksum",
        "file_write_status",
        "entity_checksum",
        "title",
        "permalink",
        "observations",
        "sections",
        "relations",
        "search_rows",
        "accepted_changes",
    ):
        assert getattr(after, field_name) == getattr(before, field_name), field_name
    assert after.observations == [
        ("decision", "secondword stays"),
        ("fact", "alphaword holds"),
    ]
    # The pass rewrites the accepted row as part of the repair, so its timestamp moves
    # even though the refusal changed nothing about the content.
    assert after.note_content_updated_at >= before.note_content_updated_at
    print(f"refused edit statements: {len(statements)}")


async def test_a_stale_accepted_body_is_never_written_to_disk(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    file_service: FileService,
    engine_factory: tuple[AsyncEngine, SessionMaker],
    freshen_calls: list[tuple[str, str]],
) -> None:
    """Accepted markdown that drifted from the file is repaired before the edit lands."""
    note = await create_note(client, test_project, title="Stale Accepted")
    await drain_pending_materializations()
    file_path = str(note["file_path"])
    before = await note_state(session_maker, test_project, str(note["external_id"]), file_service)
    assert "# Stale Accepted" in before.accepted_markdown

    # Fault injection: only the accepted body drifts. Its checksums still describe the
    # file, so every checksum comparison says "unchanged" while the body is stale.
    async with db.scoped_session(session_maker) as session:
        await session.execute(
            text(
                "UPDATE note_content SET markdown_content = replace(markdown_content, "
                "'# Stale Accepted', '# Stale Title') WHERE entity_id = "
                "(SELECT id FROM entity WHERE external_id = :external_id)"
            ),
            {"external_id": str(note["external_id"])},
        )
        await session.commit()

    drifted = await note_state(session_maker, test_project, str(note["external_id"]), file_service)
    assert "# Stale Title" in drifted.accepted_markdown
    assert drifted.db_checksum == before.db_checksum == drifted.file_checksum
    assert drifted.accepted_markdown != drifted.file_bytes

    freshen_calls.clear()
    with counted_statements(engine_factory[0]) as statements:
        response = await find_replace(
            client, test_project, str(note["external_id"]), "alphaword", "betaword"
        )

    assert response.status_code == 202, response.text

    state = await note_state(session_maker, test_project, str(note["external_id"]), file_service)
    # The repaired file bytes are the ones the accept starts from: the stale body was
    # never materialized, and the edit applied to the file's own title and body.
    assert "# Stale Accepted" in state.file_bytes
    assert "Stale Title" not in state.file_bytes
    assert "betaword" in state.file_bytes
    assert_converged(state, version=2)
    assert state.observations == observations_declared_by(state.file_bytes)
    assert state.sections == [("Stale Accepted", 1)]
    # And the repair is the freshen's own pass, not a side effect of some later index.
    assert freshen_calls_for(freshen_calls, file_path) == [(file_path, FRESHEN_SOURCE)]
    print(f"drifted accepted body edit statements: {len(statements)}")


async def test_an_external_edit_with_the_same_size_and_mtime_is_freshened(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    file_service: FileService,
    engine_factory: tuple[AsyncEngine, SessionMaker],
    freshen_calls: list[tuple[str, str]],
) -> None:
    """Bytes edited on disk behind an unchanged size and mtime are still indexed first."""
    note = await create_note(client, test_project, title="Same Size Drift")
    await drain_pending_materializations()
    file_path = str(note["file_path"])
    disk_path = Path(test_project.path) / file_path
    original = disk_path.stat()
    stored = disk_path.read_text(encoding="utf-8")
    external = stored.replace("alphaword", "gammaword")
    # Same length, same byte count: only the bytes, not the size or the mtime, moved.
    assert len(external) == len(stored)
    disk_path.write_text(external, encoding="utf-8")
    os.utime(disk_path, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert disk_path.stat().st_size == original.st_size
    assert disk_path.stat().st_mtime_ns == original.st_mtime_ns

    freshen_calls.clear()
    with counted_statements(engine_factory[0]) as statements:
        response = await find_replace(
            client, test_project, str(note["external_id"]), "gammaword", "betaword"
        )

    assert response.status_code == 202, response.text
    assert freshen_calls_for(freshen_calls, file_path) == [(file_path, FRESHEN_SOURCE)]
    state = await note_state(session_maker, test_project, str(note["external_id"]), file_service)
    # The external edit was absorbed instead of being overwritten by the stale accept.
    assert "gammaword" not in state.file_bytes
    assert "betaword" in state.file_bytes
    # Two accepted revisions: the external edit the freshen absorbed, then the mutation.
    assert_converged(state, version=3)
    assert state.observations == observations_declared_by(state.file_bytes)
    print(f"externally drifted edit statements: {len(statements)}")


async def test_a_frontmatter_only_external_edit_is_freshened(
    client: AsyncClient,
    test_project: Project,
    file_service: FileService,
    freshen_calls: list[tuple[str, str]],
) -> None:
    """Metadata edited on disk is absorbed before the accepted body replaces it."""
    note = await create_note(client, test_project, title="Metadata Drift")
    await drain_pending_materializations()
    file_path = str(note["file_path"])
    stored = (await file_service.read_stored_file(file_path)).content.decode("utf-8")
    drifted = stored.replace("type: note\n", "type: note\nstatus: blocked\npriority: high\n", 1)
    assert drifted != stored, stored
    await file_service.write_file(file_path, drifted)

    freshen_calls.clear()
    response = await client.put(
        entity_url(test_project, str(note["external_id"])),
        json={
            "title": "Metadata Drift",
            "directory": "notes",
            "content": "Updated through accepted note API",
        },
    )

    assert response.status_code == 202, response.text
    assert freshen_calls_for(freshen_calls, file_path) == [(file_path, FRESHEN_SOURCE)]
    frontmatter = parse_frontmatter(str(response.json()["content"]))
    assert frontmatter["status"] == "blocked"
    assert frontmatter["priority"] == "high"


# --- Refused edits repair the defects direct filesystem access leaves ---


async def test_deleted_observation_rows_are_restored_by_a_refused_edit(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    file_service: FileService,
    freshen_calls: list[tuple[str, str]],
) -> None:
    """Observations deleted behind the index come back on a refusal, not just an accept.

    A later successful edit is not guaranteed, so the repair cannot be deferred to it.
    """
    note = await create_note(client, test_project, title="Deleted Observations")
    clean = await create_note(client, test_project, title="Clean Control")
    await drain_pending_materializations()
    file_path = str(note["file_path"])
    clean_path = str(clean["file_path"])

    # Fault injection: the rows only. Bytes, accepted markdown and checksums are intact,
    # which is exactly what a checksum-and-version guard would certify as current.
    async with db.scoped_session(session_maker) as session:
        before_rows = await session.scalar(
            text(
                "SELECT count(*) FROM observation WHERE entity_id = "
                "(SELECT id FROM entity WHERE external_id = :external_id)"
            ),
            {"external_id": str(note["external_id"])},
        )
        assert before_rows == 2
        await session.execute(
            text(
                "DELETE FROM observation WHERE entity_id = "
                "(SELECT id FROM entity WHERE external_id = :external_id)"
            ),
            {"external_id": str(note["external_id"])},
        )
        await session.commit()

    async with db.scoped_session(session_maker) as session:
        remaining = await session.scalar(
            text(
                "SELECT count(*) FROM observation WHERE entity_id = "
                "(SELECT id FROM entity WHERE external_id = :external_id)"
            ),
            {"external_id": str(note["external_id"])},
        )
    assert remaining == 0

    freshen_calls.clear()
    # The plan's baseline control ships a refusal for text the note does not contain.
    refused = await find_replace(
        client, test_project, str(note["external_id"]), "absentword", "betaword"
    )
    assert refused.status_code == 400, refused.text

    state = await note_state(session_maker, test_project, str(note["external_id"]), file_service)
    stored = (await file_service.read_stored_file(file_path)).content.decode("utf-8")
    assert state.file_bytes == stored
    assert state.accepted_markdown == stored
    assert state.db_version == state.file_version == 1
    assert state.observations == observations_declared_by(stored)
    assert state.observations == [
        ("decision", "secondword stays"),
        ("fact", "alphaword holds"),
    ]
    # The repair is the freshen's own pass: no second mutation was used to restore them.
    assert freshen_calls_for(freshen_calls, file_path) == [(file_path, FRESHEN_SOURCE)]

    # The clean twin refuses the same way and keeps the rows it already had.
    freshen_calls.clear()
    clean_refused = await find_replace(
        client, test_project, str(clean["external_id"]), "absentword", "betaword"
    )
    assert clean_refused.status_code == 400, clean_refused.text
    assert freshen_calls_for(freshen_calls, clean_path) == [(clean_path, FRESHEN_SOURCE)]
    clean_state = await note_state(
        session_maker, test_project, str(clean["external_id"]), file_service
    )
    assert clean_state.observations == [
        ("decision", "secondword stays"),
        ("fact", "alphaword holds"),
    ]
    assert clean_state.file_bytes == clean_state.accepted_markdown


async def test_wrong_observation_texts_are_restored_by_a_refused_edit(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    file_service: FileService,
    freshen_calls: list[tuple[str, str]],
) -> None:
    """Both observation rows rewritten in place are restored, not merely re-counted.

    A count check is insufficient here: the fault keeps the row count at two, so only
    comparing the stored text against the file's own markdown catches it.
    """
    note = await create_note(client, test_project, title="Wrong Observations")
    await drain_pending_materializations()
    file_path = str(note["file_path"])

    async with db.scoped_session(session_maker) as session:
        await session.execute(
            text(
                "UPDATE observation SET content = 'bad-content' WHERE entity_id = "
                "(SELECT id FROM entity WHERE external_id = :external_id)"
            ),
            {"external_id": str(note["external_id"])},
        )
        await session.commit()

    async with db.scoped_session(session_maker) as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT category, content FROM observation WHERE entity_id = "
                        "(SELECT id FROM entity WHERE external_id = :external_id)"
                    ),
                    {"external_id": str(note["external_id"])},
                )
            )
            .tuples()
            .all()
        )
    assert len(rows) == 2
    assert {str(content) for _category, content in rows} == {"bad-content"}

    freshen_calls.clear()
    refused = await find_replace(
        client, test_project, str(note["external_id"]), "absentword", "betaword"
    )
    assert refused.status_code == 400, refused.text

    state = await note_state(session_maker, test_project, str(note["external_id"]), file_service)
    stored = (await file_service.read_stored_file(file_path)).content.decode("utf-8")
    assert len(state.observations) == 2
    assert state.observations == observations_declared_by(stored)
    assert state.observations == [
        ("decision", "secondword stays"),
        ("fact", "alphaword holds"),
    ]
    assert state.file_bytes == stored
    assert state.db_version == state.file_version == 1
    assert freshen_calls_for(freshen_calls, file_path) == [(file_path, FRESHEN_SOURCE)]


async def test_an_mtime_only_change_is_refreshed_by_a_refused_edit(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    file_service: FileService,
    freshen_calls: list[tuple[str, str]],
) -> None:
    """A file whose mtime moved with identical bytes is republished on a refusal.

    Nothing in the accepted row or the checksums moved, so only the pass that reads the
    stat can carry the new time into the entity and the search row.
    """
    note = await create_note(client, test_project, title="Mtime Only")
    await drain_pending_materializations()
    file_path = str(note["file_path"])
    disk_path = Path(test_project.path) / file_path
    bytes_before = disk_path.read_bytes()

    target = time.time() - 3600
    os.utime(disk_path, (target, target))
    assert disk_path.stat().st_mtime == pytest.approx(target, abs=1)
    assert disk_path.read_bytes() == bytes_before

    freshen_calls.clear()
    refused = await find_replace(
        client, test_project, str(note["external_id"]), "absentword", "betaword"
    )
    assert refused.status_code == 400, refused.text

    state = await note_state(session_maker, test_project, str(note["external_id"]), file_service)
    assert state.file_bytes.encode("utf-8") == bytes_before
    assert state.entity_mtime == pytest.approx(target, abs=1)
    assert state.entity_updated_at.timestamp() == pytest.approx(target, abs=1)
    assert state.note_content_file_updated_at is not None
    assert state.note_content_file_updated_at.timestamp() == pytest.approx(target, abs=1)
    # The user-visible effect: the note is published as it is now on disk, an hour old.
    assert await recent_search(client, test_project, "alphaword") == []
    assert freshen_calls_for(freshen_calls, file_path) == [(file_path, FRESHEN_SOURCE)]


async def test_an_mtime_only_change_is_republished_by_an_accepted_edit(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    file_service: FileService,
    freshen_calls: list[tuple[str, str]],
) -> None:
    """The accepted control for the metadata case: the note stays visible after the edit."""
    note = await create_note(client, test_project, title="Mtime Accepted")
    await drain_pending_materializations()
    file_path = str(note["file_path"])
    disk_path = Path(test_project.path) / file_path

    target = time.time() - 3600
    os.utime(disk_path, (target, target))

    freshen_calls.clear()
    response = await find_replace(
        client, test_project, str(note["external_id"]), "alphaword", "betaword"
    )
    assert response.status_code == 202, response.text
    assert freshen_calls_for(freshen_calls, file_path) == [(file_path, FRESHEN_SOURCE)]

    state = await note_state(session_maker, test_project, str(note["external_id"]), file_service)
    assert "betaword" in state.file_bytes
    assert_converged(state, version=2)
    results = await recent_search(client, test_project, "betaword")
    assert {result["file_path"] for result in results} == {file_path}


# --- Accepted and refused baselines for the other disruptions ---


@pytest.mark.parametrize("status", ["pending", "failed", "external_change_detected"])
async def test_an_unsettled_file_write_is_freshened(
    status: str,
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    file_service: FileService,
    freshen_calls: list[tuple[str, str]],
) -> None:
    """A file whose write has not settled is never assumed current."""
    note = await create_note(client, test_project, title=f"Unsettled {status}")
    await drain_pending_materializations()
    file_path = str(note["file_path"])
    async with db.scoped_session(session_maker) as session:
        await session.execute(
            text(
                "UPDATE note_content SET file_write_status = :status WHERE entity_id = "
                "(SELECT id FROM entity WHERE external_id = :external_id)"
            ),
            {"status": status, "external_id": str(note["external_id"])},
        )
        await session.commit()

    freshen_calls.clear()
    response = await find_replace(
        client, test_project, str(note["external_id"]), "alphaword", "betaword"
    )

    assert response.status_code == 202, response.text
    assert freshen_calls_for(freshen_calls, file_path) == [(file_path, FRESHEN_SOURCE)]
    state = await note_state(session_maker, test_project, str(note["external_id"]), file_service)
    assert "betaword" in state.file_bytes
    assert_converged(state, version=2)


async def test_accepted_db_ahead_of_the_file_is_freshened(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    file_service: FileService,
    freshen_calls: list[tuple[str, str]],
) -> None:
    """Accepted content newer than the file never skips, and the edit is not rolled back."""
    note = await create_note(client, test_project, title="Ahead Note")
    await drain_pending_materializations()
    file_path = str(note["file_path"])
    async with db.scoped_session(session_maker) as session:
        await session.execute(
            text(
                "UPDATE note_content SET db_version = 3, db_checksum = 'stale-checksum' "
                "WHERE entity_id = (SELECT id FROM entity WHERE external_id = :external_id)"
            ),
            {"external_id": str(note["external_id"])},
        )
        await session.commit()

    freshen_calls.clear()
    response = await find_replace(
        client, test_project, str(note["external_id"]), "alphaword", "betaword"
    )

    assert response.status_code == 202, response.text
    assert freshen_calls_for(freshen_calls, file_path) == [(file_path, FRESHEN_SOURCE)]
    state = await note_state(session_maker, test_project, str(note["external_id"]), file_service)
    assert "betaword" in state.file_bytes
    assert state.db_version >= 3
    assert state.file_version == state.db_version
    assert state.file_write_status == "synced"
    assert state.db_checksum == state.file_checksum == state.entity_checksum
    assert state.entity_checksum == checksum_of(state.file_bytes)
    assert state.observations == observations_declared_by(state.file_bytes)


async def test_stale_projections_are_restored_by_the_freshen(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    file_service: FileService,
    freshen_calls: list[tuple[str, str]],
) -> None:
    """Deleted observations and search rows are rebuilt, not left to a later edit."""
    note = await create_note(client, test_project, title="Stale Projection")
    await drain_pending_materializations()
    file_path = str(note["file_path"])
    async with db.scoped_session(session_maker) as session:
        await session.execute(
            text(
                "DELETE FROM observation WHERE entity_id = "
                "(SELECT id FROM entity WHERE external_id = :external_id)"
            ),
            {"external_id": str(note["external_id"])},
        )
        await session.execute(
            text(
                "DELETE FROM search_index WHERE entity_id = "
                "(SELECT id FROM entity WHERE external_id = :external_id)"
            ),
            {"external_id": str(note["external_id"])},
        )
        await session.commit()

    freshen_calls.clear()
    response = await find_replace(
        client, test_project, str(note["external_id"]), "alphaword", "betaword"
    )

    assert response.status_code == 202, response.text
    assert freshen_calls_for(freshen_calls, file_path) == [(file_path, FRESHEN_SOURCE)]
    state = await note_state(session_maker, test_project, str(note["external_id"]), file_service)
    assert state.observations == observations_declared_by(state.file_bytes)
    assert state.observations == [
        ("decision", "secondword stays"),
        ("fact", "betaword holds"),
    ]
    assert state.search_rows
    assert_converged(state, version=2)


async def test_a_pending_publication_generation_is_freshened(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    file_service: FileService,
    freshen_calls: list[tuple[str, str]],
) -> None:
    """A committed publication awaiting its search refresh is not assumed current."""
    note = await create_note(client, test_project, title="Pending Publication")
    await drain_pending_materializations()
    file_path = str(note["file_path"])
    async with db.scoped_session(session_maker) as session:
        entity = await session.scalar(
            select(Entity).where(
                Entity.project_id == test_project.id,
                Entity.external_id == str(note["external_id"]),
            )
        )
        assert entity is not None
        generation = await session.scalar(
            text("SELECT db_version FROM note_content WHERE entity_id = :entity_id"),
            {"entity_id": entity.id},
        )
        session.add(
            RelationSearchRefresh(
                project_id=test_project.id,
                entity_id=entity.id,
                publication_generation=int(generation or 0),
            )
        )
        await session.commit()

    freshen_calls.clear()
    response = await find_replace(
        client, test_project, str(note["external_id"]), "alphaword", "betaword"
    )

    assert response.status_code == 202, response.text
    assert freshen_calls_for(freshen_calls, file_path) == [(file_path, FRESHEN_SOURCE)]
    state = await note_state(session_maker, test_project, str(note["external_id"]), file_service)
    assert "betaword" in state.file_bytes
    assert state.observations == observations_declared_by(state.file_bytes)

    # Leave nothing of this test's own work item behind for a later pass to refresh.
    async with db.scoped_session(session_maker) as session:
        await session.execute(
            text("DELETE FROM relation_search_refresh WHERE project_id = :project_id"),
            {"project_id": test_project.id},
        )
        await session.commit()


async def test_a_missing_note_content_row_is_restored_by_the_freshen(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    file_service: FileService,
    freshen_calls: list[tuple[str, str]],
) -> None:
    """Missing accepted content is the backfill case: the freshen recreates it, then accepts."""
    note = await create_note(client, test_project, title="Missing Content")
    await drain_pending_materializations()
    file_path = str(note["file_path"])
    async with db.scoped_session(session_maker) as session:
        await session.execute(
            text(
                "DELETE FROM note_content WHERE entity_id = "
                "(SELECT id FROM entity WHERE external_id = :external_id)"
            ),
            {"external_id": str(note["external_id"])},
        )
        await session.commit()

    freshen_calls.clear()
    response = await find_replace(
        client, test_project, str(note["external_id"]), "alphaword", "betaword"
    )

    assert response.status_code == 202, response.text
    assert freshen_calls_for(freshen_calls, file_path) == [(file_path, FRESHEN_SOURCE)]
    state = await note_state(session_maker, test_project, str(note["external_id"]), file_service)
    assert "betaword" in state.file_bytes
    assert_converged(state, version=2)


@pytest.mark.parametrize("disruption", ["missing", "renamed"])
async def test_a_missing_or_renamed_file_is_rematerialized(
    disruption: str,
    client: AsyncClient,
    test_project: Project,
    file_service: FileService,
    freshen_calls: list[tuple[str, str]],
) -> None:
    """A file gone from its entity path keeps the early return; the accept rematerializes it."""
    note = await create_note(client, test_project, title=f"Absent {disruption}")
    await drain_pending_materializations()
    file_path = str(note["file_path"])
    stored = Path(test_project.path) / file_path
    if disruption == "missing":
        stored.unlink()
    else:
        stored.rename(stored.with_name("renamed-away.md"))

    freshen_calls.clear()
    response = await find_replace(
        client, test_project, str(note["external_id"]), "alphaword", "betaword"
    )

    assert response.status_code == 202, response.text
    assert freshen_calls_for(freshen_calls, file_path) == []
    await drain_pending_materializations()

    rematerialized = (await file_service.read_stored_file(file_path)).content.decode()
    assert "betaword" in rematerialized
    assert stored.exists()


async def test_a_locked_note_still_refuses_untouched(
    client: AsyncClient,
    test_project: Project,
    file_service: FileService,
    freshen_calls: list[tuple[str, str]],
) -> None:
    """A locked note refuses the edit and its bytes are never rewritten."""
    response = await client.post(
        f"{project_url(test_project)}/entities",
        json={
            "title": "Runbook",
            "directory": "protected",
            "content": "---\nlocked: true\n---\n\nKeep this exact content.\n",
        },
    )
    assert response.status_code == 202, response.text
    note = response.json()
    file_path = str(note["file_path"])
    before = (await file_service.read_stored_file(file_path)).content

    freshen_calls.clear()
    refused = await find_replace(
        client,
        test_project,
        str(note["external_id"]),
        "Keep this exact content.",
        "Changed content",
    )

    assert refused.status_code == 423, refused.text
    assert "locked: true" in refused.text
    assert (await file_service.read_stored_file(file_path)).content == before
    # The lock is enforced after the freshen, so the repair runs; the bytes it repaired
    # are the same bytes, and the refused edit never changed them.
    assert freshen_calls_for(freshen_calls, file_path) == [(file_path, FRESHEN_SOURCE)]


async def test_move_and_delete_still_apply(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    file_service: FileService,
    freshen_calls: list[tuple[str, str]],
) -> None:
    """A move freshens at the old path and the delete leaves no entity or file behind."""
    note = await create_note(client, test_project, title="Moving Note")
    await drain_pending_materializations()
    source = str(note["file_path"])

    freshen_calls.clear()
    moved = await client.put(
        f"{entity_url(test_project, str(note['external_id']))}/move",
        json={"destination_path": "moved/moving-note.md"},
    )
    assert moved.status_code == 202, moved.text
    assert freshen_calls_for(freshen_calls, source) == [(source, FRESHEN_SOURCE)]
    await drain_pending_materializations()
    assert not (Path(test_project.path) / source).exists()
    assert (Path(test_project.path) / "moved/moving-note.md").exists()

    state = await note_state(session_maker, test_project, str(note["external_id"]), file_service)
    assert state.file_bytes == state.accepted_markdown
    assert "alphaword" in state.file_bytes
    assert state.permalink is not None
    assert state.permalink.endswith("moved/moving-note")

    deleted = await client.delete(entity_url(test_project, str(note["external_id"])))
    assert deleted.status_code in (200, 202, 204), deleted.text
    await drain_pending_materializations()

    async with db.scoped_session(session_maker) as session:
        remaining = await session.scalar(
            select(Entity).where(Entity.external_id == str(note["external_id"]))
        )
    assert remaining is None
    assert not (Path(test_project.path) / "moved/moving-note.md").exists()
