"""Integration tests for PostgresSearchRepository.

These tests only run in Postgres mode (testcontainers) and ensure that the
Postgres tsvector-backed search implementation remains well covered.
"""

import asyncio
from uuid import uuid4
from datetime import datetime, timedelta, timezone

import pytest
from unittest.mock import patch
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from basic_memory.repository.pgvector_index import PgVectorIndex
from basic_memory import db
from basic_memory.config import BasicMemoryConfig, DatabaseBackend
import basic_memory.repository.search_repository_base as search_repository_base_module
from basic_memory.repository.litellm_provider import LiteLLMEmbeddingProvider
import basic_memory.repository.postgres_search_query as postgres_search_query_module
import basic_memory.repository.pgvector_index as pgvector_index_module
from basic_memory.repository.postgres_search_query import (
    PostgresFts,
    compile_fts_filter,
    prepare_search_term,
    prepare_single_term,
    relaxed_tsquery_text,
)
from basic_memory.repository.search_query import PreparedSearchQuery
from basic_memory.repository.postgres_search_repository import (
    PostgresSearchRepository,
    _strip_nul_from_row,
)
from basic_memory.repository.search_index_row import SearchIndexRow
from basic_memory.repository.search_scope import ProjectScope
from basic_memory.repository.semantic_vector_index import VectorAdmission
from basic_memory.runtime.vector_sync import VectorSyncBatchResult
from basic_memory.schemas.search import SearchItemType, SearchRetrievalMode
from typing import Any, override


pytestmark = pytest.mark.postgres


class StubEmbeddingProvider:
    """Deterministic embedding provider for Postgres semantic tests."""

    model_name = "stub"
    dimensions = 4

    async def embed_query(self, text: str) -> list[float]:
        return self._vectorize(text)

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._vectorize(text) for text in texts]

    def runtime_log_attrs(self) -> dict[str, object]:
        return {}

    @staticmethod
    def _vectorize(text: str) -> list[float]:
        normalized = text.lower()
        if any(token in normalized for token in ["auth", "token", "session", "login"]):
            return [1.0, 0.0, 0.0, 0.0]
        if any(token in normalized for token in ["schema", "migration", "database", "sql"]):
            return [0.0, 1.0, 0.0, 0.0]
        if any(token in normalized for token in ["queue", "worker", "async", "task"]):
            return [0.0, 0.0, 1.0, 0.0]
        return [0.0, 0.0, 0.0, 1.0]


class StubEmbeddingProviderV2(StubEmbeddingProvider):
    """Same vectors, different model identity to force Postgres resync."""

    model_name = "stub-v2"


class StubLiteLLMEmbeddingProvider(LiteLLMEmbeddingProvider):
    """LiteLLM-shaped provider with deterministic vectors and no network calls."""

    def __init__(
        self,
        *,
        document_input_type: str,
        query_input_type: str,
    ) -> None:
        super().__init__(
            model_name="nvidia_nim/nvidia/embed-qa-4",
            dimensions=4,
            batch_size=2,
            document_input_type=document_input_type,
            query_input_type=query_input_type,
        )

    @override
    async def embed_query(self, text: str) -> list[float]:
        return StubEmbeddingProvider._vectorize(text)

    @override
    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [StubEmbeddingProvider._vectorize(text) for text in texts]


def _oversized_entity_content(section_count: int) -> str:
    """Build deterministic content that produces many vector chunks.

    Each heading section is sized so it neither packs with its neighbor nor
    exceeds the per-chunk character budget, yielding exactly one chunk per
    section. The entity's title and permalink form one additional leading
    chunk, so the total chunk count is ``section_count + 1``. Chunk count is
    driven by section size, not by list items — bullets are never split into
    their own chunks.
    """
    filler = "x" * 860
    return "\n\n".join(f"## Part {index}\n{filler}" for index in range(1, section_count + 1))


def _vector_chunk_section(heading: str, body: str = "vector sync section body content.") -> str:
    """Build one heading section sized to be its own vector chunk.

    Vector chunks split on headings and the size budget, not per bullet, so
    multi-chunk fixtures use sized heading sections: each is long enough that
    adjacent sections never pack into one chunk, yet short enough to avoid the
    long-section windower, so N sections yield N chunks.
    """
    return f"## {heading}\n" + " ".join([body] * 15)


async def _skip_if_pgvector_unavailable(session_maker) -> None:
    """Skip semantic pgvector tests when extension is not available in test Postgres image."""
    async with db.scoped_session(session_maker) as session:
        try:
            await session.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            await session.commit()
        except Exception:
            pytest.skip("pgvector extension is unavailable in this Postgres test environment.")


@pytest.fixture(autouse=True)
def _require_postgres_backend(db_backend):
    """Ensure these tests never run under SQLite."""
    if db_backend != "postgres":
        pytest.skip("PostgresSearchRepository tests require BASIC_MEMORY_TEST_POSTGRES=1")


@pytest.mark.asyncio
async def test_postgres_search_repository_index_and_search(session_maker, test_project):
    repo = PostgresSearchRepository(session_maker, project_id=test_project.id)
    await repo.init_search_index()  # no-op but should be exercised

    now = datetime.now(timezone.utc)
    row = SearchIndexRow(
        project_id=test_project.id,
        id=1,
        title="Coffee Brewing",
        content_stems="coffee brewing pour over",
        content_snippet="coffee brewing snippet",
        permalink="docs/coffee-brewing",
        file_path="docs/coffee-brewing.md",
        type="entity",
        # An entity row addresses itself: every indexing path sets entity_id on all three
        # row kinds, and note_type is resolved through it, so a row built by hand here
        # must carry it too or it belongs to no note at all.
        entity_id=1,
        metadata={"note_type": "note"},
        created_at=now,
        updated_at=now,
    )
    await repo.index_item(row)

    # Basic full-text search
    results = await repo.search(search_text="coffee")
    assert any(r.permalink == "docs/coffee-brewing" for r in results)

    # Boolean query path
    results = await repo.search(search_text="coffee AND brewing")
    assert any(r.permalink == "docs/coffee-brewing" for r in results)

    # Title-only search path
    results = await repo.search(title="Coffee Brewing")
    assert any(r.permalink == "docs/coffee-brewing" for r in results)

    # Exact permalink search
    results = await repo.search(permalink="docs/coffee-brewing")
    assert len(results) == 1

    # Permalink pattern match (LIKE)
    results = await repo.search(permalink_match="docs/coffee*")
    assert any(r.permalink == "docs/coffee-brewing" for r in results)

    # Item type filter
    results = await repo.search(search_item_types=[SearchItemType.ENTITY])
    assert any(r.permalink == "docs/coffee-brewing" for r in results)

    # Note type filter via metadata JSONB containment
    results = await repo.search(note_types=["note"])
    assert any(r.permalink == "docs/coffee-brewing" for r in results)

    # Date filter (also exercises order_by_clause)
    results = await repo.search(after_date=now - timedelta(days=1))
    assert any(r.permalink == "docs/coffee-brewing" for r in results)

    # Limit/offset
    results = await repo.search(limit=1, offset=0)
    assert len(results) == 1


@pytest.mark.asyncio
async def test_postgres_search_indexes_full_note_content(session_maker, test_project):
    """An unbounded note is searchable without creating one unbounded tsvector."""
    repo = PostgresSearchRepository(session_maker, project_id=test_project.id)
    now = datetime.now(timezone.utc)
    deep_content = "shallowmarker " + ("padding " * 150_000) + "deepmarker"

    await repo.index_item(
        SearchIndexRow(
            project_id=test_project.id,
            id=2,
            title="Deep Search Note",
            content_stems="deep search note shallowmarker",
            content_snippet=deep_content,
            permalink="docs/deep-search-note",
            file_path="docs/deep-search-note.md",
            type="entity",
            metadata={"note_type": "note"},
            created_at=now,
            updated_at=now,
        )
    )

    assert len(deep_content.encode()) > 1_048_575
    results = await repo.search(search_text="shallowmarker AND deepmarker")
    assert [result.permalink for result in results] == ["docs/deep-search-note"]


@pytest.mark.asyncio
async def test_postgres_search_preserves_long_lexeme_across_chunk_edge(
    session_maker,
    test_project,
):
    """A PostgreSQL-indexable lexeme crossing 8,000 characters remains searchable."""
    repo = PostgresSearchRepository(session_maker, project_id=test_project.id)
    now = datetime.now(timezone.utc)
    long_identifier = "lexeme" + ("x" * 394)
    content = (" " * 7_700) + long_identifier + (" " * 1_000)

    await repo.index_item(
        SearchIndexRow(
            project_id=test_project.id,
            id=3,
            title="Chunk Edge Note",
            content_stems="chunk edge note",
            content_snippet=content,
            permalink="docs/chunk-edge-note",
            file_path="docs/chunk-edge-note.md",
            type="entity",
            metadata={"note_type": "note"},
            created_at=now,
            updated_at=now,
        )
    )

    results = await repo.search(search_text=long_identifier)

    assert [result.permalink for result in results] == ["docs/chunk-edge-note"]


