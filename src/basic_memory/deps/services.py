"""Service dependency injection for basic-memory.

This module is the FastAPI composition root for the service layer: every
provider constructs services from repositories, config, and the local runtime
implementations that live in ``basic_memory.index`` — it defines no runtime
behavior of its own:
- EntityParser, MarkdownProcessor
- FileService, EntityService
- SearchService, LinkResolver, ContextService
- ProjectService, DirectoryService
- local note-content, indexing, and background-scheduler runtimes
"""

from contextlib import nullcontext
from functools import partial
from pathlib import Path
from typing import Annotated

from fastapi import Depends, Path as FastAPIPath, Request
from loguru import logger

from basic_memory.deps.config import AppConfigDep
from basic_memory.deps.db import SessionMakerDep
from basic_memory.deps.projects import (
    ProjectConfigV2ExternalDep,
    ProjectRepositoryDep,
)
from basic_memory.deps.read_cache import ReadCacheDep
from basic_memory.deps.repositories import (
    EntityRepositoryV2ExternalDep,
    ObservationRepositoryV2ExternalDep,
    RelationRepositoryV2ExternalDep,
    SearchRepositoryV2ExternalDep,
)
from basic_memory.indexing.relation_resolution import RepositoryRelationResolutionRuntime
from basic_memory.index.note_content_materialization import (
    InProcessNoteFinishScheduler,
    LocalNoteContentMaterializationProvider,
)
from basic_memory.services.directory_deletes import DirectoryDeleteService
from basic_memory.services.note_content_reads import NoteContentQueryService
from basic_memory.services.project_readiness import ProjectReadinessService
from basic_memory.services.note_content_writes import NoteContentMutationService
from basic_memory.services.schema_validation_hooks import SchemaValidationObserver
from basic_memory.index.local_dependencies import build_local_markdown_file_indexer
from basic_memory.index.local_notes import (
    LocalAcceptedNotePreparerFactory,
    LocalCurrentNoteContentFreshener,
    LocalDirectoryDeleteRelationCleanupRefresher,
    LocalDirectoryFileDeleteEnqueuer,
    check_local_directory_file_locks,
)
from basic_memory.repository import NoteContentRepository
from basic_memory.repository.accepted_note_repositories import AcceptedNoteRepositories
from basic_memory.repository.search_repository import create_search_repository
from basic_memory.index.local_project import (
    LocalProjectIndexCommand,
    LocalProjectIndexRunner,
    LocalProjectIndexRuntimeFactory,
)
from basic_memory.index.project_indexing import (
    ProjectIndexCommand,
    ProjectIndexObserver,
    ProjectIndexRunner,
    ProjectIndexScheduler,
)

from basic_memory.index.local_schedulers import (
    LocalEntityVectorSyncScheduler,
    LocalProjectIndexScheduler,
    LocalRelationResolutionScheduler,
    LocalSearchReindexScheduler,
)
from basic_memory.index.schedulers import (
    EntityVectorSyncScheduler,
    RelationResolutionScheduler,
    SearchReindexScheduler,
)
from basic_memory.indexing.accepted_note_mutation_runner import (
    AcceptedNoteMutationDependencies,
    AcceptedNoteMutationMovePolicy,
    NoteChecksumPolicy,
)
from basic_memory.indexing.batch_indexer import BatchIndexer
from basic_memory.indexing.deleted_text_purge import SQLiteDeletedTextPurger
from basic_memory.indexing.directory_delete_runner import (
    DirectoryDeleteRuntime,
    RepositoryDirectoryDeleteAcceptanceStore,
)
from basic_memory.indexing.index_file_runner import IndexFileExecutor
from basic_memory.indexing.models import StorageIndexFileWriter
from basic_memory.indexing.project_index_maintenance import (
    RepositoryProjectIndexMovedEntitySearchRefresher,
)
from basic_memory.markdown import EntityParser
from basic_memory.markdown.markdown_processor import MarkdownProcessor
from basic_memory.services import EntityService, ProjectService
from basic_memory.services.context_service import ContextService
from basic_memory.services.directory_service import DirectoryService
from basic_memory.services.file_service import FileService
from basic_memory.services.bulk_link_resolver import BulkLinkResolver
from basic_memory.services.link_resolver import LinkResolver
from basic_memory.services.search_service import SearchService

