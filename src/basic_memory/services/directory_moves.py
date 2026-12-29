"""Directory moves through the same accepted-write path as single note moves.

A Markdown note's accepted content lives in note_content, so moving one is an accepted
mutation: the note's path, search row and pending graph publication change in one
transaction, and the runtime materializes the bytes at the new path afterwards. Moving the
stored object directly would leave note_content at the old path, where a later
materialization writes the note back. Regular files (images, PDFs) have no accepted
content, so their stored bytes are the only copy and move directly.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from contextlib import nullcontext
from typing import Protocol

from basic_memory import db
from basic_memory.index.local_project import LocalProjectIndexScan
from basic_memory.models import Entity
from basic_memory.read_cache import ReadCacheInvalidator, invalidate_cache
from basic_memory.runtime.note_content_responses import runtime_note_content_payload_as_dict
from basic_memory.runtime.storage import runtime_content_type_is_markdown
from basic_memory.schemas.response import DirectoryMoveError, DirectoryMoveResult
from basic_memory.services.entity_service import EntityService
from basic_memory.services.exceptions import EntityNotFoundError
from basic_memory.services.note_content_writes import (
    AcceptedNoteChange,
    NoteContentMutationService,
    NoteContentMutationServiceError,
)
from basic_memory.services.search_service import SearchService
from basic_memory.utils import resolve_directory_casing

type MovedEntityFollowups = Callable[[int], None]
# Scans project folders for the files that the index would pick up.
type DirectoryFileScan = Callable[[Sequence[str]], Awaitable[LocalProjectIndexScan]]

NOT_INDEXED_ERROR = (
    "not indexed yet, so it was left in place; move the directory again once it is indexed"
)
UNREADABLE_ERROR = "could not be read, so files in it that are not indexed were left in place"


class AcceptedNoteMaterializer(Protocol):
    """Runtime hand-off that publishes and materializes one accepted note change."""

    async def materialize_write_change(self, accepted: AcceptedNoteChange) -> AcceptedNoteChange:
        """Queue or perform the storage work for an accepted change."""
        ...


async def move_directory(
    *,
    source_directory: str,
    destination_directory: str,
    project_external_id: str,
    note_mutations: NoteContentMutationService,
    materializer: AcceptedNoteMaterializer,
    entity_service: EntityService,
    search_service: SearchService,
    read_cache: ReadCacheInvalidator | None,
    schedule_followups: MovedEntityFollowups,
    schedule_regular_file_vector_sync: MovedEntityFollowups,
    scan_files: DirectoryFileScan | None = None,
) -> DirectoryMoveResult:
    """Move every entity under ``source_directory`` to ``destination_directory``.

    Each entity moves on its own, so one refused move (a destination conflict, say) is
    reported and the rest proceed, as the endpoint has always reported partial moves.
    A file that ``scan_files`` finds in the source but the index does not know yet is
    reported the same way: it has no entity to move, and it stays behind.
    """
    source = source_directory.strip("/")
    async with db.scoped_session(entity_service.session_maker) as session:
        entities = await entity_service.repository.find_by_directory_prefix(session, source)
        # Resolve the destination's casing once, by the same rule an accepted note move
        # applies (#1326), so notes and regular files land in the same folder.
        destination = resolve_directory_casing(
            destination_directory.strip("/"),
            await entity_service.repository.get_distinct_directories(session),
        )

    # Scanned before anything moves: the destination can be inside the source, where a
    # moved file would look like one that was left behind.
    scan_folders = _source_spellings(source, entities)
    unindexed: list[str] = []
    unreadable: tuple[str, ...] = ()
    if scan_files is not None:
        scan = await scan_files(scan_folders)
        indexed = {entity.file_path for entity in entities}
        unindexed = [path for path in scan.file_paths if path not in indexed]
        unreadable = scan.unreadable_directories

    moved_files: list[str] = []
    errors: list[DirectoryMoveError] = []
    for entity in entities:
        # The prefix lookup can match the source in another casing (SQLite LIKE is
        # case-insensitive), so keep the entity's own path below the matched prefix. The
        # project root matches every entity, whose whole path moves under the destination.
        relative_path = entity.file_path[len(source) + 1 :] if source else entity.file_path
        destination_path = f"{destination}/{relative_path}"

        if runtime_content_type_is_markdown(entity):
            try:
                accepted = await note_mutations.move_note(
                    project_external_id=project_external_id,
                    entity_external_id=entity.external_id,
                    destination_path=destination_path,
                    user_profile_id=None,
                    source="api",
                )
            except NoteContentMutationServiceError as error:
                errors.append(DirectoryMoveError(path=entity.file_path, error=str(error)))
                continue
            await materializer.materialize_write_change(accepted)
            # The accepted move can adopt an existing folder's casing, so report where the
            # note now is rather than where it was asked to go.
            moved_path = str(runtime_note_content_payload_as_dict(accepted.payload)["file_path"])
        else:
            try:
                moved_path = (
                    await move_regular_file(
                        file_path=entity.file_path,
                        destination_path=destination_path,
                        project_external_id=project_external_id,
                        entity_service=entity_service,
                        search_service=search_service,
                        read_cache=read_cache,
                    )
                ).file_path
            except (ValueError, EntityNotFoundError) as error:
                errors.append(DirectoryMoveError(path=entity.file_path, error=str(error)))
                continue
            # A moved note is embedded by its materialization; a regular file has none.
            schedule_regular_file_vector_sync(entity.id)

        schedule_followups(entity.id)
        moved_files.append(moved_path)

    # Trigger: a scanned path is not in the index as spelled.
    # Why: on a case-insensitive filesystem it can still be an entity's file, whose casing on
    #     disk changed since it was indexed, and which has just moved.
    # Outcome: only a file that is still in the source is reported.
    if scan_files is not None and unindexed:
        remaining = set((await scan_files(scan_folders)).file_paths)
        unindexed = [path for path in unindexed if path in remaining]

    errors.extend(DirectoryMoveError(path=path, error=NOT_INDEXED_ERROR) for path in unindexed)
    errors.extend(DirectoryMoveError(path=path, error=UNREADABLE_ERROR) for path in unreadable)
    return DirectoryMoveResult(
        total_files=len(entities) + len(unindexed) + len(unreadable),
        successful_moves=len(moved_files),
        failed_moves=len(errors),
        moved_files=moved_files,
        errors=errors,
        destination=destination,
    )


def _source_spellings(source: str, entities: Sequence[Entity]) -> list[str]:
    """The source folder as the entities' paths spell it, then as the caller did.

    The prefix lookup can match the source in another casing. On a case-sensitive filesystem
    each spelling is a folder of its own, and the caller's may not exist.
    """
    return list(dict.fromkeys([*(entity.file_path[: len(source)] for entity in entities), source]))


async def move_regular_file(
    *,
    file_path: str,
    destination_path: str,
    project_external_id: str,
    entity_service: EntityService,
    search_service: SearchService,
    read_cache: ReadCacheInvalidator | None,
) -> Entity:
    """Move one regular file's stored bytes and its index entry."""
    # The move publishes storage and DB state before it returns, so the read-cache
    # generation bump must finish even when the caller is cancelled mid-move.
    invalidation_scope = (
        invalidate_cache(read_cache, project_external_id)
        if read_cache is not None
        else nullcontext()
    )
    async with invalidation_scope:
        moved_entity = await entity_service.move_entity(
            identifier=file_path,
            destination_path=destination_path,
        )
        await search_service.index_entity(moved_entity)
    return moved_entity
