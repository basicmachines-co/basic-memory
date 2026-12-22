"""Tests for the reusable batch indexing executor."""

from __future__ import annotations

import asyncio
import hashlib
from typing import override
from dataclasses import dataclass
from datetime import UTC, datetime
import os
import re
from pathlib import Path
from textwrap import dedent
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import event, text

from basic_memory import db
from basic_memory.file_utils import remove_frontmatter
from basic_memory.index.local_dependencies import build_local_markdown_file_indexer
from basic_memory.indexing.batch_indexer import BatchIndexer
from basic_memory.indexing.change_detector import ChangeDetector
from basic_memory.indexing.change_planning import plan_file_changes
from basic_memory.indexing.file_index_checking import RepositoryIndexedFileChecksumSource
from basic_memory.indexing.file_index_planning import (
    FileIndexDecisionStatus,
    FileIndexTarget,
    plan_file_index_target_from_observed,
)
from basic_memory.indexing.models import (
    IndexingBatchResult,
    IndexInputFile,
    RelationGenerationBatchResult,
    StorageIndexFileWriter,
)
from basic_memory.indexing.note_content_reconciler import NoteContentReconciler
from basic_memory.repository import NoteContentRepository
from basic_memory.repository.semantic_errors import SemanticDependenciesMissingError
from basic_memory.schemas import Entity as EntitySchema
from basic_memory.schemas.search import SearchItemType, SearchQuery
from basic_memory.services.file_service import FileService, StoredFile
from basic_memory.services.exceptions import SyncFatalError
from basic_memory.utils import FilePath


async def _create_file(path: Path, content: str | bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content)


async def _load_input(file_service, path: str) -> IndexInputFile:
    metadata = await file_service.get_file_metadata(path)
    return IndexInputFile(
        path=path,
        size=metadata.size,
        checksum=await file_service.compute_checksum(path),
        content_type=file_service.content_type(path),
        last_modified=metadata.modified_at,
        created_at=metadata.created_at,
        content=await file_service.read_file_bytes(path),
    )


def _make_batch_indexer(
    app_config, entity_service, entity_repository, relation_repository, search_service, file_service
) -> BatchIndexer:
    return BatchIndexer(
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


async def _claim_and_publish_relations(
    batch_indexer: BatchIndexer,
    result: IndexingBatchResult,
    *,
    entity_repository,
    relation_repository,
    session_maker,
    max_concurrent: int,
) -> RelationGenerationBatchResult:
    """Exercise the post-index generation claim and relation publication boundary."""
    markdown_entities = [
        indexed for indexed in result.indexed if indexed.markdown_content is not None
    ]
    async with db.scoped_session(session_maker) as session:
        entities = await entity_repository.find_by_ids(
            session,
            [indexed.entity_id for indexed in markdown_entities],
        )
    entity_by_id = {entity.id: entity for entity in entities}
    reconciler = NoteContentReconciler(
        note_content_repository=NoteContentRepository(
            project_id=relation_repository.project_id,
        ),
        session_maker=session_maker,
    )
    generation_by_entity_id: dict[int, int] = {}
    for indexed in markdown_entities:
        reconciliation = await reconciler.reconcile(
            entity=entity_by_id[indexed.entity_id],
            markdown_content=indexed.markdown_content or "",
            observed_at=datetime.now(tz=UTC),
            source="test",
        )
        assert reconciliation.generation is not None
        generation_by_entity_id[indexed.entity_id] = reconciliation.generation

    publication = await batch_indexer.publish_relation_generations(
        result.indexed,
        generation_by_entity_id=generation_by_entity_id,
        max_concurrent=max_concurrent,
    )
    result.errors.extend(publication.errors)
    result.relations_resolved = publication.relations_resolved
    result.relations_unresolved = publication.relations_unresolved
    return publication


@pytest.mark.asyncio
async def test_batch_indexer_parses_markdown_with_parallel_path(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
):
    path_one = "notes/one.md"
    path_two = "notes/two.md"
    await _create_file(
        project_config.home / path_one,
        dedent(
            """
            ---
            title: One
            type: note
            ---
            # One
            """
        ).strip(),
    )
    await _create_file(
        project_config.home / path_two,
        dedent(
            """
            ---
            title: Two
            type: note
            ---
            # Two
            """
        ).strip(),
    )

    files = {
        path_one: await _load_input(file_service, path_one),
        path_two: await _load_input(file_service, path_two),
    }
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )

    original_parse = entity_service.entity_parser.parse_markdown_content
    in_flight = 0
    max_in_flight = 0

    async def spy_parse(*args, **kwargs):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.05)
        try:
            return await original_parse(*args, **kwargs)
        finally:
            in_flight -= 1

    entity_service.entity_parser.parse_markdown_content = spy_parse
    try:
        result = await batch_indexer.index_files(
            files,
            max_concurrent=2,
            parse_max_concurrent=2,
        )
    finally:
        entity_service.entity_parser.parse_markdown_content = original_parse

    assert max_in_flight >= 2
    assert len(result.indexed) == 2
    assert result.errors == []


@pytest.mark.asyncio
async def test_batch_indexer_honors_explicit_search_refresh_concurrency(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
    monkeypatch,
):
    paths = ("notes/one.md", "notes/two.md")
    for path in paths:
        await _create_file(project_config.home / path, f"# {Path(path).stem}\n")

    files = {path: await _load_input(file_service, path) for path in paths}
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )
    original_index_entity_data = search_service.index_entity_data
    in_flight = 0
    max_in_flight = 0

    async def spy_index_entity_data(*args, **kwargs):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.05)
        try:
            return await original_index_entity_data(*args, **kwargs)
        finally:
            in_flight -= 1

    monkeypatch.setattr(search_service, "index_entity_data", spy_index_entity_data)

    result = await batch_indexer.index_files(
        files,
        max_concurrent=2,
        parse_max_concurrent=2,
        metadata_update_max_concurrent=1,
    )

    assert result.errors == []
    assert len(result.indexed) == 2
    assert max_in_flight == 1


@pytest.mark.asyncio
async def test_batch_indexer_creates_entities_with_real_db_session(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
):
    path_one = "notes/alpha.md"
    path_two = "notes/beta.md"
    await _create_file(
        project_config.home / path_one,
        dedent(
            """
            ---
            title: Alpha
            type: note
            ---
            # Alpha
            """
        ).strip(),
    )
    await _create_file(
        project_config.home / path_two,
        dedent(
            """
            ---
            title: Beta
            type: note
            ---
            # Beta
            """
        ).strip(),
    )

    files = {
        path_one: await _load_input(file_service, path_one),
        path_two: await _load_input(file_service, path_two),
    }
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )

    result = await batch_indexer.index_files(
        files,
        max_concurrent=2,
        parse_max_concurrent=2,
    )

    assert len(result.indexed) == 2
    assert result.errors == []

    async with db.scoped_session(search_service.session_maker) as session:
        alpha = await entity_repository.get_by_file_path(session, path_one)
        beta = await entity_repository.get_by_file_path(session, path_two)

    assert alpha is not None
    assert alpha.title == "Alpha"
    assert beta is not None
    assert beta.title == "Beta"


