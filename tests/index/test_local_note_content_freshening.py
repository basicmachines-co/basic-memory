"""The local freshener's decision, driven by fakes instead of a database and a disk.

The freshener is the only place the unchanged-note skip lives, so these tests pin
the two things a review asks: the evidence it reads (repository-masked checksums
included), and that every unproven case still takes exactly one index pass.
"""

from collections.abc import Sequence
from typing import cast
from dataclasses import dataclass, field, replace
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from basic_memory.file_utils import FileError
from basic_memory.index.local_notes import (
    LocalCurrentNoteContentFreshener,
    note_freshen_evidence,
)
from basic_memory.indexing.models import FileIndexOperation, FileIndexResult
from basic_memory.read_cache import ReadCacheChange

NOTE_ID = UUID("11111111-1111-4111-8111-111111111111")
NOTE_PATH = "notes/alpha.md"
CHECKSUM = "abc123"


@dataclass(frozen=True)
class FakeEntity:
    id: int = 7
    project_id: int = 3
    file_path: str = NOTE_PATH
    content_type: str = "text/markdown"
    checksum: str | None = CHECKSUM
    external_id: str = str(NOTE_ID)


@dataclass(frozen=True)
class FakeNoteContent:
    file_path: str = NOTE_PATH
    db_version: int = 2
    db_checksum: str = CHECKSUM
    file_version: int | None = 2
    file_checksum: str | None = CHECKSUM
    file_write_status: str = "synced"


@dataclass
class FakeSession:
    """A session whose only role is to be the one the evidence reads share."""


def fake_session() -> AsyncSession:
    """Stand in for the real session the evidence reads share."""
    return cast(AsyncSession, FakeSession())


class FakeSessionMaker:
    def __init__(self) -> None:
        self.sessions: list[AsyncSession] = []

    def __call__(self) -> "FakeSessionContext":
        return FakeSessionContext(self)


class FakeSessionContext:
    def __init__(self, maker: FakeSessionMaker) -> None:
        self.maker = maker

    async def __aenter__(self) -> AsyncSession:
        self.maker.sessions.append(fake_session())
        return self.maker.sessions[-1]

    async def __aexit__(self, *exc_info: object) -> None:
        return None


@dataclass
class FakeEntityRepository:
    entity: FakeEntity | None = FakeEntity()
    rows: list[tuple[object, ...]] = field(
        default_factory=lambda: [(NOTE_PATH, CHECKSUM, None, CHECKSUM)]
    )
    requested_paths: list[Sequence[str]] = field(default_factory=list)
    requested_sessions: list[AsyncSession] = field(default_factory=list)

    async def get_by_external_id(
        self,
        session: AsyncSession,
        external_id: str,
        *,
        load_relations: bool = True,
    ) -> FakeEntity | None:
        self.requested_sessions.append(session)
        return self.entity

    async def get_by_file_paths(
        self,
        session: AsyncSession,
        file_paths: Sequence[str],
        *,
        content_types: object = None,
    ) -> list[tuple[object, ...]]:
        self.requested_sessions.append(session)
        self.requested_paths.append(list(file_paths))
        return self.rows


@dataclass
class FakeNoteContentRepository:
    content: FakeNoteContent | None = FakeNoteContent()
    project_id: int | None = None
    requested_entity_ids: list[int] = field(default_factory=list)

    async def get_by_entity_id(
        self,
        session: AsyncSession,
        entity_id: int,
    ) -> FakeNoteContent | None:
        self.requested_entity_ids.append(entity_id)
        return self.content


@dataclass
class FakeFileService:
    exists_result: bool = True
    checksum: str | None = CHECKSUM
    error: Exception | None = None
    exists_paths: list[str] = field(default_factory=list)
    checksum_paths: list[str] = field(default_factory=list)

    async def exists(self, path: str) -> bool:
        self.exists_paths.append(path)
        return self.exists_result

    async def compute_checksum(self, path: str) -> str:
        self.checksum_paths.append(path)
        if self.error is not None:
            raise self.error
        assert self.checksum is not None
        return self.checksum


