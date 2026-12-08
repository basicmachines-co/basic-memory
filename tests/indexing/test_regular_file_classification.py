"""Tests for resource MIME normalization at the indexing boundary."""

from collections.abc import Sequence
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

import basic_memory.indexing.batch_indexer as batch_indexer_module
from sqlalchemy.ext.asyncio import AsyncSession
from basic_memory import db
from basic_memory.indexing.batch_indexer import (
    BatchIndexer,
    RUNTIME_MARKDOWN_CONTENT_TYPE,
    RUNTIME_RESOURCE_CONTENT_TYPE,
    regular_file_content_type,
)
from basic_memory.indexing.change_detector import ChangeDetector
from basic_memory.indexing.file_index_checking import RepositoryIndexedFileChecksumSource
from basic_memory.indexing.file_index_planning import IndexedChecksums
from basic_memory.indexing.input_file_adaptation import build_index_input_files
from basic_memory.indexing.models import IndexInputFile, StorageIndexFileWriter
from basic_memory.models import Entity, NoteSection, Observation, Relation, RelationSearchRefresh
from basic_memory.repository import NoteContentRepository, NoteSectionRepository
from basic_memory.runtime.storage import runtime_file_path_is_markdown_note


def test_markdown_mime_without_note_basename_is_persisted_as_resource() -> None:
    file = IndexInputFile(
        path="_phase7_import/.md",
        content_type="text/markdown",
        content=b"poison object",
        size=13,
    )

    assert regular_file_content_type(file) == RUNTIME_RESOURCE_CONTENT_TYPE


def test_regular_file_content_type_preserves_real_resource_mime() -> None:
    file = IndexInputFile(
        path="assets/report.pdf",
        content_type="application/pdf",
        content=b"report",
        size=6,
    )

    assert regular_file_content_type(file) == "application/pdf"


