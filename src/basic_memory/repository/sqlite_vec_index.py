"""Built-in sqlite-vec implementation of the semantic vector index contract."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass

from loguru import logger
from opentelemetry import trace
from sqlalchemy import text
from sqlalchemy.exc import OperationalError as SAOperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.models.search import create_sqlite_search_vector_embeddings
from basic_memory.repository.search_scope import ProjectScope
from basic_memory.repository.semantic_errors import (
    SemanticDependenciesMissingError,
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
    collapse_to_rows_sql,
    read_row_search,
    validate_query_dimensions,
    validate_vector_dimensions,
)


SQLITE_VEC_MAX_K = 4096

# vec0 declares its storage width in the CREATE VIRTUAL TABLE text that
# sqlite_master keeps, e.g. ``embedding float[384]``.
_VECTOR_STORAGE_DIMENSIONS = re.compile(r"float\[(\d+)\]")


def similarity_from_distance(distance: float) -> float:
    """Cosine similarity of unit vectors from the L2 distance vec0 reports."""
    return max(0.0, min(1.0, 1.0 - (distance**2) / 2.0))


def stored_vector_dimensions(vector_sql: str | None) -> int | None:
    """Read the vector size a stored sqlite-vec table was created with.

    ``None`` when the table is absent or its declaration names no size, so a caller
    can tell "no storage yet" from "storage built for another model".
    """
    if not vector_sql:
        return None
    match = _VECTOR_STORAGE_DIMENSIONS.search(vector_sql)
    return int(match.group(1)) if match else None


@dataclass(frozen=True)
class StoredVectorStorage:
    """The vec0 table this database currently holds.

    A database last opened before the partition-key upgrade stores
    ``vec0(embedding float[N], +source_hash text)``: its rows carry no ``project_id``,
    so their owner has to come from the chunk manifest until
    ``_partition_existing_storage`` carries them into partitioned storage.
    """

    dimensions: int
    partitioned: bool


class SQLiteVecIndex:
    """Persist and query semantic vectors in SQLite with sqlite-vec."""

    max_chunk_scan = SQLITE_VEC_MAX_K

    def __init__(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        scope: VectorIndexScope,
    ) -> None:
        self._session_maker = session_maker
        self.scope = scope
        self._initialized = False
        self._initialize_lock = asyncio.Lock()
        self._load_lock = asyncio.Lock()

    def invalidate_initialization(self) -> None:
        """Require the next operation to revalidate lazily created vec storage."""
        self._initialized = False

    async def stored_storage(self) -> StoredVectorStorage | None:
        """Read the size and row shape this database's vec0 storage was created with.

        ``None`` when there is no storage yet, so a caller can tell "nothing to
        rebuild" from "storage built for another model".
        """
        async with db.scoped_session(self._session_maker) as session:
            await self._ensure_loaded(session)
            vector_sql = (
                await session.execute(
                    text(
                        "SELECT sql FROM sqlite_master WHERE type = 'table' "
                        "AND name = 'search_vector_embeddings'"
                    )
                )
            ).scalar()
        if vector_sql is None:
            return None
        declaration = str(vector_sql)
        dimensions = stored_vector_dimensions(declaration)
        if dimensions is None:
            return None
        return StoredVectorStorage(
            dimensions=dimensions, partitioned="partition key" in declaration
        )

    async def _ensure_loaded(self, session: AsyncSession) -> None:
        try:
            await session.execute(text("SELECT vec_version()"))
            return
        except SAOperationalError:
            pass

        try:
            import sqlite_vec
        except ImportError as exc:
            raise SemanticDependenciesMissingError(
                "sqlite-vec package is missing. Install/update basic-memory to include "
                "semantic dependencies: pip install -U basic-memory"
            ) from exc

        async with self._load_lock:
            try:
                await session.execute(text("SELECT vec_version()"))
                return
            except SAOperationalError:
                pass

            connection = await session.connection()
            raw_connection = await connection.get_raw_connection()
            driver_connection = raw_connection.driver_connection
            if not hasattr(driver_connection, "enable_load_extension"):
                raise SemanticDependenciesMissingError(
                    "This Python build does not support SQLite extension loading "
                    "(no enable_load_extension on sqlite3.Connection). Reinstall "
                    "basic-memory under uv-managed or Homebrew Python, or disable "
                    "semantic search."
                )
            try:
                await driver_connection.enable_load_extension(True)
            except AttributeError as exc:
                # aiosqlite exposes the wrapper method even when the wrapped
                # sqlite3.Connection was built without extension support, so
                # calling it is the authoritative probe (#711).
                raise SemanticDependenciesMissingError(
                    "This Python build does not support SQLite extension loading "
                    "(no enable_load_extension on sqlite3.Connection). Reinstall "
                    "basic-memory under uv-managed or Homebrew Python, or disable "
                    "semantic search."
                ) from exc
            await driver_connection.load_extension(sqlite_vec.loadable_path())
            await driver_connection.enable_load_extension(False)
            await session.execute(text("SELECT vec_version()"))

    async def initialize(self, *, rebuild_on_dimension_mismatch: bool = False) -> None:
        """Create this index's sqlite-vec storage, or validate the existing storage.

        Args:
            rebuild_on_dimension_mismatch: True only when the caller asked for a
                deliberate re-embedding. Matching storage is then left alone.
        """
        if self._initialized:
            return
        async with self._initialize_lock:
            if self._initialized:
                return

            async with db.scoped_session(self._session_maker) as session:
                await self._ensure_loaded(session)
                result = await session.execute(
                    text(
                        "SELECT name, sql FROM sqlite_master WHERE type = 'table' "
                        "AND name IN ('search_vector_embeddings', 'search_vector_chunks')"
                    )
                )
                table_sql = {str(name): str(sql or "") for name, sql in result.all()}
                vector_sql = table_sql.get("search_vector_embeddings")
                storage_missing = not vector_sql
                stored_dimensions = stored_vector_dimensions(vector_sql)
                dimensions_changed = (
                    stored_dimensions is not None and stored_dimensions != self.scope.dimensions
                )
                # Storage that cannot answer this model -- built at another size,
                # missing its source_hash, or not vec0 storage at all -- is recreated.
                # A deliberate rebuild is the only path that reaches the dimension
                # case; source_hash and unreadable schemas are ordinary schema changes.
                storage_unusable = dimensions_changed or (
                    bool(vector_sql)
                    and (stored_dimensions is None or "+source_hash text" not in vector_sql)
                )
                # Trigger: stored vectors were built at a size this model cannot query.
                # Why: those bytes are every note's embeddings, and a caller that never
                #   embeds (a search-only reindex) cannot rebuild them; dropping the
                #   table used to lose the whole database's vectors (#2365).
                # Outcome: nothing is written. The caller gets both sizes and the command
                #   that rebuilds storage deliberately, keyword search keeps working, and
                #   `self._initialized` stays False so a later call re-checks.
                if dimensions_changed and not rebuild_on_dimension_mismatch:
                    raise VectorDimensionsMismatchError(
                        "SQLite vector storage holds "
                        f"{stored_dimensions}-dimensional vectors, but the configured "
                        f"embedding model produces {self.scope.dimensions}. Nothing was "
                        "deleted. Rebuild the storage at the new size with "
                        "`bm reindex --embeddings --full`, which re-embeds every project "
                        "sharing this database, or restore the embedding model that "
                        f"produced {stored_dimensions}-dimensional vectors."
                    )
                partitions_missing = bool(vector_sql) and "partition key" not in vector_sql
                if storage_unusable:
                    logger.warning(
                        "SQLite vector storage schema mismatch "
                        "(expected dimensions={dimensions}, stored dimensions={stored}); "
                        "recreating storage",
                        dimensions=self.scope.dimensions,
                        stored=stored_dimensions,
                    )
                    await session.execute(text("DROP TABLE IF EXISTS search_vector_embeddings"))
                elif partitions_missing:
                    # Trigger: storage predates the project_id partition key, and its
                    #   vectors are otherwise current.
                    # Why: vec0 cannot add a column in place, and re-embedding a whole
                    #   vault only to change how rows are partitioned would cost every
                    #   local user a full embedding pass for nothing new.
                    # Outcome: the vectors are carried into partitioned storage, each
                    #   keyed by the project its manifest row names; manifests stay ready.
                    logger.info(
                        "SQLite vector storage predates project partitions; "
                        "carrying vectors into partitioned storage"
                    )
                    await self._partition_existing_storage(session)

                await session.execute(create_sqlite_search_vector_embeddings(self.scope.dimensions))
                # Missing or recreated vec storage has no vectors, so ready manifests
                # must become pending before incremental sync inspects them. A database
                # whose chunk manifest does not exist yet has nothing to flag.
                if "search_vector_chunks" in table_sql and (storage_missing or storage_unusable):
                    await session.execute(
                        text(
                            "UPDATE search_vector_chunks SET embedding_status = 'pending' "
                            "WHERE vector_index = 'sqlite-vec'"
                        )
                    )
                await session.commit()
            self._initialized = True

    async def _partition_existing_storage(self, session: AsyncSession) -> None:
        """Rebuild vec storage with the partition key, keeping every current vector.

        SQLite DDL is transactional, so the copy out, drop, recreate, and copy back
        either all land or none do. A vector whose manifest row is gone has no
        project to file under and is left behind, which is what the orphan sweep
        would have done to it anyway.
        """
        await session.execute(
            text(
                "CREATE TEMP TABLE search_vector_embeddings_carry AS "
                "SELECT e.rowid AS id, c.project_id AS project_id, "
                "e.embedding AS embedding, e.source_hash AS source_hash "
                "FROM search_vector_embeddings e "
                "JOIN search_vector_chunks c ON c.id = e.rowid"
            )
        )
        await session.execute(text("DROP TABLE search_vector_embeddings"))
        await session.execute(create_sqlite_search_vector_embeddings(self.scope.dimensions))
        await session.execute(
            text(
                "INSERT INTO search_vector_embeddings "
                "(rowid, project_id, embedding, source_hash) "
                "SELECT id, project_id, embedding, source_hash "
                "FROM search_vector_embeddings_carry"
            )
        )
        await session.execute(text("DROP TABLE search_vector_embeddings_carry"))

    async def upsert(self, project_id: int, records: Sequence[VectorRecord]) -> None:
        if not records:
            return
        validate_vector_dimensions(self.scope, records)
        await self.initialize()
        async with db.scoped_session(self._session_maker) as session:
            await self._ensure_loaded(session)
            params: dict[str, object] = {"project_id": project_id}
            predicates: list[str] = []
            records_by_key = {record.key: record for record in records}
            for index, record in enumerate(records):
                params[f"entity_id_{index}"] = record.key.entity_id
                params[f"chunk_key_{index}"] = record.key.chunk_key
                params[f"source_hash_{index}"] = record.source_hash
                predicates.append(
                    f"(entity_id = :entity_id_{index} "
                    f"AND chunk_key = :chunk_key_{index} "
                    f"AND source_hash = :source_hash_{index})"
                )

            # SQLite has no SELECT FOR UPDATE. This conditional no-op write
            # acquires the database write lock and verifies the source generation
            # before vec0 rows can be replaced in the same transaction.
            result = await session.execute(
                text(
                    "UPDATE search_vector_chunks SET source_hash = source_hash "
                    "WHERE project_id = :project_id AND ("
                    + " OR ".join(predicates)
                    + ") RETURNING id, entity_id, chunk_key"
                ),
                params,
            )
            rowids_by_key = {
                VectorKey(
                    entity_id=int(row["entity_id"]),
                    chunk_key=str(row["chunk_key"]),
                ): int(row["id"])
                for row in result.mappings().all()
            }
            current_records = [
                records_by_key[key] for key in rowids_by_key if key in records_by_key
            ]
            if not current_records:
                return

            rowids = [rowids_by_key[record.key] for record in current_records]
            params = {f"rowid_{index}": rowid for index, rowid in enumerate(rowids)}
            placeholders = ", ".join(f":rowid_{index}" for index in range(len(rowids)))
            await session.execute(
                text(f"DELETE FROM search_vector_embeddings WHERE rowid IN ({placeholders})"),
                params,
            )
            await session.execute(
                text(
                    "INSERT INTO search_vector_embeddings "
                    "(rowid, project_id, embedding, source_hash) "
                    "VALUES (:rowid, :project_id, :embedding, :source_hash)"
                ),
                [
                    {
                        "rowid": rowids_by_key[record.key],
                        "project_id": project_id,
                        "embedding": json.dumps(record.values),
                        "source_hash": record.source_hash,
                    }
                    for record in current_records
                ],
            )
            await session.commit()

    # SQLite caps expression-tree depth at SQLITE_MAX_EXPR_DEPTH (1000). Each
    # pending-row predicate is a 4-term AND under an OR chain, so a single
    # statement fails above ~995 deletions (#1850). Batch below that ceiling.
    _DELETE_BATCH_SIZE = 200

    async def delete(self, project_id: int, records: Sequence[VectorDeletion]) -> None:
        if not records:
            return
        await self.initialize()
        async with db.scoped_session(self._session_maker) as session:
            await self._ensure_loaded(session)
            all_rowids: list[int] = []
            for start in range(0, len(records), self._DELETE_BATCH_SIZE):
                batch = records[start : start + self._DELETE_BATCH_SIZE]
                params: dict[str, object] = {"project_id": project_id}
                predicates: list[str] = []
                for index, record in enumerate(batch):
                    params[f"entity_id_{index}"] = record.key.entity_id
                    params[f"chunk_key_{index}"] = record.key.chunk_key
                    params[f"source_hash_{index}"] = record.source_hash
                    predicates.append(
                        f"(entity_id = :entity_id_{index} "
                        f"AND chunk_key = :chunk_key_{index} "
                        f"AND source_hash = :source_hash_{index} "
                        "AND embedding_status = 'pending')"
                    )
                result = await session.execute(
                    text(
                        "UPDATE search_vector_chunks SET source_hash = source_hash "
                        "WHERE project_id = :project_id AND ("
                        + " OR ".join(predicates)
                        + ") RETURNING id"
                    ),
                    params,
                )
                all_rowids.extend(int(row_id) for row_id in result.scalars().all())
            if all_rowids:
                # IN-lists are shallow; still batch to keep statement size bounded.
                for start in range(0, len(all_rowids), self._DELETE_BATCH_SIZE):
                    batch_ids = all_rowids[start : start + self._DELETE_BATCH_SIZE]
                    params = {f"rowid_{index}": rowid for index, rowid in enumerate(batch_ids)}
                    placeholders = ", ".join(f":rowid_{index}" for index in range(len(batch_ids)))
                    await session.execute(
                        text(
                            f"DELETE FROM search_vector_embeddings WHERE rowid IN ({placeholders})"
                        ),
                        params,
                    )
                    await session.execute(
                        text(f"DELETE FROM search_vector_chunks WHERE id IN ({placeholders})"),
                        params,
                    )
                await session.commit()

    async def delete_entity(self, project_id: int, entity_id: int) -> None:
        await self.initialize()
        async with db.scoped_session(self._session_maker) as session:
            await self._ensure_loaded(session)
            await session.execute(
                text(
                    "DELETE FROM search_vector_embeddings WHERE rowid IN ("
                    "SELECT id FROM search_vector_chunks "
                    "WHERE project_id = :project_id AND entity_id = :entity_id)"
                ),
                {"project_id": project_id, "entity_id": entity_id},
            )
            await session.commit()

    async def delete_orphans(self, project_id: int, _live_keys: Sequence[VectorKey]) -> None:
        """Remove sqlite-vec rows absent from one project's current ready manifest."""
        await self.initialize()
        async with db.scoped_session(self._session_maker) as session:
            await self._ensure_loaded(session)
            # A vec row without any manifest has no remaining project owner.
            # Remove these globally before the project-scoped stale-state pass;
            # otherwise they can occupy sqlite-vec's top-k window forever.
            orphan_result = await session.execute(
                text(
                    "SELECT rowid FROM search_vector_embeddings "
                    "EXCEPT SELECT id FROM search_vector_chunks"
                )
            )
            orphan_rowids = [int(rowid) for rowid in orphan_result.scalars().all()]
            if orphan_rowids:
                params = {
                    f"orphan_rowid_{index}": rowid for index, rowid in enumerate(orphan_rowids)
                }
                placeholders = ", ".join(
                    f":orphan_rowid_{index}" for index in range(len(orphan_rowids))
                )
                await session.execute(
                    text(f"DELETE FROM search_vector_embeddings WHERE rowid IN ({placeholders})"),
                    params,
                )
            # Join the vector row by rowid inside the subquery instead of reading
            # the outer DELETE's source_hash: a correlated subquery re-runs once per
            # vec0 row, which is quadratic and held the write lock on large vaults.
            await session.execute(
                text(
                    "DELETE FROM search_vector_embeddings WHERE rowid IN ("
                    "SELECT chunks.id FROM search_vector_chunks AS chunks "
                    "JOIN search_vector_embeddings AS vectors ON vectors.rowid = chunks.id "
                    "WHERE chunks.project_id = :project_id AND NOT ("
                    "chunks.vector_index = 'sqlite-vec' "
                    "AND chunks.embedding_model = :embedding_identity "
                    "AND vectors.source_hash = chunks.source_hash "
                    "AND chunks.embedding_status = 'ready'))"
                ),
                {
                    "project_id": project_id,
                    "embedding_identity": self.scope.embedding_identity,
                },
            )
            await session.commit()

    async def search(
        self,
        query: Sequence[float],
        *,
        limit: int,
        projects: ProjectScope,
        admission: VectorAdmission | None = None,
    ) -> list[VectorMatch]:
        if not query or limit <= 0 or projects.is_empty:
            return []
        await self.initialize()
        params: dict[str, object] = {"limit": limit}
        candidates = self._candidates(
            query, params, projects, admission, vector_k=min(limit, SQLITE_VEC_MAX_K)
        )
        async with db.scoped_session(self._session_maker) as session:
            await self._ensure_loaded(session)
            result = await session.execute(
                text(
                    f"WITH {candidates} "
                    "SELECT entity_id, chunk_key, distance FROM candidates "
                    "ORDER BY distance ASC, entity_id ASC, chunk_key ASC LIMIT :limit"
                ),
                params,
            )
        return [
            VectorMatch(
                key=VectorKey(
                    entity_id=int(row["entity_id"]),
                    chunk_key=str(row["chunk_key"]),
                ),
                similarity=similarity_from_distance(float(row["distance"])),
            )
            for row in result.mappings().all()
        ]

    async def search_rows(
        self,
        query: Sequence[float],
        *,
        limit: int,
        chunk_scan: int,
        projects: ProjectScope,
        admission: VectorAdmission | None = None,
        chunks_per_row: int = 1,
    ) -> VectorRowSearch:
        if not query or limit <= 0 or projects.is_empty:
            return VectorRowSearch(matches=[], truncated=False)
        await self.initialize()
        params: dict[str, object] = {"row_limit": limit, "chunks_per_row": chunks_per_row}
        vector_k = min(chunk_scan, SQLITE_VEC_MAX_K)
        candidates = self._candidates(query, params, projects, admission, vector_k=vector_k)
        # Recorded before the query runs, as pgvector does, so a slow search names it.
        trace.get_current_span().set_attribute("scan", "vec0")
        async with db.scoped_session(self._session_maker) as session:
            await self._ensure_loaded(session)
            result = await session.execute(text(collapse_to_rows_sql(candidates)), params)
        return read_row_search(
            result.mappings().all(),
            similarity=similarity_from_distance,
            # vec0 returns k neighbours per partition, so reaching k in total means the
            # scan may have stopped short (with several partitions, conservatively).
            chunk_limit=vector_k,
        )

    def _candidates(
        self,
        query: Sequence[float],
        params: dict[str, object],
        projects: ProjectScope,
        admission: VectorAdmission | None,
        *,
        vector_k: int,
    ) -> str:
        """Return CTEs ending in ``candidates``: the nearest ``vector_k`` ready chunks.

        vec0 answers at most SQLITE_VEC_MAX_K neighbours per partition, so callers cap
        ``vector_k`` there: the one bounded overfetch SQLite allows (#1746).
        Binds its own names into ``params``.
        """
        validate_query_dimensions(self.scope, query)
        params.update(
            {
                "query": json.dumps(list(query)),
                "vector_k": vector_k,
                "embedding_identity": self.scope.embedding_identity,
            }
        )
        # vec0 ranks the k nearest within each partition in scope, so a small
        # project is never crowded out of its own window by a larger neighbour that
        # shares the database; the outer ORDER BY merges the partitions.
        partitions_in_scope = projects.predicate("project_id", params)
        # Trigger: the search carries structured filters.
        # Why: vec0 accepts a rowid constraint inside its KNN, so it ranks only the
        #     chunks the filters admit and returns their exact top k. Ranking every
        #     chunk and filtering afterwards needed a widening loop to fill a page.
        # Outcome: the admitted, ready manifest rows bound the scan; the outer join
        #     still re-checks readiness and source_hash for the unfiltered path.
        admitted_rowids = ""
        if admission is not None:
            params.update(admission.params)
            chunks_in_scope = projects.predicate("c.project_id", params)
            admitted_rowids = (
                " AND rowid IN (SELECT c.id FROM search_vector_chunks c "
                f"WHERE {chunks_in_scope} "
                "AND c.vector_index = 'sqlite-vec' "
                "AND c.embedding_status = 'ready' "
                "AND c.embedding_model = :embedding_identity "
                f"AND {admission.predicate})"
            )
        return (
            "vector_matches AS MATERIALIZED ("
            " SELECT rowid, distance, source_hash FROM search_vector_embeddings "
            f" WHERE {partitions_in_scope} "
            " AND embedding MATCH :query AND k = :vector_k"
            f"{admitted_rowids}"
            "), "
            "candidates AS ("
            "SELECT c.entity_id, c.chunk_key, c.project_id, c.source_type, "
            "c.source_row_id, vector_matches.distance "
            "FROM vector_matches "
            "JOIN search_vector_chunks c ON c.id = vector_matches.rowid "
            # SQLite before 3.38 can push this join term into the vec0 scan despite
            # MATERIALIZED, and vec0 rejects any constraint on an auxiliary column
            # in a KNN query (#2065). The unary plus keeps the term out of the scan.
            "AND c.source_hash = +vector_matches.source_hash "
            "WHERE c.vector_index = 'sqlite-vec' "
            "AND c.embedding_status = 'ready' "
            "AND c.embedding_model = :embedding_identity)"
        )