# --- Entity Parser ---


async def get_entity_parser_v2_external(project_config: ProjectConfigV2ExternalDep) -> EntityParser:
    return EntityParser(project_config.home)


EntityParserV2ExternalDep = Annotated["EntityParser", Depends(get_entity_parser_v2_external)]


# --- Markdown Processor ---


async def get_markdown_processor_v2_external(
    entity_parser: EntityParserV2ExternalDep, app_config: AppConfigDep
) -> MarkdownProcessor:
    return MarkdownProcessor(entity_parser, app_config=app_config)


MarkdownProcessorV2ExternalDep = Annotated[
    MarkdownProcessor, Depends(get_markdown_processor_v2_external)
]


# --- File Service ---


async def get_file_service_v2_external(
    project_config: ProjectConfigV2ExternalDep,
    markdown_processor: MarkdownProcessorV2ExternalDep,
    app_config: AppConfigDep,
) -> FileService:
    file_service = FileService(project_config.home, markdown_processor, app_config=app_config)
    logger.debug(
        f"Created FileService for project: {project_config.name}, base_path: {project_config.home}"
    )
    return file_service


FileServiceV2ExternalDep = Annotated[FileService, Depends(get_file_service_v2_external)]


# --- Search Service ---


async def get_search_service_v2_external(
    search_repository: SearchRepositoryV2ExternalDep,
    entity_repository: EntityRepositoryV2ExternalDep,
    file_service: FileServiceV2ExternalDep,
    session_maker: SessionMakerDep,
) -> SearchService:
    """Create SearchService for v2 API (uses external_id)."""
    return SearchService(search_repository, entity_repository, file_service, session_maker)


SearchServiceV2ExternalDep = Annotated[SearchService, Depends(get_search_service_v2_external)]


# --- Note Content Reads ---


async def get_note_content_query_service(
    session_maker: SessionMakerDep,
) -> NoteContentQueryService:
    """Create the runtime note-content read facade for API routes."""
    return NoteContentQueryService(session_maker=session_maker)


NoteContentQueryServiceDep = Annotated[
    NoteContentQueryService, Depends(get_note_content_query_service)
]


# --- Directory Delete Runtime ---


async def get_directory_delete_service(
    session_maker: SessionMakerDep,
    file_service: FileServiceV2ExternalDep,
    entity_repository: EntityRepositoryV2ExternalDep,
    search_service: SearchServiceV2ExternalDep,
) -> DirectoryDeleteService:
    """Create the route-level directory-delete service for the local runtime."""
    return DirectoryDeleteService(
        session_maker=session_maker,
        runtime=DirectoryDeleteRuntime(
            store=RepositoryDirectoryDeleteAcceptanceStore(
                external_vector_cleaner=search_service.repository
            ),
            file_delete_enqueuer=LocalDirectoryFileDeleteEnqueuer(file_service=file_service),
            check_file_locks=partial(check_local_directory_file_locks, file_service),
            relation_cleanup_refresher=LocalDirectoryDeleteRelationCleanupRefresher(
                session_maker=session_maker,
                entity_repository=entity_repository,
                search_service=search_service,
            ),
            deleted_text_purger=search_service,
        ),
    )


DirectoryDeleteServiceDep = Annotated[DirectoryDeleteService, Depends(get_directory_delete_service)]


# --- Link Resolver ---


async def get_link_resolver_v2_external(
    entity_repository: EntityRepositoryV2ExternalDep,
    search_service: SearchServiceV2ExternalDep,
    session_maker: SessionMakerDep,
    app_config: AppConfigDep,
) -> LinkResolver:
    return LinkResolver(
        entity_repository=entity_repository,
        search_service=search_service,
        session_maker=session_maker,
        app_config=app_config,
    )


LinkResolverV2ExternalDep = Annotated[LinkResolver, Depends(get_link_resolver_v2_external)]


# --- Entity Service ---


