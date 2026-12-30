"""Deterministic, storage-neutral planning for the Basic Memory Wiki Projector.

The projector keeps an `index.md` and a `log.md` in every folder ("scope") and in the
project root. Each page it writes is saved, indexed and embedded like a user note, so
its write count is its cost (#2193).

Cost of one accepted save to a note `d` folders deep (it has `d + 1` scopes):

| Save                                      | Before         | Now                       |
|-------------------------------------------|----------------|---------------------------|
| Update, same title, first one that day    | `2 * (d + 1)`  | `d + 1` (logs only)       |
| Update, same title, again that day        | `2 * (d + 1)`  | `0`                       |
| Create in an existing folder              | `2 * (d + 1)`  | `d + 2` (logs + 1 index)  |
| Rename the title                          | `2 * (d + 1)`  | `d + 2` (logs + 1 index)  |

A note in `a/b/` has three scopes (`a/b`, `a` and the root): every save used to cost 6
writes, and now costs 0 to 4. Moves, deletes and new folders also rewrite each index
whose listing changes. Two rules make this:

- A page is written only when its content changes. The `generated.at` and
  `source_watermark` stamp alone never causes a rewrite.
- A log keeps one "Updated" entry per note per UTC day (until the note is renamed,
  moved or deleted); see `_log_worthy_changes`.

One run plans every accepted change up to its target position and merges the scopes
those changes affect, so a burst of `N` saves that lands in one run writes each
affected page at most once, not `N` times.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import StrEnum
from hashlib import sha256
import json
from pathlib import PurePosixPath, PureWindowsPath
import re
import unicodedata

import frontmatter
import yaml

from basic_memory.file_utils import sanitize_for_directory
from basic_memory.utils import portable_path_key
from basic_memory.yaml_policy import SimpleYamlHandler
from basic_memory.runtime.note_object_metadata import NOTE_SOURCE_WIKI_PROJECTOR
from basic_memory.runtime.project_partition import (
    ACCEPTED_STORAGE_CHANGE_SOURCE,
    RuntimeProjectNoteOperation,
)
from basic_memory.runtime.storage import RUNTIME_MARKDOWN_FILE_SUFFIXES
from basic_memory.runtime.wiki_projector_identity import (
    RESERVED_WIKI_FILENAMES,
    WIKI_PROFILE,
    WIKI_PROJECTOR_NAME,
)

OKF_VERSION = "0.2"
WIKI_PROJECTOR_VERSION = "wiki/1.0.0"
WIKI_PROJECTOR_SOURCE = NOTE_SOURCE_WIKI_PROJECTOR
WIKI_LOG_ENTRY_LIMIT = 25
# A file write normally lands seconds after its save. One still missing this long after,
# as of the newest accepted change, is stuck, and nothing says when it will land.
STUCK_FILE_WRITE_AFTER = timedelta(hours=1)
WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{number}" for number in range(1, 10)}
    | {f"LPT{number}" for number in range(1, 10)}
)


class WikiProjectionReason(StrEnum):
    """Why a projector run was requested."""

    accepted_note = "accepted_note"
    folder_created = "folder_created"
    project_created = "project_created"
    import_rebuild = "import_rebuild"
    manual_rebuild = "manual_rebuild"


# Wiki logs present the accepted-change journal, so they reuse its operation vocabulary
# instead of maintaining a twin enum that can drift from the journal it renders.
WikiChangeOperation = RuntimeProjectNoteOperation


class WikiProjectionState(StrEnum):
    """User-visible state derived from a projector result or run ledger."""

    current = "current"
    updating = "updating"
    partial = "partial"
    conflicted = "conflicted"
    failed = "failed"


@dataclass(frozen=True, slots=True)
class WikiProjectionRequest:
    """Portable request consumed by local and Cloud projector adapters."""

    project_id: str
    through_partition_position: int
    projector_version: str
    reason: WikiProjectionReason
    requested_scopes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.project_id.strip():
            raise ValueError("Wiki projection requires a project_id")
        if self.through_partition_position < 0:
            raise ValueError("Wiki projection position cannot be negative")
        if self.projector_version != WIKI_PROJECTOR_VERSION:
            raise ValueError(f"Wiki projection requires projector_version {WIKI_PROJECTOR_VERSION}")
        normalized_scopes = tuple(
            sorted({_normalize_scope(scope) for scope in self.requested_scopes})
        )
        object.__setattr__(self, "requested_scopes", normalized_scopes)

    @property
    def is_full_rebuild(self) -> bool:
        return self.reason in {
            WikiProjectionReason.import_rebuild,
            WikiProjectionReason.manual_rebuild,
        }


@dataclass(frozen=True, slots=True)
class WikiSourceNote:
    """One accepted, materialized note visible to a projector snapshot."""

    path: str
    permalink: str
    title: str
    note_type: str
    checksum: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", _normalize_note_path(self.path))
        _validate_canonical_permalink(self.permalink, label=f"Wiki source note {self.path}")
        if not self.title.strip():
            raise ValueError(f"Wiki source note {self.path} requires a title")
        if not self.note_type.strip():
            raise ValueError(f"Wiki source note {self.path} requires a note_type")
        if not self.checksum.strip():
            raise ValueError(f"Wiki source note {self.path} requires a checksum")


@dataclass(frozen=True, slots=True)
class WikiSourceChange:
    """One accepted project-partition change used for materialization-aware logs."""

    partition_position: int
    operation: WikiChangeOperation
    path: str
    permalink: str
    title: str
    accepted_at: datetime
    materialized: bool
    source: str
    previous_path: str | None = None

    def __post_init__(self) -> None:
        if self.partition_position <= 0:
            raise ValueError("Wiki source change position must be positive")
        object.__setattr__(self, "path", _normalize_note_path(self.path))
        _validate_canonical_permalink(self.permalink, label=f"Wiki source change {self.path}")
        if self.previous_path is not None:
            object.__setattr__(self, "previous_path", _normalize_note_path(self.previous_path))
        if not self.title.strip():
            raise ValueError(f"Wiki source change {self.path} requires a title")
        if self.accepted_at.tzinfo is None:
            raise ValueError("Wiki source change accepted_at must be timezone-aware")
        if not self.source.strip():
            raise ValueError("Wiki source change requires a source")


@dataclass(frozen=True, slots=True)
class WikiReservedDocument:
    """Current accepted state for a path reserved to the Wiki Projector."""

    path: str
    checksum: str
    content: bytes
    projector_owned: bool

    def __post_init__(self) -> None:
        normalized_path = _normalize_note_path(self.path)
        if PurePosixPath(normalized_path).name.lower() not in RESERVED_WIKI_FILENAMES:
            raise ValueError(f"Wiki reserved document has non-reserved path: {self.path}")
        if not self.checksum.strip():
            raise ValueError(f"Wiki reserved document {self.path} requires a checksum")
        object.__setattr__(self, "path", normalized_path)


@dataclass(frozen=True, slots=True)
class WikiSkippedSource:
    """Accepted note or history entry whose path the Wiki cannot project portably.

    A folder name can be legal on the user's machine and still not be portable, for
    example `Claude Ideas ` with a trailing space or `Notes: 2024` with a colon. Its
    index.md and log.md could not be written on every sync target, so the note (or the
    history entry that mentions it) is left out and reported, like a scope collision.

    A current note's permalink is still the user's: the planner keeps it reserved so no
    generated index.md or log.md can take the same identity. A history entry and a
    generated page have none.
    """

    path: str
    reason: str
    permalink: str | None = None

    @property
    def message(self) -> str:
        return f"Wiki skipped {self.path}: {self.reason}"


def wiki_source_path_problem(*paths: str | None) -> str | None:
    """Return why the Wiki cannot project a note at these paths, or None when it can.

    Adapters call this before building a WikiSourceNote, WikiSourceChange or
    WikiReservedDocument, so one unportable path becomes a WikiSkippedSource instead
    of an exception that fails every run for the project.
    """
    for path in paths:
        if path is None:
            continue
        try:
            _normalize_note_path(path)
        except ValueError as error:
            return str(error)
    return None


@dataclass(frozen=True, slots=True)
class WikiProjectionSnapshot:
    """Complete deterministic input needed to plan one projector run."""

    project_id: str
    project_name: str
    source_partition_position: int
    current_output_watermark: int
    source_accepted_at: datetime
    notes: tuple[WikiSourceNote, ...]
    changes: tuple[WikiSourceChange, ...]
    reserved_documents: tuple[WikiReservedDocument, ...] = ()
    skipped_sources: tuple[WikiSkippedSource, ...] = ()
    # Reserved index.md/log.md paths that are absent now because the latest journal
    # row for the path deleted them. Adapters read this from their journal: a local
    # file delete is journaled as a storage row, which `changes` leaves out as
    # projector output. Empty means the adapter reports no such deletes.
    deleted_reserved_paths: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        normalized_deleted = tuple(
            sorted({_normalize_note_path(path) for path in self.deleted_reserved_paths})
        )
        if any(
            PurePosixPath(path).name.lower() not in RESERVED_WIKI_FILENAMES
            for path in normalized_deleted
        ):
            raise ValueError("Wiki deleted reserved paths must name index.md or log.md")
        object.__setattr__(self, "deleted_reserved_paths", normalized_deleted)
        if not self.project_id.strip():
            raise ValueError("Wiki projection snapshot requires a project_id")
        if not self.project_name.strip():
            raise ValueError("Wiki projection snapshot requires a project_name")
        if self.source_partition_position < 0:
            raise ValueError("Wiki snapshot source position cannot be negative")
        if self.current_output_watermark < 0:
            raise ValueError("Wiki output watermark cannot be negative")
        if self.source_accepted_at.tzinfo is None:
            raise ValueError("Wiki snapshot source_accepted_at must be timezone-aware")
        _require_unique_paths(self.notes, label="source note")
        _require_unique_paths(
            self.reserved_documents,
            label="reserved document",
            case_sensitive=False,
        )
        positions = [change.partition_position for change in self.changes]
        if len(positions) != len(set(positions)):
            raise ValueError("Wiki source changes require unique partition positions")


@dataclass(frozen=True, slots=True)
class WikiProjectionWrite:
    """Checksum-protected canonical Markdown write planned for an adapter."""

    path: str
    content: bytes
    checksum: str
    expected_checksum: str | None


@dataclass(frozen=True, slots=True)
class WikiProjectionDelete:
    """Checksum-protected removal of a generated page whose folder was removed."""

    path: str
    expected_checksum: str


@dataclass(frozen=True, slots=True)
class WikiProjectionConflict:
    """Reserved path the projector cannot safely claim or replace."""

    path: str
    reason: str


@dataclass(frozen=True, slots=True)
class WikiScopeCollision:
    """Folders whose names differ only by letter case or Unicode normalization.

    Their index.md and log.md would be one file on a case-insensitive filesystem,
    so none of the spellings is projected until the user renames one of them.
    """

    scopes: tuple[str, ...]

    @property
    def message(self) -> str:
        return (
            "Wiki skipped folders whose names differ only by case or Unicode "
            "normalization; rename one so each has its own index: " + ", ".join(self.scopes)
        )


@dataclass(frozen=True, slots=True)
class WikiProjectionResult:
    """Portable outcome recorded by local and Cloud run ledgers."""

    source_watermark: int
    output_watermark: int
    created: int
    updated: int
    unchanged: int
    conflicts: tuple[WikiProjectionConflict, ...]
    warnings: tuple[str, ...]
    pending_materialization: tuple[int, ...]
    scope_collisions: tuple[WikiScopeCollision, ...] = ()
    identity_collisions: tuple[WikiProjectionConflict, ...] = ()
    # Reserved paths where a person's own note is stored. The Wiki leaves the note
    # alone and projects every other page, so these do not make the run conflicted.
    user_documents: tuple[WikiProjectionConflict, ...] = ()
    deleted: int = 0

    @property
    def state(self) -> WikiProjectionState:
        if self.conflicts or self.identity_collisions:
            return WikiProjectionState.conflicted
        if self.pending_materialization:
            return WikiProjectionState.partial
        if self.output_watermark < self.source_watermark:
            return WikiProjectionState.updating
        return WikiProjectionState.current


@dataclass(frozen=True, slots=True)
class WikiProjectionPlan:
    """Pure projection result plus writes for a runtime adapter to execute."""

    request: WikiProjectionRequest
    writes: tuple[WikiProjectionWrite, ...]
    deletes: tuple[WikiProjectionDelete, ...]
    unchanged_paths: tuple[str, ...]
    result: WikiProjectionResult


USER_DOCUMENT_REASON = "a note the Wiki did not write is stored at this reserved path"


def is_projector_document(path: str, content: bytes) -> bool:
    """Whether the index.md or log.md at ``path`` is a page the Wiki Projector wrote.

    The page's own frontmatter stamp decides, not who saved it last: a generated page
    that was synced, copied or re-saved by another writer is still the projector's.
    Non-canonical casing (`Index.md`) is never the projector's: rewriting it portably
    could create a second file on Linux while macOS and Windows replace the first.
    """
    if PurePosixPath(path).name not in RESERVED_WIKI_FILENAMES:
        return False
    try:
        metadata, _ = frontmatter.parse(content.decode("utf-8"), handler=SimpleYamlHandler())
    except (UnicodeDecodeError, yaml.YAMLError):
        return False
    generated = metadata.get("generated")
    basic_memory = metadata.get("bm")
    return (
        isinstance(generated, Mapping)
        and generated.get("by") == WIKI_PROJECTOR_NAME
        and isinstance(basic_memory, Mapping)
        and basic_memory.get("profile") == WIKI_PROFILE
    )


def affected_wiki_scopes(*paths: str | None) -> tuple[str, ...]:
    """Return root and every ancestor directory affected by note paths."""
    scopes = {""}
    for path in paths:
        if path is None:
            continue
        parent = PurePosixPath(_normalize_note_path(path)).parent
        while parent != PurePosixPath("."):
            scopes.add(parent.as_posix())
            parent = parent.parent
    return tuple(sorted(scopes))


def plan_wiki_projection(
    request: WikiProjectionRequest,
    snapshot: WikiProjectionSnapshot,
) -> WikiProjectionPlan:
    """Plan deterministic OKF index/log writes without performing I/O."""
    return _plan_wiki_projection(request, snapshot, created_scopes=())


def plan_wiki_folder_creation(
    request: WikiProjectionRequest,
    snapshot: WikiProjectionSnapshot,
) -> WikiProjectionPlan:
    """Plan a synchronous folder creation against the current accepted snapshot."""
    if request.reason is not WikiProjectionReason.folder_created:
        raise ValueError("Wiki folder creation requires the folder_created reason")
    return _plan_wiki_projection(
        request,
        snapshot,
        created_scopes=request.requested_scopes,
    )


def _plan_wiki_projection(
    request: WikiProjectionRequest,
    snapshot: WikiProjectionSnapshot,
    *,
    created_scopes: tuple[str, ...],
) -> WikiProjectionPlan:
    """Share deterministic planning while keeping folder creation out of queued runs."""
    if request.project_id != snapshot.project_id:
        raise ValueError("Wiki projection request and snapshot project_id differ")
    if request.through_partition_position < snapshot.current_output_watermark:
        raise ValueError("Wiki projection request is older than the current output watermark")
    if request.through_partition_position != snapshot.source_partition_position:
        raise ValueError("Wiki projection requires an exact as-of source snapshot")

    changes = tuple(
        sorted(
            (
                change
                for change in snapshot.changes
                if change.partition_position <= request.through_partition_position
                and not is_projector_change(source=change.source, path=change.path)
            ),
            key=lambda change: change.partition_position,
        )
    )
    unwritten = tuple(
        change
        for change in changes
        if not change.materialized and change.partition_position > snapshot.current_output_watermark
    )
    # Trigger: a save whose file was never written (storage held different bytes, or the
    #   write was interrupted) stays unmaterialized for good.
    # Why: waiting for it held the watermark, so the project's Wiki never updated again
    #   while every later save ran, and paid for, another projection that only waited.
    # Outcome: the run waits for recent writes only. A stuck save is reported and left out
    #   of the logs, which are rendered from the whole journal, so it is listed the next
    #   time its folder's log is written after the file lands.
    newest_accepted_at = max((change.accepted_at for change in changes), default=None)
    stuck = tuple(
        change
        for change in unwritten
        if newest_accepted_at is not None
        and newest_accepted_at - change.accepted_at > STUCK_FILE_WRITE_AFTER
    )
    stuck_positions = {change.partition_position for change in stuck}
    pending = tuple(
        change.partition_position
        for change in unwritten
        if change.partition_position not in stuck_positions
    )
    if pending:
        warning = (
            "Projection deferred until accepted note positions are materialized: "
            + ", ".join(str(position) for position in pending)
        )
        return WikiProjectionPlan(
            request=request,
            writes=(),
            deletes=(),
            unchanged_paths=(),
            result=WikiProjectionResult(
                source_watermark=request.through_partition_position,
                output_watermark=snapshot.current_output_watermark,
                created=0,
                updated=0,
                unchanged=0,
                conflicts=(),
                warnings=(warning, *_skipped_source_warnings(snapshot)),
                pending_materialization=pending,
            ),
        )

    new_changes = tuple(
        change
        for change in changes
        if change.partition_position > snapshot.current_output_watermark
    )
    projector_only_advance = (
        request.reason == WikiProjectionReason.accepted_note
        and not new_changes
        and any(
            is_projector_change(source=change.source, path=change.path)
            and change.partition_position > snapshot.current_output_watermark
            for change in snapshot.changes
        )
    )
    notes = tuple(
        note
        for note in snapshot.notes
        if PurePosixPath(note.path).name.lower() not in RESERVED_WIKI_FILENAMES
    )
    note_by_path = {portable_path_key(note.path): note for note in notes}
    for requested_scope in request.requested_scopes:
        if existing_note := note_by_path.get(portable_path_key(requested_scope)):
            raise ValueError(
                "Wiki projection scope collides with an existing source note path: "
                f"{requested_scope}, {existing_note.path}"
            )
    # Trigger: a person deleted one generated page of a folder that holds nothing else.
    # Why: its generated sibling alone used to prove the folder still existed, so each
    #   run rewrote the deleted page and deleting the pair one at a time never ended (#2345).
    # Outcome: the folder counts as removed. Its leftover generated pages are deleted,
    #   and its parent index is rendered again without the section.
    misplaced = _misplaced_pages(snapshot, notes)
    abandoned_scopes = (
        _abandoned_scopes(snapshot, notes, created_scopes=created_scopes) | misplaced.removable
    )
    live_reserved_documents = tuple(
        document
        for document in snapshot.reserved_documents
        if _parent_scope(document.path) not in abandoned_scopes
    )
    scopes = _projection_scopes(
        request,
        live_reserved_documents,
        notes,
        new_changes,
        created_scopes=created_scopes,
        repair_complete_projection=projector_only_advance,
        abandoned_scopes=abandoned_scopes,
    )
    # The folder a misplaced page belongs to never got its own pages, and a folder that
    # is really in use must have its page rewritten to give up the other's identity.
    # Neither may have a new change to bring it into this run.
    scopes = tuple(sorted({*scopes, *misplaced.rewrite}))
    projector_owned_index_scopes = {
        _parent_scope(document.path)
        for document in live_reserved_documents
        if document.projector_owned and PurePosixPath(document.path).name.casefold() == "index.md"
    }
    retained_scope_ancestors = {
        scope
        for document in live_reserved_documents
        if document.projector_owned and PurePosixPath(document.path).name.casefold() == "index.md"
        for scope in _ancestor_scopes(document.path)
    }
    scopes = tuple(sorted(set(scopes) | (retained_scope_ancestors - projector_owned_index_scopes)))
    all_projection_paths: list[str] = [note.path for note in notes]
    all_projection_paths.extend(document.path for document in snapshot.reserved_documents)
    all_projection_paths.extend(change.path for change in changes)
    all_projection_paths.extend(
        change.previous_path for change in changes if change.previous_path is not None
    )
    reserved_paths_by_permalink = {
        portable_path_key(_reserved_path(scope, filename).removesuffix(".md")): _reserved_path(
            scope, filename
        )
        for scope in _snapshot_scopes(all_projection_paths)
        for filename in RESERVED_WIKI_FILENAMES
    }
    # A current note owns its permalink. Never claim it for a generated page; skip just
    # that output so unrelated scopes can still converge. The journal is not asked: a
    # permalink a note gave up in a move, rename or delete is free, and reserving it
    # blocked the folder's page, and marked every run conflicted, for good.
    source_permalink_keys = {portable_path_key(note.permalink) for note in notes}
    source_permalink_keys.update(
        portable_path_key(permalink)
        for document in snapshot.reserved_documents
        if not document.projector_owned
        and (permalink := _stated_permalink(document.content)) is not None
    )
    source_permalink_keys.update(
        portable_path_key(source.permalink)
        for source in snapshot.skipped_sources
        if source.permalink is not None
    )
    existing_by_path = {
        portable_path_key(document.path): document for document in snapshot.reserved_documents
    }
    # Trigger: a person's own note is stored at a path the Wiki would write
    #   (their `guides/index.md`).
    # Why: the note is theirs, so the Wiki never replaces it. Refusing the whole plan
    #   for it left the project with no Wiki at all, and every later change started
    #   another run that could write nothing.
    # Outcome: only that page is left out, as for an identity collision; every other
    #   page projects and the watermark advances.
    user_document_keys = {
        key for key, document in existing_by_path.items() if not document.projector_owned
    }
    identity_collisions = tuple(
        WikiProjectionConflict(
            path=reserved_paths_by_permalink[key],
            reason="generated document identity belongs to a source note",
        )
        for key in sorted(source_permalink_keys & reserved_paths_by_permalink.keys())
        # The note stored at the path holds that identity itself. It is reported once,
        # as the person's document, and is not also a collision to resolve.
        if portable_path_key(reserved_paths_by_permalink[key]) not in user_document_keys
    )
    skipped_identity_paths = {portable_path_key(conflict.path) for conflict in identity_collisions}
    for scope in (*scopes, *retained_scope_ancestors):
        if existing_note := note_by_path.get(portable_path_key(scope)):
            raise ValueError(
                "Wiki projection scope collides with an existing source note path: "
                f"{scope}, {existing_note.path}"
            )
    note_scopes = _snapshot_scopes(note.path for note in notes)
    scope_collisions = _scope_collisions((*note_scopes, *scopes, *retained_scope_ancestors))
    colliding_scopes = {scope for collision in scope_collisions for scope in collision.scopes}
    # Trigger: two folders differ only by case or Unicode normalization
    #   (`marketing/Teams` and `marketing/teams`).
    # Why: their generated index.md and log.md would be one file on a
    #   case-insensitive sync target, so neither spelling can be projected safely.
    #   Raising here failed every later run and froze the whole project's Wiki (#1787).
    # Outcome: every spelling is left out of this plan and reported on the result;
    #   all other scopes still project and the watermark advances.
    scopes = tuple(scope for scope in scopes if scope not in colliding_scopes)
    projected_scopes = tuple(
        sorted({*note_scopes, *scopes, *retained_scope_ancestors} - colliding_scopes)
    )
    skipped_output_paths = skipped_identity_paths | user_document_keys
    projected_scopes = tuple(
        scope
        for scope in projected_scopes
        if portable_path_key(_reserved_path(scope, "index.md")) not in skipped_output_paths
    )
    # Grouped once for the plan: scanning every note and change again for each scope made
    # planning cost (notes + changes) * scopes.
    notes_by_scope: defaultdict[str, list[WikiSourceNote]] = defaultdict(list)
    for note in notes:
        notes_by_scope[_parent_scope(note.path)].append(note)
    child_scopes_by_scope: defaultdict[str, list[str]] = defaultdict(list)
    for projected_scope in projected_scopes:
        if projected_scope:
            child_scopes_by_scope[_parent_scope(projected_scope)].append(projected_scope)
    log_entries = _newest_log_entries(_log_worthy_changes(changes), scopes)
    rendered: dict[str, bytes] = {}
    for scope in scopes:
        rendered[_reserved_path(scope, "index.md")] = _render_index(
            snapshot=snapshot,
            direct_notes=notes_by_scope[scope],
            # A folder left out of the plan has no index to link to.
            child_scopes=child_scopes_by_scope[scope],
            scope=scope,
            source_watermark=request.through_partition_position,
        )
        rendered[_reserved_path(scope, "log.md")] = _render_log(
            snapshot=snapshot,
            entries=log_entries[scope],
            scope=scope,
            source_watermark=request.through_partition_position,
        )

    user_documents = tuple(
        WikiProjectionConflict(path=path, reason=USER_DOCUMENT_REASON)
        for path in sorted(rendered)
        if portable_path_key(path) in user_document_keys
    )
    rendered = {
        path: content
        for path, content in rendered.items()
        if portable_path_key(path) not in skipped_output_paths
    }
    collision_warnings = (
        tuple(collision.message for collision in scope_collisions)
        + tuple(
            f"Wiki skipped {conflict.path}: {conflict.reason}"
            for conflict in (*identity_collisions, *user_documents)
        )
        + tuple(
            f"Wiki left out the {change.operation.value} entry for {change.path}: "
            "its file has not been written"
            for change in stuck
        )
        + _skipped_source_warnings(snapshot)
    )

    writes: list[WikiProjectionWrite] = []
    unchanged_paths: list[str] = []
    created = 0
    updated = 0
    for path, content in sorted(rendered.items()):
        existing = existing_by_path.get(portable_path_key(path))
        # Every rendered page carries the run's `generated.at` and `source_watermark`,
        # so its bytes change on every run even when nothing it lists changed. Each
        # write is then saved, indexed and embedded like a user note (#2193), so a
        # page is rewritten only when its content changes. Its stamp then records the
        # run that last changed it; the run ledger owns the project's watermark.
        # An unreadable saved page has no meaning to compare, so it is rewritten.
        existing_meaning = (
            _without_projection_metadata(existing.content) if existing is not None else None
        )
        if existing_meaning is not None and existing_meaning == _without_projection_metadata(
            content
        ):
            unchanged_paths.append(path)
            continue
        writes.append(
            WikiProjectionWrite(
                path=path,
                content=content,
                checksum=sha256(content).hexdigest(),
                expected_checksum=existing.checksum if existing is not None else None,
            )
        )
        if existing is None:
            created += 1
        else:
            updated += 1

    # Only the projector's own pages are ever deleted: a page a person wrote keeps
    # its folder alive, so it never belongs to an abandoned scope.
    deletes = tuple(
        WikiProjectionDelete(path=document.path, expected_checksum=document.checksum)
        for document in sorted(snapshot.reserved_documents, key=lambda document: document.path)
        if _parent_scope(document.path) in abandoned_scopes
    )

    return WikiProjectionPlan(
        request=request,
        writes=tuple(writes),
        deletes=deletes,
        unchanged_paths=tuple(unchanged_paths),
        result=WikiProjectionResult(
            source_watermark=request.through_partition_position,
            output_watermark=request.through_partition_position,
            created=created,
            updated=updated,
            unchanged=len(unchanged_paths),
            conflicts=(),
            warnings=collision_warnings,
            pending_materialization=(),
            scope_collisions=scope_collisions,
            identity_collisions=identity_collisions,
            user_documents=user_documents,
            deleted=len(deletes),
        ),
    )


def _abandoned_scopes(
    snapshot: WikiProjectionSnapshot,
    notes: tuple[WikiSourceNote, ...],
    *,
    created_scopes: tuple[str, ...],
) -> frozenset[str]:
    """Return folders a person removed by deleting one of their generated pages.

    A folder is removed only when nothing of its own is left: no note anywhere under
    it (an unportable one included), no page a person wrote, and no subfolder. Any of
    those keeps the folder alive, and the deleted page is written again as before. The
    project root is never removed, and a folder being created in this plan always lives.
    """
    created = {
        scope for created_scope in created_scopes for scope in _scope_and_ancestors(created_scope)
    }
    candidates = {_parent_scope(path) for path in snapshot.deleted_reserved_paths} - {""} - created
    occupied_paths = [note.path for note in notes]
    occupied_paths.extend(source.path for source in snapshot.skipped_sources)
    return frozenset(
        scope
        for scope in candidates
        if not any(_is_descendant(path, scope) for path in occupied_paths)
        and not any(
            _is_descendant(document.path, scope)
            and (_parent_scope(document.path) != scope or not document.projector_owned)
            for document in snapshot.reserved_documents
        )
    )


@dataclass(frozen=True, slots=True)
class _MisplacedPages:
    """Folders involved in generated pages that were saved in the wrong folder."""

    # Folders that hold nothing but misplaced pages.
    removable: frozenset[str] = frozenset()
    # Folders whose own pages must be rendered in this run.
    rewrite: frozenset[str] = frozenset()


def _misplaced_pages(
    snapshot: WikiProjectionSnapshot,
    notes: tuple[WikiSourceNote, ...],
) -> _MisplacedPages:
    """Find generated pages an earlier version saved under a sanitized folder name.

    Hosted writes used to drop characters such as `&` from the folder, so the pages of
    `R & D` were saved in a folder `R  D` that nobody made. Such a page states the
    permalink of the folder it was rendered for (`R & D/index`) and sits at that
    folder's sanitized name. While it keeps that permalink, the real page is given a
    suffixed one and differs from its render on every run.
    """
    intended_by_sanitized: dict[str, set[str]] = {}
    for scope in _snapshot_scopes(note.path for note in notes):
        if (sanitized := sanitize_for_directory(scope)) != scope:
            intended_by_sanitized.setdefault(sanitized, set()).add(scope)
    # Reading a page's permalink parses its frontmatter, so only pages in a folder that
    # is some live folder's sanitized name are read.
    misplaced: dict[str, set[str]] = {}
    for document in snapshot.reserved_documents:
        folder = _parent_scope(document.path)
        intended = intended_by_sanitized.get(folder)
        if intended is None or not document.projector_owned:
            continue
        permalink = _stated_permalink(document.content)
        if permalink is not None and _parent_scope(permalink) in intended:
            misplaced.setdefault(folder, set()).add(_parent_scope(permalink))
    if not misplaced:
        return _MisplacedPages()

    occupied_paths = [note.path for note in notes]
    occupied_paths.extend(source.path for source in snapshot.skipped_sources)
    removable = frozenset(
        folder
        for folder in misplaced
        if not any(_is_descendant(path, folder) for path in occupied_paths)
        and all(
            document.projector_owned and _parent_scope(document.path) in misplaced
            for document in snapshot.reserved_documents
            if _is_descendant(document.path, folder)
        )
    )
    intended_folders = {scope for scopes in misplaced.values() for scope in scopes}
    return _MisplacedPages(
        removable=removable,
        rewrite=frozenset(intended_folders | (misplaced.keys() - removable)),
    )


def _stated_permalink(content: bytes) -> str | None:
    """Return the permalink a page's own frontmatter states, or None without one."""
    meaning = _without_projection_metadata(content)
    if meaning is None:
        return None
    permalink = meaning[0].get("permalink")
    return permalink if isinstance(permalink, str) and permalink else None


