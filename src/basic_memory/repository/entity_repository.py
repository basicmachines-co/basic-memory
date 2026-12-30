"""Repository for managing entities in the knowledge graph."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from itertools import batched, zip_longest
from pathlib import Path
from typing import override, List, Optional, Sequence, Union, Any

from loguru import logger
from sqlalchemy import Select, case, exists, func, or_, select, union, union_all
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, selectinload
from sqlalchemy.orm.interfaces import LoaderOption
from sqlalchemy.engine import Row

from basic_memory.models.knowledge import (
    Entity,
    NoteContent,
    Observation,
    Relation,
    file_path_conflict_columns,
)
from basic_memory.models.relation_search_refresh import RelationSearchRefresh
from basic_memory.repository.repository import Repository
from basic_memory.runtime.storage import (
    RUNTIME_MARKDOWN_CONTENT_TYPE,
    runtime_file_path_is_markdown_note,
)
from basic_memory.utils import (
    directories_from_file_paths,
    ensure_timezone_aware,
    file_path_alias,
    file_path_conflict_keys,
    strip_nul_bytes,
)

type EntityMetadata = dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class AcceptedPendingEntityWrite:
    """Entity fields accepted by the database before the source file is materialized."""

    title: str
    note_type: str
    entity_metadata: EntityMetadata
    content_type: str
    permalink: str | None
    file_path: str
    created_at: datetime
    updated_at: datetime
    created_by: str | None
    last_updated_by: str | None
    external_id: str | None = None


@dataclass(frozen=True, slots=True)
class NoteVersion:
    """One note as of one write: the same id with a newer ``updated_at`` is a new version."""

    entity_id: int
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class EntityLinkIdentity:
    """The columns a link can name a note by, without the rest of the entity row."""

    id: int
    external_id: str
    title: str
    permalink: str | None
    file_path: str


@dataclass(frozen=True, slots=True)
class LinkIdentityKeys:
    """The values that can name a note, one set per indexed entity column.

    Exact file paths need no set of their own: equal paths have equal aliases.
    """

    external_ids: set[str] = field(default_factory=set)
    permalinks: set[str] = field(default_factory=set)
    titles: set[str] = field(default_factory=set)
    file_path_aliases: set[str] = field(default_factory=set)


# Keys per column in one statement. Large, so a pass over thousands of links stays a few
# round trips; four columns at this size still fit the bound parameter limits of SQLite
# (32,766) and asyncpg (32,767).
LINK_IDENTITY_KEYS_PER_STATEMENT = 5_000


class EntityRepository(Repository[Entity]):
    """Repository for Entity model.

    Note: All file paths are stored as strings in the database. Convert Path objects
    to strings before passing to repository methods.
    """

    def __init__(self, project_id: int):
        """Initialize with project_id filter.

        Args:
            project_id: Project ID to filter all operations by
        """
        super().__init__(Entity, project_id=project_id)

    async def create_pending_accepted_entity(
        self,
        session: AsyncSession,
        write: AcceptedPendingEntityWrite,
    ) -> Entity:
        """Insert a DB-accepted entity whose source file has not been written yet."""
        if self.project_id is None:  # pragma: no cover
            raise RuntimeError("EntityRepository requires project_id to create pending entity")

        entity = Entity(
            title=write.title,
            note_type=write.note_type,
            entity_metadata=write.entity_metadata,
            content_type=write.content_type,
            project_id=self.project_id,
            permalink=write.permalink,
            file_path=Path(write.file_path).as_posix(),
            checksum=None,
            created_at=write.created_at,
            updated_at=write.updated_at,
            created_by=write.created_by,
            last_updated_by=write.last_updated_by,
        )
        if write.external_id is not None:
            entity.external_id = write.external_id

        session.add(entity)
        await session.flush()
        return entity

    async def get_by_id(
        self,
        session: AsyncSession,
        entity_id: int,
        *,
        load_relations: bool = True,
        lock_for_update: bool = False,
    ) -> Optional[Entity]:
        """Get entity by numeric ID.

        Args:
            entity_id: Numeric entity ID
            load_relations: Eager load observations and relations
            lock_for_update: Lock the entity row for the current transaction

        Returns:
            Entity if found, None otherwise
        """
        query = self.select().where(Entity.id == entity_id)
        return await self._find_one_by_query(
            session,
            query,
            load_relations=load_relations,
            lock_for_update=lock_for_update,
        )

    async def _find_one_by_query(
        self,
        session: AsyncSession,
        query,
        *,
        load_relations: bool,
        lock_for_update: bool = False,
    ) -> Optional[Entity]:
        """Return one entity row with optional eager loading and row locking."""
        if lock_for_update:
            query = query.with_for_update()

        if load_relations:
            return await self.find_one(session, query)

        result = await self.execute_query(session, query, use_query_options=False)
        return result.scalars().one_or_none()

    async def get_by_external_id(
        self, session: AsyncSession, external_id: str, *, load_relations: bool = True
    ) -> Optional[Entity]:
        """Get entity by external UUID.

        Args:
            external_id: External UUID identifier

        Returns:
            Entity if found, None otherwise
        """
        query = self.select().where(Entity.external_id == external_id)
        return await self._find_one_by_query(session, query, load_relations=load_relations)

    async def get_by_permalink(
        self, session: AsyncSession, permalink: str, *, load_relations: bool = True
    ) -> Optional[Entity]:
        """Get entity by permalink.

        Args:
            permalink: Unique identifier for the entity
        """
        query = self.select().where(Entity.permalink == permalink)
        return await self._find_one_by_query(session, query, load_relations=load_relations)

    async def get_by_title(
        self, session: AsyncSession, title: str, *, load_relations: bool = True
    ) -> Sequence[Entity]:
        """Get entities by title, ordered by shortest path first.

        When multiple entities share the same title (in different folders),
        returns them ordered by file_path length then alphabetically.
        This provides "shortest path" resolution for duplicate titles.

        Args:
            title: Title of the entity to find
        """
        query = (
            self.select()
            .where(Entity.title == title)
            .order_by(func.length(Entity.file_path), Entity.file_path)
        )
        result = await self.execute_query(session, query, use_query_options=load_relations)
        return list(result.scalars().all())

    async def get_by_file_path(
        self,
        session: AsyncSession,
        file_path: Union[Path, str],
        *,
        load_relations: bool = True,
        lock_for_update: bool = False,
    ) -> Optional[Entity]:
        """Get entity by file_path.

        Args:
            file_path: Path to the entity file (will be converted to string internally)
            load_relations: Eager load observations and relations
            lock_for_update: Lock the entity row for the current transaction
        """
        query = self.select().where(Entity.file_path == Path(file_path).as_posix())
        return await self._find_one_by_query(
            session,
            query,
            load_relations=load_relations,
            lock_for_update=lock_for_update,
        )

    async def get_unique_by_file_path_alias(
        self,
        session: AsyncSession,
        file_path: Union[Path, str],
        *,
        load_relations: bool = True,
    ) -> Optional[Entity]:
        """Resolve one case-insensitive underscore/hyphen file-path alias.

        Exact paths remain the canonical identity and are queried separately by callers. This
        fallback only returns an entity when the forgiving alias is unique within the project;
        colliding files such as ``alpha-note.md`` and ``alpha_note.md`` remain unresolved.
        """
        # The alias is computed in Python and stored per row, because SQLite's lower() only
        # folds ASCII while Postgres follows its collation. Matching the stored column is one
        # indexed lookup; comparing in SQL or scanning every path per miss was not (#2256).
        target_alias = file_path_alias(file_path)

        # Trigger: a row with an empty stored alias.
        # Why: migration 0047 adds the column with DEFAULT '' while hosted app servers keep
        # writing, so a row inserted by code that predates the column keeps '' until that
        # note is next written. Matching only the stored alias would silently skip it.
        # Outcome: those rows (normally none) are read through the same index and their
        # alias is computed from file_path here.
        query = self.select(Entity.id, Entity.file_path, Entity.file_path_alias).where(
            Entity.file_path_alias.in_((target_alias, ""))
        )
        result = await self.execute_query(session, query, use_query_options=False)
        matching_ids = [
            entity_id
            for entity_id, entity_file_path, stored_alias in result.all()
            if (stored_alias or file_path_alias(entity_file_path)) == target_alias
        ]
        # Only an alias that identifies exactly one file resolves.
        if len(matching_ids) != 1:
            return None
        return await self.get_by_id(
            session,
            matching_ids[0],
            load_relations=load_relations,
        )

    # -------------------------------------------------------------------------
    # Lightweight methods for permalink resolution (no eager loading)
    # -------------------------------------------------------------------------

    async def find_link_identities(
        self, session: AsyncSession, keys: LinkIdentityKeys
    ) -> list[EntityLinkIdentity]:
        """Return the link identity of every note that one of ``keys`` names.

        Each column has its own index, so the cost follows the number of links being
        resolved. Reading every note instead made one small file cost the whole project.
        """
        # Rows written before the alias column existed can still hold ''. They are read
        # with every alias lookup, as in `get_unique_by_file_path_alias`; the caller
        # derives their alias from file_path.
        aliases = keys.file_path_aliases | {""} if keys.file_path_aliases else set()
        columns = (
            (Entity.external_id, keys.external_ids),
            (Entity.permalink, keys.permalinks),
            (Entity.title, keys.titles),
            (Entity.file_path_alias, aliases),
        )
        lookups = [
            [
                self.select(
                    Entity.id,
                    Entity.external_id,
                    Entity.title,
                    Entity.permalink,
                    Entity.file_path,
                ).where(column.in_(chunk))
                for chunk in batched(sorted(values), LINK_IDENTITY_KEYS_PER_STATEMENT)
            ]
            for column, values in columns
        ]

        identities: dict[int, EntityLinkIdentity] = {}
        for statement in zip_longest(*lookups):
            # UNION, not OR: each half stays a direct lookup on its own index.
            query = union(*(lookup for lookup in statement if lookup is not None))
            result = await self.execute_query(session, query, use_query_options=False)
            for entity_id, external_id, title, permalink, file_path in result.all():
                identities[entity_id] = EntityLinkIdentity(
                    id=entity_id,
                    external_id=external_id,
                    title=title,
                    permalink=permalink,
                    file_path=file_path,
                )
        return list(identities.values())

    async def permalink_exists(self, session: AsyncSession, permalink: str) -> bool:
        """Check if a permalink exists without loading the full entity.

        This is much faster than get_by_permalink() as it skips eager loading
        of observations and relations. Use for existence checks in bulk operations.

        Args:
            permalink: Permalink to check

        Returns:
            True if permalink exists, False otherwise
        """
        query = select(Entity.id).where(Entity.permalink == permalink).limit(1)
        query = self._add_project_filter(query)
        result = await self.execute_query(session, query, use_query_options=False)
        return result.scalar_one_or_none() is not None

    async def get_file_path_for_permalink(
        self, session: AsyncSession, permalink: str
    ) -> Optional[str]:
        """Get the file_path for a permalink without loading the full entity.

        Use when you only need the file_path, not the full entity with relations.

        Args:
            permalink: Permalink to look up

        Returns:
            file_path string if found, None otherwise
        """
        query = select(Entity.file_path).where(Entity.permalink == permalink)
        query = self._add_project_filter(query)
        result = await self.execute_query(session, query, use_query_options=False)
        return result.scalar_one_or_none()

    async def get_permalink_for_file_path(
        self, session: AsyncSession, file_path: Union[Path, str]
    ) -> Optional[str]:
        """Get the permalink for a file_path without loading the full entity.

        Use when you only need the permalink, not the full entity with relations.

        Args:
            file_path: File path to look up

        Returns:
            permalink string if found, None otherwise
        """
        query = select(Entity.permalink).where(Entity.file_path == Path(file_path).as_posix())
        query = self._add_project_filter(query)
        result = await self.execute_query(session, query, use_query_options=False)
        return result.scalar_one_or_none()

    async def get_all_permalinks(self, session: AsyncSession) -> List[str]:
        """Get all permalinks for this project.

        Optimized for bulk operations - returns only permalink strings
        without loading entities or relationships.

        Returns:
            List of all permalinks in the project
        """
        query = select(Entity.permalink)
        query = self._add_project_filter(query)
        result = await self.execute_query(session, query, use_query_options=False)
        return list(result.scalars().all())

    async def find_by_ids_for_hydration(
        self,
        session: AsyncSession,
        ids: List[int],
        *,
        include_cross_project: bool = False,
        include_metadata: bool = False,
    ) -> Sequence[Entity]:
        """Fetch minimal entity fields needed for context hydration.

        Context hydration only needs an entity's primary key, title, and external
        UUID. Keeping this separate from find_by_ids avoids the relationship eager
        loads that are useful for full entity reads but expensive for response shaping.

        Args:
            ids: Entity IDs to hydrate.
            include_cross_project: Include IDs outside this repository's project scope.
                Use only for IDs already reached through validated graph traversal.
            include_metadata: Also load the stored frontmatter JSON, for callers that
                surface an author-written field from it.
        """
        if not ids:
            return []

        # Trigger: a caller surfaces an author-written frontmatter field (a summary).
        # Why: that field already lives in the stored frontmatter JSON, so it costs one
        #     extra column on the batch this query already runs -- never a per-note
        #     query and never a note-body read.
        # Outcome: the default column set is unchanged, so existing payload sizes and
        #     query budgets do not move.
        columns = [Entity.id, Entity.title, Entity.external_id]
        if include_metadata:
            columns.append(Entity.entity_metadata)

        query = select(Entity).where(Entity.id.in_(ids)).options(load_only(*columns))
        if not include_cross_project:
            query = self._add_project_filter(query)

        result = await self.execute_query(session, query, use_query_options=False)
        return list(result.scalars().all())

    async def find_versions_updated_since(
        self,
        session: AsyncSession,
        since: datetime,
    ) -> list[NoteVersion]:
        """Return the id and write time of every note updated at or after ``since``."""
        # SQLite keeps local wall time without an offset (see Entity's timestamp
        # validator), so compare in local time; PostgreSQL compares the instant.
        query = self._add_project_filter(
            select(Entity.id, Entity.updated_at).where(Entity.updated_at >= since.astimezone())
        )
        result = await self.execute_query(session, query, use_query_options=False)
        return [
            NoteVersion(entity_id=entity_id, updated_at=ensure_timezone_aware(updated_at))
            for entity_id, updated_at in result.tuples().all()
        ]

    async def get_permalink_to_file_path_map(self, session: AsyncSession) -> dict[str, str]:
        """Get a mapping of permalink -> file_path for all entities.

        Optimized for bulk permalink resolution - loads minimal data in one query.

        Returns:
            Dict mapping permalink to file_path
        """
        query = select(Entity.permalink, Entity.file_path)
        query = self._add_project_filter(query)
        result = await self.execute_query(session, query, use_query_options=False)
        return {row.permalink: row.file_path for row in result.all()}

    async def get_file_path_to_permalink_map(self, session: AsyncSession) -> dict[str, str]:
        """Get a mapping of file_path -> permalink for all entities.

        Optimized for bulk permalink resolution - loads minimal data in one query.

        Returns:
            Dict mapping file_path to permalink
        """
        query = select(Entity.file_path, Entity.permalink)
        query = self._add_project_filter(query)
        result = await self.execute_query(session, query, use_query_options=False)
        return {row.file_path: row.permalink for row in result.all()}

    async def get_by_file_paths(
        self,
        session: AsyncSession,
        file_paths: Sequence[Union[Path, str]],
        *,
        content_types: Mapping[str, str | None] | None = None,
    ) -> List[Row[Any]]:
        """Get file paths and checksums for multiple entities (optimized for change detection).

        Only queries file_path and the checksum columns, skips loading full entities and
        relationships.
        This is much faster than loading complete Entity objects when you only need checksums.

        A markdown path whose indexed content type is not markdown is an incomplete
        projection; its checksum is masked to unknown so the next scan re-reads the
        file and repairs the type fields in place.

        Args:
            session: Database session to use for the query
            file_paths: List of file paths to query
            content_types: Canonical provider types keyed by normalized path. None means
                no MIME information, matching the indexer's suffix-only classification.

        Returns:
            List of (file_path, checksum, sync_checksum) tuples for matching entities
        """
        if not file_paths:  # pragma: no cover
            return []  # pragma: no cover

        # Convert all paths to POSIX strings for consistent comparison
        posix_paths = [Path(fp).as_posix() for fp in file_paths]  # pragma: no cover

        # A pending relation publication means the file projection is incomplete even
        # when its content checksum already matches. Mask it as unknown so the normal
        # change detector re-drives the exact canonical bytes on the next scan.
        publication_pending = exists().where(
            RelationSearchRefresh.project_id == Entity.project_id,
            RelationSearchRefresh.entity_id == Entity.id,
            RelationSearchRefresh.publication_generation.is_not(None),
        )
        # Generation zero is the server default for old binaries during the
        # drain window. Force a new-code scan to replace those rows from the
        # canonical file instead of letting them evade the generation fence.
        legacy_relation_pending = exists().where(
            Relation.project_id == Entity.project_id,
            Relation.from_id == Entity.id,
            Relation.generation == 0,
        )
        # A pre-v0.24 Markdown row may have a current checksum but no canonical
        # permalink. Mask its checksum so the normal scan reads the unchanged file
        # once and writes the required identity into both Markdown and indexed state.
        legacy_markdown_identity = (Entity.content_type == "text/markdown") & Entity.permalink.is_(
            None
        )
        # Classify with the indexer's canonical suffix semantics, including
        # dot-only basenames. Partition the lookup so each path is bound once;
        # duplicating the path list would exceed SQLite's limit for full batches.
        paths_by_markdown: dict[bool, list[str]] = {True: [], False: []}
        for path in posix_paths:
            content_type = content_types[path] if content_types is not None else None
            is_markdown = runtime_file_path_is_markdown_note(path) and content_type in (
                None,
                RUNTIME_MARKDOWN_CONTENT_TYPE,
            )
            paths_by_markdown[is_markdown].append(path)

        queries = []
        for is_markdown, paths in paths_by_markdown.items():
            if not paths:
                continue
            incomplete_projection = [
                publication_pending,
                legacy_relation_pending,
                legacy_markdown_identity,
            ]
            # A genuine note with a resource type needs one normal indexing pass
            # even when its checksum matches. Resources must be able to settle.
            if is_markdown:
                incomplete_projection.append(Entity.content_type != RUNTIME_MARKDOWN_CONTENT_TYPE)
            indexed_checksum = case(
                (or_(*incomplete_projection), None),
                else_=Entity.checksum,
            ).label("checksum")
            # The same mask hides the accepted checksum, so an incomplete projection is
            # read and repaired even when its content matches. A first write that has not
            # recorded a storage checksum yet is not masked and can still match.
            accepted_content_checksum = case(
                (or_(*incomplete_projection), None),
                else_=NoteContent.db_checksum,
            ).label("accepted_content_checksum")
            # The sync checksum is returned as stored: an incomplete row's masked checksum
            # already forces a read, whatever the sync checksum says. The accepted content
            # checksum lets a storage echo of the accepted note be recognized by its content
            # when its storage checksum has not been recorded yet.
            path_query = (
                select(
                    Entity.file_path,
                    indexed_checksum,
                    Entity.sync_checksum,
                    accepted_content_checksum,
                )
                .outerjoin(
                    NoteContent,
                    (NoteContent.entity_id == Entity.id)
                    & (NoteContent.file_path == Entity.file_path),
                )
                .where(Entity.file_path.in_(paths))
            )
            queries.append(self._add_project_filter(path_query))
        query = union_all(*queries)

        result = await session.execute(query)  # pragma: no cover
        return list(result.all())  # pragma: no cover

    async def find_by_checksum(self, session: AsyncSession, checksum: str) -> Sequence[Entity]:
        """Find entities with the given checksum.

        Used for move detection - finds entities that may have been moved to a new path.
        Multiple entities may have the same checksum if files were copied.

        Args:
            checksum: File content checksum to search for

        Returns:
            Sequence of entities with matching checksum (may be empty)
        """
        query = self.select().where(Entity.checksum == checksum)
        # Don't load relationships for move detection - we only need file_path and checksum
        result = await self.execute_query(session, query, use_query_options=False)
        return list(result.scalars().all())

    async def find_by_checksums(
        self, session: AsyncSession, checksums: Sequence[str]
    ) -> Sequence[Entity]:
        """Find entities with any of the given checksums (batch query for move detection).

        This is a batch-optimized version of find_by_checksum() that queries multiple checksums
        in a single database query. Used for efficient move detection in cloud indexing.

        Performance: For 1000 new files, this makes 1 query vs 1000 individual queries (~100x faster).

        Example:
            When processing new files, we check if any are actually moved files by finding
            entities with matching checksums at different paths.

        Args:
            checksums: List of file content checksums to search for

        Returns:
            Sequence of entities with matching checksums (may be empty).
            Multiple entities may have the same checksum if files were copied.
        """
        if not checksums:  # pragma: no cover
            return []  # pragma: no cover

        # A moved file may still hold the original a sync client restored over our
        # frontmatter rewrite, so its sync checksum identifies the entity too.
        query = self.select().where(
            or_(Entity.checksum.in_(checksums), Entity.sync_checksum.in_(checksums))
        )
        # Don't load relationships for move detection - we only need file_path and checksums
        result = await self.execute_query(session, query, use_query_options=False)
        return list(result.scalars().all())

    async def delete_by_file_path(self, session: AsyncSession, file_path: Union[Path, str]) -> bool:
        """Delete entity with the provided file_path.

        Args:
            file_path: Path to the entity file (will be converted to string internally)
        """
        return await self.delete_by_fields(session, file_path=Path(file_path).as_posix())

    @override
    def get_load_options(self) -> List[LoaderOption]:
        """Get SQLAlchemy loader options for eager loading relationships."""
        return [
            selectinload(Entity.observations).selectinload(Observation.entity),
            # Load from_relations and both entities for each relation
            selectinload(Entity.outgoing_relations).selectinload(Relation.from_entity),
            selectinload(Entity.outgoing_relations).selectinload(Relation.to_entity),
            # Load to_relations and both entities for each relation
            selectinload(Entity.incoming_relations).selectinload(Relation.from_entity),
            selectinload(Entity.incoming_relations).selectinload(Relation.to_entity),
        ]

    async def find_by_permalinks(
        self, session: AsyncSession, permalinks: List[str]
    ) -> Sequence[Entity]:
        """Find multiple entities by their permalink.

        Args:
            permalinks: List of permalink strings to find
        """
        # Handle empty input explicitly
        if not permalinks:
            return []

        # Use existing select pattern
        query = (
            self.select().options(*self.get_load_options()).where(Entity.permalink.in_(permalinks))
        )

        result = await self.execute_query(session, query)
        return list(result.scalars().all())

    async def upsert_entity(
        self,
        session: AsyncSession,
        entity: Entity,
        *,
        reload: bool = True,
    ) -> Entity:
        """Insert or update entity using simple try/catch with database-level conflict resolution.

        Handles file_path race conditions by checking for existing entity on IntegrityError.
        For permalink conflicts, generates a unique permalink with numeric suffix.

        Args:
            entity: The entity to insert or update
            reload: Reload the flushed row with its eager relationships. Callers that
                only need scalar entity fields skip the five relationship queries.

        Returns:
            The inserted or updated entity
        """
        # Set project_id if applicable and not already set
        self._set_project_id_if_needed(entity)

        # Try simple insert first.
        try:
            async with session.begin_nested():
                session.add(entity)
                await session.flush()
        except IntegrityError as e:
            # Check if this is a FOREIGN KEY constraint failure
            # SQLite: "FOREIGN KEY constraint failed"
            # Postgres: "violates foreign key constraint"
            error_str = str(e)
            if (
                "FOREIGN KEY constraint failed" in error_str
                or "violates foreign key constraint" in error_str
            ):
                # Import locally to avoid circular dependency (repository -> services -> repository)
                from basic_memory.services.exceptions import SyncFatalError

                # Project doesn't exist in database - this is a fatal sync error
                raise SyncFatalError(
                    f"Cannot sync file '{entity.file_path}': "
                    f"project_id={entity.project_id} does not exist in database. "
                    f"The project may have been deleted. This sync will be terminated."
                ) from e

            # Re-query after the nested rollback to get a fresh, attached entity.
            existing_result = await session.execute(
                select(Entity)
                .where(Entity.file_path == entity.file_path, Entity.project_id == entity.project_id)
                .options(*self.get_load_options())
            )
            existing_entity = existing_result.scalar_one_or_none()

            if existing_entity:
                # File path conflict - update the existing entity
                logger.debug(
                    f"Resolving file_path conflict for {entity.file_path}, "
                    f"entity_id={existing_entity.id}, observations={len(entity.observations)}"
                )
                # Use merge to avoid session state conflicts. Preserve stable
                # external_id so external references survive re-indexing.
                entity.id = existing_entity.id
                entity.external_id = existing_entity.external_id

                # Ensure observations reference the correct entity_id.
                for obs in entity.observations:
                    obs.entity_id = existing_entity.id
                    obs.id = None

                merged_entity = await session.merge(entity)
                await session.flush()
                if not reload:
                    return merged_entity

                # Re-query to get proper relationships loaded.
                final_result = await session.execute(
                    select(Entity)
                    .where(Entity.id == merged_entity.id)
                    .options(*self.get_load_options())
                )
                return final_result.scalar_one()

            # No file_path conflict - must be permalink conflict.
            return await self._handle_permalink_conflict(entity, session)

        if not reload:
            return entity

        # Return with relationships loaded.
        query = (
            self.select()
            .where(Entity.file_path == entity.file_path)
            .options(*self.get_load_options())
        )
        result = await session.execute(query)
        found = result.scalar_one_or_none()
        if not found:  # pragma: no cover
            raise RuntimeError(f"Failed to retrieve entity after insert: {entity.file_path}")
        return found

    async def get_all_file_paths(self, session: AsyncSession) -> List[str]:
        """Get all file paths for this project - optimized for deletion detection.

        Returns only file_path strings without loading entities or relationships.
        Used by streaming sync to detect deleted files efficiently.

        Returns:
            List of file_path strings for all entities in the project
        """
        query = select(Entity.file_path)
        query = self._add_project_filter(query)

        result = await self.execute_query(session, query, use_query_options=False)
        return list(result.scalars().all())

    async def find_file_path_conflicts(self, session: AsyncSession, file_path: str) -> List[str]:
        """Return the other file paths in this project that name the same note as file_path.

        A path conflicts when it equals file_path after case, Unicode, and separator
        normalization, or when it generates the same permalink. Both forms are stored per
        row and indexed, so this is one indexed lookup however large the project is.
        """
        keys = file_path_conflict_keys(file_path)

        def matching(key_column: Any, key: str) -> Select[tuple[str]]:
            return self._add_project_filter(
                select(Entity.file_path).where(Entity.file_path != file_path, key_column == key)
            )

        # One SELECT per key, joined by UNION: an OR across two columns lets SQLite fall
        # back to reading every row in the project, while each half here is a direct
        # lookup on its (project_id, key) index on both SQLite and Postgres.
        query = union(
            matching(Entity.file_path_key, keys.path_key),
            matching(Entity.file_path_permalink, keys.permalink),
        )

        result = await self.execute_query(session, query, use_query_options=False)
        # Sorted in Python: SQLite and Postgres collate differently, and callers (error
        # messages, logs) should see the same order on both.
        return sorted(result.scalars().all())

    @override
    async def update_fields(
        self, session: AsyncSession, entity_id: Any, entity_data: dict[str, Any]
    ) -> bool:
        """Update columns with one UPDATE, keeping the file path conflict keys in step.

        This is a Core statement, so the Entity validators do not run here; the title
        strip for the NUL constraint is applied explicitly.
        """
        if "title" in entity_data:
            entity_data = {**entity_data, "title": strip_nul_bytes(entity_data["title"])}
        if "file_path" in entity_data:
            entity_data = {
                **entity_data,
                **file_path_conflict_columns(entity_data["file_path"]),
            }
        return await super().update_fields(session, entity_id, entity_data)

    async def find_without_relations(self, session: AsyncSession) -> Sequence[Entity]:
        """Find entities that have no incoming or outgoing relations."""
        # Trigger: entity appears as a source in any relation.
        # Why: even unresolved outgoing links mean the entity references another node.
        # Outcome: entities with outgoing relations are excluded from the orphan list.
        has_outgoing = exists().where(Relation.from_id == Entity.id)

        # Trigger: entity appears as the resolved target in any relation.
        # Why: only resolved relation targets are graph nodes with an incoming edge.
        # Outcome: entities referenced by resolved links are excluded from orphans.
        has_incoming = exists().where(Relation.to_id == Entity.id)

        query = self.select().where(~has_outgoing).where(~has_incoming).order_by(Entity.file_path)
        result = await self.execute_query(session, query, use_query_options=False)
        return list(result.scalars().all())

    async def get_distinct_directories(self, session: AsyncSession) -> List[str]:
        """Extract unique directory paths from file_path column.

        Optimized method for getting directory structure without loading full entities
        or relationships. Returns a sorted list of unique directory paths.

        Returns:
            List of unique directory paths (e.g., ["notes", "notes/meetings", "specs"])
        """
        note_paths = await self.get_file_paths_with_note_types(session)
        return directories_from_file_paths(file_path for file_path, _ in note_paths)

    async def get_file_paths_with_note_types(self, session: AsyncSession) -> List[tuple[str, str]]:
        """List every note's file path with its note type.

        One scan answers both the folder-casing lookup (#1326) and whether the project
        holds schema notes, so write-time schema enforcement costs no round trip in a
        project that has none.
        """
        # Query only the two columns, no entity objects or relationships
        query = select(Entity.file_path, Entity.note_type).distinct()
        query = self._add_project_filter(query)

        # Execute with use_query_options=False to skip eager loading
        result = await self.execute_query(session, query, use_query_options=False)
        return [(file_path, note_type) for file_path, note_type in result]

    async def directory_has_entities(self, session: AsyncSession, directory: str) -> bool:
        """Return whether any entity's file lives under ``directory``, at any depth.

        An accepted note has its entity row before its file is materialized, so this
        sees notes that storage does not hold yet. The prefix compares exactly, unlike
        LIKE, where '_' and '%' in a folder name would act as wildcards.
        """
        prefix = f"{directory.strip('/')}/"
        query = self._add_project_filter(
            select(Entity.id)
            .where(func.substr(Entity.file_path, 1, len(prefix)) == prefix)
            .limit(1)
        )
        result = await self.execute_query(session, query, use_query_options=False)
        return result.first() is not None

    async def find_by_directory_prefix(
        self, session: AsyncSession, directory_prefix: str
    ) -> Sequence[Entity]:
        """Find entities whose file_path starts with the given directory prefix.

        Optimized method for listing directory contents without loading all entities.
        Matches literal directory names, including SQL wildcard characters.

        Args:
            directory_prefix: Directory path prefix (e.g., "docs", "docs/guides")
                             Empty string or "/" lists the whole project without eager
                             loading observations or relations (root directory)

        Returns:
            Sequence of entities in the specified directory and subdirectories
        """
        # Trigger: the caller lists the project root, which selects every entity.
        # Why: a directory listing reads only paths, titles and metadata, so eager-loading
        #   every observation and relation would move the whole graph for one request.
        # Outcome: one plain SELECT of entity rows, like the folder-prefix branch below.
        if directory_prefix == "" or directory_prefix == "/":
            result = await self.execute_query(session, self.select(), use_query_options=False)
            return list(result.scalars().all())

        # Remove leading/trailing slashes for consistency
        directory_prefix = directory_prefix.strip("/")

        # A directory name is a literal path: SQL wildcards must not select sibling
        # notes that a directory move would then rewrite at an unrelated destination.
        prefix = f"{directory_prefix}/"
        query = self.select().where(Entity.file_path.startswith(prefix, autoescape=True))

        # Skip eager loading - we only need basic entity fields for directory trees
        result = await self.execute_query(session, query, use_query_options=False)
        return list(result.scalars().all())

    async def _handle_permalink_conflict(self, entity: Entity, session: AsyncSession) -> Entity:
        """Handle permalink conflicts by generating a unique permalink."""
        base_permalink = entity.permalink
        suffix = 1

        # Find a unique permalink
        while True:
            test_permalink = f"{base_permalink}-{suffix}"
            existing = await session.execute(
                select(Entity).where(
                    Entity.permalink == test_permalink, Entity.project_id == entity.project_id
                )
            )
            if existing.scalar_one_or_none() is None:
                # Found unique permalink
                entity.permalink = test_permalink
                break
            suffix += 1

        # Insert with unique permalink
        session.add(entity)
        try:
            await session.flush()
        except IntegrityError as e:  # pragma: no cover
            # Check if this is a FOREIGN KEY constraint failure
            # SQLite: "FOREIGN KEY constraint failed"
            # Postgres: "violates foreign key constraint"
            error_str = str(e)
            if (
                "FOREIGN KEY constraint failed" in error_str
                or "violates foreign key constraint" in error_str
            ):
                # Import locally to avoid circular dependency (repository -> services -> repository)
                from basic_memory.services.exceptions import SyncFatalError

                # Project doesn't exist in database - this is a fatal sync error
                raise SyncFatalError(  # pragma: no cover
                    f"Cannot sync file '{entity.file_path}': "
                    f"project_id={entity.project_id} does not exist in database. "
                    f"The project may have been deleted. This sync will be terminated."
                ) from e
            # Re-raise if not a foreign key error
            raise  # pragma: no cover
        return entity