async def test_poison_markdown_reclassification_clears_note_only_state(
    monkeypatch,
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
) -> None:
    project_id = relation_repository.project_id
    assert project_id is not None
    now = datetime.now(tz=UTC)
    poison_path = "_phase7_import/.md"

    poison = Entity(
        project_id=project_id,
        title="Poison note",
        note_type="note",
        entity_metadata={"status": "draft"},
        content_type="text/markdown",
        permalink="poison-note",
        file_path=poison_path,
        checksum="old-checksum",
        created_at=now,
        updated_at=now,
    )
    source = Entity(
        project_id=project_id,
        title="Source note",
        note_type="note",
        content_type="text/markdown",
        permalink="source-note",
        file_path="notes/source.md",
        checksum="source-checksum",
        created_at=now,
        updated_at=now,
    )
    async with db.scoped_session(search_service.session_maker) as session:
        poison = await entity_repository.add(session, poison)
        source = await entity_repository.add(session, source)
        await entity_service.observation_repository.add(
            session,
            Observation(
                project_id=project_id,
                entity_id=poison.id,
                content="stale observation",
                category="note",
            ),
        )
        session.add(
            NoteSection(
                project_id=project_id,
                entity_id=poison.id,
                heading="Poison note",
                level=1,
                heading_path="Poison note",
                heading_path_digest="0" * 64,
                duplicate_index=0,
                start_line=1,
                end_line=1,
                start_offset=0,
                end_offset=13,
            )
        )
        await relation_repository.add(
            session,
            Relation(
                project_id=project_id,
                from_id=poison.id,
                to_name="old-target",
                relation_type="links-to",
                generation=1,
            ),
        )
        inbound = await relation_repository.add(
            session,
            Relation(
                project_id=project_id,
                from_id=source.id,
                to_id=poison.id,
                to_name="poison-note",
                relation_type="links-to",
                generation=1,
            ),
        )
        await NoteContentRepository(project_id=project_id).create(
            session,
            {
                "entity_id": poison.id,
                "markdown_content": "# Poison note",
                "db_version": 1,
                "db_checksum": "old-checksum",
                "file_write_status": "synced",
            },
        )
        await NoteContentRepository(project_id=project_id).create(
            session,
            {
                "entity_id": source.id,
                "markdown_content": "# Source note",
                "db_version": 1,
                "db_checksum": "source-checksum",
                "file_write_status": "synced",
            },
        )
        session.add(
            RelationSearchRefresh(
                project_id=project_id,
                entity_id=poison.id,
            )
        )

    lock_order: list[str] = []
    locked_note_content_ids: list[int] = []
    original_note_content_lock = batch_indexer_module.lock_note_content_before_entity_mutation
    original_get_by_id = entity_repository.get_by_id

    async def record_note_content_lock(
        session: AsyncSession,
        *,
        project_id: int,
        entity_ids: Sequence[int],
    ) -> None:
        lock_order.append("note_content")
        locked_note_content_ids.extend(entity_ids)
        await original_note_content_lock(
            session,
            project_id=project_id,
            entity_ids=entity_ids,
        )

    async def record_entity_lock(
        session: AsyncSession,
        entity_id: int,
        *,
        load_relations: bool = True,
        lock_for_update: bool = False,
    ) -> Entity | None:
        if lock_for_update:
            lock_order.append("entity")
        return await original_get_by_id(
            session,
            entity_id,
            load_relations=load_relations,
            lock_for_update=lock_for_update,
        )

    monkeypatch.setattr(
        batch_indexer_module,
        "lock_note_content_before_entity_mutation",
        record_note_content_lock,
    )
    monkeypatch.setattr(entity_repository, "get_by_id", record_entity_lock)

    batch_indexer = BatchIndexer(
        project_id=project_id,
        app_config=app_config,
        entity_service=entity_service,
        entity_repository=entity_repository,
        observation_repository=entity_service.observation_repository,
        relation_repository=relation_repository,
        search_service=search_service,
        file_writer=StorageIndexFileWriter(storage=file_service),
        session_maker=search_service.session_maker,
    )
    result = await batch_indexer.index_files(
        {
            poison_path: IndexInputFile(
                path=poison_path,
                content_type="text/markdown",
                content=b"poison object",
                size=13,
            )
        },
        max_concurrent=1,
    )

    assert result.errors == []
    assert lock_order[:2] == ["note_content", "entity"]
    assert locked_note_content_ids == sorted([poison.id, source.id])
    async with db.scoped_session(search_service.session_maker) as session:
        repaired = await entity_repository.get_by_id(session, poison.id)
        note_content = await NoteContentRepository(project_id=project_id).get_by_entity_id(
            session,
            poison.id,
        )
        observations = await entity_service.observation_repository.find_by_entity(
            session,
            poison.id,
        )
        sections = await NoteSectionRepository(project_id=project_id).find_by_entity(
            session,
            poison.id,
        )
        refreshed_inbound = await relation_repository.select_by_id(session, inbound.id)
        poison_refreshes = await relation_repository.list_pending_search_refreshes(
            session,
            entity_ids=[poison.id],
        )
        source_refreshes = await relation_repository.list_pending_search_refreshes(
            session,
            entity_ids=[source.id],
        )

    assert repaired is not None
    assert repaired.id == poison.id
    assert repaired.content_type == RUNTIME_RESOURCE_CONTENT_TYPE
    assert repaired.permalink is None
    assert repaired.note_type == "file"
    assert repaired.title == ".md"
    # Stale frontmatter keys are gone; only stored file-format metadata remains.
    assert repaired.entity_metadata == {"content_type": RUNTIME_RESOURCE_CONTENT_TYPE}
    assert note_content is None
    assert observations == []
    assert sections == []
    assert repaired.outgoing_relations == []
    assert refreshed_inbound is not None
    assert refreshed_inbound.to_id is None
    assert poison_refreshes == []
    assert [refresh.entity_id for refresh in source_refreshes] == [source.id]


async def test_unfenced_legacy_inbound_source_defers_poison_cleanup(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
) -> None:
    project_id = relation_repository.project_id
    assert project_id is not None
    now = datetime.now(tz=UTC)
    poison_path = "_phase7_import/.md"
    poison = Entity(
        project_id=project_id,
        title="Poison note",
        note_type="note",
        content_type=RUNTIME_MARKDOWN_CONTENT_TYPE,
        permalink="poison-note",
        file_path=poison_path,
        checksum="old-checksum",
        created_at=now,
        updated_at=now,
    )
    legacy_source = Entity(
        project_id=project_id,
        title="Legacy source",
        note_type="note",
        content_type=RUNTIME_MARKDOWN_CONTENT_TYPE,
        permalink="legacy-source",
        file_path="notes/legacy-source.md",
        checksum="legacy-checksum",
        created_at=now,
        updated_at=now,
    )
    async with db.scoped_session(search_service.session_maker) as session:
        poison = await entity_repository.add(session, poison)
        legacy_source = await entity_repository.add(session, legacy_source)
        inbound = await relation_repository.add(
            session,
            Relation(
                project_id=project_id,
                from_id=legacy_source.id,
                to_id=poison.id,
                to_name="poison-note",
                relation_type="links-to",
                generation=0,
            ),
        )
        await NoteContentRepository(project_id=project_id).create(
            session,
            {
                "entity_id": poison.id,
                "markdown_content": "# Poison note",
                "db_version": 1,
                "db_checksum": "old-checksum",
                "file_write_status": "synced",
            },
        )

    batch_indexer = BatchIndexer(
        project_id=project_id,
        app_config=app_config,
        entity_service=entity_service,
        entity_repository=entity_repository,
        observation_repository=entity_service.observation_repository,
        relation_repository=relation_repository,
        search_service=search_service,
        file_writer=StorageIndexFileWriter(storage=file_service),
        session_maker=search_service.session_maker,
    )
    result = await batch_indexer.index_files(
        {
            poison_path: IndexInputFile(
                path=poison_path,
                content_type=RUNTIME_RESOURCE_CONTENT_TYPE,
                content=b"legacy poison bytes",
                size=19,
            )
        },
        max_concurrent=1,
    )

    assert result.errors == []
    assert result.indexed[0].content_type == RUNTIME_MARKDOWN_CONTENT_TYPE
    async with db.scoped_session(search_service.session_maker) as session:
        preserved = await entity_repository.get_by_id(session, poison.id)
        preserved_inbound = await relation_repository.select_by_id(session, inbound.id)

    assert preserved is not None
    assert preserved.is_markdown
    assert preserved_inbound is not None
    assert preserved_inbound.to_id == poison.id


