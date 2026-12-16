"""External restore versus a stale read, measured at the real indexing boundary.

The sequence under test is the one #2130 describes. A note's bytes are accepted
and materialized as revision A, then accepted and materialized again as revision
B, and afterwards a storage observation of the older bytes arrives. Two kinds of
result come out of that sequence, and this module keeps them apart.

Intended behaviour:

- A local restore of A's exact bytes is real storage state. The authoritative
  re-read confirms it, so indexing accepts it as a new revision with exactly one
  storage journal entry, and stays put under a full project scan and a second
  index of the same file.
- A delayed observation of A while storage holds B is a stale read. The
  authoritative re-read returns B, so the accepted revision stays synced: no
  revision, no journal row, no relabeling, and the note reads as healthy.
- Without an authoritative reader (object storage), superseded bytes cannot be
  trusted either way. The accepted revision survives untouched, and the split
  between storage and the database is recorded where a caller and the health
  inspection can see it.

Observed limitations, measured rather than wished for:

- A lagging or competing observation during the pending materialization window
  leaves no status, error or journal trace: the planner defers, stamping only
  when storage was last observed. This is #2130's fourth case, unimplemented.
- The startup recovery sweep re-drives the pending accepted version and
  overwrites a restored file, and the restored bytes survive nowhere. The sweep
  does refuse a genuinely competing edit; a later index of that edit is still
  deferred, so the edit is not accepted either.

Every assertion reads caller-visible persisted state: the ``note_content`` row,
the project change journal, the bytes on disk, the API payload and the health
inspection. Nothing here asserts log telemetry, which the guard's unit tests
own, and nothing asserts entity or search rows after a stale observation: a scan
snapshot is authoritative for those writes by design, so they lag alongside it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from basic_memory import db, file_utils
from basic_memory.config import BasicMemoryConfig
from basic_memory.index.note_content_materialization import (
    drain_pending_materializations,
    recover_stuck_materializations,
)
from basic_memory.indexing.index_batch_runtime import (
    IndexBatchRuntime,
    build_default_index_batch_runtime,
)
from basic_memory.indexing.models import IndexInputFile
from basic_memory.markdown import EntityParser
from basic_memory.markdown.markdown_processor import MarkdownProcessor
from basic_memory.mcp.clients.project import ProjectClient
from basic_memory.models import Entity, NoteContent, Project
from basic_memory.repository import EntityRepository, ObservationRepository, RelationRepository
from basic_memory.repository.note_content_repository import NoteContentRepository
from basic_memory.repository.note_materialization_health import inspect_note_materialization
from basic_memory.repository.project_repository import ProjectRepository
from basic_memory.runtime.note_content_responses import NOTE_CONTENT_EXTERNAL_CHANGE_SYNC_ERROR
from basic_memory.runtime.project_partition import ACCEPTED_STORAGE_CHANGE_SOURCE
from basic_memory.services import EntityService, FileService
from basic_memory.services.link_resolver import LinkResolver
from basic_memory.services.search_service import SearchService

type SessionMaker = async_sessionmaker[AsyncSession]
type JournalRow = tuple[str, int | None, str]

NOTE_TITLE = "External Restore"
A_BODY = "# External Restore\n\nAccepted and materialized revision A.\n"
B_BODY = "# External Restore\n\nAccepted and materialized revision B.\n"
# Substituted into B's bytes, so C is a real edit whose checksum matches no
# accepted version rather than a hand-built row the indexer never wrote.
C_EDIT = b"Accepted revision C, edited directly on disk.\n"
STALE_OBSERVED_AT = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


# --- Fixtures ---


@pytest.fixture
def session_maker(engine_factory: tuple[AsyncEngine, SessionMaker]) -> SessionMaker:
    return engine_factory[1]


@pytest.fixture
def file_service(test_project: Project, app_config: BasicMemoryConfig) -> FileService:
    """Storage over the test project, the same shape the local index routes use."""
    home = Path(test_project.path)
    return FileService(home, MarkdownProcessor(EntityParser(home)), app_config=app_config)


# --- Accepted state helpers ---


async def checksum(content: bytes) -> str:
    return await file_utils.compute_checksum(content.decode("utf-8"))


async def note_content_state(
    session_maker: SessionMaker,
    project: Project,
    entity_id: int,
) -> NoteContent:
    async with db.scoped_session(session_maker) as session:
        note_content = await NoteContentRepository(project_id=project.id).get_by_entity_id(
            session,
            entity_id,
        )
    assert note_content is not None
    return note_content


async def journal_rows(session_maker: SessionMaker, project: Project) -> list[JournalRow]:
    """Return each journal row as (operation, db_version, source), in position order."""
    async with db.scoped_session(session_maker) as session:
        rows = await ProjectRepository().list_accepted_note_changes(session, project.id)
    return [(row.operation, row.db_version, row.source) for row in rows]


async def accepted_note_state(
    session_maker: SessionMaker,
    project: Project,
    file_path: str,
) -> NoteContent:
    """Read the accepted row a write just materialized, keyed by its file path."""
    async with db.scoped_session(session_maker) as session:
        note_content = await session.scalar(
            select(NoteContent).where(
                NoteContent.project_id == project.id,
                NoteContent.file_path == file_path,
            )
        )
    assert note_content is not None
    return note_content


async def write_accepted_note(
    client: AsyncClient,
    project: Project,
    *,
    content: str,
    overwrite: bool,
) -> str:
    """Write one accepted revision through the real API and wait for its file."""
    response = await client.post(
        f"/v2/projects/{project.external_id}/knowledge/write",
        json={
            "note": {"title": NOTE_TITLE, "directory": "notes", "content": content},
            "overwrite": overwrite,
        },
    )
    assert response.status_code == 200, response.text
    entity = response.json()["entity"]
    assert isinstance(entity, dict)
    await drain_pending_materializations()
    return str(entity["file_path"])


@dataclass(frozen=True, slots=True)
class AcceptedRevisions:
    """The two accepted, materialized revisions every scenario starts from."""

    entity_id: int
    external_id: str
    file_path: str
    a_bytes: bytes
    b_bytes: bytes
    a_checksum: str
    b_checksum: str
    a_version: int
    b_version: int
    journal_before: list[JournalRow]


async def accepted_a_then_b(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
) -> AcceptedRevisions:
    """Accept and materialize A, then accept and materialize B over it."""
    home = Path(test_project.path)
    file_path = await write_accepted_note(client, test_project, content=A_BODY, overwrite=False)
    a_bytes = (home / file_path).read_bytes()
    a_state = await accepted_note_state(session_maker, test_project, file_path)

    await write_accepted_note(client, test_project, content=B_BODY, overwrite=True)
    b_bytes = (home / file_path).read_bytes()
    b_state = await accepted_note_state(session_maker, test_project, file_path)

    return AcceptedRevisions(
        entity_id=a_state.entity_id,
        external_id=a_state.external_id,
        file_path=file_path,
        a_bytes=a_bytes,
        b_bytes=b_bytes,
        a_checksum=str(a_state.db_checksum),
        b_checksum=str(b_state.db_checksum),
        a_version=int(a_state.db_version),
        b_version=int(b_state.db_version),
        journal_before=await journal_rows(session_maker, test_project),
    )


async def mark_pending_restore(
    session_maker: SessionMaker,
    revisions: AcceptedRevisions,
) -> None:
    """Leave the row as an interrupted materialization of B leaves it.

    B is accepted, and A's bytes are still the last file this note wrote: the
    pending window a lagging restore has to survive.
    """
    async with db.scoped_session(session_maker) as session:
        await session.execute(
            update(NoteContent)
            .where(NoteContent.entity_id == revisions.entity_id)
            .values(
                db_version=revisions.b_version,
                db_checksum=revisions.b_checksum,
                file_version=revisions.a_version,
                file_checksum=revisions.a_checksum,
                file_write_status="pending",
                last_materialization_error=None,
            )
        )


@dataclass(frozen=True, slots=True)
class PersistedNote:
    """The accepted state of one note_content row that a caller can observe.

    The file observation time is left out: an observation that changes nothing
    else still stamps when storage was last looked at, and each test asserts
    that timestamp where it carries meaning.
    """

    db_version: int
    markdown_content: str
    db_checksum: str
    file_version: int | None
    file_checksum: str | None
    file_write_status: str
    last_materialization_error: str | None

    @classmethod
    def of(cls, row: NoteContent) -> PersistedNote:
        return cls(
            db_version=int(row.db_version),
            markdown_content=row.markdown_content,
            db_checksum=row.db_checksum,
            file_version=None if row.file_version is None else int(row.file_version),
            file_checksum=row.file_checksum,
            file_write_status=row.file_write_status,
            last_materialization_error=row.last_materialization_error,
        )


def stored_instant(value: datetime | None) -> datetime | None:
    """Normalize a stored timestamp: SQLite drops tzinfo, Postgres keeps UTC."""
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


# --- Stale scan delivery ---


def build_stale_scan_runtime(
    *,
    test_project: Project,
    app_config: BasicMemoryConfig,
    search_service: SearchService,
    session_maker: SessionMaker,
    project_home: Path,
    authoritative_reader: bool,
) -> IndexBatchRuntime[Entity, IndexInputFile]:
    """Compose the product's batch index runtime over a scan snapshot.

    ``file_reader=None`` is what makes the delivered snapshot the content the
    reconciler sees. The local scan passes a filesystem reader that re-reads the
    file, while the object-storage/event path indexes the snapshot it was given,
    so this runtime is that path's indexing half without inventing any decision.
    ``authoritative_reader`` only decides whether the promotion guard may confirm
    superseded bytes from local storage, which is what
    ``local_promotion_confirmation_reader`` answers for each deployment.
    """
    entity_repository = EntityRepository(project_id=test_project.id)
    observation_repository = ObservationRepository(project_id=test_project.id)
    relation_repository = RelationRepository(project_id=test_project.id)
    entity_parser = EntityParser(project_home)
    file_service = FileService(
        project_home,
        MarkdownProcessor(entity_parser, app_config=app_config),
        app_config=app_config,
    )
    entity_service = EntityService(
        entity_parser=entity_parser,
        entity_repository=entity_repository,
        observation_repository=observation_repository,
        relation_repository=relation_repository,
        file_service=file_service,
        link_resolver=LinkResolver(
            entity_repository,
            search_service,
            session_maker=session_maker,
            app_config=app_config,
        ),
        session_maker=session_maker,
        search_service=search_service,
        app_config=app_config,
    )
    runtime = build_default_index_batch_runtime(
        project_id=test_project.id,
        app_config=app_config,
        entity_service=entity_service,
        entity_repository=entity_repository,
        observation_repository=observation_repository,
        relation_repository=relation_repository,
        search_writer=search_service,
        frontmatter_storage=file_service,
        content_type_provider=file_service,
        session_maker=session_maker,
        file_reader=None,
        promotion_confirmation_reader=file_service if authoritative_reader else None,
    )
    return runtime


async def index_snapshot(
    runtime: IndexBatchRuntime[Entity, IndexInputFile],
    file_path: str,
    content: bytes,
    *,
    observed_at: datetime,
) -> None:
    """Deliver one already-loaded file version to the index, as a scan does."""
    result = await runtime.index_loaded_files(
        {
            file_path: IndexInputFile(
                path=file_path,
                size=len(content),
                checksum=await checksum(content),
                content_type="text/markdown",
                last_modified=observed_at,
                created_at=observed_at,
                content=content,
            )
        },
        max_concurrent=1,
    )
    assert result.errors == []


async def note_payload(
    client: AsyncClient,
    project: Project,
    external_id: str,
) -> dict[str, object]:
    response = await client.get(
        f"/v2/projects/{project.external_id}/knowledge/entities/{external_id}"
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert isinstance(payload, dict)
    return payload


def older_accepted_version_error(revisions: AcceptedRevisions) -> str:
    return (
        f"Storage holds an older accepted version (v{revisions.a_version}); "
        f"accepted v{revisions.b_version} was kept"
    )


# --- Intended behaviour ---


@pytest.mark.asyncio
async def test_local_restore_of_accepted_bytes_is_accepted_as_a_new_version(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
) -> None:
    """A restore of A's exact bytes is current storage state, so it is a new revision."""
    revisions = await accepted_a_then_b(client, test_project, session_maker)
    # Without these the module would be measuring a fresh edit over B, not a
    # restore of bytes an accepted version already owns.
    assert revisions.a_checksum == await checksum(revisions.a_bytes)
    assert revisions.b_checksum == await checksum(revisions.b_bytes)
    assert revisions.a_version < revisions.b_version

    disk_path = Path(test_project.path) / revisions.file_path
    disk_path.write_bytes(revisions.a_bytes)
    restored_checksum = await checksum(revisions.a_bytes)

    response = await client.post(
        f"/v2/projects/{test_project.external_id}/knowledge/index-file",
        json={"file_path": revisions.file_path},
    )
    assert response.status_code == 200, response.text

    restored = PersistedNote.of(
        await note_content_state(session_maker, test_project, revisions.entity_id)
    )
    assert restored.db_version == revisions.b_version + 1
    assert restored.markdown_content == revisions.a_bytes.decode("utf-8")
    assert restored.db_checksum == restored_checksum
    assert restored.file_version == restored.db_version
    assert restored.file_checksum == restored_checksum
    assert restored.file_write_status == "synced"
    assert restored.last_materialization_error is None
    assert disk_path.read_bytes() == revisions.a_bytes
    journal_after_restore = [
        *revisions.journal_before,
        ("updated", revisions.b_version + 1, ACCEPTED_STORAGE_CHANGE_SOURCE),
    ]
    assert await journal_rows(session_maker, test_project) == journal_after_restore

    async def assert_unchanged() -> None:
        """The restore is already the accepted revision; nothing may advance again."""
        row = PersistedNote.of(
            await note_content_state(session_maker, test_project, revisions.entity_id)
        )
        assert row == restored
        assert row.file_write_status == "synced"
        assert await journal_rows(session_maker, test_project) == journal_after_restore
        assert disk_path.read_bytes() == revisions.a_bytes

    await ProjectClient(client).index(
        test_project.external_id,
        force_full=True,
        run_in_background=False,
    )
    await assert_unchanged()

    second = await client.post(
        f"/v2/projects/{test_project.external_id}/knowledge/index-file",
        json={"file_path": revisions.file_path},
    )
    assert second.status_code == 200, second.text
    await assert_unchanged()