@dataclass
class CountingFileIndexer:
    calls: list[tuple[str, str]] = field(default_factory=list)
    change: ReadCacheChange = field(
        default_factory=lambda: ReadCacheChange.note_content({str(NOTE_ID)})
    )

    async def index_file(self, file_path: str, *, source: str) -> FileIndexResult:
        self.calls.append((file_path, source))
        return FileIndexResult(
            file_path=file_path,
            entity_id=7,
            external_id=str(NOTE_ID),
            title="Alpha",
            permalink="notes/alpha",
            checksum=CHECKSUM,
            content_checksum=None,
            operation=FileIndexOperation.updated,
            indexed_bytes=10,
            identity_changed=False,
        )


def freshener(
    *,
    entity_repository: FakeEntityRepository,
    file_service: FakeFileService,
    file_indexer: CountingFileIndexer,
    session_maker: FakeSessionMaker,
    note_content: FakeNoteContent | None = FakeNoteContent(),
) -> LocalCurrentNoteContentFreshener:
    return LocalCurrentNoteContentFreshener(
        entity_repository=entity_repository,
        file_service=file_service,
        file_indexer=file_indexer,
        session_maker=cast("async_sessionmaker[AsyncSession]", session_maker),
    )


async def freshen(
    freshener_: LocalCurrentNoteContentFreshener,
    *,
    project_external_id: str = "project-external-id",
    entity_external_id: str = str(NOTE_ID),
) -> ReadCacheChange:
    return await freshener_.freshen_note_content(
        project_external_id=project_external_id,
        entity_external_id=entity_external_id,
    )


class PatchedNoteContentRepository(FakeNoteContentRepository):
    """Stand-in for the project-scoped repository the freshener constructs per call."""


@dataclass
class NoteContentProbe:
    """What the freshener's constructed repository answers, and what it was built with."""

    content: FakeNoteContent | None = FakeNoteContent()
    created: list[PatchedNoteContentRepository] = field(default_factory=list)

    def __call__(self, project_id: int) -> PatchedNoteContentRepository:
        repository = PatchedNoteContentRepository(content=self.content, project_id=project_id)
        self.created.append(repository)
        return repository


@pytest.fixture(autouse=True)
def note_content_probe(monkeypatch: pytest.MonkeyPatch) -> NoteContentProbe:
    """Capture the accepted-content repository the freshener builds from the entity."""
    probe = NoteContentProbe()
    monkeypatch.setattr("basic_memory.index.local_notes.NoteContentRepository", probe)
    return probe


async def test_note_freshen_evidence_reads_the_rows_it_compares() -> None:
    entity = FakeEntity()
    entity_repository = FakeEntityRepository()
    contents = FakeNoteContentRepository()

    evidence = await note_freshen_evidence(
        fake_session(),
        entity_repository=entity_repository,  # type: ignore[arg-type]
        note_content_repository=contents,
        entity=entity,  # type: ignore[arg-type]
    )

    assert contents.requested_entity_ids == [entity.id]
    assert entity_repository.requested_paths == [[NOTE_PATH]]
    assert evidence.entity_file_path == NOTE_PATH
    assert evidence.note_content_file_path == NOTE_PATH
    assert evidence.db_version == 2
    assert evidence.file_version == 2
    assert evidence.file_write_status == "synced"
    assert evidence.indexed_checksum == CHECKSUM
    assert evidence.db_checksum == evidence.file_checksum == CHECKSUM


async def test_note_freshen_evidence_masks_a_masked_checksum_and_a_missing_row() -> None:
    entity_repository = FakeEntityRepository(rows=[(NOTE_PATH, None, None, None)])

    masked = await note_freshen_evidence(
        fake_session(),
        entity_repository=entity_repository,  # type: ignore[arg-type]
        note_content_repository=FakeNoteContentRepository(),
        entity=FakeEntity(),  # type: ignore[arg-type]
    )
    missing_row = await note_freshen_evidence(
        fake_session(),
        entity_repository=FakeEntityRepository(),
        note_content_repository=FakeNoteContentRepository(content=None),
        entity=FakeEntity(),  # type: ignore[arg-type]
    )

    assert masked.indexed_checksum is None
    assert missing_row.note_content_file_path is None
    assert missing_row.db_version is None
    assert missing_row.file_write_status is None