@pytest.mark.asyncio
async def test_postgres_search_repository_bulk_index_items_and_prepare_terms(
    session_maker, test_project
):
    repo = PostgresSearchRepository(session_maker, project_id=test_project.id)

    # Empty batch is a no-op
    await repo.bulk_index_items([])

    # Exercise term preparation helpers
    assert "&" in prepare_search_term("coffee AND brewing")
    assert prepare_search_term("coff*") == "coff:*"
    assert prepare_search_term("()&!:") == "NOSPECIALCHARS:*"
    assert prepare_search_term("coffee brewing") == "coffee:* & brewing:*"
    assert prepare_single_term("   ") == "   "
    assert prepare_single_term("coffee", is_prefix=False) == "coffee"

    indexed = compile_fts_filter(
        repo.scope, PreparedSearchQuery(search_text="coffee"), allow_relaxed=True
    )
    # One word takes the GIN operand path: parent and chunk index scans, no per-row
    # chunk lookups.
    assert "bool_or(operand = 0) AS operand_0" in indexed.from_clause
    assert "FROM search_index_fts_chunks WHERE" in indexed.from_clause
    assert "querytree(to_tsquery('english', :text)) = 'T'" in indexed.from_clause
    assert "operand_chunk" not in indexed.from_clause
    assert indexed.params["text_candidate"] == "coffee:*"

    filtered = compile_fts_filter(
        repo.scope,
        PreparedSearchQuery(search_text="coffee brewing", metadata_filters={"status": "active"}),
    )
    assert "AS fts_candidate" in filtered.from_clause
    assert "JOIN entity ON search_index.entity_id = entity.id" in filtered.from_clause

    negated = compile_fts_filter(repo.scope, PreparedSearchQuery(search_text="coffee NOT brewing"))
    assert "AS fts_candidate" in negated.from_clause
    assert "querytree(to_tsquery('english', :text)) = 'T'" in negated.from_clause
    assert negated.params["text_candidate"] == "coffee | brewing"

    now = datetime.now(timezone.utc)
    rows = [
        SearchIndexRow(
            project_id=test_project.id,
            id=10,
            title="Pour Over",
            content_stems="pour over coffee",
            content_snippet="pour over snippet",
            permalink="docs/pour-over",
            file_path="docs/pour-over.md",
            type="entity",
            metadata={"note_type": "note"},
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=test_project.id,
            id=11,
            title="French Press",
            content_stems="french press coffee",
            content_snippet="french press snippet",
            permalink="docs/french-press",
            file_path="docs/french-press.md",
            type="entity",
            metadata={"note_type": "note"},
            created_at=now,
            updated_at=now,
        ),
    ]

    await repo.bulk_index_items(rows)

    results = await repo.search(search_text="coffee")
    permalinks = {r.permalink for r in results}
    assert "docs/pour-over" in permalinks
    assert "docs/french-press" in permalinks

    negated_results = await repo.search(search_text="coffee NOT french")
    assert [result.permalink for result in negated_results] == ["docs/pour-over"]


@pytest.mark.asyncio
async def test_postgres_search_repository_wildcard_text_and_permalink_match_exact(
    session_maker, test_project
):
    repo = PostgresSearchRepository(session_maker, project_id=test_project.id)

    now = datetime.now(timezone.utc)
    await repo.index_item(
        SearchIndexRow(
            project_id=test_project.id,
            id=1,
            title="X",
            content_stems="x",
            content_snippet="x",
            permalink="docs/x",
            file_path="docs/x.md",
            type="entity",
            metadata={"note_type": "note"},
            created_at=now,
            updated_at=now,
        )
    )

    # search_text="*" should not add tsquery conditions (covers the pass branch)
    results = await repo.search(search_text="*")
    assert results

    # permalink_match without '*' uses exact match branch
    results = await repo.search(permalink_match="docs/x")
    assert len(results) == 1


@pytest.mark.asyncio
async def test_postgres_search_repository_tsquery_syntax_error_returns_empty(
    session_maker, test_project, monkeypatch: pytest.MonkeyPatch
):
    repo = PostgresSearchRepository(session_maker, project_id=test_project.id)

    # Isolate database-error handling from the user parser, which deliberately
    # repairs malformed trailing operators before they reach PostgreSQL.
    with monkeypatch.context() as syntax_error:
        syntax_error.setattr(
            postgres_search_query_module,
            "prepare_search_term",
            lambda *_args, **_kwargs: "coffee &",
        )
        results = await repo.search(search_text="coffee")
        assert results == []


@pytest.mark.asyncio
async def test_postgres_search_tsquery_error_does_not_poison_caller_session(
    session_maker, test_project, monkeypatch: pytest.MonkeyPatch
):
    """A tsquery syntax error on a caller-owned session must not abort its transaction.

    The search() session param lets callers run FTS inside their own transaction
    (e.g. LinkResolver during context building). Without a SAVEPOINT, a tsquery
    syntax error aborts the shared Postgres transaction and every later query on
    that session fails with "current transaction is aborted". This exercises the
    real begin_nested() isolation on a caller-owned session.
    """
    repo = PostgresSearchRepository(session_maker, project_id=test_project.id)

    now = datetime.now(timezone.utc)
    await repo.index_item(
        SearchIndexRow(
            project_id=test_project.id,
            id=1,
            title="Coffee Brewing",
            content_stems="coffee brewing",
            content_snippet="coffee brewing snippet",
            permalink="docs/coffee-brewing",
            file_path="docs/coffee-brewing.md",
            type="entity",
            metadata={"note_type": "note"},
            created_at=now,
            updated_at=now,
        )
    )

    async with db.scoped_session(session_maker) as session:
        # Establish an active transaction the caller expects to keep using.
        pre = await session.execute(text("SELECT 1"))
        assert pre.scalar_one() == 1

        # Force the database-facing syntax error independently of parser repair;
        # without the savepoint it aborts the caller's transaction.
        with monkeypatch.context() as syntax_error:
            syntax_error.setattr(
                postgres_search_query_module,
                "prepare_search_term",
                lambda *_args, **_kwargs: "coffee &",
            )
            results = await repo.search(search_text="coffee", session=session)
        assert results == []

        # Proof the caller-owned transaction survived: a normal query still works,
        # and a valid FTS query on the same session returns the indexed row.
        post = await session.execute(text("SELECT 1"))
        assert post.scalar_one() == 1

        recovered = await repo.search(search_text="coffee", session=session)
        assert any(r.permalink == "docs/coffee-brewing" for r in recovered)


@pytest.mark.asyncio
async def test_postgres_search_repository_reraises_non_tsquery_db_errors(
    session_maker, test_project
):
    """Dropping the search_index table triggers a non-tsquery DB error which should be re-raised."""
    repo = PostgresSearchRepository(session_maker, project_id=test_project.id)

    from sqlalchemy import text
    from basic_memory import db

    async with db.scoped_session(session_maker) as session:
        await session.execute(text("DROP TABLE search_index_fts_chunks"))
        await session.execute(text("DROP TABLE search_index"))
        await session.commit()

    with pytest.raises(Exception):
        # Use a non-text query so the generated SQL doesn't include to_tsquery(),
        # ensuring we hit the generic "re-raise other db errors" branch.
        await repo.search(permalink="docs/anything")


@pytest.mark.asyncio
async def test_bulk_index_items_strips_nul_bytes(session_maker, test_project):
    """NUL bytes in content must not cause CharacterNotInRepertoireError on INSERT."""
    repo = PostgresSearchRepository(session_maker, project_id=test_project.id)
    now = datetime.now(timezone.utc)
    row = SearchIndexRow(
        project_id=test_project.id,
        id=99,
        title="hello\x00world",
        content_stems="some\x00stems",
        content_snippet="snippet\x00here",
        permalink="test/nul-row",
        file_path="test/nul.md",
        type="entity",
        metadata={"note_type": "note"},
        created_at=now,
        updated_at=now,
    )
    # Should not raise CharacterNotInRepertoireError
    await repo.bulk_index_items([row])
    results = await repo.search(permalink="test/nul-row")
    assert len(results) == 1
    assert "\x00" not in (results[0].content_snippet or "")
    assert "\x00" not in (results[0].title or "")


@pytest.mark.asyncio
async def test_index_item_strips_nul_bytes(session_maker, test_project):
    """NUL bytes in single-item index_item path must not cause CharacterNotInRepertoireError."""
    repo = PostgresSearchRepository(session_maker, project_id=test_project.id)
    now = datetime.now(timezone.utc)
    row = SearchIndexRow(
        project_id=test_project.id,
        id=98,
        title="single\x00item",
        content_stems="nul\x00stems",
        content_snippet="nul\x00snippet",
        permalink="test/nul-single",
        file_path="test/nul-single.md",
        type="entity",
        metadata={"note_type": "note"},
        created_at=now,
        updated_at=now,
    )
    await repo.index_item(row)
    results = await repo.search(permalink="test/nul-single")
    assert len(results) == 1
    assert "\x00" not in (results[0].content_snippet or "")
    assert "\x00" not in (results[0].title or "")


def test_strip_nul_from_row():
    """_strip_nul_from_row strips NUL bytes from string values, leaves non-strings alone."""
    row = {
        "title": "hello\x00world",
        "content_stems": "some\x00content\x00here",
        "content_snippet": "clean",
        "id": 42,
        "metadata": None,
        "created_at": datetime(2024, 1, 1),
    }
    result = _strip_nul_from_row(row)
    assert result["title"] == "helloworld"
    assert result["content_stems"] == "somecontenthere"
    assert result["content_snippet"] == "clean"
    assert result["id"] == 42
    assert result["metadata"] is None
    assert result["created_at"] == datetime(2024, 1, 1)


