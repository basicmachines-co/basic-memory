"""Tests for the portable loaded-file batch indexing runtime."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import AsyncIterator, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import basic_memory.indexing.note_content_batch_reconciliation as batch_reconciliation_module
from basic_memory.config import BasicMemoryConfig
from basic_memory.indexing.batch_indexer import BatchIndexer
from basic_memory.indexing.index_batch_runtime import (
    IndexBatchRuntime,
    build_default_index_batch_runtime,
    count_search_indexed_entities,
)
from basic_memory.indexing.models import (
    IndexedEntity,
    IndexFrontmatterWriteResult,
    IndexingBatchResult,
    IndexInputFile,
    RelationGenerationBatchResult,
    StorageIndexFileWriter,
)
from basic_memory.indexing.note_content_reconciliation import NoteContentReconciliationResult
from basic_memory.indexing.note_content_reconciler import NoteContentReconciler
from basic_memory.models import Entity
from basic_memory.repository import EntityRepository, ObservationRepository, RelationRepository
from basic_memory.services import EntityService


@dataclass(frozen=True, slots=True)
class FakeFileInfo:
    size: int
    checksum: str
    last_modified: datetime | None
    content: bytes | None
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class FixedReconcileFileReader:
    """Expose a rewritten file snapshot at the reconciliation boundary."""

    content: bytes
    last_modified: datetime | None

    async def get_file(self, path: str) -> FakeFileInfo:
        return FakeFileInfo(
            size=len(self.content),
            checksum=f"reread-{path}",
            last_modified=self.last_modified,
            content=self.content,
        )


class PathContentTypeProvider:
    def content_type(self, path: str) -> str:
        if path.endswith(".md"):
            return "text/markdown"
        return "application/octet-stream"


class RecordingSearchWriter:
    async def index_entity_data(self, entity: Entity, content: str | None = None) -> None:
        pass


class RecordingFrontmatterStorage:
    async def update_frontmatter_with_result(
        self,
        path: str,
        updates: dict[str, object],
    ) -> IndexFrontmatterWriteResult:
        raise AssertionError("construction test should not write frontmatter")


@dataclass(frozen=True, slots=True)
class FakeEntity:
    id: int


@dataclass(slots=True)
class RecordingBatchIndexer:
    result: IndexingBatchResult
    calls: list[dict[str, IndexInputFile]] = field(default_factory=list)
    max_concurrent: int | None = None
    parse_max_concurrent: int | None = None
    metadata_update_max_concurrent: int | None = None
    published_generation_by_entity_id: dict[int, int] | None = None
    publish_max_concurrent: int | None = None
    index_search: bool | None = None
    refreshed_unpublished_paths: list[str] | None = None
    deferred_observation_paths: list[str] | None = None

    async def index_files(
        self,
        files: Mapping[str, IndexInputFile],
        *,
        max_concurrent: int,
        parse_max_concurrent: int | None = None,
        metadata_update_max_concurrent: int | None = None,
        index_search: bool = True,
    ) -> IndexingBatchResult:
        self.calls.append(dict(files))
        self.max_concurrent = max_concurrent
        self.parse_max_concurrent = parse_max_concurrent
        self.metadata_update_max_concurrent = metadata_update_max_concurrent
        self.index_search = index_search
        return self.result

    async def refresh_unpublished_search(
        self,
        indexed_entities: list[IndexedEntity],
        *,
        max_concurrent: int,
    ) -> tuple[dict[str, IndexedEntity], dict[str, str]]:
        self.refreshed_unpublished_paths = [indexed.path for indexed in indexed_entities]
        return {}, {}

    async def store_deferred_observations(
        self,
        indexed_entities: list[IndexedEntity],
        *,
        claimed_entity_ids: Collection[int],
        max_concurrent: int,
    ) -> dict[str, str]:
        self.deferred_observation_paths = [
            indexed.path
            for indexed in indexed_entities
            if indexed.entity_id not in claimed_entity_ids
        ]
        return {}

    async def publish_relation_generations(
        self,
        indexed_entities: list[IndexedEntity],
        *,
        generation_by_entity_id: Mapping[int, int],
        max_concurrent: int,
    ) -> RelationGenerationBatchResult:
        assert indexed_entities is self.result.indexed
        self.published_generation_by_entity_id = dict(generation_by_entity_id)
        self.publish_max_concurrent = max_concurrent
        return RelationGenerationBatchResult(
            relations_resolved=2,
            relations_unresolved=3,
        )


@dataclass(slots=True)
class FakeEntityRepository:
    entities: list[FakeEntity]
    loaded_ids: list[int] = field(default_factory=list)

    async def find_by_ids(
        self,
        session: AsyncSession,
        ids: list[int],
    ) -> list[FakeEntity]:
        assert session is not None
        self.loaded_ids = ids
        return self.entities


@dataclass(slots=True)
class RecordingNoteContentReconciler:
    calls: list[tuple[FakeEntity, str, datetime | None, str]] = field(default_factory=list)
    failing_entity_ids: set[int] = field(default_factory=set)

    async def reconcile(
        self,
        *,
        entity: FakeEntity,
        markdown_content: str,
        observed_at: datetime | None,
        source: str,
    ) -> NoteContentReconciliationResult:
        self.calls.append((entity, markdown_content, observed_at, source))
        if entity.id in self.failing_entity_ids:
            raise RuntimeError(f"note_content failed for {entity.id}")
        return NoteContentReconciliationResult.current(5)


def recording_indexed_note_content_timestamps(
    indexed: IndexedEntity,
    file_info: FakeFileInfo | None,
) -> datetime | None:
    """Test stand-in for the injected IndexedNoteContentObservedAt callable."""
    _ = indexed
    assert file_info is not None
    return file_info.last_modified


@pytest.mark.asyncio
async def test_index_batch_runtime_indexes_loaded_files_and_reconciles_note_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_at = datetime(2026, 6, 19, 12, 0, tzinfo=UTC)
    created_at = datetime(2026, 1, 5, 9, 30, tzinfo=UTC)
    session = cast(AsyncSession, object())
    session_maker = cast(async_sessionmaker[AsyncSession], object())
    repository = FakeEntityRepository(entities=[FakeEntity(id=10), FakeEntity(id=20)])
    reconciler = RecordingNoteContentReconciler(failing_entity_ids={20})
    batch_indexer = RecordingBatchIndexer(
        result=IndexingBatchResult(
            indexed=[
                IndexedEntity(
                    indexed_bytes=0,
                    path="ok.md",
                    entity_id=10,
                    permalink="ok",
                    checksum="etag-ok",
                    content_type="text/markdown",
                    markdown_content="# OK\n",
                ),
                IndexedEntity(
                    indexed_bytes=0,
                    path="bad.md",
                    entity_id=20,
                    permalink="bad",
                    checksum="etag-bad",
                    content_type="text/markdown",
                    markdown_content="# Bad\n",
                ),
                IndexedEntity(
                    indexed_bytes=0,
                    path="image.png",
                    entity_id=30,
                    permalink=None,
                    checksum="etag-image",
                    content_type="application/octet-stream",
                    markdown_content=None,
                ),
            ],
            errors=[("preexisting.md", "parse failed")],
            search_indexed=3,
        )
    )

    @asynccontextmanager
    async def fake_scoped_session(
        scoped_session_maker: async_sessionmaker[AsyncSession],
    ) -> AsyncIterator[AsyncSession]:
        assert scoped_session_maker is session_maker
        yield session

    monkeypatch.setattr(
        batch_reconciliation_module.db,
        "scoped_session",
        fake_scoped_session,
    )

    runtime = IndexBatchRuntime(
        batch_indexer=batch_indexer,
        content_type_provider=PathContentTypeProvider(),
        entity_repository=repository,
        session_maker=session_maker,
        note_content_reconciler=reconciler,
        timestamp_provider=recording_indexed_note_content_timestamps,
    )
    files = {
        "ok.md": FakeFileInfo(
            size=5,
            checksum="etag-ok",
            last_modified=observed_at,
            content=b"# OK\n",
            created_at=created_at,
        ),
        "bad.md": FakeFileInfo(
            size=6,
            checksum="etag-bad",
            last_modified=observed_at,
            content=b"# Bad\n",
        ),
        "image.png": FakeFileInfo(
            size=3,
            checksum="etag-image",
            last_modified=None,
            content=b"png",
        ),
    }

    result = await runtime.index_loaded_files(
        files,
        max_concurrent=4,
        parse_max_concurrent=2,
        metadata_update_max_concurrent=1,
    )

    assert batch_indexer.max_concurrent == 4
    assert batch_indexer.parse_max_concurrent == 2
    assert batch_indexer.metadata_update_max_concurrent == 1
    assert batch_indexer.calls[0]["ok.md"] == IndexInputFile(
        path="ok.md",
        size=5,
        checksum="etag-ok",
        content_type="text/markdown",
        last_modified=observed_at,
        # The loader's creation time reaches the indexer, so a new note without a
        # frontmatter `created` keeps it instead of the index-run time (#1772).
        created_at=created_at,
        content=b"# OK\n",
    )
    assert batch_indexer.calls[0]["image.png"].content_type == "application/octet-stream"
    assert repository.loaded_ids == [10, 20]
    assert reconciler.calls[0] == (FakeEntity(id=10), "# OK\n", observed_at, "index")
    assert batch_indexer.published_generation_by_entity_id == {10: 5}
    assert batch_indexer.publish_max_concurrent == 1
    assert result.errors == [
        ("preexisting.md", "parse failed"),
        ("bad.md", "note_content failed for 20"),
    ]
    assert result.relations_resolved == 2
    assert result.relations_unresolved == 3
    assert result.search_indexed == 2


@pytest.mark.asyncio
async def test_rewrite_between_scan_and_reconcile_publishes_no_stale_relations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh content claim never stamps relations parsed from older scan bytes."""
    observed_at = datetime(2026, 6, 19, 12, 0, tzinfo=UTC)
    session = cast(AsyncSession, object())
    session_maker = cast(async_sessionmaker[AsyncSession], object())
    repository = FakeEntityRepository(entities=[FakeEntity(id=10)])
    reconciler = RecordingNoteContentReconciler()
    batch_indexer = RecordingBatchIndexer(
        result=IndexingBatchResult(
            indexed=[
                IndexedEntity(
                    indexed_bytes=0,
                    path="rewritten.md",
                    entity_id=10,
                    permalink="rewritten",
                    checksum="scan-checksum",
                    content_type="text/markdown",
                    markdown_content="# Scan snapshot\n- links_to [[Old Target]]\n",
                )
            ]
        )
    )

    @asynccontextmanager
    async def fake_scoped_session(
        scoped_session_maker: async_sessionmaker[AsyncSession],
    ) -> AsyncIterator[AsyncSession]:
        assert scoped_session_maker is session_maker
        yield session

    monkeypatch.setattr(batch_reconciliation_module.db, "scoped_session", fake_scoped_session)
    rewritten_content = b"# Rewritten snapshot\n- links_to [[New Target]]\n"
    runtime = IndexBatchRuntime(
        batch_indexer=batch_indexer,
        content_type_provider=PathContentTypeProvider(),
        entity_repository=repository,
        session_maker=session_maker,
        note_content_reconciler=reconciler,
        timestamp_provider=recording_indexed_note_content_timestamps,
        file_reader=FixedReconcileFileReader(rewritten_content, observed_at),
    )

    await runtime.index_loaded_files(
        {
            "rewritten.md": FakeFileInfo(
                size=1,
                checksum="scan-checksum",
                last_modified=observed_at,
                content=b"scan bytes are already parsed by the fake indexer",
            )
        },
        max_concurrent=1,
    )

    assert reconciler.calls == [
        (FakeEntity(id=10), rewritten_content.decode(), observed_at, "index")
    ]
    assert batch_indexer.published_generation_by_entity_id == {}