async def test_note_freshen_evidence_treats_an_ambiguous_row_as_unproven() -> None:
    entity_repository = FakeEntityRepository(
        rows=[
            (NOTE_PATH, CHECKSUM, None, CHECKSUM),
            ("notes/copy.md", CHECKSUM, None, CHECKSUM),
        ]
    )

    evidence = await note_freshen_evidence(
        fake_session(),
        entity_repository=entity_repository,  # type: ignore[arg-type]
        note_content_repository=FakeNoteContentRepository(),
        entity=FakeEntity(),  # type: ignore[arg-type]
    )

    assert evidence.indexed_checksum is None


async def test_an_unchanged_note_returns_an_empty_change_and_skips_the_index_pass(
    note_content_probe: NoteContentProbe,
) -> None:
    indexer = CountingFileIndexer()
    file_service = FakeFileService()

    change = await freshen(
        freshener(
            entity_repository=FakeEntityRepository(),
            file_service=file_service,
            file_indexer=indexer,
            session_maker=FakeSessionMaker(),
        )
    )

    assert change == ReadCacheChange()
    assert indexer.calls == []
    assert file_service.exists_paths == [NOTE_PATH, NOTE_PATH]
    assert file_service.checksum_paths == [NOTE_PATH]
    assert note_content_probe.created[0].project_id == FakeEntity().project_id


@pytest.mark.parametrize(
    "unproven",
    [
        # #8569/#8588: no accepted row, so the freshen is the backfill.
        "missing_note_content_row",
        # The text blob's own byte checksum is not the stored file's.
        "pending_status",
        "failed_status",
        "checksum_drift",
        "missing_file",
        "file_error",
        "masked_indexed_checksum",
        "file_behind_accepted",
    ],
)
async def test_an_unproven_note_still_runs_one_index_pass(
    unproven: str,
    note_content_probe: NoteContentProbe,
) -> None:
    indexer = CountingFileIndexer()
    content = FakeNoteContent()
    file_service = FakeFileService()
    entity_repository = FakeEntityRepository()

    if unproven == "missing_note_content_row":
        note_content_probe.content = None
    elif unproven == "pending_status":
        note_content_probe.content = replace(content, file_write_status="pending")
    elif unproven == "failed_status":
        note_content_probe.content = replace(content, file_write_status="failed")
    elif unproven == "checksum_drift":
        file_service.checksum = "def456"
    elif unproven == "missing_file":
        file_service.exists_result = False
    elif unproven == "file_error":
        file_service.error = FileError("vanished")
    elif unproven == "masked_indexed_checksum":
        entity_repository.rows = [(NOTE_PATH, None, None, None)]
    elif unproven == "file_behind_accepted":
        note_content_probe.content = replace(content, file_version=1)
    else:  # pragma: no cover - guards the parametrization
        raise AssertionError(unproven)

    freshener_ = freshener(
        entity_repository=entity_repository,
        file_service=file_service,
        file_indexer=indexer,
        session_maker=FakeSessionMaker(),
    )

    change = await freshen(freshener_)

    if unproven == "missing_file":
        # Today's early return for a vanished file: nothing to index, nothing retired.
        assert change == ReadCacheChange()
        assert indexer.calls == []
        return
    assert indexer.calls == [(NOTE_PATH, "note-content-mutation-freshen")]
    assert change == indexer.change


async def test_a_non_markdown_note_keeps_todays_early_return(
    note_content_probe: NoteContentProbe,
) -> None:
    indexer = CountingFileIndexer()
    file_service = FakeFileService()

    change = await freshen(
        freshener(
            entity_repository=FakeEntityRepository(
                entity=FakeEntity(content_type="application/pdf")
            ),
            file_service=file_service,
            file_indexer=indexer,
            session_maker=FakeSessionMaker(),
        )
    )

    assert change == ReadCacheChange()
    assert indexer.calls == []
    assert file_service.exists_paths == []
    assert note_content_probe.created == []


async def test_a_missing_entity_keeps_todays_early_return(
    note_content_probe: NoteContentProbe,
) -> None:
    indexer = CountingFileIndexer()

    change = await freshen(
        freshener(
            entity_repository=FakeEntityRepository(entity=None),
            file_service=FakeFileService(),
            file_indexer=indexer,
            session_maker=FakeSessionMaker(),
        )
    )

    assert change == ReadCacheChange()
    assert indexer.calls == []
    assert note_content_probe.created == []