@pytest.mark.asyncio
async def test_postgres_semantic_vector_search_returns_ranked_entities(session_maker, test_project):
    """Vector mode ranks entities via pgvector distance."""
    await _skip_if_pgvector_unavailable(session_maker)
    app_config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        database_backend=DatabaseBackend.POSTGRES,
    )
    repo = PostgresSearchRepository(
        session_maker,
        project_id=test_project.id,
        app_config=app_config,
        embedding_provider=StubEmbeddingProvider(),
    )
    await repo.init_search_index()

    now = datetime.now(timezone.utc)
    await repo.bulk_index_items(
        [
            SearchIndexRow(
                project_id=test_project.id,
                id=401,
                title="Authentication Decisions",
                content_stems="login session token refresh auth design",
                content_snippet="auth snippet",
                permalink="specs/authentication",
                file_path="specs/authentication.md",
                type=SearchItemType.ENTITY.value,
                entity_id=401,
                metadata={"note_type": "spec"},
                created_at=now,
                updated_at=now,
            ),
            SearchIndexRow(
                project_id=test_project.id,
                id=402,
                title="Database Migrations",
                content_stems="alembic sqlite postgres schema migration ddl",
                content_snippet="db snippet",
                permalink="specs/migrations",
                file_path="specs/migrations.md",
                type=SearchItemType.ENTITY.value,
                entity_id=402,
                metadata={"note_type": "spec"},
                created_at=now,
                updated_at=now,
            ),
        ]
    )
    await repo.sync_entity_vectors(401)
    await repo.sync_entity_vectors(402)

    results = await repo.search(
        search_text="session token auth",
        retrieval_mode=SearchRetrievalMode.VECTOR,
        limit=5,
        offset=0,
    )

    assert results
    assert results[0].permalink == "specs/authentication"
    assert all(result.type == SearchItemType.ENTITY.value for result in results)


@pytest.mark.asyncio
async def test_postgres_vector_setup_does_not_wait_on_concurrent_writers(
    session_maker, test_project
):
    """Vector work must not take table locks on storage that already exists.

    CREATE INDEX IF NOT EXISTS waits for open writers, and every later writer queues
    behind it. Run on every embedding job, that convoy timed out tens of thousands of
    jobs for one busy tenant. Runtime binding runs no DDL at all, and initializing an
    already-initialized database (each new worker) reads the catalog instead.
    """
    await _skip_if_pgvector_unavailable(session_maker)
    app_config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        database_backend=DatabaseBackend.POSTGRES,
    )

    def fresh_repository() -> PostgresSearchRepository:
        return PostgresSearchRepository(
            session_maker,
            project_id=test_project.id,
            app_config=app_config,
            embedding_provider=StubEmbeddingProvider(),
        )

    await fresh_repository().init_search_index()

    # Another job is mid-write on both vector tables.
    async with session_maker() as writer:
        await writer.execute(
            text("LOCK TABLE search_vector_chunks, search_vector_embeddings IN ROW EXCLUSIVE MODE")
        )
        try:
            # A job binds the adapter; a newly started worker initializes the database.
            await asyncio.wait_for(fresh_repository()._ensure_vector_tables(), timeout=5)
            await asyncio.wait_for(fresh_repository().init_search_index(), timeout=5)
        finally:
            await writer.rollback()


@pytest.mark.asyncio
async def test_postgres_vector_setup_creates_tables_in_its_own_schema(engine_factory, test_project):
    """Tables elsewhere on the search_path must not stand in for this schema's own.

    Unqualified DDL and writes target the first schema on the path, so a database whose
    path is `tenant, public` with vector tables only in public still needs them created.
    """
    engine, session_maker = engine_factory
    await _skip_if_pgvector_unavailable(session_maker)
    app_config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        database_backend=DatabaseBackend.POSTGRES,
    )
    # Public holds storage for a different provider (8 dimensions).
    await PostgresSearchRepository(
        session_maker,
        project_id=test_project.id,
        app_config=app_config,
        embedding_provider=StubEmbeddingProvider8d(),
    ).init_search_index()

    async with engine.begin() as conn:
        await conn.execute(text("CREATE SCHEMA layered_tenant"))
    layered_engine = create_async_engine(
        engine.url,
        connect_args={"server_settings": {"search_path": "layered_tenant, public"}},
    )
    try:
        layered_session_maker = async_sessionmaker(layered_engine, expire_on_commit=False)
        await PostgresSearchRepository(
            layered_session_maker,
            project_id=test_project.id,
            app_config=app_config,
            embedding_provider=StubEmbeddingProvider(),
        ).init_search_index()

        async with layered_session_maker() as session:
            local = set(
                (
                    await session.execute(
                        text(
                            "SELECT relname FROM pg_class "
                            "WHERE relnamespace = 'layered_tenant'::regnamespace"
                        )
                    )
                ).scalars()
            )
        assert {
            "search_vector_chunks",
            "idx_search_vector_chunks_project_entity",
            "search_vector_embeddings",
            "idx_search_vector_embeddings_project_dims",
            "idx_search_vector_embeddings_hnsw",
        } <= local

        # The public table, built for other dimensions, is left alone.
        async with db.scoped_session(session_maker) as session:
            public_dimensions = (
                await session.execute(
                    text(
                        "SELECT atttypmod FROM pg_attribute "
                        "WHERE attrelid = 'public.search_vector_embeddings'::regclass "
                        "AND attname = 'embedding'"
                    )
                )
            ).scalar_one()
        assert public_dimensions == 8
    finally:
        await layered_engine.dispose()
        async with engine.begin() as conn:
            await conn.execute(text("DROP SCHEMA layered_tenant CASCADE"))


@pytest.mark.asyncio
async def test_concurrent_initializations_of_a_fresh_database_all_succeed(
    engine_factory, test_project
):
    """Several processes can initialize one new database at the same moment.

    A cloud pre-warm and a worker touching the same new tenant both create vector
    storage. CREATE ... IF NOT EXISTS is not safe under concurrency: in production the
    second CREATE EXTENSION failed on pg_extension's unique index and crashed the
    pre-warm (Logfire 2986/2987).
    """
    engine, session_maker = engine_factory
    await _skip_if_pgvector_unavailable(session_maker)
    app_config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        database_backend=DatabaseBackend.POSTGRES,
    )
    database_name = f"vector_init_race_{uuid4().hex[:10]}"
    admin_engine = create_async_engine(engine.url, isolation_level="AUTOCOMMIT")
    async with admin_engine.connect() as connection:
        await connection.execute(text(f'CREATE DATABASE "{database_name}"'))
    process_engines = [
        create_async_engine(engine.url.set(database=database_name)) for _ in range(8)
    ]
    try:
        await asyncio.gather(
            *(
                PostgresSearchRepository(
                    async_sessionmaker(process_engine, expire_on_commit=False),
                    project_id=test_project.id,
                    app_config=app_config,
                    embedding_provider=StubEmbeddingProvider(),
                ).init_search_index()
                for process_engine in process_engines
            )
        )

        async with process_engines[0].connect() as connection:
            tables = set(
                (
                    await connection.execute(
                        text(
                            "SELECT relname FROM pg_class WHERE relname IN "
                            "('search_vector_chunks', 'search_vector_embeddings')"
                        )
                    )
                ).scalars()
            )
        assert tables == {"search_vector_chunks", "search_vector_embeddings"}
    finally:
        for process_engine in process_engines:
            await process_engine.dispose()
        async with admin_engine.connect() as connection:
            await connection.execute(
                text(f'DROP DATABASE IF EXISTS "{database_name}" WITH (FORCE)')
            )
        await admin_engine.dispose()


@pytest.mark.asyncio
async def test_postgres_semantic_hybrid_search_combines_fts_and_vector(session_maker, test_project):
    """Hybrid mode fuses FTS and vector results with score-based fusion."""
    await _skip_if_pgvector_unavailable(session_maker)
    app_config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        database_backend=DatabaseBackend.POSTGRES,
    )
    repo = PostgresSearchRepository(
        session_maker,
        project_id=test_project.id,
        app_config=app_config,
        embedding_provider=StubEmbeddingProvider(),
    )
    await repo.init_search_index()

    now = datetime.now(timezone.utc)
    await repo.bulk_index_items(
        [
            SearchIndexRow(
                project_id=test_project.id,
                id=411,
                title="Task Queue Worker",
                content_stems="queue worker retries async processing",
                content_snippet="worker snippet",
                permalink="specs/task-queue-worker",
                file_path="specs/task-queue-worker.md",
                type=SearchItemType.ENTITY.value,
                entity_id=411,
                metadata={"note_type": "spec"},
                created_at=now,
                updated_at=now,
            ),
            SearchIndexRow(
                project_id=test_project.id,
                id=412,
                title="Search Index Notes",
                content_stems="fts bm25 ranking vector search hybrid rrf",
                content_snippet="search snippet",
                permalink="specs/search-index",
                file_path="specs/search-index.md",
                type=SearchItemType.ENTITY.value,
                entity_id=412,
                metadata={"note_type": "spec"},
                created_at=now,
                updated_at=now,
            ),
        ]
    )
    await repo.sync_entity_vectors(411)
    await repo.sync_entity_vectors(412)

    results = await repo.search(
        search_text="hybrid vector search",
        retrieval_mode=SearchRetrievalMode.HYBRID,
        limit=5,
        offset=0,
    )

    assert results
    assert any(result.permalink == "specs/search-index" for result in results)


