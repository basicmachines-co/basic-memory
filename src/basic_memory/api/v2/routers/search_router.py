"""V2 router for search operations.

This router uses external_id UUIDs for stable, API-friendly routing.
V1 uses string-based project names which are less efficient and less stable.
"""

from fastapi import APIRouter, Path, Response

import logfire
from basic_memory import db
from basic_memory.services.script_search import search_page
from basic_memory.api.v2.utils import (
    load_temporal_metadata,
    temporal_result_metadata,
    search_error_boundary,
    to_search_results,
)
from basic_memory.read_cache import ReadCacheOperation
from basic_memory.read_cache.policy import SEARCH_READ_CACHE_TTL_SECONDS
from basic_memory.read_cache.routes import ReadCacheRoute, cached_read, content_group
from basic_memory.deps import (
    AppConfigDep,
    ObservationRepositoryV2ExternalDep,
    EntityServiceV2ExternalDep,
    MemoryTimeIndexRepositoryV2ExternalDep,
    ProjectExternalIdPathDep,
    SearchReindexSchedulerDep,
    SearchServiceV2ExternalDep,
    SessionMakerDep,
)
from basic_memory.repository.metadata_filters import parse_metadata_filters
from basic_memory.repository.search_repository import create_search_repository
from basic_memory.repository.search_scope import ProjectScope
from basic_memory.repository.semantic_errors import SemanticSearchDisabledError
from basic_memory.repository.semantic_runtime import semantic_runtime_available
from basic_memory.repository.semantic_index_freshness import semantic_index_current_as_of
from basic_memory.schemas.search import SearchQuery, SearchResponse, TemporalResultMetadata
from basic_memory.schemas.observations import ObservationQuery, ObservationPage, TimelineObservation
from basic_memory.utils import ensure_timezone_aware
from basic_memory.services.search_guidance import unspaced_script_query_hint

# App registration mounts this router at /v2/projects/{project_id}.
router = APIRouter(tags=["search"], route_class=ReadCacheRoute)


# QUERY only: a search is a safe, cacheable read with a body (RFC 9110 draft).
# OpenAPI cannot describe QUERY, so the route stays out of the schema.
@router.api_route(
    "/search/",
    methods=["QUERY"],
    response_model=SearchResponse,
    include_in_schema=False,
    dependencies=[
        cached_read(
            ReadCacheOperation.search,
            group=content_group,
            ttl_seconds=SEARCH_READ_CACHE_TTL_SECONDS,
            hit_headers={"Accept-Query": "application/json"},
        )
    ],
)
async def search(
    query: SearchQuery,
    search_service: SearchServiceV2ExternalDep,
    entity_service: EntityServiceV2ExternalDep,
    temporal_repository: MemoryTimeIndexRepositoryV2ExternalDep,
    session_maker: SessionMakerDep,
    app_config: AppConfigDep,
    response: Response,
    internal_project_id: ProjectExternalIdPathDep,
    project_id: str = Path(..., description="Project external UUID"),
    page: int = 1,
    page_size: int = 10,
) -> SearchResponse:
    """Search across all knowledge and documents in a project.

    V2 uses external_id UUIDs for stable API references.

    Args:
        project_id: Project external UUID from URL path
        query: Search query parameters (text, filters, etc.)
        search_service: Search service scoped to project
        entity_service: Entity service scoped to project
        temporal_repository: Valid-time projection, read to explain temporal matches
        session_maker: Session factory for the temporal hydration and freshness reads
        app_config: Configuration that says whether semantic search can run here
        page: Page number for pagination
        page_size: Number of results per page

    Returns:
        SearchResponse with paginated search results
    """
    response.headers["Accept-Query"] = "application/json"
    # Read from the request rather than from the parsed filter: this is a plain field
    # check that cannot raise, and reaching the hydration step below already proves
    # the service accepted and executed the filter.
    temporal_requested = query.has_temporal_filter()
    with logfire.span(
        "api.request.search",
        entrypoint="api",
        domain="search",
        action="search",
        page=page,
        page_size=page_size,
        retrieval_mode=query.retrieval_mode.value,
        has_query=bool(
            (query.text and query.text.strip())
            or query.title
            or query.permalink
            or query.permalink_match
        ),
        has_filters=bool(
            query.note_types
            or query.entity_types
            or query.categories
            or query.metadata_filters
            or query.file_path_prefix
            or temporal_requested
        ),
        has_temporal_filter=temporal_requested,
    ):
        offset = (page - 1) * page_size
        # A malformed filter is the caller's mistake, known before any query
        # runs. Refusing it here answers 400 without scheduling the search
        # and count queries that would each fail on the same parse.
        if query.metadata_filters:
            with search_error_boundary():
                parse_metadata_filters(query.metadata_filters)
        with search_error_boundary():
            with logfire.span(
                "api.search.search.execute_query",
                domain="search",
                action="search",
                phase="execute_query",
                page=page,
                page_size=page_size,
            ):
                # Trigger: every paged search reads one row past its page.
                # Why: the probe row only proves has_more; the route slices it away
                #   before shaping results, so its snippet and excerpts would be read
                #   and then discarded -- the largest per-row cost after ranking (#1746).
                # Outcome: retrieval reads limit=page_size + 1 rows as before, and
                #   hydrates preview text for the page_size rows that are returned.
                results = await search_page(
                    search_service, query, offset=offset, page_size=page_size
                )

        with logfire.span(
            "api.search.search.paginate_results",
            domain="search",
            action="search",
            phase="paginate_results",
            result_count=len(results),
        ):
            # Why no exact count: a COUNT(*) over every match cost as much as the
            #   search on large projects, and semantic modes would need a second
            #   retrieval to count at all. One row past the page answers has_more.
            # Outcome: total is a lower bound, marked inexact: a row returned at this
            #   offset proves the ranking holds at least offset + len(results) rows. An
            #   empty page proves nothing about the offset it skipped, so it reports 0.
            has_more = len(results) > page_size
            if has_more:
                results = results[:page_size]
            total = offset + len(results) if results else 0

        with logfire.span(
            "api.search.search.hydrate_results",
            domain="search",
            action="search",
            phase="hydrate_results",
            result_count=len(results),
        ):
            # Trigger: the caller asked a valid-time question.
            # Why: the assertions explain *why* each hit matched, but loading them
            #   costs a query, and a search with no temporal filter has nothing to
            #   explain -- so ordinary searches stay exactly as expensive as before.
            # Outcome: temporal metadata rides along only on temporal searches.
            temporal_by_source = {}
            if temporal_requested:
                async with db.scoped_session(session_maker) as session:
                    temporal_by_source = await load_temporal_metadata(
                        temporal_repository, session, results
                    )
            search_results = await to_search_results(
                entity_service,
                results,
                temporal_by_source=temporal_by_source,
                project_external_ids={internal_project_id: project_id},
            )
        with logfire.span(
            "api.search.search.build_response",
            domain="search",
            action="search",
            phase="build_response",
            result_count=len(search_results),
        ):
            current_as_of = await semantic_index_current_as_of(
                session_maker, app_config, ProjectScope.single(internal_project_id)
            )
            result = SearchResponse(
                results=search_results,
                current_page=page,
                page_size=page_size,
                total=total,
                total_is_exact=False,
                has_more=has_more,
                # A later empty page is pagination, not evidence of a compound miss.
                # Guidance adds no retrieval pass and makes no index-completeness claim.
                query_hint=unspaced_script_query_hint(query)
                if page == 1 and not search_results and total == 0
                else None,
                # None, not False, when nothing was asked: an ordinary search
                # payload stays exactly what it was before valid time existed.
                temporal_applied=True if temporal_requested else None,
                semantic_index_current_as_of=current_as_of,
            )
            return result


