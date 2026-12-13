"""Expected outcomes of writing a note at a requested project path."""

from dataclasses import dataclass

from basic_memory.indexing.accepted_note_mutation_runner import (
    AcceptedNoteMutationChange,
    AcceptedNoteMutationRejection,
)
from basic_memory.runtime.note_content_responses import RuntimeNoteContentResponsePayload


@dataclass(frozen=True, slots=True)
class NoteLocation:
    external_id: str
    title: str
    file_path: str
    permalink: str | None


@dataclass(frozen=True, slots=True)
class Created:
    change: AcceptedNoteMutationChange


@dataclass(frozen=True, slots=True)
class Updated:
    change: AcceptedNoteMutationChange


@dataclass(frozen=True, slots=True)
class Unchanged:
    """The path already holds exactly what this write asked for, so nothing was written.

    ``payload`` is the stored note's accepted payload: the same thing a create or an
    update returns, so a repeated write answers with the note that is already there.
    """

    payload: RuntimeNoteContentResponsePayload


@dataclass(frozen=True, slots=True)
class AlreadyExists:
    """A note already owns the requested path and the write did not overwrite it.

    ``note`` is the note found at the path. It is None only when a concurrent create
    refused the path and no note is found there afterward.
    """

    file_path: str
    note: NoteLocation | None = None


@dataclass(frozen=True, slots=True)
class TargetMoved:
    note: NoteLocation


@dataclass(frozen=True, slots=True)
class Locked:
    message: str


@dataclass(frozen=True, slots=True)
class RevisionConflict:
    """The note at the path is no longer the revision the caller expected to replace.

    ``current_db_checksum`` and ``note`` are None when no note owns the path any more.
    """

    file_path: str
    current_db_checksum: str | None
    note: NoteLocation | None = None


@dataclass(frozen=True, slots=True)
class Rejected:
    rejection: AcceptedNoteMutationRejection


type WriteOutcome = (
    Created
    | Updated
    | Unchanged
    | AlreadyExists
    | TargetMoved
    | Locked
    | RevisionConflict
    | Rejected
)
