from collections import defaultdict
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any, Protocol, Optional, List, Sequence

import logfire
from fastapi import HTTPException
from loguru import logger
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from basic_memory.models import MemoryTimeIndex
from basic_memory.repository.search_repository import SearchIndexRow
from basic_memory.repository.semantic_errors import (
    RerankProviderContractError,
    RerankTransientError,
    SemanticEmbeddingTransientError,
    SemanticDependenciesMissingError,
    SemanticSearchDisabledError,
)
from basic_memory.schemas.memory import (
    EntitySummary,
    ObservationSummary,
    RelationSummary,
    MemoryMetadata,
    GraphContext,
    ContextResult,
)
from basic_memory.schemas.search import (
    SearchItemType,
    SearchResult,
    TemporalRangeValue,
    TemporalResultMetadata,
)
from basic_memory.services.context_service import (
    ContextResultRow,
    ContextResult as ServiceContextResult,
)
from basic_memory.temporal import TemporalRange, TemporalRangeAxis


class EntityBatchLookup(Protocol):
    async def find_by_ids_for_hydration(
        self,
        session: AsyncSession,
        ids: List[int],
        *,
        include_cross_project: bool = False,
        include_metadata: bool = False,
    ) -> Sequence[Any]: ...


class EntityServiceBatchLookup(Protocol):
    async def get_entities_by_id(self, ids: List[int]) -> Sequence[Any]: ...


class TemporalAssertionLookup(Protocol):
    async def find_for_sources(
        self,
        session: AsyncSession,
        sources: Sequence[tuple[str, int]],
    ) -> Sequence[MemoryTimeIndex]: ...


# One page of hits, keyed by the (search row type, search row id) pair the projection
# addresses. Empty means "no valid-time metadata was loaded", never "none exists".
type TemporalMetadataBySource = Mapping[tuple[str, int], list[TemporalResultMetadata]]


SEARCH_TIMEOUT_DETAIL = (
    "Search took too long and was stopped. Narrow it with a folder, note type, "
    "or a more specific query, or try again."
)


def is_search_statement_timeout(error: BaseException) -> bool:
    """Whether a search query ran past its time limit, on the client or the server.

    asyncpg's client-side command_timeout raises the builtin TimeoutError, which
    SQLAlchemy passes through untranslated. Postgres's statement_timeout arrives as a
    DBAPIError chained from asyncpg's QueryCanceledError (SQLSTATE 57014). Matching the
    SQLSTATE rather than asyncpg's class keeps the API from importing the driver, which
    SQLite installs must not load at startup (#2103).
    """
    if isinstance(error, TimeoutError):
        return True
    if not isinstance(error, DBAPIError) or error.orig is None:
        return False
    match error.orig.__cause__:
        case object(sqlstate="57014"):  # query_canceled
            return True
        case _:
            return False


@contextmanager
def search_error_boundary() -> Iterator[None]:
    """Map search failures onto HTTP statuses the same way on every search route."""
    try:
        yield
    except SemanticSearchDisabledError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SemanticDependenciesMissingError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RerankTransientError as exc:
        # Returning raw retrieval order would make pagination inconsistent with
        # earlier reranked pages. Preserve ordering semantics and make the outage
        # explicitly retryable instead.
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except SemanticEmbeddingTransientError as exc:
        # The query could not be embedded, so vector and hybrid search cannot run.
        # Keyword search needs no embeddings, so point callers at it.
        raise HTTPException(
            status_code=503,
            detail=f"{exc} Retry later, or run a keyword/text search (mode='text' in bm_search).",
        ) from exc
    except RerankProviderContractError as exc:
        # Upstream reranker returned a malformed response: an upstream fault, not a
        # client error and not a transient outage (those map to a retryable 503).
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except (TimeoutError, DBAPIError) as exc:
        if not is_search_statement_timeout(exc):
            raise
        # Trigger: a search statement hit the database or client time limit (#3365).
        # Why: left unhandled it became a 500 after 30+ seconds, which MCP clients
        #     retried into the same timeout. The search cannot succeed by waiting.
        # Outcome: a bounded 504 that says what happened and how to narrow the search.
        logger.warning("Search timed out: {error_type}", error_type=type(exc).__name__)
        raise HTTPException(status_code=504, detail=SEARCH_TIMEOUT_DETAIL) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def get_entities_by_id_lookup(
    entity_service: EntityServiceBatchLookup,
    entity_ids: Sequence[int],
) -> dict[int, Any]:
    """Fetch an entity batch once and index it by internal identity."""
    if not entity_ids:
        return {}
    entities = await entity_service.get_entities_by_id(list(entity_ids))
    return {entity.id: entity for entity in entities}