async def test_stale_resource_pass_preserves_newer_markdown_state(
    monkeypatch,
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
) -> None:
    project_id = relation_repository.project_id
    assert project_id is not None
    now = datetime.now(tz=UTC)
    note_path = "notes/current.md"
    note = Entity(
        project_id=project_id,
        title="Current note",
        note_type="note",
        content_type="text/markdown",
        permalink="current-note",
        file_path=note_path,
        checksum="new-markdown-checksum",
        created_at=now,
        updated_at=now,
    )
    async with db.scoped_session(search_service.session_maker) as session:
        note = await entity_repository.add(session, note)
        await NoteContentRepository(project_id=project_id).create(
            session,
            {
                "entity_id": note.id,
                "markdown_content": "# Current note",
                "db_version": 2,
                "db_checksum": "new-markdown-checksum",
                "file_write_status": "synced",
            },
        )

    async def stale_resource_snapshot(
        *_args: object,
        **_kwargs: object,
    ) -> SimpleNamespace:
        return SimpleNamespace(id=note.id, is_markdown=False)

    monkeypatch.setattr(entity_repository, "get_by_file_path", stale_resource_snapshot)
    batch_indexer = BatchIndexer(
        project_id=project_id,
        app_config=app_config,
        entity_service=entity_service,
        entity_repository=entity_repository,
        observation_repository=entity_service.observation_repository,
        relation_repository=relation_repository,
        search_service=search_service,
        file_writer=StorageIndexFileWriter(storage=file_service),
        session_maker=search_service.session_maker,
    )

    result = await batch_indexer.index_files(
        {
            note_path: IndexInputFile(
                path=note_path,
                content_type=RUNTIME_RESOURCE_CONTENT_TYPE,
                content=b"stale resource bytes",
                size=20,
            )
        },
        max_concurrent=1,
    )

    assert result.errors == []
    assert result.indexed[0].content_type == RUNTIME_MARKDOWN_CONTENT_TYPE
    assert result.indexed[0].checksum == "new-markdown-checksum"
    # The stale pass published nothing, so it bills none of the bytes it read.
    assert result.indexed[0].indexed_bytes == 0
    async with db.scoped_session(search_service.session_maker) as session:
        preserved = await entity_repository.get_by_id(session, note.id)
        note_content = await NoteContentRepository(project_id=project_id).get_by_entity_id(
            session,
            note.id,
        )

    assert preserved is not None
    assert preserved.is_markdown
    assert preserved.permalink == "current-note"
    assert note_content is not None
    assert note_content.markdown_content == "# Current note"