@pytest.mark.asyncio
async def test_batch_indexer_preserves_markdown_semantic_timestamps_on_reindex(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
):
    path = "notes/canonical-timestamps.md"
    absolute_path = project_config.home / path
    canonical_created = datetime(2024, 1, 15, 10, 30, tzinfo=UTC)
    canonical_modified = datetime.fromisoformat("2024-01-16T11:45:00+05:30")
    frontmatter = dedent(
        """
        ---
        title: Canonical Timestamps
        type: note
        created: 2024-01-15T10:30:00Z
        modified: 2024-01-16T11:45:00+05:30
        ---
        """
    ).lstrip()
    await _create_file(absolute_path, f"{frontmatter}First body\n")
    os.utime(absolute_path, (1_730_000_000, 1_730_000_000))

    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )
    first_input = await _load_input(file_service, path)
    first_result = await batch_indexer.index_files({path: first_input}, max_concurrent=1)

    assert first_result.errors == []
    async with db.scoped_session(search_service.session_maker) as session:
        entity = await entity_repository.get_by_file_path(session, path)

    assert entity is not None
    assert first_input.last_modified is not None
    assert entity.created_at == canonical_created
    assert entity.updated_at == canonical_modified
    assert entity.mtime == first_input.last_modified.timestamp()

    await _create_file(absolute_path, f"{frontmatter}Second body\n")
    os.utime(absolute_path, (1_740_000_000, 1_740_000_000))
    second_input = await _load_input(file_service, path)
    second_result = await batch_indexer.index_files({path: second_input}, max_concurrent=1)

    assert second_result.errors == []
    async with db.scoped_session(search_service.session_maker) as session:
        reindexed = await entity_repository.get_by_file_path(session, path)

    assert reindexed is not None
    assert second_input.last_modified is not None
    assert reindexed.created_at == canonical_created
    assert reindexed.updated_at == canonical_modified
    assert reindexed.mtime == second_input.last_modified.timestamp()
    assert reindexed.mtime != entity.mtime

    included = await search_service.search(
        SearchQuery(
            after_date="2024-01-16T06:00:00Z",
            entity_types=[SearchItemType.ENTITY],
        )
    )
    excluded = await search_service.search(
        SearchQuery(
            after_date="2024-01-16T06:30:00Z",
            entity_types=[SearchItemType.ENTITY],
        )
    )

    assert [row.file_path for row in included] == [path]
    assert included[0].updated_at == canonical_modified
    assert excluded == []


@pytest.mark.asyncio
async def test_batch_indexer_keeps_created_at_when_a_rewrite_moves_the_file_ctime(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
):
    """Reindexing a rewritten note keeps its creation time (#1716).

    Without a frontmatter `created`, the parser falls back to the file's ctime,
    which every atomic rewrite moves. Only a declared `created` may change it.
    """
    path = "notes/undeclared-created.md"
    absolute_path = project_config.home / path
    frontmatter = "---\ntitle: Undeclared Created\ntype: note\n---\n"
    first_ctime = datetime(2024, 3, 1, 9, 0, tzinfo=UTC)
    rewrite_ctime = datetime(2025, 6, 1, 9, 0, tzinfo=UTC)
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )

    await _create_file(absolute_path, f"{frontmatter}First body\n")
    first_input = await _load_input(file_service, path)
    first_input.created_at = first_ctime
    assert (await batch_indexer.index_files({path: first_input}, max_concurrent=1)).errors == []

    await _create_file(absolute_path, f"{frontmatter}Second body\n")
    rewrite_input = await _load_input(file_service, path)
    rewrite_input.created_at = rewrite_ctime
    assert (await batch_indexer.index_files({path: rewrite_input}, max_concurrent=1)).errors == []

    async with db.scoped_session(search_service.session_maker) as session:
        rewritten = await entity_repository.get_by_file_path(session, path)
    assert rewritten is not None
    assert rewritten.created_at == first_ctime

    # The author's declared creation time is the one value allowed to move it.
    await _create_file(
        absolute_path,
        "---\ntitle: Undeclared Created\ntype: note\ncreated: 2023-01-02T03:04:05Z\n---\n"
        "Third body\n",
    )
    declared_input = await _load_input(file_service, path)
    declared_input.created_at = rewrite_ctime
    assert (await batch_indexer.index_files({path: declared_input}, max_concurrent=1)).errors == []

    async with db.scoped_session(search_service.session_maker) as session:
        declared = await entity_repository.get_by_file_path(session, path)
    assert declared is not None
    assert declared.created_at == datetime(2023, 1, 2, 3, 4, 5, tzinfo=UTC)


@pytest.mark.asyncio
async def test_batch_indexer_returns_original_markdown_content_when_no_frontmatter_rewrite(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
):
    path = "notes/original.md"
    original_content = dedent(
        """
        ---
        title: Original
        type: note
        ---
        # Original
        """
    ).strip()
    await _create_file(project_config.home / path, original_content)

    files = {path: await _load_input(file_service, path)}
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )

    result = await batch_indexer.index_files(
        files,
        max_concurrent=1,
        parse_max_concurrent=1,
    )

    # Trigger: Windows persists CRLF for text writes even when the test literal uses LF.
    # Why: this assertion cares about "no rewrite happened", not about forcing one newline
    #      convention across platforms.
    # Outcome: compare against the exact markdown text stored on disk for this file.
    persisted_content = (project_config.home / path).read_bytes().decode("utf-8")

    assert result.errors == []
    assert len(result.indexed) == 1
    assert result.indexed[0].markdown_content == persisted_content


@pytest.mark.asyncio
async def test_batch_indexer_indexes_non_markdown_files(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
    monkeypatch,
):
    pdf_path = "assets/doc.pdf"
    image_path = "assets/image.png"
    await _create_file(project_config.home / pdf_path, b"%PDF-1.4 test")
    await _create_file(project_config.home / image_path, b"\x89PNG\r\n\x1a\nrest")

    files = {
        pdf_path: await _load_input(file_service, pdf_path),
        image_path: await _load_input(file_service, image_path),
    }
    resolve_permalink = AsyncMock(
        side_effect=AssertionError("non-Markdown files must not resolve permalinks")
    )
    monkeypatch.setattr(entity_service, "resolve_permalink", resolve_permalink)
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )

    result = await batch_indexer.index_files(
        files,
        max_concurrent=2,
        parse_max_concurrent=2,
    )

    assert {indexed.path for indexed in result.indexed} == {pdf_path, image_path}
    assert all(indexed.markdown_content is None for indexed in result.indexed)

    async with db.scoped_session(search_service.session_maker) as session:
        pdf_entity = await entity_repository.get_by_file_path(session, pdf_path)
        image_entity = await entity_repository.get_by_file_path(session, image_path)
    assert pdf_entity is not None
    assert pdf_entity.content_type == "application/pdf"
    assert pdf_entity.permalink is None
    assert image_entity is not None
    assert image_entity.content_type == "image/png"
    assert image_entity.permalink is None
    resolve_permalink.assert_not_awaited()