def _required_str(value: str | None, field_name: str) -> str:
    """Return a required search field or fail before producing invalid response data."""
    if value is None:
        raise ValueError(f"Search result is missing required field: {field_name}")
    return value


def frontmatter_summary(metadata: Mapping[str, Any] | None) -> str | None:
    """Return the note's author-written frontmatter summary, when it has a usable one.

    Only a plain string counts. A list, number or mapping is not a summary, and a
    blank one says nothing, so both fall back to the response a caller gets today
    rather than being rendered or synthesized into prose.
    """
    if metadata is None:
        return None
    value = metadata.get("summary")
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _search_item_type(value: str | SearchItemType) -> SearchItemType:
    """Normalize repository row type strings into the public search enum."""
    return value if isinstance(value, SearchItemType) else SearchItemType(value)


async def to_graph_context(
    context_result: ServiceContextResult,
    entity_repository: EntityBatchLookup,
    session: AsyncSession,
    page: Optional[int] = None,
    page_size: Optional[int] = None,
    include_summaries: bool = False,
) -> GraphContext:
    with logfire.span(
        "memory.hydrate_context",
        domain="memory",
        action="build_context",
        phase="hydrate_context",
        page=page,
        page_size=page_size,
        result_count=len(context_result.results),
    ):
        # First pass: collect all entity IDs needed for external_id lookup
        # This includes: entity primary results, observation parent entities, relation from/to entities
        entity_ids_needed: set[int] = set()
        for context_item in context_result.results:
            for item in (
                [context_item.primary_result]
                + context_item.observations
                + context_item.related_results
            ):
                item_type = _search_item_type(item.type)
                if item_type == SearchItemType.ENTITY:
                    # Entity's own ID for its external_id
                    entity_ids_needed.add(item.id)
                elif item_type == SearchItemType.OBSERVATION:
                    # Parent entity ID for entity_external_id
                    if item.entity_id:
                        entity_ids_needed.add(item.entity_id)
                elif item_type == SearchItemType.RELATION:
                    # Source and target entity IDs for external_ids
                    if item.from_id:
                        entity_ids_needed.add(item.from_id)
                    if item.to_id:
                        entity_ids_needed.add(item.to_id)

        # Batch fetch just the entity fields needed to shape the response.
        entity_title_lookup: dict[int, str] = {}
        entity_external_id_lookup: dict[int, str] = {}
        entity_summary_lookup: dict[int, str] = {}
        if entity_ids_needed:
            with logfire.span(
                "memory.hydrate_context.lookup_entities",
                domain="memory",
                action="build_context",
                phase="lookup_entities",
                result_count=len(entity_ids_needed),
            ):
                # A relation row can still point at an entity in another project
                # when traversal was confined to the seed project; hydrating it
                # then would name an entity the caller was not cleared to see.
                entities = await entity_repository.find_by_ids_for_hydration(
                    session,
                    list(entity_ids_needed),
                    include_cross_project=context_result.metadata.cross_project,
                    include_metadata=include_summaries,
                )
            for e in entities:
                entity_title_lookup[e.id] = e.title
                entity_external_id_lookup[e.id] = e.external_id
                # Trigger: the caller asked for author-written summaries.
                # Why: the frontmatter JSON is only loaded when it was asked for, and
                #     reading an unloaded column on an async entity raises.
                # Outcome: summaries ride the batch lookup that already ran; the
                #     default path reads no extra column and no note body.
                if include_summaries:
                    summary = frontmatter_summary(e.entity_metadata)
                    if summary is not None:
                        entity_summary_lookup[e.id] = summary

        # Helper function to convert items to summaries
        def to_summary(
            item: SearchIndexRow | ContextResultRow,
        ) -> EntitySummary | ObservationSummary | RelationSummary:
            item_type = _search_item_type(item.type)
            match item_type:
                case SearchItemType.ENTITY:
                    return EntitySummary(
                        external_id=entity_external_id_lookup.get(item.id, ""),
                        entity_id=item.id,
                        title=_required_str(item.title, "title"),
                        permalink=item.permalink,
                        content=item.content,
                        summary=entity_summary_lookup.get(item.id),
                        file_path=_required_str(item.file_path, "file_path"),
                        created_at=item.created_at,
                        updated_at=(item.updated_at if isinstance(item, SearchIndexRow) else None),
                    )
                case SearchItemType.OBSERVATION:
                    entity_ext_id = None
                    entity_title = None
                    if item.entity_id:
                        entity_ext_id = entity_external_id_lookup.get(item.entity_id)
                        entity_title = entity_title_lookup.get(item.entity_id)
                    return ObservationSummary(
                        observation_id=item.id,
                        entity_id=item.entity_id,
                        entity_external_id=entity_ext_id,
                        title=entity_title,
                        file_path=_required_str(item.file_path, "file_path"),
                        category=_required_str(item.category, "category"),
                        content=_required_str(item.content, "content"),
                        permalink=_required_str(item.permalink, "permalink"),
                        created_at=item.created_at,
                    )
                case SearchItemType.RELATION:
                    from_title = entity_title_lookup.get(item.from_id) if item.from_id else None
                    to_title = entity_title_lookup.get(item.to_id) if item.to_id else None
                    from_ext_id = (
                        entity_external_id_lookup.get(item.from_id) if item.from_id else None
                    )
                    to_ext_id = entity_external_id_lookup.get(item.to_id) if item.to_id else None
                    return RelationSummary(
                        relation_id=item.id,
                        entity_id=item.entity_id,
                        title=_required_str(item.title, "title"),
                        file_path=_required_str(item.file_path, "file_path"),
                        permalink=_required_str(item.permalink, "permalink"),
                        relation_type=_required_str(item.relation_type, "relation_type"),
                        from_entity=from_title,
                        from_entity_id=item.from_id,
                        from_entity_external_id=from_ext_id,
                        to_entity=to_title,
                        to_name=item.to_name,
                        to_entity_id=item.to_id,
                        to_entity_external_id=to_ext_id,
                        created_at=item.created_at,
                    )

        with logfire.span(
            "memory.hydrate_context.shape_results",
            domain="memory",
            action="build_context",
            phase="shape_results",
            result_count=len(context_result.results),
        ):
            hierarchical_results = []
            for context_item in context_result.results:
                primary_result = to_summary(context_item.primary_result)
                observations = [
                    summary
                    for summary in (to_summary(obs) for obs in context_item.observations)
                    if isinstance(summary, ObservationSummary)
                ]
                related = [to_summary(rel) for rel in context_item.related_results]
                hierarchical_results.append(
                    ContextResult(
                        primary_result=primary_result,
                        observations=observations,
                        related_results=related,
                    )
                )

        metadata = MemoryMetadata(
            uri=context_result.metadata.uri,
            types=context_result.metadata.types,
            depth=context_result.metadata.depth,
            timeframe=context_result.metadata.timeframe,
            generated_at=context_result.metadata.generated_at,
            primary_count=context_result.metadata.primary_count,
            related_count=context_result.metadata.related_count,
            total_results=context_result.metadata.primary_count
            + context_result.metadata.related_count,
            total_relations=context_result.metadata.total_relations,
            total_observations=context_result.metadata.total_observations,
        )

        return GraphContext(
            results=hierarchical_results,
            metadata=metadata,
            page=page,
            page_size=page_size,
            has_more=context_result.metadata.has_more,
            relations_pending=context_result.metadata.relations_pending,
        )