async def get_entity_service_v2_external(
    entity_repository: EntityRepositoryV2ExternalDep,
    observation_repository: ObservationRepositoryV2ExternalDep,
    relation_repository: RelationRepositoryV2ExternalDep,
    entity_parser: EntityParserV2ExternalDep,
    file_service: FileServiceV2ExternalDep,
    link_resolver: LinkResolverV2ExternalDep,
    search_service: SearchServiceV2ExternalDep,
    session_maker: SessionMakerDep,
    app_config: AppConfigDep,
) -> EntityService:
    """Create EntityService for v2 API (uses external_id)."""
    return EntityService(
        entity_repository=entity_repository,
        observation_repository=observation_repository,
        relation_repository=relation_repository,
        entity_parser=entity_parser,
        file_service=file_service,
        link_resolver=link_resolver,
        session_maker=session_maker,
        search_service=search_service,
        app_config=app_config,
    )


EntityServiceV2ExternalDep = Annotated[EntityService, Depends(get_entity_service_v2_external)]


# --- Context Service ---


async def get_context_service_v2_external(
    search_repository: SearchRepositoryV2ExternalDep,
    entity_repository: EntityRepositoryV2ExternalDep,
    observation_repository: ObservationRepositoryV2ExternalDep,
    link_resolver: LinkResolverV2ExternalDep,
    session_maker: SessionMakerDep,
) -> ContextService:
    """Create ContextService for v2 API (uses external_id)."""
    return ContextService(
        search_repository=search_repository,
        entity_repository=entity_repository,
        observation_repository=observation_repository,
        link_resolver=link_resolver,
        session_maker=session_maker,
    )


ContextServiceV2ExternalDep = Annotated[ContextService, Depends(get_context_service_v2_external)]


# --- File Indexing ---


async def get_index_file_executor_v2_external(
    app_config: AppConfigDep,
    entity_service: EntityServiceV2ExternalDep,
    entity_repository: EntityRepositoryV2ExternalDep,
    observation_repository: ObservationRepositoryV2ExternalDep,
    relation_repository: RelationRepositoryV2ExternalDep,
    search_service: SearchServiceV2ExternalDep,
    file_service: FileServiceV2ExternalDep,
    session_maker: SessionMakerDep,
) -> IndexFileExecutor:
    """Create the event-indexing single-file executor for v2 API routes."""
    project_id = entity_repository.project_id
    if project_id is None:  # pragma: no cover
        raise RuntimeError("Index file executor requires a project-scoped entity repository")

    batch_indexer = BatchIndexer(
        project_id=project_id,
        app_config=app_config,
        entity_service=entity_service,
        entity_repository=entity_repository,
        observation_repository=observation_repository,
        relation_repository=relation_repository,
        search_service=search_service,
        file_writer=StorageIndexFileWriter(storage=file_service),
        session_maker=session_maker,
    )
    return build_local_markdown_file_indexer(
        project_id=project_id,
        file_service=file_service,
        session_maker=session_maker,
        entity_repository=entity_repository,
        batch_indexer=batch_indexer,
        search_service=search_service,
    )


IndexFileExecutorV2ExternalDep = Annotated[
    IndexFileExecutor, Depends(get_index_file_executor_v2_external)
]


# --- Note Content Writes ---