def _scope_and_ancestors(scope: str) -> tuple[str, ...]:
    path = PurePosixPath(scope)
    scopes: list[str] = []
    while path != PurePosixPath("."):
        scopes.append(path.as_posix())
        path = path.parent
    return tuple(scopes)


def _projection_scopes(
    request: WikiProjectionRequest,
    reserved_documents: tuple[WikiReservedDocument, ...],
    notes: tuple[WikiSourceNote, ...],
    new_changes: tuple[WikiSourceChange, ...],
    *,
    created_scopes: tuple[str, ...],
    repair_complete_projection: bool,
    abandoned_scopes: frozenset[str],
) -> tuple[str, ...]:
    current_paths = [note.path for note in notes]
    current_paths.extend(document.path for document in reserved_documents)
    current_scopes = set(_snapshot_scopes(current_paths))
    if request.is_full_rebuild or repair_complete_projection:
        # Historical changes feed logs, but only current notes and reserved documents prove
        # that a directory still exists. Otherwise a rebuild after a directory delete would
        # recreate that directory's projector-owned index and log.
        return tuple(sorted(current_scopes))
    paths = [change.path for change in new_changes]
    paths.extend(change.previous_path for change in new_changes if change.previous_path is not None)
    scopes = set(_snapshot_scopes(paths))
    # A removed folder's parents still list it until they are rendered again, and the
    # delete that removed it may be journaled where `new_changes` cannot see it. The
    # root is already in `scopes`; this adds the folders in between.
    for abandoned_scope in abandoned_scopes:
        scopes.update(_scope_and_ancestors(abandoned_scope)[1:])
    for requested_scope in request.requested_scopes:
        scope = PurePosixPath(requested_scope)
        while scope != PurePosixPath("."):
            scopes.add(scope.as_posix())
            scope = scope.parent
    # A missing scope may only be established by the synchronous folder-creation
    # planner. Durable queued requests carry no folder-lifetime proof, so replaying
    # one after deletion cannot resurrect its reserved documents.
    for created_scope in created_scopes:
        scope = PurePosixPath(created_scope)
        while scope != PurePosixPath("."):
            current_scopes.add(scope.as_posix())
            scope = scope.parent
    return tuple(sorted(scopes & current_scopes))


