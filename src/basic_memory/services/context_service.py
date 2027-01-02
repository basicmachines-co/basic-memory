"""Service for building rich context from the knowledge graph."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, List, Optional, Tuple, TYPE_CHECKING


from loguru import logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import logfire
from basic_memory import db
from basic_memory.repository.entity_repository import EntityRepository
from basic_memory.repository.observation_repository import ObservationRepository
from basic_memory.repository.postgres_search_repository import PostgresSearchRepository
from basic_memory.repository.search_repository import SearchRepository, SearchIndexRow
from basic_memory.schemas.memory import MemoryUrl, memory_url_path
from basic_memory.schemas.search import SearchItemType
from basic_memory.utils import ensure_timezone_aware, generate_permalink
from basic_memory.workspace_context import workspace_slug_for_canonical_permalinks

if TYPE_CHECKING:
    from basic_memory.services.link_resolver import LinkResolver


@dataclass
class ContextResultRow:
    type: str
    id: int
    title: str
    permalink: str
    file_path: str
    depth: int
    root_id: int
    created_at: datetime
    from_id: Optional[int] = None
    to_id: Optional[int] = None
    relation_type: Optional[str] = None
    to_name: Optional[str] = None
    content: Optional[str] = None
    category: Optional[str] = None
    entity_id: Optional[int] = None

    def __post_init__(self) -> None:
        """Make created_at timezone-aware, as SearchIndexRow does for primary results.

        The related-items query returns raw timestamps (a naive datetime, or a string on
        SQLite), so without this a primary result and its related rows report the same
        clock in two different shapes.
        """
        if isinstance(self.created_at, str):
            self.created_at = datetime.fromisoformat(self.created_at)
        self.created_at = ensure_timezone_aware(self.created_at)


@dataclass(frozen=True, slots=True)
class RelatedTraversal:
    """One traversal statement's rows and the pending-incoming-link verdict.

    Both come from the same statement on purpose: read separately they can
    straddle a resolution commit and report "no backlinks, not pending".
    """

    results: List[ContextResultRow]
    relations_pending: bool


# Trigger: a publication rewrites a relation's target id to NULL and a later
#   resolution pass fills it in, so the traversal cannot see that edge (#2206).
# Why: the probe has to run inside the traversal statement, because a second
#   statement can observe a resolution commit the first one missed.
# Outcome: one predicate, spelled out from RelationRepository's
#   current_relation_generation_predicate plus LEGACY_RELATION_GENERATION, that
#   both backends and both query builders share. `s` is a seed note and `r` an
#   unresolved relation row whose `to_name` has its display text removed.
PENDING_INCOMING_LINK_PREDICATE = """
    (
        r.to_name = s.permalink
        OR r.to_name = s.file_path
        OR (
            r.to_name = s.title
            AND (
                SELECT COUNT(*) FROM entity titled
                WHERE titled.project_id = :project_id AND titled.title = s.title
            ) = 1
        )
    )
    AND (
        EXISTS (
            SELECT 1 FROM note_content nc
            WHERE nc.project_id = :project_id
              AND nc.entity_id = r.from_id
              AND nc.db_version = r.generation
        )
        OR (
            r.generation = 0
            AND NOT EXISTS (
                SELECT 1 FROM note_content nc
                WHERE nc.project_id = :project_id
                  AND nc.entity_id = r.from_id
            )
        )
    )