@pytest.mark.asyncio
async def test_postgres_vector_sync_skips_unchanged_and_reembeds_changed_content(
    session_maker, test_project
):
    """Postgres vector sync tracks new, changed, unchanged, and model-changed entities."""
    await _skip_if_pgvector_unavailable(session_maker)
    app_config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        database_backend=DatabaseBackend.POSTGRES,
    )
    repo = PostgresSearchRepository(
        session_maker,
        project_id=test_project.id,
        app_config=app_config,
        embedding_provider=StubEmbeddingProvider(),
    )
    await repo.init_search_index()

    now = datetime.now(timezone.utc)
    await repo.index_item(
        SearchIndexRow(
            project_id=test_project.id,
            id=421,
            title="Auth and Schema Notes",
            content_stems=(f"{_vector_chunk_section('Auth')}\n\n{_vector_chunk_section('Schema')}"),
            content_snippet=(
                f"{_vector_chunk_section('Auth')}\n\n{_vector_chunk_section('Schema')}"
            ),
            permalink="specs/auth-and-schema",
            file_path="specs/auth-and-schema.md",
            type=SearchItemType.ENTITY.value,
            entity_id=421,
            metadata={"note_type": "spec"},
            created_at=now,
            updated_at=now,
        )
    )

    new_result = await repo.sync_entity_vectors_batch([421])
    assert new_result.entities_synced == 1
    assert new_result.entities_skipped == 0
    assert new_result.chunks_total >= 2
    assert new_result.chunks_skipped == 0
    assert new_result.embedding_jobs_total == new_result.chunks_total

    async with db.scoped_session(session_maker) as session:
        stored_rows = await session.execute(
            text(
                "SELECT entity_fingerprint, embedding_model "
                "FROM search_vector_chunks "
                "WHERE project_id = :project_id AND entity_id = :entity_id"
            ),
            {"project_id": test_project.id, "entity_id": 421},
        )
        metadata_rows = stored_rows.fetchall()
        assert metadata_rows
        assert len({row.entity_fingerprint for row in metadata_rows}) == 1
        assert len({row.embedding_model for row in metadata_rows}) == 1
        assert metadata_rows[0].embedding_model == "StubEmbeddingProvider:stub:4"

    unchanged_result = await repo.sync_entity_vectors_batch([421])
    assert unchanged_result.entities_synced == 1
    assert unchanged_result.entities_skipped == 1
    assert unchanged_result.embedding_jobs_total == 0
    assert unchanged_result.queue_wait_seconds_total == pytest.approx(0.0, abs=0.01)
    assert unchanged_result.chunks_skipped == unchanged_result.chunks_total

    await repo.index_item(
        SearchIndexRow(
            project_id=test_project.id,
            id=421,
            title="Auth and Schema Notes",
            content_stems=(
                f"{_vector_chunk_section('Auth')}\n\n"
                f"{_vector_chunk_section('Schema', 'revised vector section body content.')}"
            ),
            content_snippet=(
                f"{_vector_chunk_section('Auth')}\n\n"
                f"{_vector_chunk_section('Schema', 'revised vector section body content.')}"
            ),
            permalink="specs/auth-and-schema",
            file_path="specs/auth-and-schema.md",
            type=SearchItemType.ENTITY.value,
            entity_id=421,
            metadata={"note_type": "spec"},
            created_at=now,
            updated_at=now,
        )
    )
    changed_result = await repo.sync_entity_vectors_batch([421])
    assert changed_result.entities_synced == 1
    assert changed_result.entities_skipped == 0
    assert changed_result.embedding_jobs_total >= 1
    assert changed_result.chunks_skipped >= 1
    assert changed_result.embedding_jobs_total < changed_result.chunks_total

    repo_v2 = PostgresSearchRepository(
        session_maker,
        project_id=test_project.id,
        app_config=app_config,
        embedding_provider=StubEmbeddingProviderV2(),
    )
    await repo_v2.init_search_index()
    model_changed_result = await repo_v2.sync_entity_vectors_batch([421])
    assert model_changed_result.entities_synced == 1
    assert model_changed_result.entities_skipped == 0
    assert model_changed_result.chunks_skipped == 0
    assert model_changed_result.embedding_jobs_total == model_changed_result.chunks_total


@pytest.mark.asyncio
async def test_postgres_litellm_role_change_reembeds_existing_chunks(session_maker, test_project):
    """LiteLLM role changes must invalidate existing Postgres vector chunks."""
    await _skip_if_pgvector_unavailable(session_maker)
    app_config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        database_backend=DatabaseBackend.POSTGRES,
    )
    repo = PostgresSearchRepository(
        session_maker,
        project_id=test_project.id,
        app_config=app_config,
        embedding_provider=StubLiteLLMEmbeddingProvider(
            document_input_type="passage",
            query_input_type="query",
        ),
    )
    await repo.init_search_index()

    now = datetime.now(timezone.utc)
    content = f"{_vector_chunk_section('Auth')}\n\n{_vector_chunk_section('Schema')}"
    await repo.index_item(
        SearchIndexRow(
            project_id=test_project.id,
            id=431,
            title="LiteLLM Retrieval Roles",
            content_stems=content,
            content_snippet=content,
            permalink="specs/litellm-retrieval-roles",
            file_path="specs/litellm-retrieval-roles.md",
            type=SearchItemType.ENTITY.value,
            entity_id=431,
            metadata={"note_type": "spec"},
            created_at=now,
            updated_at=now,
        )
    )

    initial_result = await repo.sync_entity_vectors_batch([431])
    assert initial_result.entities_synced == 1
    assert initial_result.entities_skipped == 0
    assert initial_result.chunks_total >= 2
    assert initial_result.chunks_skipped == 0
    assert initial_result.embedding_jobs_total == initial_result.chunks_total

    unchanged_result = await repo.sync_entity_vectors_batch([431])
    assert unchanged_result.entities_synced == 1
    assert unchanged_result.entities_skipped == 1
    assert unchanged_result.embedding_jobs_total == 0
    assert unchanged_result.chunks_skipped == unchanged_result.chunks_total

    role_changed_repo = PostgresSearchRepository(
        session_maker,
        project_id=test_project.id,
        app_config=app_config,
        embedding_provider=StubLiteLLMEmbeddingProvider(
            document_input_type="document",
            query_input_type="query",
        ),
    )
    await role_changed_repo.init_search_index()

    role_changed_result = await role_changed_repo.sync_entity_vectors_batch([431])
    assert role_changed_result.entities_synced == 1
    assert role_changed_result.entities_skipped == 0
    assert role_changed_result.chunks_skipped == 0
    assert role_changed_result.embedding_jobs_total == role_changed_result.chunks_total

    async with db.scoped_session(session_maker) as session:
        stored_rows = await session.execute(
            text(
                "SELECT DISTINCT embedding_model "
                "FROM search_vector_chunks "
                "WHERE project_id = :project_id AND entity_id = :entity_id"
            ),
            {"project_id": test_project.id, "entity_id": 431},
        )
        embedding_models = {row.embedding_model for row in stored_rows.fetchall()}

    assert embedding_models == {
        "StubLiteLLMEmbeddingProvider:"
        "nvidia_nim/nvidia/embed-qa-4:4:"
        "document_input_type=document:"
        "query_input_type=query:"
        "forward_dimensions=false"
    }


@pytest.mark.asyncio
async def test_postgres_vector_sync_shards_oversized_entity_and_resumes(
    session_maker, test_project, monkeypatch
):
    """Oversized entities should sync one deterministic shard per run and resume cleanly."""
    await _skip_if_pgvector_unavailable(session_maker)
    monkeypatch.setattr(search_repository_base_module, "OVERSIZED_ENTITY_VECTOR_SHARD_SIZE", 2)

    app_config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        database_backend=DatabaseBackend.POSTGRES,
    )
    repo = PostgresSearchRepository(
        session_maker,
        project_id=test_project.id,
        app_config=app_config,
        embedding_provider=StubEmbeddingProvider(),
    )
    await repo.init_search_index()

    now = datetime.now(timezone.utc)
    content = _oversized_entity_content(5)
    await repo.index_item(
        SearchIndexRow(
            project_id=test_project.id,
            id=430,
            title="Oversized Vector Entity",
            content_stems=content,
            content_snippet=content,
            permalink="specs/oversized-vector-entity",
            file_path="specs/oversized-vector-entity.md",
            type=SearchItemType.ENTITY.value,
            entity_id=430,
            metadata={"note_type": "spec"},
            created_at=now,
            updated_at=now,
        )
    )

    first_result = await repo.sync_entity_vectors_batch([430])
    assert first_result.entities_synced == 0
    assert first_result.entities_deferred == 1
    assert first_result.entities_failed == 0
    assert first_result.embedding_jobs_total == 2
    assert first_result.chunks_total == 6
    assert first_result.chunks_skipped == 0

    second_result = await repo.sync_entity_vectors_batch([430])
    assert second_result.entities_synced == 0
    assert second_result.entities_deferred == 1
    assert second_result.entities_failed == 0
    assert second_result.embedding_jobs_total == 2
    assert second_result.chunks_total == 6
    assert second_result.chunks_skipped == 2

    third_result = await repo.sync_entity_vectors_batch([430])
    assert third_result.entities_synced == 1
    assert third_result.entities_deferred == 0
    assert third_result.entities_failed == 0
    assert third_result.embedding_jobs_total == 2
    assert third_result.chunks_total == 6
    assert third_result.chunks_skipped == 4

    unchanged_result = await repo.sync_entity_vectors_batch([430])
    assert unchanged_result.entities_synced == 1
    assert unchanged_result.entities_deferred == 0
    assert unchanged_result.entities_skipped == 1
    assert unchanged_result.embedding_jobs_total == 0
    assert unchanged_result.chunks_skipped == unchanged_result.chunks_total == 6

    async with db.scoped_session(session_maker) as session:
        chunk_count = await session.execute(
            text(
                "SELECT COUNT(*) FROM search_vector_chunks "
                "WHERE project_id = :project_id AND entity_id = :entity_id"
            ),
            {"project_id": test_project.id, "entity_id": 430},
        )
        embedding_count = await session.execute(
            text(
                "SELECT COUNT(*) FROM search_vector_embeddings e "
                "JOIN search_vector_chunks c ON c.id = e.chunk_id "
                "WHERE c.project_id = :project_id AND c.entity_id = :entity_id"
            ),
            {"project_id": test_project.id, "entity_id": 430},
        )
        assert int(chunk_count.scalar_one()) == 6
        assert int(embedding_count.scalar_one()) == 6