def test_count_search_indexed_entities_uses_markdown_content_presence() -> None:
    assert (
        count_search_indexed_entities(
            [
                IndexedEntity(
                    indexed_bytes=0,
                    path="note.md",
                    entity_id=1,
                    permalink="note",
                    checksum="etag-note",
                    markdown_content="# Note\n",
                ),
                IndexedEntity(
                    indexed_bytes=0,
                    path="image.png",
                    entity_id=2,
                    permalink=None,
                    checksum="etag-image",
                    markdown_content=None,
                ),
            ]
        )
        == 1
    )


def test_build_default_index_batch_runtime_composes_repository_backed_stack() -> None:
    app_config = cast(BasicMemoryConfig, object())
    entity_service = cast(EntityService, object())
    entity_repository = cast(EntityRepository, object())
    observation_repository = cast(ObservationRepository, object())
    relation_repository = cast(RelationRepository, object())
    search_writer = RecordingSearchWriter()
    storage = RecordingFrontmatterStorage()
    content_type_provider = PathContentTypeProvider()
    session_maker = cast(async_sessionmaker[AsyncSession], object())

    runtime = build_default_index_batch_runtime(
        project_id=42,
        app_config=app_config,
        entity_service=entity_service,
        entity_repository=entity_repository,
        observation_repository=observation_repository,
        relation_repository=relation_repository,
        search_writer=search_writer,
        frontmatter_storage=storage,
        content_type_provider=content_type_provider,
        session_maker=session_maker,
    )

    assert isinstance(runtime, IndexBatchRuntime)
    assert isinstance(runtime.note_content_reconciler, NoteContentReconciler)
    assert runtime.content_type_provider is content_type_provider
    assert runtime.entity_repository is entity_repository
    assert runtime.session_maker is session_maker

    batch_indexer = runtime.batch_indexer
    assert isinstance(batch_indexer, BatchIndexer)
    assert batch_indexer.app_config is app_config
    assert batch_indexer.entity_service is entity_service
    assert batch_indexer.entity_repository is entity_repository
    assert batch_indexer.observation_repository is observation_repository
    assert batch_indexer.relation_repository is relation_repository
    assert batch_indexer.session_maker is session_maker
    # Regression: the batch/scan path must pass the search writer straight through
    # (no markdown-only filter) so non-markdown entities get search-indexed the same
    # way the incremental watcher path does. Wrapping it here dropped images/PDFs/etc.
    # from the search index on full/startup project scans.
    assert batch_indexer.search_service is search_writer
    assert isinstance(batch_indexer.file_writer, StorageIndexFileWriter)
    assert batch_indexer.file_writer.storage is storage


