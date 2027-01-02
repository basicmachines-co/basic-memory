"""Local project-wide indexing adapters for the core coordinator."""

from __future__ import annotations

import asyncio
import os
import stat
import unicodedata
from collections.abc import Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, override, Protocol

from loguru import logger
from sqlalchemy import Select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.file_utils import FileError, FileMetadata, compute_checksum
from basic_memory.ignore_utils import load_gitignore_patterns, should_ignore_path
from basic_memory.index.filesystem import local_relative_path_is_filtered
from basic_memory.index.local_dependencies import (
    DefaultLocalIndexProjectDependencyProvider,
    LocalIndexProjectDependencies,
    LocalIndexProjectDependencyProvider,
)
from basic_memory.index.local_moves import LocalProjectIndexMoveContentUpdater
from basic_memory.index.local_runtime import LocalStorageFileMetadataSource
from basic_memory.index.project_indexing import (
    ProjectIndexObservation,
    ProjectIndexRouteRequest,
    ProjectIndexRunner,
    ProjectIndexScheduler,
)
from basic_memory.indexing.change_detector import ChangeDetector
from basic_memory.indexing.embedding_index_planning import (
    DeferredEmbeddingTargetSource,
    EmbeddingBatchVectorSync,
    EmbeddingIndexTarget,
    RepositoryVectorSyncEntitySource,
)
from basic_memory.indexing.file_batch_runner import (
    IndexFileBatchChecker,
    IndexFileBatchContentClassifier,
    IndexFileBatchIndexer,
    IndexFileBatchReadOutcome,
    IndexFileBatchReadResult,
    IndexFileBatchReader,
    read_current_index_files,
    run_index_file_batch,
)
from basic_memory.indexing.file_index_checking import (
    FileIndexChecker,
    RepositoryIndexedFileChecksumSource,
    RepositoryMovedEntitySource,
    RepositoryMoveVacateSource,
)
from basic_memory.repository.note_file_vacate_repository import NoteFileVacateRepository
from basic_memory.indexing.models import (
    IndexFileBatchJobResult,
    IndexFileJobResult,
    IndexFileJobStatus,
    IndexInputFile,
)
from basic_memory.indexing.project_index_coordinator import (
    ProjectIndexBatchEnqueuer,
    ProjectIndexChangeDetector,
    ProjectIndexCoordinatorResult,
    ProjectIndexFanoutFailureRecorder,
    ProjectIndexObservedFileSource,
    ProjectIndexSearchRowRepairer,
    ProjectIndexWorkflowStarter,
    run_project_index_coordinator,
)
from basic_memory.indexing.project_index_maintenance import (
    InvalidatingProjectIndexBatchStore,
    ProjectIndexDeletePathVerifier,
    ProjectIndexMaintenanceRunner,
    ProjectIndexMovedEntitySearchRefresher,
    RepositoryProjectIndexMaintenanceStore,
    RepositoryProjectIndexMovedEntitySearchRefresher,
    StoreProjectIndexMaintenanceRunner,
)
from basic_memory.indexing.relation_resolution import (
    ProjectIndexRelationResolutionContext,
    RelationResolutionRuntime,
    RepositoryRelationResolutionRuntime,
    resolve_project_index_completion_relations,
)
from basic_memory.models import Entity, Project
from basic_memory.read_cache import (
    ReadCacheInvalidator,
    invalidate_cache,
)
from basic_memory.repository import NoteContentRepository
from basic_memory.runtime.jobs import (
    RuntimeIndexFileBatchJobRequest,
    RuntimeJobId,
    RuntimeObservedIndexFile,
    RuntimeProjectIndexJobRequest,
)
from basic_memory.runtime.projects import ProjectRuntimeReference
from basic_memory.runtime.storage import (
    RUNTIME_MARKDOWN_CONTENT_TYPE,
    RuntimeFilePath,
    runtime_file_path_is_markdown_note,
)
from basic_memory.schemas.project_index import ProjectIndexRunResponse
from basic_memory.schemas.v2.project_index import (
    ProjectIndexResponse,
    ProjectIndexStartedResponse,
)
from basic_memory.services import FileService
from basic_memory.services.exceptions import FileOperationError
from basic_memory.services.search_service import SearchRowRepair
from basic_memory.utils import nfc_path

type LocalProjectIndexIgnorePatterns = set[str]

# rsync-style unchanged heuristic: treat a file as unchanged when its on-disk
# size and modification time match the indexed row. The 10ms epsilon absorbs
# float rounding between the stored `entity.mtime` (a `datetime.timestamp()`
# round-trip) and a freshly stat'd `st_mtime`.
_INDEXED_MTIME_MATCH_EPSILON_SECONDS = 0.01


class LocalProjectIndexProjectRepository(Protocol):
    """Project lookup capability needed by local project-index runners."""

    async def get_by_id(self, session: AsyncSession, project_id: int) -> Project | None: ...