"""


@dataclass
class ContextResultItem:
    """A hierarchical result containing a primary item with its observations and related items."""

    primary_result: ContextResultRow | SearchIndexRow
    observations: List[ContextResultRow] = field(default_factory=list)
    related_results: List[ContextResultRow] = field(default_factory=list)


@dataclass
class ContextMetadata:
    """Metadata about a context result."""

    uri: Optional[str] = None
    types: Optional[List[SearchItemType]] = None
    depth: int = 1
    timeframe: Optional[str] = None
    generated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    primary_count: int = 0
    related_count: int = 0
    total_observations: int = 0
    total_relations: int = 0
    has_more: bool = False
    # Whether related results may include entities from other projects. Response
    # shaping reads it so hydration never names an entity traversal did not allow.
    cross_project: bool = True
    # Whether an incoming link to a returned note is written but not yet resolved.
    # Interior flag: response shaping forwards it, readiness and pagination ignore it.
    relations_pending: bool = False


@dataclass
class ContextResult:
    """Complete context result with metadata."""

    results: List[ContextResultItem] = field(default_factory=list)
    metadata: ContextMetadata = field(default_factory=ContextMetadata)


class ContextService:
    """Service for building rich context from memory:// URIs.

    Handles three types of context building:
    1. Direct permalink lookup - exact match on path
    2. Pattern matching - using * wildcards
    3. Special modes via params (e.g., 'related')
    """

    def __init__(
        self,
        search_repository: SearchRepository,
        entity_repository: EntityRepository,
        observation_repository: ObservationRepository,
        link_resolver: Optional[LinkResolver] = None,
        session_maker: async_sessionmaker[AsyncSession] | None = None,
        cross_project_traversal: bool = True,
    ):
        """Create a context service.

        Args:
            cross_project_traversal: Follow explicit relations into other projects.
                Local installs own every project, so this defaults on. A host whose
                projects have separate readers (Basic Memory Cloud) turns it off so
                a caller authorized for one project cannot read another project's
                note titles and links through the graph.
        """
        self.search_repository = search_repository
        self.entity_repository = entity_repository
        self.observation_repository = observation_repository
        self.link_resolver = link_resolver
        self.session_maker = session_maker
        self.cross_project_traversal = cross_project_traversal

    def _require_session_maker(self) -> async_sessionmaker[AsyncSession]:
        """Fail fast when a session-opening path runs without a session maker."""
        if self.session_maker is None:  # pragma: no cover
            raise ValueError("session_maker is required for ContextService")
        return self.session_maker

    async def _search_pattern_primary(
        self, permalink_match: str, *, limit: int, offset: int
    ) -> List[SearchIndexRow]:
        """Match a pattern to its primary rows, preferring notes.

        A pattern such as ``plans/*`` selects notes, so observation and relation
        rows it also matches are not primary results (#1843). Patterns also
        address graph rows directly (``components/*/part_of/*workflow*``), so
        fall back to the unfiltered match only when the pattern names no note.
        """
        notes = await self.search_repository.search(
            permalink_match=permalink_match,
            search_item_types=[SearchItemType.ENTITY],
            limit=limit,
            offset=offset,
        )
        if notes:
            return notes

        # Trigger: a page after the first has no notes for this pattern.
        # Why: falling back here would put relation rows on page two of a note
        #      pattern whose page one returned notes.
        # Outcome: only a pattern that names no note at all reaches the graph-row
        #          fallback, and pagination stays within one row kind.
        if offset:
            first_page_notes = await self.search_repository.search(
                permalink_match=permalink_match,
                search_item_types=[SearchItemType.ENTITY],
                limit=1,
                offset=0,
            )
            if first_page_notes:
                return []

        return await self.search_repository.search(
            permalink_match=permalink_match,
            limit=limit,
            offset=offset,
        )

    async def build_context(
        self,
        memory_url: Optional[MemoryUrl] = None,
        types: Optional[List[SearchItemType]] = None,
        depth: int = 1,
        since: Optional[datetime] = None,
        limit=10,
        offset=0,
        max_related: int = 10,
        relation_types: Optional[List[str]] = None,
        include_observations: bool = True,
        exclude_projector_owned: bool = False,
    ) -> ContextResult:
        """Build rich context from a memory:// URI.

        ``exclude_projector_owned`` applies to the recent-activity listing (no
        ``memory_url``): it leaves the wiki projector's own index.md and log.md out.
        A memory URL names what the caller asked for, so it is never filtered.
        """
        logger.debug(
            f"Building context for URI: '{memory_url}' depth: '{depth}' since: '{since}' limit: '{limit}' offset: '{offset}'  max_related: '{max_related}'"
        )

        with logfire.span(
            "memory.build_context",
            domain="memory",
            action="build_context",
            phase="build_context",
            limit=limit,
            offset=offset,
        ):
            fetch_limit = limit + 1

            normalized_path: Optional[str] = None
            with logfire.span(
                "memory.build_context.resolve_primary",
                domain="memory",
                action="build_context",
                phase="resolve_primary",
            ):
                if memory_url:
                    path = memory_url_path(memory_url)
                    has_wildcard = "*" in path

                    if has_wildcard:
                        parts = path.split("*")
                        normalized_parts = [
                            generate_permalink(part, split_extension=False) if part else ""
                            for part in parts
                        ]
                        normalized_path = "*".join(normalized_parts)
                        logger.debug(f"Pattern search for '{normalized_path}'")
                        primary = await self._search_pattern_primary(
                            normalized_path, limit=fetch_limit, offset=offset
                        )

                        # Trigger: a workspace-qualified pattern matched nothing while a
                        #   workspace permalink context is active.
                        # Why: rows written before workspace canonicalization (or via
                        #   clients that didn't forward workspace headers) store
                        #   project-qualified permalinks; a workspace-prefixed pattern
                        #   can never match those legacy rows (#957).
                        # Outcome: retry once with the workspace prefix stripped so the
                        #   pattern matches the index form the rows actually carry.
                        if not primary:
                            workspace_slug = workspace_slug_for_canonical_permalinks()
                            ws_prefix = f"{workspace_slug}/" if workspace_slug else None
                            if ws_prefix and normalized_path.startswith(ws_prefix):
                                fallback_path = normalized_path.removeprefix(ws_prefix)
                                logger.debug(
                                    f"Pattern search fallback without workspace prefix: "
                                    f"'{fallback_path}'"
                                )
                                primary = await self._search_pattern_primary(
                                    fallback_path, limit=fetch_limit, offset=offset
                                )
                    else:
                        normalized_path = generate_permalink(path, split_extension=False)
                        logger.debug(f"Direct lookup for '{normalized_path}'")
                        primary = await self.search_repository.search(
                            permalink=normalized_path, limit=fetch_limit, offset=offset
                        )

                        if not primary and self.link_resolver:
                            async with db.scoped_session(self._require_session_maker()) as session:
                                # strict=True: a title shared by several notes raises
                                #   AmbiguousIdentifierError instead of picking one, the
                                #   same refusal read_note gives for that title.
                                entity = await self.link_resolver.resolve_link(
                                    path,
                                    use_search=False,
                                    strict=True,
                                    session=session,
                                )
                            if entity:
                                logger.debug(
                                    f"LinkResolver resolved '{path}' to permalink '{entity.permalink}'"
                                )
                                normalized_path = entity.permalink
                                primary = await self.search_repository.search(
                                    permalink=entity.permalink,
                                    limit=fetch_limit,
                                    offset=offset,
                                )
                else:
                    logger.debug(f"Build context for '{types}'")
                    primary = await self.search_repository.search(
                        search_item_types=types,
                        after_date=since,
                        limit=fetch_limit,
                        offset=offset,
                        exclude_projector_owned=exclude_projector_owned,
                    )

            has_more = len(primary) > limit
            if has_more:
                primary = primary[:limit]

            type_id_pairs = [(r.type, r.id) for r in primary] if primary else []
            logger.debug(f"found primary type_id_pairs: {len(type_id_pairs)}")

            with logfire.span(
                "memory.build_context.find_related",
                domain="memory",
                action="build_context",
                phase="find_related",
            ):
                traversal = await self.find_related_and_pending(
                    type_id_pairs,
                    max_depth=depth,
                    since=since,
                    max_results=max_related,
                    relation_types=relation_types,
                )
            related = traversal.results
            logger.debug(f"Found {len(related)} related results")

            # Trigger: the edge target is still NULL because resolution has not run
            #   (#2206, seen through #500, #4255, #4398).
            # Why: traversal and pending are one statement; split in two, a
            #   resolution commit between them reads as a false complete.
            # Outcome: "still settling" comes from the snapshot that produced the rows.
            relations_pending = traversal.relations_pending if (memory_url and primary) else False

            entity_ids = []
            for result in primary:
                if result.type == SearchItemType.ENTITY.value:
                    entity_ids.append(result.id)

            for result in related:
                if result.type == SearchItemType.ENTITY.value:
                    entity_ids.append(result.id)

            observations_by_entity = {}
            if include_observations and entity_ids:
                with logfire.span(
                    "memory.build_context.load_observations",
                    domain="memory",
                    action="build_context",
                    phase="load_observations",
                    result_count=len(entity_ids),
                ):
                    async with db.scoped_session(self._require_session_maker()) as session:
                        observations_by_entity = await self.observation_repository.find_by_entities(
                            session, entity_ids
                        )
                logger.debug(f"Found observations for {len(observations_by_entity)} entities")

            metadata = ContextMetadata(
                uri=normalized_path if memory_url else None,
                types=types,
                depth=depth,
                timeframe=since.isoformat() if since else None,
                primary_count=len(primary),
                related_count=len(related),
                total_observations=sum(len(obs) for obs in observations_by_entity.values()),
                total_relations=sum(1 for r in related if r.type == SearchItemType.RELATION),
                has_more=has_more,
                cross_project=self.cross_project_traversal,
                relations_pending=relations_pending,
            )

            with logfire.span(
                "memory.build_context.shape_results",
                domain="memory",
                action="build_context",
                phase="shape_results",
                result_count=len(primary),
            ):
                context_results = []
                for primary_item in primary:
                    related_to_primary = [r for r in related if r.root_id == primary_item.id]

                    item_observations = []
                    if primary_item.type == SearchItemType.ENTITY.value and include_observations:
                        for obs in observations_by_entity.get(primary_item.id, []):
                            item_observations.append(
                                ContextResultRow(
                                    type="observation",
                                    id=obs.id,
                                    title=f"{obs.category}: {obs.content[:50]}...",
                                    # Observation.permalink is the single definition of the
                                    # synthetic permalink format (200-char truncation plus
                                    # content digest); rebuilding it inline diverged from the
                                    # search index for long observations (#929). The parent
                                    # entity is eager-loaded by ObservationRepository.
                                    permalink=obs.permalink,
                                    file_path=primary_item.file_path,
                                    content=obs.content,
                                    category=obs.category,
                                    entity_id=primary_item.id,
                                    depth=0,
                                    root_id=primary_item.id,
                                    created_at=primary_item.created_at,
                                )
                            )

                    context_results.append(
                        ContextResultItem(
                            primary_result=primary_item,
                            observations=item_observations,
                            related_results=related_to_primary,
                        )
                    )

            return ContextResult(results=context_results, metadata=metadata)

    async def find_related_and_pending(
        self,
        type_id_pairs: List[Tuple[str, int]],
        max_depth: int = 1,
        since: Optional[datetime] = None,
        max_results: int = 10,
        relation_types: Optional[List[str]] = None,
    ) -> RelatedTraversal:
        """Find items connected through relations, and whether an incoming link is unwired.

        Uses recursive CTE to find:
        - Connected entities
        - Relations that connect them

        Note on depth:
        Each traversal step requires two depth levels - one to find the relation,
        and another to follow that relation to an entity. So a max_depth of 4 allows
        traversal through two entities (relation->entity->relation->entity), while reaching
        an entity three steps away requires max_depth=6 (relation->entity->relation->entity->relation->entity).
        """
        max_depth = max_depth * 2

        if not type_id_pairs:
            return RelatedTraversal(results=[], relations_pending=False)

        # Extract entity IDs from type_id_pairs for the optimized query
        entity_ids = [i for t, i in type_id_pairs if t == "entity"]

        if not entity_ids:
            logger.debug("No entity IDs found in type_id_pairs")
            return RelatedTraversal(results=[], relations_pending=False)

        logger.debug(
            f"Finding connected items for {len(entity_ids)} entities with depth {max_depth}"
        )

        # Build the VALUES clause for entity IDs
        entity_id_values = ", ".join([str(i) for i in entity_ids])

        # Parameters for bindings - include project_id for security filtering
        params: dict[str, Any] = {
            "max_depth": max_depth,
            "max_results": max_results,
            "project_id": self.search_repository.project_id,
        }

        # Build date and timeframe filters conditionally based on since parameter
        if since:
            # SQLite accepts ISO strings, but Postgres/asyncpg requires datetime objects
            if isinstance(self.search_repository, PostgresSearchRepository):  # pragma: no cover
                # asyncpg expects timezone-NAIVE datetime in UTC for DateTime(timezone=True) columns
                # even though the column stores timezone-aware values
                since_utc = (
                    since.astimezone(timezone.utc) if since.tzinfo else since
                )  # pragma: no cover
                params["since_date"] = since_utc.replace(tzinfo=None)  # pragma: no cover
            else:
                params["since_date"] = since.isoformat()
            date_filter = "AND e.created_at >= :since_date"
            relation_date_filter = "AND e_from.created_at >= :since_date"
            timeframe_condition = "AND eg.relation_date >= :since_date"
        else:
            date_filter = ""
            relation_date_filter = ""
            timeframe_condition = ""

        # Trigger: caller supplied a relation_types allowlist.
        # Why: returning all edge types when only one is needed inflates the response
        #   and forces client-side filtering, increasing token usage for LLM callers.
        # Outcome: the SQL JOIN on the relation table gains a WHERE IN clause so only
        #   matching edges (and the entities they reach) are traversed.
        if relation_types:
            # Bind each type as a named parameter to avoid SQL injection.
            type_placeholders = ", ".join(f":rt_{i}" for i in range(len(relation_types)))
            for i, rt in enumerate(relation_types):
                params[f"rt_{i}"] = rt
            relation_type_filter = f"AND r.relation_type IN ({type_placeholders})"
        else:
            relation_type_filter = ""

        # Trigger: build_context starts from a project-scoped search result.
        # Why: the seed entity must belong to the requested project, but an
        # explicit relation edge may point at another project.
        # Outcome: traversal follows only project-owned edges from reached
        # entities, instead of forcing every reached entity into the seed project.
        # A host that authorizes each project separately disables cross-project
        # traversal, so every reached entity stays in the seed project.
        seed_project_filter = "AND e.project_id = :project_id"
        connected_entity_project_filter = (
            "" if self.cross_project_traversal else "AND e.project_id = :project_id"
        )
        relation_project_filter = "AND e_from.project_id = r.project_id"

        # Use a CTE that operates directly on entity and relation tables
        # This avoids the overhead of the search_index virtual table
        # Note: Postgres and SQLite have different CTE limitations:
        # - Postgres: doesn't allow multiple UNION ALL branches referencing the CTE
        # - SQLite: doesn't support LATERAL joins
        # So we need different queries for each database backend

        # Detect database backend
        is_postgres = isinstance(self.search_repository, PostgresSearchRepository)

        if is_postgres:  # pragma: no cover
            query = self._build_postgres_query(
                entity_id_values,
                date_filter,
                seed_project_filter,
                connected_entity_project_filter,
                relation_date_filter,
                relation_project_filter,
                timeframe_condition,
                relation_type_filter,
            )
        else:
            # SQLite needs VALUES clause for exclusion (not needed for Postgres)
            values = ", ".join([f"('{t}', {i})" for t, i in type_id_pairs])
            query = self._build_sqlite_query(
                entity_id_values,
                date_filter,
                seed_project_filter,
                connected_entity_project_filter,
                relation_date_filter,
                relation_project_filter,
                timeframe_condition,
                values,
                relation_type_filter,
            )

        result = await self.search_repository.execute_query(query, params=params)
        rows = result.all()

        context_rows = [
            ContextResultRow(
                type=row.type,
                id=row.id,
                title=row.title,
                permalink=row.permalink,
                file_path=row.file_path,
                from_id=row.from_id,
                to_id=row.to_id,
                relation_type=row.relation_type,
                to_name=row.to_name,
                content=row.content,
                category=row.category,
                entity_id=row.entity_id,
                depth=row.depth,
                root_id=row.root_id,
                created_at=row.created_at,
            )
            # A seed with no related rows still carries the flag, but its left-joined
            # columns are NULL and it is not a result.
            for row in rows
            if row.type is not None
        ]
        return RelatedTraversal(
            results=context_rows,
            relations_pending=any(bool(row.relations_pending) for row in rows),
        )

    async def find_related(
        self,
        type_id_pairs: List[Tuple[str, int]],
        max_depth: int = 1,
        since: Optional[datetime] = None,
        max_results: int = 10,
        relation_types: list[str] | None = None,
    ) -> List[ContextResultRow]:
        """Find items connected through relations."""
        traversal = await self.find_related_and_pending(
            type_id_pairs,
            max_depth=max_depth,
            since=since,
            max_results=max_results,
            relation_types=relation_types,
        )
        return traversal.results

    def _build_postgres_query(  # pragma: no cover
        self,
        entity_id_values: str,
        date_filter: str,
        seed_project_filter: str,
        connected_entity_project_filter: str,
        relation_date_filter: str,
        relation_project_filter: str,
        timeframe_condition: str,
        relation_type_filter: str = "",
    ):
        """Build Postgres-specific CTE query using LATERAL joins."""
        return text(f"""
        WITH RECURSIVE entity_graph AS (
            -- Base case: seed entities
            SELECT
                e.id,
                'entity' as type,
                e.title,
                e.permalink,
                e.file_path,
                CAST(NULL AS INTEGER) as from_id,
                CAST(NULL AS INTEGER) as to_id,
                CAST(NULL AS TEXT) as relation_type,
                CAST(NULL AS TEXT) as to_name,
                CAST(NULL AS TEXT) as content,
                CAST(NULL AS TEXT) as category,
                CAST(NULL AS INTEGER) as entity_id,
                0 as depth,
                e.id as root_id,
                e.created_at,
                e.created_at as relation_date,
                e.project_id as project_id,
                ',' || e.id::text || ',' as entity_path
            FROM entity e
            WHERE e.id IN ({entity_id_values})
            {date_filter}
            {seed_project_filter}

            UNION ALL

            -- Fetch BOTH relations AND connected entities in a single recursive step
            -- Postgres only allows ONE reference to the recursive CTE in the recursive term
            -- We use CROSS JOIN LATERAL to generate two rows (relation + entity) from each traversal
            SELECT
                CASE
                    WHEN step_type = 1 THEN r.id
                    ELSE e.id
                END as id,
                CASE
                    WHEN step_type = 1 THEN 'relation'
                    ELSE 'entity'
                END as type,
                CASE
                    WHEN step_type = 1 THEN r.relation_type || ': ' || r.to_name
                    ELSE e.title
                END as title,
                CASE
                    WHEN step_type = 1 THEN ''
                    ELSE COALESCE(e.permalink, '')
                END as permalink,
                CASE
                    WHEN step_type = 1 THEN e_from.file_path
                    ELSE e.file_path
                END as file_path,
                CASE
                    WHEN step_type = 1 THEN r.from_id
                    ELSE NULL
                END as from_id,
                CASE
                    WHEN step_type = 1 THEN r.to_id
                    ELSE NULL
                END as to_id,
                CASE
                    WHEN step_type = 1 THEN r.relation_type
                    ELSE NULL
                END as relation_type,
                CASE
                    WHEN step_type = 1 THEN r.to_name
                    ELSE NULL
                END as to_name,
                CAST(NULL AS TEXT) as content,
                CAST(NULL AS TEXT) as category,
                CAST(NULL AS INTEGER) as entity_id,
                eg.depth + step_type as depth,
                eg.root_id,
                CASE
                    WHEN step_type = 1 THEN e_from.created_at
                    ELSE e.created_at
                END as created_at,
                CASE
                    WHEN step_type = 1 THEN e_from.created_at
                    ELSE eg.relation_date
                END as relation_date,
                CASE
                    WHEN step_type = 1 THEN eg.project_id
                    ELSE e.project_id
                END as project_id,
                CASE
                    WHEN step_type = 1 THEN eg.entity_path
                    ELSE eg.entity_path || e.id::text || ','
                END as entity_path
            FROM entity_graph eg
            CROSS JOIN LATERAL (VALUES (1), (2)) AS steps(step_type)
            JOIN relation r ON (
                eg.type = 'entity' AND
                (r.from_id = eg.id OR r.to_id = eg.id) AND
                r.project_id = eg.project_id
                {relation_type_filter}
            )
            JOIN entity e_from ON (
                r.from_id = e_from.id
                {relation_date_filter}
                {relation_project_filter}
            )
            LEFT JOIN entity e ON (
                step_type = 2 AND
                e.id = CASE
                    WHEN r.from_id = eg.id THEN r.to_id
                    ELSE r.from_id
                END
                {date_filter}
                {connected_entity_project_filter}
            )
            WHERE eg.depth < :max_depth
            AND (
                step_type = 1 OR (
                    step_type = 2
                    AND e.id IS NOT NULL
                    AND e.id != eg.id
                    AND position(',' || e.id::text || ',' in eg.entity_path) = 0
                )
            )
            {timeframe_condition}
        ),
        limited AS (
            -- Materialize and filter
            SELECT DISTINCT
                type,
                id,
                title,
                permalink,
                file_path,
                from_id,
                to_id,
                relation_type,
                to_name,
                content,
                category,
                entity_id,
                MIN(depth) as depth,
                root_id,
                created_at
            FROM entity_graph
            WHERE depth > 0
            GROUP BY type, id, title, permalink, file_path, from_id, to_id,
                     relation_type, to_name, content, category, entity_id, root_id, created_at
            ORDER BY depth, type, id
            LIMIT :max_results
        ),
        -- Trigger: the read must say "still settling" even when the seed has no
        --   visible related rows.
        -- Why: an inner join to limited drops that seed, losing the pending signal
        --   exactly when it matters (#4614).
        -- Outcome: seeds anchor the result, limited and pending left-join onto it.
        seeds AS (
            SELECT e.id AS root_id, e.permalink, e.file_path, e.title
            FROM entity e
            WHERE e.id IN ({entity_id_values})
            {seed_project_filter}
        ),
        unresolved AS (
            -- Trigger: only an unwired row can be pending.
            -- Why: probing by project alone walks every relation in the project on
            --   every context read (#4614); the target index is the narrow set.
            -- Outcome: the probe visits unresolved rows, not the project's graph.
            -- `[[target|text]]` is stored whole; as in normalize_link_text, only the
            -- part before the first bar names a note.
            SELECT TRIM(SPLIT_PART(r.to_name, '|', 1)) AS to_name, r.from_id, r.generation
            FROM relation r
            WHERE r.project_id = :project_id AND r.to_id IS NULL
            {relation_type_filter}
        ),
        pending AS (
            SELECT DISTINCT s.root_id
            FROM seeds s
            JOIN unresolved r ON {PENDING_INCOMING_LINK_PREDICATE}
        )
        SELECT
            l.type,
            l.id,
            l.title,
            l.permalink,
            l.file_path,
            l.from_id,
            l.to_id,
            l.relation_type,
            l.to_name,
            l.content,
            l.category,
            l.entity_id,
            l.depth,
            l.root_id,
            l.created_at,
            CASE WHEN p.root_id IS NULL THEN FALSE ELSE TRUE END AS relations_pending
        FROM seeds s
        LEFT JOIN limited l ON l.root_id = s.root_id
        LEFT JOIN pending p ON p.root_id = s.root_id
        ORDER BY l.depth, l.type, l.id
       """)

    def _build_sqlite_query(
        self,
        entity_id_values: str,
        date_filter: str,
        seed_project_filter: str,
        connected_entity_project_filter: str,
        relation_date_filter: str,
        relation_project_filter: str,
        timeframe_condition: str,
        values: str,
        relation_type_filter: str = "",
    ):
        """Build SQLite-specific CTE query using multiple UNION ALL branches."""
        return text(f"""
        WITH RECURSIVE entity_graph AS (
            -- Base case: seed entities
            SELECT
                e.id,
                'entity' as type,
                e.title,
                e.permalink,
                e.file_path,
                NULL as from_id,
                NULL as to_id,
                NULL as relation_type,
                NULL as to_name,
                NULL as content,
                NULL as category,
                NULL as entity_id,
                0 as depth,
                e.id as root_id,
                e.created_at,
                e.created_at as relation_date,
                0 as is_incoming,
                e.project_id as project_id,
                ',' || e.id || ',' as entity_path
            FROM entity e
            WHERE e.id IN ({entity_id_values})
            {date_filter}
            {seed_project_filter}

            UNION ALL

            -- Get relations from current entities
            SELECT
                r.id,
                'relation' as type,
                r.relation_type || ': ' || r.to_name as title,
                '' as permalink,
                e_from.file_path,
                r.from_id,
                r.to_id,
                r.relation_type,
                r.to_name,
                NULL as content,
                NULL as category,
                NULL as entity_id,
                eg.depth + 1,
                eg.root_id,
                e_from.created_at,
                e_from.created_at as relation_date,
                CASE WHEN r.from_id = eg.id THEN 0 ELSE 1 END as is_incoming,
                eg.project_id as project_id,
                eg.entity_path as entity_path
            FROM entity_graph eg
            JOIN relation r ON (
                eg.type = 'entity' AND
                (r.from_id = eg.id OR r.to_id = eg.id) AND
                r.project_id = eg.project_id
                {relation_type_filter}
            )
            JOIN entity e_from ON (
                r.from_id = e_from.id
                {relation_date_filter}
                {relation_project_filter}
            )
            WHERE eg.depth < :max_depth

            UNION ALL

            -- Get entities connected by relations
            SELECT
                e.id,
                'entity' as type,
                e.title,
                CASE
                    WHEN e.permalink IS NULL THEN ''
                    ELSE e.permalink
                END as permalink,
                e.file_path,
                NULL as from_id,
                NULL as to_id,
                NULL as relation_type,
                NULL as to_name,
                NULL as content,
                NULL as category,
                NULL as entity_id,
                eg.depth + 1,
                eg.root_id,
                e.created_at,
                eg.relation_date,
                eg.is_incoming,
                e.project_id as project_id,
                eg.entity_path || e.id || ',' as entity_path
            FROM entity_graph eg
            JOIN entity e ON (
                eg.type = 'relation' AND
                e.id = CASE
                    WHEN eg.is_incoming = 0 THEN eg.to_id
                    ELSE eg.from_id
                END
                {date_filter}
                {connected_entity_project_filter}
            )
            WHERE eg.depth < :max_depth
            AND instr(eg.entity_path, ',' || e.id || ',') = 0
            {timeframe_condition}
        ),
        limited AS (
            SELECT DISTINCT
                type,
                id,
                title,
                permalink,
                file_path,
                from_id,
                to_id,
                relation_type,
                to_name,
                content,
                category,
                entity_id,
                MIN(depth) as depth,
                root_id,
                created_at
            FROM entity_graph
            WHERE depth > 0
            GROUP BY type, id, title, permalink, file_path, from_id, to_id,
                     relation_type, to_name, content, category, entity_id, root_id, created_at
            ORDER BY depth, type, id
            LIMIT :max_results
        ),
        -- Trigger: the read must say "still settling" even when the seed has no
        --   visible related rows.
        -- Why: an inner join to limited drops that seed, losing the pending signal
        --   exactly when it matters (#4614).
        -- Outcome: seeds anchor the result, limited and pending left-join onto it.
        seeds AS (
            SELECT e.id AS root_id, e.permalink, e.file_path, e.title
            FROM entity e
            WHERE e.id IN ({entity_id_values})
            {seed_project_filter}
        ),
        unresolved AS (
            -- Trigger: only an unwired row can be pending.
            -- Why: probing by project alone walks every relation in the project on
            --   every context read (#4614); ix_relation_to_id is the narrow set.
            -- Outcome: the probe visits unresolved rows, not the project's graph.
            -- `[[target|text]]` is stored whole; as in normalize_link_text, only the
            -- part before the first bar names a note. The appended bar covers links
            -- without display text.
            SELECT
                TRIM(SUBSTR(r.to_name, 1, INSTR(r.to_name || '|', '|') - 1)) AS to_name,
                r.from_id,
                r.generation
            FROM relation r INDEXED BY ix_relation_to_id
            WHERE r.project_id = :project_id AND r.to_id IS NULL
            {relation_type_filter}
        ),
        pending AS (
            SELECT DISTINCT s.root_id
            FROM seeds s
            JOIN unresolved r ON {PENDING_INCOMING_LINK_PREDICATE}
        )
        SELECT
            l.type,
            l.id,
            l.title,
            l.permalink,
            l.file_path,
            l.from_id,
            l.to_id,
            l.relation_type,
            l.to_name,
            l.content,
            l.category,
            l.entity_id,
            l.depth,
            l.root_id,
            l.created_at,
            CASE WHEN p.root_id IS NULL THEN 0 ELSE 1 END AS relations_pending
        FROM seeds s
        LEFT JOIN limited l ON l.root_id = s.root_id
        LEFT JOIN pending p ON p.root_id = s.root_id
        ORDER BY l.depth, l.type, l.id
       """)