@pytest.mark.asyncio
async def test_batch_indexer_resolves_relations_and_refreshes_search(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    search_repository,
    file_service,
    project_config,
):
    source_path = "notes/source.md"
    target_path = "notes/target.md"
    await _create_file(
        project_config.home / source_path,
        dedent(
            """
            ---
            title: Source
            type: note
            ---
            # Source

            - depends_on [[Target]]
            """
        ).strip(),
    )
    await _create_file(
        project_config.home / target_path,
        dedent(
            """
            ---
            title: Target
            type: note
            ---
            # Target
            """
        ).strip(),
    )

    files = {
        source_path: await _load_input(file_service, source_path),
        target_path: await _load_input(file_service, target_path),
    }
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )

    result = await batch_indexer.index_files(
        files,
        max_concurrent=2,
        parse_max_concurrent=2,
    )
    async with db.scoped_session(search_service.session_maker) as session:
        source_before_claim = await entity_repository.get_by_file_path(session, source_path)
    assert source_before_claim is not None
    assert source_before_claim.outgoing_relations == []
    indexed_source = next(indexed for indexed in result.indexed if indexed.path == source_path)
    assert [
        (relation.relation_type, relation.target_name) for relation in indexed_source.relations
    ] == [("depends_on", "Target")]
    await _claim_and_publish_relations(
        batch_indexer,
        result,
        entity_repository=entity_repository,
        relation_repository=relation_repository,
        session_maker=search_service.session_maker,
        max_concurrent=2,
    )

    async with db.scoped_session(search_service.session_maker) as session:
        source = await entity_repository.get_by_file_path(session, source_path)
        target = await entity_repository.get_by_file_path(session, target_path)
    assert source is not None
    assert target is not None
    assert len(source.outgoing_relations) == 1
    assert source.outgoing_relations[0].to_id == target.id
    assert result.relations_unresolved == 0
    assert result.search_indexed == 2

    relation_rows = await search_repository.execute_query(
        text(
            "SELECT COUNT(*) FROM search_index "
            "WHERE entity_id = :entity_id AND type = 'relation' AND to_id IS NOT NULL"
        ),
        {"entity_id": source.id},
    )
    assert relation_rows.scalar_one() == 1


@pytest.mark.asyncio
async def test_index_files_can_defer_search_to_the_batch_runtime(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
):
    source_path = "notes/source.md"
    await _create_file(project_config.home / source_path, "# Source\n\nBody.\n")
    files = {source_path: await _load_input(file_service, source_path)}
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )
    search_refresh = AsyncMock(wraps=search_service.index_entity_data)

    with patch.object(search_service, "index_entity_data", new=search_refresh):
        result = await batch_indexer.index_files(
            files,
            max_concurrent=1,
            index_search=False,
        )

    search_refresh.assert_not_awaited()
    assert [indexed.path for indexed in result.indexed] == [source_path]
    assert result.indexed[0].refresh_search is True
    assert result.search_indexed == 1


@pytest.mark.asyncio
async def test_relation_publication_projects_search_once_and_retires_pending_markers(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    search_repository,
    file_service,
    project_config,
):
    source_path = "notes/source.md"
    target_path = "notes/target.md"
    await _create_file(
        project_config.home / source_path,
        "---\ntitle: Source\n---\n# Source\n\n- depends_on [[Target]]\n",
    )
    await _create_file(
        project_config.home / target_path,
        "---\ntitle: Target\n---\n# Target\n",
    )
    files = {
        source_path: await _load_input(file_service, source_path),
        target_path: await _load_input(file_service, target_path),
    }
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )
    result = await batch_indexer.index_files(
        files,
        max_concurrent=2,
        index_search=False,
    )
    search_refresh = AsyncMock(wraps=search_service.index_entity_data)
    with patch.object(search_service, "index_entity_data", new=search_refresh):
        publication = await _claim_and_publish_relations(
            batch_indexer,
            result,
            entity_repository=entity_repository,
            relation_repository=relation_repository,
            session_maker=search_service.session_maker,
            max_concurrent=2,
        )

    # One projection per published markdown note; resolution's pending marker is
    # retired by the generation-guarded refresh instead of a second refresh pass.
    assert search_refresh.await_count == 2
    assert publication.refreshed_entity_ids == frozenset(
        indexed.entity_id for indexed in result.indexed
    )
    async with db.scoped_session(search_service.session_maker) as session:
        source = await entity_repository.get_by_file_path(session, source_path)
        target = await entity_repository.get_by_file_path(session, target_path)
        assert source is not None and target is not None
        source_id, target_id = source.id, target.id
        pending_markers = await relation_repository.list_pending_search_refreshes(
            session,
            entity_ids=[source_id],
        )
    assert len(pending_markers) == 0
    relation_rows = await search_repository.execute_query(
        text(
            "SELECT COUNT(*) FROM search_index "
            "WHERE entity_id = :entity_id AND type = 'relation' AND to_id = :to_id"
        ),
        {"entity_id": source_id, "to_id": target_id},
    )
    assert relation_rows.scalar_one() == 1


# The link-identity snapshot is the only statement that selects exactly these columns.
LINK_IDENTITY_SNAPSHOT = re.compile(
    r"SELECT entity\.id, entity\.external_id, entity\.title, entity\.permalink, "
    r"entity\.file_path\s+FROM entity\b"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("note_count", [3, 12])
async def test_batch_indexer_loads_one_link_snapshot_per_batch(
    note_count,
    app_config,
    engine_factory,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
):
    """A batch resolves every note's links against one identity snapshot (#2256).

    Resolving note by note reloaded every project note once per indexed note, so a
    30K-note import read the entity table about 30K times.
    """
    engine, _ = engine_factory
    files: dict[str, IndexInputFile] = {}
    for index in range(note_count):
        path = f"notes/note-{index:02d}.md"
        await _create_file(
            project_config.home / path,
            dedent(
                f"""
                ---
                title: Note {index:02d}
                type: note
                ---
                # Note {index:02d}

                - links_to [[Note {(index + 1) % note_count:02d}]]
                - links_to [[Missing {index:02d}]]
                """
            ).strip(),
        )
        files[path] = await _load_input(file_service, path)

    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )
    result = await batch_indexer.index_files(files, max_concurrent=4)

    snapshot_loads = 0

    def count_snapshot_load(_conn, _cursor, statement: str, *_: object) -> None:
        nonlocal snapshot_loads
        if LINK_IDENTITY_SNAPSHOT.search(" ".join(statement.split())):
            snapshot_loads += 1

    event.listen(engine.sync_engine, "before_cursor_execute", count_snapshot_load)
    try:
        publication = await _claim_and_publish_relations(
            batch_indexer,
            result,
            entity_repository=entity_repository,
            relation_repository=relation_repository,
            session_maker=search_service.session_maker,
            max_concurrent=4,
        )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", count_snapshot_load)

    assert snapshot_loads == 1
    # Each note's link to its neighbour resolves; each link to a missing note stays open.
    assert publication.errors == ()
    assert publication.relations_resolved == note_count
    assert publication.relations_unresolved == note_count


@pytest.mark.asyncio
async def test_batch_indexer_drops_path_links_that_climb_out_of_the_project(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
):
    """A Markdown link past the project root is prose, not an unresolved relation (#1634)."""
    source_path = "links/sub/source.md"
    await _create_file(
        project_config.home / source_path,
        "# Source\n\n[outside](../../../../outside.md) and [inside](../../Inside.md)\n",
    )
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )

    result = await batch_indexer.index_files(
        {source_path: await _load_input(file_service, source_path)},
        max_concurrent=1,
        parse_max_concurrent=1,
    )

    indexed_source = next(indexed for indexed in result.indexed if indexed.path == source_path)
    assert [relation.target_name for relation in indexed_source.relations] == ["../../Inside.md"]


