"""SQLite sqlite-vec search repository tests."""

import asyncio
import hashlib
from collections.abc import Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, cast, override
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import event, text

from basic_memory import db
from basic_memory.config import BasicMemoryConfig, DatabaseBackend
from basic_memory.indexing.embedding_index_planning import (
    EmbeddingIndexJobRequest,
    run_embedding_index,
)
from basic_memory.repository.embedding_provider import EmbeddingProvider
from basic_memory.repository.litellm_provider import LiteLLMEmbeddingProvider
from basic_memory.repository.prefixing_provider import PrefixingEmbeddingProvider
from basic_memory.repository import search_repository_base as search_repository_base_module
from basic_memory.repository.search_index_row import SearchIndexRow
from basic_memory.repository import search_reader as search_reader_module
from basic_memory.repository.search_reader import CandidateWindow, SemanticSearch
from basic_memory.repository.search_scope import ProjectScope
from basic_memory.repository.semantic_errors import (
    SemanticVectorIndexExtensionError,
    VectorDimensionsMismatchError,
)
from basic_memory.repository.semantic_vector_index import (
    VectorAdmission,
    VectorDeletion,
    VectorIndexScope,
    VectorKey,
    VectorMatch,
    VectorRecord,
    VectorRowSearch,
)
from basic_memory.repository.semantic_vector_sync import (
    PendingEmbeddingJob,
    PreparedEntityVectorSync,
    StagedVectorDeletion,
)
from basic_memory.repository.sqlite_search_repository import SQLiteSearchRepository
from basic_memory.repository import sqlite_vec_index as sqlite_vec_index_module
from basic_memory.repository.semantic_vector_index_factory import build_vector_index_scope
from basic_memory.repository.sqlite_vec_index import (
    SQLITE_VEC_MAX_K,
    SQLiteVecIndex,
    StoredVectorStorage,
)
from basic_memory.schemas.search import SearchItemType, SearchRetrievalMode


class StubEmbeddingProvider:
    """Deterministic embedding provider for fast repository tests."""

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
    """Same vectors, different model identity to force resync."""

    model_name = "stub-v2"


class WideEmbeddingProvider(StubEmbeddingProvider):
    """The same deterministic vectors, padded to eight dimensions."""

    model_name = "stub-wide"
    dimensions = 8

    @override
    async def embed_query(self, text: str) -> list[float]:
        return [*super()._vectorize(text), 0.0, 0.0, 0.0, 0.0]

    @override
    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [[*StubEmbeddingProvider._vectorize(text), 0.0, 0.0, 0.0, 0.0] for text in texts]


class RecordingVectorIndex:
    """In-memory adapter with injectable write/delete failures."""

    def __init__(self) -> None:
        self.scope = VectorIndexScope(
            namespace="test",
            embedding_identity="test",
            dimensions=4,
        )
        self.records: dict[VectorKey, tuple[float, ...]] = {}
        self.upsert_calls: list[list[VectorRecord]] = []
        self.deleted_entities: list[int] = []
        self.reconcile_calls: list[list[VectorKey]] = []
        self.fail_upsert = False
        self.fail_delete_entity = False
        self.fail_search = False

    async def initialize(self) -> None:
        return None

    async def upsert(self, project_id: int, records: Sequence[VectorRecord]) -> None:
        self.upsert_calls.append(list(records))
        if self.fail_upsert:
            raise RuntimeError("adapter write failed")
        self.records.update({record.key: record.values for record in records})

    async def delete(self, project_id: int, records: Sequence[VectorDeletion]) -> None:
        self.deleted_entities.extend(sorted({record.key.entity_id for record in records}))
        if self.fail_delete_entity:
            raise RuntimeError("adapter delete failed")
        for record in records:
            self.records.pop(record.key, None)

    async def delete_entity(self, project_id: int, entity_id: int) -> None:
        self.deleted_entities.append(entity_id)
        if self.fail_delete_entity:
            raise RuntimeError("adapter delete failed")
        self.records = {
            key: values for key, values in self.records.items() if key.entity_id != entity_id
        }

    async def delete_orphans(self, project_id: int, live_keys: Sequence[VectorKey]) -> None:
        self.reconcile_calls.append(list(live_keys))
        live_key_set = set(live_keys)
        self.records = {key: values for key, values in self.records.items() if key in live_key_set}

    async def search(
        self,
        query: Sequence[float],
        *,
        limit: int,
        projects: ProjectScope,
        admission: VectorAdmission | None = None,
    ) -> list[VectorMatch]:
        if self.fail_search:
            raise RuntimeError("adapter query failed")
        return [VectorMatch(key=key, similarity=1.0) for key in list(self.records)[:limit]]


def _pending_job(
    entity_id: int,
    row_id: int,
    chunk_text: str,
    *,
    chunk_key: str | None = None,
    source_hash: str | None = None,
) -> PendingEmbeddingJob:
    return PendingEmbeddingJob(
        entity_id=entity_id,
        chunk_row_id=row_id,
        chunk_key=chunk_key or f"entity:{entity_id}:0",
        chunk_text=chunk_text,
        source_hash=source_hash or hashlib.sha256(chunk_text.encode("utf-8")).hexdigest(),
    )


def _entity_row(
    *,
    project_id: int,
    row_id: int,
    entity_id: int,
    title: str,
    permalink: str,
    content_stems: str,
) -> SearchIndexRow:
    now = datetime.now(timezone.utc)
    return SearchIndexRow(
        project_id=project_id,
        id=row_id,
        type=SearchItemType.ENTITY.value,
        title=title,
        permalink=permalink,
        file_path=f"{permalink}.md",
        metadata={"note_type": "spec"},
        entity_id=entity_id,
        content_stems=content_stems,
        content_snippet=content_stems,
        created_at=now,
        updated_at=now,
    )


def _vector_chunk_section(heading: str, body: str = "vector sync section body content.") -> str:
    """Build one heading section sized to be its own vector chunk.

    Vector chunks split on headings and the size budget, not per bullet, so
    multi-chunk fixtures use sized heading sections: each is long enough that
    adjacent sections never pack into one chunk, yet short enough to avoid the
    long-section windower, so N sections yield N chunks.
    """
    return f"## {heading}\n" + " ".join([body] * 15)


def _relation_row(
    *,
    project_id: int,
    row_id: int,
    entity_id: int,
    title: str,
    permalink: str,
    relation_type: str,
) -> SearchIndexRow:
    now = datetime.now(timezone.utc)
    return SearchIndexRow(
        project_id=project_id,
        id=row_id,
        type=SearchItemType.RELATION.value,
        title=title,
        permalink=permalink,
        file_path=f"{permalink}.md",
        metadata=None,
        entity_id=entity_id,
        from_id=entity_id,
        relation_type=relation_type,
        created_at=now,
        updated_at=now,
    )


def _enable_semantic(
    search_repository: SQLiteSearchRepository,
    embedding_provider: EmbeddingProvider | None = None,
) -> None:
    try:
        import sqlite_vec  # noqa: F401
    except ImportError:
        pytest.skip("sqlite-vec dependency is required for sqlite vector repository tests.")

    search_repository._semantic_enabled = True
    provider = embedding_provider or StubEmbeddingProvider()
    search_repository._embedding_provider = provider
    search_repository._vector_dimensions = provider.dimensions
    # The repository built its vector index for the default provider; rebuild it for
    # this provider's dimensions.
    search_repository._semantic_vector_index = SQLiteVecIndex(
        search_repository.session_maker,
        build_vector_index_scope(search_repository._app_config, provider),
    )
    search_repository._vector_tables_initialized = False


def _make_sqlite_repo_for_unit_tests() -> SQLiteSearchRepository:
    """Build a SQLite repository without touching a real sqlite-vec install."""
    session_maker = MagicMock()
    app_config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/test"},
        default_project="test-project",
        database_backend=DatabaseBackend.SQLITE,
        semantic_embedding_sync_batch_size=8,
    )
    repo = SQLiteSearchRepository(
        session_maker,
        project_id=1,
        app_config=app_config,
        embedding_provider=StubEmbeddingProvider(),
    )
    repo._vector_tables_initialized = True
    return repo


@pytest.mark.asyncio
async def test_sqlite_vec_tables_are_created_and_rebuilt(search_repository):
    """Repository rebuilds vector schema deterministically on mismatch."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec repository behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()

    async with db.scoped_session(search_repository.session_maker) as session:
        await session.execute(text("DROP TABLE IF EXISTS search_vector_embeddings"))
        await session.execute(text("DROP TABLE IF EXISTS search_vector_chunks"))
        await session.execute(text("CREATE TABLE search_vector_chunks (id INTEGER PRIMARY KEY)"))
        await session.commit()

    search_repository._vector_tables_initialized = False
    await search_repository.sync_entity_vectors(99999)

    async with db.scoped_session(search_repository.session_maker) as session:
        columns_result = await session.execute(text("PRAGMA table_info(search_vector_chunks)"))
        columns = {row[1] for row in columns_result.fetchall()}
        assert columns == {
            "id",
            "entity_id",
            "project_id",
            "chunk_key",
            "chunk_text",
            "source_hash",
            "source_type",
            "source_row_id",
            "chunk_index",
            "entity_fingerprint",
            "embedding_model",
            "vector_index",
            "embedding_status",
            "updated_at",
        }

        table_result = await session.execute(
            text(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND name = 'search_vector_embeddings'"
            )
        )
        assert table_result.scalar_one() == "search_vector_embeddings"


@pytest.mark.asyncio
async def test_sqlite_vec_recreated_storage_invalidates_ready_manifest(search_repository):
    """Recreated empty vec storage must force unchanged chunks back to pending."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec storage recovery is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    index = cast(SQLiteVecIndex, search_repository._semantic_vector_index)

    async with db.scoped_session(search_repository.session_maker) as session:
        await session.execute(
            text(
                "INSERT INTO search_vector_chunks ("
                "id, entity_id, project_id, chunk_key, source_type, source_row_id, chunk_index, chunk_text, source_hash, "
                "entity_fingerprint, embedding_model, vector_index, embedding_status"
                ") VALUES ("
                "905, 905, :project_id, 'entity:905:0', 'entity', 905, 0, 'text', 'hash', "
                "'fingerprint', :embedding_model, 'sqlite-vec', 'ready')"
            ),
            {
                "project_id": search_repository.project_id,
                "embedding_model": search_repository._embedding_model_key(),
            },
        )
        await session.execute(text("DROP TABLE search_vector_embeddings"))
        await session.commit()

    index.invalidate_initialization()
    await index.initialize()

    async with db.scoped_session(search_repository.session_maker) as session:
        result = await session.execute(
            text("SELECT embedding_status FROM search_vector_chunks WHERE id = 905")
        )
        assert result.scalar_one() == "pending"


@pytest.mark.asyncio
async def test_sqlite_legacy_chunk_keys_are_rekeyed_in_place_keeping_vectors(search_repository):
    """A pre-location chunk table is upgraded in place, not rebuilt.

    Rebuilding would drop every embedding and re-embed the whole local database. The
    upgrade keeps each chunk row id, which is how sqlite-vec finds its vector.
    """
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec storage upgrade is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    chunk_text = "decision: Ledger notes stay in plain Markdown"
    source_hash = hashlib.sha256(chunk_text.encode("utf-8")).hexdigest()

    async with db.scoped_session(search_repository.session_maker) as session:
        await search_repository._ensure_sqlite_vec_loaded(session)
        await session.execute(text("DROP TABLE search_vector_chunks"))
        await session.execute(
            text(
                "CREATE TABLE search_vector_chunks ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, entity_id INTEGER NOT NULL, "
                "project_id INTEGER NOT NULL, chunk_key TEXT NOT NULL, "
                "chunk_text TEXT NOT NULL, source_hash TEXT NOT NULL, "
                "entity_fingerprint TEXT NOT NULL, embedding_model TEXT NOT NULL, "
                "vector_index TEXT NOT NULL, embedding_status TEXT NOT NULL, "
                "updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
            )
        )
        await session.execute(
            text(
                "INSERT INTO search_vector_chunks (id, entity_id, project_id, chunk_key, "
                "chunk_text, source_hash, entity_fingerprint, embedding_model, vector_index, "
                "embedding_status) VALUES (920, 9, :project_id, 'observation:77:0', "
                ":chunk_text, :source_hash, 'fingerprint', :embedding_model, 'sqlite-vec', "
                "'ready')"
            ),
            {
                "project_id": search_repository.project_id,
                "chunk_text": chunk_text,
                "source_hash": source_hash,
                "embedding_model": search_repository._embedding_model_key(),
            },
        )
        await session.execute(
            text(
                "INSERT INTO search_vector_embeddings (rowid, project_id, embedding, source_hash) "
                "VALUES (920, :project_id, :embedding, :source_hash)"
            ),
            {
                "project_id": search_repository.project_id,
                "embedding": "[1.0, 0.0, 0.0, 0.0]",
                "source_hash": source_hash,
            },
        )
        await session.commit()

    search_repository._vector_tables_initialized = False
    await search_repository._ensure_vector_tables()

    async with db.scoped_session(search_repository.session_maker) as session:
        await search_repository._ensure_sqlite_vec_loaded(session)
        chunk = (
            await session.execute(
                text(
                    "SELECT chunk_key, source_type, source_row_id, chunk_index "
                    "FROM search_vector_chunks WHERE id = 920"
                )
            )
        ).one()
        vector_rows = (
            await session.execute(
                text("SELECT COUNT(*) FROM search_vector_embeddings WHERE rowid = 920")
            )
        ).scalar_one()

    assert chunk.chunk_key == f"observation:{source_hash}:0"
    assert (chunk.source_type, chunk.source_row_id, chunk.chunk_index) == ("observation", 77, 0)
    assert vector_rows == 1