@dataclass(frozen=True, slots=True)
class IndexedFileStat:
    """Indexed stat columns used to decide whether an observed file changed."""

    mtime: float | None
    size: int | None
    checksum: str | None


class LocalProjectIndexedFileStatSource(Protocol):
    """Capability that loads indexed mtime/size/checksum rows for a project."""

    async def load_indexed_file_stats(self) -> Mapping[str, IndexedFileStat]: ...


class LocalProjectIndexStatRepository(Protocol):
    """Project-scoped select capability for reading indexed file stat rows."""

    def select(self, *entities: object) -> Select[Any]: ...


@dataclass(frozen=True, slots=True)
class RepositoryLocalProjectIndexedFileStatSource(LocalProjectIndexedFileStatSource):
    """Load indexed mtime/size/checksum rows for the project being observed."""

    session_maker: async_sessionmaker[AsyncSession]
    entity_repository: LocalProjectIndexStatRepository

    @override
    async def load_indexed_file_stats(self) -> dict[str, IndexedFileStat]:
        # Only the three stat columns are projected (not full entities) so this
        # stays a cheap single query even for large projects.
        query = self.entity_repository.select(
            Entity.file_path, Entity.mtime, Entity.size, Entity.checksum
        )
        async with db.scoped_session(self.session_maker) as session:
            rows = (await session.execute(query)).all()
        return {
            str(row.file_path): IndexedFileStat(
                mtime=row.mtime,
                size=row.size,
                checksum=row.checksum,
            )
            for row in rows
        }


@dataclass(frozen=True, slots=True)
class LocalProjectIndexScan:
    """Walk result for one local project scan.

    ``unreadable_directories`` names project-relative directories whose listing
    failed mid-walk; their contents are absent from ``file_paths`` even though
    the files may still exist, so callers must never treat that absence as a
    delete signal.
    """

    file_paths: tuple[str, ...]
    unreadable_directories: tuple[str, ...]


def record_local_project_scan_walk_error(
    error: OSError,
    *,
    project_root: Path,
    unreadable_directories: list[str],
) -> None:
    """Classify one os.walk error raised during a local project scan."""
    # Trigger: the walk error carries no directory attribution.
    # Why: without a directory we cannot carry its indexed rows through the
    # snapshot, so finishing the scan could still plan a mass delete for an
    # unknown subtree.
    # Outcome: fail the whole scan (RuntimeError bypasses the walk loop's
    # partial-snapshot OSError handling); the next scan retries.
    if error.filename is None:
        raise RuntimeError("Local project scan failed without a directory attribution") from error
    # Trigger: the project root itself is unreadable (missing/unmounted).
    # Why: an empty snapshot would make the coordinator treat every indexed
    # entity as deleted.
    # Outcome: re-raise so the scan aborts instead of returning empty.
    if Path(error.filename) == project_root:
        raise error
    unreadable_directory = Path(error.filename).relative_to(project_root).as_posix()
    logger.warning(
        "Recording unreadable directory during project scan",
        path=unreadable_directory,
        error=str(error),
    )
    unreadable_directories.append(unreadable_directory)


def local_project_index_file_paths(
    project_root: Path,
    *,
    ignore_patterns: LocalProjectIndexIgnorePatterns | None = None,
) -> tuple[str, ...]:
    """Return sorted project-relative files eligible for local project indexing."""
    return scan_local_project_index_files(project_root, ignore_patterns=ignore_patterns).file_paths