@pytest.mark.asyncio
async def test_batch_indexer_keeps_file_indexed_when_semantic_dependencies_are_missing(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
    monkeypatch,
):
    path = "notes/semantic.md"
    await _create_file(
        project_config.home / path,
        dedent(
            """
            ---
            title: Semantic
            type: note
            ---
            # Semantic
            """
        ).strip(),
    )

    missing_semantic_dependencies = SemanticDependenciesMissingError(
        "semantic dependencies unavailable"
    )
    index_entity_data = AsyncMock(side_effect=missing_semantic_dependencies)
    monkeypatch.setattr(search_service, "index_entity_data", index_entity_data)
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )

    result = await batch_indexer.index_files(
        {path: await _load_input(file_service, path)},
        max_concurrent=1,
        parse_max_concurrent=1,
    )

    assert result.errors == []
    assert len(result.indexed) == 1
    assert result.indexed[0].path == path
    async with db.scoped_session(search_service.session_maker) as session:
        entity = await entity_repository.get_by_file_path(session, path)
    assert entity is not None
    assert entity.checksum == result.indexed[0].checksum
    index_entity_data.assert_awaited_once()


@pytest.mark.asyncio
async def test_batch_indexer_assigns_unique_permalinks_for_batch_local_conflicts(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
):
    path_one = "notes/basic memory bug.md"
    path_two = "notes/basic-memory-bug.md"
    await _create_file(
        project_config.home / path_one,
        dedent(
            """
            ---
            title: Basic Memory Bug
            type: note
            ---
            # Basic Memory Bug
            """
        ).strip(),
    )
    await _create_file(
        project_config.home / path_two,
        dedent(
            """
            ---
            title: Basic Memory Bug Report
            type: note
            ---
            # Basic Memory Bug Report
            """
        ).strip(),
    )

    files = {
        path_one: await _load_input(file_service, path_one),
        path_two: await _load_input(file_service, path_two),
    }
    original_contents = {
        path: file.content.decode("utf-8")
        for path, file in files.items()
        if file.content is not None
    }
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )

    result = await batch_indexer.index_files(
        files,
        max_concurrent=2,
        parse_max_concurrent=2,
    )

    assert result.errors == []
    indexed_by_path = {indexed.path: indexed for indexed in result.indexed}
    assert indexed_by_path[path_one].markdown_content is not None
    assert indexed_by_path[path_two].markdown_content is not None
    assert indexed_by_path[path_one].markdown_content != original_contents[path_one]
    assert indexed_by_path[path_two].markdown_content != original_contents[path_two]
    assert indexed_by_path[path_one].markdown_content == (
        project_config.home / path_one
    ).read_bytes().decode("utf-8")
    assert indexed_by_path[path_two].markdown_content == (
        project_config.home / path_two
    ).read_bytes().decode("utf-8")

    async with db.scoped_session(search_service.session_maker) as session:
        entities = await entity_repository.find_all(session)
    assert len(entities) == 2
    permalinks = [entity.permalink for entity in entities if entity.permalink]
    assert len(set(permalinks)) == 2


@pytest.mark.asyncio
async def test_batch_indexer_uses_parsed_markdown_body_for_malformed_frontmatter_delimiters(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
):
    app_config.ensure_frontmatter_on_sync = False

    path = "notes/malformed.md"
    malformed_content = dedent(
        """
        ---
        this is not valid frontmatter
        # Malformed Frontmatter

        The parser should still index this file.
        """
    ).strip()
    await _create_file(project_config.home / path, malformed_content)

    files = {path: await _load_input(file_service, path)}
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )

    result = await batch_indexer.index_files(
        files,
        max_concurrent=1,
        parse_max_concurrent=1,
    )
    await _claim_and_publish_relations(
        batch_indexer,
        result,
        entity_repository=entity_repository,
        relation_repository=relation_repository,
        session_maker=search_service.session_maker,
        max_concurrent=1,
    )

    # Trigger: malformed frontmatter should pass through without normalization.
    # Why: Windows can still surface that unchanged file with CRLF line endings.
    # Outcome: compare the indexed markdown to the persisted file content, not the LF
    #          test literal used to create it.
    persisted_content = (project_config.home / path).read_bytes().decode("utf-8")

    assert result.errors == []
    assert len(result.indexed) == 1
    assert result.indexed[0].markdown_content == persisted_content

    async with db.scoped_session(search_service.session_maker) as session:
        entity = await entity_repository.get_by_file_path(session, path)
    assert entity is not None


@pytest.mark.asyncio
async def test_batch_indexer_indexes_malformed_yaml_without_rewriting_source(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
):
    path = "notes/malformed-yaml.md"
    original_content = dedent(
        """\
        ---
        title: Important
        description: Agent context: urgent: keep
        tags: [critical]
        ---

        # Important

        The source file must remain authoritative.
        """
    )
    await _create_file(project_config.home / path, original_content)
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )

    result = await batch_indexer.index_files(
        {path: await _load_input(file_service, path)},
        max_concurrent=1,
        parse_max_concurrent=1,
    )

    # The source stays byte-identical: a fenced block that is not YAML cannot be
    # rewritten field by field. Before #1451 the indexer also dropped the file
    # ("Refusing to update malformed frontmatter"), so the note was invisible to
    # every retrieval tool while readiness reported idle.
    assert result.errors == []
    assert len(result.indexed) == 1
    assert (project_config.home / path).read_text(encoding="utf-8") == original_content
    async with db.scoped_session(search_service.session_maker) as session:
        entity = await entity_repository.get_by_file_path(session, path)
    assert entity is not None
    indexed_content = result.indexed[0].markdown_content
    assert indexed_content is not None
    assert "The source file must remain authoritative." in indexed_content


@pytest.mark.asyncio
async def test_batch_indexer_indexes_a_letterhead_between_rules_as_body(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
):
    """A letter that opens with a horizontal-rule-delimited letterhead has fences
    but no YAML (`**Bold**` reads as an alias). With permalinks and frontmatter
    enforcement on, the default configuration, the file must be indexed as-is
    and never rewritten (#1451, found by the xAFS eval's seed guard)."""
    path = "pleadings/demand-letter.md"
    original_content = dedent(
        """\
        ---
        **OSTROWSKI LEGAL PLLC**
        Carmen Ostrowski, Esq.
        280 Garfield Place, Brooklyn NY 11215
        ---

        February 19, 2026

        Re: Demand for repair costs, HIC #0892461.
        """
    )
    await _create_file(project_config.home / path, original_content)
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )
    result = await batch_indexer.index_files(
        {path: await _load_input(file_service, path)},
        max_concurrent=1,
        parse_max_concurrent=1,
    )

    assert result.errors == []
    assert len(result.indexed) == 1
    assert (project_config.home / path).read_text(encoding="utf-8") == original_content
    async with db.scoped_session(search_service.session_maker) as session:
        entity = await entity_repository.get_by_file_path(session, path)
    assert entity is not None
    assert entity.title == "demand-letter"
    indexed_content = result.indexed[0].markdown_content
    assert indexed_content is not None
    assert "HIC #0892461" in indexed_content