async def get_note_content_mutation_service(
    project_repository: ProjectRepositoryDep,
    entity_repository: EntityRepositoryV2ExternalDep,
    file_service: FileServiceV2ExternalDep,
    file_indexer: IndexFileExecutorV2ExternalDep,
    session_maker: SessionMakerDep,
    app_config: AppConfigDep,
    read_cache: ReadCacheDep,
) -> NoteContentMutationService:
    """Create the local accepted-note mutation facade for API routes."""
    accepted_note_repositories = AcceptedNoteRepositories(
        external_vector_cleaner_factory=lambda project_id: create_search_repository(
            session_maker=session_maker,
            project_id=project_id,
            app_config=app_config,
        )
    )
    return NoteContentMutationService(
        session_maker=session_maker,
        mutation_dependencies=AcceptedNoteMutationDependencies(
            project_repository=project_repository,
            lookup_repositories=accepted_note_repositories,
            preparer_factory=LocalAcceptedNotePreparerFactory(
                session_maker=session_maker,
                app_config=app_config,
            ),
            write_repositories=accepted_note_repositories,
            move_policy=AcceptedNoteMutationMovePolicy(
                update_permalinks_on_move=app_config.update_permalinks_on_move,
            ),
            # Local filesystem is the source of truth: reject a create when the
            # target file already exists on disk but is not yet indexed (#1002
            # review), rather than diverging DB/search from the file.
            verify_storage_absent_on_create=True,
            # The single place the strict-mode setting becomes a policy value:
            # every route, MCP tool and CLI call inherits it from this service.
            checksum_policy=NoteChecksumPolicy(
                require_checksum=app_config.require_note_checksum,
            ),
        ),
        content_freshener=LocalCurrentNoteContentFreshener(
            entity_repository=entity_repository,
            file_service=file_service,
            file_indexer=file_indexer,
            session_maker=session_maker,
        ),
        read_cache=read_cache,
        # A save returns at its commit; its search row, graph and the cached reads they
        # change follow on the note-keyed pool. Tests run them inline, as they do
        # materialization, so they can assert search and graph state synchronously.
        finish_scheduler=InProcessNoteFinishScheduler(
            session_scope=lambda: nullcontext(session_maker),
            workers=app_config.materialization_workers,
            inline=app_config.is_test_env,
        ),
        lock_timeout_seconds=app_config.note_write_lock_timeout_seconds,
        deleted_text_purger=SQLiteDeletedTextPurger(
            session_maker=session_maker,
            app_config=app_config,
        ),
    )


NoteContentMutationServiceDep = Annotated[
    NoteContentMutationService, Depends(get_note_content_mutation_service)
]


async def get_schema_validation_observer() -> SchemaValidationObserver:
    """Provide the no-op validation observer a deployment can override."""
    return SchemaValidationObserver()


SchemaValidationObserverDep = Annotated[
    SchemaValidationObserver, Depends(get_schema_validation_observer)
]


# --- Project Indexing ---


async def get_project_index_runner(
    project_repository: ProjectRepositoryDep,
    session_maker: SessionMakerDep,
    read_cache: ReadCacheDep,
) -> LocalProjectIndexRunner:
    """Create the local project-index runner used by API routes and tasks."""
    return LocalProjectIndexRunner(
        project_repository=project_repository,
        session_maker=session_maker,
        runtime_factory=LocalProjectIndexRuntimeFactory(
            read_cache=read_cache,
            session_maker=session_maker,
        ),
    )


async def get_project_index_observer(
    project_repository: ProjectRepositoryDep,
    session_maker: SessionMakerDep,
) -> LocalProjectIndexRunner:
    """Create the local project-index observer used by status routes."""
    return LocalProjectIndexRunner(
        project_repository=project_repository,
        session_maker=session_maker,
        runtime_factory=LocalProjectIndexRuntimeFactory(session_maker=session_maker),
    )


async def get_project_readiness_service(
    session_maker: SessionMakerDep,
    app_config: AppConfigDep,
) -> ProjectReadinessService:
    """Create the readiness reader that turns an observation into a waitable contract."""
    return ProjectReadinessService(session_maker=session_maker, app_config=app_config)


ProjectIndexRunnerDep = Annotated[ProjectIndexRunner, Depends(get_project_index_runner)]
ProjectIndexObserverDep = Annotated[
    ProjectIndexObserver,
    Depends(get_project_index_observer),
]
ProjectReadinessServiceDep = Annotated[
    ProjectReadinessService,
    Depends(get_project_readiness_service),
]


# --- Background Work Schedulers ---