def _skipped_source_warnings(snapshot: WikiProjectionSnapshot) -> tuple[str, ...]:
    # A note and the history entries that mention it share one path, so one
    # unportable folder is reported once per path, not once per entry.
    by_path = {source.path: source for source in snapshot.skipped_sources}
    return tuple(by_path[path].message for path in sorted(by_path))


def _scope_collisions(scopes: Iterable[str]) -> tuple[WikiScopeCollision, ...]:
    """Group distinct scope spellings that share one portable path."""
    spellings_by_portable_path: dict[str, set[str]] = {}
    for scope in scopes:
        spellings_by_portable_path.setdefault(portable_path_key(scope), set()).add(scope)
    return tuple(
        WikiScopeCollision(scopes=tuple(sorted(spellings)))
        for _portable_path, spellings in sorted(spellings_by_portable_path.items())
        if len(spellings) > 1
    )


type ProjectionPageMeaning = tuple[dict[str, object], str]


def _without_projection_metadata(content: bytes) -> ProjectionPageMeaning | None:
    """Return a page's frontmatter and body without the run stamp, or None if unreadable.

    Compares meaning, not bytes. A hosted project saves each page as an accepted note,
    and that write re-serializes the frontmatter (key order, quoting). A byte compare
    then never matched, so every run rewrote every page it rendered (cloud #3640).
    """
    try:
        metadata, body = frontmatter.parse(content.decode("utf-8"), handler=SimpleYamlHandler())
    except (UnicodeDecodeError, yaml.YAMLError):
        return None
    generated = metadata.get("generated")
    if isinstance(generated, Mapping):
        metadata["generated"] = {key: value for key, value in generated.items() if key != "at"}
    basic_memory = metadata.get("bm")
    if isinstance(basic_memory, Mapping):
        metadata["bm"] = {
            key: value for key, value in basic_memory.items() if key != "source_watermark"
        }
    return metadata, body


