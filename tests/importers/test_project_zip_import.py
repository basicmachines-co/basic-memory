"""Tests for project ZIP import planning."""

from io import BytesIO
from zipfile import ZipFile

import pytest

from basic_memory.importers import (
    ProjectZipImportError,
    ProjectZipImportPlan,
    ProjectZipEntry,
    build_project_zip_import_plan,
)
from basic_memory.importers import project_zip_import


def zip_bytes(entries: dict[str, bytes]) -> bytes:
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for path, content in entries.items():
            archive.writestr(path, content)
    return buffer.getvalue()


def test_project_zip_import_plan_strips_common_root_and_skips_ignored_files() -> None:
    plan = build_project_zip_import_plan(
        zip_bytes(
            {
                "project/.gitignore": b"ignored.txt\n",
                "project/notes/a.md": b"# A",
                "project/ignored.txt": b"ignored",
                "project/archive.zip": b"nested",
            }
        ),
        destination_folder="/imports/team/",
    )

    assert plan == ProjectZipImportPlan(
        entries=(ProjectZipEntry(path="imports/team/notes/a.md", content=b"# A"),),
        ignored_files=2,
        skipped_archives=1,
    )
    assert plan.uploaded_files == 1


def test_project_zip_import_plan_preserves_multiple_roots_and_sorts_entries() -> None:
    plan = build_project_zip_import_plan(
        zip_bytes(
            {
                "zeta.md": b"Z",
                "alpha/a.md": b"A",
            }
        )
    )

    assert plan.entries == (
        ProjectZipEntry(path="alpha/a.md", content=b"A"),
        ProjectZipEntry(path="zeta.md", content=b"Z"),
    )


def test_project_zip_import_plan_ignores_binary_root_ignore_file() -> None:
    plan = build_project_zip_import_plan(
        zip_bytes(
            {
                ".bmignore": b"\xff",
                "notes/a.md": b"# A",
            }
        )
    )

    assert plan.entries == (ProjectZipEntry(path="notes/a.md", content=b"# A"),)
    assert plan.ignored_files == 1


def test_project_zip_import_plan_handles_empty_archives() -> None:
    assert build_project_zip_import_plan(zip_bytes({})) == ProjectZipImportPlan(
        entries=(),
        ignored_files=0,
        skipped_archives=0,
    )


@pytest.mark.parametrize(
    "path",
    [
        "/absolute.md",
        "C:/drive.md",
        "../escape.md",
        r"..\escape.md",
        r"notes\..\..\escape.md",
        r"C:\drive.md",
        r"\absolute.md",
        r"\\server\share\note.md",
    ],
)
def test_project_zip_import_plan_rejects_unsafe_archive_paths(path: str) -> None:
    with pytest.raises(ProjectZipImportError, match="unsafe path"):
        build_project_zip_import_plan(zip_bytes({path: b"bad"}))


def test_project_zip_import_plan_reads_windows_separators_as_folders() -> None:
    plan = build_project_zip_import_plan(
        zip_bytes(
            {
                # A folder entry, as older Windows tools write it.
                "vault\\notes\\": b"",
                "vault\\notes\\a.md": b"# A",
                "vault\\top.md": b"# Top",
            }
        )
    )

    assert plan.entries == (
        ProjectZipEntry(path="notes/a.md", content=b"# A"),
        ProjectZipEntry(path="top.md", content=b"# Top"),
    )


def test_project_zip_import_plan_rejects_two_entries_for_one_path() -> None:
    with pytest.raises(ProjectZipImportError, match="same path twice: notes/a.md"):
        build_project_zip_import_plan(
            zip_bytes({"notes\\a.md": b"# Windows", "notes/a.md": b"# Posix"})
        )


def test_project_zip_import_plan_rejects_unsafe_destination_folder() -> None:
    with pytest.raises(ProjectZipImportError, match="unsafe path"):
        build_project_zip_import_plan(
            zip_bytes({"notes/a.md": b"# A"}),
            destination_folder="../imports",
        )


def test_project_zip_import_plan_rejects_corrupt_zip() -> None:
    with pytest.raises(ProjectZipImportError, match="valid ZIP archive"):
        build_project_zip_import_plan(b"not a zip")


def test_project_zip_import_plan_enforces_expanded_size_limit(monkeypatch) -> None:
    monkeypatch.setattr(project_zip_import, "MAX_PROJECT_ZIP_EXPANDED_BYTES", 2)

    with pytest.raises(ProjectZipImportError, match="import limit"):
        build_project_zip_import_plan(zip_bytes({"notes/a.md": b"abc"}))


def test_project_zip_import_plan_enforces_file_count_limit(monkeypatch) -> None:
    monkeypatch.setattr(project_zip_import, "MAX_PROJECT_ZIP_FILES", 2)

    with pytest.raises(ProjectZipImportError, match="more than 2 files"):
        build_project_zip_import_plan(zip_bytes({"a.md": b"A", "b.md": b"B", "c.md": b"C"}))


def test_project_zip_import_plan_enforces_ignore_pattern_limit(monkeypatch) -> None:
    """Archive-authored patterns are capped; Basic Memory defaults do not count (#1899)."""
    monkeypatch.setattr(project_zip_import, "MAX_PROJECT_ZIP_IGNORE_PATTERNS", 2)

    plan = build_project_zip_import_plan(
        zip_bytes({".gitignore": b"one.md\ntwo.md\n# comment\n", "notes/a.md": b"A"})
    )
    assert plan.uploaded_files == 1

    with pytest.raises(ProjectZipImportError, match="more than 2 patterns"):
        build_project_zip_import_plan(
            zip_bytes({".bmignore": b"one.md\n", ".gitignore": b"two.md\nthree.md\n"})
        )


def test_project_zip_import_plan_reads_an_ignore_file_with_a_utf8_bom() -> None:
    plan = build_project_zip_import_plan(
        zip_bytes(
            {
                ".gitignore": b"\xef\xbb\xbfprivate/\n",
                "private/a.md": b"secret",
                "notes/b.md": b"B",
            }
        )
    )

    assert [entry.path for entry in plan.entries] == ["notes/b.md"]
