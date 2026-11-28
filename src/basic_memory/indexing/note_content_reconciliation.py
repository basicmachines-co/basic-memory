"""Pure note-content reconciliation rules shared by indexing runtimes."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Self

from basic_memory.runtime.note_object_metadata import NOTE_SOURCE_WIKI_PROJECTOR

type NoteContentChecksum = str
type NoteContentSource = str
type NoteContentReconciliationStatus = Literal["current", "stale", "deferred"]
type NoteContentWriteStatus = Literal[
    "pending",
    "writing",
    "synced",
    "failed",
    "external_change_detected",
]


@dataclass(frozen=True, slots=True)
class NoteContentReconciliationResult:
    """Whether observed bytes claimed an exact accepted note generation."""

    status: NoteContentReconciliationStatus
    generation: int | None = None

    def __post_init__(self) -> None:
        generation_is_claimed = self.generation is not None
        if generation_is_claimed != (self.status == "current"):
            raise ValueError("Only current note-content reconciliation can claim a generation")

    @classmethod
    def current(cls, generation: int) -> Self:
        """Return a successful claim for one authoritative database generation."""
        if generation < 1:
            raise ValueError("Claimed note-content generation must be positive")
        return cls(status="current", generation=generation)

    @classmethod
    def stale(cls) -> Self:
        """Return an observation superseded by a concurrent accepted write."""
        return cls(status="stale")

    @classmethod
    def deferred(cls) -> Self:
        """Return an observation whose DB/file lineage is not safe to promote."""
        return cls(status="deferred")


@dataclass(frozen=True, slots=True)
class ObservedNoteContent:
    """One observed markdown file version ready to compare against note_content."""

    markdown_content: str
    checksum: NoteContentChecksum
    observed_at: datetime
    source: NoteContentSource


@dataclass(frozen=True, slots=True)
class NoteContentState:
    """Current note_content DB/file version state."""

    db_version: int
    db_checksum: NoteContentChecksum
    file_version: int | None = None
    file_checksum: NoteContentChecksum | None = None
    file_write_status: NoteContentWriteStatus = "synced"
    last_source: NoteContentSource | None = None


@dataclass(frozen=True, slots=True)
class NoteContentReconciliationAnchor:
    """note_content state captured before an observed file is indexed."""

    entity_id: int | None
    state: NoteContentState | None


@dataclass(frozen=True, slots=True)
class AcceptedNoteContentVersion:
    """Accepted DB note-content marker carried by materialization work."""

    db_version: int
    db_checksum: NoteContentChecksum


@dataclass(frozen=True, slots=True)
class AcceptedNoteContentLineage:
    """Where one observed checksum sits in a note's accepted-change history.

    Every accepted note write records its ``db_version`` and ``db_checksum`` in
    ``accepted_project_note_change``. Promotion uses that history to recognise an
    observation that reproduces a version a newer accepted write already replaced.
    """

    newest_accepted_db_version: int | None
    matched_accepted_db_version: int | None

    @property
    def observation_is_superseded(self) -> bool:
        """Whether the observed bytes equal an accepted version a newer one replaced.

        This is the signature of a stale storage read: object storage served an
        older generation of the file, and promoting it would roll the note back.
        An observation that matches the newest accepted version, or matches no
        accepted version at all, is not superseded.
        """
        if self.matched_accepted_db_version is None or self.newest_accepted_db_version is None:
            return False
        return self.matched_accepted_db_version < self.newest_accepted_db_version


@dataclass(frozen=True, slots=True)
class MaterializedNoteContentFile:
    """One file object written from a DB-accepted note_content version."""

    db_version: int
    db_checksum: NoteContentChecksum
    file_checksum: NoteContentChecksum
    file_updated_at: datetime
    attempted_at: datetime


@dataclass(frozen=True, slots=True)
class NoteContentBootstrap:
    """Initial state for a note_content row created from an observed file."""

    markdown_content: str
    db_version: int
    db_checksum: NoteContentChecksum
    file_version: int
    file_checksum: NoteContentChecksum
    file_write_status: NoteContentWriteStatus
    last_source: NoteContentSource
    updated_at: datetime
    file_updated_at: datetime
    last_materialization_error: str | None
    last_materialization_attempt_at: datetime | None


@dataclass(frozen=True, slots=True)
class NoteContentFileSynced:
    """Update when the observed file caught up to the accepted DB content."""

    markdown_content: str
    file_version: int
    file_checksum: NoteContentChecksum
    file_write_status: NoteContentWriteStatus
    file_updated_at: datetime
    last_materialization_error: str | None
    last_materialization_attempt_at: datetime | None


@dataclass(frozen=True, slots=True)
class NoteContentFileObserved:
    """Update when an older materialized file is seen while DB is ahead."""

    file_version: int
    file_checksum: NoteContentChecksum
    file_updated_at: datetime


@dataclass(frozen=True, slots=True)
class NoteContentMaterializedCurrent:
    """Update when a materialized file still matches the latest accepted DB note."""

    file_version: int
    file_checksum: NoteContentChecksum
    file_write_status: NoteContentWriteStatus
    file_updated_at: datetime
    last_materialization_error: str | None
    last_materialization_attempt_at: datetime | None


@dataclass(frozen=True, slots=True)
class NoteContentMaterializedStale:
    """Update when a written file is already behind a newer accepted DB note."""

    file_version: int
    file_checksum: NoteContentChecksum
    file_write_status: NoteContentWriteStatus
    file_updated_at: datetime
    last_materialization_error: str | None
    last_materialization_attempt_at: datetime | None


@dataclass(frozen=True, slots=True)
class NoteContentMaterializationStatusUpdate:
    """Update when current materialization work fails or detects a conflict."""

    file_write_status: NoteContentWriteStatus
    file_checksum: NoteContentChecksum | None
    last_materialization_error: str | None
    last_materialization_attempt_at: datetime


@dataclass(frozen=True, slots=True)
class NoteContentReconciliationDeferred:
    """No-op when an observed file did not start from stable canonical state."""


@dataclass(frozen=True, slots=True)
class NoteContentPromoted:
    """Update when an external file change becomes the newest accepted content."""

    markdown_content: str
    db_version: int
    db_checksum: NoteContentChecksum
    file_version: int
    file_checksum: NoteContentChecksum
    file_write_status: NoteContentWriteStatus
    last_source: NoteContentSource
    updated_at: datetime
    file_updated_at: datetime
    last_materialization_error: str | None
    last_materialization_attempt_at: datetime | None


type ExistingNoteContentReconciliationPlan = (
    NoteContentFileSynced
    | NoteContentFileObserved
    | NoteContentReconciliationDeferred
    | NoteContentPromoted
)
type NoteContentMaterializationPublishPlan = (
    NoteContentMaterializedCurrent | NoteContentMaterializedStale
)
type NoteContentMaterializationStatusPlan = NoteContentMaterializationStatusUpdate | None


def note_content_matches_accepted_version(
    current: NoteContentState,
    accepted: AcceptedNoteContentVersion,
) -> bool:
    """Return whether note_content still describes the accepted DB marker."""
    return current.db_version == accepted.db_version and current.db_checksum == accepted.db_checksum


def bootstrap_note_content_plan(*, observed: ObservedNoteContent) -> NoteContentBootstrap:
    """Seed db_version=1/file_version=1 synced state for a note with no stored content row."""
    return NoteContentBootstrap(
        markdown_content=observed.markdown_content,
        db_version=1,
        db_checksum=observed.checksum,
        file_version=1,
        file_checksum=observed.checksum,
        file_write_status="synced",
        last_source=observed.source,
        updated_at=observed.observed_at,
        file_updated_at=observed.observed_at,
        last_materialization_error=None,
        last_materialization_attempt_at=None,
    )


def projector_note_never_reached_storage(current: NoteContentState) -> bool:
    """Return whether the accepted note is generated projector output not yet in storage.

    Trigger: the wiki projector accepted this note (for example the index.md and
      log.md it seeds into a new project or folder), and no accepted version of the
      note has ever been written to storage (``file_version`` is null).
    Why: the generated note is a placeholder. A client that writes straight to
      storage, such as an upload into a project it has just created, can put the
      user's own file at that path before the queued write runs. That write then
      refuses to overwrite the user's file, the row never reaches synced state, and
      without this rule every observation of the user's file would defer forever.
    Outcome: the observed file may replace the generated note. Once any version has
      reached storage, the ordinary stable-state rule applies again, so a stale
      storage read cannot roll back content that was written.
    """
    return current.last_source == NOTE_SOURCE_WIKI_PROJECTOR and current.file_version is None


def plan_existing_note_content_reconciliation(
    *,
    current: NoteContentState,
    observed: ObservedNoteContent,
) -> ExistingNoteContentReconciliationPlan:
    """Choose the note_content write needed to converge one observed file.

    The same rule must apply everywhere:
    - observed checksum == DB checksum: the file now matches accepted DB content
    - observed checksum == previous file checksum while versions differ: DB stays ahead
    - an unrelated observation can advance DB only from fully synchronized state,
      or over a generated projector note that has never been written to storage
    - otherwise: defer until the accepted DB/file lineage is stable

    A promotion plan is not yet safe to apply: the reconciler must still check it
    against the accepted-change history (``AcceptedNoteContentLineage``) so a
    stale storage read cannot roll the note back to a superseded version.
    """
    if observed.checksum == current.db_checksum:
        return NoteContentFileSynced(
            markdown_content=observed.markdown_content,
            file_version=current.db_version,
            file_checksum=observed.checksum,
            file_write_status="synced",
            file_updated_at=observed.observed_at,
            last_materialization_error=None,
            last_materialization_attempt_at=None,
        )

    if (
        current.file_version is not None
        and current.file_checksum is not None
        and current.file_version != current.db_version
        and observed.checksum == current.file_checksum
    ):
        return NoteContentFileObserved(
            file_version=current.file_version,
            file_checksum=current.file_checksum,
            file_updated_at=observed.observed_at,
        )

    file_state_is_stable = (
        current.file_write_status == "synced"
        and current.file_version == current.db_version
        and current.file_checksum == current.db_checksum
    )
    # Trigger: an earlier observation was refused and recorded as an external change,
    #   with no accepted change waiting to be written (file_version == db_version).
    # Why: storage drifted, but the DB has nothing pending, so a newer storage edit is
    #   still a valid successor of the accepted version. Deferring it would strand every
    #   later sync-client edit behind one refused stale read (#2130).
    # Outcome: such an observation may promote; the rollback guard still refuses bytes
    #   that match a superseded accepted version. Materialization conflicts leave
    #   file_version behind db_version and keep deferring.
    storage_drifted_without_pending_change = (
        current.file_write_status == "external_change_detected"
        and current.file_version == current.db_version
    )
    file_state_is_stable = file_state_is_stable or storage_drifted_without_pending_change
    if not file_state_is_stable and not projector_note_never_reached_storage(current):
        return NoteContentReconciliationDeferred()

    next_version = max(current.db_version, current.file_version or 0) + 1
    return NoteContentPromoted(
        markdown_content=observed.markdown_content,
        db_version=next_version,
        db_checksum=observed.checksum,
        file_version=next_version,
        file_checksum=observed.checksum,
        file_write_status="synced",
        last_source=observed.source,
        updated_at=observed.observed_at,
        file_updated_at=observed.observed_at,
        last_materialization_error=None,
        last_materialization_attempt_at=None,
    )


def plan_note_content_materialization_publish(
    *,
    current: NoteContentState,
    written: MaterializedNoteContentFile,
) -> NoteContentMaterializationPublishPlan:
    """Choose how note_content should record one completed materialization write."""
    payload_is_current = note_content_matches_accepted_version(
        current,
        AcceptedNoteContentVersion(
            db_version=written.db_version,
            db_checksum=written.db_checksum,
        ),
    )
    if payload_is_current:
        return NoteContentMaterializedCurrent(
            file_version=written.db_version,
            file_checksum=written.file_checksum,
            file_write_status="synced",
            file_updated_at=written.file_updated_at,
            last_materialization_error=None,
            last_materialization_attempt_at=written.attempted_at,
        )

    return NoteContentMaterializedStale(
        file_version=written.db_version,
        file_checksum=written.file_checksum,
        file_write_status="pending",
        file_updated_at=written.file_updated_at,
        last_materialization_error=None,
        last_materialization_attempt_at=written.attempted_at,
    )


def plan_note_content_materialization_status(
    *,
    current: NoteContentState,
    accepted: AcceptedNoteContentVersion,
    file_write_status: NoteContentWriteStatus,
    attempted_at: datetime,
    actual_file_checksum: NoteContentChecksum | None = None,
    error_message: str | None = None,
) -> NoteContentMaterializationStatusPlan:
    """Choose whether current materialization status should update note_content."""
    if not note_content_matches_accepted_version(current, accepted):
        return None

    return NoteContentMaterializationStatusUpdate(
        file_write_status=file_write_status,
        file_checksum=actual_file_checksum,
        last_materialization_error=error_message,
        last_materialization_attempt_at=attempted_at,
    )
