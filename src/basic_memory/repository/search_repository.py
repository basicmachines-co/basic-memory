"""Repository for search operations.

This module provides the search repository interface.
The actual repository implementations are backend-specific:
- SQLiteSearchRepository: Uses FTS5 virtual tables
- PostgresSearchRepository: Uses tsvector/tsquery with GIN indexes
"""

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Callable, List, Optional, Protocol

from sqlalchemy import Result
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from basic_memory.config import BasicMemoryConfig, DatabaseBackend
from basic_memory.repository.embedding_provider_factory import create_embedding_provider
from basic_memory.repository.rerank_provider_factory import create_rerank_provider
from basic_memory.repository.postgres_search_query import PostgresFts
from basic_memory.repository.postgres_search_repository import PostgresSearchRepository
from basic_memory.repository.search_filters import FtsBackend
from basic_memory.repository.search_index_row import SearchIndexRow
from basic_memory.repository.search_reader import (
    Reranking,
    SearchReader,
    SemanticSearch,
    VectorRetrieval,
)
from basic_memory.repository.search_repository_base import ChunkManifestRow, SearchIndexKey
from basic_memory.repository.search_scope import ProjectScope
from basic_memory.repository.search_trace import SearchTraceCollector
from basic_memory.repository.semantic_vector_index_factory import (
    create_semantic_vector_index,
    semantic_embedding_identity,
)
from basic_memory.repository.sqlite_search_query import SQLiteFts
from basic_memory.runtime.vector_sync import VectorSyncBatchResult
from basic_memory.repository.sqlite_search_repository import SQLiteSearchRepository
from basic_memory.schemas.observations import ObservationQuery
from basic_memory.repository.token_budget import TokenBudget
from basic_memory.schemas.search import SearchItemType, SearchRetrievalMode
from basic_memory.temporal import TemporalFilter


