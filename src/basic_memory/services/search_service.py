"""Service for search operations."""

import asyncio
import ast
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from itertools import batched
from datetime import datetime, timezone
from typing import Any, List, Optional, Set, Dict

from fastapi import BackgroundTasks
from loguru import logger
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import logfire

from basic_memory import db
from basic_memory.indexing.embedding_index_planning import VECTOR_SYNC_CHUNK_SIZE
from basic_memory.indexing.relation_resolution import RelationSearchRefreshResult
from basic_memory.models import Entity
from basic_memory.repository import EntityRepository
from basic_memory.repository.search_repository import (
    SearchIndexRow,
    SearchRepository,
)
from basic_memory.repository.search_query import PreparedSearchQuery, relaxed_query_words
from basic_memory.repository.search_refresh_race import lost_search_refresh_race
from basic_memory.repository.search_repository_base import find_entity_ids_missing_search_rows
from basic_memory.repository.search_scope import ProjectScope
from basic_memory.repository.search_trace import SearchTraceCollector
from basic_memory.schemas.base import normalize_note_type, parse_after_date
from basic_memory.schemas.search import (
    SearchItemType,
    SearchQuery,
    SearchRetrievalMode,
    SimilarityFloor,
)
from basic_memory.runtime.vector_sync import (
    VECTOR_SYNC_SAMPLE_ERROR_LIMIT,
    VectorSyncBatchResult,
)
from basic_memory.services import FileService
from basic_memory.temporal import (
    TemporalFilter,
    parse_temporal_filter,
)
from basic_memory.utils import strip_nul_bytes

# Maximum size for content_stems field to stay under Postgres's 8KB index row limit.
# We use 6000 characters to leave headroom for other indexed columns and overhead.
MAX_CONTENT_STEMS_SIZE = 6000


@dataclass(frozen=True, slots=True)
class RestoredSearchEntity:
    """An entity whose missing search rows were rebuilt, kept without its graph."""

    entity_id: int
    checksum: str | None


@dataclass(frozen=True, slots=True)
class SearchRowRepair:
    """What a missing-search-row repair restored, and which entities it could not."""

    restored: tuple[RestoredSearchEntity, ...]
    # Entities whose file could not be read or parsed; they stay unsearchable.
    failed_entity_ids: tuple[int, ...]
    sample_errors: tuple[str, ...]


def entity_embeddings_enabled(entity: Entity) -> bool:
    """Return whether semantic embeddings should be generated for this entity.

    Shared policy: sync uses it to clear and skip opted-out notes, and the retrieval
    inspector uses it so an opt-out is never reported as missing vector coverage.
    """
    if not entity.entity_metadata:
        return True

    embed_value = entity.entity_metadata.get("embed")
    if embed_value is None:
        return True
    if isinstance(embed_value, bool):
        return embed_value
    if isinstance(embed_value, str):
        normalized = embed_value.strip().lower()
        if normalized in {"false", "0", "no", "off"}:
            return False
        if normalized in {"true", "1", "yes", "on"}:
            return True
    if isinstance(embed_value, (int, float)):
        return bool(embed_value)

    # Default unknown values to enabled so malformed metadata does not silently
    # remove notes from semantic search.
    return True


def build_temporal_filter(query: SearchQuery) -> TemporalFilter | None:
    """Read the query's flat valid-time fields as one portable filter value.

    The parsing itself lives in `temporal.parse_temporal_filter`, which every request
    surface shares, so a caller that pre-validates the same three strings can never
    disagree with what runs here. `TemporalQualifierError` is a `ValueError`, so callers
    above map it to a 400.
    """
    return parse_temporal_filter(
        valid_at=query.valid_at,
        valid_overlaps=query.valid_overlaps,
        time_kind=query.time_kind,
    )


def _describe_temporal_criteria(temporal: TemporalFilter | None) -> str | None:
    """Render the valid-time question that actually ran, for search traces."""
    if temporal is None:
        return None
    parts = []
    if temporal.kind is not None:
        parts.append(f"kind={temporal.kind.value}")
    if temporal.at is not None:
        parts.append(f"valid_at={temporal.at.value}")
    elif temporal.overlaps is not None:
        parts.append(f"valid_overlaps={temporal.overlaps}")
    return ",".join(parts)


def describe_search_criteria(prepared: PreparedSearchQuery) -> str:
    """Render the criteria the repository actually executed.

    The prepared query is the execution-native source: shorthand like ``text="tag:x"``
    normalizes into metadata filters, convenience fields fold into their canonical
    forms, and note-type filters expand to legacy spellings, so describing the raw
    request would misreport what ran.
    """

    def quoted(value: str | list[str] | None) -> str | None:
        if isinstance(value, list):
            return json.dumps(value, ensure_ascii=False)
        return f'"{value}"' if value else None

    criteria: dict[str, object | None] = {
        "text": quoted(prepared.search_text),
        "title": quoted(prepared.title),
        "permalink": quoted(prepared.permalink),
        "permalink_match": quoted(prepared.permalink_match),
        "note_types": list(prepared.note_types) if prepared.note_types else None,
        # SearchItemType is a str-backed Enum whose str() is "SearchItemType.ENTITY";
        # the executed repository filter uses the plain value.
        "entity_types": [item.value for item in prepared.search_item_types]
        if prepared.search_item_types
        else None,
        "after_date": prepared.after_date,
        "categories": list(prepared.categories) if prepared.categories else None,
        "metadata_filters": dict(prepared.metadata_filters) if prepared.metadata_filters else None,
        "file_path_prefix": quoted(prepared.file_path_prefix),
        "temporal": _describe_temporal_criteria(prepared.temporal),
    }
    return " ".join(f"{name}={value}" for name, value in criteria.items() if value is not None)


def _strip_nul(value: str) -> str:
    """Strip NUL bytes that PostgreSQL text columns cannot store.

    rclone preallocation on virtual filesystems (e.g. Google Drive File Stream)
    can pad files with \\x00 bytes. See: rclone/rclone#6801
    """
    return strip_nul_bytes(value)