@pytest.mark.asyncio
async def test_batch_indexer_keeps_a_scalar_preamble_in_search_content(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
    monkeypatch,
):
    """`---\nACME LEGAL PLLC\n---` is valid YAML but not a mapping. It must be indexed
    (the writer would refuse it as "must be a YAML dictionary"), and its text must
    reach the search row on the initial write and survive the deferred refresh,
    which strips frontmatter through the same `remove_frontmatter` (#1451)."""
    path = "pleadings/letter.md"
    original_content = "---\nACME LEGAL PLLC\n123 Main St\n---\n\nDear counsel, HIC #0892461.\n"
    await _create_file(project_config.home / path, original_content)
    index_entity_data = AsyncMock()
    monkeypatch.setattr(search_service, "index_entity_data", index_entity_data)
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )

    result = await batch_indexer.index_files(
        {path: await _load_input(file_service, path)},
        max_concurrent=1,
        parse_max_concurrent=1,
    )
    await _claim_and_publish_relations(
        batch_indexer,
        result,
        entity_repository=entity_repository,
        relation_repository=relation_repository,
        session_maker=search_service.session_maker,
        max_concurrent=1,
    )

    assert result.errors == []
    assert (project_config.home / path).read_text(encoding="utf-8") == original_content
    # The initial write and the deferred refresh both pass explicit content; the
    # relation-generation step passes None and lets the writer read the stored
    # body. Every explicit content must still carry the preamble.
    contents = [
        call.kwargs["content"]
        for call in index_entity_data.await_args_list
        if call.kwargs["content"] is not None
    ]
    assert len(contents) >= 2
    for content in contents:
        assert "ACME LEGAL PLLC" in content
        assert "HIC #0892461" in content


@pytest.mark.asyncio
async def test_batch_indexer_re_raises_fatal_sync_errors(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
):
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )

    async def fatal_worker(path: str) -> str:
        raise SyncFatalError(f"fatal batch failure for {path}")

    with pytest.raises(SyncFatalError, match="fatal batch failure"):
        await batch_indexer._run_bounded(
            ["notes/fatal.md"],
            limit=1,
            worker=fatal_worker,
        )


@pytest.mark.asyncio
async def test_batch_indexer_index_markdown_file_rewrites_permalink_after_repository_conflict(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
    monkeypatch,
):
    existing = await entity_service.create_entity_with_content(
        EntitySchema(
            title="Existing Note",
            directory="notes",
            content="# Existing Note\n\nOriginal content.\n",
        )
    )
    conflicting_permalink = existing.entity.permalink
    assert conflicting_permalink is not None

    path = "notes/race.md"
    await _create_file(
        project_config.home / path,
        dedent(
            f"""\
            ---
            title: Race Note
            type: note
            permalink: {conflicting_permalink}
            ---

            # Race Note

            Body content.
            """
        ),
    )

    async def stale_permalink(*args, **kwargs) -> str:
        return conflicting_permalink

    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )

    monkeypatch.setattr(entity_service, "resolve_permalink", stale_permalink)
    indexed = await batch_indexer.index_markdown_file(
        await _load_input(file_service, path),
        index_search=False,
    )

    persisted_content = (project_config.home / path).read_bytes().decode("utf-8")
    assert indexed.permalink == f"{conflicting_permalink}-1"
    assert indexed.markdown_content == persisted_content


@pytest.mark.asyncio
async def test_batch_indexer_index_markdown_file_can_defer_relation_resolution(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
    monkeypatch,
):
    await entity_service.create_entity_with_content(
        EntitySchema(
            title="Deferred Target",
            directory="notes",
            content="# Deferred Target\n",
        )
    )
    path = "notes/deferred-source.md"
    await _create_file(
        project_config.home / path,
        dedent(
            """
            ---
            title: Deferred Source
            type: note
            ---

            # Deferred Source

            - links_to [[Deferred Target]]
            """
        ),
    )

    resolve_link = AsyncMock(side_effect=AssertionError("relation lookup should be deferred"))
    monkeypatch.setattr(entity_service.link_resolver, "resolve_link", resolve_link)
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )

    indexed = await batch_indexer.index_markdown_file(
        await _load_input(file_service, path),
        index_search=False,
        resolve_relations=False,
    )
    await _claim_and_publish_relations(
        batch_indexer,
        IndexingBatchResult(indexed=[indexed]),
        entity_repository=entity_repository,
        relation_repository=relation_repository,
        session_maker=search_service.session_maker,
        max_concurrent=1,
    )

    resolve_link.assert_not_awaited()
    async with db.scoped_session(search_service.session_maker) as session:
        source = await entity_repository.get_by_file_path(session, path)
    assert source is not None
    assert len(source.outgoing_relations) == 1
    assert source.outgoing_relations[0].to_id is None
    assert source.outgoing_relations[0].to_name == "Deferred Target"


@pytest.mark.asyncio
async def test_relation_publication_search_failure_leaves_retry_marker(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
    monkeypatch,
):
    """A failed post-publication search write remains discoverable after this batch exits."""
    path = "notes/retry-relation-search.md"
    await _create_file(
        project_config.home / path,
        "# Retry Relation Search\n\n- [note] Exact observation snapshot\n",
    )
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )
    indexed = await batch_indexer.index_markdown_file(
        await _load_input(file_service, path),
        index_search=False,
        resolve_relations=False,
    )
    original_index_entity_data = search_service.index_entity_data

    async def fail_search_refresh(*args, **kwargs):
        del args, kwargs
        raise OSError("relation search refresh failed")

    monkeypatch.setattr(search_service, "index_entity_data", fail_search_refresh)
    publication = await _claim_and_publish_relations(
        batch_indexer,
        IndexingBatchResult(indexed=[indexed]),
        entity_repository=entity_repository,
        relation_repository=relation_repository,
        session_maker=search_service.session_maker,
        max_concurrent=1,
    )

    assert [(error_path, str(error)) for error_path, error in publication.errors] == [
        (path, "relation search refresh failed")
    ]
    async with db.scoped_session(search_service.session_maker) as session:
        pending_after_failure = await relation_repository.list_pending_search_refreshes(
            session,
            entity_ids=[indexed.entity_id],
        )
    assert [refresh.entity_id for refresh in pending_after_failure] == [indexed.entity_id]
    async with db.scoped_session(search_service.session_maker) as session:
        note_content = await NoteContentRepository(
            project_id=relation_repository.project_id
        ).get_by_entity_id(session, indexed.entity_id)
    assert note_content is not None

    monkeypatch.setattr(search_service, "index_entity_data", original_index_entity_data)
    await batch_indexer.refresh_indexed_entity_search(
        indexed,
        generation=note_content.db_version,
    )

    async with db.scoped_session(search_service.session_maker) as session:
        pending_after_retry = await relation_repository.list_pending_search_refreshes(
            session,
            entity_ids=[indexed.entity_id],
        )
    assert pending_after_retry == []