def scan_local_project_index_files(
    project_root: Path,
    *,
    ignore_patterns: LocalProjectIndexIgnorePatterns | None = None,
    strict: bool = False,
    directory: str = "",
) -> LocalProjectIndexScan:
    """Walk one local project and report eligible files plus unreadable subtrees.

    ``directory`` limits the walk to one folder of the project.
    """
    project_root = project_root.expanduser().resolve()
    scan_root = project_root / directory
    # Trigger: the folder is missing, leaves the project ('../other') or is reached
    #     through a symlink.
    # Why: a scan reads only the project's own files and follows no directory symlink,
    #     but os.walk follows the one it starts at.
    # Outcome: such a folder has no eligible files.
    if directory and (
        not scan_root.is_dir()
        or os.path.normcase(scan_root.resolve()) != os.path.normcase(scan_root)
        or not scan_root.is_relative_to(project_root)
    ):
        return LocalProjectIndexScan(file_paths=(), unreadable_directories=())
    active_ignore_patterns = (
        ignore_patterns if ignore_patterns is not None else load_gitignore_patterns(project_root)
    )
    file_paths: list[str] = []
    unreadable_directories: list[str] = []

    # os.walk lets us prune ignored/hidden directories *before* descending —
    # rglob("*") would stat every file inside node_modules/.venv/.git first — and
    # does not follow symlinked directories (followlinks=False). Symlinked files
    # are skipped explicitly so the batch reader never reads outside the project
    # boundary. This restores the pre-refactor scanner's no-follow + dir-pruning.
    def _scan_error(error: OSError) -> None:
        record_local_project_scan_walk_error(
            error,
            project_root=project_root,
            unreadable_directories=unreadable_directories,
        )

    walker = os.walk(scan_root, followlinks=False, onerror=_scan_error)
    while True:
        try:
            dirpath, dirnames, filenames = next(walker)
        except StopIteration:
            break
        except OSError:
            # The root scan failed (onerror re-raised). Never return an empty,
            # delete-everything snapshot; files discovered before a deeper traversal
            # error are kept.
            if strict or not file_paths:
                raise
            break

        root_path = Path(dirpath)
        # Prune in place so os.walk never descends into ignored/hidden directories.
        dirnames[:] = [
            name
            for name in dirnames
            if not name.startswith(".")
            and not should_ignore_path(root_path / name, project_root, active_ignore_patterns)
        ]

        for name in filenames:
            path = root_path / name
            relative_path = nfc_path(path.relative_to(project_root).as_posix())
            if local_relative_path_is_filtered(relative_path):
                continue
            if should_ignore_path(path, project_root, active_ignore_patterns):
                continue
            try:
                # Export requires every eligible file: lstat propagates errors that
                # pathlib predicates may suppress, without following symlinks.
                if strict:
                    if not stat.S_ISREG(path.lstat().st_mode):
                        continue
                elif path.is_symlink() or not path.is_file():
                    continue
            except OSError:
                if strict:
                    raise
                continue
            file_paths.append(relative_path)

    return LocalProjectIndexScan(
        file_paths=tuple(sorted(file_paths)),
        unreadable_directories=tuple(unreadable_directories),
    )


def scan_local_project_folders(project_root: Path, folders: Sequence[str]) -> LocalProjectIndexScan:
    """Scan several folders of a project, counting two spellings of one folder once."""
    scanned: list[Path] = []
    file_paths: list[str] = []
    unreadable_directories: list[str] = []
    for folder in folders:
        path = project_root / folder
        if not path.is_dir() or any(path.samefile(other) for other in scanned):
            continue
        scanned.append(path)
        scan = scan_local_project_index_files(project_root, directory=folder)
        file_paths.extend(scan.file_paths)
        unreadable_directories.extend(scan.unreadable_directories)
    return LocalProjectIndexScan(
        file_paths=tuple(file_paths),
        unreadable_directories=tuple(unreadable_directories),
    )