class _NonMarkdownEntity:
    """Minimal entity stand-in that reports as a non-markdown (regular) file."""

    id = 30
    is_markdown = False


@pytest.mark.asyncio
async def test_build_default_index_batch_runtime_search_indexes_non_markdown_entities() -> None:
    """Regression: the batch/scan search writer must not filter out non-markdown entities.

    The project-scan path previously wrapped the writer in a markdown-only filter, so
    full/startup scans never search-indexed images/PDFs/other files even though the
    incremental watcher path did. The composed writer must forward non-markdown entities.
    """

    @dataclass(slots=True)
    class RecordingWriter:
        indexed: list[int] = field(default_factory=list)

        async def index_entity_data(self, entity: Entity, content: str | None = None) -> None:
            self.indexed.append(entity.id)

    search_writer = RecordingWriter()
    runtime = build_default_index_batch_runtime(
        project_id=42,
        app_config=cast(BasicMemoryConfig, object()),
        entity_service=cast(EntityService, object()),
        entity_repository=cast(EntityRepository, object()),
        observation_repository=cast(ObservationRepository, object()),
        relation_repository=cast(RelationRepository, object()),
        search_writer=search_writer,
        frontmatter_storage=RecordingFrontmatterStorage(),
        content_type_provider=PathContentTypeProvider(),
        session_maker=cast(async_sessionmaker[AsyncSession], object()),
    )

    # batch_indexer is typed as the IndexInputBatchExecutor protocol (no writer
    # attribute); reach the concrete BatchIndexer to exercise its composed writer.
    await cast(BatchIndexer, runtime.batch_indexer).search_service.index_entity_data(
        cast(Entity, _NonMarkdownEntity())
    )

    assert search_writer.indexed == [30]
