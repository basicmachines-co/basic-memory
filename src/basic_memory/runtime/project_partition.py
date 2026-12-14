"""Portable evidence for one accepted change in a strict project partition."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from basic_memory.runtime.storage import (
    NoteExternalId,
    ProjectExternalId,
    ProjectId,
    RuntimeEntityId,
    RuntimeFilePath,
    RuntimeNoteActorKind,
    RuntimeNoteActorName,
    RuntimeNoteChangeSource,
    RuntimeNoteContentChecksum,
    RuntimeNoteContentVersion,
)

type ProjectPartitionPosition = int

# Journal source for a note change that arrived through storage (a local editor,
# WebDAV, an rclone bisync, a direct upload) and reached the database through the
# index, not through an API write.
ACCEPTED_STORAGE_CHANGE_SOURCE: RuntimeNoteChangeSource = "storage"


class RuntimeProjectNoteOperation(StrEnum):
    """Accepted note operation recorded for project-wide consumers."""

    created = "created"
    updated = "updated"
    moved = "moved"
    deleted = "deleted"


@dataclass(frozen=True, slots=True)
class RuntimeAcceptedProjectNoteChange:
    """Replay-complete accepted note evidence carried to runtime follow-ups."""

    project_id: ProjectId
    project_external_id: ProjectExternalId
    partition_position: ProjectPartitionPosition
    entity_id: RuntimeEntityId
    note_external_id: NoteExternalId
    permalink: str
    title: str
    operation: RuntimeProjectNoteOperation
    file_path: RuntimeFilePath
    accepted_at: datetime
    source: RuntimeNoteChangeSource
    previous_file_path: RuntimeFilePath | None = None
    db_version: RuntimeNoteContentVersion | None = None
    db_checksum: RuntimeNoteContentChecksum | None = None
    actor_user_profile_id: UUID | None = None
    actor_kind: RuntimeNoteActorKind | None = None
    actor_name: RuntimeNoteActorName | None = None
    # The trusted display label of the signed-in person, as stamped into the note's
    # `updated_by` frontmatter. None when nobody signed in, or for a row recorded
    # before the journal kept it.
    author: str | None = None
    note_type: str | None = None

    def __post_init__(self) -> None:
        if self.partition_position <= 0:
            raise ValueError("Accepted project change position must be positive")
        if not self.project_external_id.strip():
            raise ValueError("Accepted project change requires project_external_id")
        if not self.note_external_id.strip():
            raise ValueError("Accepted project change requires note_external_id")
        if not self.permalink.strip():
            raise ValueError("Accepted project change requires permalink")
        if not self.title.strip():
            raise ValueError("Accepted project change requires title")
        if not self.file_path.strip():
            raise ValueError("Accepted project change requires file_path")
        if self.accepted_at.tzinfo is None:
            raise ValueError("Accepted project change accepted_at must be timezone-aware")
        if not self.source.strip():
            raise ValueError("Accepted project change requires source")
        if (self.db_version is None) != (self.db_checksum is None):
            raise ValueError(
                "Accepted project change revision requires both db_version and db_checksum"
            )
        if self.db_version is not None and self.db_version <= 0:
            raise ValueError("Accepted project change db_version must be positive")
        if self.db_checksum is not None and not self.db_checksum.strip():
            raise ValueError("Accepted project change db_checksum must not be empty")
        if self.operation == RuntimeProjectNoteOperation.moved and not self.previous_file_path:
            raise ValueError("Moved accepted project change requires previous_file_path")


class JournalNoteChangeActorFields(Protocol):
    """The actor columns one journal row carries, as runtime evidence or a stored row."""

    @property
    def actor_kind(self) -> RuntimeNoteActorKind | None: ...

    @property
    def actor_name(self) -> RuntimeNoteActorName | None: ...

    @property
    def author(self) -> str | None: ...


def note_change_actor_labels(change: JournalNoteChangeActorFields) -> tuple[str | None, str | None]:
    """The (kind, name) a published change shows for the row's actor.

    The row's own ``actor_kind``/``actor_name`` stay the origin of the write: storage
    object metadata and the materialization job payload are built from them, and only
    the origin vocabulary is allowed there. A signed-in person with no agent or
    connector origin is therefore named only in the published payload, as the ``user``
    kind plus the trusted author label.
    """
    if change.actor_kind is None and change.author is not None:
        return "user", change.author
    return change.actor_kind, change.actor_name
