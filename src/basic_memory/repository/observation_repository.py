"""Repository for managing Observation objects."""

import hashlib
import json
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from datetime import datetime
from itertools import batched
from typing import override, Dict, List, Sequence

from sqlalchemy import select, func, text, tuple_, cast
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import contains_eager
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.interfaces import LoaderOption

from basic_memory import db
from basic_memory.models import Observation, Entity
from basic_memory.schemas.observations import ObservationQuery
from basic_memory.repository.search_scope import ProjectScope
from basic_memory.repository.temporal_filters import build_temporal_predicate
from basic_memory.models.knowledge import OBSERVATION_DEFAULT_CATEGORY, observation_permalink_tail
from basic_memory.repository.relation_repository import current_relation_generation_statement
from basic_memory.repository.repository import Repository
from basic_memory.temporal import TemporalAssertion
from basic_memory.utils import strip_nul_bytes


@dataclass(frozen=True, slots=True)
class AcceptedObservationWrite:
    """One observation parsed from accepted markdown, ready to persist.

    Mirrors the markdown ``Observation`` fields so the accepted-write path can
    persist the graph without constructing ORM rows in the storage-neutral
    runner (issue #1076).

    ``temporal`` rides along rather than becoming observation columns: authored
    valid time is its own projection keyed on the row this write mints, and an
    observation may carry several assertions (SPEC-82).
    """

    content: str
    category: str | None
    context: str | None
    tags: list[str] | None
    temporal: tuple[TemporalAssertion, ...] = ()

    @property
    def stored_category(self) -> str:
        return self.category if self.category is not None else OBSERVATION_DEFAULT_CATEGORY

    def source_hash(self) -> str:
        """Hash the persisted fact. Its position and valid time are published separately."""
        # Legacy rows can store empty metadata where the Markdown parser returns None.
        fields = (self.stored_category, self.content, self.context or None, self.tags or None)
        return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class ObservationGenerationWriteResult:
    """Whether a guarded observation replacement still owned its source generation.

    ``observation_ids`` pairs retained and new rows with temporal assertions in
    document order, independent of database insertion order.
    """

    generation_is_current: bool
    observation_ids: tuple[int, ...] = ()