async def get_entity_vector_sync_scheduler(
    request: Request,
    project_external_id: Annotated[
        str, FastAPIPath(alias="project_id", description="Project external UUID")
    ],
    search_service: SearchServiceV2ExternalDep,
    app_config: AppConfigDep,
    read_cache: ReadCacheDep,
) -> EntityVectorSyncScheduler:
    # Trigger: a test installs a spy on ``app.state``.
    # Why: this mirrors the ``app.state.read_cache_scope_resolver`` host seam, and
    # it is what keeps a test app's ``dependency_overrides`` empty — FastAPI
    # rebuilds every route's Depends graph per request while that table is set.
    # Outcome: the installed scheduler is returned instead of the local one. This
    # is test-only: no deployment sets it, and a cloud host overrides the provider
    # through its own client factory, not through app.state.
    override: EntityVectorSyncScheduler | None = getattr(
        request.app.state, "entity_vector_sync_scheduler_override", None
    )
    if override is not None:
        return override
    return LocalEntityVectorSyncScheduler(
        search_service=search_service,
        project_external_id=project_external_id,
        read_cache=read_cache,
        test_mode=app_config.is_test_env,
    )


async def get_project_index_scheduler(
    project_index_runner: ProjectIndexRunnerDep,
    app_config: AppConfigDep,
) -> ProjectIndexScheduler:
    return LocalProjectIndexScheduler(
        project_index_runner=project_index_runner,
        test_mode=app_config.is_test_env,
    )


async def get_search_reindex_scheduler(
    project_external_id: Annotated[
        str, FastAPIPath(alias="project_id", description="Project external UUID")
    ],
    search_service: SearchServiceV2ExternalDep,
    app_config: AppConfigDep,
    read_cache: ReadCacheDep,
) -> SearchReindexScheduler:
    return LocalSearchReindexScheduler(
        search_service=search_service,
        project_external_id=project_external_id,
        read_cache=read_cache,
        test_mode=app_config.is_test_env,
    )


async def get_relation_resolution_scheduler(
    request: Request,
    project_external_id: Annotated[
        str, FastAPIPath(alias="project_id", description="Project external UUID")
    ],
    session_maker: SessionMakerDep,
    entity_repository: EntityRepositoryV2ExternalDep,
    relation_repository: RelationRepositoryV2ExternalDep,
    search_service: SearchServiceV2ExternalDep,
    app_config: AppConfigDep,
    read_cache: ReadCacheDep,
) -> RelationResolutionScheduler:
    # Trigger: a test installs a spy on ``app.state``.
    # Why: this mirrors the ``app.state.read_cache_scope_resolver`` host seam, and
    # it is what keeps a test app's ``dependency_overrides`` empty — FastAPI
    # rebuilds every route's Depends graph per request while that table is set.
    # Outcome: the installed scheduler is returned instead of the local one. This
    # is test-only: no deployment sets it, and a cloud host overrides the provider
    # through its own client factory, not through app.state.
    override: RelationResolutionScheduler | None = getattr(
        request.app.state, "relation_resolution_scheduler_override", None
    )
    if override is not None:
        return override
    # Build the project-scoped resolution runtime. It owns its own sessions via
    # session_maker, so it is safe to run from a detached background task.
    project_id = entity_repository.project_id
    if project_id is None:
        raise RuntimeError("Relation resolution requires a project-scoped entity repository")
    runtime = RepositoryRelationResolutionRuntime(
        session_maker=session_maker,
        relation_repository=relation_repository,
        entity_repository=entity_repository,
        note_content_repository=NoteContentRepository(project_id=project_id),
        target_resolver=BulkLinkResolver(
            entity_repository=entity_repository,
            app_config=app_config,
        ),
        entity_indexer=search_service,
    )
    return LocalRelationResolutionScheduler(
        relation_runtime=runtime,
        session_maker=session_maker,
        project_external_id=project_external_id,
        read_cache=read_cache,
        test_mode=app_config.is_test_env,
        # The write path embeds notes; sources whose links this pass resolves
        # need their changed relation chunks re-embedded too (#1873).
        vector_sync=search_service,
    )


EntityVectorSyncSchedulerDep = Annotated[
    EntityVectorSyncScheduler,
    Depends(get_entity_vector_sync_scheduler),
]
ProjectIndexSchedulerDep = Annotated[
    ProjectIndexScheduler,
    Depends(get_project_index_scheduler),
]
SearchReindexSchedulerDep = Annotated[
    SearchReindexScheduler,
    Depends(get_search_reindex_scheduler),
]
RelationResolutionSchedulerDep = Annotated[
    RelationResolutionScheduler,
    Depends(get_relation_resolution_scheduler),
]