def _render_index(
    *,
    snapshot: WikiProjectionSnapshot,
    direct_notes: Iterable[WikiSourceNote],
    child_scopes: Iterable[str],
    scope: str,
    source_watermark: int,
) -> bytes:
    direct_notes = sorted(
        direct_notes,
        key=lambda note: (
            note.title.casefold(),
            note.path.casefold(),
            note.title,
            note.path,
        ),
    )
    child_scopes = sorted(child_scopes)
    title = snapshot.project_name if not scope else _display_name(PurePosixPath(scope).name)
    body: list[str] = [f"# {_escape_generated_markdown_text(title)}", ""]
    if child_scopes:
        body.extend(["## Sections", ""])
        body.extend(
            "- "
            f"[[{child_scope}/index|"
            f"{_escape_generated_markdown_text(_display_name(PurePosixPath(child_scope).name))}]]"
            for child_scope in child_scopes
        )
        body.append("")
    if direct_notes:
        body.extend(["## Notes", ""])
        body.extend(
            f"- [[{note.permalink}|{_escape_generated_markdown_text(note.title)}]]"
            for note in direct_notes
        )
        body.append("")
    if not child_scopes and not direct_notes:
        body.extend(["No concepts have been projected into this scope yet.", ""])
    return _render_document(
        note_type="Index",
        title=title,
        permalink=_reserved_path(scope, "index.md").removesuffix(".md"),
        source_watermark=source_watermark,
        generated_at=snapshot.source_accepted_at,
        body="\n".join(body),
        include_okf_version=not scope,
        # An index body is only wikilinks to the notes and sections it lists,
        # so those links should become relations in the graph.
        parse_semantics=True,
    )