def prepare_search_query(query: SearchQuery) -> PreparedSearchQuery | None:
    """Normalize a ``SearchQuery`` into the prepared form every reader consumes.

    Returns ``None`` when the query names no criteria at all, so callers can answer
    an empty page without touching storage.
    """
    search_text = query.text
    tags = query.tags

    # Support tag:<tag> shorthand by mapping to tags filter.
    if search_text is not None:
        search_text = search_text.strip() or None
        if search_text and search_text.lower().startswith("tag:"):
            tag_values = re.split(r"[,\s]+", search_text[4:].strip())
            parsed_tags = [t for t in tag_values if t]
            if parsed_tags:
                tags = parsed_tags
                search_text = None

    after_date = (
        (
            query.after_date
            if isinstance(query.after_date, datetime)
            else parse_after_date(query.after_date)
        )
        if query.after_date
        else None
    )

    # Merge structured metadata filters (explicit + convenience fields).
    metadata_filters: Optional[Dict[str, Any]] = None
    if query.metadata_filters or tags or query.status:
        metadata_filters = dict(query.metadata_filters or {})
        if tags:
            metadata_filters.setdefault("tags", tags)
        if query.status:
            metadata_filters.setdefault("status", query.status)

    prepared = PreparedSearchQuery(
        search_text=search_text,
        permalink=query.permalink,
        permalink_match=query.permalink_match,
        title=query.title,
        note_types=(
            [normalize_note_type(note_type) for note_type in query.note_types]
            if query.note_types
            else None
        ),
        search_item_types=query.entity_types,
        categories=query.categories,
        after_date=after_date,
        metadata_filters=metadata_filters,
        file_path_prefix=query.file_path_prefix,
        temporal=build_temporal_filter(query),
        retrieval_mode=query.retrieval_mode or SearchRetrievalMode.FTS,
        min_similarity=query.min_similarity,
    )

    has_criteria = bool(
        prepared.search_text
        or prepared.permalink
        or prepared.permalink_match
        or prepared.title
        or prepared.note_types
        or prepared.search_item_types
        or prepared.categories
        or prepared.after_date
        or prepared.metadata_filters
        # Normalized by SearchQuery, so only a real subtree reaches here.
        or prepared.file_path_prefix
        or prepared.temporal
    )
    if not has_criteria:
        logger.debug("no criteria passed to query")
        return None
    return prepared


async def include_legacy_note_type_spellings(
    session_maker: async_sessionmaker[AsyncSession],
    scope: ProjectScope,
    prepared: PreparedSearchQuery,
    *,
    session: AsyncSession | None = None,
) -> PreparedSearchQuery:
    """Expand canonical note-type filters to the exact legacy spellings stored in ``scope``.

    Search rows written before canonicalization preserve the owning entity's exact
    type spelling. Including those spellings alongside the canonical values keeps an
    upgrade searchable without requiring an eager full reindex. Only spellings from
    projects in scope are read, so a scope cannot learn what another project stores.
    """
    if not prepared.note_types:
        return prepared

    canonical_note_types = set(prepared.note_types)
    async with db.scoped_session(session_maker, session) as active_session:
        stored_types = await active_session.scalars(
            select(Entity.note_type).where(Entity.project_id.in_(scope.project_ids)).distinct()
        )
        compatible_note_types = canonical_note_types | {
            stored_type
            for stored_type in stored_types.all()
            if stored_type and normalize_note_type(stored_type) in canonical_note_types
        }
    return replace(prepared, note_types=sorted(compatible_note_types))


def relaxed_fts_fallback_eligible(
    query: SearchQuery,
    search_text: str | None,
    retrieval_mode: SearchRetrievalMode,
) -> bool:
    """Whether a zero-result strict full-text query may retry with OR-joined terms."""
    if retrieval_mode != SearchRetrievalMode.FTS:
        return False
    if not search_text or not search_text.strip():
        return False
    if '"' in search_text:
        return False
    if query.has_boolean_operators():
        return False
    # Trigger: query has too few safe relaxed terms, explicit numeric identifiers,
    # or only terms that would over-broaden under OR.
    # Why: the shared helper preserves the old English guard while allowing
    # whitespace-separated CJK terms that ASCII tokenization cannot see.
    # Outcome: retry only when there is a backend-safe relaxed OR query.
    return relaxed_query_words(search_text) is not None