@dataclass(frozen=True, slots=True)
class LocalProjectIndexObservedFileSource(ProjectIndexObservedFileSource):
    """Observe local project files as project-index fanout targets."""

    file_service: FileService
    ignore_patterns: LocalProjectIndexIgnorePatterns | None = None
    indexed_stat_source: LocalProjectIndexedFileStatSource | None = None

    @override
    async def list_observed_index_files(self) -> tuple[RuntimeObservedIndexFile, ...]:
        scan = await asyncio.to_thread(
            scan_local_project_index_files,
            self.file_service.base_path,
            ignore_patterns=self.ignore_patterns,
        )
        file_paths = scan.file_paths
        # Trigger: a stat source is wired (local runtime); it is absent in
        # cloud/tests that observe without a database.
        # Why: hashing every file on every startup is O(project bytes) and
        # dominated large-project boot time before the deleted watermark scan.
        # Its scan reused the stored checksum whenever a file's mtime+size
        # matched the indexed row instead of re-reading the whole file.
        # Outcome: unchanged files skip compute_checksum and are classified
        # unchanged by their stored checksum; new/modified/ambiguous files still
        # hash so change detection is unaffected.
        indexed_stats: Mapping[str, IndexedFileStat] = (
            await self.indexed_stat_source.load_indexed_file_stats()
            if self.indexed_stat_source is not None
            else {}
        )
        observed_files: list[RuntimeObservedIndexFile] = []
        for file_path in file_paths:
            try:
                metadata = await self.file_service.get_file_metadata(file_path)
                checksum = self._reuse_indexed_checksum(file_path, metadata, indexed_stats)
                # A confirmed empty index has no changed or moved files to
                # compare. Keep stat metadata, but let the batch reader hash
                # new content when indexing rather than during status.
                if checksum is None and (self.indexed_stat_source is None or indexed_stats):
                    checksum = await self.file_service.compute_checksum(file_path)
            except (OSError, FileError, FileOperationError) as exc:
                # Trigger: a path the walk just listed fails stat/checksum
                # (transient permission or mount error, or deleted mid-scan).
                # Why: dropping it from the observed snapshot makes delete
                # reconciliation treat the file as removed and destroy its
                # entity and search rows even though the file still exists.
                # Outcome: only a confirmed disappearance falls out of the
                # snapshot; anything else is carried through with unknown
                # metadata so the batch planner re-checks it instead.
                if await self._observed_file_confirmed_missing(file_path):
                    continue
                logger.warning(
                    "Carrying unobservable local index file through change detection",
                    path=file_path,
                    error=str(exc),
                )
                observed_files.append(RuntimeObservedIndexFile(path=file_path))
                continue
            observed_files.append(
                RuntimeObservedIndexFile(
                    path=file_path,
                    checksum=checksum,
                    size=metadata.size,
                )
            )

        # Trigger: the walk could not list a directory below the project root,
        # so every file under it is missing from the scan snapshot.
        # Why: delete reconciliation plans all_db_paths - storage_paths; letting
        # an unreadable subtree fall out of the snapshot would destroy the
        # entity/search rows for every indexed file it contains (same hazard as
        # a single unobservable file, carried above). Only the DB-backed stat
        # source can enumerate the affected rows; the bare observed source
        # (no indexed_stat_source) has nothing to carry.
        # Outcome: indexed paths under the unreadable directory re-enter the
        # snapshot with an unknown checksum, classifying as modified — the
        # batch planner re-checks them next pass instead of deleting them.
        for unreadable_directory in scan.unreadable_directories:
            directory_prefix = f"{unreadable_directory}/"
            carried_paths = sorted(
                indexed_path
                for indexed_path in indexed_stats
                if indexed_path.startswith(directory_prefix)
            )
            if not carried_paths:
                continue
            logger.warning(
                "Carrying indexed files under unreadable directory through change detection",
                directory=unreadable_directory,
                file_count=len(carried_paths),
            )
            observed_files.extend(
                RuntimeObservedIndexFile(path=carried_path) for carried_path in carried_paths
            )
        return tuple(observed_files)

    async def _observed_file_confirmed_missing(self, file_path: RuntimeFilePath) -> bool:
        """Return True only when storage positively confirms the file is gone."""
        try:
            return not await self.file_service.exists(file_path)
        except FileOperationError:
            # The existence probe itself failed; assume the file is present so
            # a read error can never escalate into destructive reconciliation.
            return False

    @staticmethod
    def _reuse_indexed_checksum(
        file_path: str,
        metadata: FileMetadata,
        indexed_stats: Mapping[str, IndexedFileStat],
    ) -> str | None:
        """Return the stored checksum when stat proves the file is unchanged.

        Returns None — forcing a fresh hash — whenever the answer is ambiguous:
        no indexed row (a new file, still needed for move detection), a null
        stat column, or a size/mtime mismatch. Only an exact size match plus an
        mtime within the float epsilon reuses the stored checksum, which then
        equals the indexed checksum and lands the file in the unchanged set.
        """
        indexed = indexed_stats.get(file_path)
        if indexed is None:
            return None
        if indexed.checksum is None or indexed.mtime is None or indexed.size is None:
            return None
        if metadata.size != indexed.size:
            return None
        if abs(metadata.modified_at.timestamp() - indexed.mtime) > (
            _INDEXED_MTIME_MATCH_EPSILON_SECONDS
        ):
            return None
        return indexed.checksum


def path_spelled_exactly_on_disk(
    base_path: Path,
    relative_path: str,
    entry_names_by_directory: dict[Path, frozenset[str]],
) -> bool:
    """Return whether every component of ``relative_path`` exists with this exact case.

    On a case-insensitive filesystem (APFS, NTFS) ``stat()`` finds ``case/config.md``
    when only ``case/Config.md`` exists, so a stat alone cannot tell a case-only rename
    from a file that is still present. Directory listings return the stored spelling,
    so each component is matched against its parent's listing. Names are compared in
    NFC because APFS is also normalization-insensitive, and only case is in question.

    ``entry_names_by_directory`` caches listings so a batch lists each directory once.
    A cached listing can only prove presence: a miss is re-listed before it counts,
    because a file created after the directory was listed is live, and confirming it
    deleted would drop its entity and its stable external_id.
    Listing errors propagate to the caller, which owns the absent-or-unknown decision.
    """
    directory = base_path
    for name in Path(relative_path).parts:
        wanted = unicodedata.normalize("NFC", name)
        entry_names = entry_names_by_directory.get(directory)
        if entry_names is None or wanted not in entry_names:
            entry_names = frozenset(
                unicodedata.normalize("NFC", entry) for entry in os.listdir(directory)
            )
            entry_names_by_directory[directory] = entry_names
        if wanted not in entry_names:
            return False
        directory = directory / name
    return True