def repeats_log_entry(change: WikiSourceChange, newest: WikiSourceChange | None) -> bool:
    """Whether a change adds nothing to the Wiki after the note's newest log entry.

    True for a materialized update that follows the note's own "Updated" entry on the same
    UTC day, with the same path and title. No index or log reads differently for it. A
    host uses this to settle a run of such changes without loading the project.
    """
    return (
        change.materialized
        and change.operation is WikiChangeOperation.updated
        and newest is not None
        and newest.operation is WikiChangeOperation.updated
        and newest.path == change.path
        and newest.title == change.title
        and _utc_date(newest.accepted_at) == _utc_date(change.accepted_at)
    )


def _log_worthy_changes(changes: tuple[WikiSourceChange, ...]) -> tuple[WikiSourceChange, ...]:
    """Drop updates that would repeat the note's newest log entry for the same UTC day.

    Agents often append to the same note many times a day. Logging each append put a
    new line, and so a rewrite, into the log of the note's folder and every folder
    above it. An update that follows the note's own "Updated" entry on the same UTC
    day, with the same path and title, adds nothing a reader can use, so that entry
    stands for all of them and the logs stay byte-identical. A create, rename, move,
    delete or a new day starts a new entry.
    """
    latest_entry_by_permalink: dict[str, WikiSourceChange] = {}
    worthy: list[WikiSourceChange] = []
    for change in sorted(changes, key=lambda change: change.partition_position):
        if not change.materialized:
            worthy.append(change)
            continue
        if repeats_log_entry(change, latest_entry_by_permalink.get(change.permalink)):
            continue
        latest_entry_by_permalink[change.permalink] = change
        worthy.append(change)
    return tuple(worthy)