@pytest.mark.asyncio
async def test_a_delayed_superseded_observation_keeps_the_accepted_version_synced(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    app_config: BasicMemoryConfig,
    search_service: SearchService,
) -> None:
    """A snapshot of A while the file holds B re-reads as B, so B stays synced."""
    revisions = await accepted_a_then_b(client, test_project, session_maker)
    disk_path = Path(test_project.path) / revisions.file_path
    assert disk_path.read_bytes() == revisions.b_bytes
    before_row = await note_content_state(session_maker, test_project, revisions.entity_id)

    runtime = build_stale_scan_runtime(
        test_project=test_project,
        app_config=app_config,
        search_service=search_service,
        session_maker=session_maker,
        project_home=Path(test_project.path),
        authoritative_reader=True,
    )
    await index_snapshot(
        runtime,
        revisions.file_path,
        revisions.a_bytes,
        observed_at=STALE_OBSERVED_AT,
    )

    after_row = await note_content_state(session_maker, test_project, revisions.entity_id)
    after = PersistedNote.of(after_row)
    assert after == PersistedNote.of(before_row)
    assert stored_instant(after_row.file_updated_at) == stored_instant(before_row.file_updated_at)
    assert after.file_write_status == "synced"
    assert after.last_materialization_error is None
    assert await journal_rows(session_maker, test_project) == revisions.journal_before
    assert disk_path.read_bytes() == revisions.b_bytes

    payload = await note_payload(client, test_project, revisions.external_id)
    assert payload["file_write_status"] == "synced"
    assert payload.get("sync_error") is None
    assert payload["content"] == revisions.b_bytes.decode("utf-8")


