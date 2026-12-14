"""An unchanged note is not reindexed before a local mutation, provably.

The skip is only safe if the mutation's observable result is the same with the guard
on and off. The control here is the same edit with
``basic_memory.index.local_notes.unchanged_note_needs_no_reindex`` forced to False:
the freshener calls that module-level name, so patching it runs the pre-change path
on the same fixture, database and files. Every other test pins one counterexample
that a wider predicate would break -- an external body edit, a missing accepted row,
an unsettled file write and a refused edit.

Observable equivalence is compared against that control on twin notes: stored bytes,
accepted markdown, versions, checksums, observations, sections, relations, search rows,
accepted-change rows, and the change each mutation hands its read cache. The cache is
the app's real seam: ``RecordingReadCache`` is installed as ``get_read_cache``.

Statement counts compare the two runs inside one test. They are not an absolute
budget: the module-wide per-tool budgets live in ``test_tool_query_budget.py``.
Measured on SQLite at this HEAD, and the numbers printed by the runs below:

==================  =======  =======
scenario            fast     control
==================  =======  =======
unchanged edit      172      247
drifted edit        281      281
refused edit        9        84
==================  =======  =======
"""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.config import BasicMemoryConfig
from basic_memory.file_utils import parse_frontmatter
from basic_memory.index import local_notes
from basic_memory.index.local_dependencies import LocalMarkdownFileIndexer
from basic_memory.index.local_notes import LocalAcceptedNotePreparerFactory
from basic_memory.index.note_content_materialization import drain_pending_materializations
from basic_memory.models import (
    Entity,
    NoteSection,
    Observation,
    Project,
    Relation,
    RelationSearchRefresh,
)
from basic_memory.models.project import AcceptedProjectNoteChange
from basic_memory.deps.read_cache import get_read_cache
from basic_memory.index.local_notes import LocalCurrentNoteContentFreshener
from basic_memory.read_cache import ReadCacheChange, ReadCacheInvalidationStatus
from basic_memory.services.file_service import FileService

type SessionMaker = async_sessionmaker[AsyncSession]

FRESHEN_SOURCE = "note-content-mutation-freshen"

TWIN_BODY = """# {title}

- [fact] alphaword holds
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
def freshen_retirements(
    monkeypatch: pytest.MonkeyPatch,
) -> list[ReadCacheChange]:
    """Record what each freshen hands back: the skip returns nothing, a pass retires."""
    changes: list[ReadCacheChange] = []
    original = LocalCurrentNoteContentFreshener.freshen_note_content

    async def record(
        self: LocalCurrentNoteContentFreshener,
        *,
        project_external_id: str,
        entity_external_id: str,
    ) -> ReadCacheChange:
        change = await original(
            self,
            project_external_id=project_external_id,
            entity_external_id=entity_external_id,
        )
        changes.append(change)
        return change

    monkeypatch.setattr(LocalCurrentNoteContentFreshener, "freshen_note_content", record)
    return changes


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


def retired_signature(
    change: ReadCacheChange, note_external_id: str
) -> tuple[bool, bool, bool, frozenset[str]]:
    """One retired change, with the edited note's id folded onto a placeholder."""
    note_id = str(note_external_id)
    return (
        change.project,
        change.names,
        change.content,
        frozenset("<note>" if retired == note_id else retired for retired in change.notes),
    )


# --- The two paths ---


