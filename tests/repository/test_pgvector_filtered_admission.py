"""Exercise the real filtered pgvector cutoff with a small live vector set."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from basic_memory.search_plan import SearchPlan, current_search_plan, use_search_plan
from basic_memory.config import BasicMemoryConfig, DatabaseBackend
from basic_memory.models import Entity, Project
from basic_memory.repository import pgvector_index
from basic_memory.repository.postgres_search_repository import PostgresSearchRepository
from basic_memory.repository.search_index_row import SearchIndexRow
from basic_memory.schemas.search import SearchItemType, SearchRetrievalMode
from tests.repository.test_postgres_search_repository import (
    StubEmbeddingProvider,
    _skip_if_pgvector_unavailable,
)


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_filtered_cutoff(
    db_backend: str,
    session_maker: async_sessionmaker[AsyncSession],
    test_project: Project,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if db_backend != "postgres":
        pytest.skip("Requires PostgreSQL")
    await _skip_if_pgvector_unavailable(session_maker)
    repo = PostgresSearchRepository(
        session_maker,
        project_id=test_project.id,
        app_config=BasicMemoryConfig(
            env="test",
            database_backend=DatabaseBackend.POSTGRES,
            semantic_min_similarity=0.0,
            semantic_vector_k=4,
        ),
        embedding_provider=StubEmbeddingProvider(),
    )
    await repo.init_search_index()
    now = datetime.now(UTC)
    async with session_maker.begin() as session:
        session.add(
            Entity(
                id=406,
                project_id=test_project.id,
                title="Generated",
                note_type="note",
                permalink="notes/index",
                file_path="notes/index.md",
                content_type="text/markdown",
                entity_metadata={
                    "generated": {"by": "Basic Memory Wiki Projector"},
                    "bm": {"profile": "wiki/1"},
                },
                created_at=now,
                updated_at=now,
            )
        )

    rows = [
        SearchIndexRow(
            project_id=test_project.id,
            id=i,
            entity_id=i,
            type="entity",
            title=f"Report {i}",
            file_path=path,
            permalink=path[:-3],
            metadata={"note_type": "note"},
            content_snippet=body,
            content_stems=body,
            created_at=now,
            updated_at=now,
        )
        for i, path, body in [
            (401, "notes/a.md", "auth"),
            (402, "notes/b.md", "schema"),
            (403, "notes/c.md", "auth"),
            (404, "notes/d.md", "auth"),
            (405, "archive/e.md", "auth"),
            (406, "notes/index.md", "auth"),
        ]
    ]
    await repo.bulk_index_items(rows)
    for row in rows:
        await repo.sync_entity_vectors(row.id)

    # The capped count includes pending chunks. Only four ready manifest rows pass
    # the path and projector filters, two of which fail freshness checks.
    async with session_maker.begin() as session:
        await session.execute(
            text("UPDATE search_vector_chunks SET source_hash='old' WHERE entity_id=403")
        )
        await session.execute(
            text("UPDATE search_vector_chunks SET embedding_model='old' WHERE entity_id=404")
        )
    plans: list[str] = []
    collapse = pgvector_index.collapse_to_rows_sql

    def record(candidate_ctes: str, *, single_chunk: bool = False) -> str:
        plans.append(candidate_ctes)
        return collapse(candidate_ctes, single_chunk=single_chunk)

    monkeypatch.setattr(pgvector_index, "collapse_to_rows_sql", record)
    for start, end in [(1, 49996), (49997, 49997)]:
        async with session_maker.begin() as session:
            await session.execute(
                text("""
                INSERT INTO search_vector_chunks
                    (entity_id,project_id,chunk_key,chunk_text,source_hash,source_type,
                     source_row_id,chunk_index,entity_fingerprint,embedding_model,
                     vector_index,embedding_status)
                SELECT 401,:project,'pending:'||i,'','pending','entity',401,i,
                       'pending','stub','pgvector','pending'
                FROM generate_series(CAST(:lo AS integer),CAST(:hi AS integer)) i
            """),
                {"project": test_project.id, "lo": start, "hi": end},
            )
        for plan in SearchPlan:
            with use_search_plan(plan):
                plans.clear()
                hits = await repo.search(
                    "auth",
                    file_path_prefix="notes",
                    exclude_projector_owned=True,
                    search_item_types=[SearchItemType.ENTITY],
                    retrieval_mode=SearchRetrievalMode.VECTOR,
                    limit=2,
                )
                assert [h.id for h in hits] == [401, 402]
                assert ("OFFSET 0" in plans[0]) == (end == 49997 and plan is SearchPlan.OPTIMIZED)
                assert (":chunk_scan" in plans[0]) == (end == 49997)
            assert current_search_plan() is SearchPlan.LEGACY