OVERSIZED_NOTE_ENTITY_ID = 440
OVERSIZED_NOTE_SECTIONS = 40
OVERSIZED_NOTE_OBSERVATIONS = 30
OVERSIZED_NOTE_CHUNKS = OVERSIZED_NOTE_SECTIONS + 1 + OVERSIZED_NOTE_OBSERVATIONS
OVERSIZED_NOTE_SHARD_SIZE = 16


def _oversized_note_rows(
    project_id: int, *, observation_id_base: int, edited_section: int | None = None
) -> list[SearchIndexRow]:
    """Build an oversized note's search rows: one entity row plus observation rows.

    A note rewrite deletes and recreates its observation rows, so callers pass a new
    observation_id_base to model one. The edited section gets different text.
    """
    now = datetime.now(timezone.utc)
    content = "\n\n".join(
        f"## Part {index}\n" + ("y" if index == edited_section else "x") * 860
        for index in range(1, OVERSIZED_NOTE_SECTIONS + 1)
    )
    rows = [
        SearchIndexRow(
            project_id=project_id,
            id=OVERSIZED_NOTE_ENTITY_ID,
            title="Oversized Edited Note",
            content_stems=content,
            content_snippet=content,
            permalink="specs/oversized-edited-note",
            file_path="specs/oversized-edited-note.md",
            type=SearchItemType.ENTITY.value,
            entity_id=OVERSIZED_NOTE_ENTITY_ID,
            metadata={"note_type": "spec"},
            created_at=now,
            updated_at=now,
        )
    ]
    for index in range(OVERSIZED_NOTE_OBSERVATIONS):
        snippet = f"observation {index} about the oversized edited note"
        rows.append(
            SearchIndexRow(
                project_id=project_id,
                id=observation_id_base + index,
                title=f"fact: observation {index}",
                content_stems=snippet,
                content_snippet=snippet,
                permalink=f"specs/oversized-edited-note/observations/fact/{index}",
                file_path="specs/oversized-edited-note.md",
                type=SearchItemType.OBSERVATION.value,
                entity_id=OVERSIZED_NOTE_ENTITY_ID,
                category="fact",
                metadata={"note_type": "spec"},
                created_at=now,
                updated_at=now,
            )
        )
    return rows


async def _write_oversized_note(
    repo: PostgresSearchRepository,
    *,
    observation_id_base: int,
    edited_section: int | None = None,
) -> None:
    """Replace the note's search rows the way a note rewrite does."""
    await repo.delete_by_entity_id(OVERSIZED_NOTE_ENTITY_ID)
    await repo.bulk_index_items(
        _oversized_note_rows(
            repo.project_id,
            observation_id_base=observation_id_base,
            edited_section=edited_section,
        )
    )


async def _sync_until_complete(repo: PostgresSearchRepository) -> list[VectorSyncBatchResult]:
    """Run shard passes until the note is fully embedded; return every pass result."""
    results: list[VectorSyncBatchResult] = []
    for _ in range(OVERSIZED_NOTE_CHUNKS):
        result = await repo.sync_entity_vectors_batch([OVERSIZED_NOTE_ENTITY_ID])
        assert result.entities_failed == 0
        results.append(result)
        if result.entities_synced == 1:
            return results
    raise AssertionError("oversized note never finished syncing")


async def _oversized_note_manifest(session_maker, project_id: int) -> dict[str, Any]:
    """Map each chunk_key to its manifest row and whether it has a stored vector."""
    async with db.scoped_session(session_maker) as session:
        result = await session.execute(
            text(
                "SELECT c.xmin::text AS version, c.chunk_key, c.id, c.source_type, c.source_row_id, "
                "c.entity_fingerprint, c.embedding_status, e.chunk_id IS NOT NULL AS has_vector "
                "FROM search_vector_chunks c "
                "LEFT JOIN search_vector_embeddings e ON e.chunk_id = c.id "
                "WHERE c.project_id = :project_id AND c.entity_id = :entity_id"
            ),
            {"project_id": project_id, "entity_id": OVERSIZED_NOTE_ENTITY_ID},
        )
        return {row.chunk_key: row for row in result.fetchall()}


async def _oversized_note_repo(session_maker, test_project, provider) -> PostgresSearchRepository:
    app_config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        database_backend=DatabaseBackend.POSTGRES,
    )
    repo = PostgresSearchRepository(
        session_maker,
        project_id=test_project.id,
        app_config=app_config,
        embedding_provider=provider,
    )
    await repo.init_search_index()
    return repo


@pytest.mark.asyncio
async def test_postgres_edit_to_oversized_note_prepares_only_what_changed(
    session_maker, test_project, monkeypatch
):
    """One edited section of an oversized note must not cost one statement per chunk (#1786).

    Recreated observations need new source pointers. Unmoved sections keep their rows.
    """
    await _skip_if_pgvector_unavailable(session_maker)
    monkeypatch.setattr(
        search_repository_base_module,
        "OVERSIZED_ENTITY_VECTOR_SHARD_SIZE",
        OVERSIZED_NOTE_SHARD_SIZE,
    )
    repo = await _oversized_note_repo(session_maker, test_project, StubEmbeddingProvider())

    await _write_oversized_note(repo, observation_id_base=10_000)
    seed_results = await _sync_until_complete(repo)
    assert len(seed_results) > 1, "fixture must be oversized enough to need several shards"
    before = await _oversized_note_manifest(session_maker, test_project.id)
    assert len(before) == OVERSIZED_NOTE_CHUNKS

    # Rewrite the note: one section changes, every observation row gets a new id.
    await _write_oversized_note(repo, observation_id_base=20_000, edited_section=7)

    metadata_statements: list[str] = []
    statements: list[str] = []
    sync_engine = session_maker.kw["bind"].sync_engine

    def record_statement(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)
        if "SET entity_fingerprint =" in statement:
            metadata_statements.append(statement)

    event.listen(sync_engine, "before_cursor_execute", record_statement)
    try:
        edit_result = await repo.sync_entity_vectors_batch([OVERSIZED_NOTE_ENTITY_ID])
    finally:
        event.remove(sync_engine, "before_cursor_execute", record_statement)

    reused_chunks = OVERSIZED_NOTE_CHUNKS - 1
    assert edit_result.entities_synced == 1
    assert edit_result.embedding_jobs_total == 1
    assert edit_result.chunks_total == OVERSIZED_NOTE_CHUNKS
    assert edit_result.chunks_skipped == reused_chunks
    # The reused chunks' metadata moves in one statement, not one per chunk.
    assert len(metadata_statements) == 1
    assert len(statements) < reused_chunks

    after = await _oversized_note_manifest(session_maker, test_project.id)
    assert len(after) == OVERSIZED_NOTE_CHUNKS
    removed_keys = set(before) - set(after)
    added_keys = set(after) - set(before)
    # Stale deletion: the edited section's old chunk is gone, its new chunk is embedded.
    assert len(removed_keys) == 1 and len(added_keys) == 1
    (added_key,) = added_keys
    assert after[added_key].embedding_status == "ready" and after[added_key].has_vector

    # Reused chunks keep their manifest row and their vector.
    for chunk_key in set(before) & set(after):
        assert after[chunk_key].id == before[chunk_key].id
        assert after[chunk_key].embedding_status == "ready" and after[chunk_key].has_vector

        if after[chunk_key].source_type == "entity":
            assert after[chunk_key].version == before[chunk_key].version

    observation_row_ids = {
        row.source_row_id for row in after.values() if row.source_type == "observation"
    }
    assert observation_row_ids == set(range(20_000, 20_000 + OVERSIZED_NOTE_OBSERVATIONS))

    unchanged_result = await repo.sync_entity_vectors_batch([OVERSIZED_NOTE_ENTITY_ID])
    assert unchanged_result.entities_skipped == 1
    assert unchanged_result.embedding_jobs_total == 0