@router.post("/search/reindex")
async def reindex(
    search_reindex_scheduler: SearchReindexSchedulerDep,
    project_id: ProjectExternalIdPathDep,
):
    """Recreate and populate the search index for a project.

    This is a background operation that rebuilds the search index
    from scratch. Useful after bulk updates or if the index becomes
    corrupted.

    Args:
        project_id: Project external UUID from URL path
        search_reindex_scheduler: Search reindex scheduler for background work

    Returns:
        Status message indicating reindex has been initiated
    """
    search_reindex_scheduler.schedule_search_reindex(project_id=project_id)
    return {"status": "ok", "message": "Reindex initiated"}


@router.api_route("/search/observations", methods=["QUERY"], include_in_schema=False)
async def observation_timeline(
    query: ObservationQuery,
    repository: ObservationRepositoryV2ExternalDep,
    app_config: AppConfigDep,
    temporal_repository: MemoryTimeIndexRepositoryV2ExternalDep,
    session_maker: SessionMakerDep,
) -> ObservationPage:
    """List current observations with their recorded date and authored assertions."""
    scores: dict[int, float | None] = {}
    cursor = None
    truncated = False
    if query.mode != "literal":
        # Retrieval owns its sessions. Acquire the hydration session only after it returns.
        with search_error_boundary():
            if not semantic_runtime_available(app_config):
                raise SemanticSearchDisabledError(
                    "Semantic search is unavailable. Use mode='literal' for substring matching."
                )
            search = create_search_repository(session_maker, repository.project_id, app_config)
            hits = await search.ranked_observations(query)
        scores = {hit.id: hit.score for hit in hits[: query.limit]}
        if len(hits) > query.limit:
            next_offset = query.rank_offset + query.limit
            if next_offset > query.max_rank_offset:
                truncated = True
            else:
                cursor = f"{query.mode}|{next_offset}"

    async with db.scoped_session(session_maker) as session:
        current_as_of = None
        if query.mode == "literal":
            rows = await repository.timeline(session, query)
            page = rows[: query.limit]
            if len(rows) > query.limit:
                last = page[-1]
                recorded = ensure_timezone_aware(last.created_at or last.entity.created_at)
                cursor = f"{recorded.isoformat()}|{last.id}"
        else:
            page = await repository.by_rank(session, list(scores))
            current_as_of = await semantic_index_current_as_of(
                session_maker,
                app_config,
                ProjectScope.single(repository.project_id),
                session=session,
            )
        assertions = await temporal_repository.find_for_sources(
            session, [("observation", row.id) for row in page]
        )
        by_id: dict[int, list[TemporalResultMetadata]] = {}
        for assertion in assertions:
            by_id.setdefault(assertion.source_id, []).append(temporal_result_metadata(assertion))
        items = [
            TimelineObservation(
                entity_external_id=row.entity.external_id,
                title=row.entity.title,
                file_path=row.entity.file_path,
                permalink=row.permalink,
                category=row.category,
                content=row.content,
                context=row.context,
                tags=row.tags or [],
                created_at=ensure_timezone_aware(row.created_at or row.entity.created_at),
                score=scores.get(row.id),
                inferred=row.created_at is None or bool(row.created_at_inferred),
                temporal=by_id.get(row.id, []),
            )
            for row in page
        ]
        return ObservationPage(
            observations=items,
            next_cursor=cursor,
            truncated=truncated,
            semantic_index_current_as_of=current_as_of,
        )
