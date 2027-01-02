"""Local filesystem runtime adapters for event-based indexing."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass

from loguru import logger

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from basic_memory.file_utils import FileError
from basic_memory.index.inline_operations import (
    InlineStorageEventIndexRuntime,
    InlineStorageEventOperationProcessor,
)
from basic_memory.index.local_dependencies import (
    DefaultLocalIndexProjectDependencyProvider,
    LocalIndexProjectDependencyProvider,
    LocalIndexSearchService,
)
from basic_memory.index.local_moves import (
    LocalProjectIndexMoveContentUpdater,
    LocalWatchMoveProcessor,
)
from basic_memory.index.local_watch import LocalWatchStorageEventIndexRuntime
from basic_memory.index.local_watch import local_project_prefix
from basic_memory.index.storage_events import (
    StorageEventIndexRuntime,
    StorageEventOperationProcessorFactory,
    StorageEventProjectResolver,
)
from basic_memory.indexing.external_file_delete_runner import (
    ExternalFileDeleteEntities,
    ExternalFileDeleteResult,
    InvalidatingExternalFileDeleteEntities,
    RepositoryExternalFileDeleteEntities,
)
from basic_memory.indexing.file_index_checking import (
    FileIndexChecker,
    RepositoryIndexedFileChecksumSource,
    RepositoryMovedEntitySource,
    RepositoryMoveVacateSource,
)
from basic_memory.repository.note_file_vacate_repository import NoteFileVacateRepository
from basic_memory.indexing.index_file_runner import (
    IndexFileObjectMetadata,
    IndexFileExecutor,
    InvalidatingIndexFileExecutor,
    RepositoryCurrentMaterializedNoteSource,
)
from basic_memory.indexing.models import IndexFileJobResult, IndexFileJobStatus
from basic_memory.indexing.project_index_maintenance import (
    InvalidatingProjectIndexBatchStore,
    ProjectIndexMovedEntitySearchRefresher,
    RepositoryProjectIndexMaintenanceStore,
    RepositoryProjectIndexMovedEntitySearchRefresher,
    StoreProjectIndexMaintenanceRunner,
)
from basic_memory.indexing.relation_resolution import (
    IndexFileRelationResolutionContext,
    RelationResolutionRuntime,
    RepositoryRelationResolutionRuntime,
    plan_index_file_relation_resolution,
    resolve_project_relations,
)
from basic_memory.models import Entity, Project
from basic_memory.services.read_cache_changes import resolved_relations_read_cache_change
from basic_memory.read_cache import (
    ReadCacheChange,
    ReadCacheInvalidator,
    finish_project_read_cache_invalidation,
    invalidate_cache,
    ReadCacheChangeRecorder,
    invalidate_recorded_change,
)
from basic_memory.repository import NoteContentRepository
from basic_memory.runtime.projects import ProjectRuntimeReference
from basic_memory.runtime.storage import (
    ProjectPath,
    RuntimeFileChecksum,
    RuntimeFilePath,
    RuntimeStorageEventOperation,
    RuntimeStorageEventOperationKind,
)
from basic_memory.services import FileService
from basic_memory.services.exceptions import FileOperationError
from typing import override


@dataclass(frozen=True, slots=True)
class LocalStorageEventProjectResolver(StorageEventProjectResolver):
    """Resolve the watcher project prefix to the current local project."""

    project: ProjectRuntimeReference
    project_prefix: ProjectPath

    @override
    async def resolve_project(self, project_path: ProjectPath) -> ProjectRuntimeReference | None:
        if project_path != self.project_prefix:
            return None
        return self.project


@dataclass(frozen=True, slots=True)
class LocalStorageFileMetadataSource:
    """Load local file metadata for event-index freshness checks."""

    file_service: FileService

    async def load_current_file_metadata(
        self,
        file_path: RuntimeFilePath,
    ) -> IndexFileObjectMetadata | None:
        if not await self.file_service.exists(file_path):
            return None
        return IndexFileObjectMetadata(
            checksum=await self.file_service.compute_checksum(file_path),
            metadata={},
        )

    async def load_current_file_checksum(
        self,
        file_path: RuntimeFilePath,
    ) -> RuntimeFileChecksum | None:
        try:
            current_metadata = await self.load_current_file_metadata(file_path)
        except (FileError, FileOperationError) as exc:
            # The file can vanish between exists() and checksum. Only that concrete
            # disappearance is a missing target; permission and transient I/O failures
            # must fail indexing instead of silently leaving stale derived state.
            cause = exc.__cause__ if exc.__cause__ is not None else exc.__context__
            if isinstance(cause, FileNotFoundError):
                return None
            raise
        return current_metadata.checksum if current_metadata is not None else None


@dataclass(frozen=True, slots=True)
class LocalExternalFileDeleteObjects:
    """Adapt local filesystem state to stale-delete checks."""

    file_service: FileService

    async def file_exists(self, file_path: RuntimeFilePath) -> bool:
        return await self.file_service.exists(file_path)


@dataclass(frozen=True, slots=True)
class LocalInlineStorageEventResultRecorder:
    """Log inline local event-index results and run note follow-ups.

    Runs the same post-index follow-ups the project-index path runs: forward
    reference resolution and, when enabled, semantic vector embedding. Without
    the embedding step, notes that arrive through the watcher (Obsidian, git
    pull, cloud sync) are full-text searchable but silently absent from semantic
    search until a manual reindex (#1016).
    """

    project: ProjectRuntimeReference
    search_service: LocalIndexSearchService
    relation_cleanup_search_refresher: ProjectIndexMovedEntitySearchRefresher
    relation_runtime: RelationResolutionRuntime
    session_maker: async_sessionmaker[AsyncSession]
    index_embeddings: bool
    read_cache: ReadCacheInvalidator | None = None

    async def index_file_completed(
        self,
        operation: RuntimeStorageEventOperation,
        result: IndexFileJobResult,
    ) -> None:
        logger.info(
            "Local event-index file result",
            file_path=operation.relative_path,
            status=result.status,
            reason=result.reason,
            entity_id=result.entity_id,
        )

        # The file indexer is wrapped in InvalidatingIndexFileExecutor, which already
        # retired exactly what this file changed; a project-wide clear here would
        # evict every unrelated note on each watched edit.

        # --- Relation repair ---
        # Back-resolve forward references now that this file is indexed.
        relation_request = plan_index_file_relation_resolution(
            IndexFileRelationResolutionContext(
                project_id=self.project.project_id,
                project_path=self.project.project_path,
                status=result.status,
            )
        )
        if relation_request is not None:
            # Relation repair changes cached entity payloads after indexing, so
            # the notes it resolved are retired too, or the whole project if it
            # fails partway.
            invalidation_scope = (
                invalidate_recorded_change(
                    self.read_cache,
                    self.project.project_external_id,
                )
                if self.read_cache is not None
                else nullcontext(ReadCacheChangeRecorder())
            )
            async with invalidation_scope as relation_change:
                relation_result = await resolve_project_relations(
                    self.relation_runtime,
                    # Resolution rewrites affected sources' relation rows; re-embed
                    # them only when this runtime is embedding at all.
                    vector_sync=self.search_service if self.index_embeddings else None,
                )
                relation_change.record(
                    await resolved_relations_read_cache_change(
                        self.session_maker,
                        project_id=relation_request.project_id,
                        source_entity_ids=relation_result.affected_entity_ids,
                    )
                )
                logger.info(
                    "Local event-index relation repair completed",
                    project_id=relation_request.project_id,
                    project_path=relation_request.project_path,
                    resolved=relation_result.resolved,
                    remaining=relation_result.remaining,
                    passes=relation_result.passes,
                )

        # --- Semantic embedding ---
        # Trigger: a file was (re)indexed and semantic embeddings are enabled.
        # Why: the watcher path indexes FTS + relations but, unlike the API
        #   write path and reindex, never embeds — so externally edited notes
        #   silently miss semantic search until a manual reindex (#1016).
        # Outcome: refresh this entity's vector chunks inline.
        if (
            self.index_embeddings
            and result.status == IndexFileJobStatus.processed
            and result.entity_id is not None
            and not result.content_superseded
        ):
            # The file's index retired content before these vectors existed, so a
            # VECTOR/HYBRID search cached meanwhile is retired again.
            vector_scope = (
                invalidate_recorded_change(self.read_cache, self.project.project_external_id)
                if self.read_cache is not None
                else nullcontext(ReadCacheChangeRecorder())
            )
            async with vector_scope as vector_change:
                await self.search_service.sync_entity_vectors_batch([result.entity_id])
                vector_change.record(ReadCacheChange.search_index())
            logger.info(
                "Local event-index embedding completed",
                entity_id=result.entity_id,
            )

    async def delete_file_completed(
        self,
        operation: RuntimeStorageEventOperation,
        result: ExternalFileDeleteResult,
    ) -> None:
        logger.info(
            "Local event-index delete result",
            file_path=operation.relative_path,
            action=result.plan.action,
            reason=result.plan.reason,
            entity_deleted=result.entity_deleted,
        )
        if not result.entity_deleted:
            return
        if self.read_cache is not None:
            await finish_project_read_cache_invalidation(
                self.read_cache,
                self.project.project_external_id,
            )
        # Cleanup may rewrite relations on surviving entities. Invalidate
        # values filled after the delete became visible, including partial
        # cleanup progress followed by an error.
        invalidation_scope = (
            invalidate_cache(
                self.read_cache,
                self.project.project_external_id,
            )
            if self.read_cache is not None
            else nullcontext()
        )
        async with invalidation_scope:
            if not isinstance(result.deleted_entity, Entity):
                raise RuntimeError(
                    "Local external file delete returned an incomplete entity result"
                )
            await self.search_service.handle_delete(result.deleted_entity)
            # One purge per delete event: FTS5 keeps the deleted terms in its
            # segment b-trees until a merge; no-op unless secure-delete is on (#2405).
            await self.search_service.purge_deleted_text()
            await self.relation_cleanup_search_refresher.refresh_moved_entities(
                tuple(sorted(result.relation_cleanup_entity_ids)),
            )

    async def skip_event(self, operation: RuntimeStorageEventOperation) -> None:
        logger.debug(
            "Skipping local event-index storage event",
            file_path=operation.relative_path,
            reason=operation.skip_reason,
        )

    async def event_failed(
        self,
        operation: RuntimeStorageEventOperation,
        exc: Exception,
    ) -> None:
        logger.warning(
            "Local event-index storage event failed",
            file_path=operation.relative_path,
            error=str(exc),
        )
        if (
            operation.kind == RuntimeStorageEventOperationKind.index_file
            and self.read_cache is not None
        ):
            # LocalMarkdownFileIndexer commits the entity before all search and
            # reconciliation follow-ups complete. A watcher failure can therefore
            # publish partial state even though the success callback never runs.
            await finish_project_read_cache_invalidation(
                self.read_cache,
                self.project.project_external_id,
            )


@dataclass(frozen=True, slots=True)
class LocalStorageEventOperationProcessorFactory(StorageEventOperationProcessorFactory):
    """Create inline local operation processors for resolved watcher projects."""

    runtime: InlineStorageEventIndexRuntime

    @override
    def processor_for_project(
        self,
        project: ProjectRuntimeReference,
    ) -> InlineStorageEventOperationProcessor:
        if project.project_id != self.runtime.project.project_id:
            raise RuntimeError(
                "Local event-index processor received a project different from its runtime"
            )
        return InlineStorageEventOperationProcessor(self.runtime)


@dataclass(frozen=True, slots=True)
class LocalWatchEventIndexRuntimeFactory:
    """Build local event-index runtime dependencies for a watched project."""

    dependency_provider: LocalIndexProjectDependencyProvider = (
        DefaultLocalIndexProjectDependencyProvider()
    )
    # Semantic search is always on, so watched edits refresh their embeddings too.
    index_embeddings: bool = True
    move_batch_size: int = 100
    read_cache: ReadCacheInvalidator | None = None

    async def runtime_for_project(self, project: Project) -> StorageEventIndexRuntime:
        dependencies = await self.dependency_provider.dependencies_for_project(project)
        project_ref = ProjectRuntimeReference.from_project(project)
        project_prefix = local_project_prefix(project)
        metadata_source = LocalStorageFileMetadataSource(dependencies.file_service)
        checker = FileIndexChecker(
            indexed_checksum_source=RepositoryIndexedFileChecksumSource(
                session_maker=dependencies.session_maker,
                entity_repository=dependencies.entity_repository,
                content_type_provider=dependencies.file_service,
            ),
            current_checksum_source=metadata_source,
            moved_entity_source=RepositoryMovedEntitySource(
                session_maker=dependencies.session_maker,
                entity_repository=dependencies.entity_repository,
            ),
            move_vacate_source=RepositoryMoveVacateSource(
                session_maker=dependencies.session_maker,
                vacate_repository=NoteFileVacateRepository(dependencies.project_id),
            ),
        )
        maintenance_store = RepositoryProjectIndexMaintenanceStore(
            session_maker=dependencies.session_maker,
            project_id=dependencies.project_id,
            external_vector_cleaner=dependencies.external_vector_cleaner,
            move_content_updater=LocalProjectIndexMoveContentUpdater(
                entity_service=dependencies.entity_service,
                file_service=dependencies.file_service,
            ),
        )
        maintenance_batch_store = (
            InvalidatingProjectIndexBatchStore(
                move_store=maintenance_store,
                delete_store=maintenance_store,
                read_cache=self.read_cache,
                project_external_id=project_ref.project_external_id,
            )
            if self.read_cache is not None
            else maintenance_store
        )
        maintenance_runner = StoreProjectIndexMaintenanceRunner(
            move_store=maintenance_batch_store,
            delete_store=maintenance_batch_store,
        )
        moved_entity_search_refresher = RepositoryProjectIndexMovedEntitySearchRefresher(
            session_maker=dependencies.session_maker,
            entity_repository=dependencies.entity_repository,
            entity_indexer=dependencies.search_service,
        )
        file_indexer: IndexFileExecutor = dependencies.file_indexer
        delete_entities: ExternalFileDeleteEntities = RepositoryExternalFileDeleteEntities(
            session_maker=dependencies.session_maker,
            entity_repository=dependencies.entity_repository,
        )
        if self.read_cache is not None:
            file_indexer = InvalidatingIndexFileExecutor(
                executor=file_indexer,
                read_cache=self.read_cache,
                project_external_id=project_ref.project_external_id,
            )
            delete_entities = InvalidatingExternalFileDeleteEntities(
                entities=delete_entities,
                read_cache=self.read_cache,
                project_external_id=project_ref.project_external_id,
            )
        inline_runtime = InlineStorageEventIndexRuntime(
            project=project_ref,
            checker=checker,
            metadata_source=metadata_source,
            materialized_note_source=RepositoryCurrentMaterializedNoteSource(
                session_maker=dependencies.session_maker,
                entity_repository=dependencies.entity_repository,
            ),
            file_indexer=file_indexer,
            delete_entities=delete_entities,
            delete_objects=LocalExternalFileDeleteObjects(dependencies.file_service),
            result_recorder=LocalInlineStorageEventResultRecorder(
                project=project_ref,
                search_service=dependencies.search_service,
                relation_cleanup_search_refresher=moved_entity_search_refresher,
                relation_runtime=RepositoryRelationResolutionRuntime(
                    session_maker=dependencies.session_maker,
                    relation_repository=dependencies.relation_repository,
                    entity_repository=dependencies.entity_repository,
                    note_content_repository=NoteContentRepository(
                        project_id=dependencies.project_id
                    ),
                    target_resolver=dependencies.link_resolver,
                    entity_indexer=dependencies.search_service,
                ),
                session_maker=dependencies.session_maker,
                index_embeddings=self.index_embeddings,
                read_cache=self.read_cache,
            ),
            index_embeddings=self.index_embeddings,
        )
        return LocalWatchStorageEventIndexRuntime(
            project_resolver=LocalStorageEventProjectResolver(
                project=project_ref,
                project_prefix=project_prefix,
            ),
            operation_processor_factory=LocalStorageEventOperationProcessorFactory(
                runtime=inline_runtime,
            ),
            move_processor=LocalWatchMoveProcessor(
                session_maker=dependencies.session_maker,
                file_service=dependencies.file_service,
                entity_repository=dependencies.entity_repository,
                maintenance_runner=maintenance_runner,
                moved_entity_search_refresher=moved_entity_search_refresher,
                project_external_id=project_ref.project_external_id,
                read_cache=self.read_cache,
                batch_size=self.move_batch_size,
            ),
        )