def _newest_log_entries(
    changes: tuple[WikiSourceChange, ...], scopes: Iterable[str]
) -> dict[str, list[WikiSourceChange]]:
    """Return the newest materialized changes in or below each scope, newest first."""
    entries: dict[str, list[WikiSourceChange]] = {scope: [] for scope in scopes}
    unfilled = set(entries)
    for change in sorted(changes, key=lambda change: change.partition_position, reverse=True):
        if not unfilled:
            break
        if not change.materialized:
            continue
        touched = {change.path, *_ancestor_scopes(change.path)}
        if change.previous_path is not None:
            touched.update((change.previous_path, *_ancestor_scopes(change.previous_path)))
        for scope in touched & unfilled:
            entries[scope].append(change)
            if len(entries[scope]) == WIKI_LOG_ENTRY_LIMIT:
                unfilled.remove(scope)
    return entries


def _render_log(
    *,
    snapshot: WikiProjectionSnapshot,
    entries: list[WikiSourceChange],
    scope: str,
    source_watermark: int,
) -> bytes:
    title = (
        f"{snapshot.project_name} log"
        if not scope
        else f"{_display_name(PurePosixPath(scope).name)} log"
    )
    body: list[str] = [f"# {_escape_generated_markdown_text(title)}", ""]
    if entries:
        body.extend(_render_log_entry(change) for change in entries)
        body.append("")
    else:
        body.extend(["No accepted materialized changes have been recorded yet.", ""])
    return _render_document(
        note_type="Log",
        title=title,
        permalink=_reserved_path(scope, "log.md").removesuffix(".md"),
        source_watermark=source_watermark,
        generated_at=snapshot.source_accepted_at,
        body="\n".join(body),
        include_okf_version=False,
        # A log links to changed notes, including deleted ones; it must stay
        # graph-silent so history never shows up as relations.
        parse_semantics=False,
    )