@pytest.mark.asyncio
async def test_relation_search_refresh_skips_superseded_publication_generation(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
    monkeypatch,
):
    """Generation N must not refresh search from its payload after N+1 is accepted."""
    path = "notes/superseded-relation-search.md"
    await _create_file(project_config.home / path, "# Generation N\n")
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )
    indexed = await batch_indexer.index_markdown_file(
        await _load_input(file_service, path),
        index_search=False,
        resolve_relations=False,
    )
    async with db.scoped_session(search_service.session_maker) as session:
        entities = await entity_repository.find_by_ids(session, [indexed.entity_id])
    assert len(entities) == 1

    reconciler = NoteContentReconciler(
        note_content_repository=NoteContentRepository(
            project_id=relation_repository.project_id,
        ),
        session_maker=search_service.session_maker,
    )
    generation_n = await reconciler.reconcile(
        entity=entities[0],
        markdown_content=indexed.markdown_content or "",
        observed_at=datetime.now(tz=UTC),
        source="test",
    )
    assert generation_n.generation is not None
    generation_n_value = generation_n.generation
    assert await batch_indexer.publish_relation_generation(
        indexed,
        generation=generation_n_value,
    )

    generation_n_plus_one = await reconciler.reconcile(
        entity=entities[0],
        markdown_content="# Generation N+1\n",
        observed_at=datetime.now(tz=UTC),
        source="test",
    )
    assert generation_n_plus_one.generation == generation_n_value + 1

    search_write = AsyncMock(side_effect=AssertionError("superseded refresh must be terminal"))
    monkeypatch.setattr(search_service, "index_entity_data", search_write)

    refreshed = await batch_indexer.refresh_indexed_entity_search(
        indexed,
        generation=generation_n_value,
    )

    assert refreshed is indexed
    search_write.assert_not_awaited()
    async with db.scoped_session(search_service.session_maker) as session:
        pending = await relation_repository.list_pending_search_refreshes(
            session,
            entity_ids=[indexed.entity_id],
        )
    assert [refresh.entity_id for refresh in pending] == [indexed.entity_id]


@pytest.mark.asyncio
async def test_relation_search_refresh_requeues_generation_lost_during_write(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
    monkeypatch,
):
    """A late N write cannot consume the final repair signal after N+1 wins."""
    path = "notes/search-generation-race.md"
    await _create_file(project_config.home / path, "# Generation N\n")
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )
    indexed = await batch_indexer.index_markdown_file(
        await _load_input(file_service, path),
        index_search=False,
        resolve_relations=False,
    )
    async with db.scoped_session(search_service.session_maker) as session:
        entities = await entity_repository.find_by_ids(session, [indexed.entity_id])
    assert len(entities) == 1

    reconciler = NoteContentReconciler(
        note_content_repository=NoteContentRepository(
            project_id=relation_repository.project_id,
        ),
        session_maker=search_service.session_maker,
    )
    generation_n = await reconciler.reconcile(
        entity=entities[0],
        markdown_content=indexed.markdown_content or "",
        observed_at=datetime.now(tz=UTC),
        source="test",
    )
    assert generation_n.generation is not None
    generation_n_value = generation_n.generation
    assert await batch_indexer.publish_relation_generation(
        indexed,
        generation=generation_n_value,
    )

    async def accept_newer_generation_during_search(*args, **kwargs) -> None:
        del args, kwargs
        generation_n_plus_one = await reconciler.reconcile(
            entity=entities[0],
            markdown_content="# Generation N+1\n",
            observed_at=datetime.now(tz=UTC),
            source="test",
        )
        assert generation_n_plus_one.generation == generation_n_value + 1

        # Model N+1 completing its own refresh before N returns from the external
        # search writer. N's post-write guard must create later repair work.
        async with db.scoped_session(search_service.session_maker) as session:
            observed = await relation_repository.list_pending_search_refreshes(
                session,
                entity_ids=[indexed.entity_id],
            )
            await relation_repository.clear_pending_search_refreshes(
                session,
                [refresh.id for refresh in observed],
            )

    monkeypatch.setattr(
        search_service,
        "index_entity_data",
        accept_newer_generation_during_search,
    )

    await batch_indexer.refresh_indexed_entity_search(
        indexed,
        generation=generation_n_value,
    )

    async with db.scoped_session(search_service.session_maker) as session:
        pending = await relation_repository.list_pending_search_refreshes(
            session,
            entity_ids=[indexed.entity_id],
        )
    assert [refresh.entity_id for refresh in pending] == [indexed.entity_id]


@pytest.mark.asyncio
async def test_batch_indexer_publishes_only_ambiguity_safe_self_relations(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
):
    """File indexing preserves safe self-links without guessing ambiguous title targets."""
    path = "notes/self-links.md"
    content = dedent(
        """
        ---
        title: Self Links
        type: note
        ---

        # Self Links

        - links_to [[Self Links]]
        - links_to [[notes/self-links.md]]
        - mentions [[Self Links]]
        """
    ).strip()
    await _create_file(project_config.home / path, content)
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )

    indexed = await batch_indexer.index_markdown_file(
        await _load_input(file_service, path),
        index_search=False,
        resolve_relations=False,
    )
    assert {relation.target_id for relation in indexed.relations} == {indexed.entity_id}

    await _claim_and_publish_relations(
        batch_indexer,
        IndexingBatchResult(indexed=[indexed]),
        entity_repository=entity_repository,
        relation_repository=relation_repository,
        session_maker=search_service.session_maker,
        max_concurrent=1,
    )
    async with db.scoped_session(search_service.session_maker) as session:
        source = await entity_repository.get_by_file_path(session, path)
    assert source is not None
    assert sorted(
        (relation.relation_type, relation.to_name, relation.to_id)
        for relation in source.outgoing_relations
    ) == [
        ("links_to", "Self Links", source.id),
        ("mentions", "Self Links", source.id),
    ]

    await entity_service.create_entity_with_content(
        EntitySchema(
            title="Self Links",
            directory="duplicates",
            content="# Self Links\n\nA different note with the same title.\n",
        )
    )
    await _create_file(project_config.home / path, f"{content}\n\nUpdated source bytes.\n")

    ambiguous = await batch_indexer.index_markdown_file(
        await _load_input(file_service, path),
        index_search=False,
        resolve_relations=False,
    )
    target_ids = {
        (relation.relation_type, relation.target_name): relation.target_id
        for relation in ambiguous.relations
    }
    assert target_ids == {
        ("links_to", "Self Links"): None,
        ("links_to", "notes/self-links.md"): source.id,
        ("mentions", "Self Links"): None,
    }

    await _claim_and_publish_relations(
        batch_indexer,
        IndexingBatchResult(indexed=[ambiguous]),
        entity_repository=entity_repository,
        relation_repository=relation_repository,
        session_maker=search_service.session_maker,
        max_concurrent=1,
    )
    async with db.scoped_session(search_service.session_maker) as session:
        reloaded = await entity_repository.get_by_file_path(session, path)
    assert reloaded is not None
    assert sorted(
        (relation.relation_type, relation.to_name, relation.to_id)
        for relation in reloaded.outgoing_relations
    ) == [
        ("links_to", "Self Links", None),
        ("links_to", "notes/self-links.md", source.id),
        ("mentions", "Self Links", None),
    ]