# --- Note Content Materialization ---
# Defined after the relation-resolution scheduler so the local materializer can
# trigger a relation pass once the deferred index finishes: the router schedules an
# eager pass right after enqueue, but that pass can run before the queued
# index_file inserts the new entity/relation rows, leaving inbound forward
# references unresolved until an unrelated later write.


async def get_note_content_materialization_provider(
    project_external_id: Annotated[
        str, FastAPIPath(alias="project_id", description="Project external UUID")
    ],
    file_service: FileServiceV2ExternalDep,
    file_indexer: IndexFileExecutorV2ExternalDep,
    entity_repository: EntityRepositoryV2ExternalDep,
    search_service: SearchServiceV2ExternalDep,
    session_maker: SessionMakerDep,
    app_config: AppConfigDep,
    relation_resolution_scheduler: RelationResolutionSchedulerDep,
    read_cache: ReadCacheDep,
) -> LocalNoteContentMaterializationProvider:
    """Create the local materializer for accepted-note route writes.

    test_mode keeps materialization inline so tests can assert file/search state
    synchronously; production defers the file write + index off the accept path
    for cloud parity (see LocalNoteContentMaterializationProvider). The provider
    embeds each note after indexing its file, so routes never schedule vector sync
    for accepted note writes (#1732).
    """
    return LocalNoteContentMaterializationProvider(
        session_maker=session_maker,
        file_service=file_service,
        project_external_id=project_external_id,
        read_cache=read_cache,
        file_indexer=file_indexer,
        test_mode=app_config.is_test_env,
        materialization_workers=app_config.materialization_workers,
        relation_resolution_scheduler=relation_resolution_scheduler,
        entity_vector_sync=search_service,
        relation_cleanup_refresher=RepositoryProjectIndexMovedEntitySearchRefresher(
            session_maker=session_maker,
            entity_repository=entity_repository,
            entity_indexer=search_service,
        ),
    )


NoteContentMaterializationProviderDep = Annotated[
    LocalNoteContentMaterializationProvider,
    Depends(get_note_content_materialization_provider),
]


async def get_project_index_command(
    project_index_runner: ProjectIndexRunnerDep,
    project_index_scheduler: ProjectIndexSchedulerDep,
) -> ProjectIndexCommand:
    return LocalProjectIndexCommand(
        project_index_runner=project_index_runner,
        project_index_scheduler=project_index_scheduler,
    )


ProjectIndexCommandDep = Annotated[
    ProjectIndexCommand,
    Depends(get_project_index_command),
]


# --- Project Service ---


async def get_project_service(
    project_repository: ProjectRepositoryDep,
    session_maker: SessionMakerDep,
    app_config: AppConfigDep,
) -> ProjectService:
    """Create ProjectService with repository and a system-level FileService for directory operations."""
    # A system-level FileService for project directory creation (no project-specific base_path needed).
    # ensure_directory() accepts absolute paths and ignores base_path for those, so Path.home() is safe.
    entity_parser = EntityParser(Path.home())
    markdown_processor = MarkdownProcessor(entity_parser, app_config=app_config)
    file_service = FileService(Path.home(), markdown_processor, app_config=app_config)
    return ProjectService(
        repository=project_repository,
        session_maker=session_maker,
        file_service=file_service,
        search_repository_factory=lambda project_id: create_search_repository(
            session_maker=session_maker,
            project_id=project_id,
            app_config=app_config,
        ),
    )


ProjectServiceDep = Annotated[ProjectService, Depends(get_project_service)]


# --- Directory Service ---


async def get_directory_service_v2_external(
    entity_repository: EntityRepositoryV2ExternalDep,
    session_maker: SessionMakerDep,
) -> DirectoryService:
    """Create DirectoryService for v2 API (uses external_id from path)."""
    return DirectoryService(
        entity_repository=entity_repository,
        session_maker=session_maker,
    )


DirectoryServiceV2ExternalDep = Annotated[
    DirectoryService, Depends(get_directory_service_v2_external)
]