@pytest.mark.asyncio
async def test_without_confirmation_the_same_delayed_observation_is_not_trusted(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    app_config: BasicMemoryConfig,
    search_service: SearchService,
) -> None:
    """The negative control: identical bytes and disk, no reader to confirm them."""
    revisions = await accepted_a_then_b(client, test_project, session_maker)
    disk_path = Path(test_project.path) / revisions.file_path
    assert disk_path.read_bytes() == revisions.b_bytes

    runtime = build_stale_scan_runtime(
        test_project=test_project,
        app_config=app_config,
        search_service=search_service,
        session_maker=session_maker,
        project_home=Path(test_project.path),
        authoritative_reader=False,
    )
    await index_snapshot(
        runtime,
        revisions.file_path,
        revisions.a_bytes,
        observed_at=STALE_OBSERVED_AT,
    )

    observed = PersistedNote.of(
        await note_content_state(session_maker, test_project, revisions.entity_id)
    )
    assert observed.db_version == revisions.b_version
    assert observed.markdown_content == revisions.b_bytes.decode("utf-8")
    assert observed.file_write_status == "external_change_detected"
    assert observed.file_checksum == await checksum(revisions.a_bytes)
    assert observed.last_materialization_error == older_accepted_version_error(revisions)
    assert await journal_rows(session_maker, test_project) == revisions.journal_before
    assert disk_path.read_bytes() == revisions.b_bytes