class SearchRepository(Protocol):
    """Protocol defining the search repository interface.

    Both SQLite and Postgres implementations must satisfy this protocol.
    """

    session_maker: async_sessionmaker[AsyncSession]

    @property
    def project_id(self) -> int: ...

    @property
    def configured_embedding_model(self) -> str: ...

    @property
    def configured_vector_index(self) -> str: ...

    @property
    def configured_min_similarity(self) -> float: ...

    @property
    def configured_similar_notes_min_similarity(self) -> float: ...

    @property
    def configured_reranker_model(self) -> str | None: ...

    @property
    def configured_reranker_candidates(self) -> int: ...

    async def init_search_index(self) -> None:
        """Initialize the search index schema."""
        ...

    async def get_entity_physical_chunk_keys(self, entity_id: int) -> set[str] | None:
        """Return chunk keys with a live physical vector row, or None when
        physical storage is not inspectable."""
        ...

    async def record_entity_vector_deferrals(
        self,
        *,
        unfinished_entity_ids: set[int],
        completed_entity_ids: set[int],
        pass_started_at: datetime,
    ) -> None:
        """Record which entities a vector sync pass left unfinished."""
        ...

    async def record_entity_embedded_checksums(self, checksums: Mapping[int, str | None]) -> None:
        """Stamp the checksum each listed entity's embeddings now reflect."""
        ...

    async def semantic_effectively_enabled(self) -> bool:
        """Return whether semantic retrieval can actually run right now."""
        ...

    async def load_chunk_token_budget(self) -> TokenBudget | None:
        """Return the token budget vector sync chunks with, or None for the default size."""
        ...

    async def ranked_observations(self, query: ObservationQuery) -> list[SearchIndexRow]:
        """Rank one observation page plus a lookahead row."""
        ...

    async def search(
        self,
        search_text: Optional[str] = None,
        permalink: str | list[str] | None = None,
        permalink_match: str | list[str] | None = None,
        title: Optional[str] = None,
        note_types: Optional[List[str]] = None,
        after_date: Optional[datetime] = None,
        search_item_types: Optional[List[SearchItemType]] = None,
        categories: Optional[List[str]] = None,
        metadata_filters: Optional[dict[str, Any]] = None,
        file_path_prefix: Optional[str] = None,
        temporal: Optional[TemporalFilter] = None,
        retrieval_mode: SearchRetrievalMode = SearchRetrievalMode.FTS,
        min_similarity: Optional[float] = None,
        limit: int = 10,
        offset: int = 0,
        allow_relaxed: bool = False,
        session: AsyncSession | None = None,
        *,
        candidate_keys: Sequence[SearchIndexKey] | None = None,
        display_limit: int | None = None,
        trace: SearchTraceCollector | None = None,
        exclude_projector_owned: bool = False,
    ) -> List[SearchIndexRow]:
        """Search across indexed content."""
        ...

    async def index_item(
        self, search_index_row: SearchIndexRow, session: AsyncSession | None = None
    ) -> None:
        """Index a single item, inside ``session``'s transaction when one is given."""
        ...

    async def replace_entity_rows(
        self, entity_id: int, rows: list[SearchIndexRow], session: AsyncSession
    ) -> None:
        """Publish the full search projection in the caller's transaction."""
        ...

    async def bulk_index_items(
        self, search_index_rows: List[SearchIndexRow], session: AsyncSession | None = None
    ) -> None:
        """Index multiple items in a batch, inside ``session``'s transaction when given."""
        ...

    async def get_entity_search_rows(self, entity_id: int) -> list[SearchIndexRow]:
        """Return every search projection owned by one entity."""
        ...

    async def get_entity_chunk_manifest(self, entity_id: int) -> list[ChunkManifestRow]:
        """Return the stored vector-chunk manifest for one entity."""
        ...

    async def delete_by_permalink(self, permalink: str, search_item_type: SearchItemType) -> None:
        """Delete the row one permalink owns for the given row kind."""
        ...

    async def delete_project_search_rows(self) -> None:
        """Delete every full-text search row owned by this project."""
        ...

    async def delete_by_entity_id(
        self, entity_id: int, session: AsyncSession | None = None
    ) -> None:
        """Delete items by entity ID, inside ``session``'s transaction when one is given."""
        ...

    async def purge_stale_search_rows(self) -> int:
        """Delete full-text rows whose backing database row no longer exists."""
        ...

    async def sync_entity_vectors(self, entity_id: int) -> VectorSyncBatchResult:
        """Sync semantic vector chunks for an entity."""
        ...

    async def delete_entity_vector_rows(self, entity_id: int) -> None:
        """Delete semantic vector chunks and embeddings for one entity."""
        ...

    async def delete_external_entity_vectors(
        self,
        session: AsyncSession,
        entity_ids: Sequence[int],
    ) -> None:
        """Delete DB-first entity vectors through an extension adapter."""
        ...

    async def delete_project_vector_rows(
        self,
        *,
        strict_adapter_cleanup: bool = True,
        session: AsyncSession | None = None,
    ) -> None:
        """Delete all semantic vector chunks and embeddings for this project."""
        ...

    async def delete_stale_vector_rows(self) -> None:
        """Delete semantic vectors whose source entities no longer exist."""
        ...

    async def reconcile_vector_index(self) -> None:
        """Remove adapter vectors that have no current ready manifest row."""
        ...

    async def rebuild_mismatched_vector_storage(
        self, *, allow_shared_storage_rebuild: bool = False
    ) -> None:
        """Recreate backend vector storage that was built for another embedding size.

        ``allow_shared_storage_rebuild`` is True only when the run re-embeds every
        project that shares this database's storage.
        """
        ...

    async def sync_entity_vectors_batch(
        self,
        entity_ids: list[int],
        progress_callback: Optional[Callable[[int, int, int], Any]] = None,
    ) -> VectorSyncBatchResult:
        """Sync semantic vector chunks for a batch of entities."""
        ...

    async def execute_query(self, query, params: dict[str, Any]) -> Result[Any]:
        """Execute a raw SQL query."""
        ...


