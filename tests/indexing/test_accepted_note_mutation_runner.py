"""Tests for the note-path index the accepted-write runner scans once per write."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from basic_memory.indexing import accepted_note_mutation_runner
from basic_memory.indexing.accepted_note_mutation_runner import (
    ProjectNoteIndex,
    load_create_note_index,
)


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


# --- The create's folder-casing lookup ---


@pytest.mark.asyncio
async def test_a_root_create_skips_the_note_path_scan(monkeypatch):
    scan = AsyncMock(return_value=ProjectNoteIndex((("notes/Pilot.md", "note"),)))
    monkeypatch.setattr(accepted_note_mutation_runner, "load_project_note_index", scan)

    index = await load_create_note_index(
        AsyncMock(), project_id=1, directory="", dependencies=MagicMock()
    )

    assert index is None
    scan.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_folder_create_scans_note_paths_once(monkeypatch):
    scan = AsyncMock(return_value=ProjectNoteIndex((("schema/Pilot.md", "schema"),)))
    monkeypatch.setattr(accepted_note_mutation_runner, "load_project_note_index", scan)
    dependencies = MagicMock()

    index = await load_create_note_index(
        AsyncMock(), project_id=1, directory="notes", dependencies=dependencies
    )

    assert index is not None and index.schema_file_paths == ("schema/Pilot.md",)
    scan.assert_awaited_once()