@pytest.mark.asyncio
async def test_without_an_authoritative_reader_the_accepted_version_survives_and_the_split_is_visible(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    app_config: BasicMemoryConfig,
    search_service: SearchService,
) -> None:
    """Object storage serves A while the database accepts B: B survives, visibly split.

    Storage without an authoritative reader is modelled by passing no reader,
    which is exactly what ``local_promotion_confirmation_reader`` answers for an
    object-storage file service; that mapping is unit-tested, so it is not
    reproduced with a second ``FileService`` here.
    """
    revisions = await accepted_a_then_b(client, test_project, session_maker)
    disk_path = Path(test_project.path) / revisions.file_path
    disk_path.write_bytes(revisions.a_bytes)

    runtime = build_stale_scan_runtime(
        test_project=test_project,
        app_config=app_config,
        search_service=search_service,
        session_maker=session_maker,
        project_home=Path(test_project.path),
        authoritative_reader=False,
    )
    await index_snapshot(
        runtime,
        revisions.file_path,
        revisions.a_bytes,
        observed_at=STALE_OBSERVED_AT,
    )

    observed = PersistedNote.of(
        await note_content_state(session_maker, test_project, revisions.entity_id)
    )
    assert observed.db_version == revisions.b_version
    assert observed.markdown_content == revisions.b_bytes.decode("utf-8")
    assert observed.file_version == revisions.b_version
    assert observed.file_write_status == "external_change_detected"
    assert observed.file_checksum == await checksum(revisions.a_bytes)
    assert observed.last_materialization_error == older_accepted_version_error(revisions)
    assert await journal_rows(session_maker, test_project) == revisions.journal_before
    assert disk_path.read_bytes() == revisions.a_bytes

    payload = await note_payload(client, test_project, revisions.external_id)
    assert payload["file_write_status"] == "external_change_detected"
    assert payload["sync_error"] == NOTE_CONTENT_EXTERNAL_CHANGE_SYNC_ERROR

    health = await inspect_note_materialization(session_maker, test_project.id)
    assert health.external_change_total == 1
    [stuck] = health.external_change
    assert stuck.file_path == revisions.file_path
    assert stuck.error == older_accepted_version_error(revisions)