def create_search_repository(
    session_maker: async_sessionmaker[AsyncSession],
    project_id: int,
    app_config: BasicMemoryConfig,
    database_backend: Optional[DatabaseBackend] = None,
) -> SearchRepository:
    """Factory function to create the appropriate search repository based on database backend.

    Args:
        session_maker: SQLAlchemy async session maker
        project_id: Project ID for the repository
        app_config: Application config from the caller's composition root; backend
            detection and the shared embedding provider both derive from it
        database_backend: Optional explicit backend override

    Returns:
        SearchRepository: Backend-appropriate search repository instance
    """
    config = app_config
    if database_backend is None:
        database_backend = config.database_backend

    # Trigger: every request, sync batch, and project builds its own search repo.
    # Why: each repo __init__ would otherwise call create_embedding_provider(), and
    # the process-wide cache can be bypassed if its key ever drifts (#872), reloading
    # the ~2.3GB ONNX model and leaking memory in onnxruntime's CPU arena.
    # Outcome: resolve the cached singleton here once and inject it, so the provider
    # is the single source of truth across all callers of this factory.
    embedding_provider = create_embedding_provider(config)
    vector_index_name, vector_index = create_semantic_vector_index(
        session_maker=session_maker,
        app_config=config,
        database_backend=database_backend,
        embedding_provider=embedding_provider,
    )
    # Returns None unless reranking is enabled; resolve the cached singleton
    # here so both backends share one process-wide reranker model.
    rerank_provider = create_rerank_provider(config)

    if database_backend == DatabaseBackend.POSTGRES:  # pragma: no cover
        return PostgresSearchRepository(  # pragma: no cover
            session_maker,
            project_id=project_id,
            app_config=app_config,
            embedding_provider=embedding_provider,
            vector_index_name=vector_index_name,
            vector_index=vector_index,
            rerank_provider=rerank_provider,
        )
    else:
        return SQLiteSearchRepository(
            session_maker,
            project_id=project_id,
            app_config=app_config,
            embedding_provider=embedding_provider,
            vector_index_name=vector_index_name,
            vector_index=vector_index,
            rerank_provider=rerank_provider,
        )


def create_search_reader(
    session_maker: async_sessionmaker[AsyncSession],
    scope: ProjectScope,
    app_config: BasicMemoryConfig,
    database_backend: Optional[DatabaseBackend] = None,
) -> SearchReader:
    """Compose the read path over an explicit scope, with no project repository.

    Resolves the same shared embedding provider, vector adapter, and reranker that
    ``create_search_repository`` hands a project repository, so a scoped search runs
    the pipeline a project's own route runs, over a wider scope.
    """
    backend = database_backend or app_config.database_backend
    fts: FtsBackend = (
        PostgresFts(session_maker)
        if backend == DatabaseBackend.POSTGRES
        else SQLiteFts(session_maker)
    )
    embedding_provider = create_embedding_provider(app_config)
    vector_index_name, vector_index = create_semantic_vector_index(
        session_maker=session_maker,
        app_config=app_config,
        database_backend=backend,
        embedding_provider=embedding_provider,
    )
    vector = VectorRetrieval(
        index=vector_index,
        index_name=vector_index_name,
        embedding_provider=embedding_provider,
        embedding_model=semantic_embedding_identity(embedding_provider),
        vector_k=app_config.semantic_vector_k,
        min_similarity=app_config.resolved_semantic_min_similarity(),
    )
    rerank_provider = create_rerank_provider(app_config)
    rerank = (
        Reranking(
            provider=rerank_provider,
            candidates=app_config.reranker_candidates,
            max_document_chars=app_config.reranker_max_document_chars,
        )
        if rerank_provider is not None
        else None
    )
    return SearchReader(scope, fts, SemanticSearch(session_maker, scope, fts, vector, rerank))


__all__ = [
    "SearchRepository",
    "SearchIndexRow",
    "create_search_reader",
    "create_search_repository",
]