def force_reindex_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the pre-change path: every freshen takes the full index pass."""
    monkeypatch.setattr(local_notes, "unchanged_note_needs_no_reindex", lambda *a, **k: False)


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
    body: str = TWIN_BODY,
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


# --- State snapshots ---


@dataclass(frozen=True)
class NoteState:
    """Everything one edit is observable through, normalized across twin notes."""

    file_bytes: str
    accepted_markdown: str
    db_version: int
    db_checksum: str
    stored_checksum: str
    entity_updated_at: datetime
    note_content_updated_at: datetime
    file_version: int | None
    file_checksum: str | None
    file_write_status: str
    entity_checksum: str | None
    title: str
    permalink: str | None
    observations: list[tuple[str, str]]
    sections: list[tuple[str, int]]
    relations: list[tuple[str, str, int]]
    search_rows: list[tuple[str, str]]
    accepted_changes: int


async def note_state(
    session_maker: SessionMaker,
    project: Project,
    external_id: str,
    file_service: FileService,
    *,
    normalize: dict[str, str],
) -> NoteState:
    """Read one note's stored, accepted, derived and file state as plain values."""
    await drain_pending_materializations()
    async with db.scoped_session(session_maker) as session:
        entity = await session.scalar(
            select(Entity).where(Entity.project_id == project.id, Entity.external_id == external_id)
        )
        assert entity is not None
        content_row = await session.execute(
            text(
                "SELECT db_version, db_checksum, file_version, file_checksum, "
                "file_write_status, markdown_content, updated_at FROM note_content "
                "WHERE entity_id = :entity_id"
            ),
            {"entity_id": entity.id},
        )
        row = content_row.one()
        observations = await session.execute(
            select(Observation.category, Observation.content).where(
                Observation.entity_id == entity.id
            )
        )
        sections = await session.execute(
            select(NoteSection.heading, NoteSection.level).where(NoteSection.entity_id == entity.id)
        )
        relations = await session.execute(
            select(Relation.relation_type, Relation.to_name, Relation.generation).where(
                Relation.from_id == entity.id
            )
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

    def normalize_text(value: str) -> str:
        # Longest first, so a full permalink is folded before its title substring.
        for original in sorted(normalize, key=len, reverse=True):
            value = value.replace(original, normalize[original])
        return value

    stored = await file_service.read_stored_file(entity.file_path)
    return NoteState(
        file_bytes=normalize_text(stored.content.decode("utf-8")),
        accepted_markdown=normalize_text(str(row[5])),
        db_version=int(row[0]),
        db_checksum=str(row[1]),
        stored_checksum=stored.checksum,
        entity_updated_at=entity.updated_at,
        note_content_updated_at=row[6],
        file_version=None if row[2] is None else int(row[2]),
        file_checksum=None if row[3] is None else str(row[3]),
        file_write_status=str(row[4]),
        entity_checksum=entity.checksum,
        title=normalize_text(entity.title),
        permalink=None if entity.permalink is None else normalize_text(entity.permalink),
        observations=sorted(
            (normalize_text(category), normalize_text(content))
            for category, content in observations.tuples().all()
        ),
        sections=sorted(
            (normalize_text(heading), int(level)) for heading, level in sections.tuples().all()
        ),
        relations=sorted(
            (normalize_text(relation_type), normalize_text(to_name), int(generation))
            for relation_type, to_name, generation in relations.tuples().all()
        ),
        search_rows=sorted(
            (str(row_type), normalize_text(str(snippet or "")))
            for row_type, snippet in search_rows.tuples().all()
        ),
        accepted_changes=int(accepted_changes or 0),
    )


def without_permalink(text: str) -> str:
    """Drop the frontmatter permalink, which carries the destination path."""
    return "\n".join(line for line in text.splitlines() if not line.startswith("permalink:"))


def twin_normalization(first: dict[str, object], second: dict[str, object]) -> dict[str, str]:
    """Fold two twin notes' identities onto one placeholder."""
    mapping: dict[str, str] = {}
    for entity, placeholder in ((first, "TwinNote"), (second, "TwinNote")):
        title = str(entity["title"])
        mapping[title] = "TWIN"
        mapping[title.lower().replace(" ", "-")] = "twin"
        permalink = entity.get("permalink")
        if isinstance(permalink, str):
            mapping[permalink] = "twin"
    return mapping


# --- The fast path equals the control ---


async def test_an_unchanged_edit_matches_the_control(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    file_service: FileService,
    engine_factory: tuple[AsyncEngine, SessionMaker],
    freshen_calls: list[tuple[str, str]],
    recording_read_cache: RecordingReadCache,
    freshen_retirements: list[ReadCacheChange],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same edit on twin notes converges to the same state, with the pass skipped."""
    fast = await create_note(client, test_project, title="Fast Twin")
    control = await create_note(client, test_project, title="Control Twin")
    await drain_pending_materializations()
    fast_path = str(fast["file_path"])
    control_path = str(control["file_path"])
    assert fast_path != control_path

    freshen_calls.clear()
    recording_read_cache.changes.clear()
    freshen_retirements.clear()
    with counted_statements(engine_factory[0]) as fast_statements:
        response = await find_replace(
            client, test_project, str(fast["external_id"]), "alphaword", "betaword"
        )
    assert response.status_code == 202, response.text
    assert freshen_calls_for(freshen_calls, fast_path) == []
    fast_change = retired_union(recording_read_cache.changes)
    fast_freshen = retired_union(freshen_retirements)
    await drain_pending_materializations()

    # Trigger: the guard is the freshener's decision point.
    # Why: it is the only seam that runs the pre-change path on the same fixture.
    # Outcome: this twin pays the full index pass before its accept.
    force_reindex_path(monkeypatch)
    freshen_calls.clear()
    recording_read_cache.changes.clear()
    freshen_retirements.clear()
    with counted_statements(engine_factory[0]) as control_statements:
        control_response = await find_replace(
            client, test_project, str(control["external_id"]), "alphaword", "betaword"
        )
    assert control_response.status_code == 202, control_response.text
    assert freshen_calls_for(freshen_calls, control_path) == [(control_path, FRESHEN_SOURCE)]
    control_change = retired_union(recording_read_cache.changes)
    control_freshen = retired_union(freshen_retirements)
    await drain_pending_materializations()

    normalize = twin_normalization(fast, control)
    fast_state = await note_state(
        session_maker, test_project, str(fast["external_id"]), file_service, normalize=normalize
    )
    control_state = await note_state(
        session_maker, test_project, str(control["external_id"]), file_service, normalize=normalize
    )

    assert fast_state.file_bytes == control_state.file_bytes
    assert "betaword" in fast_state.file_bytes
    assert "alphaword" not in fast_state.file_bytes
    assert fast_state.accepted_markdown == control_state.accepted_markdown
    assert fast_state.db_version == control_state.db_version == 2
    assert fast_state.file_version == control_state.file_version == 2
    assert fast_state.file_write_status == control_state.file_write_status == "synced"
    # The twins' bytes differ by title, so each side is proven self-consistent
    # instead: accepted, materialized, indexed and stored all name one revision.
    for state in (fast_state, control_state):
        assert state.db_checksum == state.file_checksum
        assert state.file_checksum == state.entity_checksum == state.stored_checksum
    assert fast_state.title == control_state.title
    assert fast_state.permalink == control_state.permalink
    assert fast_state.observations == control_state.observations
    assert fast_state.sections == control_state.sections
    assert fast_state.relations == control_state.relations
    assert fast_state.search_rows == control_state.search_rows
    assert fast_state.accepted_changes == control_state.accepted_changes

    # The skipped freshen hands back nothing, while the control's pass retires the note.
    assert fast_freshen.is_empty, fast_freshen
    assert str(control["external_id"]) in control_freshen.notes, control_freshen
    # End to end, the edited note's reads are retired on both paths, and no other note
    # is retired differently: the freshen's own contribution is the only difference.
    assert str(fast["external_id"]) in fast_change.notes, fast_change
    assert retired_signature(fast_change, str(fast["external_id"])) == retired_signature(
        control_change, str(control["external_id"])
    )
    assert retired_signature(fast_change, str(fast["external_id"])) == retired_signature(
        control_change, str(control["external_id"])
    )

    # Same-run comparison only: the fast edit skips the freshen's own pass.
    assert len(fast_statements) < len(control_statements)
    print(
        f"unchanged edit statements: fast={len(fast_statements)} control={len(control_statements)}"
    )


async def test_an_external_body_edit_is_still_freshened(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    file_service: FileService,
    engine_factory: tuple[AsyncEngine, SessionMaker],
    freshen_calls: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A body edited on disk since the last accept is indexed on both paths, at no extra cost."""
    fast = await create_note(client, test_project, title="Drift Fast")
    control = await create_note(client, test_project, title="Drift Control")
    await drain_pending_materializations()
    fast_path = str(fast["file_path"])
    control_path = str(control["file_path"])
    for external_id, file_path in (
        (str(fast["external_id"]), fast_path),
        (str(control["external_id"]), control_path),
    ):
        stored = (await file_service.read_stored_file(file_path)).content.decode("utf-8")
        await file_service.write_file(file_path, stored + "\n- [fact] externalword\n")
        assert external_id

    freshen_calls.clear()
    with counted_statements(engine_factory[0]) as fast_statements:
        response = await find_replace(
            client, test_project, str(fast["external_id"]), "alphaword", "betaword"
        )
    assert response.status_code == 202, response.text
    assert freshen_calls_for(freshen_calls, fast_path) == [(fast_path, FRESHEN_SOURCE)]

    force_reindex_path(monkeypatch)
    freshen_calls.clear()
    with counted_statements(engine_factory[0]) as control_statements:
        control_response = await find_replace(
            client, test_project, str(control["external_id"]), "alphaword", "betaword"
        )
    assert control_response.status_code == 202, control_response.text
    assert freshen_calls_for(freshen_calls, control_path) == [(control_path, FRESHEN_SOURCE)]
    await drain_pending_materializations()

    normalize = twin_normalization(fast, control)
    for external_id, file_path in (
        (str(fast["external_id"]), fast_path),
        (str(control["external_id"]), control_path),
    ):
        accepted = (await client.get(entity_url(test_project, external_id))).json()
        assert "externalword" in accepted["content"]
        assert "betaword" in accepted["content"]
        stored = (await file_service.read_stored_file(file_path)).content.decode()
        assert "externalword" in stored
        assert "betaword" in stored
    fast_state = await note_state(
        session_maker, test_project, str(fast["external_id"]), file_service, normalize=normalize
    )
    control_state = await note_state(
        session_maker, test_project, str(control["external_id"]), file_service, normalize=normalize
    )
    assert fast_state.observations == control_state.observations
    assert fast_state.search_rows == control_state.search_rows

    # Both paths paid the freshen, so the fallback must not cost more than the control.
    assert len(fast_statements) <= len(control_statements)
    print(f"drifted edit statements: fast={len(fast_statements)} control={len(control_statements)}")


async def test_a_missing_note_content_row_falls_back_and_the_edit_succeeds(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    file_service: FileService,
    freshen_calls: list[tuple[str, str]],
) -> None:
    """The freshen is the backfill for accepted content, so its row absence reindexes."""
    note = await create_note(client, test_project, title="Orphaned Content")
    await drain_pending_materializations()
    file_path = str(note["file_path"])
    async with db.scoped_session(session_maker) as session:
        await session.execute(
            text(
                "DELETE FROM note_content WHERE entity_id = (SELECT id FROM entity WHERE external_id = :external_id)"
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
    await drain_pending_materializations()

    async with db.scoped_session(session_maker) as session:
        restored = await session.execute(
            text(
                "SELECT db_version, file_write_status FROM note_content "
                "WHERE entity_id = (SELECT id FROM entity WHERE external_id = :external_id)"
            ),
            {"external_id": str(note["external_id"])},
        )
        row = restored.one()
    assert int(row[0]) == 2
    assert row[1] == "synced"
    assert "betaword" in (await file_service.read_stored_file(file_path)).content.decode()


@pytest.mark.parametrize("status", ["pending", "failed", "external_change_detected"])
async def test_an_unsettled_file_write_falls_back(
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
    await drain_pending_materializations()
    assert "betaword" in (await file_service.read_stored_file(file_path)).content.decode()


async def test_a_refused_edit_changes_nothing_on_either_path(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    file_service: FileService,
    engine_factory: tuple[AsyncEngine, SessionMaker],
    freshen_calls: list[tuple[str, str]],
    recording_read_cache: RecordingReadCache,
    freshen_retirements: list[ReadCacheChange],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused edit skipped the pass, retired nothing, and left the note untouched."""
    fast = await create_note(client, test_project, title="Refused Fast")
    control = await create_note(client, test_project, title="Refused Control")
    await drain_pending_materializations()
    fast_path = str(fast["file_path"])
    control_path = str(control["file_path"])
    normalize = twin_normalization(fast, control)
    fast_before = await note_state(
        session_maker, test_project, str(fast["external_id"]), file_service, normalize=normalize
    )
    control_before = await note_state(
        session_maker, test_project, str(control["external_id"]), file_service, normalize=normalize
    )
    assert fast_before.accepted_markdown == control_before.accepted_markdown

    freshen_calls.clear()
    recording_read_cache.changes.clear()
    freshen_retirements.clear()
    with counted_statements(engine_factory[0]) as fast_statements:
        refused = await find_replace(
            client, test_project, str(fast["external_id"]), "absentword", "betaword"
        )
    assert refused.status_code == 400, refused.text
    assert freshen_calls_for(freshen_calls, fast_path) == []
    # The narrowing: today's freshen retired the note's content on a refusal; the skip
    # retires nothing because nothing changed.
    assert retired_union(freshen_retirements).is_empty, freshen_retirements
    assert recording_read_cache.changes == []

    force_reindex_path(monkeypatch)
    freshen_calls.clear()
    recording_read_cache.changes.clear()
    freshen_retirements.clear()
    with counted_statements(engine_factory[0]) as control_statements:
        control_refused = await find_replace(
            client, test_project, str(control["external_id"]), "absentword", "betaword"
        )
    assert control_refused.status_code == 400, control_refused.text
    assert freshen_calls_for(freshen_calls, control_path) == [(control_path, FRESHEN_SOURCE)]
    control_change = retired_union(recording_read_cache.changes)
    assert str(control["external_id"]) in control_change.notes

    fast_after = await note_state(
        session_maker, test_project, str(fast["external_id"]), file_service, normalize=normalize
    )
    control_after = await note_state(
        session_maker, test_project, str(control["external_id"]), file_service, normalize=normalize
    )

    # #8601: a refusal leaves versions, checksums, body and derived rows as they were,
    # on both paths; only the skipped pass differs. The accepted row's own timestamp is
    # compared as "did it move at all", because the refusal still forks that row.
    assert fast_before.entity_updated_at == fast_after.entity_updated_at
    # The narrowing: the skipped pass does not rewrite the accepted row, while the
    # control's index pass does, so only the control's row timestamp moves.
    assert fast_before.note_content_updated_at == fast_after.note_content_updated_at
    assert control_before.note_content_updated_at != control_after.note_content_updated_at
    fast_unchanged = replace(
        fast_after, note_content_updated_at=fast_before.note_content_updated_at
    )
    control_unchanged = replace(
        control_after, note_content_updated_at=control_before.note_content_updated_at
    )
    assert fast_unchanged == fast_before
    assert control_unchanged == control_before
    assert fast_after.file_bytes == control_after.file_bytes
    assert "alphaword" in fast_after.file_bytes
    assert fast_after.db_version == control_after.db_version == 1
    assert fast_after.file_write_status == control_after.file_write_status == "synced"

    # The refusal skipped the pass on the fast path, so it costs fewer statements.
    assert len(fast_statements) < len(control_statements)
    print(f"refused edit statements: fast={len(fast_statements)} control={len(control_statements)}")


async def test_move_and_delete_still_apply(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    file_service: FileService,
    freshen_calls: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move and a delete converge to the same state with the guard on and off."""
    fast = await create_note(client, test_project, title="Move Fast")
    control = await create_note(client, test_project, title="Move Control")
    await drain_pending_materializations()
    fast_source = str(fast["file_path"])
    control_source = str(control["file_path"])

    freshen_calls.clear()
    moved = await client.put(
        f"{entity_url(test_project, str(fast['external_id']))}/move",
        json={"destination_path": "moved/fast-moved.md"},
    )
    assert moved.status_code == 202, moved.text
    assert freshen_calls_for(freshen_calls, fast_source) == []

    force_reindex_path(monkeypatch)
    freshen_calls.clear()
    control_moved = await client.put(
        f"{entity_url(test_project, str(control['external_id']))}/move",
        json={"destination_path": "moved/control-moved.md"},
    )
    assert control_moved.status_code == 202, control_moved.text
    assert freshen_calls_for(freshen_calls, control_source) == [(control_source, FRESHEN_SOURCE)]
    await drain_pending_materializations()

    normalize = twin_normalization(
        fast,
        {
            **control,
            "title": "Control Move",
            "permalink": "moved/control-moved",
            "file_path": "moved/control-moved.md",
        },
    )
    normalize["fast-moved"] = "twin-moved"
    normalize["control-moved"] = "twin-moved"
    normalize["Move Fast"] = "TWIN"
    normalize["Move Control"] = "TWIN"
    fast_state = await note_state(
        session_maker, test_project, str(fast["external_id"]), file_service, normalize=normalize
    )
    control_state = await note_state(
        session_maker, test_project, str(control["external_id"]), file_service, normalize=normalize
    )

    # The destination paths differ on purpose; every other line must match.
    assert without_permalink(fast_state.file_bytes) == without_permalink(control_state.file_bytes)
    assert without_permalink(fast_state.accepted_markdown) == without_permalink(
        control_state.accepted_markdown
    )
    assert fast_state.db_version == control_state.db_version == 2
    assert fast_state.file_write_status == control_state.file_write_status == "synced"
    assert fast_state.observations == control_state.observations
    assert fast_state.search_rows == control_state.search_rows
    assert not (Path(test_project.path) / fast_source).exists()
    assert not (Path(test_project.path) / control_source).exists()

    deleted = await client.delete(entity_url(test_project, str(fast["external_id"])))
    assert deleted.status_code in (200, 202, 204), deleted.text
    control_deleted = await client.delete(entity_url(test_project, str(control["external_id"])))
    assert control_deleted.status_code in (200, 202, 204), control_deleted.text
    await drain_pending_materializations()

    async with db.scoped_session(session_maker) as session:
        remaining = await session.scalar(
            select(Entity).where(
                Entity.external_id.in_([str(fast["external_id"]), str(control["external_id"])])
            )
        )
    assert remaining is None
    assert not (Path(test_project.path) / "moved/fast-moved.md").exists()
    assert not (Path(test_project.path) / "moved/control-moved.md").exists()


# --- Counterexamples a wider guard would break ---


async def test_a_frontmatter_only_external_edit_is_still_freshened(
    client: AsyncClient,
    test_project: Project,
    file_service: FileService,
    freshen_calls: list[tuple[str, str]],
) -> None:
    """A frontmatter edited on disk is absorbed before the accepted body replaces it."""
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


async def test_accepted_db_ahead_of_file_falls_back(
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
    await drain_pending_materializations()

    state = await note_state(
        session_maker, test_project, str(note["external_id"]), file_service, normalize={}
    )
    assert "betaword" in state.accepted_markdown
    assert "betaword" in state.file_bytes
    assert state.db_version >= 3
    assert state.file_version == state.db_version
    assert state.file_write_status == "synced"
    assert state.db_checksum == state.file_checksum == state.stored_checksum


async def test_a_newer_published_generation_pending_blocks_the_skip(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    file_service: FileService,
    freshen_calls: list[tuple[str, str]],
) -> None:
    """A committed publication awaiting its search refresh masks the checksum."""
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
    await drain_pending_materializations()
    assert "betaword" in (await file_service.read_stored_file(file_path)).content.decode()

    # Leave nothing of this test's own work item behind for a later pass to refresh.
    async with db.scoped_session(session_maker) as session:
        await session.execute(
            text("DELETE FROM relation_search_refresh WHERE project_id = :project_id"),
            {"project_id": test_project.id},
        )
        await session.commit()


async def test_stale_derived_rows_are_restored_by_the_mutation(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    file_service: FileService,
    freshen_calls: list[tuple[str, str]],
) -> None:
    """The documented tradeoff: the accept republishes the note's derived rows."""
    note = await create_note(client, test_project, title="Stale Derived")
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
        await session.execute(
            text("DELETE FROM observation WHERE entity_id = :entity_id"), {"entity_id": entity.id}
        )
        await session.execute(
            text("DELETE FROM search_index WHERE entity_id = :entity_id"), {"entity_id": entity.id}
        )
        await session.commit()

    freshen_calls.clear()
    response = await find_replace(
        client, test_project, str(note["external_id"]), "alphaword", "betaword"
    )

    assert response.status_code == 202, response.text
    # The guard held, so the repair is the accept's own publish, not the freshen.
    assert freshen_calls_for(freshen_calls, file_path) == []
    await drain_pending_materializations()

    state = await note_state(
        session_maker, test_project, str(note["external_id"]), file_service, normalize={}
    )
    assert ("fact", "betaword holds") in state.observations
    assert state.search_rows, state.search_rows


@pytest.mark.parametrize("disruption", ["missing", "renamed"])
async def test_a_missing_or_renamed_file_keeps_todays_early_return(
    disruption: str,
    client: AsyncClient,
    test_project: Project,
    file_service: FileService,
    freshen_calls: list[tuple[str, str]],
) -> None:
    """A file that is gone from its entity path is materialized by the accept, not indexed."""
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
    assert freshen_calls_for(freshen_calls, file_path) == []