class SearchService:
    """Service for search operations.

    Supports three primary search modes:
    1. Exact permalink lookup
    2. Pattern matching with * (e.g., 'specs/*')
    3. Full-text search across title/content
    """

    def __init__(
        self,
        search_repository: SearchRepository,
        entity_repository: EntityRepository,
        file_service: FileService,
        session_maker: async_sessionmaker[AsyncSession],
    ):
        self.repository = search_repository
        self.entity_repository = entity_repository
        self.file_service = file_service
        self.session_maker = session_maker

    async def init_search_index(self):
        """Create FTS5 virtual table if it doesn't exist."""
        await self.repository.init_search_index()

    async def reindex_all(self, background_tasks: Optional[BackgroundTasks] = None) -> None:
        """Reindex all content from database."""
        logger.info("Starting full reindex")
        # Trigger: a full search rebuild removes every derived row.
        # Why: vector storage may live outside SQL, so cleanup must cross the
        # repository boundary before the full-text rows are rebuilt.
        # Outcome: built-in and extension indexes follow the same lifecycle.
        await self.repository.delete_project_vector_rows()
        # Trigger: this service reindexes exactly one project, but search_index
        # is shared by every project in the database (local SQLite consolidated
        # into one memory.db; cloud tenants share one Postgres DB across
        # projects). The historical DROP TABLE here dated from the one-database-
        # per-project era and destroyed sibling projects' rows — on Postgres it
        # also left nothing behind, since only migrations recreate the table.
        # Why: a project-scoped DELETE clears only rows this rebuild will
        # repopulate, and on Postgres the FTS chunk rows cascade with them.
        # Outcome: sibling projects keep serving search while this one rebuilds.
        await self.init_search_index()
        await self.repository.delete_project_search_rows()
        # Trigger: the project-scoped DELETE above cleared this project's FTS5 rows.
        # Why: FTS5 keeps the deleted terms in its segment b-trees until a merge.
        # Outcome: one purge per rebuild; no-op unless the secure-delete switch is
        #   on (#2405).
        await self.repository.purge_deleted_text()

        # Reindex all entities
        logger.debug("Indexing entities")
        async with db.scoped_session(self.session_maker) as session:
            entities = await self.entity_repository.find_all(session)
        for entity in entities:
            await self.index_entity(entity, background_tasks)

        logger.info("Reindex complete")

    def prepare_query(self, query: SearchQuery) -> PreparedSearchQuery | None:
        """Normalize a SearchQuery into repository arguments."""
        prepared = prepare_search_query(query)
        # Trigger: the similar-note advisory asked for its floor and set no explicit one.
        # Why: the floor is model-specific, and only this server knows the model that
        #      embedded the candidates; a client deciding it sent Cloud writes the looser
        #      search floor (#1982).
        # Outcome: the query runs with this repository's advisory floor.
        if (
            prepared is not None
            and prepared.min_similarity is None
            and query.similarity_floor == SimilarityFloor.SIMILAR_NOTES
        ):
            prepared = replace(
                prepared, min_similarity=self.repository.configured_similar_notes_min_similarity
            )
        return prepared

    @staticmethod
    def _prepared_has_filters(prepared: PreparedSearchQuery) -> bool:
        return bool(
            prepared.metadata_filters
            or prepared.note_types
            or prepared.search_item_types
            or prepared.categories
            or prepared.after_date
            or prepared.file_path_prefix
            or prepared.temporal
        )

    async def _include_legacy_note_type_spellings(
        self,
        prepared: PreparedSearchQuery,
        *,
        session: AsyncSession | None = None,
    ) -> PreparedSearchQuery:
        """Expand canonical note-type filters to exact legacy entity spellings."""
        return await include_legacy_note_type_spellings(
            self.session_maker,
            ProjectScope.single(self.repository.project_id),
            prepared,
            session=session,
        )

    async def _search_repository(
        self,
        prepared: PreparedSearchQuery,
        *,
        search_text: str | None,
        limit: int,
        offset: int,
        allow_relaxed: bool = False,
        session: AsyncSession | None = None,
        display_limit: int | None = None,
        trace: SearchTraceCollector | None = None,
    ) -> List[SearchIndexRow]:
        if trace is None:
            return await self.repository.search(
                search_text=search_text,
                permalink=prepared.permalink,
                permalink_match=prepared.permalink_match,
                title=prepared.title,
                note_types=prepared.note_types,
                search_item_types=prepared.search_item_types,
                categories=prepared.categories,
                after_date=prepared.after_date,
                metadata_filters=prepared.metadata_filters,
                file_path_prefix=prepared.file_path_prefix,
                temporal=prepared.temporal,
                retrieval_mode=prepared.retrieval_mode,
                min_similarity=prepared.min_similarity,
                limit=limit,
                offset=offset,
                allow_relaxed=allow_relaxed,
                session=session,
                display_limit=display_limit,
            )
        return await self.repository.search(
            search_text=search_text,
            permalink=prepared.permalink,
            permalink_match=prepared.permalink_match,
            title=prepared.title,
            note_types=prepared.note_types,
            search_item_types=prepared.search_item_types,
            categories=prepared.categories,
            after_date=prepared.after_date,
            metadata_filters=prepared.metadata_filters,
            file_path_prefix=prepared.file_path_prefix,
            temporal=prepared.temporal,
            retrieval_mode=prepared.retrieval_mode,
            min_similarity=prepared.min_similarity,
            limit=limit,
            offset=offset,
            allow_relaxed=allow_relaxed,
            session=session,
            display_limit=display_limit,
            trace=trace,
        )

    async def search(
        self,
        query: SearchQuery,
        limit=10,
        offset=0,
        session: AsyncSession | None = None,
        *,
        display_limit: int | None = None,
        trace: SearchTraceCollector | None = None,
    ) -> List[SearchIndexRow]:
        """Search across all indexed content.

        Supports three modes:
        1. Exact permalink: finds direct matches for a specific path
        2. Pattern match: handles * wildcards in paths
        3. Text search: full-text search across title/content

        ``display_limit`` hydrates preview text for at most that many leading rows;
        see ``SearchReader.search``.
        """
        prepared = self.prepare_query(query)
        if prepared is None:
            return []
        prepared = await self._include_legacy_note_type_spellings(
            prepared,
            session=session,
        )
        if trace is not None:
            # The trace must describe this execution's criteria, not a re-preparation:
            # the legacy note-type expansion above depends on stored entity spellings.
            trace.executed_query_description = describe_search_criteria(prepared)

        strict_search_text = prepared.search_text
        has_query = bool(
            strict_search_text or prepared.title or prepared.permalink or prepared.permalink_match
        )
        has_filters = self._prepared_has_filters(prepared)

        with logfire.span(
            "search.execute",
            retrieval_mode=prepared.retrieval_mode.value,
            has_query=has_query,
            has_filters=has_filters,
            limit=limit,
            offset=offset,
        ):
            logger.trace(f"Searching with query: {query}")
            # Repository backends own relaxed FTS rendering because SQLite and
            # Postgres use different prefix syntax. Passing a service-built
            # boolean OR string would be treated as explicit boolean input and
            # lose the prefix matching that rescues compound CJK tokens.
            allow_relaxed = self._is_relaxed_fts_fallback_eligible(
                query, strict_search_text, prepared.retrieval_mode
            )
            results = await self._search_repository(
                prepared,
                search_text=strict_search_text,
                limit=limit,
                offset=offset,
                allow_relaxed=allow_relaxed,
                session=session,
                display_limit=display_limit,
                trace=trace,
            )

        return results

    @classmethod
    def _is_relaxed_fts_fallback_eligible(
        cls,
        query: SearchQuery,
        search_text: str | None,
        retrieval_mode: SearchRetrievalMode,
    ) -> bool:
        """Check whether we should run relaxed OR fallback after strict FTS returns empty."""
        return relaxed_fts_fallback_eligible(query, search_text, retrieval_mode)

    @staticmethod
    def _generate_variants(text: str) -> Set[str]:
        """Generate text variants for better fuzzy matching.

        Creates variations of the text to improve match chances:
        - Original form
        - Lowercase form
        - Path segments (for permalinks)
        - Common word boundaries
        """
        variants = {text, text.lower()}

        # Add path segments
        if "/" in text:
            variants.update(p.strip() for p in text.split("/") if p.strip())

        # Add word boundaries
        variants.update(w.strip() for w in text.lower().split() if w.strip())

        # Trigrams disabled: They create massive search index bloat, increasing DB size significantly
        # and slowing down indexing performance. FTS5 search works well without them.
        # See: https://github.com/basicmachines-co/basic-memory/issues/351
        # variants.update(text[i : i + 3].lower() for i in range(len(text) - 2))

        return variants

    def _extract_entity_tags(self, entity: Entity) -> List[str]:
        """Extract tags from entity metadata for search indexing.

        Handles multiple tag formats:
        - List format: ["tag1", "tag2"]
        - String format: "['tag1', 'tag2']" or "[tag1, tag2]"
        - Empty: [] or "[]"

        Returns a list of tag strings for search indexing.
        """
        if not entity.entity_metadata or "tags" not in entity.entity_metadata:
            return []

        tags = entity.entity_metadata["tags"]

        # Handle list format (preferred)
        if isinstance(tags, list):
            return [str(tag) for tag in tags if tag]

        # Handle string format (legacy)
        if isinstance(tags, str):
            try:
                # Parse string representation of list
                parsed_tags = ast.literal_eval(tags)
                if isinstance(parsed_tags, list):
                    return [str(tag) for tag in parsed_tags if tag]
            except (ValueError, SyntaxError):
                # If parsing fails, treat as single tag
                return [tags] if tags.strip() else []

        return []  # pragma: no cover

    async def index_entity(
        self,
        entity: Entity,
        background_tasks: Optional[BackgroundTasks] = None,
        content: str | None = None,
    ) -> None:
        if background_tasks:
            background_tasks.add_task(self.index_entity_data, entity, content)
        else:
            await self.index_entity_data(entity, content)

    async def index_entities(
        self,
        entities: Sequence[Entity],
        *,
        content_by_entity_id: Mapping[int, str],
    ) -> RelationSearchRefreshResult:
        """Refresh a group of entity search rows through one batch entry point.

        Index writes stay sequential because local SQLite connections cannot
        safely run these mutations concurrently. Callers still avoid reopening
        repository sessions and dispatching one indexing API call per entity.
        Accepted content bypasses the disk read while its Markdown projection
        remains pending.
        """
        missing_content_entity_ids: set[int] = set()
        for entity in entities:
            try:
                await self.index_entity_data(
                    entity,
                    content=content_by_entity_id.get(entity.id),
                )
            except FileNotFoundError:
                missing_content_entity_ids.add(entity.id)
        return RelationSearchRefreshResult(
            missing_content_entity_ids=frozenset(missing_content_entity_ids)
        )

    async def index_entity_data(
        self,
        entity: Entity,
        content: str | None = None,
    ) -> None:
        logger.debug(
            f"[BackgroundTask] Starting search index for entity_id={entity.id} "
            f"permalink={entity.permalink} project_id={entity.project_id}"
        )
        try:
            replacement_content = content
            if entity.is_markdown and replacement_content is None:
                # Trigger: synchronized and legacy notes source search text from storage.
                # Why: a transient read failure must preserve the last valid projection.
                # Outcome: storage errors remain visible before any search rows are deleted.
                replacement_content = await self.file_service.read_entity_content(entity)

            # Trigger: every refresh replaces the entity's whole search projection.
            # Why: the delete used to commit on its own, so a timeout while writing the
            #   replacement (Postgres FTS chunks under load, #1621) left an existing note
            #   with no search rows, and nothing rebuilds a projection that is missing
            #   rather than stale.
            # Outcome: delete and replacement commit together; a failure rolls back to
            #   the previous projection, or to none on a first index, and stays retryable.
            try:
                async with db.scoped_session(self.repository.session_maker) as session:
                    if entity.is_markdown:
                        await self.index_entity_markdown(
                            entity, replacement_content, session=session
                        )
                    else:
                        await self.repository.delete_by_entity_id(
                            entity_id=entity.id, session=session
                        )
                        await self.index_entity_file(entity, session=session)
            except DBAPIError as error:
                # Trigger: another refresh of this entity overlapped this one on Postgres
                #   and won (deadlock, or search_index_pkey on the concurrent insert).
                # Why: search rows are derived state. The rollback leaves the winner's
                #   whole projection in place, and failing here would fail the save,
                #   freshen or index pass that asked for the refresh (#1681).
                # Outcome: log and return; the next refresh, reindex or sweeper
                #   converges the rows. Any other database error still raises.
                race = lost_search_refresh_race(error)
                if race is None:
                    raise
                logger.warning(
                    "Search refresh lost a race with another refresh of the same entity; "
                    "leaving its rows for the next refresh: entity_id={} project_id={} race={}",
                    entity.id,
                    entity.project_id,
                    race,
                )
                return

            logger.debug(
                f"[BackgroundTask] Completed search index for entity_id={entity.id} "
                f"permalink={entity.permalink}"
            )
        except Exception as e:  # pragma: no cover
            # Background task failure logging; exceptions are re-raised.
            # Avoid forcing synthetic failures just for line coverage.
            logger.error(  # pragma: no cover
                f"[BackgroundTask] Failed search index for entity_id={entity.id} "
                f"permalink={entity.permalink} error={e}"
            )
            raise  # pragma: no cover

    async def restore_missing_search_rows(
        self,
        *,
        batch_size: int = VECTOR_SYNC_CHUNK_SIZE,
    ) -> SearchRowRepair:
        """Rebuild search rows for entities that have none; report what was restored.

        Vectors are cut from search rows, and change detection skips unchanged
        files, so an entity whose rows are gone is invisible to search and to every
        embedding path until its file changes (#1826). Rebuilding the projection
        from the entity and its file converges that state on the next pass.

        An entity whose file cannot be read is left alone: the scan that notices
        the file is gone deletes the entity.
        """
        entity_ids = await find_entity_ids_missing_search_rows(
            self.session_maker, self.repository.project_id
        )
        restored: list[RestoredSearchEntity] = []
        unreadable = 0
        failed_entity_ids: list[int] = []
        sample_errors: list[str] = []
        # A migration that recreated search_index can leave every entity without
        # rows. Each batch loads entities with their observations and relations,
        # so batches are loaded, indexed, and dropped one at a time to keep memory
        # bounded by the batch rather than the project.
        for id_batch in batched(entity_ids, batch_size):
            async with db.scoped_session(self.session_maker) as session:
                entities = await self.entity_repository.find_by_ids(session, list(id_batch))
            for entity in entities:
                try:
                    await self.index_entity_data(entity)
                except FileNotFoundError:
                    unreadable += 1
                    continue
                except Exception as error:
                    # Trigger: one file cannot be read or parsed (e.g. invalid UTF-8).
                    # Why: file batches already isolate per-file failures; aborting here
                    #      would stop every later entity from converging on each pass.
                    # Outcome: log it, leave it out of the restored and vector targets,
                    #          and keep repairing the rest. Cancellation still propagates.
                    failed_entity_ids.append(entity.id)
                    sample_errors.append(f"{entity.file_path}: {error}")
                    logger.exception(
                        "Could not restore search rows for entity",
                        project_id=self.repository.project_id,
                        entity_id=entity.id,
                        file_path=entity.file_path,
                    )
                    continue
                restored.append(RestoredSearchEntity(entity_id=entity.id, checksum=entity.checksum))
        if entity_ids:
            logger.info(
                "Restored missing search rows",
                project_id=self.repository.project_id,
                restored=len(restored),
                unreadable=unreadable,
                failed=len(failed_entity_ids),
            )
        return SearchRowRepair(
            restored=tuple(restored),
            failed_entity_ids=tuple(failed_entity_ids),
            sample_errors=tuple(sample_errors[:5]),
        )

    async def semantic_effectively_enabled(self) -> bool:
        """Return whether this runtime can embed, honoring the keyword-only fallback."""
        return await self.repository.semantic_effectively_enabled()

    async def sync_entity_vectors(self, entity_id: int) -> VectorSyncBatchResult:
        """Refresh vector chunks for one entity in repositories that support semantic indexing."""
        async with db.scoped_session(self.session_maker) as session:
            entity = await self.entity_repository.find_by_id(session, entity_id)
        if entity is None:
            await self._clear_entity_vectors(entity_id)
            # Clearing vectors embeds nothing, so the result reports zero chunks.
            # A missing entity is not counted as skipped, matching the batch path.
            return VectorSyncBatchResult(entities_total=1, entities_synced=0, entities_failed=0)

        if not entity_embeddings_enabled(entity):
            await self._clear_entity_vectors(entity_id)
            await self._settle_opted_out_entities({entity.id: entity.checksum})
            # Opted-out entities count as skipped, matching the batch path.
            return VectorSyncBatchResult(
                entities_total=1, entities_synced=0, entities_failed=0, entities_skipped=1
            )

        # A host that cannot load sqlite-vec runs keyword-only (#711): there is
        # nothing to embed into, so indexing and writes must finish without vectors.
        if not await self.repository.semantic_effectively_enabled():
            return VectorSyncBatchResult(
                entities_total=1, entities_synced=0, entities_failed=0, entities_skipped=1
            )

        return await self.repository.sync_entity_vectors(entity_id)

    async def sync_entity_vectors_batch(
        self,
        entity_ids: list[int],
        progress_callback=None,
    ) -> VectorSyncBatchResult:
        """Refresh vector chunks for a batch of entities."""
        if not entity_ids:
            return await self.repository.sync_entity_vectors_batch([])

        # A host that cannot load sqlite-vec runs keyword-only (#711): there is
        # nothing to embed into, so indexing and writes must finish without vectors.
        if not await self.repository.semantic_effectively_enabled():
            return VectorSyncBatchResult(
                entities_total=len(entity_ids),
                entities_synced=0,
                entities_failed=0,
                entities_skipped=len(entity_ids),
            )

        async with db.scoped_session(self.session_maker) as session:
            entities_by_id = {
                entity.id: entity
                for entity in await self.entity_repository.find_by_ids(session, entity_ids)
            }
        unknown_ids = [entity_id for entity_id in entity_ids if entity_id not in entities_by_id]
        opted_out_ids = [
            entity_id
            for entity_id in entity_ids
            if (
                (entity := entities_by_id.get(entity_id)) is not None
                and not entity_embeddings_enabled(entity)
            )
        ]
        if opted_out_ids:
            await asyncio.gather(
                *(self._clear_entity_vectors(entity_id) for entity_id in opted_out_ids)
            )
            await self._settle_opted_out_entities(
                {entity_id: entities_by_id[entity_id].checksum for entity_id in opted_out_ids}
            )

        eligible_entity_ids = [
            entity_id
            for entity_id in entity_ids
            if entity_id in entities_by_id and entity_id not in opted_out_ids
        ]

        cleanup_task = (
            self.repository.sync_entity_vectors_batch(unknown_ids) if unknown_ids else None
        )
        eligible_task = self.repository.sync_entity_vectors_batch(
            eligible_entity_ids,
            progress_callback=progress_callback,
        )
        repository_results = [
            result
            for result in await asyncio.gather(
                cleanup_task if cleanup_task is not None else asyncio.sleep(0, result=None),
                eligible_task,
            )
            if result is not None
        ]

        batch_result = VectorSyncBatchResult(
            entities_total=len(entity_ids),
            entities_synced=sum(result.entities_synced for result in repository_results),
            entities_failed=sum(result.entities_failed for result in repository_results),
            entities_deferred=sum(result.entities_deferred for result in repository_results),
            entities_skipped=(
                len(opted_out_ids)
                + sum(result.entities_skipped for result in repository_results)
                - len(unknown_ids)
            ),
            failed_entity_ids=tuple(
                failed_entity_id
                for result in repository_results
                for failed_entity_id in result.failed_entity_ids
            ),
            deferred_entity_ids=tuple(
                deferred_entity_id
                for result in repository_results
                for deferred_entity_id in result.deferred_entity_ids
            ),
            synced_entity_ids=tuple(
                synced_entity_id
                for result in repository_results
                for synced_entity_id in result.synced_entity_ids
            ),
            sample_errors=tuple(
                dict.fromkeys(
                    error for result in repository_results for error in result.sample_errors
                )
            )[:VECTOR_SYNC_SAMPLE_ERROR_LIMIT],
            vector_index=next(
                (result.vector_index for result in repository_results if result.vector_index),
                "",
            ),
            embedding_model=next(
                (result.embedding_model for result in repository_results if result.embedding_model),
                "",
            ),
            chunks_total=sum(result.chunks_total for result in repository_results),
            chunks_skipped=sum(result.chunks_skipped for result in repository_results),
            embedding_jobs_total=sum(result.embedding_jobs_total for result in repository_results),
            prepare_seconds_total=sum(
                result.prepare_seconds_total for result in repository_results
            ),
            queue_wait_seconds_total=sum(
                result.queue_wait_seconds_total for result in repository_results
            ),
            embed_seconds_total=sum(result.embed_seconds_total for result in repository_results),
            write_seconds_total=sum(result.write_seconds_total for result in repository_results),
        )
        return batch_result

    async def reindex_vectors(
        self,
        progress_callback=None,
        force_full: bool = False,
        *,
        allow_shared_storage_rebuild: bool = False,
    ) -> dict[str, Any]:
        """Rebuild vector embeddings for all entities.

        Args:
            progress_callback: Optional callable(entity_id, completed, total) for progress
                reporting when an entity reaches a terminal state in this run.
            force_full: When True, clear this project's derived vectors first so every
                eligible entity re-embeds from scratch.
            allow_shared_storage_rebuild: True only when this run re-embeds every
                project in the database, so recreating storage shared with other local
                projects destroys nothing this run will not rebuild.

        Returns:
            dict with counts, sampled errors, and the active vector index/model identity.
            ``deferred`` counts entities that still have pending chunks because the
            drain stopped making progress; a non-zero value means the rebuild is
            incomplete and a later incremental run continues it.
            ``search_rows_restored`` counts entities whose missing search rows were
            rebuilt before embedding.
        """
        # Trigger: an entity has no search_index rows (#1826).
        # Why: vectors are cut from search rows, so the sync below would skip it
        #   and still count it as done; `--embeddings` runs no search pass.
        # Outcome: its search rows are rebuilt first, and it embeds in this run. An
        #   entity whose repair failed is reported as an error, not embedded empty.
        repair = await self.restore_missing_search_rows()
        search_rows_restored = len(repair.restored)
        repair_failed = set(repair.failed_entity_ids)

        async with db.scoped_session(self.session_maker) as session:
            entities = await self.entity_repository.find_all(session)
        entity_ids = [entity.id for entity in entities if entity.id not in repair_failed]

        # A host that cannot load sqlite-vec runs keyword-only (#711); its vector
        # tables cannot even be opened, so the whole rebuild is a no-op there.
        if not await self.repository.semantic_effectively_enabled():
            logger.warning("Skipping vector reindex: semantic search is unavailable on this host")
            return {
                "total_entities": len(entity_ids) + len(repair.failed_entity_ids),
                "embedded": 0,
                "skipped": len(entity_ids),
                "errors": len(repair.failed_entity_ids),
                "deferred": 0,
                "sample_errors": repair.sample_errors,
                "vector_index": None,
                "embedding_model": None,
                "search_rows_restored": search_rows_restored,
            }

        # Trigger: an operator asked for a full embedding rebuild.
        # Why: only that explicit request may discard vectors built at another
        #   dimension; this model cannot query them, and nothing else may drop them on
        #   a plain reindex or index pass (#2365). It runs before the stale-row sweep
        #   below, because that sweep reads vector storage and would otherwise fail on
        #   the very storage the rebuild exists to replace.
        # Outcome: mismatched storage is recreated at the configured size first, while
        #   matching storage is untouched and other projects keep their vectors.
        if force_full:
            await self.repository.rebuild_mismatched_vector_storage(
                allow_shared_storage_rebuild=allow_shared_storage_rebuild
            )

        # Clean up stale rows in search_index and search_vector_chunks
        # that reference entity_ids no longer in the entity table
        await self._purge_stale_search_rows()
        if force_full:
            await self._clear_project_vectors_for_full_reindex()

        batch_result = await self.sync_entity_vectors_batch(
            entity_ids,
            progress_callback=progress_callback,
        )
        embedded = batch_result.entities_synced
        skipped = batch_result.entities_skipped
        errors = batch_result.entities_failed + len(repair.failed_entity_ids)
        failed_entity_ids = [*repair.failed_entity_ids, *batch_result.failed_entity_ids]
        sample_errors = [*repair.sample_errors, *batch_result.sample_errors]
        deferred_entity_ids = list(batch_result.deferred_entity_ids)

        # --- Drain deferred shards ---
        # Trigger: an entity had more pending chunks than one shard, so the pass
        # embedded a bounded slice and deferred the rest.
        # Why: an explicit rebuild promises complete coverage, and the bounded shard
        # only exists so one entity cannot monopolize a single pass (#1726).
        # Outcome: deferred entities re-run as incremental passes (force_full already
        # cleared once above) until none remain or a pass stops making progress.
        # Each continuation measures pending chunks at prepare time; requiring that
        # count to strictly shrink guarantees the loop terminates. Entities still
        # deferred when it stops are reported, never counted as embedded.
        previous_pending_chunks: int | None = None
        while deferred_entity_ids:
            continuation = await self.sync_entity_vectors_batch(deferred_entity_ids)
            embedded += continuation.entities_synced
            skipped += continuation.entities_skipped
            errors += continuation.entities_failed
            failed_entity_ids.extend(continuation.failed_entity_ids)
            sample_errors.extend(continuation.sample_errors)
            deferred_entity_ids = list(continuation.deferred_entity_ids)

            pending_chunks = continuation.chunks_total - continuation.chunks_skipped
            if previous_pending_chunks is not None and pending_chunks >= previous_pending_chunks:
                logger.warning(
                    "Stopped draining deferred embeddings: no progress",
                    deferred_entities=len(deferred_entity_ids),
                    pending_chunks=pending_chunks,
                )
                break
            previous_pending_chunks = pending_chunks

        await self.repository.reconcile_vector_index()
        stats = {
            # Failed repairs skip vector sync but are part of what this run covered.
            "total_entities": batch_result.entities_total + len(repair.failed_entity_ids),
            "embedded": embedded,
            "skipped": skipped,
            "errors": errors,
            "deferred": len(deferred_entity_ids),
            "sample_errors": tuple(dict.fromkeys(sample_errors))[:VECTOR_SYNC_SAMPLE_ERROR_LIMIT],
            "vector_index": batch_result.vector_index,
            "embedding_model": batch_result.embedding_model,
            "search_rows_restored": search_rows_restored,
        }

        for failed_entity_id in failed_entity_ids:
            logger.warning(f"Failed to embed entity {failed_entity_id}")

        return stats

    async def _clear_project_vectors_for_full_reindex(self) -> None:
        """Remove this project's derived vectors so a full reindex re-embeds everything.

        Trigger: the operator asked for a full embedding rebuild rather than the
        default incremental vector sync.
        Why: the repository sync path intentionally skips unchanged entities, so
        we need to clear the derived vector state first to force fresh embeddings.
        Outcome: the next batch sync recreates every eligible entity's vectors.
        """
        project_id = self.repository.project_id
        await self.repository.delete_project_vector_rows()
        logger.info("Cleared project vectors for full reindex", project_id=project_id)

    async def _purge_stale_search_rows(self) -> None:
        purged = await self.repository.purge_stale_search_rows()
        await self.repository.delete_stale_vector_rows()
        # Trigger: the sweep deleted FTS5 rows whose backing row is gone.
        # Why: FTS5 keeps the deleted terms in its segment b-trees until a merge.
        # Outcome: one purge per sweep that removed rows; no-op unless the
        #   secure-delete switch is on (#2405).
        if purged:
            await self.repository.purge_deleted_text()
        logger.info(
            "Purged stale search rows", project_id=self.repository.project_id, purged=purged
        )

    async def _settle_opted_out_entities(self, checksums: dict[int, str | None]) -> None:
        """Record that opted-out notes owe no embeddings.

        An opted-out note's content is as current as semantic search will ever make it,
        so it is stamped embedded at its checksum. Opt-out bypasses the repository sync
        boundary that clears deferral markers, so the marker a failed or sharded pass left
        is cleared here too; otherwise it would pin the search freshness forever.
        """
        await self.repository.record_entity_vector_deferrals(
            unfinished_entity_ids=set(),
            completed_entity_ids=set(checksums),
            pass_started_at=datetime.now(timezone.utc),
        )
        await self.repository.record_entity_embedded_checksums(checksums)

    async def _clear_entity_vectors(self, entity_id: int) -> None:
        """Delete derived vector rows for one entity."""
        from basic_memory.repository.search_repository_base import SearchRepositoryBase

        # Trigger: semantic indexing is disabled for this repository instance.
        # Why: repositories only create vector tables when semantic search is enabled.
        # Outcome: skip cleanup because there are no active derived vector rows to maintain.
        if (
            isinstance(self.repository, SearchRepositoryBase)
            and not self.repository._semantic_enabled
        ):
            return

        await self.repository.delete_entity_vector_rows(entity_id)

    async def index_entity_file(
        self,
        entity: Entity,
        session: AsyncSession | None = None,
    ) -> None:
        # Index entity file with no content
        await self.repository.index_item(
            SearchIndexRow(
                id=entity.id,
                entity_id=entity.id,
                type=SearchItemType.ENTITY.value,
                title=_strip_nul(entity.title),
                permalink=entity.permalink,  # Required for Postgres NOT NULL constraint
                file_path=entity.file_path,
                metadata={
                    "note_type": normalize_note_type(entity.note_type),
                },
                created_at=entity.created_at,
                updated_at=entity.updated_at,
                project_id=entity.project_id,
            ),
            session,
        )

    async def index_entity_markdown(
        self,
        entity: Entity,
        content: str | None = None,
        session: AsyncSession | None = None,
    ) -> None:
        """Index an entity and all its observations and relations.

        Args:
            entity: The entity to index
            content: Optional pre-loaded content (avoids file read). If None, will read from file.
            session: Optional caller-owned session; the caller then owns the commit.

        Indexing structure:
        1. Entities
           - permalink: direct from entity (e.g., "specs/search")
           - file_path: physical file location
           - project_id: project context for isolation

        2. Observations
           - permalink: entity permalink + /observations/id (e.g., "specs/search/observations/123")
           - file_path: parent entity's file (where observation is defined)
           - project_id: inherited from parent entity

        3. Relations (only index outgoing relations defined in this file)
           - permalink: from_entity/relation_type/to_entity (e.g., "specs/search/implements/features/search-ui")
           - file_path: source entity's file (where relation is defined)
           - project_id: inherited from source entity

        Each type gets its own row in the search index with appropriate metadata.
        The project_id is automatically added by the repository when indexing.
        """

        rows_to_index = []

        content_stems = []
        content_snippet = ""
        title_variants = self._generate_variants(entity.title)
        content_stems.extend(title_variants)

        if entity.permalink:
            content_stems.extend(self._generate_variants(entity.permalink))

        content_stems.extend(self._generate_variants(entity.file_path))

        entity_tags = self._extract_entity_tags(entity)
        if entity_tags:
            content_stems.extend(entity_tags)

        if content is None:
            content = await self.file_service.read_entity_content(entity)
        if content:
            content_stems.append(content)
            content_snippet = _strip_nul(content)

        entity_content_stems = _strip_nul("\n".join(p for p in content_stems if p and p.strip()))

        if len(entity_content_stems) > MAX_CONTENT_STEMS_SIZE:
            entity_content_stems = entity_content_stems[:MAX_CONTENT_STEMS_SIZE]

        rows_to_index.append(
            SearchIndexRow(
                id=entity.id,
                type=SearchItemType.ENTITY.value,
                title=_strip_nul(entity.title),
                content_stems=entity_content_stems,
                content_snippet=content_snippet,
                permalink=entity.permalink,
                file_path=entity.file_path,
                entity_id=entity.id,
                metadata={
                    "note_type": normalize_note_type(entity.note_type),
                },
                created_at=entity.created_at,
                updated_at=entity.updated_at,
                project_id=entity.project_id,
            )
        )

        seen_permalinks: set[str] = {entity.permalink} if entity.permalink else set()
        for obs in entity.observations:
            obs_permalink = obs.permalink
            if obs_permalink in seen_permalinks:
                logger.debug(f"Skipping duplicate observation permalink: {obs_permalink}")
                continue
            seen_permalinks.add(obs_permalink)

            obs_content_stems = _strip_nul(
                "\n".join(p for p in self._generate_variants(obs.content) if p and p.strip())
            )
            if len(obs_content_stems) > MAX_CONTENT_STEMS_SIZE:  # pragma: no cover
                obs_content_stems = obs_content_stems[:MAX_CONTENT_STEMS_SIZE]  # pragma: no cover
            rows_to_index.append(
                SearchIndexRow(
                    id=obs.id,
                    type=SearchItemType.OBSERVATION.value,
                    title=_strip_nul(f"{obs.category}: {obs.content[:100]}..."),
                    content_stems=obs_content_stems,
                    content_snippet=_strip_nul(obs.content),
                    permalink=obs_permalink,
                    file_path=entity.file_path,
                    category=obs.category,
                    entity_id=entity.id,
                    metadata={
                        "tags": obs.tags,
                    },
                    created_at=obs.created_at or entity.created_at,
                    updated_at=obs.created_at or entity.created_at,
                    project_id=entity.project_id,
                )
            )

        for rel in entity.outgoing_relations:
            relation_title = _strip_nul(
                f"{rel.from_entity.title} -> {rel.to_entity.title}"
                if rel.to_entity
                else f"{rel.from_entity.title}"
            )

            rel_content_stems = _strip_nul(
                "\n".join(p for p in self._generate_variants(relation_title) if p and p.strip())
            )
            rows_to_index.append(
                SearchIndexRow(
                    id=rel.id,
                    title=relation_title,
                    permalink=rel.permalink,
                    content_stems=rel_content_stems,
                    file_path=entity.file_path,
                    type=SearchItemType.RELATION.value,
                    entity_id=entity.id,
                    from_id=rel.from_id,
                    to_id=rel.to_id,
                    relation_type=rel.relation_type,
                    created_at=entity.created_at,
                    updated_at=entity.updated_at,
                    project_id=entity.project_id,
                )
            )

        async with db.scoped_session(self.repository.session_maker, session) as transaction:
            await self.repository.replace_entity_rows(entity.id, rows_to_index, transaction)

    async def delete_by_permalink(self, permalink: str, search_item_type: SearchItemType):
        """Delete the search row one permalink owns for the given row kind."""
        await self.repository.delete_by_permalink(permalink, search_item_type)

    async def delete_by_entity_id(self, entity_id: int):
        """Delete an item from the search index."""
        await self.repository.delete_by_entity_id(entity_id)

    async def purge_deleted_text(self) -> None:
        """Drop deleted note text the full-text index retains after row deletes (#2405).

        Callers invoke this once per delete *batch* (after an interactive delete,
        a watcher delete event, or an index pass that removed files), never per
        entity: the SQLite implementation merges all FTS5 segments, which costs
        about as much as one merge regardless of how many rows were deleted.
        No-op unless config `sqlite_secure_delete` is on.
        """
        await self.repository.purge_deleted_text()

    async def handle_delete(self, entity: Entity):
        """Handle complete entity deletion from search and semantic index state.

        Deletes all search index rows owned by ``entity.id`` directly rather than
        by recomputed permalinks: when a target entity is deleted first,
        ``Relation.to_id`` becomes NULL via ``ON DELETE SET NULL``, which changes
        ``Relation.permalink`` from ``from/type/to_permalink`` to
        ``from/type/to_name`` and would leave orphaned relation rows behind.
        Scoping by ``entity_id`` (and ``project_id``) also preserves #1437: it
        cannot touch another entity's rows even if permalinks collide.
        """
        logger.debug(
            f"Cleaning up search index for entity_id={entity.id}, file_path={entity.file_path}, "
            f"observations={len(entity.observations)}, relations={len(entity.outgoing_relations)}"
        )

        await self.delete_by_entity_id(entity.id)

        # Trigger: entity deletion removes the source rows for this note.
        # Why: semantic chunks/embeddings are stored separately from search_index rows.
        # Outcome: deleting an entity clears both full-text and vector-derived search state.
        await self._clear_entity_vectors(entity.id)