@pytest.mark.asyncio
async def test_postgres_oversized_note_repairs_orphans_and_reembeds_on_model_change(
    session_maker, test_project, monkeypatch
):
    """Orphan repair and model-change re-embedding still hold for an oversized note."""
    await _skip_if_pgvector_unavailable(session_maker)
    monkeypatch.setattr(
        search_repository_base_module,
        "OVERSIZED_ENTITY_VECTOR_SHARD_SIZE",
        OVERSIZED_NOTE_SHARD_SIZE,
    )
    repo = await _oversized_note_repo(session_maker, test_project, StubEmbeddingProvider())
    await _write_oversized_note(repo, observation_id_base=10_000)
    await _sync_until_complete(repo)

    # Orphan repair: chunks whose vectors went missing are embedded again.
    manifest = await _oversized_note_manifest(session_maker, test_project.id)
    orphan_ids = sorted(row.id for row in manifest.values())[:3]
    async with db.scoped_session(session_maker) as session:
        await session.execute(
            text(
                "UPDATE search_vector_chunks SET embedding_status = 'pending' WHERE id = ANY(:ids)"
            ),
            {"ids": orphan_ids},
        )
        await session.commit()

    orphan_result = await repo.sync_entity_vectors_batch([OVERSIZED_NOTE_ENTITY_ID])
    assert orphan_result.entities_synced == 1
    assert orphan_result.embedding_jobs_total == len(orphan_ids)
    repaired = await _oversized_note_manifest(session_maker, test_project.id)
    assert all(row.embedding_status == "ready" and row.has_vector for row in repaired.values())

    # Model change: every chunk is re-embedded, one deferred shard at a time.
    repo_v2 = await _oversized_note_repo(session_maker, test_project, StubEmbeddingProviderV2())
    model_results = await _sync_until_complete(repo_v2)
    expected_passes = -(-OVERSIZED_NOTE_CHUNKS // OVERSIZED_NOTE_SHARD_SIZE)
    assert len(model_results) == expected_passes
    assert [result.entities_deferred for result in model_results] == [1] * (expected_passes - 1) + [
        0
    ]
    assert sum(result.embedding_jobs_total for result in model_results) == OVERSIZED_NOTE_CHUNKS
    assert all(result.embedding_jobs_total <= OVERSIZED_NOTE_SHARD_SIZE for result in model_results)

    unchanged_result = await repo_v2.sync_entity_vectors_batch([OVERSIZED_NOTE_ENTITY_ID])
    assert unchanged_result.entities_skipped == 1


@pytest.mark.asyncio
async def test_postgres_vector_mode_rejects_non_text_query(session_maker, test_project):
    """Vector mode should fail fast for title-only queries."""
    app_config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        database_backend=DatabaseBackend.POSTGRES,
    )
    repo = PostgresSearchRepository(
        session_maker,
        project_id=test_project.id,
        app_config=app_config,
        embedding_provider=StubEmbeddingProvider(),
    )

    with pytest.raises(ValueError):
        await repo.search(
            title="Authentication Decisions",
            retrieval_mode=SearchRetrievalMode.VECTOR,
            search_item_types=[SearchItemType.ENTITY],
        )


class StubEmbeddingProvider8d:
    """Embedding provider with 8 dimensions to test dimension mismatch detection."""

    model_name = "stub-8d"
    dimensions = 8

    async def embed_query(self, text: str) -> list[float]:
        return [0.0] * 8

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[0.0] * 8 for _ in texts]

    def runtime_log_attrs(self) -> dict[str, object]:
        return {}


@pytest.mark.asyncio
async def test_postgres_dimension_mismatch_triggers_table_recreation(session_maker, test_project):
    """Changing embedding dimensions should drop and recreate the embeddings table."""
    await _skip_if_pgvector_unavailable(session_maker)

    # --- First, create tables with 4 dimensions ---
    app_config_4d = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        database_backend=DatabaseBackend.POSTGRES,
    )
    repo_4d = PostgresSearchRepository(
        session_maker,
        project_id=test_project.id,
        app_config=app_config_4d,
        embedding_provider=StubEmbeddingProvider(),
    )
    await repo_4d.init_search_index()

    # Verify table exists with 4 dimensions
    async with db.scoped_session(session_maker) as session:
        result = await session.execute(
            text(
                """
                SELECT atttypmod
                FROM pg_attribute
                WHERE attrelid = 'search_vector_embeddings'::regclass
                  AND attname = 'embedding'
                """
            )
        )
        row = result.fetchone()
        assert row is not None
        assert int(row[0]) == 4

    # --- Now create a repo with 8 dimensions; should detect mismatch and recreate ---
    app_config_8d = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        database_backend=DatabaseBackend.POSTGRES,
    )
    repo_8d = PostgresSearchRepository(
        session_maker,
        project_id=test_project.id,
        app_config=app_config_8d,
        embedding_provider=StubEmbeddingProvider8d(),
    )
    await repo_8d.init_search_index()

    # Verify table was recreated with 8 dimensions
    async with db.scoped_session(session_maker) as session:
        result = await session.execute(
            text(
                """
                SELECT atttypmod
                FROM pg_attribute
                WHERE attrelid = 'search_vector_embeddings'::regclass
                  AND attname = 'embedding'
                """
            )
        )
        row = result.fetchone()
        assert row is not None
        assert int(row[0]) == 8


@pytest.mark.asyncio
async def test_postgres_note_types_sql_injection_returns_empty(session_maker, test_project):
    """Postgres JSONB containment with SQL injection payload must not alter query."""
    repo = PostgresSearchRepository(session_maker, project_id=test_project.id)

    malicious_payloads = [
        "note\"}}' OR '1'='1",
        'note"; DROP TABLE search_index;--',
        'note"}} UNION SELECT * FROM entity--',
    ]
    for payload in malicious_payloads:
        results = await repo.search(note_types=[payload])
        assert results == [], f"Injection payload should not match: {payload}"


@pytest.mark.asyncio
async def test_postgres_metadata_filters_path_parameterized(session_maker, test_project):
    """Metadata filter paths use jsonb_extract_path_text with parameterized parts."""
    repo = PostgresSearchRepository(session_maker, project_id=test_project.id)

    # Nested path should work without SQL injection risk
    results = await repo.search(metadata_filters={"schema.confidence": {"$gt": 0.5}})
    assert isinstance(results, list)


@pytest.mark.asyncio
async def test_postgres_search_categories_exact_match(session_maker, test_project):
    """categories filter matches the observation category exactly (mirror of #430).

    A [decision] observation that merely mentions "requirement" must be excluded
    when categories=["requirement"] is requested.
    """
    repo = PostgresSearchRepository(session_maker, project_id=test_project.id)
    now = datetime.now(timezone.utc)

    await repo.bulk_index_items(
        [
            SearchIndexRow(
                project_id=test_project.id,
                id=70101,
                type=SearchItemType.OBSERVATION.value,
                content_stems="the auth requirement must be enforced on every call",
                content_snippet="the auth requirement must be enforced on every call",
                permalink="test/obs/requirement/70101",
                file_path="test/obs.md",
                entity_id=1,
                category="requirement",
                metadata={"note_type": "note"},
                created_at=now,
                updated_at=now,
            ),
            SearchIndexRow(
                project_id=test_project.id,
                id=70102,
                type=SearchItemType.OBSERVATION.value,
                content_stems="we deferred the auth requirement to next sprint",
                content_snippet="we deferred the auth requirement to next sprint",
                permalink="test/obs/decision/70102",
                file_path="test/obs.md",
                entity_id=1,
                category="decision",
                metadata={"note_type": "note"},
                created_at=now,
                updated_at=now,
            ),
        ]
    )

    # Without the category filter, a text search for "requirement" matches both.
    text_results = await repo.search(
        search_text="requirement",
        search_item_types=[SearchItemType.OBSERVATION],
    )
    assert {r.id for r in text_results} == {70101, 70102}

    # With categories=["requirement"], only the requirement observation survives.
    filtered = await repo.search(
        search_text="requirement",
        search_item_types=[SearchItemType.OBSERVATION],
        categories=["requirement"],
    )
    assert {r.id for r in filtered} == {70101}
    assert filtered[0].category == "requirement"

    # A standalone filter honors the exact category.
    filtered_only = await repo.search(categories=["requirement"])
    assert {r.id for r in filtered_only} == {70101}

    # Multiple categories union.
    multi = await repo.search(categories=["requirement", "decision"])
    assert {r.id for r in multi} == {70101, 70102}


@pytest.mark.asyncio
async def test_postgres_question_punctuation_and_relaxation(session_maker, test_project):
    """Question-form queries must produce clean lexemes and a usable relaxation.

    Parity with SQLite: sentence punctuation previously reached tsquery terms,
    and a strict all-AND miss had no relaxed retry, silently disabling the FTS
    half of hybrid search for natural-language questions.
    """
    PostgresSearchRepository(session_maker, project_id=test_project.id)

    # Edge punctuation stripped before lexeme formatting.
    prepared = prepare_search_term("When did Melanie paint a sunrise?")
    assert "?" not in prepared
    assert "sunrise:*" in prepared

    # Relaxation drops stopwords and OR-joins content terms.
    relaxed = relaxed_tsquery_text("When did Melanie paint a sunrise?")
    assert relaxed == "melanie:* | paint:* | sunrise:*"

    # User intent is not second-guessed.
    assert relaxed_tsquery_text("alpha AND beta") is None
    assert relaxed_tsquery_text('"exact phrase"') is None
    assert relaxed_tsquery_text(None) is None


@pytest.mark.asyncio
async def test_postgres_multiword_query_relaxes_on_strict_miss(session_maker, test_project):
    repo = PostgresSearchRepository(session_maker, project_id=test_project.id)
    now = datetime.now(timezone.utc)
    await repo.index_item(
        SearchIndexRow(
            project_id=test_project.id,
            id=77,
            title="Trip plans",
            content_stems="melanie painted a sunrise over the lake last year",
            content_snippet="Melanie painted a sunrise over the lake last year.",
            permalink="docs/trip-plans",
            file_path="docs/trip-plans.md",
            type="entity",
            metadata={"note_type": "note"},
            created_at=now,
            updated_at=now,
        )
    )

    # A content word absent from the doc ("hiking") makes the strict
    # all-terms-AND query miss even after Postgres drops stopwords — without
    # it, to_tsquery('english', ...) already strips "when/did/a" and matches.
    strict = await repo.search(search_text="Did Melanie go hiking at sunrise?")
    assert strict == []

    # The hybrid FTS branch opts in; OR-relaxation surfaces the partial match.
    results = await repo.search(search_text="Did Melanie go hiking at sunrise?", allow_relaxed=True)
    assert any(r.id == 77 for r in results)