# --- Observed limitations ---


@pytest.mark.asyncio
async def test_a_lagging_restore_is_deferred_while_the_accepted_version_is_pending(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    app_config: BasicMemoryConfig,
    search_service: SearchService,
) -> None:
    """Observed limitation: a competing observation in the pending window is silent.

    B is accepted and pending, and A's bytes are on disk. The observation changes
    nothing and records nothing, so a person cannot tell from the note that the
    two disagree. This is #2130's fourth case, unimplemented.
    """
    revisions = await accepted_a_then_b(client, test_project, session_maker)
    await mark_pending_restore(session_maker, revisions)
    disk_path = Path(test_project.path) / revisions.file_path
    disk_path.write_bytes(revisions.a_bytes)
    before_row = await note_content_state(session_maker, test_project, revisions.entity_id)

    runtime = build_stale_scan_runtime(
        test_project=test_project,
        app_config=app_config,
        search_service=search_service,
        session_maker=session_maker,
        project_home=Path(test_project.path),
        authoritative_reader=True,
    )
    await index_snapshot(
        runtime,
        revisions.file_path,
        revisions.a_bytes,
        observed_at=STALE_OBSERVED_AT,
    )

    after_row = await note_content_state(session_maker, test_project, revisions.entity_id)
    assert PersistedNote.of(after_row) == PersistedNote.of(before_row)
    assert after_row.file_write_status == "pending"
    assert after_row.file_version == revisions.a_version
    # The deferral records when storage was looked at, and nothing else.
    assert stored_instant(after_row.file_updated_at) == STALE_OBSERVED_AT
    assert after_row.last_materialization_error is None
    assert await journal_rows(session_maker, test_project) == revisions.journal_before


