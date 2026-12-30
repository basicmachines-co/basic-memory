"""Indexing one file reads the notes it needs, not every note in the project."""

from __future__ import annotations

from datetime import UTC, datetime
from textwrap import dedent

import pytest
from sqlalchemy import insert, select

from basic_memory import db
from basic_memory.config import BasicMemoryConfig
from basic_memory.index.local_dependencies import (
    LocalMarkdownFileIndexer,
    build_local_markdown_file_indexer,
)
from basic_memory.indexing.batch_indexer import BatchIndexer
from basic_memory.indexing.models import StorageIndexFileWriter
from basic_memory.models import Entity, Project, Relation
from basic_memory.models.knowledge import file_path_conflict_columns
from basic_memory.repository import EntityRepository
from tests.statement_traffic import record_traffic

UNRELATED_NOTES = 400


@pytest.fixture
def file_indexer(
    app_config: BasicMemoryConfig,
    entity_service,
    entity_repository: EntityRepository,
    relation_repository,
    search_service,
    file_service,
) -> LocalMarkdownFileIndexer:
    return build_local_markdown_file_indexer(
        project_id=relation_repository.project_id,
        file_service=file_service,
        session_maker=search_service.session_maker,
        entity_repository=entity_repository,
        batch_indexer=BatchIndexer(
            project_id=relation_repository.project_id,
            app_config=app_config,
            entity_service=entity_service,
            entity_repository=entity_repository,
            observation_repository=entity_service.observation_repository,
            relation_repository=relation_repository,
            search_service=search_service,
            file_writer=StorageIndexFileWriter(storage=file_service),
            session_maker=search_service.session_maker,
        ),
        search_service=search_service,
    )


def _write_note(project_config, path: str, content: str) -> None:
    target = project_config.home / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(dedent(content).strip())


async def _add_notes(session_maker, project: Project, permalinks_by_path: dict[str, str]) -> None:
    now = datetime.now(UTC)
    async with db.scoped_session(session_maker) as session:
        await session.execute(
            insert(Entity),
            [
                {
                    "title": path.rsplit("/", 1)[-1].removesuffix(".md"),
                    "note_type": "note",
                    "content_type": "text/markdown",
                    "file_path": path,
                    **file_path_conflict_columns(path),
                    "permalink": permalink,
                    "created_at": now,
                    "updated_at": now,
                    "project_id": project.id,
                }
                for path, permalink in permalinks_by_path.items()
            ],
        )


@pytest.mark.asyncio
async def test_indexing_one_file_does_not_read_unrelated_notes(
    file_indexer: LocalMarkdownFileIndexer,
    entity_repository: EntityRepository,
    engine_factory,
    session_maker,
    project_config,
    test_project: Project,
) -> None:
    # Each file used to load every note's path and permalink, then every note again to
    # resolve its links. Syncing 1,691 small files into a 27,353-note project read
    # 70.6 million rows.
    await _add_notes(
        session_maker,
        test_project,
        {f"bulk/note-{n:04d}.md": f"bulk/note-{n:04d}" for n in range(UNRELATED_NOTES)}
        | {"docs/Target.md": "docs/target"},
    )
    _write_note(
        project_config,
        "docs/source.md",
        """
        ---
        title: Source
        type: note
        permalink: docs/source
        ---
        # Source

        - links_to [[Target]]
        - links_to [[Not Written Yet]]
        """,
    )

    engine, _ = engine_factory
    with record_traffic(engine) as traffic:
        indexed = await file_indexer.index_file("docs/source.md", source="index")

    assert traffic.rows < UNRELATED_NOTES, traffic.largest()
    async with db.scoped_session(session_maker) as session:
        target = await entity_repository.get_by_file_path(session, "docs/Target.md")
        links = await session.execute(
            select(Relation.to_name, Relation.to_id).where(Relation.from_id == indexed.entity_id)
        )
    assert target is not None
    assert dict(links.tuples().all()) == {"Target": target.id, "Not Written Yet": None}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("taken", "expected"),
    [
        ({}, "docs/plan"),
        ({"a.md": "docs/plan"}, "docs/plan-1"),
        ({"a.md": "docs/plan", "b.md": "docs/plan-1", "c.md": "docs/plan-2"}, "docs/plan-3"),
        # A gap in the numbering is free to use.
        ({"a.md": "docs/plan", "c.md": "docs/plan-2"}, "docs/plan-1"),
        # The note already holds a permalink, so a taken one in its frontmatter is ignored.
        ({"a.md": "docs/plan", "docs/plan.md": "docs/mine"}, "docs/mine"),
        # Its own permalink is not a conflict with itself.
        ({"docs/plan.md": "docs/plan"}, "docs/plan"),
    ],
)
async def test_one_file_gets_a_permalink_no_other_note_holds(
    taken: dict[str, str],
    expected: str,
    file_indexer: LocalMarkdownFileIndexer,
    session_maker,
    project_config,
    test_project: Project,
) -> None:
    if taken:
        await _add_notes(session_maker, test_project, taken)
    _write_note(
        project_config,
        "docs/plan.md",
        """
        ---
        title: Plan
        type: note
        permalink: docs/plan
        ---
        # Plan
        """,
    )

    indexed = await file_indexer.index_file("docs/plan.md", source="index")

    assert indexed.permalink == expected