async def test_stale_markdown_snapshot_preserves_newer_note_generation(
    monkeypatch,
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
) -> None:
    project_id = relation_repository.project_id
    assert project_id is not None
    now = datetime.now(tz=UTC)
    note_path = "notes/current.md"
    note = Entity(
        project_id=project_id,
        title="Current note",
        note_type="note",
        content_type=RUNTIME_MARKDOWN_CONTENT_TYPE,
        permalink="current-note",
        file_path=note_path,
        checksum="new-markdown-checksum",
        created_at=now,
        updated_at=now,
    )
    async with db.scoped_session(search_service.session_maker) as session:
        note = await entity_repository.add(session, note)
        await NoteContentRepository(project_id=project_id).create(
            session,
            {
                "entity_id": note.id,
                "markdown_content": "# Current note",
                "db_version": 2,
                "db_checksum": "new-markdown-checksum",
                "file_write_status": "synced",
            },
        )

    original_get_by_entity_id = NoteContentRepository.get_by_entity_id
    note_content_reads = 0

    async def stale_then_current_note_content(
        repository: NoteContentRepository,
        session: AsyncSession,
        entity_id: int,
    ) -> object:
        nonlocal note_content_reads
        note_content_reads += 1
        if note_content_reads == 1:
            return SimpleNamespace(db_version=1)
        return await original_get_by_entity_id(repository, session, entity_id)

    monkeypatch.setattr(
        NoteContentRepository,
        "get_by_entity_id",
        stale_then_current_note_content,
    )
    batch_indexer = BatchIndexer(
        project_id=project_id,
        app_config=app_config,
        entity_service=entity_service,
        entity_repository=entity_repository,
        observation_repository=entity_service.observation_repository,
        relation_repository=relation_repository,
        search_service=search_service,
        file_writer=StorageIndexFileWriter(storage=file_service),
        session_maker=search_service.session_maker,
    )

    result = await batch_indexer.index_files(
        {
            note_path: IndexInputFile(
                path=note_path,
                content_type=RUNTIME_RESOURCE_CONTENT_TYPE,
                content=b"stale resource bytes",
                size=20,
            )
        },
        max_concurrent=1,
    )

    assert result.errors == []
    assert result.indexed[0].content_type == RUNTIME_MARKDOWN_CONTENT_TYPE
    async with db.scoped_session(search_service.session_maker) as session:
        preserved = await entity_repository.get_by_id(session, note.id)
        note_content = await original_get_by_entity_id(
            NoteContentRepository(project_id=project_id),
            session,
            note.id,
        )

    assert preserved is not None
    assert preserved.is_markdown
    assert note_content is not None
    assert note_content.db_version == 2
    assert note_content.markdown_content == "# Current note"


async def test_missing_note_content_fence_preserves_concurrent_bootstrap(
    monkeypatch,
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
) -> None:
    project_id = relation_repository.project_id
    assert project_id is not None
    now = datetime.now(tz=UTC)
    note_path = "notes/bootstrap.md"
    note = Entity(
        project_id=project_id,
        title="Bootstrap note",
        note_type="note",
        content_type=RUNTIME_MARKDOWN_CONTENT_TYPE,
        permalink="bootstrap-note",
        file_path=note_path,
        checksum="bootstrap-checksum",
        created_at=now,
        updated_at=now,
    )
    async with db.scoped_session(search_service.session_maker) as session:
        note = await entity_repository.add(session, note)

    original_get_by_id = entity_repository.get_by_id
    bootstrapped = False

    async def bootstrap_before_entity_lock(
        session: AsyncSession,
        entity_id: int,
        *,
        load_relations: bool = True,
        lock_for_update: bool = False,
    ) -> Entity | None:
        nonlocal bootstrapped
        if lock_for_update and not bootstrapped:
            await NoteContentRepository(project_id=project_id).create(
                session,
                {
                    "entity_id": note.id,
                    "markdown_content": "# Accepted during bootstrap",
                    "db_version": 1,
                    "db_checksum": "bootstrap-checksum",
                    "file_write_status": "synced",
                },
            )
            bootstrapped = True
        return await original_get_by_id(
            session,
            entity_id,
            load_relations=load_relations,
            lock_for_update=lock_for_update,
        )

    monkeypatch.setattr(entity_repository, "get_by_id", bootstrap_before_entity_lock)
    batch_indexer = BatchIndexer(
        project_id=project_id,
        app_config=app_config,
        entity_service=entity_service,
        entity_repository=entity_repository,
        observation_repository=entity_service.observation_repository,
        relation_repository=relation_repository,
        search_service=search_service,
        file_writer=StorageIndexFileWriter(storage=file_service),
        session_maker=search_service.session_maker,
    )

    result = await batch_indexer.index_files(
        {
            note_path: IndexInputFile(
                path=note_path,
                content_type=RUNTIME_RESOURCE_CONTENT_TYPE,
                content=b"stale resource bytes",
                size=20,
            )
        },
        max_concurrent=1,
    )

    assert result.errors == []
    assert result.indexed[0].content_type == RUNTIME_MARKDOWN_CONTENT_TYPE
    async with db.scoped_session(search_service.session_maker) as session:
        preserved = await original_get_by_id(session, note.id)
        note_content = await NoteContentRepository(project_id=project_id).get_by_entity_id(
            session,
            note.id,
        )

    assert preserved is not None
    assert preserved.is_markdown
    assert note_content is not None
    assert note_content.markdown_content == "# Accepted during bootstrap"