@pytest.mark.asyncio
async def test_postgres_relaxes_after_strict_tsquery_syntax_error(
    session_maker,
    test_project,
    monkeypatch: pytest.MonkeyPatch,
):
    """Punctuated strict queries retry safely with the relaxed token rendering."""
    repo = PostgresSearchRepository(session_maker, project_id=test_project.id)
    now = datetime.now(timezone.utc)
    await repo.index_item(
        SearchIndexRow(
            project_id=test_project.id,
            id=78,
            title="Baz reference",
            content_stems="a document containing baz",
            content_snippet="A document containing baz.",
            permalink="docs/baz-reference",
            file_path="docs/baz-reference.md",
            type="entity",
            metadata={"note_type": "note"},
            created_at=now,
            updated_at=now,
        )
    )

    syntax_errors: list[Exception] = []
    real_is_syntax_error = postgres_search_query_module.is_tsquery_syntax_error

    def record_syntax_error(exc: Exception) -> bool:
        is_syntax_error = real_is_syntax_error(exc)
        if is_syntax_error:
            syntax_errors.append(exc)
        return is_syntax_error

    # PostgresFts binds the classifier at import; patch it where it is read.
    monkeypatch.setattr(
        postgres_search_query_module, "is_tsquery_syntax_error", record_syntax_error
    )

    query = "foo<bar baz qux"
    async with db.scoped_session(session_maker) as caller_session:
        results = await repo.search(
            search_text=query,
            allow_relaxed=True,
            session=caller_session,
        )
        assert any(row.id == 78 for row in results)
        assert (await caller_session.execute(text("SELECT 1"))).scalar_one() == 1

    assert syntax_errors


@pytest.mark.asyncio
async def test_postgres_relaxed_retry_probes_joined_formatting_characters(
    session_maker,
    test_project,
):
    """Relaxed probes include words joined after removing formatting characters."""
    repo = PostgresSearchRepository(session_maker, project_id=test_project.id)
    now = datetime.now(timezone.utc)
    await repo.index_item(
        SearchIndexRow(
            project_id=test_project.id,
            id=79,
            title="Joined word reference",
            content_stems="a document containing foobar",
            content_snippet="A document containing foobar.",
            permalink="docs/joined-word-reference",
            file_path="docs/joined-word-reference.md",
            type="entity",
            metadata={"note_type": "note"},
            created_at=now,
            updated_at=now,
        )
    )

    query = "foo\u00adbar absentone absenttwo"
    results = await repo.search(search_text=query, allow_relaxed=True)

    assert any(row.id == 79 for row in results)


@pytest.mark.asyncio
async def test_postgres_relaxed_retry_quotes_apostrophe_operands(
    session_maker,
    test_project,
):
    """An apostrophe syntax error does not poison relaxed candidate probes."""
    repo = PostgresSearchRepository(session_maker, project_id=test_project.id)
    now = datetime.now(timezone.utc)
    await repo.index_item(
        SearchIndexRow(
            project_id=test_project.id,
            id=81,
            title="Contraction reference",
            content_stems="can't sunrise",
            content_snippet="Can't miss the sunrise.",
            permalink="docs/contraction-reference",
            file_path="docs/contraction-reference.md",
            type="entity",
            metadata={"note_type": "note"},
            created_at=now,
            updated_at=now,
        )
    )

    query = "can't find sunrise"
    results = await repo.search(search_text=query, allow_relaxed=True)

    assert any(row.id == 81 for row in results)


@pytest.mark.asyncio
async def test_postgres_relaxed_words_the_dictionary_drops_leave_full_coverage(
    session_maker,
    test_project,
):
    """With no searchable relaxed word, only the required script text decides the match."""
    repo = PostgresSearchRepository(session_maker, project_id=test_project.id)
    now = datetime.now(timezone.utc)
    await repo.index_item(
        SearchIndexRow(
            project_id=test_project.id,
            id=82,
            title="Script reference",
            content_stems="生存",
            content_snippet="生存",
            permalink="docs/script-reference",
            file_path="docs/script-reference.md",
            type="entity",
            metadata={"note_type": "note"},
            created_at=now,
            updated_at=now,
        )
    )

    # "whose" fails the strict query; the words left to relax are English stopwords.
    query = PreparedSearchQuery(search_text="whose once further having 生存")
    results = await PostgresFts(session_maker).search(
        repo.scope, query, limit=10, offset=0, allow_relaxed=True, rank_relaxed_by_coverage=True
    )

    assert [(row.id, row.relaxed_coverage) for row in results] == [(82, 1.0)]


@pytest.mark.asyncio
async def test_postgres_search_supports_more_than_one_hundred_operands(
    session_maker,
    test_project,
):
    """Synthetic document vectors do not exceed PostgreSQL's function argument limit."""
    repo = PostgresSearchRepository(session_maker, project_id=test_project.id)
    now = datetime.now(timezone.utc)
    await repo.index_item(
        SearchIndexRow(
            project_id=test_project.id,
            id=80,
            title="Long query reference",
            content_stems="a document containing targetterm",
            content_snippet="A document containing targetterm.",
            permalink="docs/long-query-reference",
            file_path="docs/long-query-reference.md",
            type="entity",
            metadata={"note_type": "note"},
            created_at=now,
            updated_at=now,
        )
    )

    query = " ".join(["targetterm", *(f"absent{index}" for index in range(100))])
    results = await repo.search(search_text=query, allow_relaxed=True)

    assert any(row.id == 80 for row in results)


@pytest.mark.asyncio
@pytest.mark.parametrize("exact_limit", [None, 0], ids=["exact-ranking", "filtered-hnsw"])
async def test_postgres_filtered_vector_search_ranks_only_admitted_chunks(
    session_maker, test_project, monkeypatch, exact_limit
):
    """pgvector ranks only the chunks a filter admits (#1746).

    Thirty archive rows embed exactly onto the query; three notes rows are orthogonal to
    it. A notes-prefix vector search hands the index the filter as an admission and gets
    the notes' chunks back from one query, with no archive chunk spent on the window.
    Three admitted chunks are ranked exactly; a zero threshold forces the filtered HNSW
    scan instead, which must return the same chunks.
    """
    await _skip_if_pgvector_unavailable(session_maker)
    if exact_limit is not None:
        monkeypatch.setattr(pgvector_index_module, "EXACT_ADMISSION_CHUNK_LIMIT", exact_limit)
    app_config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        database_backend=DatabaseBackend.POSTGRES,
        semantic_min_similarity=0.0,
        semantic_vector_k=4,
    )
    repo = PostgresSearchRepository(
        session_maker,
        project_id=test_project.id,
        app_config=app_config,
        embedding_provider=StubEmbeddingProvider(),
    )
    await repo.init_search_index()

    now = datetime.now(timezone.utc)
    archive = list(range(501, 531))
    notes = [541, 542, 543]
    rows = [
        SearchIndexRow(
            project_id=test_project.id,
            id=row_id,
            title=f"Archive {row_id}",
            content_stems="auth token archive",
            content_snippet="auth token archive",
            permalink=f"archive/entry-{row_id}",
            file_path=f"archive/entry-{row_id}.md",
            type=SearchItemType.ENTITY.value,
            entity_id=row_id,
            metadata={"note_type": "note"},
            created_at=now,
            updated_at=now,
        )
        for row_id in archive
    ] + [
        SearchIndexRow(
            project_id=test_project.id,
            id=row_id,
            title=f"Note {row_id}",
            content_stems="schema migration",
            content_snippet="schema migration",
            permalink=f"notes/entry-{row_id}",
            file_path=f"notes/entry-{row_id}.md",
            type=SearchItemType.ENTITY.value,
            entity_id=row_id,
            metadata={"note_type": "note"},
            created_at=now,
            updated_at=now,
        )
        for row_id in notes
    ]
    await repo.bulk_index_items(rows)
    for row_id in archive + notes:
        await repo.sync_entity_vectors(row_id)

    index = repo._semantic_vector_index
    assert isinstance(index, PgVectorIndex)
    search_rows = index.search_rows
    calls: list[dict[str, object]] = []

    async def spy(query, **kwargs):
        search = await search_rows(query, **kwargs)
        calls.append(
            {
                "admission": kwargs["admission"],
                "entities": sorted(m.key.entity_id for m in search.matches),
            }
        )
        return search

    with patch.object(index, "search_rows", spy):
        results = await repo.search(
            search_text="session token auth",
            file_path_prefix="notes",
            retrieval_mode=SearchRetrievalMode.VECTOR,
            limit=3,
        )

    assert sorted(row.id for row in results) == notes
    # The first read is the window; a later one ranks the returned rows' excerpts.
    window = calls[0]
    assert window["admission"] is not None
    assert window["entities"] == notes


def _plan_relations(plan: dict[str, Any]) -> set[str]:
    """Every table an EXPLAIN (FORMAT JSON) plan node reads."""
    relations = {plan["Relation Name"]} if "Relation Name" in plan else set()
    for child in plan.get("Plans", []):
        relations |= _plan_relations(child)
    return relations