@pytest.mark.asyncio
async def test_batch_indexer_uses_exact_bulk_resolution_for_deferred_relations(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
    monkeypatch,
):
    """Deferred relations use the shared exact-match bulk resolver."""
    path = "notes/source.md"
    await _create_file(
        project_config.home / path,
        dedent(
            """
            ---
            title: Source
            type: note
            ---

            # Source

            - links_to [[never-resolves-target]]
            """
        ),
    )

    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )

    target_resolver_type = type(batch_indexer.relation_resolution.target_resolver)
    original_resolve_targets = target_resolver_type.resolve_relation_targets
    seen_target_batches: list[tuple[str, ...]] = []

    async def spy_resolve_targets(self, requests, *, session):
        seen_target_batches.append(tuple(request.link_text for request in requests))
        return await original_resolve_targets(self, requests, session=session)

    monkeypatch.setattr(target_resolver_type, "resolve_relation_targets", spy_resolve_targets)

    result = await batch_indexer.index_files(
        {path: await _load_input(file_service, path)},
        max_concurrent=1,
    )
    await _claim_and_publish_relations(
        batch_indexer,
        result,
        entity_repository=entity_repository,
        relation_repository=relation_repository,
        session_maker=search_service.session_maker,
        max_concurrent=1,
    )

    assert seen_target_batches == [("never-resolves-target",)]

    # The unresolvable relation stayed unresolved.
    async with db.scoped_session(search_service.session_maker) as session:
        source = await entity_repository.get_by_file_path(session, path)
    assert source is not None
    assert len(source.outgoing_relations) == 1
    assert source.outgoing_relations[0].to_id is None
    assert source.outgoing_relations[0].to_name == "never-resolves-target"


@pytest.mark.asyncio
async def test_batch_indexer_strips_frontmatter_from_search_content_when_body_is_empty(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
    monkeypatch,
):
    path = "notes/frontmatter-only.md"
    await _create_file(
        project_config.home / path,
        dedent(
            """
            ---
            title: Frontmatter Only
            type: note
            status: draft
            ---
            """
        ).strip(),
    )

    index_entity_data = AsyncMock()
    monkeypatch.setattr(search_service, "index_entity_data", index_entity_data)
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )

    await batch_indexer.index_markdown_file(
        await _load_input(file_service, path), index_search=True
    )

    persisted_content = await file_service.read_file_content(path)
    async with db.scoped_session(search_service.session_maker) as session:
        entity = await entity_repository.get_by_file_path(session, path)
    assert entity is not None
    index_entity_data.assert_awaited_once()
    await_args = index_entity_data.await_args
    assert await_args is not None
    args, kwargs = await_args
    assert args[0].id == entity.id
    assert kwargs["content"] == remove_frontmatter(persisted_content)


@pytest.mark.asyncio
async def test_batch_indexer_repairs_missing_permalink_when_optional_frontmatter_is_disabled(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
    monkeypatch,
):
    app_config.ensure_frontmatter_on_sync = False

    created = await entity_service.create_entity_with_content(
        EntitySchema(
            title="Frontmatterless",
            directory="notes",
            content="# Frontmatterless\n\nOriginal content.\n",
        )
    )
    path = created.entity.file_path
    assert path is not None
    existing_permalink = created.entity.permalink
    assert existing_permalink is not None

    original_content = "# Frontmatterless\n\nBody content.\n"
    await _create_file(project_config.home / path, original_content)

    original_writer = file_service.update_frontmatter_with_result
    frontmatter_writer = AsyncMock(side_effect=original_writer)
    monkeypatch.setattr(file_service, "update_frontmatter_with_result", frontmatter_writer)

    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )

    indexed = await batch_indexer.index_markdown_file(
        await _load_input(file_service, path),
        index_search=False,
    )

    persisted_content = (project_config.home / path).read_bytes().decode("utf-8")
    async with db.scoped_session(search_service.session_maker) as session:
        entity = await entity_repository.get_by_file_path(session, path)
    assert entity is not None
    assert entity.permalink == existing_permalink
    assert frontmatter_writer.await_count == 1
    assert f"permalink: {existing_permalink}" in persisted_content
    assert "title:" not in persisted_content
    assert "type:" not in persisted_content
    assert indexed.markdown_content == persisted_content
    assert (await file_service.read_file_bytes(path)).decode("utf-8") == persisted_content


@pytest.mark.asyncio
async def test_a_one_way_sync_restoring_the_original_is_recognized_as_indexed(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
):
    """Indexing adds frontmatter; a sync client copying its original back must not loop.

    A one-way sync (rclone sync, a backup script) restores the file it has locally over our
    rewrite. Re-indexing that restored original would rewrite it again, forever
    (basic-memory-cloud#2350). The original's checksum is remembered as the sync checksum,
    so both the observed-file check and the full scan treat it as already indexed, while a
    real edit is still read.
    """
    path = "notes/synced.md"
    original_content = "# Synced\n\nWritten by an agent with no frontmatter.\n"
    await _create_file(project_config.home / path, original_content)
    original_checksum = await file_service.compute_checksum(path)
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )

    await batch_indexer.index_markdown_file(
        await _load_input(file_service, path),
        index_search=False,
    )

    rewritten_checksum = await file_service.compute_checksum(path)
    assert rewritten_checksum != original_checksum
    assert "permalink:" in (project_config.home / path).read_text()
    async with db.scoped_session(search_service.session_maker) as session:
        entity = await entity_repository.get_by_file_path(session, path)
    assert entity is not None
    assert (entity.checksum, entity.sync_checksum) == (rewritten_checksum, original_checksum)

    # The sync client copies its original back over our rewrite.
    await _create_file(project_config.home / path, original_content)
    indexed = await RepositoryIndexedFileChecksumSource(
        session_maker=search_service.session_maker,
        entity_repository=entity_repository,
    ).load_indexed_file_checksums([path])

    observed = plan_file_index_target_from_observed(
        FileIndexTarget(path=path, observed_checksum=original_checksum),
        indexed=indexed[path],
    )
    assert observed is not None and observed.status == FileIndexDecisionStatus.current
    scan = plan_file_changes(
        storage_checksum_by_path={path: original_checksum},
        db_checksum_by_path=indexed,
        all_db_paths=(path,),
        move_candidates=(),
    )
    assert scan.unchanged_files == [path]

    # A real edit is not the original and is read again.
    await _create_file(project_config.home / path, original_content + "\nA new line.\n")
    edited_checksum = await file_service.compute_checksum(path)
    assert not indexed[path].recognizes(edited_checksum)


class _ObjectStoreChecksumFileService(FileService):
    """A local FileService that reports checksums the way an object store does.

    Injected on purpose: S3 reports an ETag, not the SHA-256 of the bytes, and change
    detection compares in that domain. A local filesystem cannot show the mismatch.
    """

    @override
    async def read_stored_file(self, path: FilePath) -> StoredFile:
        stored = await super().read_stored_file(path)
        return StoredFile(content=stored.content, checksum=_etag(stored.content))


def _etag(content: bytes) -> str:
    return hashlib.md5(content).hexdigest()