def temporal_result_metadata(row: MemoryTimeIndex) -> TemporalResultMetadata:
    """Shape one projected assertion into the value a caller sees.

    Rebuilding the domain range from the stored scalars re-runs its invariants, so a
    row that somehow violated them surfaces here instead of being rendered as a
    plausible-looking interval.
    """
    valid_during = TemporalRange(
        axis=TemporalRangeAxis(row.range_axis),
        lower=row.lower_value,
        upper=row.upper_value,
        lower_inclusive=row.lower_inclusive,
        upper_inclusive=row.upper_inclusive,
        is_empty=row.is_empty,
    )
    return TemporalResultMetadata(
        kind=row.time_kind,
        valid_during=TemporalRangeValue(
            axis=valid_during.axis.value,
            literal=str(valid_during),
            lower=valid_during.lower,
            upper=valid_during.upper,
            lower_inclusive=valid_during.lower_inclusive,
            upper_inclusive=valid_during.upper_inclusive,
            is_empty=valid_during.is_empty,
        ),
        source_text=row.source_text,
    )


async def load_temporal_metadata(
    temporal_repository: TemporalAssertionLookup,
    session: AsyncSession,
    results: Sequence[SearchIndexRow],
) -> dict[tuple[str, int], list[TemporalResultMetadata]]:
    """Load the authored valid-time assertions behind one page of search hits.

    Keyed on the search row's own ``(type, id)`` pair, which is exactly the address
    the projection stores -- so an observation hit resolves to the assertions written
    on that observation, not to its note's other assertions.
    """
    sources = [(result.type, result.id) for result in results]
    if not sources:
        return {}

    with logfire.span(
        "search.hydrate_results.fetch_temporal",
        domain="search",
        action="search",
        phase="fetch_temporal",
        result_count=len(sources),
    ):
        rows = await temporal_repository.find_for_sources(session, sources)

    by_source: defaultdict[tuple[str, int], list[TemporalResultMetadata]] = defaultdict(list)
    for row in rows:
        by_source[(row.source_type, row.source_id)].append(temporal_result_metadata(row))
    return dict(by_source)


