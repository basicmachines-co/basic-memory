"""SQLite FTS5-based search repository implementation."""

import asyncio
import sqlite3
from collections.abc import Sequence
from contextlib import asynccontextmanager
from typing import override, List

from loguru import logger
from sqlalchemy import inspect as sa_inspect, text
from sqlalchemy.exc import OperationalError as SAOperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.config import BasicMemoryConfig, ConfigManager
from basic_memory.models.search import (
    CHUNK_LOCATION_COLUMNS,
    CREATE_SEARCH_INDEX,
    SQLITE_SEARCH_VECTOR_CHUNK_COLUMNS,
    CREATE_SQLITE_SEARCH_VECTOR_CHUNKS,
    CREATE_SQLITE_SEARCH_VECTOR_CHUNKS_LOCATION,
    CREATE_SQLITE_SEARCH_VECTOR_CHUNKS_PROJECT_ENTITY,
    CREATE_SQLITE_SEARCH_VECTOR_CHUNKS_UNIQUE,
    SQLITE_CHUNK_LOCATION_UPGRADE,
)
from basic_memory.repository.embedding_provider import EmbeddingProvider
from basic_memory.repository.embedding_provider_factory import create_embedding_provider
from basic_memory.repository.rerank_provider import RerankProvider
from basic_memory.repository.rerank_provider_factory import create_rerank_provider
from basic_memory.repository.search_index_row import SearchIndexRow
from basic_memory.repository.search_repository_base import (
    SearchRepositoryBase,
)
from basic_memory.repository.sqlite_search_query import SQLiteFts
from basic_memory.repository.semantic_errors import (
    SemanticDependenciesMissingError,
    VectorDimensionsMismatchError,
)
from basic_memory.repository.semantic_vector_index import SemanticVectorIndex
from basic_memory.repository.semantic_vector_sync import StagedVectorDeletion
from basic_memory.repository.semantic_vector_index_factory import build_vector_index_scope
from basic_memory.repository.sqlite_vec_index import SQLiteVecIndex, StoredVectorStorage