@pytest.mark.asyncio
async def test_a_single_file_index_records_the_original_in_the_storage_checksum_domain(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    project_config,
    markdown_processor,
):
    """The per-file indexer (cloud webhooks) must remember the original as storage reports it.

    Recording the SHA-256 of the bytes instead meant a sync client's restored original,
    observed by its ETag, was never recognized, and the rewrite loop went on
    (basic-memory-cloud#2350).
    """
    path = "notes/synced.md"
    original_content = b"# Synced\n\nWritten by an agent with no frontmatter.\n"
    (project_config.home / "notes").mkdir(parents=True, exist_ok=True)
    (project_config.home / path).write_bytes(original_content)
    file_service = _ObjectStoreChecksumFileService(project_config.home, markdown_processor)
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )
    indexer = build_local_markdown_file_indexer(
        project_id=relation_repository.project_id,
        file_service=file_service,
        session_maker=search_service.session_maker,
        entity_repository=entity_repository,
        batch_indexer=batch_indexer,
        search_service=search_service,
    )

    await indexer.index_file(path, source="index")

    async with db.scoped_session(search_service.session_maker) as session:
        entity = await entity_repository.get_by_file_path(session, path)
    assert entity is not None
    assert "permalink:" in (project_config.home / path).read_text()
    assert entity.sync_checksum == _etag(original_content)


@pytest.mark.asyncio
async def test_reindexing_our_own_rewrite_keeps_the_sync_original(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
):
    """A forced reindex of the rewritten file rewrites nothing, but the original is still out there.

    Forgetting it would let the sync client's next restore read as new, and an accepted edit
    after that would strand as an external change. A genuinely different file still clears it.
    """
    path = "notes/synced.md"
    original_content = "# Synced\n\nWritten by an agent with no frontmatter.\n"
    await _create_file(project_config.home / path, original_content)
    original_checksum = await file_service.compute_checksum(path)
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )
    await batch_indexer.index_markdown_file(
        await _load_input(file_service, path),
        index_search=False,
    )

    await batch_indexer.index_markdown_file(
        await _load_input(file_service, path),
        index_search=False,
    )

    async with db.scoped_session(search_service.session_maker) as session:
        entity = await entity_repository.get_by_file_path(session, path)
    assert entity is not None
    assert entity.sync_checksum == original_checksum

    # Someone else edits the file: it is neither our rewrite nor the original.
    edited = (project_config.home / path).read_text() + "\nA new line.\n"
    await _create_file(project_config.home / path, edited)
    await batch_indexer.index_markdown_file(
        await _load_input(file_service, path),
        index_search=False,
    )

    async with db.scoped_session(search_service.session_maker) as session:
        entity = await entity_repository.get_by_file_path(session, path)
    assert entity is not None
    assert entity.sync_checksum is None


@dataclass(frozen=True, slots=True)
class _StoredChecksum:
    checksum: str | None


@pytest.mark.asyncio
async def test_moving_a_restored_sync_original_is_a_move_not_a_new_note(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
):
    """A restored original carries the sync checksum, which must still prove a move.

    Matching only our rewrite's checksum would read the rename as a delete plus a create,
    and the note would come back with a new identity.
    """
    old_path = "notes/synced.md"
    new_path = "archive/synced.md"
    original_content = "# Synced\n\nWritten by an agent with no frontmatter.\n"
    await _create_file(project_config.home / old_path, original_content)
    original_checksum = await file_service.compute_checksum(old_path)
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )
    await batch_indexer.index_markdown_file(
        await _load_input(file_service, old_path),
        index_search=False,
    )

    # The sync client restored its original, which is then renamed.
    report = await ChangeDetector(
        entity_repository=entity_repository,
        session_maker=search_service.session_maker,
    ).detect_all_changes({new_path: _StoredChecksum(original_checksum)})

    assert report.moved_files == {old_path: new_path}
    assert report.new_files == []
    assert report.deleted_files == []


@pytest.mark.asyncio
async def test_a_file_indexing_does_not_rewrite_has_no_sync_checksum(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
):
    path = "notes/complete.md"
    await _create_file(
        project_config.home / path,
        "---\ntitle: Complete\ntype: note\npermalink: notes/complete\n---\n\n# Complete\n",
    )
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )

    await batch_indexer.index_markdown_file(
        await _load_input(file_service, path),
        index_search=False,
    )

    async with db.scoped_session(search_service.session_maker) as session:
        entity = await entity_repository.get_by_file_path(session, path)
    assert entity is not None
    assert entity.checksum == await file_service.compute_checksum(path)
    assert entity.sync_checksum is None


@pytest.mark.asyncio
async def test_forgotten_index_checksum_makes_scans_read_the_file_again(
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
):
    """An index that lost every relation generation must not leave a trusted checksum.

    In production a note saved four times in eleven seconds finished its index pass with
    superseded derived state, while the entity checksum already matched the newest object.
    Every later scan and reindex then skipped the file and its search rows stayed stale
    (#2130). Forgetting the checksum makes the next scan read the file again.
    """
    path = "notes/hot.md"
    await _create_file(project_config.home / path, "# Hot\n\nstatus: done\n")
    batch_indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )
    indexer = build_local_markdown_file_indexer(
        project_id=relation_repository.project_id,
        file_service=file_service,
        session_maker=search_service.session_maker,
        entity_repository=entity_repository,
        batch_indexer=batch_indexer,
        search_service=search_service,
    )
    result = await indexer.index_file(path, source="index")
    assert result.entity_id is not None
    storage_checksum = await file_service.compute_checksum(path)

    def plan(indexed):
        return plan_file_changes(
            storage_checksum_by_path={path: storage_checksum},
            db_checksum_by_path=indexed,
            all_db_paths=(path,),
            move_candidates=(),
        )

    checksums = RepositoryIndexedFileChecksumSource(
        session_maker=search_service.session_maker,
        entity_repository=entity_repository,
    )
    assert plan(await checksums.load_indexed_file_checksums([path])).unchanged_files == [path]

    await indexer.forget_indexed_checksum(result.entity_id)

    scan = plan(await checksums.load_indexed_file_checksums([path]))
    # A row without a checksum is incomplete, so the planner reads the file again.
    assert scan.unchanged_files == []
    assert scan.new_files == [path]


@pytest.mark.asyncio
@pytest.mark.parametrize("defer", [False, True])
async def test_index_seeds_observations_only_on_creation(
    defer: bool,
    app_config,
    entity_service,
    entity_repository,
    relation_repository,
    search_service,
    file_service,
    project_config,
):
    """Both standalone and deferred batches seed new notes exactly once."""
    path = "notes/standalone.md"
    await _create_file(project_config.home / path, "# Standalone\n\n- [fact] Keep this fact\n")
    indexer = _make_batch_indexer(
        app_config,
        entity_service,
        entity_repository,
        relation_repository,
        search_service,
        file_service,
    )
    result = await indexer.index_files(
        {path: await _load_input(file_service, path)}, max_concurrent=1, index_search=not defer
    )
    assert not result.errors
    if defer:
        assert not await indexer.store_deferred_observations(
            result.indexed, claimed_entity_ids=set(), max_concurrent=1
        )
    async with db.scoped_session(search_service.session_maker) as session:
        entity = await entity_repository.get_by_file_path(session, path)
        assert entity is not None
        assert [item.content for item in entity.observations] == ["Keep this fact"]

    # A second pass without a generation claim must not append the same facts.
    retry = await indexer.index_files(
        {path: await _load_input(file_service, path)}, max_concurrent=1, index_search=False
    )
    assert not retry.errors
    assert not await indexer.store_deferred_observations(
        retry.indexed, claimed_entity_ids=set(), max_concurrent=1
    )
    async with db.scoped_session(search_service.session_maker) as session:
        entity = await entity_repository.get_by_file_path(session, path)
        assert entity is not None
        assert [item.content for item in entity.observations] == ["Keep this fact"]