@pytest.mark.asyncio
async def test_postgres_admission_count_reads_only_the_chunk_manifest(session_maker, test_project):
    """The filtered-search admission count must not touch the embeddings (#1791).

    It only chooses between exact ranking and the HNSW scan. Joining the embeddings made
    Postgres hash-join both tables whole, which LIMIT cannot stop, so every filtered
    search on a 480k-chunk project read 2.5 GB. The count still counts the admitted
    chunks, and only them.
    """
    await _skip_if_pgvector_unavailable(session_maker)
    app_config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        database_backend=DatabaseBackend.POSTGRES,
    )
    repo = PostgresSearchRepository(
        session_maker,
        project_id=test_project.id,
        app_config=app_config,
        embedding_provider=StubEmbeddingProvider(),
    )
    await repo.init_search_index()
    now = datetime.now(timezone.utc)
    await repo.bulk_index_items(
        [
            SearchIndexRow(
                project_id=test_project.id,
                id=row_id,
                title=f"Admission {row_id}",
                content_stems="auth token archive",
                content_snippet="auth token archive",
                permalink=f"admission/entry-{row_id}",
                file_path=f"admission/entry-{row_id}.md",
                type=SearchItemType.ENTITY.value,
                entity_id=row_id,
                metadata={"note_type": "note"},
                created_at=now,
                updated_at=now,
            )
            for row_id in (601, 602, 603)
        ]
    )
    for row_id in (601, 602, 603):
        await repo.sync_entity_vectors(row_id)

    params: dict[str, object] = {
        "admit_type_0": SearchItemType.ENTITY.value,
        "exact_cap": 10,
    }
    sql = pgvector_index_module.admission_count_sql(
        ProjectScope.single(test_project.id).predicate("c.project_id", params),
        VectorAdmission(predicate="c.source_type IN (:admit_type_0)", params={}),
    )
    async with db.scoped_session(session_maker) as session:
        explained = await session.execute(text(f"EXPLAIN (FORMAT JSON) {sql}"), params)
        plan = explained.scalar_one()[0]["Plan"]
        counted = (await session.execute(text(sql), params)).scalar_one()
        manifest_rows = (
            await session.execute(
                text("SELECT count(*) FROM search_vector_chunks WHERE project_id = :project_id"),
                {"project_id": test_project.id},
            )
        ).scalar_one()

    assert _plan_relations(plan) == {"search_vector_chunks"}
    assert counted == manifest_rows > 0


def _filter_nodes(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Every plan node, depth first."""
    nodes = [plan]
    for child in plan.get("Plans", []):
        nodes.extend(_filter_nodes(child))
    return nodes


@pytest.mark.asyncio
@pytest.mark.parametrize("search_text", ["meeting", "meeting budget review"])
async def test_postgres_text_conditions_run_only_on_candidates(
    session_maker, test_project, search_text
):
    """The costly text conditions apply to the GIN candidates, not the whole scope (#1791).

    The document-vector condition probes the chunk table once per query operand. Postgres
    pushes any condition on a plain table down into that table's scan, so without a fence
    it ran for every row in scope before the candidate join: about 17k chunk probes per
    query on an 8k-note project. Behind the fence it can only run above the join.
    """
    repo = PostgresSearchRepository(session_maker, project_id=test_project.id)
    await repo.init_search_index()
    query = PreparedSearchQuery(search_text=search_text, search_item_types=[SearchItemType.ENTITY])
    compiled = postgres_search_query_module.compile_fts_filter(
        ProjectScope.single(test_project.id), query, allow_relaxed=True
    )
    sql = (
        f"SELECT search_index.id, {compiled.score_expression} AS score "
        f"FROM {compiled.from_clause} WHERE {compiled.where_clause} "
        "ORDER BY score DESC LIMIT 10"
    )
    async with db.scoped_session(session_maker) as session:
        explained = await session.execute(text(f"EXPLAIN (FORMAT JSON) {sql}"), compiled.params)
        plan = explained.scalar_one()[0]["Plan"]

    text_filtered = [
        node
        for node in _filter_nodes(plan)
        if "to_tsvector" in node.get("Filter", "")
        or "document_fts_vector" in node.get("Filter", "")
    ]
    assert text_filtered
    assert {node["Node Type"] for node in text_filtered} == {"Subquery Scan"}


@pytest.mark.asyncio
async def test_postgres_chunk_candidates_use_the_gin_index(session_maker, test_project):
    """Text candidates come from the chunk GIN index, never a chunk table scan (#1791).

    Chunk tsvectors live in TOAST, which the planner does not cost, so it chose a
    sequential scan that detoasted every chunk: 375 MB per query on a 95k-chunk project.
    """
    repo = PostgresSearchRepository(session_maker, project_id=test_project.id)
    await repo.init_search_index()
    query = PreparedSearchQuery(
        search_text="meeting budget review", search_item_types=[SearchItemType.ENTITY]
    )
    compiled = postgres_search_query_module.compile_fts_filter(
        ProjectScope.single(test_project.id), query, allow_relaxed=True
    )
    assert compiled.prefer_index_scans
    sql = f"SELECT search_index.id FROM {compiled.from_clause} WHERE {compiled.where_clause}"
    async with db.scoped_session(session_maker) as session:
        rows = await postgres_search_query_module.execute_fts_statement(
            session,
            f"EXPLAIN (FORMAT JSON) {sql}",
            compiled.params,
            prefer_index_scans=compiled.prefer_index_scans,
            use_savepoint=True,
            restore_planner_setting=True,
        )
    chunk_scans = {
        node["Node Type"]
        for node in _filter_nodes(rows[0][0][0]["Plan"])
        if node.get("Relation Name") == "search_index_fts_chunks"
    }
    assert chunk_scans
    assert "Seq Scan" not in chunk_scans


@pytest.mark.asyncio
@pytest.mark.parametrize("search_text", ["meeting budget", "broken ( query"])
async def test_postgres_fts_leaves_the_callers_session_planning_normally(
    session_maker, test_project, search_text
):
    """Turning sequential scans off is local to the FTS statement, so a caller's session
    plans normally afterwards, whether the statement succeeded or hit a tsquery error."""
    repo = PostgresSearchRepository(session_maker, project_id=test_project.id)
    await repo.init_search_index()
    fts = postgres_search_query_module.PostgresFts(session_maker)
    async with db.scoped_session(session_maker) as session:
        await fts.search(
            ProjectScope.single(test_project.id),
            PreparedSearchQuery(search_text=search_text),
            limit=5,
            offset=0,
            allow_relaxed=True,
            session=session,
        )
        setting = (await session.execute(text("SHOW enable_seqscan"))).scalar_one()
    assert setting == "on"


async def _index_coffee_note(session_maker, project_id: int) -> PostgresSearchRepository:
    repo = PostgresSearchRepository(session_maker, project_id=project_id)
    await repo.init_search_index()
    now = datetime.now(timezone.utc)
    await repo.index_item(
        SearchIndexRow(
            project_id=project_id,
            id=1,
            title="Coffee Brewing",
            content_stems="coffee brewing pour over",
            content_snippet="coffee brewing snippet",
            permalink="docs/coffee-brewing",
            file_path="docs/coffee-brewing.md",
            type="entity",
            entity_id=1,
            metadata={"note_type": "note"},
            created_at=now,
            updated_at=now,
        )
    )
    return repo


def _record_statements(session_maker) -> tuple[list[str], Any]:
    statements: list[str] = []
    engine = session_maker.kw["bind"].sync_engine

    def record(_conn, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    return statements, lambda: event.remove(engine, "before_cursor_execute", record)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "search_text, relaxed_retry",
    [("coffee", False), ("coffee espresso latte", True)],
)
async def test_postgres_fts_on_its_own_session_only_turns_seqscan_off(
    session_maker, test_project, search_text, relaxed_retry
):
    """A session FTS opened for the search runs nothing afterwards, so the planner
    setting is neither read nor restored; it ends with the session's transaction."""
    await _index_coffee_note(session_maker, test_project.id)
    fts = postgres_search_query_module.PostgresFts(session_maker)
    statements, stop = _record_statements(session_maker)
    try:
        rows = await fts.search(
            ProjectScope.single(test_project.id),
            PreparedSearchQuery(search_text=search_text),
            limit=5,
            offset=0,
            allow_relaxed=relaxed_retry,
        )
    finally:
        stop()

    assert [row.permalink for row in rows] == ["docs/coffee-brewing"]
    seqscan = [sql for sql in statements if "enable_seqscan" in sql]
    assert "current_setting('enable_seqscan')" not in " ".join(seqscan)
    if relaxed_retry:
        # The strict attempt matched nothing, so the relaxed retry set it off again.
        assert seqscan == ["SELECT set_config('enable_seqscan', 'off', true)"] * 2
    else:
        assert seqscan == ["SELECT set_config('enable_seqscan', 'off', true)"]


@pytest.mark.asyncio
async def test_postgres_fts_on_a_callers_session_reads_and_restores_seqscan(
    session_maker, test_project
):
    await _index_coffee_note(session_maker, test_project.id)
    fts = postgres_search_query_module.PostgresFts(session_maker)
    statements, stop = _record_statements(session_maker)
    try:
        async with db.scoped_session(session_maker) as session:
            await session.execute(text("SET LOCAL enable_seqscan = off"))
            await fts.search(
                ProjectScope.single(test_project.id),
                PreparedSearchQuery(search_text="coffee"),
                limit=5,
                offset=0,
                session=session,
            )
            # The caller's own setting survives, not the server default.
            setting = (await session.execute(text("SHOW enable_seqscan"))).scalar_one()
    finally:
        stop()

    assert setting == "off"
    seqscan = [sql for sql in statements if "enable_seqscan" in sql and sql.startswith("SELECT")]
    assert len(seqscan) == 3
    assert "current_setting('enable_seqscan')" in seqscan[0]
    assert seqscan[1] == "SELECT set_config('enable_seqscan', 'off', true)"
    assert seqscan[2].startswith("SELECT set_config('enable_seqscan', $1")