def _render_log_entry(change: WikiSourceChange) -> str:
    timestamp = _isoformat_utc(change.accepted_at)
    title = _escape_generated_markdown_text(change.title)
    current_note = f"[[{change.permalink}|{title}]]"
    match change.operation:
        case WikiChangeOperation.created:
            description = f"Created {current_note}"
        case WikiChangeOperation.updated:
            description = f"Updated {current_note}"
        case WikiChangeOperation.moved:
            if change.previous_path is None:
                raise ValueError("Moved Wiki change requires previous_path")
            description = f"Moved {_render_path_text(change.previous_path)} to {current_note}"
        case WikiChangeOperation.deleted:
            description = f"Deleted {_render_path_text(change.path)}"
    return f"- {timestamp} — {description}"


def _render_path_text(path: str) -> str:
    """Render an accepted location literally, including embedded backticks."""
    longest_run = max((len(run) for run in re.findall(r"`+", path)), default=0)
    delimiter = "`" * (longest_run + 1)
    # Padding keeps source backticks separate from the enclosing delimiter;
    # CommonMark removes these surrounding spaces from the rendered code span.
    return f"{delimiter} {path} {delimiter}" if longest_run else f"`{path}`"


def _render_document(
    *,
    note_type: str,
    title: str,
    permalink: str,
    source_watermark: int,
    generated_at: datetime,
    body: str,
    include_okf_version: bool,
    parse_semantics: bool,
) -> bytes:
    frontmatter = ["---", f"type: {note_type}"]
    if not parse_semantics:
        frontmatter.append("bm_parse_semantics: false")
    frontmatter.append(f"permalink: {json.dumps(permalink, ensure_ascii=False)}")
    if include_okf_version:
        frontmatter.append(f'okf_version: "{OKF_VERSION}"')
    frontmatter.extend(
        [
            f"title: {json.dumps(title, ensure_ascii=False)}",
            "generated:",
            f"  by: {WIKI_PROJECTOR_NAME}",
            f"  at: {json.dumps(_isoformat_utc(generated_at))}",
            "bm:",
            f"  profile: {WIKI_PROFILE}",
            f'  source_watermark: "{source_watermark}"',
            "---",
            body,
        ]
    )
    return ("\n".join(frontmatter).rstrip() + "\n").encode("utf-8")


def is_projector_change(*, source: str, path: str) -> bool:
    """Return whether a journal row records a generated index.md or log.md, not a source note.

    Cloud publishes generated documents through the accepted write path under the
    projector's own source. A local rebuild writes them straight into the project
    folder and indexes them, so they come back as storage changes. Counting either
    as a source change would put the projector's output into its own input: each
    rebuild would journal new rows and change the next plan. A reserved file that a
    person wrote stays covered, because reserved documents come from the file scan.

    Every reader that separates note history from generated output uses this one
    rule: the planner here, the local Wiki snapshot, and the OKF export's log.
    """
    return (
        source in (WIKI_PROJECTOR_SOURCE, ACCEPTED_STORAGE_CHANGE_SOURCE)
        and PurePosixPath(path).name.lower() in RESERVED_WIKI_FILENAMES
    )