@pytest.mark.asyncio
async def test_the_recovery_sweep_redrives_a_pending_version_over_a_restored_file(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    app_config: BasicMemoryConfig,
    search_service: SearchService,
    file_service: FileService,
) -> None:
    """Observed limitation: the sweep overwrites a restored file and keeps nothing.

    Steps: B is accepted and pending, A's bytes are restored on disk, an
    observation of A changes nothing, and the startup recovery sweep re-drives
    B's pending write. The pending row's ``file_checksum`` still names A, so the
    preflight expects a file holding A and the restored bytes match exactly that
    expectation: the restore is indistinguishable from the pre-write file and is
    a permitted overwrite. The file becomes B again and the restored bytes are
    kept nowhere. The accepted version is never rolled back and the restore
    journals no new version, which is all this test pins as invariant.
    """
    revisions = await accepted_a_then_b(client, test_project, session_maker)
    await mark_pending_restore(session_maker, revisions)
    disk_path = Path(test_project.path) / revisions.file_path
    disk_path.write_bytes(revisions.a_bytes)

    runtime = build_stale_scan_runtime(
        test_project=test_project,
        app_config=app_config,
        search_service=search_service,
        session_maker=session_maker,
        project_home=Path(test_project.path),
        authoritative_reader=True,
    )
    await index_snapshot(
        runtime,
        revisions.file_path,
        revisions.a_bytes,
        observed_at=STALE_OBSERVED_AT,
    )
    assert disk_path.read_bytes() == revisions.a_bytes

    summary = await recover_stuck_materializations(
        session_maker=session_maker,
        file_service=file_service,
        project_id=test_project.id,
    )

    assert summary.attempted == 1
    assert summary.written == 1
    recovered = PersistedNote.of(
        await note_content_state(session_maker, test_project, revisions.entity_id)
    )
    assert recovered.db_version == revisions.b_version
    assert recovered.file_version == revisions.b_version
    assert recovered.file_write_status == "synced"
    assert recovered.db_checksum == revisions.b_checksum
    assert recovered.file_checksum == revisions.b_checksum
    assert recovered.last_materialization_error is None
    assert await journal_rows(session_maker, test_project) == revisions.journal_before

    # The restore is gone: the file holds B, the accepted row holds B, and the
    # journal records B's acceptance only. It stores checksums, not content, so
    # the restored bytes cannot be recovered from it either.
    assert disk_path.read_bytes() == revisions.b_bytes
    assert recovered.markdown_content == revisions.b_bytes.decode("utf-8")


@pytest.mark.asyncio
async def test_the_recovery_sweep_refuses_a_competing_edit_instead_of_overwriting_it(
    client: AsyncClient,
    test_project: Project,
    session_maker: SessionMaker,
    app_config: BasicMemoryConfig,
    search_service: SearchService,
    file_service: FileService,
) -> None:
    """A file neither the accepted nor the expected previous version owns is kept.

    The sweep refuses to overwrite C, and C is not accepted by a later index
    either: the row keeps deferring, so the competing edit stays visible as a
    split instead of becoming a revision.
    """
    revisions = await accepted_a_then_b(client, test_project, session_maker)
    await mark_pending_restore(session_maker, revisions)
    disk_path = Path(test_project.path) / revisions.file_path
    c_bytes = revisions.b_bytes.replace(b"Accepted and materialized revision B.\n", C_EDIT)
    assert c_bytes != revisions.b_bytes
    disk_path.write_bytes(c_bytes)

    runtime = build_stale_scan_runtime(
        test_project=test_project,
        app_config=app_config,
        search_service=search_service,
        session_maker=session_maker,
        project_home=Path(test_project.path),
        authoritative_reader=True,
    )
    await index_snapshot(runtime, revisions.file_path, c_bytes, observed_at=STALE_OBSERVED_AT)
    deferred = PersistedNote.of(
        await note_content_state(session_maker, test_project, revisions.entity_id)
    )
    assert deferred.file_write_status == "pending"

    summary = await recover_stuck_materializations(
        session_maker=session_maker,
        file_service=file_service,
        project_id=test_project.id,
    )

    assert summary.attempted == 1
    assert summary.written == 0
    refused = PersistedNote.of(
        await note_content_state(session_maker, test_project, revisions.entity_id)
    )
    assert refused.db_version == revisions.b_version
    assert refused.markdown_content == revisions.b_bytes.decode("utf-8")
    assert refused.file_write_status == "external_change_detected"
    assert refused.file_checksum == await checksum(c_bytes)
    assert refused.last_materialization_error is not None
    assert refused.last_materialization_error.startswith(
        f"Refusing to overwrite unexpected file at {revisions.file_path}"
    )
    assert disk_path.read_bytes() == c_bytes

    # The measured follow-up: a later index of C does not accept it either.
    response = await client.post(
        f"/v2/projects/{test_project.external_id}/knowledge/index-file",
        json={"file_path": revisions.file_path},
    )
    assert response.status_code == 200, response.text
    still_refused = PersistedNote.of(
        await note_content_state(session_maker, test_project, revisions.entity_id)
    )
    assert still_refused == refused
    assert still_refused.file_version == revisions.a_version
    assert await journal_rows(session_maker, test_project) == revisions.journal_before
    assert disk_path.read_bytes() == c_bytes