@pytest.mark.asyncio
async def test_legacy_chunk_manifest_is_upgraded_with_semantic_search_disabled(search_repository):
    """`bm inspect` reads the manifest even when semantic search is off.

    The upgrade therefore runs in init_search_index(), not only in vector setup, which
    never runs when semantic search is disabled or sqlite-vec fails to load.
    """
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("SQLite chunk manifest upgrade is local SQLite-only.")

    async with db.scoped_session(search_repository.session_maker) as session:
        await session.execute(text("DROP TABLE IF EXISTS search_vector_chunks"))
        await session.execute(
            text(
                "CREATE TABLE search_vector_chunks ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, entity_id INTEGER NOT NULL, "
                "project_id INTEGER NOT NULL, chunk_key TEXT NOT NULL, "
                "chunk_text TEXT NOT NULL, source_hash TEXT NOT NULL, "
                "entity_fingerprint TEXT NOT NULL, embedding_model TEXT NOT NULL, "
                "vector_index TEXT NOT NULL, embedding_status TEXT NOT NULL, "
                "updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)"
            )
        )
        await session.execute(
            text(
                "INSERT INTO search_vector_chunks (id, entity_id, project_id, chunk_key, "
                "chunk_text, source_hash, entity_fingerprint, embedding_model, vector_index, "
                "embedding_status) VALUES (930, 31, :project_id, 'entity:31:0', 'text', "
                "'hash', 'fingerprint', 'model', 'sqlite-vec', 'ready')"
            ),
            {"project_id": search_repository.project_id},
        )
        await session.commit()

    search_repository._semantic_enabled = False
    await search_repository.init_search_index()

    manifest = await search_repository.get_entity_chunk_manifest(31)
    assert [(row.source_type, row.source_row_id, row.chunk_index) for row in manifest] == [
        ("entity", 31, 0)
    ]
    assert manifest[0].chunk_key == "entity:hash:0"


@pytest.mark.asyncio
async def test_disabled_semantic_cleanup_deletes_sqlite_vec_rows(search_repository):
    """Project cleanup must not strand sqlite-vec rows when semantic search is disabled."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec storage cleanup is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    embedding_identity = search_repository._embedding_model_key()

    async with db.scoped_session(search_repository.session_maker) as session:
        index = cast(SQLiteVecIndex, search_repository._semantic_vector_index)
        await index._ensure_loaded(session)
        await session.execute(
            text(
                "INSERT INTO search_vector_chunks ("
                "id, entity_id, project_id, chunk_key, source_type, source_row_id, chunk_index, chunk_text, source_hash, "
                "entity_fingerprint, embedding_model, vector_index, embedding_status"
                ") VALUES ("
                "906, 906, :project_id, 'entity:906:0', 'entity', 906, 0, 'text', 'hash', "
                "'fingerprint', :embedding_model, 'sqlite-vec', 'ready')"
            ),
            {
                "project_id": search_repository.project_id,
                "embedding_model": embedding_identity,
            },
        )
        await session.execute(
            text(
                "INSERT INTO search_vector_embeddings (rowid, embedding) VALUES (906, :embedding)"
            ),
            {"embedding": "[1.0, 0.0, 0.0, 0.0]"},
        )
        await session.commit()

    search_repository._semantic_enabled = False
    del search_repository._semantic_vector_index
    await search_repository.delete_project_vector_rows()

    async with db.scoped_session(search_repository.session_maker) as session:
        manifest_count = await session.scalar(
            text("SELECT COUNT(*) FROM search_vector_chunks WHERE project_id = :project_id"),
            {"project_id": search_repository.project_id},
        )
        vector_count = await session.scalar(
            text("SELECT COUNT(*) FROM search_vector_embeddings WHERE rowid = 906")
        )
    assert manifest_count == 0
    assert vector_count == 0


@pytest.mark.asyncio
async def test_sqlite_vec_reconciliation_is_project_scoped(search_repository):
    """Reconciliation removes stale rows without touching another project."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec reconciliation behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    index = cast(SQLiteVecIndex, search_repository._semantic_vector_index)
    embedding_identity = search_repository._embedding_model_key()

    async with db.scoped_session(search_repository.session_maker) as session:
        await index._ensure_loaded(session)
        await session.execute(
            text(
                "INSERT INTO search_vector_chunks ("
                "id, entity_id, project_id, chunk_key, source_type, source_row_id, chunk_index, chunk_text, source_hash, "
                "entity_fingerprint, embedding_model, vector_index, embedding_status"
                ") VALUES ("
                ":id, :entity_id, :project_id, :chunk_key, 'entity', :entity_id, 0, 'text', :source_hash, "
                "'fingerprint', :embedding_model, :vector_index, :embedding_status)"
            ),
            [
                {
                    "id": 901,
                    "entity_id": 901,
                    "project_id": search_repository.project_id,
                    "chunk_key": "entity:901:0",
                    "source_hash": "pending",
                    "embedding_model": embedding_identity,
                    "vector_index": "sqlite-vec",
                    "embedding_status": "pending",
                },
                {
                    "id": 902,
                    "entity_id": 902,
                    "project_id": search_repository.project_id,
                    "chunk_key": "entity:902:0",
                    "source_hash": "ready",
                    "embedding_model": embedding_identity,
                    "vector_index": "sqlite-vec",
                    "embedding_status": "ready",
                },
                {
                    "id": 903,
                    "entity_id": 903,
                    "project_id": search_repository.project_id,
                    "chunk_key": "entity:903:0",
                    "source_hash": "stale",
                    "embedding_model": embedding_identity,
                    "vector_index": "sqlite-vec",
                    "embedding_status": "ready",
                },
                {
                    "id": 904,
                    "entity_id": 904,
                    "project_id": search_repository.project_id,
                    "chunk_key": "entity:904:0",
                    "source_hash": "ready",
                    "embedding_model": "other-model",
                    "vector_index": "sqlite-vec",
                    "embedding_status": "ready",
                },
                {
                    "id": 905,
                    "entity_id": 905,
                    "project_id": search_repository.project_id,
                    "chunk_key": "entity:905:0",
                    "source_hash": "ready",
                    "embedding_model": embedding_identity,
                    "vector_index": "other-index",
                    "embedding_status": "ready",
                },
                {
                    "id": 906,
                    "entity_id": 906,
                    "project_id": search_repository.project_id + 1,
                    "chunk_key": "entity:906:0",
                    "source_hash": "other-project",
                    "embedding_model": "other-model",
                    "vector_index": "other-index",
                    "embedding_status": "pending",
                },
            ],
        )
        await session.execute(
            text(
                "INSERT INTO search_vector_embeddings (rowid, project_id, embedding, source_hash) "
                "VALUES (:rowid, :project_id, :embedding, :source_hash)"
            ),
            [
                {
                    "rowid": rowid,
                    "project_id": (
                        search_repository.project_id
                        if rowid != 906
                        else search_repository.project_id + 1
                    ),
                    "embedding": "[1,0,0,0]",
                    "source_hash": source_hash,
                }
                for rowid, source_hash in (
                    (901, "pending"),
                    (902, "ready"),
                    (903, "stored"),
                    (904, "ready"),
                    (905, "ready"),
                    (906, "other-project"),
                    (907, "orphan"),
                )
            ],
        )
        await session.commit()

    await index.delete_orphans(search_repository.project_id, [])

    async with db.scoped_session(search_repository.session_maker) as session:
        remaining = await session.execute(
            text(
                "SELECT rowid FROM search_vector_embeddings "
                "WHERE rowid IN (901, 902, 903, 904, 905, 906, 907) ORDER BY rowid"
            )
        )
        assert remaining.scalars().all() == [902, 906]


@pytest.mark.asyncio
async def test_sqlite_vec_stale_cleanup_is_not_a_correlated_subquery(search_repository):
    """The stale-vector DELETE must not re-run its subquery for every vec0 row.

    A subquery that reads ``search_vector_embeddings.source_hash`` from the outer
    DELETE is correlated, so SQLite re-evaluates it once per vector row: quadratic
    in vault size, and it held the write lock for minutes on real vaults (#1581).
    The query plan is the stable signal; timing it would be flaky.
    """
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec reconciliation behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    index = cast(SQLiteVecIndex, search_repository._semantic_vector_index)

    stale_deletes: list[tuple[str, Any]] = []

    def record_stale_delete(_conn, _cursor, statement, parameters, _context, _executemany):
        if statement.startswith("DELETE FROM search_vector_embeddings") and "NOT (" in statement:
            stale_deletes.append((statement, parameters))

    async with db.scoped_session(search_repository.session_maker) as session:
        engine = session.get_bind()
    event.listen(engine, "before_cursor_execute", record_stale_delete)
    try:
        await index.delete_orphans(search_repository.project_id, [])
    finally:
        event.remove(engine, "before_cursor_execute", record_stale_delete)

    assert len(stale_deletes) == 1
    statement, parameters = stale_deletes[0]
    async with db.scoped_session(search_repository.session_maker) as session:
        await index._ensure_loaded(session)
        connection = await session.connection()
        plan = await connection.exec_driver_sql(f"EXPLAIN QUERY PLAN {statement}", parameters)
        details = [str(row[3]) for row in plan.fetchall()]

    assert details, "expected a query plan for the stale-vector DELETE"
    assert not any("CORRELATED" in detail for detail in details), details


