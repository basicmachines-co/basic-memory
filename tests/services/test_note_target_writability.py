"""The pre-accept writability probe refuses only destinations that clearly fail.

The probe is advisory (root, ACLs, network filesystems, TOCTOU), so every case
here pins one edge of *when* it refuses: a missing parent it would create, a
read-only file it can still replace on POSIX, an absent project folder that must
not become a refusal.
"""

from __future__ import annotations

import os
from pathlib import Path
import sys

import pytest

import basic_memory.services.note_target_writability as note_target_writability
from basic_memory.services.note_target_writability import note_target_unwritable_reason

# Root reads every directory as accessible, so the real filesystem permission
# cases cannot fail for it.
requires_unprivileged_user = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="root can write a directory whatever its mode",
)

# The simulated-Windows case belongs on Windows most of all: there os.access reports
# the real FILE_ATTRIBUTE_READONLY, and `os.geteuid` does not exist, so
# `requires_unprivileged_user` would skip exactly the platform it covers. Skip it only
# where the simulation runs under a POSIX root, which reads every file as writable.
requires_unprivileged_posix = pytest.mark.skipif(
    sys.platform != "win32" and (not hasattr(os, "geteuid") or os.geteuid() == 0),
    reason="root can write a file whatever its mode",
)


def test_writable_directory_allows_its_note(tmp_path: Path) -> None:
    (tmp_path / "notes").mkdir()
    assert note_target_unwritable_reason(tmp_path, "notes/note.md") is None


def test_new_nested_path_is_judged_by_its_nearest_existing_ancestor(tmp_path: Path) -> None:
    """The write creates missing directories, so their absence is not a refusal."""
    (tmp_path / "notes").mkdir()
    assert note_target_unwritable_reason(tmp_path, "notes/deeper/new/note.md") is None


def test_missing_project_folder_is_allowed(tmp_path: Path) -> None:
    """Nothing inside the project exists, so there is nothing to judge."""
    assert note_target_unwritable_reason(tmp_path / "absent", "notes/note.md") is None


def test_existing_note_is_allowed_while_its_directory_is_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POSIX replaces a read-only file through a temp file plus rename.

    The platform is faked, as in the Windows case below: the rule pinned here is
    which filesystem replaces a read-only file, not which one the test machine runs,
    so this also covers the POSIX branch on Windows instead of skipping it.
    """
    monkeypatch.setattr(note_target_writability.sys, "platform", "linux")
    (tmp_path / "notes").mkdir()
    note = tmp_path / "notes" / "note.md"
    note.write_text("# note\n")
    note.chmod(0o444)
    try:
        assert note_target_unwritable_reason(tmp_path, "notes/note.md") is None
    finally:
        # tmp_path cleanup deletes this file, and Windows cannot delete a read-only one.
        note.chmod(0o644)


@requires_unprivileged_user
def test_read_only_directory_refuses_its_note(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o555)
    try:
        reason = note_target_unwritable_reason(tmp_path, "locked/note.md")
    finally:
        locked.chmod(0o755)

    assert reason is not None
    assert str(locked) in reason
    assert "not writable" in reason


@requires_unprivileged_user
def test_read_only_directory_refuses_a_note_in_a_new_nested_folder(tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir(mode=0o555)
    try:
        reason = note_target_unwritable_reason(tmp_path, "locked/deeper/note.md")
    finally:
        locked.chmod(0o755)

    assert reason is not None
    assert str(locked) in reason


@requires_unprivileged_posix
def test_read_only_file_is_refused_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows' replace fails on a read-only destination, so there it is checked."""
    monkeypatch.setattr(note_target_writability.sys, "platform", "win32")
    (tmp_path / "notes").mkdir()
    note = tmp_path / "notes" / "note.md"
    note.write_text("# note\n")
    note.chmod(0o444)
    try:
        reason = note_target_unwritable_reason(tmp_path, "notes/note.md")
    finally:
        # tmp_path cleanup deletes this file, and Windows cannot delete a read-only one.
        note.chmod(0o644)

    assert reason is not None
    assert str(note) in reason


def test_unreadable_ancestor_reports_the_permission_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stat the process may not make is a reason, carrying the OS message."""

    def refuse(path: str | os.PathLike[str]) -> os.stat_result:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(note_target_writability.os, "stat", refuse)

    reason = note_target_unwritable_reason(tmp_path, "notes/note.md")

    assert reason is not None
    assert str(tmp_path / "notes") in reason
    assert "Permission denied" in reason


def test_path_outside_the_project_is_not_probed(tmp_path: Path) -> None:
    """A traversal path must not make the probe inspect the machine's filesystem."""
    assert note_target_unwritable_reason(tmp_path, "../outside/note.md") is None


def test_regular_file_as_parent_directory_is_refused(tmp_path: Path) -> None:
    """An existing regular file blocking a parent component cannot host child notes (#2438)."""
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory\n")
    blocker.chmod(0o755)

    direct = note_target_unwritable_reason(tmp_path, "blocker/note.md")
    assert direct is not None
    assert "not a directory" in direct

    nested = note_target_unwritable_reason(tmp_path, "blocker/sub/note.md")
    assert nested is not None
    assert "not a directory" in nested


def test_existing_directory_at_target_path_is_refused(tmp_path: Path) -> None:
    """A note cannot replace an existing directory at the exact target path (#2438)."""
    (tmp_path / "notes" / "note.md").mkdir(parents=True)
    reason = note_target_unwritable_reason(tmp_path, "notes/note.md")
    assert reason is not None
    assert "not a file" in reason