def _normalize_note_path(path: str) -> str:
    normalized = _normalize_relative_path(path)
    if (
        not normalized
        or PurePosixPath(normalized).suffix.lower() not in RUNTIME_MARKDOWN_FILE_SUFFIXES
    ):
        raise ValueError(f"Wiki note path must be project-relative Markdown: {path}")
    # The adapter supplies accepted metadata and canonical link identities. The
    # source basename is only a location: it is never a generated filename or a
    # wikilink target. Only its parent becomes an index/log output scope.
    if any(unicodedata.category(character) == "Cc" for character in normalized):
        raise ValueError(f"Wiki note path contains a control character: {path}")
    _normalize_scope(_parent_scope(normalized))
    return normalized


def wiki_source_permalink_problem(permalink: str) -> str | None:
    """Let snapshot readers report a bad link without rejecting the entire project."""
    if not permalink.strip() or permalink != permalink.strip():
        return "requires a canonical permalink"
    if "::" in permalink or any(character in permalink for character in "\r\n[]|`<>"):
        return "has an unsafe canonical permalink"
    return None


def _validate_canonical_permalink(permalink: str, *, label: str) -> None:
    if problem := wiki_source_permalink_problem(permalink):
        raise ValueError(f"{label} {problem}")


def _normalize_scope(scope: str) -> str:
    normalized = _normalize_relative_path(scope)
    if not normalized:
        return ""
    if "::" in normalized or any(character in normalized for character in "\x00\r\n[]|`<>"):
        raise ValueError(f"Wiki scope contains unsupported Markdown delimiters: {scope}")
    _validate_portable_path_components(normalized, path_kind="scope", source=scope)
    _reject_reserved_wiki_directory_components(
        PurePosixPath(normalized).parts,
        path_kind="scope",
        source=scope,
    )
    return normalized


def _reject_reserved_wiki_directory_components(
    components: tuple[str, ...],
    *,
    path_kind: str,
    source: str,
) -> None:
    if any(component.casefold() in RESERVED_WIKI_FILENAMES for component in components):
        raise ValueError(f"Wiki {path_kind} contains a reserved Wiki directory name: {source}")


def _validate_portable_path_components(
    normalized: str,
    *,
    path_kind: str,
    source: str,
) -> None:
    for component in PurePosixPath(normalized).parts:
        if any(unicodedata.category(character) == "Cc" for character in component):
            raise ValueError(f"Wiki {path_kind} contains a control character: {source}")
        if any(character in component for character in ':"?*'):
            raise ValueError(f"Wiki {path_kind} contains a Windows-invalid character: {source}")
        if component.endswith((".", " ")):
            raise ValueError(f"Wiki {path_kind} contains a non-portable path component: {source}")
        stem = component.split(".", 1)[0].upper()
        if stem in WINDOWS_RESERVED_NAMES:
            raise ValueError(f"Wiki {path_kind} contains a reserved device name: {source}")


def _normalize_relative_path(path: str) -> str:
    if path != path.strip():
        raise ValueError(f"Wiki path must not contain boundary whitespace: {path}")
    accepted_path = path
    windows_path = PureWindowsPath(accepted_path)
    if accepted_path.startswith(("/", "\\")) or windows_path.drive or windows_path.is_absolute():
        raise ValueError(f"Wiki path must be project-relative and normalized: {path}")
    candidate = accepted_path.replace("\\", "/")
    if not candidate:
        return ""
    if candidate.endswith("/"):
        raise ValueError(f"Wiki path must be project-relative and normalized: {path}")
    parsed = PurePosixPath(candidate)
    if (
        parsed.is_absolute()
        or any(part in {"", ".", ".."} for part in parsed.parts)
        or parsed.as_posix() != candidate
    ):
        raise ValueError(f"Wiki path must be project-relative and normalized: {path}")
    return parsed.as_posix()


def _escape_generated_markdown_text(value: str) -> str:
    """Keep snapshot metadata from changing generated Markdown structure."""
    return value.translate(
        str.maketrans(
            {
                "\r": " ",
                "\n": " ",
                "&": "&amp;",
                "\\": "&#92;",
                "[": "&#91;",
                "]": "&#93;",
                "|": "&#124;",
                "`": "&#96;",
                "<": "&lt;",
                ">": "&gt;",
            }
        )
    )


def _require_unique_paths(
    values: tuple[WikiSourceNote | WikiReservedDocument, ...],
    *,
    label: str,
    case_sensitive: bool = True,
) -> None:
    paths = [value.path for value in values]
    if not case_sensitive:
        paths = [portable_path_key(path) for path in paths]
    if len(paths) != len(set(paths)):
        raise ValueError(f"Wiki projection snapshot has duplicate {label} paths")


def _reserved_path(scope: str, filename: str) -> str:
    return f"{scope}/{filename}" if scope else filename


def _parent_scope(path: str) -> str:
    parent = PurePosixPath(path).parent
    return "" if parent == PurePosixPath(".") else parent.as_posix()


def _is_descendant(path: str, scope: str) -> bool:
    if not scope:
        return True
    return path == scope or path.startswith(f"{scope}/")


def _ancestor_scopes(path: str) -> Iterator[str]:
    """Yield the root scope and each folder above ``path``."""
    yield ""
    end = path.find("/")
    while end != -1:
        yield path[:end]
        end = path.find("/", end + 1)


def _snapshot_scopes(paths: Iterable[str]) -> tuple[str, ...]:
    """Return what `affected_wiki_scopes` does, for paths a snapshot already validated.

    Validating them again for each use was most of a large project's planning time.
    """
    return tuple(sorted({"", *(scope for path in paths for scope in _ancestor_scopes(path))}))


def _display_name(value: str) -> str:
    return value.replace("-", " ").replace("_", " ").strip().title()


def _utc_date(value: datetime) -> date:
    return value.astimezone(timezone.utc).date()


def _isoformat_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