@dataclass(frozen=True, slots=True)
class LocalProjectIndexDeletePathVerifier(ProjectIndexDeletePathVerifier):
    """Probe the local filesystem before applying scan-planned index deletes."""

    file_service: FileService

    @override
    async def confirm_deleted_paths(self, paths: Sequence[str]) -> frozenset[str]:
        confirmed_paths: set[str] = set()
        entry_names_by_directory: dict[Path, frozenset[str]] = {}
        for path in paths:
            # Trigger: the existence probe itself fails (permission/mount error).
            # Why: without a positive confirmation of absence, deleting would
            # turn a transient storage error into destroyed entity rows.
            # Path.exists() would swallow a PermissionError into False, so the
            # probe stats the file directly: only FileNotFoundError (or a gone
            # parent directory) is a confirmed absence.
            # Outcome: leave the path out of the confirmed set; the next scan
            # reconciles it once the probe works again.
            try:
                (self.file_service.base_path / path).stat()
                # Trigger: stat found a file, possibly under a different case.
                # Why: after a case-only rename the old spelling still stats on a
                #   case-insensitive filesystem, which kept its ghost entity forever
                #   (#1627).
                # Outcome: the old spelling counts as absent and its row is deleted.
                still_absent = not path_spelled_exactly_on_disk(
                    self.file_service.base_path, path, entry_names_by_directory
                )
            except (FileNotFoundError, NotADirectoryError):
                still_absent = True
            except OSError as exc:
                logger.warning(
                    "Skipping planned index delete: existence probe failed",
                    path=path,
                    error=str(exc),
                )
                continue
            if still_absent:
                confirmed_paths.add(path)
        return frozenset(confirmed_paths)


class ProjectIndexCompletionRecorder(Protocol):
    """Capability that durably records a completed project-index pass."""

    async def record_index_completion(self) -> None: ...


@dataclass(frozen=True, slots=True)
class RepositoryProjectIndexCompletionRecorder(ProjectIndexCompletionRecorder):
    """Stamp ``project.last_indexed_at`` once a pass finishes.

    This is the only writer of the marker that lets a caller tell "never
    indexed" from "indexed and idle" (#1414), so it lives on the single
    innermost path every local index run goes through rather than at each
    command that starts one.
    """

    session_maker: async_sessionmaker[AsyncSession]
    project_id: int

    @override
    async def record_index_completion(self) -> None:
        async with db.scoped_session(self.session_maker) as session:
            await session.execute(
                update(Project)
                .where(Project.id == self.project_id)
                .values(last_indexed_at=datetime.now(UTC))
            )


@dataclass(frozen=True, slots=True)
class LocalProjectIndexRuntime:
    """Dependencies for running project-wide local indexing through core fanout."""

    observed_file_source: ProjectIndexObservedFileSource
    change_detector: ProjectIndexChangeDetector
    maintenance_runner: ProjectIndexMaintenanceRunner
    moved_entity_search_refresher: ProjectIndexMovedEntitySearchRefresher
    batch_enqueuer: ProjectIndexBatchEnqueuer
    workflow_starter: ProjectIndexWorkflowStarter | None = None
    fanout_failure_recorder: ProjectIndexFanoutFailureRecorder | None = None
    completion_relation_runtime: RelationResolutionRuntime | None = None
    embedding_vector_sync: EmbeddingBatchVectorSync | None = None
    deferred_embedding_targets: DeferredEmbeddingTargetSource | None = None
    search_row_repairer: ProjectIndexSearchRowRepairer | None = None
    index_completion_recorder: ProjectIndexCompletionRecorder | None = None
    batch_size: int = 100
    batch_max_bytes: int | None = None
    coordinator_job_id: RuntimeJobId | None = None
    read_cache: ReadCacheInvalidator | None = None


LocalProjectIndexObservation = ProjectIndexObservation


class LocalProjectIndexRuntimeProvider(Protocol):
    """Minimal factory shape needed to run a local project-index request."""

    async def runtime_for_project(self, project: Project) -> LocalProjectIndexRuntime: ...


def local_project_embedding_vector_sync(
    dependencies: LocalIndexProjectDependencies,
) -> EmbeddingBatchVectorSync | None:
    """Return the semantic vector sync backend for local indexing."""
    return dependencies.search_service