@pytest.mark.asyncio
async def test_sqlite_vec_search_reads_every_project_in_scope(search_repository):
    """One statement answers a multi-project scope; a single-project scope stays isolated."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec search behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    index = cast(SQLiteVecIndex, search_repository._semantic_vector_index)
    embedding_identity = search_repository._embedding_model_key()
    own_project = search_repository.project_id
    other_project = own_project + 1

    async with db.scoped_session(search_repository.session_maker) as session:
        await index._ensure_loaded(session)
        await session.execute(
            text(
                "INSERT INTO search_vector_chunks ("
                "id, entity_id, project_id, chunk_key, source_type, source_row_id, chunk_index, chunk_text, source_hash, "
                "entity_fingerprint, embedding_model, vector_index, embedding_status"
                ") VALUES ("
                ":id, :entity_id, :project_id, :chunk_key, 'entity', :entity_id, 0, 'text', 'hash', "
                "'fingerprint', :embedding_model, 'sqlite-vec', 'ready')"
            ),
            [
                {
                    "id": 911,
                    "entity_id": 911,
                    "project_id": own_project,
                    "chunk_key": "entity:911:0",
                    "embedding_model": embedding_identity,
                },
                {
                    "id": 912,
                    "entity_id": 912,
                    "project_id": other_project,
                    "chunk_key": "entity:912:0",
                    "embedding_model": embedding_identity,
                },
            ],
        )
        await session.execute(
            text(
                "INSERT INTO search_vector_embeddings (rowid, project_id, embedding, source_hash) "
                "VALUES (:rowid, :project_id, :embedding, 'hash')"
            ),
            [
                {"rowid": 911, "project_id": own_project, "embedding": "[1,0,0,0]"},
                {"rowid": 912, "project_id": other_project, "embedding": "[0,1,0,0]"},
            ],
        )
        await session.commit()

    query = [1.0, 0.0, 0.0, 0.0]
    both = await index.search(
        query, limit=10, projects=ProjectScope.of([other_project, own_project])
    )
    own_only = await index.search(query, limit=10, projects=ProjectScope.single(own_project))
    nothing = await index.search(query, limit=10, projects=ProjectScope.of([]))

    assert [match.key.entity_id for match in both] == [911, 912]
    assert [match.key.entity_id for match in own_only] == [911]
    assert nothing == []


async def _seed_ready_vectors(
    search_repository: SQLiteSearchRepository,
    index: SQLiteVecIndex,
    rows: list[tuple[int, int, str]],
    *,
    partitioned: bool = True,
) -> None:
    """Insert ready manifest rows and their vectors: ``(rowid, project_id, embedding)``."""
    embedding_identity = search_repository._embedding_model_key()
    async with db.scoped_session(search_repository.session_maker) as session:
        await index._ensure_loaded(session)
        await session.execute(
            text(
                "INSERT INTO search_vector_chunks ("
                "id, entity_id, project_id, chunk_key, source_type, source_row_id, chunk_index, chunk_text, source_hash, "
                "entity_fingerprint, embedding_model, vector_index, embedding_status"
                ") VALUES ("
                ":id, :id, :project_id, :chunk_key, 'entity', :id, 0, 'text', 'hash', "
                "'fingerprint', :embedding_model, 'sqlite-vec', 'ready')"
            ),
            [
                {
                    "id": rowid,
                    "project_id": project_id,
                    "chunk_key": f"entity:{rowid}:0",
                    "embedding_model": embedding_identity,
                }
                for rowid, project_id, _embedding in rows
            ],
        )
        if partitioned:
            await session.execute(
                text(
                    "INSERT INTO search_vector_embeddings "
                    "(rowid, project_id, embedding, source_hash) "
                    "VALUES (:rowid, :project_id, :embedding, 'hash')"
                ),
                [
                    {"rowid": rowid, "project_id": project_id, "embedding": embedding}
                    for rowid, project_id, embedding in rows
                ],
            )
        else:
            await session.execute(
                text(
                    "INSERT INTO search_vector_embeddings (rowid, embedding, source_hash) "
                    "VALUES (:rowid, :embedding, 'hash')"
                ),
                [{"rowid": rowid, "embedding": embedding} for rowid, _project, embedding in rows],
            )
        await session.commit()


@pytest.mark.asyncio
async def test_sqlite_vec_scope_is_a_partition_not_a_filter_on_the_nearest(search_repository):
    """A small project fills its window even when a neighbour's vectors sit closer.

    The k nearest across the whole database used to be taken first and the scope
    applied afterwards, so a project holding a few vectors among a large
    neighbour's could get an empty page for a query its own notes answered.
    """
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec search behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    index = cast(SQLiteVecIndex, search_repository._semantic_vector_index)
    small = search_repository.project_id
    large = small + 1

    # The large project's vectors are all nearer the query than the small one's.
    await _seed_ready_vectors(
        search_repository,
        index,
        [(921, large, "[1,0,0,0]"), (922, large, "[0.9,0.1,0,0]"), (923, large, "[0.8,0.2,0,0]")]
        + [(931, small, "[0,1,0,0]"), (932, small, "[0,0,1,0]")],
    )

    nearest_two = await index.search(
        [1.0, 0.0, 0.0, 0.0], limit=2, projects=ProjectScope.single(small)
    )

    assert [match.key.entity_id for match in nearest_two] == [931, 932]


@pytest.mark.asyncio
async def test_search_rows_collapses_chunks_to_their_nearest_rows(search_repository):
    """Many chunks of one note come back as one row, with its best chunks first (#1746).

    Row 501's three chunks are the three nearest chunks. A chunk window of three would
    hold one row; the row search returns the two nearest rows, each with its two best
    chunks, and reads no other row's chunks.
    """
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec search behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    index = cast(SQLiteVecIndex, search_repository._semantic_vector_index)
    project = search_repository.project_id
    # (chunk id, source row, embedding): row 501 nearest, then 502, then 503.
    chunks = [
        (5011, 501, "[1,0,0,0]"),
        (5012, 501, "[1,0.05,0,0]"),
        (5013, 501, "[1,0.1,0,0]"),
        (5021, 502, "[1,0.3,0,0]"),
        (5022, 502, "[1,0.4,0,0]"),
        (5023, 502, "[1,0.5,0,0]"),
        (5031, 503, "[0,1,0,0]"),
    ]
    embedding_identity = search_repository._embedding_model_key()
    async with db.scoped_session(search_repository.session_maker) as session:
        await index._ensure_loaded(session)
        await session.execute(
            text(
                "INSERT INTO search_vector_chunks ("
                "id, entity_id, project_id, chunk_key, source_type, source_row_id, chunk_index, "
                "chunk_text, source_hash, entity_fingerprint, embedding_model, vector_index, "
                "embedding_status) VALUES ("
                ":id, :row, :project_id, :chunk_key, 'entity', :row, 0, 'text', 'hash', "
                "'fingerprint', :embedding_model, 'sqlite-vec', 'ready')"
            ),
            [
                {
                    "id": chunk_id,
                    "row": row,
                    "project_id": project,
                    "chunk_key": f"entity:{row}:{chunk_id}",
                    "embedding_model": embedding_identity,
                }
                for chunk_id, row, _embedding in chunks
            ],
        )
        await session.execute(
            text(
                "INSERT INTO search_vector_embeddings (rowid, project_id, embedding, source_hash) "
                "VALUES (:rowid, :project_id, :embedding, 'hash')"
            ),
            [
                {"rowid": chunk_id, "project_id": project, "embedding": embedding}
                for chunk_id, _row, embedding in chunks
            ],
        )
        await session.commit()

    scope = ProjectScope.single(project)
    nothing = VectorRowSearch(matches=[], truncated=False)
    assert await index.search_rows([], limit=2, chunk_scan=7, projects=scope) == nothing
    assert await index.search_rows([1.0, 0, 0, 0], limit=0, chunk_scan=7, projects=scope) == nothing

    search = await index.search_rows(
        [1.0, 0.0, 0.0, 0.0],
        limit=2,
        chunk_scan=len(chunks),
        projects=scope,
        chunks_per_row=2,
    )
    matches = search.matches

    assert [(match.source_row_id, match.key.chunk_key) for match in matches] == [
        (501, "entity:501:5011"),
        (501, "entity:501:5012"),
        (502, "entity:502:5021"),
        (502, "entity:502:5022"),
    ]
    assert all(match.project_id == project for match in matches)
    assert matches[0].similarity == pytest.approx(1.0)
    assert [match.similarity for match in matches] == sorted(
        (match.similarity for match in matches), reverse=True
    )
    # The scan read as many chunks as it was allowed, so more rows may sit past it.
    assert search.truncated
    # A scan allowed more chunks than exist saw them all.
    wide = await index.search_rows([1.0, 0, 0, 0], limit=2, chunk_scan=100, projects=scope)
    assert not wide.truncated


@pytest.mark.asyncio
async def test_filtered_vector_search_fills_its_window_past_nearer_rejected_rows(
    search_repository,
):
    """Rows the filter rejects can sit in front of the ones it admits without hiding them.

    Twelve archive rows are nearer the query than three notes rows. With a candidate
    window of ten chunks, a filter on the notes prefix used to see ten rejected
    candidates and answer with nothing, although three notes matched.
    """
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec search behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    index = cast(SQLiteVecIndex, search_repository._semantic_vector_index)
    project = search_repository.project_id
    # limit 1 with vector_k 4 sizes the first window at ten chunks.
    search_repository._semantic_vector_k = 4
    search_repository._semantic_min_similarity = 0.0

    nearer = list(range(1101, 1113))
    farther = [1121, 1122, 1123]
    for row_id in nearer:
        await search_repository.index_item(
            _entity_row(
                project_id=project,
                row_id=row_id,
                entity_id=row_id,
                title=f"Archive {row_id}",
                permalink=f"archive/entry-{row_id}",
                content_stems="auth token archive",
            )
        )
    for row_id in farther:
        await search_repository.index_item(
            _entity_row(
                project_id=project,
                row_id=row_id,
                entity_id=row_id,
                title=f"Note {row_id}",
                permalink=f"notes/entry-{row_id}",
                content_stems="schema note",
            )
        )
    # The query embeds to [1,0,0,0]; archive rows sit nearer it than notes rows.
    await _seed_ready_vectors(
        search_repository,
        index,
        [(row_id, project, f"[1,{(row_id - 1100) / 100:.2f},0,0]") for row_id in nearer]
        + [(row_id, project, f"[0.5,1,{(row_id - 1120) / 100:.2f},0]") for row_id in farther],
    )

    results = await search_repository.search(
        search_text="auth",
        file_path_prefix="notes",
        retrieval_mode=SearchRetrievalMode.VECTOR,
        limit=1,
    )

    assert [row.id for row in results] == [1121]


@pytest.mark.asyncio
async def test_filtered_vector_search_ranks_only_admitted_chunks_in_one_read(search_repository):
    """sqlite-vec evaluates the filter inside its KNN: one read, admitted chunks only (#1746).

    Forty archive rows sit nearer the query than three notes rows. The index is handed
    the notes-prefix filter as an admission and returns the notes' chunks alone, nearest
    first, from a single query instead of widening past forty rejected candidates.
    """
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec search behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    index = cast(SQLiteVecIndex, search_repository._semantic_vector_index)
    project = search_repository.project_id
    search_repository._semantic_vector_k = 4
    search_repository._semantic_min_similarity = 0.0

    nearer = list(range(1201, 1241))
    farther = [1251, 1252, 1253]
    for row_id in nearer:
        await search_repository.index_item(
            _entity_row(
                project_id=project,
                row_id=row_id,
                entity_id=row_id,
                title=f"Archive {row_id}",
                permalink=f"archive/entry-{row_id}",
                content_stems="auth token archive",
            )
        )
    for row_id in farther:
        await search_repository.index_item(
            _entity_row(
                project_id=project,
                row_id=row_id,
                entity_id=row_id,
                title=f"Note {row_id}",
                permalink=f"notes/entry-{row_id}",
                content_stems="schema note",
            )
        )
    await _seed_ready_vectors(
        search_repository,
        index,
        [(row_id, project, f"[1,{(row_id - 1200) / 1000:.3f},0,0]") for row_id in nearer]
        + [(row_id, project, f"[0.5,1,{(row_id - 1250) / 100:.2f},0]") for row_id in farther],
    )

    calls: list[dict[str, Any]] = []
    search_rows = index.search_rows

    async def spy(query, **kwargs):
        search = await search_rows(query, **kwargs)
        calls.append(
            {
                "admission": kwargs["admission"],
                "entities": [m.key.entity_id for m in search.matches],
            }
        )
        return search

    with patch.object(index, "search_rows", spy):
        results = await search_repository.search(
            search_text="auth",
            file_path_prefix="notes",
            retrieval_mode=SearchRetrievalMode.VECTOR,
            limit=3,
        )

    assert [row.id for row in results] == farther
    # The first read is the window; any later one ranks the returned rows' excerpts.
    window = calls[0]
    assert window["admission"] is not None
    assert window["entities"] == farther


@pytest.mark.asyncio
async def test_sqlite_vec_partitions_legacy_storage_without_re_embedding(search_repository):
    """Storage from before the partition key is carried over, vectors and readiness intact."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec storage upgrade is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    index = cast(SQLiteVecIndex, search_repository._semantic_vector_index)
    project = search_repository.project_id
    dimensions = search_repository._vector_dimensions

    async with db.scoped_session(search_repository.session_maker) as session:
        await index._ensure_loaded(session)
        await session.execute(text("DROP TABLE search_vector_embeddings"))
        await session.execute(
            text(
                "CREATE VIRTUAL TABLE search_vector_embeddings USING vec0("
                f"embedding float[{dimensions}], +source_hash text)"
            )
        )
        await session.commit()
    await _seed_ready_vectors(
        search_repository,
        index,
        [(941, project, "[1,0,0,0]"), (942, project, "[0,1,0,0]")],
        partitioned=False,
    )

    index.invalidate_initialization()
    await index.initialize()

    async with db.scoped_session(search_repository.session_maker) as session:
        table_sql = await session.scalar(
            text("SELECT sql FROM sqlite_master WHERE name = 'search_vector_embeddings'")
        )
        statuses = await session.execute(
            text("SELECT embedding_status FROM search_vector_chunks WHERE id IN (941, 942)")
        )
        carried = await session.execute(
            text("SELECT rowid, project_id FROM search_vector_embeddings ORDER BY rowid")
        )
    assert table_sql is not None and "project_id integer partition key" in table_sql
    assert statuses.scalars().all() == ["ready", "ready"]
    assert carried.all() == [(941, project), (942, project)]
    found = await index.search([1.0, 0.0, 0.0, 0.0], limit=5, projects=ProjectScope.single(project))
    assert [match.key.entity_id for match in found] == [941, 942]


@pytest.mark.asyncio
async def test_sqlite_vec_delete_requires_pending_source_generation(search_repository):
    """A stale delete cannot remove a same-source vector that is already ready."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec deletion behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    index = cast(SQLiteVecIndex, search_repository._semantic_vector_index)
    key = VectorKey(entity_id=907, chunk_key="entity:907:0")

    async with db.scoped_session(search_repository.session_maker) as session:
        await index._ensure_loaded(session)
        await session.execute(
            text(
                "INSERT INTO search_vector_chunks ("
                "id, entity_id, project_id, chunk_key, source_type, source_row_id, chunk_index, chunk_text, source_hash, "
                "entity_fingerprint, embedding_model, vector_index, embedding_status"
                ") VALUES ("
                "907, 907, :project_id, :chunk_key, 'entity', 907, 0, 'text', 'hash', "
                "'fingerprint', :embedding_model, 'sqlite-vec', 'ready')"
            ),
            {
                "project_id": search_repository.project_id,
                "chunk_key": key.chunk_key,
                "embedding_model": search_repository._embedding_model_key(),
            },
        )
        await session.execute(
            text(
                "INSERT INTO search_vector_embeddings (rowid, embedding, source_hash) "
                "VALUES (907, :embedding, 'hash')"
            ),
            {"embedding": "[1.0, 0.0, 0.0, 0.0]"},
        )
        await session.commit()

    deletion = VectorDeletion(key=key, source_hash="hash")
    await index.delete(search_repository.project_id, [deletion])
    async with db.scoped_session(search_repository.session_maker) as session:
        assert (
            await session.scalar(
                text("SELECT COUNT(*) FROM search_vector_embeddings WHERE rowid = 907")
            )
            == 1
        )
        await session.execute(
            text("UPDATE search_vector_chunks SET embedding_status = 'pending' WHERE id = 907")
        )
        await session.commit()

    await index.delete(search_repository.project_id, [deletion])
    async with db.scoped_session(search_repository.session_maker) as session:
        vector_count = await session.scalar(
            text("SELECT COUNT(*) FROM search_vector_embeddings WHERE rowid = 907")
        )
        manifest_count = await session.scalar(
            text("SELECT COUNT(*) FROM search_vector_chunks WHERE id = 907")
        )
    assert vector_count == 0
    assert manifest_count == 0


@pytest.mark.asyncio
async def test_sqlite_vec_delete_batches_above_expression_depth_limit(search_repository):
    """Deleting more than ~995 pending chunks must not hit SQLITE_MAX_EXPR_DEPTH (#1850)."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec deletion behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    index = cast(SQLiteVecIndex, search_repository._semantic_vector_index)
    project_id = search_repository.project_id
    count = 1200
    deletions: list[VectorDeletion] = []

    async with db.scoped_session(search_repository.session_maker) as session:
        await index._ensure_loaded(session)
        for i in range(count):
            chunk_key = f"entity:1850:{i}"
            row_id = 1850000 + i
            await session.execute(
                text(
                    "INSERT INTO search_vector_chunks ("
                    "id, entity_id, project_id, chunk_key, source_type, source_row_id, "
                    "chunk_index, chunk_text, source_hash, entity_fingerprint, "
                    "embedding_model, vector_index, embedding_status"
                    ") VALUES ("
                    ":id, 1850, :project_id, :chunk_key, 'entity', 1850, :chunk_index, "
                    "'text', 'hash-1850', 'fingerprint', :embedding_model, "
                    "'sqlite-vec', 'pending')"
                ),
                {
                    "id": row_id,
                    "project_id": project_id,
                    "chunk_key": chunk_key,
                    "chunk_index": i,
                    "embedding_model": search_repository._embedding_model_key(),
                },
            )
            await session.execute(
                text(
                    "INSERT INTO search_vector_embeddings (rowid, embedding, source_hash) "
                    "VALUES (:rowid, :embedding, 'hash-1850')"
                ),
                {"rowid": row_id, "embedding": "[1.0, 0.0, 0.0, 0.0]"},
            )
            deletions.append(
                VectorDeletion(
                    key=VectorKey(entity_id=1850, chunk_key=chunk_key),
                    source_hash="hash-1850",
                )
            )
        await session.commit()

    await index.delete(project_id, deletions)

    async with db.scoped_session(search_repository.session_maker) as session:
        remaining_chunks = await session.scalar(
            text(
                "SELECT COUNT(*) FROM search_vector_chunks "
                "WHERE project_id = :project_id AND entity_id = 1850"
            ),
            {"project_id": project_id},
        )
        remaining_embeddings = await session.scalar(
            text("SELECT COUNT(*) FROM search_vector_embeddings WHERE rowid BETWEEN :lo AND :hi"),
            {"lo": 1850000, "hi": 1850000 + count - 1},
        )
    assert remaining_chunks == 0
    assert remaining_embeddings == 0


async def test_sqlite_chunk_upsert_and_delete_lifecycle(search_repository):
    """sync_entity_vectors updates changed chunks and clears vectors when source rows disappear."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec repository behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()

    await search_repository.index_item(
        _entity_row(
            project_id=search_repository.project_id,
            row_id=101,
            entity_id=101,
            title="Auth Design",
            permalink="specs/auth-design",
            content_stems="auth token session login flow",
        )
    )
    await search_repository.sync_entity_vectors(101)

    async with db.scoped_session(search_repository.session_maker) as session:
        initial = await session.execute(
            text(
                "SELECT COUNT(*) FROM search_vector_chunks "
                "WHERE project_id = :project_id AND entity_id = :entity_id"
            ),
            {"project_id": search_repository.project_id, "entity_id": 101},
        )
        assert int(initial.scalar_one()) >= 1

    await search_repository.index_item(
        _entity_row(
            project_id=search_repository.project_id,
            row_id=101,
            entity_id=101,
            title="Auth Design",
            permalink="specs/auth-design",
            content_stems="auth token rotation and session revocation model",
        )
    )
    await search_repository.sync_entity_vectors(101)
    await search_repository.delete_by_entity_id(101)
    await search_repository.sync_entity_vectors(101)

    async with db.scoped_session(search_repository.session_maker) as session:
        chunk_count = await session.execute(
            text(
                "SELECT COUNT(*) FROM search_vector_chunks "
                "WHERE project_id = :project_id AND entity_id = :entity_id"
            ),
            {"project_id": search_repository.project_id, "entity_id": 101},
        )
        assert int(chunk_count.scalar_one()) == 0

        embedding_count = await session.execute(
            text(
                "SELECT COUNT(*) FROM search_vector_embeddings "
                "WHERE rowid IN ("
                "SELECT id FROM search_vector_chunks "
                "WHERE project_id = :project_id AND entity_id = :entity_id"
                ")"
            ),
            {"project_id": search_repository.project_id, "entity_id": 101},
        )
        assert int(embedding_count.scalar_one()) == 0


@pytest.mark.asyncio
async def test_sqlite_rewrite_moves_reused_chunks_in_one_statement(search_repository):
    """A note rewrite repairs only relocated chunks set-based (#1786)."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec repository behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    project_id = search_repository.project_id
    entity_id = 121

    def note_rows(relation_id_base: int, edited: str) -> list[SearchIndexRow]:
        content = "\n\n".join(
            [
                _vector_chunk_section("Auth"),
                _vector_chunk_section("Schema"),
                _vector_chunk_section("Queue", edited),
            ]
        )
        rows = [
            _entity_row(
                project_id=project_id,
                row_id=entity_id,
                entity_id=entity_id,
                title="Rewritten Note",
                permalink="specs/rewritten-note",
                content_stems=content,
            )
        ]
        rows.extend(
            _relation_row(
                project_id=project_id,
                row_id=relation_id_base + index,
                entity_id=entity_id,
                title=f"Rewritten Note links Target {index}",
                permalink=f"specs/rewritten-note/links/target-{index}",
                relation_type="links",
            )
            for index in range(3)
        )
        return rows

    async def manifest() -> dict[str, Any]:
        async with db.scoped_session(search_repository.session_maker) as session:
            result = await session.execute(
                text(
                    "SELECT chunk_key, id, source_type, source_row_id, entity_fingerprint "
                    "FROM search_vector_chunks "
                    "WHERE project_id = :project_id AND entity_id = :entity_id"
                ),
                {"project_id": project_id, "entity_id": entity_id},
            )
            return {row.chunk_key: row for row in result.fetchall()}

    await search_repository.bulk_index_items(note_rows(500, "vector sync section body content."))
    await search_repository.sync_entity_vectors(entity_id)
    before = await manifest()

    # Rewrite: the relation rows are recreated with new ids and one section changes.
    await search_repository.delete_by_entity_id(entity_id)
    await search_repository.bulk_index_items(note_rows(600, "revised section body content."))

    metadata_statements: list[str] = []
    sync_engine = search_repository.session_maker.kw["bind"].sync_engine

    def record_statement(conn, cursor, statement, parameters, context, executemany):
        if "SET entity_fingerprint =" in statement:
            metadata_statements.append(statement)

    event.listen(sync_engine, "before_cursor_execute", record_statement)
    try:
        result = await search_repository.sync_entity_vectors_batch([entity_id])
    finally:
        event.remove(sync_engine, "before_cursor_execute", record_statement)

    assert result.entities_synced == 1
    assert result.embedding_jobs_total == 1
    assert len(metadata_statements) == 1

    after = await manifest()
    reused_keys = set(before) & set(after)
    assert len(reused_keys) == len(after) - 1
    for chunk_key in reused_keys:
        assert after[chunk_key].id == before[chunk_key].id
        if after[chunk_key].source_type == "entity":
            assert after[chunk_key].entity_fingerprint == before[chunk_key].entity_fingerprint
    assert {row.source_row_id for row in after.values() if row.source_type == "relation"} == {
        600,
        601,
        602,
    }

    unchanged = await search_repository.sync_entity_vectors_batch([entity_id])
    assert unchanged.entities_skipped == 1


@pytest.mark.asyncio
async def test_adapter_write_failure_stays_pending_and_retries_idempotently(search_repository):
    """A partial external write must never make an uncommitted vector searchable."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("Semantic manifest behavior is exercised through local SQLite.")

    _enable_semantic(search_repository)
    adapter = RecordingVectorIndex()
    adapter.fail_upsert = True
    search_repository._semantic_vector_index = adapter
    search_repository._semantic_vector_index_name = "recording"
    await search_repository.init_search_index()
    await search_repository.index_item(
        _entity_row(
            project_id=search_repository.project_id,
            row_id=111,
            entity_id=111,
            title="Retryable Adapter Write",
            permalink="specs/retryable-adapter-write",
            content_stems="auth token retry",
        )
    )

    with pytest.raises(RuntimeError, match="adapter write failed"):
        await search_repository.sync_entity_vectors(111)

    async with db.scoped_session(search_repository.session_maker) as session:
        failed_state = await session.execute(
            text(
                "SELECT DISTINCT embedding_status FROM search_vector_chunks "
                "WHERE project_id = :project_id AND entity_id = :entity_id"
            ),
            {"project_id": search_repository.project_id, "entity_id": 111},
        )
        assert failed_state.scalars().all() == ["pending"]

    adapter.fail_upsert = False
    await search_repository.sync_entity_vectors(111)

    async with db.scoped_session(search_repository.session_maker) as session:
        recovered_state = await session.execute(
            text(
                "SELECT DISTINCT vector_index, embedding_status FROM search_vector_chunks "
                "WHERE project_id = :project_id AND entity_id = :entity_id"
            ),
            {"project_id": search_repository.project_id, "entity_id": 111},
        )
        assert recovered_state.all() == [("recording", "ready")]

    assert len(adapter.upsert_calls) == 2
    assert [record.key for record in adapter.upsert_calls[0]] == [
        record.key for record in adapter.upsert_calls[1]
    ]


@pytest.mark.asyncio
async def test_ready_commit_failure_retries_same_stable_adapter_key(
    search_repository,
    monkeypatch,
):
    """An adapter success followed by SQL failure must remain a safe idempotent retry."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("Semantic manifest behavior is exercised through local SQLite.")

    _enable_semantic(search_repository)
    adapter = RecordingVectorIndex()
    search_repository._semantic_vector_index = adapter
    search_repository._semantic_vector_index_name = "recording"
    await search_repository.init_search_index()

    async with db.scoped_session(search_repository.session_maker) as session:
        inserted = await session.execute(
            text(
                "INSERT INTO search_vector_chunks ("
                "entity_id, project_id, chunk_key, source_type, source_row_id, chunk_index, chunk_text, source_hash, "
                "entity_fingerprint, embedding_model, vector_index, embedding_status"
                ") VALUES ("
                ":entity_id, :project_id, :chunk_key, 'entity', :entity_id, 0, :chunk_text, :source_hash, "
                ":entity_fingerprint, :embedding_model, :vector_index, 'pending'"
                ") RETURNING id"
            ),
            {
                "entity_id": 115,
                "project_id": search_repository.project_id,
                "chunk_key": "entity:115:0",
                "chunk_text": "ready commit retry",
                "source_hash": hashlib.sha256(b"ready commit retry").hexdigest(),
                "entity_fingerprint": "fingerprint",
                "embedding_model": search_repository._embedding_model_key(),
                "vector_index": "recording",
            },
        )
        row_id = int(inserted.scalar_one())
        await session.commit()

    original_scoped_session = search_repository_base_module.db.scoped_session
    context_count = 0

    @asynccontextmanager
    async def fail_ready_commit(session_maker):
        nonlocal context_count
        context_count += 1
        async with original_scoped_session(session_maker) as session:
            if context_count == 1:

                async def fail_commit() -> None:
                    raise RuntimeError("ready commit failed")

                monkeypatch.setattr(session, "commit", fail_commit)
            yield session

    monkeypatch.setattr(
        search_repository_base_module.db,
        "scoped_session",
        fail_ready_commit,
    )
    with pytest.raises(RuntimeError, match="ready commit failed"):
        await search_repository._persist_embeddings(
            [_pending_job(115, row_id, "ready commit retry")],
            [[1.0, 0.0, 0.0, 0.0]],
        )
    monkeypatch.setattr(
        search_repository_base_module.db,
        "scoped_session",
        original_scoped_session,
    )

    async with db.scoped_session(search_repository.session_maker) as session:
        failed_status = await session.execute(
            text("SELECT embedding_status FROM search_vector_chunks WHERE id = :row_id"),
            {"row_id": row_id},
        )
        assert failed_status.scalar_one() == "pending"

    await search_repository._persist_embeddings(
        [_pending_job(115, row_id, "ready commit retry")],
        [[1.0, 0.0, 0.0, 0.0]],
    )

    async with db.scoped_session(search_repository.session_maker) as session:
        recovered_status = await session.execute(
            text("SELECT embedding_status FROM search_vector_chunks WHERE id = :row_id"),
            {"row_id": row_id},
        )
        assert recovered_status.scalar_one() == "ready"

    assert len(adapter.upsert_calls) == 2
    assert adapter.upsert_calls[0][0].key == adapter.upsert_calls[1][0].key


@pytest.mark.asyncio
async def test_adapter_delete_failure_stays_pending_until_retry(search_repository):
    """External delete failure preserves non-searchable manifest intent for retry."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("Semantic manifest behavior is exercised through local SQLite.")

    _enable_semantic(search_repository)
    adapter = RecordingVectorIndex()
    search_repository._semantic_vector_index = adapter
    search_repository._semantic_vector_index_name = "recording"
    await search_repository.init_search_index()
    await search_repository.index_item(
        _entity_row(
            project_id=search_repository.project_id,
            row_id=112,
            entity_id=112,
            title="Retryable Adapter Delete",
            permalink="specs/retryable-adapter-delete",
            content_stems="schema migration retry",
        )
    )
    await search_repository.sync_entity_vectors(112)

    adapter.fail_delete_entity = True
    with pytest.raises(RuntimeError, match="adapter delete failed"):
        await search_repository.delete_entity_vector_rows(112)

    async with db.scoped_session(search_repository.session_maker) as session:
        failed_state = await session.execute(
            text(
                "SELECT DISTINCT embedding_status FROM search_vector_chunks "
                "WHERE project_id = :project_id AND entity_id = :entity_id"
            ),
            {"project_id": search_repository.project_id, "entity_id": 112},
        )
        assert failed_state.scalars().all() == ["pending"]

    adapter.fail_delete_entity = False
    await search_repository.delete_entity_vector_rows(112)

    async with db.scoped_session(search_repository.session_maker) as session:
        row_count = await session.execute(
            text(
                "SELECT COUNT(*) FROM search_vector_chunks "
                "WHERE project_id = :project_id AND entity_id = :entity_id"
            ),
            {"project_id": search_repository.project_id, "entity_id": 112},
        )
        assert row_count.scalar_one() == 0

    assert adapter.deleted_entities == [112, 112]


@pytest.mark.asyncio
@pytest.mark.parametrize("delete_entity_vectors", [False, True])
async def test_staged_delete_preserves_newer_source_generation(
    search_repository,
    delete_entity_vectors,
):
    """A stale finalizer must not delete a newer stable-key vector or manifest."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("Semantic manifest concurrency is exercised through local SQLite.")

    _enable_semantic(search_repository)
    adapter = RecordingVectorIndex()
    search_repository._semantic_vector_index = adapter
    search_repository._semantic_vector_index_name = "recording"
    await search_repository.init_search_index()
    await search_repository.index_item(
        _entity_row(
            project_id=search_repository.project_id,
            row_id=116,
            entity_id=116,
            title="Generation Delete Race",
            permalink="specs/generation-delete-race",
            content_stems="old semantic generation",
        )
    )
    await search_repository.sync_entity_vectors(116)

    async with db.scoped_session(search_repository.session_maker) as session:
        manifest = await session.execute(
            text(
                "SELECT id, chunk_key, source_hash, vector_index "
                "FROM search_vector_chunks "
                "WHERE project_id = :project_id AND entity_id = :entity_id"
            ),
            {"project_id": search_repository.project_id, "entity_id": 116},
        )
        old_row = manifest.mappings().one()
        await session.execute(
            text(
                "UPDATE search_vector_chunks "
                "SET source_hash = 'new-source-hash', embedding_status = 'ready' "
                "WHERE id = :row_id"
            ),
            {"row_id": old_row["id"]},
        )
        await session.commit()

    key = VectorKey(entity_id=116, chunk_key=str(old_row["chunk_key"]))
    adapter.records[key] = (0.0, 0.0, 0.0, 1.0)
    await search_repository._finalize_prepared_vector_deletions(
        PreparedEntityVectorSync(
            entity_id=116,
            sync_start=0.0,
            source_rows_count=0,
            embedding_jobs=[],
            delete_entity_vectors=delete_entity_vectors,
            stale_chunk_ids=[] if delete_entity_vectors else [int(old_row["id"])],
            staged_deletions=[
                StagedVectorDeletion(
                    row_id=int(old_row["id"]),
                    chunk_key=str(old_row["chunk_key"]),
                    source_hash=str(old_row["source_hash"]),
                    vector_index=str(old_row["vector_index"]),
                )
            ],
        )
    )

    async with db.scoped_session(search_repository.session_maker) as session:
        current = await session.execute(
            text(
                "SELECT source_hash, embedding_status FROM search_vector_chunks WHERE id = :row_id"
            ),
            {"row_id": old_row["id"]},
        )
        assert current.one() == ("new-source-hash", "ready")
    assert adapter.records[key] == (0.0, 0.0, 0.0, 1.0)
    assert adapter.deleted_entities == []


@pytest.mark.asyncio
async def test_adapter_matches_hydrate_only_current_ready_manifest_rows(search_repository):
    """Stale external matches fail closed unless SQL says the current row is ready."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("Semantic manifest behavior is exercised through local SQLite.")

    _enable_semantic(search_repository)
    adapter = RecordingVectorIndex()
    search_repository._semantic_vector_index = adapter
    search_repository._semantic_vector_index_name = "recording"
    await search_repository.init_search_index()
    await search_repository.index_item(
        _entity_row(
            project_id=search_repository.project_id,
            row_id=113,
            entity_id=113,
            title="Manifest Authority",
            permalink="specs/manifest-authority",
            content_stems="queue worker task",
        )
    )
    await search_repository.sync_entity_vectors(113)
    adapter.records[VectorKey(entity_id=999, chunk_key="foreign:999:0")] = (
        1.0,
        0.0,
        0.0,
        0.0,
    )

    ready_results = await search_repository.search(
        search_text="queue worker",
        retrieval_mode=SearchRetrievalMode.VECTOR,
    )
    assert {result.entity_id for result in ready_results} == {113}

    await search_repository.reconcile_vector_index()
    assert set(adapter.records) == set(adapter.reconcile_calls[0])
    assert {key.entity_id for key in adapter.records} == {113}

    adapter.fail_search = True
    with pytest.raises(RuntimeError, match="adapter query failed"):
        await search_repository.search(
            search_text="queue worker",
            retrieval_mode=SearchRetrievalMode.VECTOR,
        )
    adapter.fail_search = False

    async with db.scoped_session(search_repository.session_maker) as session:
        await session.execute(
            text(
                "UPDATE search_vector_chunks SET embedding_status = 'pending' "
                "WHERE project_id = :project_id AND entity_id = :entity_id"
            ),
            {"project_id": search_repository.project_id, "entity_id": 113},
        )
        await session.commit()

    pending_results = await search_repository.search(
        search_text="queue worker",
        retrieval_mode=SearchRetrievalMode.VECTOR,
    )
    assert pending_results == []


@pytest.mark.asyncio
async def test_external_vector_index_switch_preserves_manifest_ownership(search_repository):
    """Changing an external adapter identity must retain the old cleanup route."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("Semantic manifest behavior is exercised through local SQLite.")

    _enable_semantic(search_repository)
    adapter = RecordingVectorIndex()
    search_repository._semantic_vector_index = adapter
    search_repository._semantic_vector_index_name = "recording-a"
    await search_repository.init_search_index()
    await search_repository.index_item(
        _entity_row(
            project_id=search_repository.project_id,
            row_id=114,
            entity_id=114,
            title="Index Switch",
            permalink="specs/index-switch",
            content_stems="database semantic index switch",
        )
    )
    await search_repository.sync_entity_vectors(114)

    search_repository._semantic_vector_index_name = "recording-b"
    with pytest.raises(SemanticVectorIndexExtensionError, match="recording-a"):
        await search_repository.sync_entity_vectors(114)

    async with db.scoped_session(search_repository.session_maker) as session:
        state = await session.execute(
            text(
                "SELECT DISTINCT vector_index, embedding_status FROM search_vector_chunks "
                "WHERE project_id = :project_id AND entity_id = :entity_id"
            ),
            {"project_id": search_repository.project_id, "entity_id": 114},
        )
        assert state.all() == [("recording-a", "ready")]

    assert len(adapter.upsert_calls) == 1


@pytest.mark.asyncio
async def test_sqlite_vector_sync_skips_unchanged_and_reembeds_changed_content(search_repository):
    """SQLite vector sync tracks new, changed, unchanged, and model-changed entities."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec repository behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()

    await search_repository.index_item(
        _entity_row(
            project_id=search_repository.project_id,
            row_id=111,
            entity_id=111,
            title="Auth and Schema Notes",
            permalink="specs/auth-and-schema",
            content_stems=(f"{_vector_chunk_section('Auth')}\n\n{_vector_chunk_section('Schema')}"),
        )
    )

    new_result = await search_repository.sync_entity_vectors_batch([111])
    assert new_result.entities_synced == 1
    assert new_result.entities_skipped == 0
    assert new_result.chunks_total >= 2
    assert new_result.chunks_skipped == 0
    assert new_result.embedding_jobs_total == new_result.chunks_total

    async with db.scoped_session(search_repository.session_maker) as session:
        stored_rows = await session.execute(
            text(
                "SELECT entity_fingerprint, embedding_model "
                "FROM search_vector_chunks "
                "WHERE project_id = :project_id AND entity_id = :entity_id"
            ),
            {"project_id": search_repository.project_id, "entity_id": 111},
        )
        metadata_rows = stored_rows.fetchall()
        assert metadata_rows
        assert len({row.entity_fingerprint for row in metadata_rows}) == 1
        assert len({row.embedding_model for row in metadata_rows}) == 1
        assert metadata_rows[0].embedding_model == "StubEmbeddingProvider:stub:4"

    unchanged_result = await search_repository.sync_entity_vectors_batch([111])
    assert unchanged_result.entities_synced == 1
    assert unchanged_result.entities_skipped == 1
    assert unchanged_result.embedding_jobs_total == 0
    assert unchanged_result.queue_wait_seconds_total == pytest.approx(0.0, abs=0.01)
    assert unchanged_result.chunks_skipped == unchanged_result.chunks_total

    await search_repository.index_item(
        _entity_row(
            project_id=search_repository.project_id,
            row_id=111,
            entity_id=111,
            title="Auth and Schema Notes",
            permalink="specs/auth-and-schema",
            content_stems=(
                f"{_vector_chunk_section('Auth')}\n\n"
                f"{_vector_chunk_section('Schema', 'revised vector section body content.')}"
            ),
        )
    )
    changed_result = await search_repository.sync_entity_vectors_batch([111])
    assert changed_result.entities_synced == 1
    assert changed_result.entities_skipped == 0
    assert changed_result.embedding_jobs_total >= 1
    assert changed_result.chunks_skipped >= 1
    assert changed_result.embedding_jobs_total < changed_result.chunks_total

    _enable_semantic(search_repository, StubEmbeddingProviderV2())
    model_changed_result = await search_repository.sync_entity_vectors_batch([111])
    assert model_changed_result.entities_synced == 1
    assert model_changed_result.entities_skipped == 0
    assert model_changed_result.chunks_skipped == 0
    assert model_changed_result.embedding_jobs_total == model_changed_result.chunks_total

    _enable_semantic(
        search_repository,
        PrefixingEmbeddingProvider(
            StubEmbeddingProviderV2(),
            document_prefix="doc: ",
            query_prefix="query: ",
        ),
    )
    prefix_changed_result = await search_repository.sync_entity_vectors_batch([111])
    assert prefix_changed_result.entities_synced == 1
    assert prefix_changed_result.entities_skipped == 0
    assert prefix_changed_result.chunks_skipped == 0
    assert prefix_changed_result.embedding_jobs_total == prefix_changed_result.chunks_total


@pytest.mark.asyncio
async def test_sqlite_stale_prefetched_prepare_does_not_publish_an_obsolete_chunk(
    search_repository, monkeypatch
):
    """A prepare plan read before a newer sync finished must not publish old text (#1734)."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec repository behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()

    async def write_source(body: str) -> None:
        await search_repository.index_item(
            _entity_row(
                project_id=search_repository.project_id,
                row_id=121,
                entity_id=121,
                title="Prepare Race",
                permalink="specs/prepare-race",
                content_stems=body,
            )
        )

    await write_source("Initial generation")
    await search_repository.sync_entity_vectors_batch([121])
    await write_source("Old captured generation")

    # Pause the older sync after its shared read closed, before it takes the write lock.
    paused = asyncio.Event()
    resume = asyncio.Event()
    original_scope = search_repository._prepare_entity_write_scope
    first_entry = True

    @asynccontextmanager
    async def pause_first_prepare():
        nonlocal first_entry
        if first_entry:
            first_entry = False
            paused.set()
            await resume.wait()
        async with original_scope():
            yield

    monkeypatch.setattr(search_repository, "_prepare_entity_write_scope", pause_first_prepare)
    older = asyncio.create_task(search_repository.sync_entity_vectors_batch([121]))
    await asyncio.wait_for(paused.wait(), timeout=10)

    await write_source("New completed generation")
    newer = await search_repository.sync_entity_vectors_batch([121])
    assert newer.entities_synced == 1

    resume.set()
    await asyncio.wait_for(older, timeout=10)

    async with db.scoped_session(search_repository.session_maker) as session:
        manifest_rows = (
            await session.execute(
                text(
                    "SELECT id FROM search_vector_chunks "
                    "WHERE project_id = :project_id AND entity_id = :entity_id"
                ),
                {"project_id": search_repository.project_id, "entity_id": 121},
            )
        ).fetchall()
    # The note has one chunk of current text; the older plan's chunk is not published.
    assert len(manifest_rows) == 1
    unchanged = await search_repository.sync_entity_vectors_batch([121])
    assert unchanged.embedding_jobs_total == 0


def test_sqlite_embedding_model_key_includes_litellm_role_settings():
    """LiteLLM role changes should invalidate previously embedded document chunks."""
    repo = _make_sqlite_repo_for_unit_tests()
    repo._embedding_provider = LiteLLMEmbeddingProvider(
        model_name="nvidia_nim/nvidia/embed-qa-4",
        dimensions=1024,
        document_input_type="passage",
        query_input_type="query",
    )
    passage_query_key = repo._embedding_model_key()

    repo._embedding_provider = LiteLLMEmbeddingProvider(
        model_name="nvidia_nim/nvidia/embed-qa-4",
        dimensions=1024,
        document_input_type="document",
        query_input_type="query",
    )
    document_query_key = repo._embedding_model_key()

    assert passage_query_key != document_query_key
    assert "document_input_type=passage" in passage_query_key
    assert "query_input_type=query" in passage_query_key


def test_sqlite_embedding_model_key_ignores_litellm_api_base():
    """LiteLLM endpoint routing is not part of stored vector identity."""
    repo = _make_sqlite_repo_for_unit_tests()
    repo._embedding_provider = LiteLLMEmbeddingProvider(dimensions=3)
    default_endpoint_key = repo._embedding_model_key()

    repo._embedding_provider = LiteLLMEmbeddingProvider(
        dimensions=3,
        api_base="http://token@example.test/v1",
    )
    custom_endpoint_key = repo._embedding_model_key()

    assert default_endpoint_key == custom_endpoint_key
    assert "api_base" not in custom_endpoint_key
    assert "token@example.test" not in custom_endpoint_key


def test_sqlite_embedding_model_key_includes_literal_prefixes():
    """Literal prefixes change vector semantics and must invalidate stored chunks."""
    repo = _make_sqlite_repo_for_unit_tests()
    repo._embedding_provider = PrefixingEmbeddingProvider(
        StubEmbeddingProvider(),
        document_prefix="title: none | text: ",
        query_prefix="task: search result | query: ",
    )

    key = repo._embedding_model_key()

    assert key.startswith("PrefixingEmbeddingProvider:StubEmbeddingProvider:stub:4:")
    assert f"document_prefix_sha256={hashlib.sha256(b'title: none | text: ').hexdigest()}" in key
    assert (
        f"query_prefix_sha256={hashlib.sha256(b'task: search result | query: ').hexdigest()}" in key
    )
    assert "title: none | text: " not in key
    assert "task: search result | query: " not in key


@pytest.mark.asyncio
async def test_sqlite_prepare_window_uses_shared_reads_and_serialized_write_scope(monkeypatch):
    """SQLite should batch read-side prepare work but serialize write-side mutations."""
    repo = _make_sqlite_repo_for_unit_tests()

    fetched_windows: list[list[int]] = []
    active_write_scopes = 0
    max_active_write_scopes = 0
    write_scope_entries = 0
    sessions: list[AsyncMock] = []

    async def _stub_fetch_source_rows(session, entity_ids: list[int]):
        fetched_windows.append(list(entity_ids))
        return {entity_id: [object()] for entity_id in entity_ids}

    async def _stub_fetch_existing_rows(session, entity_ids: list[int]):
        return {entity_id: [] for entity_id in entity_ids}

    def _stub_build_chunk_records(source_rows):
        return [
            {
                "chunk_key": "entity:1:0",
                "chunk_text": "chunk text",
                "source_hash": "hash",
                "source_type": "entity",
                "source_row_id": 1,
                "chunk_index": 0,
            }
        ]

    @asynccontextmanager
    async def _track_write_scope():
        nonlocal active_write_scopes, max_active_write_scopes, write_scope_entries
        async with repo._sqlite_prepare_write_lock:
            write_scope_entries += 1
            active_write_scopes += 1
            max_active_write_scopes = max(max_active_write_scopes, active_write_scopes)
            try:
                yield
            finally:
                active_write_scopes -= 1

    async def _stub_upsert(
        session,
        *,
        entity_id: int,
        scheduled_records,
        existing_by_key,
        entity_fingerprint: str,
        embedding_model: str,
    ):
        await asyncio.sleep(0)
        return [
            _pending_job(
                entity_id,
                entity_id * 100,
                scheduled_records[0]["chunk_text"],
                chunk_key=scheduled_records[0]["chunk_key"],
                source_hash=scheduled_records[0]["source_hash"],
            )
        ]

    @asynccontextmanager
    async def fake_scoped_session(session_maker):
        session = AsyncMock()
        sessions.append(session)
        yield session

    monkeypatch.setattr(
        "basic_memory.repository.search_repository_base.db.scoped_session",
        fake_scoped_session,
    )
    monkeypatch.setattr(repo, "_prepare_vector_session", AsyncMock())
    monkeypatch.setattr(repo, "_fetch_prepare_window_source_rows", _stub_fetch_source_rows)
    monkeypatch.setattr(repo, "_fetch_prepare_window_existing_rows", _stub_fetch_existing_rows)
    monkeypatch.setattr(
        repo, "_fetch_prepare_window_projector_owned_entity_ids", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(repo, "_build_chunk_records", _stub_build_chunk_records)
    monkeypatch.setattr(repo, "_prepare_entity_write_scope", _track_write_scope)
    monkeypatch.setattr(repo, "_upsert_scheduled_chunk_records", _stub_upsert)

    prepared = await repo._prepare_entity_vector_jobs_window([1, 2])
    prepared_results = [result for result in prepared if not isinstance(result, BaseException)]

    # One shared read for the window, then one re-read under the write lock (#1734).
    assert fetched_windows == [[1, 2], [1, 2]]
    assert [result.entity_id for result in prepared_results] == [1, 2]
    assert max_active_write_scopes == 1
    assert write_scope_entries == 1
    assert [session.commit.await_count for session in sessions] == [0, 1]


@pytest.mark.asyncio
async def test_sqlite_prepare_window_does_not_deadlock_when_vec_loading_inside_write_scope(
    monkeypatch,
):
    """SQLite should keep vec loading and prepare writes on separate locks."""
    repo = _make_sqlite_repo_for_unit_tests()

    async def _stub_fetch_source_rows(session, entity_ids: list[int]):
        return {entity_id: [object()] for entity_id in entity_ids}

    async def _stub_fetch_existing_rows(session, entity_ids: list[int]):
        return {entity_id: [] for entity_id in entity_ids}

    def _stub_build_chunk_records(source_rows):
        return [
            {
                "chunk_key": "entity:1:0",
                "chunk_text": "chunk text",
                "source_hash": "hash",
                "source_type": "entity",
                "source_row_id": 1,
                "chunk_index": 0,
            }
        ]

    async def _stub_prepare_vector_session(session):
        # Trigger: SQLite prepare writes call _prepare_vector_session() after
        # entering the write scope.
        # Why: vec loading still needs a lock, but reusing the write lock here
        # would deadlock before the first entity completes.
        # Outcome: this regression test proves the two concerns stay separate.
        async with repo._sqlite_vec_load_lock:
            await asyncio.sleep(0)

    async def _stub_upsert(
        session,
        *,
        entity_id: int,
        scheduled_records,
        existing_by_key,
        entity_fingerprint: str,
        embedding_model: str,
    ):
        return [
            _pending_job(
                entity_id,
                entity_id * 100,
                scheduled_records[0]["chunk_text"],
                chunk_key=scheduled_records[0]["chunk_key"],
                source_hash=scheduled_records[0]["source_hash"],
            )
        ]

    @asynccontextmanager
    async def fake_scoped_session(session_maker):
        yield AsyncMock()

    monkeypatch.setattr(
        "basic_memory.repository.search_repository_base.db.scoped_session",
        fake_scoped_session,
    )
    monkeypatch.setattr(repo, "_fetch_prepare_window_source_rows", _stub_fetch_source_rows)
    monkeypatch.setattr(repo, "_fetch_prepare_window_existing_rows", _stub_fetch_existing_rows)
    monkeypatch.setattr(
        repo, "_fetch_prepare_window_projector_owned_entity_ids", AsyncMock(return_value=set())
    )
    monkeypatch.setattr(repo, "_build_chunk_records", _stub_build_chunk_records)
    monkeypatch.setattr(repo, "_prepare_vector_session", _stub_prepare_vector_session)
    monkeypatch.setattr(repo, "_upsert_scheduled_chunk_records", _stub_upsert)

    prepared = await asyncio.wait_for(repo._prepare_entity_vector_jobs_window([1]), timeout=1.0)
    prepared_results = [result for result in prepared if not isinstance(result, BaseException)]

    assert len(prepared_results) == 1
    assert prepared_results[0].entity_id == 1


@pytest.mark.asyncio
async def test_sqlite_vector_search_returns_ranked_entities(search_repository):
    """Vector mode ranks entities using sqlite-vec nearest-neighbor search."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec repository behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    await search_repository.bulk_index_items(
        [
            _entity_row(
                project_id=search_repository.project_id,
                row_id=201,
                entity_id=201,
                title="Authentication Decisions",
                permalink="specs/authentication",
                content_stems="login session token refresh auth design",
            ),
            _entity_row(
                project_id=search_repository.project_id,
                row_id=202,
                entity_id=202,
                title="Database Migrations",
                permalink="specs/migrations",
                content_stems="alembic sqlite postgres schema migration ddl",
            ),
        ]
    )
    await search_repository.sync_entity_vectors(201)
    await search_repository.sync_entity_vectors(202)

    results = await search_repository.search(
        search_text="session token auth",
        retrieval_mode=SearchRetrievalMode.VECTOR,
        limit=5,
        offset=0,
    )

    assert results
    assert results[0].permalink == "specs/authentication"
    assert all(result.type == SearchItemType.ENTITY.value for result in results)


@pytest.mark.asyncio
async def test_sqlite_vector_search_survives_cross_type_id_collision(search_repository):
    """Entity and relation rows sharing one numeric id must both hydrate (#982).

    Entity, observation, and relation rows carry ids from independent
    auto-increment sequences, so search_index rows of different types routinely
    share the same numeric id. Keying vector hydration by bare id collapsed
    colliding hits into one dict slot and silently dropped the other result.
    """
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec repository behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    await search_repository.bulk_index_items(
        [
            _entity_row(
                project_id=search_repository.project_id,
                row_id=7,
                entity_id=701,
                title="Auth Token Design",
                permalink="specs/auth-token-design",
                content_stems="auth token session login design",
            ),
            # Same numeric id as the entity row above, different row type.
            _relation_row(
                project_id=search_repository.project_id,
                row_id=7,
                entity_id=702,
                title="login flow relates to auth token design",
                permalink="specs/login-flow/relates-to/auth-token-design",
                relation_type="relates_to",
            ),
        ]
    )
    await search_repository.sync_entity_vectors(701)
    await search_repository.sync_entity_vectors(702)

    results = await search_repository.search(
        search_text="session token auth",
        retrieval_mode=SearchRetrievalMode.VECTOR,
        limit=5,
        offset=0,
    )

    # Both rows match the query; both share id=7 and must survive hydration.
    assert len(results) == 2
    assert {result.type for result in results} == {
        SearchItemType.ENTITY.value,
        SearchItemType.RELATION.value,
    }
    entity_result = next(r for r in results if r.type == SearchItemType.ENTITY.value)
    assert entity_result.permalink == "specs/auth-token-design"

    # The type filter must keep the entity even though a relation shares its id.
    filtered = await search_repository.search(
        search_text="session token auth",
        search_item_types=[SearchItemType.ENTITY],
        retrieval_mode=SearchRetrievalMode.VECTOR,
        limit=5,
        offset=0,
    )
    assert [r.permalink for r in filtered] == ["specs/auth-token-design"]


@pytest.mark.asyncio
async def test_sqlite_hybrid_search_combines_fts_and_vector(search_repository):
    """Hybrid mode fuses FTS and vector results with score-based fusion."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec repository behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    await search_repository.bulk_index_items(
        [
            _entity_row(
                project_id=search_repository.project_id,
                row_id=301,
                entity_id=301,
                title="Task Queue Worker",
                permalink="specs/task-queue-worker",
                content_stems="queue worker retries async processing",
            ),
            _entity_row(
                project_id=search_repository.project_id,
                row_id=302,
                entity_id=302,
                title="Search Index Notes",
                permalink="specs/search-index",
                content_stems="fts bm25 ranking vector search hybrid rrf",
            ),
        ]
    )
    await search_repository.sync_entity_vectors(301)
    await search_repository.sync_entity_vectors(302)

    results = await search_repository.search(
        search_text="hybrid vector search",
        retrieval_mode=SearchRetrievalMode.HYBRID,
        limit=5,
        offset=0,
    )

    assert results
    assert any(result.permalink == "specs/search-index" for result in results)


@pytest.mark.asyncio
async def test_run_vector_query_caps_k_at_sqlite_vec_limit(search_repository, monkeypatch):
    """The sqlite-vec adapter caps k while preserving the requested outer limit.

    sqlite-vec raises OperationalError when k > 4096. The candidate_limit
    passed from the base class can exceed this for large projects, so
    _run_vector_query clamps k while keeping the outer LIMIT unclamped.
    """
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec k limit is SQLite-specific.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()

    index = cast(SQLiteVecIndex, search_repository._semantic_vector_index)
    captured_params: list[dict[str, Any]] = []
    session = AsyncMock()

    async def capturing_execute(stmt, params=None):
        if params and "vector_k" in params:
            captured_params.append(dict(params))
        mock_result = MagicMock()
        mock_result.mappings.return_value.all.return_value = []
        return mock_result

    @asynccontextmanager
    async def fake_scoped_session(_session_maker):
        yield session

    session.execute = capturing_execute
    monkeypatch.setattr(sqlite_vec_index_module.db, "scoped_session", fake_scoped_session)
    monkeypatch.setattr(index, "_ensure_loaded", AsyncMock())
    query_embedding = [0.1] * search_repository._vector_dimensions

    await index.search(query_embedding, limit=10000, projects=search_repository.scope)

    assert captured_params == [
        {
            "query": "[0.1, 0.1, 0.1, 0.1]",
            "vector_k": SQLITE_VEC_MAX_K,
            "scope_0": search_repository.project_id,
            "embedding_identity": search_repository._embedding_model_key(),
            "limit": 10000,
        }
    ]

    captured_params.clear()
    await index.search(query_embedding, limit=500, projects=search_repository.scope)
    assert captured_params[0]["vector_k"] == 500
    assert captured_params[0]["limit"] == 500


@pytest.mark.asyncio
async def test_embedding_index_reports_only_chunks_actually_embedded(search_repository):
    """A first sync reports embedded chunks; an unchanged re-sync reports zero.

    Work units bill on chunks sent to the embedder, so chunks the sync skips as
    unchanged must not count.
    """
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec repository behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    await search_repository.index_item(
        _entity_row(
            project_id=search_repository.project_id,
            row_id=121,
            entity_id=121,
            title="Worker Queue",
            permalink="specs/worker-queue",
            content_stems="async worker queue task scheduling and retries",
        )
    )
    request = EmbeddingIndexJobRequest(project_id=search_repository.project_id, entity_id=121)

    first = await run_embedding_index(request, vector_sync=search_repository)
    second = await run_embedding_index(request, vector_sync=search_repository)

    assert first.chunks_embedded > 0
    assert second.chunks_embedded == 0


@pytest.mark.asyncio
async def test_sqlite_vec_load_failure_falls_back_to_keyword_search(search_repository, monkeypatch):
    """A sqlite-vec binary that fails to load must not abort startup (#711).

    Extension loading exists here, but an incompatible wheel or a SQLite build that
    denies loading makes load_extension raise OperationalError. With no config flag
    left to turn semantic search off, startup has to fall back to keyword-only.
    """
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec loading is local SQLite-only.")
    import sqlite_vec

    # Injected: a loadable path that does not exist, as a broken wheel would leave.
    monkeypatch.setattr(sqlite_vec, "loadable_path", lambda: "/nonexistent/vec0")

    await search_repository.init_search_index()

    assert search_repository._semantic_enabled is False
    assert await search_repository.semantic_effectively_enabled() is False


@pytest.mark.asyncio
async def test_returned_rows_quote_their_own_best_chunks_and_ranking_reads_no_text(
    search_repository,
):
    """Text is fetched only for returned rows, and excerpts never depend on the window (#1746).

    One long note owns eight chunks; only its best sits inside the ten-chunk window,
    behind which twenty other notes' chunks crowd out its other seven. The returned
    excerpt still quotes the note's five chunks nearest the query, ranked against the
    note itself, while the candidate rows the ranking read carried no note text.
    """
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec search behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    index = cast(SQLiteVecIndex, search_repository._semantic_vector_index)
    project = search_repository.project_id
    # limit 1 with vector_k 2 sizes the window at ten chunks.
    search_repository._semantic_vector_k = 2
    search_repository._semantic_min_similarity = 0.0

    long_note = 3000
    long_row = _entity_row(
        project_id=project,
        row_id=long_note,
        entity_id=long_note,
        title="Long note",
        permalink="notes/long",
        content_stems="auth",
    )
    await search_repository.index_item(replace(long_row, content_snippet="body " * 1000))
    others = list(range(3101, 3121))
    for row_id in others:
        await search_repository.index_item(
            _entity_row(
                project_id=project,
                row_id=row_id,
                entity_id=row_id,
                title=f"Other {row_id}",
                permalink=f"notes/other-{row_id}",
                content_stems="auth",
            )
        )
    await _seed_ready_vectors(
        search_repository,
        index,
        [(row_id, project, f"[1,{0.10 + (row_id - 3100) / 100:.2f},0,0]") for row_id in others],
    )
    # The long note's chunks: chunk 0 nearest of all, chunks 1-7 behind every other note.
    embedding_identity = search_repository._embedding_model_key()
    async with db.scoped_session(search_repository.session_maker) as session:
        for chunk in range(8):
            chunk_id = 4000 + chunk
            await session.execute(
                text(
                    "INSERT INTO search_vector_chunks (id, entity_id, project_id, chunk_key, "
                    "source_type, source_row_id, chunk_index, chunk_text, source_hash, "
                    "entity_fingerprint, embedding_model, vector_index, embedding_status) "
                    "VALUES (:id, :entity_id, :project_id, :chunk_key, 'entity', :row_id, "
                    ":chunk, :chunk_text, 'hash', 'fingerprint', :model, 'sqlite-vec', 'ready')"
                ),
                {
                    "id": chunk_id,
                    "entity_id": long_note,
                    "project_id": project,
                    "chunk_key": f"entity:long:{chunk}",
                    "row_id": long_note,
                    "chunk": chunk,
                    "chunk_text": f"passage {chunk}",
                    "model": embedding_identity,
                },
            )
            similarity_axis = 0.01 if chunk == 0 else 0.5 + chunk * 0.05
            await session.execute(
                text(
                    "INSERT INTO search_vector_embeddings (rowid, project_id, embedding, "
                    "source_hash) VALUES (:rowid, :project_id, :embedding, 'hash')"
                ),
                {
                    "rowid": chunk_id,
                    "project_id": project,
                    "embedding": f"[1,{similarity_axis:.2f},0,0]",
                },
            )

    fetched_rows: list[SearchIndexRow] = []
    fetch_rows = SemanticSearch._fetch_search_index_rows_by_ids

    async def spy(self, row_ids):
        rows = await fetch_rows(self, row_ids)
        fetched_rows.extend(rows.values())
        return rows

    with patch.object(SemanticSearch, "_fetch_search_index_rows_by_ids", spy):
        [result] = await search_repository.search(
            search_text="auth", retrieval_mode=SearchRetrievalMode.VECTOR, limit=1
        )

    assert result.id == long_note
    # Its five nearest chunks, although the window read only chunk 0.
    assert result.matched_chunk_text == "\n---\n".join(f"passage {i}" for i in range(5))
    assert result.content_snippet == ("body " * 1000)[:4000]
    assert result.content_length == len("body " * 1000)
    # The ranking's candidate rows carried lengths, never text.
    assert fetched_rows
    assert all(row.content_snippet is None for row in fetched_rows)
    assert all(row.content_snippet_length is not None for row in fetched_rows)

    # Excerpt ranking batches notes under its chunk budget and skips a note that has no
    # ready chunks. A budget of two puts the eight-chunk note in a batch of its own.
    semantic = search_repository._semantic_search()
    chunkless = replace(long_row, id=3999, entity_id=3999, permalink="notes/chunkless")
    other = _entity_row(
        project_id=project,
        row_id=others[0],
        entity_id=others[0],
        title="Other",
        permalink="notes/other",
        content_stems="auth",
    )
    window = CandidateWindow({}, {}, {}, 0, query_embedding=(1.0, 0.0, 0.0, 0.0))
    with patch.object(search_reader_module, "EXCERPT_RANKING_CHUNK_BUDGET", 2):
        excerpts = await semantic._excerpt_chunk_keys([long_row, chunkless, other], window, None)

    assert [key.chunk_key for key in excerpts[("entity", long_note)]] == [
        f"entity:long:{i}" for i in range(5)
    ]
    assert [key.chunk_key for key in excerpts[("entity", others[0])]] == [f"entity:{others[0]}:0"]
    assert ("entity", 3999) not in excerpts


# Above SQLITE_MAX_EXPR_DEPTH (1000) when one statement ORs every generation (#2209).
_LARGE_MANIFEST_SIZE = 1400


async def _insert_large_ready_manifest(
    search_repository: SQLiteSearchRepository,
    *,
    entity_id: int,
    vector_index: str,
) -> list[StagedVectorDeletion]:
    """Insert one entity's ready manifest rows and return their exact generations.

    The first row then moves to a newer source hash, so it must survive any
    cleanup of the returned generations.
    """
    first_row_id = entity_id * 1000
    generations = [
        StagedVectorDeletion(
            row_id=first_row_id + index,
            chunk_key=f"entity:{entity_id}:{index}",
            source_hash=f"hash-{entity_id}",
            vector_index=vector_index,
        )
        for index in range(_LARGE_MANIFEST_SIZE)
    ]
    async with db.scoped_session(search_repository.session_maker) as session:
        await session.execute(
            text(
                "INSERT INTO search_vector_chunks ("
                "id, entity_id, project_id, chunk_key, source_type, source_row_id, "
                "chunk_index, chunk_text, source_hash, entity_fingerprint, "
                "embedding_model, vector_index, embedding_status"
                ") VALUES ("
                ":id, :entity_id, :project_id, :chunk_key, 'entity', :entity_id, "
                ":chunk_index, 'text', :source_hash, 'fingerprint', :embedding_model, "
                ":vector_index, 'ready')"
            ),
            [
                {
                    "id": generation.row_id,
                    "entity_id": entity_id,
                    "project_id": search_repository.project_id,
                    "chunk_key": generation.chunk_key,
                    "chunk_index": index,
                    "source_hash": generation.source_hash,
                    "embedding_model": search_repository._embedding_model_key(),
                    "vector_index": vector_index,
                }
                for index, generation in enumerate(generations)
            ],
        )
        await session.execute(
            text("UPDATE search_vector_chunks SET source_hash = 'hash-newer' WHERE id = :id"),
            {"id": first_row_id},
        )
        await session.commit()
    return generations


async def _manifest_status_counts(
    search_repository: SQLiteSearchRepository, entity_id: int
) -> dict[str, int]:
    async with db.scoped_session(search_repository.session_maker) as session:
        result = await session.execute(
            text(
                "SELECT embedding_status, COUNT(*) FROM search_vector_chunks "
                "WHERE project_id = :project_id AND entity_id = :entity_id "
                "GROUP BY embedding_status"
            ),
            {"project_id": search_repository.project_id, "entity_id": entity_id},
        )
        return {str(status): int(count) for status, count in result.all()}


@pytest.mark.asyncio
async def test_stage_vector_deletions_batches_above_expression_depth_limit(search_repository):
    """Staging more than ~995 expected deletions must not hit SQLITE_MAX_EXPR_DEPTH (#2209)."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("SQLite expression-depth limit is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    expected = await _insert_large_ready_manifest(
        search_repository, entity_id=2209, vector_index="sqlite-vec"
    )

    async with db.scoped_session(search_repository.session_maker) as session:
        staged = await search_repository._delete_entity_chunks(
            session, 2209, expected_deletions=expected + expected[:10]
        )
        await session.commit()

    assert sorted(item.row_id for item in staged) == [
        generation.row_id for generation in expected[1:]
    ]
    assert await _manifest_status_counts(search_repository, 2209) == {
        "pending": _LARGE_MANIFEST_SIZE - 1,
        "ready": 1,
    }


@pytest.mark.asyncio
async def test_external_finalize_batches_above_expression_depth_limit(search_repository):
    """Finalizing a large external-adapter deletion must not hit SQLITE_MAX_EXPR_DEPTH.

    Staging alone succeeding is not enough: finalize locks and deletes the same
    generations, and a failure there leaves the rows pending forever.
    """
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("SQLite expression-depth limit is local SQLite-only.")

    _enable_semantic(search_repository)
    adapter = RecordingVectorIndex()
    search_repository._semantic_vector_index = adapter
    search_repository._semantic_vector_index_name = "recording"
    await search_repository.init_search_index()
    expected = await _insert_large_ready_manifest(
        search_repository, entity_id=2210, vector_index="recording"
    )
    adapter.records.update(
        {
            VectorKey(entity_id=2210, chunk_key=generation.chunk_key): (0.0, 0.0, 0.0, 1.0)
            for generation in expected
        }
    )

    async with db.scoped_session(search_repository.session_maker) as session:
        staged = await search_repository._delete_entity_chunks(
            session, 2210, expected_deletions=expected
        )
        await session.commit()
    await search_repository._finalize_prepared_vector_deletions(
        PreparedEntityVectorSync(
            entity_id=2210,
            sync_start=0.0,
            source_rows_count=0,
            embedding_jobs=[],
            delete_entity_vectors=True,
            staged_deletions=staged,
        )
    )

    # Only the row whose generation moved on keeps its manifest row and vector.
    assert await _manifest_status_counts(search_repository, 2210) == {"ready": 1}
    assert list(adapter.records) == [VectorKey(entity_id=2210, chunk_key=expected[0].chunk_key)]


async def _vector_storage_snapshot(
    search_repository: SQLiteSearchRepository,
    *,
    partitioned: bool = True,
) -> tuple[str, list[tuple[int, ...]], list[tuple[int, str, str]]]:
    """Read vec storage's declaration, its rows, and each manifest identity/status.

    Storage from before the partition-key upgrade has no ``project_id`` column, so its
    rows are read by ``rowid`` alone.
    """
    async with db.scoped_session(search_repository.session_maker) as session:
        await search_repository._ensure_sqlite_vec_loaded(session)
        vector_sql = (
            await session.execute(
                text(
                    "SELECT sql FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'search_vector_embeddings'"
                )
            )
        ).scalar()
        vector_rows = (
            (
                await session.execute(
                    text(
                        "SELECT rowid, project_id FROM search_vector_embeddings ORDER BY rowid"
                        if partitioned
                        else "SELECT rowid FROM search_vector_embeddings ORDER BY rowid"
                    )
                )
            )
            .mappings()
            .all()
        )
        vectors: list[tuple[int, ...]] = (
            [(int(row["rowid"]), int(row["project_id"])) for row in vector_rows]
            if partitioned
            else [(int(row["rowid"]),) for row in vector_rows]
        )
        chunks = [
            (int(row["id"]), str(row["chunk_key"]), str(row["embedding_status"]))
            for row in (
                await session.execute(
                    text(
                        "SELECT id, chunk_key, embedding_status FROM search_vector_chunks "
                        "ORDER BY id"
                    )
                )
            )
            .mappings()
            .all()
        ]
    return str(vector_sql or ""), vectors, chunks


@pytest.mark.asyncio
async def test_sqlite_vec_dimension_mismatch_preserves_vectors_and_names_both_dimensions(
    search_repository,
):
    """A model swap must cost no vectors: initialization reports it instead (#2365).

    Initializing used to drop vec storage and flip every project's manifest rows to
    pending whenever the configured dimension differed from the table's. A search-only
    reindex never embeds anything, so a 1024-dimensional database really did lose every
    vector to a 384-dimensional model.
    """
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec search behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    index = cast(SQLiteVecIndex, search_repository._semantic_vector_index)
    own_project = search_repository.project_id
    other_project = own_project + 1
    await _seed_ready_vectors(
        search_repository,
        index,
        [(601, own_project, "[1,0,0,0]"), (602, other_project, "[0,1,0,0]")],
    )
    stored_before = await _vector_storage_snapshot(search_repository)
    configured = search_repository._vector_dimensions
    mismatched = SQLiteVecIndex(
        search_repository.session_maker,
        VectorIndexScope(namespace="test", embedding_identity="test", dimensions=configured + 4),
    )

    with pytest.raises(VectorDimensionsMismatchError) as raised:
        await mismatched.initialize()

    message = str(raised.value)
    assert f"holds {configured}-dimensional vectors" in message
    assert f"produces {configured + 4}" in message
    assert "bm reindex --embeddings --full" in message
    assert "Nothing was deleted" in message
    # Nothing moved: same declaration, same vectors, same chunk identities and status.
    assert await _vector_storage_snapshot(search_repository) == stored_before
    assert stored_before[1] == [(601, own_project), (602, other_project)]
    assert stored_before[2] == [
        (601, "entity:601:0", "ready"),
        (602, "entity:602:0", "ready"),
    ]
    # The failure left initialization unmarked, so a later call re-checks and still refuses.
    with pytest.raises(VectorDimensionsMismatchError):
        await mismatched.initialize()

    matches = await index.search(
        [1.0, 0.0, 0.0, 0.0], limit=5, projects=ProjectScope.single(own_project)
    )
    assert [match.key.entity_id for match in matches] == [601]


@pytest.mark.asyncio
async def test_sqlite_vec_matching_dimensions_initialize_is_a_no_op(search_repository):
    """Validating storage that already matches keeps every ready vector (#2365)."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec search behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    index = cast(SQLiteVecIndex, search_repository._semantic_vector_index)
    project = search_repository.project_id
    await _seed_ready_vectors(search_repository, index, [(611, project, "[1,0,0,0]")])
    stored_before = await _vector_storage_snapshot(search_repository)

    same_dimensions = SQLiteVecIndex(
        search_repository.session_maker,
        build_vector_index_scope(search_repository._app_config, StubEmbeddingProvider()),
    )
    await same_dimensions.initialize()

    assert await _vector_storage_snapshot(search_repository) == stored_before
    matches = await same_dimensions.search(
        [1.0, 0.0, 0.0, 0.0], limit=5, projects=ProjectScope.single(project)
    )
    assert [match.key.entity_id for match in matches] == [611]


@pytest.mark.asyncio
async def test_sqlite_vec_initialize_creates_storage_on_a_fresh_database(search_repository):
    """Storage that does not exist yet is created at the configured size, quietly."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec search behavior is local SQLite-only.")

    fresh = SQLiteVecIndex(
        search_repository.session_maker,
        VectorIndexScope(namespace="test", embedding_identity="test", dimensions=6),
    )

    assert await fresh.stored_storage() is None
    await fresh.initialize()
    assert await fresh.stored_storage() == StoredVectorStorage(dimensions=6, partitioned=True)

    async with db.scoped_session(search_repository.session_maker) as session:
        vector_sql = (
            await session.execute(
                text(
                    "SELECT sql FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'search_vector_embeddings'"
                )
            )
        ).scalar()
        vector_rows = (
            await session.execute(text("SELECT COUNT(*) FROM search_vector_embeddings"))
        ).scalar()
    assert "float[6]" in str(vector_sql)
    assert vector_rows == 0


@pytest.mark.asyncio
async def test_sqlite_vec_explicit_rebuild_recreates_mismatched_storage(search_repository):
    """The deliberate rebuild path recreates storage at the new size (#2365)."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec search behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    index = cast(SQLiteVecIndex, search_repository._semantic_vector_index)
    project = search_repository.project_id
    await _seed_ready_vectors(search_repository, index, [(621, project, "[1,0,0,0]")])
    wider = search_repository._vector_dimensions + 4
    mismatched = SQLiteVecIndex(
        search_repository.session_maker,
        VectorIndexScope(namespace="test", embedding_identity="test", dimensions=wider),
    )

    await mismatched.initialize(rebuild_on_dimension_mismatch=True)

    vector_sql, vectors, chunks = await _vector_storage_snapshot(search_repository)
    assert f"float[{wider}]" in vector_sql
    assert vectors == []
    # The manifest rows survive as pending work, so the rebuild knows what to re-embed.
    assert chunks == [(621, "entity:621:0", "pending")]

    # A repository configured for the new size converges on that storage without raising.
    _enable_semantic(search_repository, WideEmbeddingProvider())
    await search_repository.rebuild_mismatched_vector_storage()
    await search_repository._ensure_vector_tables()

    assert await _vector_storage_snapshot(search_repository) == (vector_sql, [], chunks)


async def _seed_neighbour_project(repository, project_repository) -> int:
    """Create a real second project row, as another local project would be."""
    async with db.scoped_session(repository.session_maker) as session:
        neighbour = await project_repository.create(
            session,
            {
                "name": "Neighbour Project",
                "description": "",
                "path": "/tmp/neighbour",
                "is_active": True,
                "is_default": False,
            },
        )
    return neighbour.id


@pytest.mark.asyncio
async def test_sqlite_vec_project_rebuild_refuses_to_drop_another_projects_vectors(
    search_repository, project_repository
):
    """A project-scoped rebuild must not discard a neighbour's vectors (#2365).

    The vec0 table is one table for every project that shares the database, typed by a
    single vector size. Recreating it at the configured size while another project still
    holds vectors there deleted them, and a `bm reindex --embeddings --full --project X`
    run only ever re-embeds X.
    """
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec search behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    index = cast(SQLiteVecIndex, search_repository._semantic_vector_index)
    own_project = search_repository.project_id
    neighbour_project = await _seed_neighbour_project(search_repository, project_repository)
    await _seed_ready_vectors(
        search_repository,
        index,
        [(631, own_project, "[1,0,0,0]"), (632, neighbour_project, "[0,1,0,0]")],
    )
    stored_before = await _vector_storage_snapshot(search_repository)

    _enable_semantic(search_repository, WideEmbeddingProvider())

    with pytest.raises(VectorDimensionsMismatchError) as raised:
        await search_repository.rebuild_mismatched_vector_storage()

    message = str(raised.value)
    assert "holds 4-dimensional vectors" in message
    assert "produces 8" in message
    assert "Neighbour Project" in message
    assert "Nothing was deleted" in message
    assert "bm reindex --embeddings --full" in message
    # Nothing moved: same declaration, both projects' vectors, same chunk identities.
    assert await _vector_storage_snapshot(search_repository) == stored_before
    assert stored_before[1] == [(631, own_project), (632, neighbour_project)]
    assert stored_before[2] == [
        (631, "entity:631:0", "ready"),
        (632, "entity:632:0", "ready"),
    ]


@pytest.mark.asyncio
async def test_sqlite_vec_legacy_storage_refuses_to_drop_another_projects_vectors(
    search_repository, project_repository
):
    """Pre-#1558 storage has no project_id column, so owners come from the manifest.

    A database last opened before the partition-key upgrade stores
    ``vec0(embedding float[N], +source_hash text)``. Reading ``project_id`` off that
    table raised ``no such column: e.project_id``, so the guard's refusal never reached
    the operator and the project-scoped command died with a traceback on exactly the
    databases it exists for.
    """
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec search behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    index = cast(SQLiteVecIndex, search_repository._semantic_vector_index)
    own_project = search_repository.project_id
    neighbour_project = await _seed_neighbour_project(search_repository, project_repository)
    dimensions = search_repository._vector_dimensions

    # The declaration a pre-partition-key database has on disk.
    async with db.scoped_session(search_repository.session_maker) as session:
        await index._ensure_loaded(session)
        await session.execute(text("DROP TABLE search_vector_embeddings"))
        await session.execute(
            text(
                "CREATE VIRTUAL TABLE search_vector_embeddings USING vec0("
                f"embedding float[{dimensions}], +source_hash text)"
            )
        )
        await session.commit()
    await _seed_ready_vectors(
        search_repository,
        index,
        [(661, own_project, "[1,0,0,0]"), (662, neighbour_project, "[0,1,0,0]")],
        partitioned=False,
    )
    # A vector whose manifest row is gone names no owner, so it blocks the rebuild too.
    async with db.scoped_session(search_repository.session_maker) as session:
        await session.execute(
            text(
                "INSERT INTO search_vector_embeddings (rowid, embedding, source_hash) "
                "VALUES (669, '[0,0,1,0]', 'unclaimed')"
            )
        )
        await session.commit()
    stored_before = await _vector_storage_snapshot(search_repository, partitioned=False)

    _enable_semantic(search_repository, WideEmbeddingProvider())

    with pytest.raises(VectorDimensionsMismatchError) as raised:
        await search_repository.rebuild_mismatched_vector_storage()

    message = str(raised.value)
    assert "holds 4-dimensional vectors" in message
    assert "produces 8" in message
    assert "Neighbour Project" in message
    assert "an unclaimed vector row" in message
    assert "Nothing was deleted" in message
    assert "bm reindex --embeddings --full" in message
    # Nothing moved: the unpartitioned declaration, all three vectors, both statuses.
    assert (await _vector_storage_snapshot(search_repository, partitioned=False)) == stored_before
    assert stored_before[1] == [(661,), (662,), (669,)]
    assert stored_before[2] == [
        (661, "entity:661:0", "ready"),
        (662, "entity:662:0", "ready"),
    ]


@pytest.mark.asyncio
async def test_sqlite_vec_database_wide_rebuild_may_recreate_shared_storage(
    search_repository, project_repository
):
    """A run that re-embeds every project may recreate the shared storage (#2365).

    `bm reindex --embeddings --full` with no `--project` walks every local project, so
    recreating storage is what it is for: the neighbour's manifest rows become pending
    work it re-embeds, rather than vectors silently dropped behind its back.
    """
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec search behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    index = cast(SQLiteVecIndex, search_repository._semantic_vector_index)
    own_project = search_repository.project_id
    neighbour_project = await _seed_neighbour_project(search_repository, project_repository)
    await _seed_ready_vectors(
        search_repository,
        index,
        [(641, own_project, "[1,0,0,0]"), (642, neighbour_project, "[0,1,0,0]")],
    )

    _enable_semantic(search_repository, WideEmbeddingProvider())
    await search_repository.rebuild_mismatched_vector_storage(allow_shared_storage_rebuild=True)

    vector_sql, vectors, chunks = await _vector_storage_snapshot(search_repository)
    assert "float[8]" in vector_sql
    assert vectors == []
    # Both projects are owed a re-embed, so neither silently loses its manifest rows.
    assert chunks == [
        (641, "entity:641:0", "pending"),
        (642, "entity:642:0", "pending"),
    ]


@pytest.mark.asyncio
async def test_sqlite_vec_scoped_rebuild_recreates_storage_when_no_other_project_holds_vectors(
    search_repository,
):
    """A lone project's own rebuild is deliberate, so it may recreate storage (#2365).

    Nothing else holds vectors in the shared table, so there is no neighbour's data to
    protect and the project-scoped `--full` rebuild proceeds.
    """
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("sqlite-vec search behavior is local SQLite-only.")

    _enable_semantic(search_repository)
    await search_repository.init_search_index()
    index = cast(SQLiteVecIndex, search_repository._semantic_vector_index)
    project = search_repository.project_id
    await _seed_ready_vectors(search_repository, index, [(651, project, "[1,0,0,0]")])

    _enable_semantic(search_repository, WideEmbeddingProvider())
    await search_repository.rebuild_mismatched_vector_storage()

    vector_sql, vectors, chunks = await _vector_storage_snapshot(search_repository)
    assert "float[8]" in vector_sql
    assert vectors == []
    assert chunks == [(651, "entity:651:0", "pending")]