async def purge_deleted_search_text(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    secure_delete_enabled: bool,
) -> None:
    """Merge deleted text out of the FTS5 index and truncate the WAL (#2405).

    Trigger: a batch of note deletions has finished and the caller asks the index
      to drop the deleted text (config sqlite_secure_delete).
    Why: FTS5 keeps deleted terms inside *live* segment b-tree rows until segments
      merge, and the WAL keeps old page images until a TRUNCATE checkpoint — page
      zeroing alone cannot touch either. FTS5's own 'secure-delete' option would
      clear segments in place, but it corrupts the index on SQLite builds without
      the 2026-11 upstream fix and bumps the FTS5 format version, breaking readers
      on SQLite < 3.42.
    Outcome: one segment merge per delete batch; the freed segment pages are zeroed
      by PRAGMA secure_delete=ON, and the WAL is truncated unless a concurrent
      reader blocks it (retried by the next purge). No-op unless the switch is on
      and the session factory is bound to SQLite. A database whose search_index
      was never created skips the merge but still checkpoints the WAL.
    """
    if not secure_delete_enabled:
        return
    engine = session_maker.kw["bind"]
    # Postgres keeps its data on the server; there is no local index file to purge.
    if engine.dialect.name != "sqlite":
        return
    async with db.scoped_session(session_maker) as session:
        # Trigger: the database never initialized its search index. search_index is
        #   created at runtime by init_search_index(), not by an Alembic migration,
        #   so a purge can reach a database that has no such table (e.g.
        #   ProjectService.remove_project() on a project that was never indexed).
        # Why: an unconditional 'optimize' raises OperationalError: no such table.
        # Outcome: the merge is skipped when the table is absent; the WAL
        #   checkpoint below still runs either way.
        existing_tables = await session.run_sync(
            lambda sync_session: set(sa_inspect(sync_session.connection()).get_table_names())
        )
        if "search_index" in existing_tables:
            await session.execute(text("INSERT INTO search_index(search_index) VALUES('optimize')"))
    # wal_checkpoint cannot run inside a transaction, so use an autocommit
    # connection instead of the scoped session above.
    async with engine.connect() as conn:
        conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        busy, _, _ = (await conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")).one()
    if busy:
        logger.debug(
            "wal_checkpoint(TRUNCATE) blocked by a concurrent reader; "
            "deleted frames retry on the next purge"
        )


async def _upgrade_legacy_chunk_manifest(session: AsyncSession) -> None:
    """Add the chunk location columns and re-key a pre-location chunk table in place.

    Chunk keys used to embed the search row id, which changes on every note rewrite.
    Re-keying by content keeps each chunk row id, which is how sqlite-vec finds its
    vector, so no embedding is lost. A missing table or any other shape is left alone:
    vector setup creates the table, or rebuilds it on an unrecognized schema.
    """
    result = await session.execute(text("PRAGMA table_info(search_vector_chunks)"))
    columns = {row[1] for row in result.fetchall()}
    if columns != SQLITE_SEARCH_VECTOR_CHUNK_COLUMNS - CHUNK_LOCATION_COLUMNS:
        return
    for statement in SQLITE_CHUNK_LOCATION_UPGRADE:
        await session.execute(text(statement))


class SQLiteSearchRepository(SearchRepositoryBase):
    """SQLite FTS5 implementation of search repository.

    Uses SQLite's FTS5 virtual tables for full-text search with:
    - MATCH operator for queries
    - bm25() function for relevance scoring
    - Special character quoting for syntax safety
    - Prefix wildcard matching with *
    """

    def __init__(
        self,
        session_maker,
        project_id: int,
        app_config: BasicMemoryConfig | None = None,
        embedding_provider: EmbeddingProvider | None = None,
        vector_index_name: str | None = None,
        vector_index: SemanticVectorIndex | None = None,
        rerank_provider: RerankProvider | None = None,
    ):
        super().__init__(session_maker, project_id)
        self._fts = SQLiteFts(session_maker)
        self._app_config = app_config or ConfigManager().config
        # Semantic search is always on. init_search_index() turns it off for this
        # instance only when sqlite-vec cannot load (#711), falling back to keywords.
        self._semantic_enabled = True
        self._semantic_vector_k = self._app_config.semantic_vector_k
        self._semantic_min_similarity = self._app_config.resolved_semantic_min_similarity()
        self._semantic_embedding_sync_batch_size = (
            self._app_config.resolved_embedding_sync_batch_size()
        )
        self._embedding_provider = embedding_provider
        self._semantic_vector_index_name = vector_index_name or "sqlite-vec"
        self._rerank_provider = rerank_provider
        self._reranker_candidates = self._app_config.reranker_candidates
        self._reranker_max_document_chars = self._app_config.reranker_max_document_chars
        self._sqlite_vec_load_lock = asyncio.Lock()
        self._sqlite_prepare_write_lock = asyncio.Lock()
        self._vector_tables_initialized = False
        self._vector_dimensions = 384

        if self._embedding_provider is None:
            # Constraint: SQLite maps L2 distance to cosine similarity via 1 - L2²/2.
            # This conversion is correct only for unit-normalized embeddings.
            # Provider implementations must return normalized vectors.
            self._embedding_provider = create_embedding_provider(self._app_config)
        # create_rerank_provider returns None unless reranking is enabled.
        if self._rerank_provider is None:
            self._rerank_provider = create_rerank_provider(self._app_config)
        if self._embedding_provider is not None:
            self._vector_dimensions = self._embedding_provider.dimensions
            self._semantic_vector_index = vector_index or SQLiteVecIndex(
                session_maker,
                build_vector_index_scope(self._app_config, self._embedding_provider),
            )

    @override
    async def purge_deleted_text(self) -> None:
        await purge_deleted_search_text(
            self.session_maker,
            secure_delete_enabled=self._app_config.sqlite_secure_delete,
        )

    @override
    async def init_search_index(self):
        """Create FTS5 virtual table for search if it doesn't exist.

        Uses CREATE VIRTUAL TABLE IF NOT EXISTS to preserve existing indexed data
        across server restarts. Also creates vector tables when semantic search
        is enabled so missing dependencies are caught at startup, not first query.
        """
        logger.debug("Initializing SQLite FTS5 search index")
        try:
            async with db.scoped_session(self.session_maker) as session:
                # Create FTS5 virtual table if it doesn't exist
                await session.execute(CREATE_SEARCH_INDEX)
                # Readers such as `bm inspect` query the chunk manifest even when
                # semantic search is off or sqlite-vec failed to load, so its schema
                # upgrade cannot wait for the vector runtime below.
                await _upgrade_legacy_chunk_manifest(session)
                await session.commit()
        except Exception as e:  # pragma: no cover
            logger.error(f"Error initializing search index: {e}")
            raise e

        # Fail fast: create vector tables at startup so missing sqlite-vec
        # or embedding provider errors surface immediately.
        # Trigger: the runtime semantic stack (sqlite-vec extension or embedding
        #          provider) is unavailable at startup.
        # Why: failing the whole MCP boot for a search-only feature blocks
        #      Claude Desktop's handshake (#711). Keyword-only search is a
        #      reasonable fallback while the user resolves the dependency.
        # Outcome: log the cause, mark this repository as semantic-disabled so
        #      downstream calls short-circuit cleanly, and let init complete.
        if self._semantic_enabled:
            try:
                await self._ensure_vector_tables()
            except SemanticDependenciesMissingError as exc:
                logger.warning(
                    f"Semantic search disabled: {exc}. Falling back to keyword-only search."
                )
                self._semantic_enabled = False

    @override
    async def semantic_effectively_enabled(self) -> bool:
        """Probe the sqlite-vec runtime instead of trusting still-enabled config.

        init_search_index() disables semantics only on the startup repository
        instance; per-request instances are rebuilt from config, so they must
        re-check the runtime to honor the keyword-only fallback (#711).
        """
        if not self._semantic_enabled:
            return False
        async with db.scoped_session(self.session_maker) as session:
            try:
                await self._ensure_sqlite_vec_loaded(session)
            except SemanticDependenciesMissingError:
                return False
        return True

    @override
    async def get_entity_physical_chunk_keys(self, entity_id: int) -> set[str] | None:
        """Return chunk keys whose sqlite-vec physical row is live for this entity."""
        # Trigger: semantic search is off, or the configured index is external.
        # Why: a disabled config expects no physical rows, and external adapters expose
        # no portable storage-inspection contract (same rule as get_embedding_status()).
        # Outcome: None — chunk status stays manifest-only.
        if not self._semantic_enabled or self._semantic_vector_index_name != "sqlite-vec":
            return None
        async with db.scoped_session(self.session_maker) as session:
            tables_result = await session.execute(
                text(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name IN ('search_vector_chunks', 'search_vector_embeddings')"
                )
            )
            table_names = {str(name) for name in tables_result.scalars().all()}
            if not {"search_vector_chunks", "search_vector_embeddings"} <= table_names:
                return set()
            try:
                await self._ensure_sqlite_vec_loaded(session)
            except SemanticDependenciesMissingError:
                # Runtime fallback: tables remain from a working install but this host
                # cannot load sqlite-vec, so physical storage is not inspectable here.
                return None
            result = await session.execute(
                text(
                    "SELECT c.chunk_key FROM search_vector_chunks c "
                    "JOIN search_vector_embeddings e "
                    "ON e.rowid = c.id AND e.source_hash = c.source_hash "
                    "WHERE c.project_id = :project_id AND c.entity_id = :entity_id"
                ),
                {"project_id": self.project_id, "entity_id": entity_id},
            )
            return {str(chunk_key) for chunk_key in result.scalars().all()}

    # ------------------------------------------------------------------
    # sqlite-vec extension loading (SQLite-specific)
    # ------------------------------------------------------------------

    async def _ensure_sqlite_vec_loaded(self, session) -> None:
        try:
            await session.execute(text("SELECT vec_version()"))
            return
        except SAOperationalError:
            pass

        try:
            import sqlite_vec
        except ImportError as exc:
            raise SemanticDependenciesMissingError(
                "sqlite-vec package is missing. "
                "Install/update basic-memory to include semantic dependencies: "
                "pip install -U basic-memory"
            ) from exc

        # Trigger: sqlite-vec must be loaded on each SQLite connection before
        # vec tables and functions are visible.
        # Why: extension loading is connection-local, so we need one narrow
        # critical section to avoid racing two coroutines on the same step.
        # Outcome: connection setup stays serialized without blocking unrelated
        # prepare work behind the write-side lock.
        async with self._sqlite_vec_load_lock:
            try:
                await session.execute(text("SELECT vec_version()"))
                return
            except SAOperationalError:
                pass

            async_connection = await session.connection()
            raw_connection = await async_connection.get_raw_connection()
            driver_connection = raw_connection.driver_connection

            # Trigger: the underlying CPython was built without sqlite extension support.
            # Why: python.org's macOS installer ships a stripped sqlite3 module with no
            #      enable_load_extension; when uvx happens to pick that interpreter (#711),
            #      the AttributeError surfaces here and previously crashed startup before
            #      Claude Desktop could complete its MCP handshake.
            # Outcome: convert to SemanticDependenciesMissingError so the init-time
            #      handler can degrade gracefully to keyword search instead of dying.
            if not hasattr(driver_connection, "enable_load_extension"):
                raise SemanticDependenciesMissingError(
                    "This Python build does not support SQLite extension loading "
                    "(no enable_load_extension on sqlite3.Connection). "
                    "Common cause: python.org Python on macOS. "
                    "Reinstall basic-memory under a Python that ships extension "
                    "support (uv-managed CPython, Homebrew Python, or the official "
                    "Docker image). Search falls back to keyword-only until then."
                )

            try:
                await driver_connection.enable_load_extension(True)
            except AttributeError as exc:
                # Trigger: aiosqlite exposes its wrapper method, but the wrapped
                # sqlite3.Connection was built without extension-loading support.
                # Why: hasattr() above can only inspect the wrapper, so invoking the
                # method is the authoritative capability probe on these interpreters.
                # Outcome: preserve the same keyword-only fallback as a directly
                # unsupported driver connection instead of leaking AttributeError.
                raise SemanticDependenciesMissingError(
                    "This Python build does not support SQLite extension loading "
                    "(no enable_load_extension on sqlite3.Connection). "
                    "Common cause: python.org Python on macOS. "
                    "Reinstall basic-memory under a Python that ships extension "
                    "support (uv-managed CPython, Homebrew Python, or the official "
                    "Docker image). Search falls back to keyword-only until then."
                ) from exc
            try:
                await driver_connection.load_extension(sqlite_vec.loadable_path())
            except sqlite3.OperationalError as exc:
                # Trigger: extension loading exists but this binary will not load
                # (an incompatible wheel, or loading denied by the SQLite build).
                # Why: semantic search has no off switch, so a failed load must take
                # the same keyword-only fallback as a missing capability (#711).
                # Outcome: the typed error init_search_index() already handles.
                raise SemanticDependenciesMissingError(
                    f"sqlite-vec could not be loaded ({exc}). "
                    "Reinstall basic-memory to get a sqlite-vec build for this platform. "
                    "Search falls back to keyword-only until then."
                ) from exc
            await driver_connection.enable_load_extension(False)
            await session.execute(text("SELECT vec_version()"))

    # ------------------------------------------------------------------
    # Abstract hook implementations (vector/semantic, SQLite-specific)
    # ------------------------------------------------------------------

    @override
    async def _ensure_vector_tables(self) -> None:
        self._assert_semantic_available()
        if not hasattr(self, "_semantic_vector_index"):
            assert self._embedding_provider is not None
            self._semantic_vector_index = SQLiteVecIndex(
                self.session_maker,
                build_vector_index_scope(self._app_config, self._embedding_provider),
            )
        if self._vector_tables_initialized:
            return

        logger.debug("Ensuring SQLite vector tables exist for semantic search")

        async with db.scoped_session(self.session_maker) as session:
            await self._ensure_sqlite_vec_loaded(session)

            await _upgrade_legacy_chunk_manifest(session)
            chunks_columns_result = await session.execute(
                text("PRAGMA table_info(search_vector_chunks)")
            )
            chunks_columns = [row[1] for row in chunks_columns_result.fetchall()]

            schema_mismatch = (
                bool(chunks_columns) and set(chunks_columns) != SQLITE_SEARCH_VECTOR_CHUNK_COLUMNS
            )
            if schema_mismatch:
                # Trigger: older SQLite installs are missing newly required chunk metadata columns.
                # Why: vector tables store derived data only, so rebuilding them is safer than
                # attempting piecemeal ALTER TABLE compatibility across sqlite-vec upgrades.
                # Outcome: first startup after the schema change forces a clean re-embed.
                logger.warning("search_vector_chunks schema mismatch, recreating vector tables")
                await session.execute(text("DROP TABLE IF EXISTS search_vector_embeddings"))
                await session.execute(text("DROP TABLE IF EXISTS search_vector_chunks"))
                if isinstance(self._semantic_vector_index, SQLiteVecIndex):
                    self._semantic_vector_index.invalidate_initialization()

            await session.execute(CREATE_SQLITE_SEARCH_VECTOR_CHUNKS)
            await session.execute(CREATE_SQLITE_SEARCH_VECTOR_CHUNKS_PROJECT_ENTITY)
            await session.execute(CREATE_SQLITE_SEARCH_VECTOR_CHUNKS_LOCATION)
            await session.execute(CREATE_SQLITE_SEARCH_VECTOR_CHUNKS_UNIQUE)

            # Trigger: legacy table from previous semantic implementation exists.
            # Why: old schema stores JSON vectors in a normal table and conflicts with sqlite-vec.
            # Outcome: remove disposable derived data so chunk/vector schema is deterministic.
            await session.execute(text("DROP TABLE IF EXISTS search_vector_index"))

            await session.commit()

        await self._semantic_vector_index.initialize()

        logger.debug(f"SQLite vector tables ready (dimensions={self._vector_dimensions})")
        self._vector_tables_initialized = True

    @override
    async def rebuild_mismatched_vector_storage(
        self, *, allow_shared_storage_rebuild: bool = False
    ) -> None:
        """Recreate sqlite-vec storage when it was built for another embedding size.

        Only the explicit rebuild path calls this. Storage whose dimensions already
        match is left untouched, so an ordinary full reindex keeps every other
        project's vectors that share this database.

        Args:
            allow_shared_storage_rebuild: True only when this run re-embeds every
                project in the database, because sqlite-vec storage is one table typed
                by a single size for every project that shares it.
        """
        self._assert_semantic_available()
        if not hasattr(self, "_semantic_vector_index"):
            assert self._embedding_provider is not None
            self._semantic_vector_index = SQLiteVecIndex(
                self.session_maker,
                build_vector_index_scope(self._app_config, self._embedding_provider),
            )
        vector_index = self._semantic_vector_index
        # Trigger: a configured extension adapter (e.g. Milvus) owns its own storage.
        # Why: this backend does not type that storage by the embedding dimension and
        #   cannot recreate it, so a mismatch there is the adapter's own concern.
        # Outcome: only sqlite-vec storage is rebuilt; any other adapter is left alone.
        if not isinstance(vector_index, SQLiteVecIndex):
            return
        # Trigger: storage was built at another size, and this run only re-embeds one
        #   project while other projects still hold vectors in the shared vec0 table.
        # Why: recreating storage at the new size drops that one table and flips every
        #   project's manifest rows to pending, so a project-scoped rebuild would
        #   silently destroy vectors it was never asked to rebuild (#2365).
        # Outcome: nothing is deleted; the caller gets both sizes, the projects that
        #   would lose data, and the commands that actually rebuild.
        stored_storage = await vector_index.stored_storage()
        if (
            stored_storage is not None
            and stored_storage.dimensions != vector_index.scope.dimensions
            and not allow_shared_storage_rebuild
        ):
            other_owners = await self._projects_holding_stored_vectors(stored_storage)
            if other_owners:
                raise VectorDimensionsMismatchError(
                    "SQLite vector storage holds "
                    f"{stored_storage.dimensions}-dimensional vectors, but the configured "
                    f"embedding model produces {vector_index.scope.dimensions}. Nothing "
                    "was deleted: this database's vector table is shared, and these still "
                    f"hold vectors in it: {', '.join(other_owners)}. "
                    "Rebuild every project with `bm reindex --embeddings --full` (no "
                    "`--project`), or restore the embedding model that produced "
                    f"{stored_storage.dimensions}-dimensional vectors."
                )
        await vector_index.initialize(rebuild_on_dimension_mismatch=True)
        # The chunk manifest still needs its own upgrade after the vec storage moved,
        # so the next _ensure_vector_tables() revalidates both.
        self._vector_tables_initialized = False
        self._semantic_enabled = True

    async def _projects_holding_stored_vectors(self, storage: StoredVectorStorage) -> list[str]:
        """Name every owner other than this project that still has a stored vector.

        Partitioned storage carries ``project_id`` on each row. Storage from before the
        partition-key upgrade carries none, so its rows are attributed through the chunk
        manifest, joined on ``rowid`` the way ``_partition_existing_storage`` migrates
        them. Either way the vec table is the source of truth, so a vector whose manifest
        row is gone is reported as an unclaimed row instead of slipping past the guard.
        A deliberate rebuild is a one-shot path, so a metadata-only scan with no
        supporting index is fine.
        """
        if storage.partitioned:
            owners_sql = (
                "SELECT DISTINCT COALESCE(p.name, 'project ' || e.project_id) AS name "
                "FROM search_vector_embeddings AS e "
                "LEFT JOIN project AS p ON p.id = e.project_id "
                "WHERE e.project_id != :project_id ORDER BY name"
            )
        else:
            owners_sql = (
                "SELECT DISTINCT CASE "
                "WHEN c.project_id IS NULL THEN 'an unclaimed vector row' "
                "ELSE COALESCE(p.name, 'project ' || c.project_id) END AS name "
                "FROM search_vector_embeddings AS e "
                "LEFT JOIN search_vector_chunks AS c ON c.id = e.rowid "
                "LEFT JOIN project AS p ON p.id = c.project_id "
                "WHERE c.project_id IS NULL OR c.project_id != :project_id "
                "ORDER BY name"
            )
        async with db.scoped_session(self.session_maker) as session:
            await self._ensure_sqlite_vec_loaded(session)
            result = await session.execute(text(owners_sql), {"project_id": self.project_id})
            return [str(name) for name in result.scalars().all()]

    @override
    async def _prepare_vector_session(self, session: AsyncSession) -> None:
        """Load sqlite-vec extension for the session."""
        # The read and write passes can reuse a pooled connection. sqlite-vec
        # stays loaded for that connection's lifetime, even across transactions.
        connection = await session.connection()
        if not connection.info.get("basic_memory.sqlite_vec_loaded"):
            await self._ensure_sqlite_vec_loaded(session)
            connection.info["basic_memory.sqlite_vec_loaded"] = True

    @override
    async def _prepare_vector_write_session(self, session: AsyncSession) -> None:
        """Reserve SQLite's writer slot before reading the manifest again."""
        await self._prepare_vector_session(session)
        # Repository locks are local to a request. Start the transaction on the
        # fresh session so a second repository re-plans against our committed rows.
        await session.execute(text("BEGIN IMMEDIATE"))

    @override
    async def _delete_entity_chunks(
        self,
        session: AsyncSession,
        entity_id: int,
        *,
        expected_deletions: Sequence[StagedVectorDeletion] | None = None,
    ) -> list[StagedVectorDeletion]:
        return await super()._delete_entity_chunks(
            session,
            entity_id,
            expected_deletions=expected_deletions,
        )

    @override
    async def _delete_stale_chunks(
        self,
        session: AsyncSession,
        stale_ids: list[int],
        entity_id: int,
        *,
        expected_deletions: Sequence[StagedVectorDeletion] | None = None,
    ) -> list[StagedVectorDeletion]:
        return await super()._delete_stale_chunks(
            session,
            stale_ids,
            entity_id,
            expected_deletions=expected_deletions,
        )

    @override
    async def _delete_project_builtin_vector_rows(self, session: AsyncSession) -> None:
        """Delete sqlite-vec rows atomically with their project manifest."""
        table_result = await session.execute(
            text(
                "SELECT name, sql FROM sqlite_master WHERE type = 'table' "
                "AND name IN ('search_vector_chunks', 'search_vector_embeddings')"
            )
        )
        table_sql = {str(name): str(sql or "") for name, sql in table_result.all()}
        if not {"search_vector_chunks", "search_vector_embeddings"}.issubset(table_sql):
            return

        vector_sql = table_sql["search_vector_embeddings"]
        if "using vec0" in vector_sql.lower():
            await self._ensure_sqlite_vec_loaded(session)
        await session.execute(
            text(
                "DELETE FROM search_vector_embeddings WHERE rowid IN ("
                "SELECT id FROM search_vector_chunks WHERE project_id = :project_id)"
            ),
            {"project_id": self.project_id},
        )

    async def drop_vector_tables(self) -> None:
        """Drop SQLite vector tables on a sqlite-vec-enabled connection."""
        async with db.scoped_session(self.session_maker) as session:
            vector_sql_result = await session.execute(
                text(
                    "SELECT sql FROM sqlite_master "
                    "WHERE type = 'table' AND name = 'search_vector_embeddings'"
                )
            )
            vector_sql = vector_sql_result.scalar()
            if vector_sql and "using vec0" in vector_sql.lower():
                await self._ensure_sqlite_vec_loaded(session)

            await session.execute(text("DROP TABLE IF EXISTS search_vector_embeddings"))
            await session.execute(text("DROP TABLE IF EXISTS search_vector_chunks"))
            await session.execute(text("DROP TABLE IF EXISTS search_vector_index"))
            await session.commit()
        self._vector_tables_initialized = False

    @asynccontextmanager
    @override
    async def _prepare_entity_write_scope(self):
        """SQLite keeps the shared read window, but funnels prepare writes through one lock."""
        # Trigger: the shared prepare window fans out per entity after batched reads.
        # Why: SQLite still benefits from shared reads, but write transactions do
        # not get meaningfully faster when we open many at once.
        # Outcome: one entity at a time mutates chunk rows, while vec extension
        # loading uses its own separate lock and cannot deadlock this path.
        async with self._sqlite_prepare_write_lock:
            yield

    @override
    def _replans_prepare_under_write_lock(self) -> bool:
        """Re-plan under the prepare write lock, which every SQLite prepare write takes."""
        return True

    @override
    def _prepare_window_existing_rows_sql(self, placeholders: str) -> str:
        """Use the authoritative SQL manifest for adapter-independent readiness."""
        return super()._prepare_window_existing_rows_sql(placeholders)

    # ------------------------------------------------------------------
    # Index / bulk index overrides (FTS-only, no vector side-effects)
    # ------------------------------------------------------------------

    @override
    async def index_item(
        self, search_index_row: SearchIndexRow, session: AsyncSession | None = None
    ) -> None:
        """Index a single row in FTS only.

        Vector chunks are derived asynchronously via sync_entity_vectors().
        """
        await super().index_item(search_index_row, session)

    @override
    async def bulk_index_items(
        self, search_index_rows: List[SearchIndexRow], session: AsyncSession | None = None
    ) -> None:
        """Index multiple rows in FTS only."""
        await super().bulk_index_items(search_index_rows, session)