class SemanticRuntimeProbe(Protocol):
    """Capability that reports whether semantic embedding can run right now."""

    async def semantic_effectively_enabled(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class LocalDeferredEmbeddingTargetSource:
    """List deferred embedding work only when this runtime can embed it."""

    targets: DeferredEmbeddingTargetSource
    semantic_runtime: SemanticRuntimeProbe

    async def list_deferred_embedding_targets(self) -> tuple[EmbeddingIndexTarget, ...]:
        # Trigger: the database carries deferral markers from an install that could
        #   embed, but this Python/SQLite build fell back to keyword-only (#711).
        # Why: resuming those entities would call into vector sync and raise, so a
        #   no-change index pass would fail instead of degrading quietly.
        # Outcome: no deferred targets; the markers wait for a runtime that can embed.
        if not await self.semantic_runtime.semantic_effectively_enabled():
            return ()
        return await self.targets.list_deferred_embedding_targets()


class MissingSearchRowRestorer(Protocol):
    """Search capability that rebuilds projections for entities that have none."""

    async def restore_missing_search_rows(self, *, batch_size: int) -> SearchRowRepair: ...


@dataclass(frozen=True, slots=True)
class LocalSearchRowRepairer:
    """Restore missing search rows and hand the restored entities to vector sync."""

    search_service: MissingSearchRowRestorer
    # Entities repaired per load-and-index step; the runtime passes its file batch size.
    batch_size: int

    async def restore_missing_search_rows(self) -> tuple[EmbeddingIndexTarget, ...]:
        repair = await self.search_service.restore_missing_search_rows(batch_size=self.batch_size)
        # An entity without a checksum has not finished file indexing; the pass
        # that sets its checksum emits its own vector target.
        return tuple(
            EmbeddingIndexTarget(entity_id=entity.entity_id, entity_checksum=entity.checksum)
            for entity in repair.restored
            if entity.checksum is not None
        )


@dataclass(frozen=True, slots=True)
class LocalIndexFileBatchReader(IndexFileBatchReader[IndexInputFile]):
    """Load current local files for the shared index-file batch runner."""

    file_service: FileService

    @override
    async def read_current_files(
        self,
        file_paths: Sequence[str],
        *,
        max_concurrent: int,
    ) -> IndexFileBatchReadResult[IndexInputFile]:
        return await read_current_index_files(
            file_paths,
            reader=self,
            max_concurrent=max_concurrent,
        )

    async def read_current_file(
        self,
        file_path: str,
    ) -> IndexFileBatchReadOutcome[IndexInputFile]:
        try:
            # Trigger: the planned file is not a markdown note (a PDF, image, or other asset).
            # Why: metadata-only indexing needs only the checksum, while reading the whole
            # binary kept every planned file alive at once through the batch gather (#382).
            # Outcome: the checksum streams in 64 KiB chunks and `content` stays None, the
            # shape the batch indexer already accepts for regular files.
            content_type = self.file_service.content_type(file_path)
            if content_type == RUNTIME_MARKDOWN_CONTENT_TYPE and runtime_file_path_is_markdown_note(
                file_path
            ):
                file_bytes = await self.file_service.read_file_bytes(file_path)
                content = file_bytes
                checksum = await compute_checksum(file_bytes)
            else:
                content = None
                checksum = await self.file_service.compute_checksum(file_path)
            file_metadata = await self.file_service.get_file_metadata(file_path)
        except (FileOperationError, FileError) as exc:
            # A vanished file surfaces as a chained FileNotFoundError from either read;
            # anything else is a real failure the batch runner must see.
            if isinstance(exc.__cause__, FileNotFoundError):
                return IndexFileBatchReadOutcome.terminal(
                    IndexFileJobResult(
                        status=IndexFileJobStatus.missing,
                        reason=f"file not found: {file_path}",
                    )
                )
            raise
        except FileNotFoundError:
            return IndexFileBatchReadOutcome.terminal(
                IndexFileJobResult(
                    status=IndexFileJobStatus.missing,
                    reason=f"file not found: {file_path}",
                )
            )

        return IndexFileBatchReadOutcome.loaded(
            IndexInputFile(
                path=file_path,
                size=file_metadata.size,
                checksum=checksum,
                content_type=content_type,
                last_modified=file_metadata.modified_at,
                created_at=file_metadata.created_at,
                content=content,
            )
        )


@dataclass(frozen=True, slots=True)
class LocalProjectIndexBatchEnqueuer(ProjectIndexBatchEnqueuer):
    """Run project-index child batches through the shared batch-index runner."""

    checker: IndexFileBatchChecker
    reader: IndexFileBatchReader[IndexInputFile]
    indexer: IndexFileBatchIndexer[IndexInputFile]
    content_classifier: IndexFileBatchContentClassifier
    read_cache: ReadCacheInvalidator | None = None
    read_max_concurrent: int = 8
    index_max_concurrent: int = 8

    @override
    async def enqueue_index_file_batch(
        self,
        request: RuntimeIndexFileBatchJobRequest,
    ) -> IndexFileBatchJobResult:
        invalidation_scope = (
            invalidate_cache(
                self.read_cache,
                request.project.project_external_id,
            )
            if self.read_cache is not None
            else nullcontext()
        )
        async with invalidation_scope:
            return await run_index_file_batch(
                request,
                checker=self.checker,
                reader=self.reader,
                indexer=self.indexer,
                content_classifier=self.content_classifier,
                read_max_concurrent=self.read_max_concurrent,
                index_max_concurrent=self.index_max_concurrent,
            )


@dataclass(frozen=True, slots=True)
class LocalProjectIndexRuntimeFactory:
    """Build project-wide local indexing runtime dependencies for one project."""

    dependency_provider: LocalIndexProjectDependencyProvider = (
        DefaultLocalIndexProjectDependencyProvider()
    )
    batch_size: int = 100
    read_max_concurrent: int = 8
    index_max_concurrent: int = 8
    read_cache: ReadCacheInvalidator | None = None
    # Trigger: the composition root already serves requests on its own session maker.
    # Why: the runtime must read the database the caller wrote to, not a second engine
    # rebuilt from config (see build_local_index_project_dependencies).
    # Outcome: forwarded to the provider; None keeps the config-derived engine.
    session_maker: async_sessionmaker[AsyncSession] | None = None

    async def dependencies_for_project(self, project: Project) -> LocalIndexProjectDependencies:
        return await self.dependency_provider.dependencies_for_project(
            project,
            session_maker=self.session_maker,
        )

    def runtime_from_dependencies(
        self,
        dependencies: LocalIndexProjectDependencies,
        *,
        project_external_id: str,
    ) -> LocalProjectIndexRuntime:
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
            delete_path_verifier=LocalProjectIndexDeletePathVerifier(
                file_service=dependencies.file_service,
            ),
            # Scan-planned moves guarantee the destination had no DB row at
            # snapshot time, so a replacement row found at apply time is a
            # concurrent creation that must be checksum-verified before deletion.
            verify_replaced_move_targets=True,
        )
        active_maintenance_store = (
            InvalidatingProjectIndexBatchStore(
                move_store=maintenance_store,
                delete_store=maintenance_store,
                read_cache=self.read_cache,
                project_external_id=project_external_id,
            )
            if self.read_cache is not None
            else maintenance_store
        )
        return LocalProjectIndexRuntime(
            observed_file_source=LocalProjectIndexObservedFileSource(
                dependencies.file_service,
                indexed_stat_source=RepositoryLocalProjectIndexedFileStatSource(
                    session_maker=dependencies.session_maker,
                    entity_repository=dependencies.entity_repository,
                ),
            ),
            change_detector=ChangeDetector(
                session_maker=dependencies.session_maker,
                entity_repository=dependencies.entity_repository,
                content_type_provider=dependencies.file_service,
            ),
            maintenance_runner=StoreProjectIndexMaintenanceRunner(
                move_store=active_maintenance_store,
                delete_store=active_maintenance_store,
            ),
            moved_entity_search_refresher=RepositoryProjectIndexMovedEntitySearchRefresher(
                session_maker=dependencies.session_maker,
                entity_repository=dependencies.entity_repository,
                entity_indexer=dependencies.search_service,
            ),
            batch_enqueuer=LocalProjectIndexBatchEnqueuer(
                checker=checker,
                reader=LocalIndexFileBatchReader(dependencies.file_service),
                indexer=dependencies.file_batch_indexer,
                content_classifier=dependencies.file_service,
                read_cache=self.read_cache,
                read_max_concurrent=self.read_max_concurrent,
                index_max_concurrent=self.index_max_concurrent,
            ),
            completion_relation_runtime=RepositoryRelationResolutionRuntime(
                session_maker=dependencies.session_maker,
                relation_repository=dependencies.relation_repository,
                entity_repository=dependencies.entity_repository,
                note_content_repository=NoteContentRepository(project_id=dependencies.project_id),
                target_resolver=dependencies.link_resolver,
                entity_indexer=dependencies.search_service,
            ),
            embedding_vector_sync=local_project_embedding_vector_sync(dependencies),
            deferred_embedding_targets=LocalDeferredEmbeddingTargetSource(
                targets=RepositoryVectorSyncEntitySource(
                    session_maker=dependencies.session_maker,
                    project_id=dependencies.project_id,
                ),
                semantic_runtime=dependencies.search_service,
            ),
            search_row_repairer=LocalSearchRowRepairer(
                dependencies.search_service, batch_size=self.batch_size
            ),
            index_completion_recorder=RepositoryProjectIndexCompletionRecorder(
                session_maker=dependencies.session_maker,
                project_id=dependencies.project_id,
            ),
            batch_size=self.batch_size,
            batch_max_bytes=dependencies.index_batch_max_bytes,
            read_cache=self.read_cache,
        )

    async def runtime_for_project(self, project: Project) -> LocalProjectIndexRuntime:
        return self.runtime_from_dependencies(
            await self.dependencies_for_project(project),
            project_external_id=str(project.external_id),
        )


