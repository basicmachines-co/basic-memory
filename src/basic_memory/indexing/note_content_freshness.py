"""Positive evidence that an unchanged note file needs no reindex before a mutation.

A local note mutation freshens its file state first, so a body edited directly on
disk is indexed before the accepted content is replaced. That freshen is a full
index pass even when nothing changed. This module holds the decision the freshener
consults: a pure predicate over the accepted revision, the materialized file state
and the indexed checksum, all read from the store rather than inferred from
timestamps.

The predicate is deliberately narrow. It proves the canonical file is the accepted
revision that the index already holds. It does NOT prove the derived state
(observations, sections, relations, search rows) is current: a mutation republishes
the note it changes, and everything else converges through the next index pass,
`reindex` or the orphan sweeper.
"""

from __future__ import annotations

from dataclasses import dataclass

# The only file-write outcome that says the file holds the accepted revision.
SYNCED_FILE_WRITE_STATUS = "synced"


@dataclass(frozen=True, slots=True)
class NoteFreshenEvidence:
    """Accepted, indexed and materialized revisions of one note, as plain scalars."""

    entity_file_path: str
    note_content_file_path: str | None
    db_version: int | None
    db_checksum: str | None
    file_version: int | None
    file_checksum: str | None
    file_write_status: str | None
    indexed_checksum: str | None


def unchanged_note_needs_no_reindex(
    evidence: NoteFreshenEvidence,
    *,
    stored_checksum: str | None,
) -> bool:
    """Return True only when the stored file is already the accepted, indexed revision.

    Trigger: a local mutation is about to freshen its note's file state.
    Why: a full index pass for a file nobody changed is pure cost, but a wrong skip
    loses an external edit or refuses a later edit for a missing content row, so
    every uncertain field falls back to the index pass.
    Outcome: True returns an empty read-cache change instead of reindexing; the
    mutation, its accept publish and the materialization index keep derived state
    converging.
    """
    # Missing accepted content is the backfill case: the freshen is what creates the
    # row, so a checksum-only shortcut would make the edit refuse afterwards.
    if stored_checksum is None:
        return False
    if evidence.indexed_checksum is None:
        return False
    # A masked indexed checksum means a pending relation publication, a legacy
    # generation-0 relation, a missing permalink or a non-markdown projection: each
    # one needs a read of the file even when its bytes match.
    accepted_checksums = (
        evidence.indexed_checksum,
        evidence.db_checksum,
        evidence.file_checksum,
    )
    if any(checksum != stored_checksum for checksum in accepted_checksums):
        return False
    # The accepted row mirrors its entity's path. A mismatch means the mirror lags a
    # move, so the row does not describe the file this mutation will touch.
    if evidence.note_content_file_path is None:
        return False
    if evidence.note_content_file_path != evidence.entity_file_path:
        return False
    if evidence.db_version is None or evidence.file_version != evidence.db_version:
        return False
    return evidence.file_write_status == SYNCED_FILE_WRITE_STATUS
