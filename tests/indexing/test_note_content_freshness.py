"""The unchanged-note freshen predicate accepts exactly the fully current revision.

Each case here is one conjunct of ``unchanged_note_needs_no_reindex``. A relaxed
case would either lose an external edit or refuse a later edit for a missing
content row, so the failures matter as much as the passing default.
"""

from dataclasses import replace

import pytest

from basic_memory.indexing.note_content_freshness import (
    NoteFreshenEvidence,
    unchanged_note_needs_no_reindex,
)

CURRENT = NoteFreshenEvidence(
    entity_file_path="notes/note.md",
    note_content_file_path="notes/note.md",
    db_version=2,
    db_checksum="abc123",
    file_version=2,
    file_checksum="abc123",
    file_write_status="synced",
    indexed_checksum="abc123",
)


def test_a_fully_current_note_needs_no_reindex() -> None:
    assert unchanged_note_needs_no_reindex(CURRENT, stored_checksum="abc123") is True


@pytest.mark.parametrize(
    ("case", "evidence", "stored_checksum"),
    [
        # The stored bytes are unreadable, so nothing is proven about the file.
        ("unreadable_stored_bytes", CURRENT, None),
        # #8588: the change detector masks a checksum while a publication is pending.
        (
            "masked_indexed_checksum",
            replace(CURRENT, indexed_checksum=None),
            "abc123",
        ),
        # The accepted row mirrors another path, so it describes a different file.
        (
            "path_mirror_mismatch",
            replace(CURRENT, note_content_file_path="notes/old.md"),
            "abc123",
        ),
        # No accepted content row: the freshen is what backfills it (#8569, #8588).
        (
            "missing_note_content_row",
            replace(
                CURRENT,
                note_content_file_path=None,
                db_version=None,
                db_checksum=None,
                file_version=None,
                file_checksum=None,
                file_write_status=None,
            ),
            "abc123",
        ),
        # The file materializes an older version than the accepted one.
        ("file_behind_accepted", replace(CURRENT, file_version=1), "abc123"),
        # The file version is unknown, which is not the same as equal.
        ("unknown_file_version", replace(CURRENT, file_version=None), "abc123"),
        # A pending write may still land, so the file is not settled.
        ("pending_status", replace(CURRENT, file_write_status="pending"), "abc123"),
        ("writing_status", replace(CURRENT, file_write_status="writing"), "abc123"),
        # A failed write leaves bytes that are not the accepted revision.
        ("failed_status", replace(CURRENT, file_write_status="failed"), "abc123"),
        # An external change needs the index pass to absorb it before accepting.
        (
            "external_change_status",
            replace(CURRENT, file_write_status="external_change_detected"),
            "abc123",
        ),
        # Any pairwise checksum disagreement is unresolved drift.
        ("stored_bytes_drift", CURRENT, "def456"),
        ("db_checksum_drift", replace(CURRENT, db_checksum="def456"), "abc123"),
        ("file_checksum_drift", replace(CURRENT, file_checksum="def456"), "abc123"),
        ("indexed_checksum_drift", replace(CURRENT, indexed_checksum="def456"), "abc123"),
        # The #2130 forgotten-checksum path: accepted content without its checksum.
        ("missing_db_checksum", replace(CURRENT, db_checksum=None), "abc123"),
        # A file that never recorded its checksum is not proven current.
        ("missing_file_checksum", replace(CURRENT, file_checksum=None), "abc123"),
    ],
)
def test_an_unproven_revision_still_reindexes(
    case: str,
    evidence: NoteFreshenEvidence,
    stored_checksum: str | None,
) -> None:
    assert unchanged_note_needs_no_reindex(evidence, stored_checksum=stored_checksum) is False, case