class ObservationRepository(Repository[Observation]):
    """Repository for Observation model with memory-specific operations."""

    project_id: int

    def __init__(self, project_id: int):
        """Initialize with project_id filter.

        Args:
            project_id: Project ID to filter all operations by
        """
        super().__init__(Observation, project_id=project_id)

    @override
    def get_load_options(self) -> List[LoaderOption]:
        """Eager-load parent entity to prevent N+1 if obs.entity is accessed."""
        return [selectinload(Observation.entity)]

    async def find_by_entity(self, session: AsyncSession, entity_id: int) -> Sequence[Observation]:
        """Find all observations for a specific entity."""
        query = self.select().filter(Observation.entity_id == entity_id)
        result = await self.execute_query(session, query)
        return result.scalars().all()

    async def insert_deferred_observations(
        self,
        session: AsyncSession,
        entity_id: int,
        observations: Sequence[AcceptedObservationWrite],
    ) -> None:
        """Seed observations for a note whose generation publication did not run.

        Mirrors the rows ``create_entity_from_markdown`` used to insert before
        publication: no source hash, no temporal projection yet.
        """
        if not observations:
            return
        session.add_all(
            [
                Observation(
                    project_id=self.project_id,
                    entity_id=entity_id,
                    content=strip_nul_bytes(observation.content),
                    category=observation.stored_category,
                    context=observation.context,
                    tags=observation.tags,
                )
                for observation in observations
            ]
        )
        await session.flush()

    async def find_by_context(self, session: AsyncSession, context: str) -> Sequence[Observation]:
        """Find observations with a specific context."""
        query = self.select().filter(Observation.context == context)
        result = await self.execute_query(session, query)
        return result.scalars().all()

    async def find_by_category(self, session: AsyncSession, category: str) -> Sequence[Observation]:
        """Find observations with a specific category."""
        query = self.select().filter(Observation.category == category)
        result = await self.execute_query(session, query)
        return result.scalars().all()

    async def observation_categories(self, session: AsyncSession) -> Sequence[str]:
        """Return a list of all observation categories."""
        query = select(Observation.category).distinct()
        query = self._add_project_filter(query)
        result = await self.execute_query(session, query, use_query_options=False)
        return result.scalars().all()

    async def find_by_entities(
        self, session: AsyncSession, entity_ids: List[int]
    ) -> Dict[int, List[Observation]]:
        """Find all observations for multiple entities in a single query.

        Args:
            entity_ids: List of entity IDs to fetch observations for

        Returns:
            Dictionary mapping entity_id to list of observations
        """
        if not entity_ids:  # pragma: no cover
            return {}

        # Query observations for all entities in the list
        query = self.select().filter(Observation.entity_id.in_(entity_ids))
        result = await self.execute_query(session, query)
        observations = result.scalars().all()

        # Group observations by entity_id
        observations_by_entity = {}
        for obs in observations:
            if obs.entity_id not in observations_by_entity:
                observations_by_entity[obs.entity_id] = []
            observations_by_entity[obs.entity_id].append(obs)

        return observations_by_entity

    async def replace_observations_for_generation(
        self,
        session: AsyncSession,
        *,
        entity_id: int,
        generation: int,
        observations: Sequence[AcceptedObservationWrite],
    ) -> ObservationGenerationWriteResult:
        """Replace observations only while the accepted content generation is current."""
        await db.begin_sqlite_projection_write(session)
        # This helper is a shared note_content fence despite its historical relation name.
        current_generation = await session.scalar(
            current_relation_generation_statement(
                project_id=self.project_id,
                entity_id=entity_id,
                generation=generation,
            )
        )
        # Trigger: a newer accepted note generation won before this transaction acquired the row.
        # Why: replacing here would publish stale observations over the newer Markdown projection.
        # Outcome: leave every existing observation untouched and let the current writer publish.
        if current_generation is None:
            return ObservationGenerationWriteResult(generation_is_current=False)

        # The hash finds candidates. A repair must still restore damaged fields
        # even if their cached hash survived. Recover legacy identities without redating them.
        query = (
            self.select()
            .where(Observation.entity_id == entity_id)
            .execution_options(populate_existing=True)
            .order_by(Observation.duplicate_index, Observation.id)
        )
        existing: dict[str, deque[Observation]] = defaultdict(deque)
        stored = (await session.scalars(query)).all()
        # Snapshot inferred dates once. A later correction to the note's creation
        # date should not move already published observations on the timeline.
        initial = generation == 1
        seed = None
        if (initial and observations) or any(row.created_at is None for row in stored):
            seed = await session.scalar(
                select(Entity.created_at).where(
                    Entity.project_id == self.project_id, Entity.id == entity_id
                )
            )
        for row in stored:
            if row.created_at is None:
                row.created_at = seed
                row.created_at_inferred = True
            if row.source_hash is None:
                row.source_hash = AcceptedObservationWrite(
                    row.content, row.category, row.context, row.tags
                ).source_hash()
            existing[row.source_hash].append(row)
        recorded_at = seed if initial else datetime.now().astimezone()

        # Two facts can share a permalink tail but differ in context or tags.
        # Match by the full fact, then assign its address in the new document.
        duplicates_seen: Counter[str] = Counter()
        rows: list[Observation] = []
        for obs in observations:
            identity = observation_permalink_tail(obs.category, obs.content)
            duplicate_index = duplicates_seen[identity]
            duplicates_seen[identity] += 1
            source_hash = obs.source_hash()
            if matches := existing.get(source_hash):
                row = matches.popleft()
            else:
                row = Observation(
                    project_id=self.project_id,
                    entity_id=entity_id,
                    source_hash=source_hash,
                    created_at=recorded_at,
                    created_at_inferred=initial,
                )
                session.add(row)
            # SQLAlchemy flushes only the fields that differ from the loaded values.
            # The NUL strip is insurance for writers other than the parser, which
            # already strips: Postgres text cannot store U+0000 (#2289).
            row.content = strip_nul_bytes(obs.content)
            row.category = obs.stored_category
            row.context = strip_nul_bytes(obs.context) if obs.context is not None else None
            row.tags = obs.tags
            row.duplicate_index = duplicate_index
            rows.append(row)

        removed = (row.id for group in existing.values() for row in group)
        for ids in batched(removed, 500):
            await self.delete_by_ids(session, list(ids))
        await session.flush()
        return ObservationGenerationWriteResult(
            generation_is_current=True,
            observation_ids=tuple(row.id for row in rows),
        )

    async def by_rank(self, session: AsyncSession, ids: Sequence[int]) -> list[Observation]:
        """Hydrate one ranked page, skipping facts removed since retrieval."""
        if not ids:
            return []
        stmt = (
            select(Observation)
            .join(Observation.entity)
            .options(contains_eager(Observation.entity))
            .where(Observation.project_id == self.project_id, Observation.id.in_(ids))
        )
        by_id = {row.id: row for row in await session.scalars(stmt)}
        return [by_id[key] for key in ids if key in by_id]

    async def timeline(
        self, session: AsyncSession, query: ObservationQuery
    ) -> Sequence[Observation]:
        """Page by fact time, with one stable tie breaker for a batch of facts."""
        recorded = func.coalesce(Observation.created_at, Entity.created_at)
        stmt = (
            select(Observation)
            .join(Observation.entity)
            .options(contains_eager(Observation.entity))
            .where(Observation.project_id == self.project_id, Entity.project_id == self.project_id)
        )
        if query.identifier is not None:
            stmt = stmt.where(Entity.external_id == query.identifier)
        if query.path and query.path.strip("/"):
            stmt = stmt.where(
                Entity.file_path.startswith(query.path.strip("/") + "/", autoescape=True)
            )
        if query.categories:
            stmt = stmt.where(Observation.category.in_(query.categories))
        if query.query:
            stmt = stmt.where(Observation.content.icontains(query.query, autoescape=True))
        if query.tags:
            # Tags are stored as JSON on both backends. Each requested tag must match.
            if session.get_bind().dialect.name == "postgresql":
                # JSON null is valid for an untagged observation.
                stmt = stmt.where(cast(Observation.tags, JSONB).contains(query.tags))
            else:
                values = func.json_each(Observation.tags).table_valued("value")
                for tag in query.tags:
                    stmt = stmt.where(
                        select(1).select_from(values).where(values.c.value == tag).exists()
                    )
        # SQLite stores local wall times. PostgreSQL compares aware instants.
        if query.since:
            stmt = stmt.where(recorded >= query.since.astimezone())
        if query.until:
            stmt = stmt.where(recorded < query.until.astimezone())
        if boundary := query.boundary:
            stmt = stmt.where(
                tuple_(recorded, Observation.id) < (boundary[0].astimezone(), boundary[1])
            )
        if temporal := query.temporal:
            params = {}
            predicate = build_temporal_predicate(
                temporal, params, scope=ProjectScope.single(self.project_id), observations=True
            )
            stmt = stmt.where(text(predicate).bindparams(**params))
        return (
            await session.scalars(
                stmt.order_by(recorded.desc(), Observation.id.desc()).limit(query.limit + 1)
            )
        ).all()
