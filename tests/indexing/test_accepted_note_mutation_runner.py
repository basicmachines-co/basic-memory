"""Tests for the note-path index the accepted-write runner scans once per write."""

from basic_memory.indexing.accepted_note_mutation_runner import ProjectNoteIndex


def test_schema_file_paths_keep_only_schema_notes():
    index = ProjectNoteIndex(
        (
            ("notes/Pilot.md", "note"),
            ("schema/Pilot.md", "schema"),
            ("schema/Meeting.md", "schema"),
        )
    )

    assert index.schema_file_paths == ("schema/Pilot.md", "schema/Meeting.md")


def test_directories_come_from_every_note_path():
    index = ProjectNoteIndex(
        (
            ("notes/Pilot.md", "note"),
            ("notes/meetings/Standup.md", "note"),
            ("README.md", "note"),
        )
    )

    assert index.directories == ["notes", "notes/meetings"]


def test_an_empty_index_has_no_schema_notes_or_directories():
    index = ProjectNoteIndex(())

    assert index.schema_file_paths == ()
    assert index.directories == []