@pytest.mark.parametrize(
    "poison_path",
    [
        ".md",
        ".markdown",
        "..md",
        "...md",
        "assets/..markdown",
        "_phase7_import/.md",
        "_phase7_import/.MARKDOWN",
    ],
)
async def test_legacy_poison_without_note_content_converges_to_resource(
    poison_path: str,
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
) -> None:
    # Python 3.14 changed suffix handling for multiple leading dots. Exercise
    # resource convergence only when the canonical runtime classifier selects it.
    if runtime_file_path_is_markdown_note(poison_path):
        pytest.skip("This Python version classifies the multi-dot basename as Markdown")
    project_id = relation_repository.project_id
    assert project_id is not None
    now = datetime.now(tz=UTC)
    poison = Entity(
        project_id=project_id,
        title="Legacy poison",
        note_type="note",
        content_type=RUNTIME_MARKDOWN_CONTENT_TYPE,
        permalink="legacy-poison",
        file_path=poison_path,
        checksum="old-checksum",
        created_at=now,
        updated_at=now,
    )
    async with db.scoped_session(search_service.session_maker) as session:
        poison = await entity_repository.add(session, poison)

    batch_indexer = BatchIndexer(
        project_id=project_id,
        app_config=app_config,
        entity_service=entity_service,
        entity_repository=entity_repository,
        observation_repository=entity_service.observation_repository,
        relation_repository=relation_repository,
        search_service=search_service,
        file_writer=StorageIndexFileWriter(storage=file_service),
        session_maker=search_service.session_maker,
    )
    result = await batch_indexer.index_files(
        {
            poison_path: IndexInputFile(
                path=poison_path,
                content_type=RUNTIME_MARKDOWN_CONTENT_TYPE,
                content=b"legacy poison bytes",
                size=19,
            )
        },
        max_concurrent=1,
    )

    assert result.errors == []
    assert result.indexed[0].content_type == RUNTIME_RESOURCE_CONTENT_TYPE
    async with db.scoped_session(search_service.session_maker) as session:
        repaired = await entity_repository.get_by_id(session, poison.id)

    assert repaired is not None
    assert repaired.content_type == RUNTIME_RESOURCE_CONTENT_TYPE
    assert repaired.permalink is None

    # Repeated scans must settle after resource indexing, despite a Markdown MIME hint.
    assert repaired.checksum is not None
    detector = ChangeDetector(entity_repository, search_service.session_maker)
    for _ in range(2):
        report = await detector.detect_all_changes({poison_path: repaired})
        assert report.unchanged_files == [poison_path]
        assert report.modified_files == []
        assert report.new_files == []


@pytest.mark.parametrize("resource_type", ["text/plain", "application/pdf"])
async def test_mime_classified_markdown_suffix_resource_converges(
    resource_type: str,
    monkeypatch,
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
) -> None:
    """A provider-classified resource must settle even with an ordinary .md suffix."""
    path = "report.md"
    content = b"plain resource bytes"

    def resource_content_type(path: str) -> str:
        return resource_type

    monkeypatch.setattr(file_service, "content_type", resource_content_type)
    files = build_index_input_files(
        {path: IndexInputFile(path=path, content=content, size=len(content))},
        content_type_provider=file_service,
    )
    batch_indexer = BatchIndexer(
        project_id=relation_repository.project_id,
        app_config=app_config,
        entity_service=entity_service,
        entity_repository=entity_repository,
        observation_repository=entity_service.observation_repository,
        relation_repository=relation_repository,
        search_service=search_service,
        file_writer=StorageIndexFileWriter(storage=file_service),
        session_maker=search_service.session_maker,
    )
    result = await batch_indexer.index_files(files, max_concurrent=1)
    assert result.errors == []
    async with db.scoped_session(search_service.session_maker) as session:
        resource = await entity_repository.get_by_file_path(session, path)
    assert resource is not None
    assert resource.content_type == resource_type
    assert resource.permalink is None
    assert resource.checksum is not None

    detector = ChangeDetector(
        entity_repository, search_service.session_maker, content_type_provider=file_service
    )
    for _ in range(2):
        report = await detector.detect_all_changes({path: resource})
        assert report.unchanged_files == [path]
        assert report.new_files == []
        assert report.modified_files == []

        source = RepositoryIndexedFileChecksumSource(
            entity_repository=entity_repository,
            session_maker=search_service.session_maker,
            content_type_provider=file_service,
        )
        assert await source.load_indexed_file_checksums([path]) == {
            path: IndexedChecksums(resource.checksum)
        }