async def to_search_results(
    entity_service: EntityServiceBatchLookup,
    results: List[SearchIndexRow],
    *,
    temporal_by_source: TemporalMetadataBySource | None = None,
    project_external_ids: Mapping[int, str] | None = None,
) -> list[SearchResult]:
    """Shape one page of search rows into the public result.

    ``project_external_ids`` maps each row's project to its external id; a caller
    that knows the projects passes it and results carry both identities.
    """
    with logfire.span(
        "search.hydrate_results",
        domain="search",
        action="search",
        phase="hydrate_results",
        result_count=len(results),
    ):
        # Collect all unique entity IDs across all results in a single pass
        # This avoids N+1 queries — one batch fetch instead of one per result
        all_entity_ids: set[int] = set()
        for result in results:
            for eid in (result.entity_id, result.from_id, result.to_id):
                if eid is not None:
                    all_entity_ids.add(eid)

        # Single batch fetch for all entities
        entities_by_id: dict[int, Any] = {}
        with logfire.span(
            "search.hydrate_results.fetch_entities",
            domain="search",
            action="search",
            phase="fetch_entities",
            result_count=len(all_entity_ids),
        ):
            entities_by_id = await get_entities_by_id_lookup(
                entity_service,
                list(all_entity_ids),
            )

        search_results = []
        with logfire.span(
            "search.hydrate_results.shape_results",
            domain="search",
            action="search",
            phase="shape_results",
            result_count=len(results),
        ):
            for result in results:
                entity_id = None
                observation_id = None
                relation_id = None

                if result.type == SearchItemType.ENTITY:
                    entity_id = result.id
                elif result.type == SearchItemType.OBSERVATION:
                    observation_id = result.id
                    entity_id = result.entity_id
                elif result.type == SearchItemType.RELATION:
                    relation_id = result.id
                    entity_id = result.entity_id

                # Look up entities by their specific IDs
                parent_entity = entities_by_id.get(result.entity_id) if result.entity_id else None
                from_entity = entities_by_id.get(result.from_id) if result.from_id else None
                to_entity = entities_by_id.get(result.to_id) if result.to_id else None

                search_results.append(
                    SearchResult(
                        title=_required_str(result.title, "title"),
                        type=_search_item_type(result.type),
                        permalink=result.permalink,
                        score=result.score if result.score is not None else 0.0,
                        entity=parent_entity.permalink if parent_entity else None,
                        # Parent entity UUID, so hosted MCP can deep-link the note this hit
                        # belongs to. Available for entity, observation, and relation results
                        # because each row carries its owning entity's id (#1423).
                        external_id=parent_entity.external_id if parent_entity else None,
                        content=result.content,
                        content_length=result.content_length,
                        content_truncated=result.content_truncated,
                        matched_chunk=result.matched_chunk_text,
                        file_path=_required_str(result.file_path, "file_path"),
                        updated_at=result.updated_at,
                        metadata=result.metadata,
                        entity_id=entity_id,
                        observation_id=observation_id,
                        relation_id=relation_id,
                        category=result.category,
                        from_entity=from_entity.permalink if from_entity else None,
                        to_entity=to_entity.permalink if to_entity else None,
                        relation_type=result.relation_type,
                        temporal=(
                            temporal_by_source.get((result.type, result.id))
                            if temporal_by_source
                            else None
                        ),
                        project_id=result.project_id,
                        project_external_id=(
                            project_external_ids.get(result.project_id)
                            if project_external_ids
                            else None
                        ),
                    )
                )
        return search_results