async def run_local_project_index_for_project(
    project: Project,
    *,
    runtime_factory: LocalProjectIndexRuntimeProvider,
    force_full: bool = False,
    embeddings: bool = True,
) -> ProjectIndexCoordinatorResult:
    """Run local project indexing for one project through the core fanout runtime.

    ``embeddings`` threads the caller's choice into the request so a search-only
    reindex (``bm reindex --search``) does not collect vector targets or call the
    embedding provider; it defaults to True for all other callers.
    """
    return await run_local_project_index(
        RuntimeProjectIndexJobRequest(
            project=ProjectRuntimeReference.from_project(project),
            force_full=force_full,
            embeddings=embeddings,
        ),
        runtime=await runtime_factory.runtime_for_project(project),
    )


@dataclass(frozen=True, slots=True)
class LocalProjectIndexRunner:
    """API/task-facing runner for local project observation and project-wide indexing."""

    project_repository: LocalProjectIndexProjectRepository
    session_maker: async_sessionmaker[AsyncSession]
    runtime_factory: LocalProjectIndexRuntimeFactory = LocalProjectIndexRuntimeFactory()

    async def _get_project(self, project_id: int) -> Project:
        async with db.scoped_session(self.session_maker) as session:
            project = await self.project_repository.get_by_id(session, project_id)
        if project is None:
            raise ValueError(f"Project with ID {project_id} not found")
        return project

    async def observe_project(self, project_id: int) -> LocalProjectIndexObservation:
        project = await self._get_project(project_id)
        dependencies = await self.runtime_factory.dependencies_for_project(project)
        runtime = self.runtime_factory.runtime_from_dependencies(
            dependencies,
            project_external_id=str(project.external_id),
        )
        observed_files = await runtime.observed_file_source.list_observed_index_files()
        return LocalProjectIndexObservation(observed_files=observed_files)

    async def index_project(
        self,
        project_id: int,
        *,
        force_full: bool = False,
    ) -> ProjectIndexCoordinatorResult:
        project = await self._get_project(project_id)
        return await run_local_project_index_for_project(
            project,
            runtime_factory=self.runtime_factory,
            force_full=force_full,
        )


@dataclass(frozen=True, slots=True)
class LocalProjectIndexCommand:
    project_index_runner: ProjectIndexRunner
    project_index_scheduler: ProjectIndexScheduler

    async def index_project(
        self,
        request: ProjectIndexRouteRequest,
    ) -> ProjectIndexResponse:
        if request.run_in_background:
            self.project_index_scheduler.schedule_project_index(
                project_id=request.project_id,
                force_full=request.force_full,
            )
            logger.info(
                f"Filesystem indexing initiated for project: {request.project_name} "
                f"(force_full={request.force_full})"
            )

            return ProjectIndexStartedResponse(
                message=f"Filesystem indexing initiated for project '{request.project_name}'",
            )

        result = await self.project_index_runner.index_project(
            request.project_id,
            force_full=request.force_full,
        )
        logger.info(
            f"Filesystem indexing completed for project: {request.project_name} "
            f"(force_full={request.force_full})"
        )
        return ProjectIndexRunResponse.from_result(result)


async def run_local_project_index(
    request: RuntimeProjectIndexJobRequest,
    *,
    runtime: LocalProjectIndexRuntime,
) -> ProjectIndexCoordinatorResult:
    """Run project-wide local indexing through the storage-neutral coordinator."""
    # The coordinator commits moves, deletes, and file batches incrementally.
    # Invalidate even when a later batch or vector sync raises so already
    # published changes cannot remain behind the previous generation.
    invalidation_scope = (
        invalidate_cache(
            runtime.read_cache,
            request.project.project_external_id,
        )
        if runtime.read_cache is not None
        else nullcontext()
    )
    async with invalidation_scope:
        result = await run_project_index_coordinator(
            request,
            coordinator_job_id=runtime.coordinator_job_id,
            observed_file_source=runtime.observed_file_source,
            change_detector=runtime.change_detector,
            maintenance_runner=runtime.maintenance_runner,
            moved_entity_search_refresher=runtime.moved_entity_search_refresher,
            workflow_starter=runtime.workflow_starter,
            batch_enqueuer=runtime.batch_enqueuer,
            fanout_failure_recorder=runtime.fanout_failure_recorder,
            batch_size=runtime.batch_size,
            batch_max_bytes=runtime.batch_max_bytes,
            embedding_vector_sync=runtime.embedding_vector_sync,
            deferred_embedding_targets=runtime.deferred_embedding_targets,
            search_row_repairer=runtime.search_row_repairer,
        )
    if runtime.completion_relation_runtime is not None:
        # Relation repair can mutate cached entity responses after the first
        # invalidation. Clear any value filled during that window, including
        # when repair commits partial progress before raising.
        relation_invalidation_scope = (
            invalidate_cache(
                runtime.read_cache,
                request.project.project_external_id,
            )
            if runtime.read_cache is not None
            else nullcontext()
        )
        async with relation_invalidation_scope:
            await resolve_project_index_completion_relations(
                ProjectIndexRelationResolutionContext(
                    project_id=request.project.project_id,
                    project_path=request.project.project_path,
                ),
                runtime.completion_relation_runtime,
                # A search-only reindex (``bm reindex --search``) must not build
                # vectors, so it passes no sync backend.
                vector_sync=runtime.embedding_vector_sync if request.embeddings else None,
            )
    # Stamped last, after relation resolution, so the marker means "this project
    # has a complete index" rather than "a scan started". Anything that raises
    # above leaves it unset, and the project keeps reporting NEVER_INDEXED --
    # which is the honest answer for a pass that never finished.
    if runtime.index_completion_recorder is not None:
        await runtime.index_completion_recorder.record_index_completion()
    return result
