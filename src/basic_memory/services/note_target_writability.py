"""Refuse a note target the local filesystem already refuses to write.

Trigger: a local runtime accepts a note write, edit or move into the database
first and materializes the Markdown file afterwards. The accept commits before
any filesystem call, so a destination that the process cannot write (a
read-only or non-traversable directory, an unwritable file on Windows) was only
discovered after the accept: the tool reported success, the rejected text was
served by read and search, and no file existed.

Why: one cheap probe of the destination before the accept turns a guaranteed
post-accept failure into an immediate refusal that stores nothing. It must not
cost more than the write it guards, so it reads metadata only: no probe write,
no temp file, no API or object-storage call.

Outcome: callers refuse a clearly unwritable destination before persisting any
accepted state. The probe is advisory, not a guarantee:

- a process running as root or with ``CAP_DAC_OVERRIDE`` reads as writable, and
  the write afterwards succeeds anyway;
- POSIX ACLs, and network or FUSE filesystems, may report access the actual
  write does not get;
- it is a TOCTOU snapshot: permissions can change between the probe and the
  write.

A miss keeps the existing behavior exactly: the accepted bytes stay readable
and retryable, the row is published as ``file_write_status='failed'``, and
startup recovery or ``bm reindex`` re-drives it once the destination is
writable.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

NOTE_TARGET_READ_ONLY_MESSAGE = "Cannot write '{path}': {reason}"


def note_target_unwritable_reason(base_path: Path, file_path: str) -> str | None:
    """Why this project-relative note path cannot be written, or None when it can.

    ``file_path`` is project-relative and posix-normalized; the write creates
    any missing parent directories, so the nearest existing directory inside the
    project decides. Nothing is cached: permissions can change while the process
    runs, and a cached refusal would outlive the fix.
    """
    target = base_path / file_path

    # --- Nearest existing directory ---
    directory = target.parent
    while True:
        try:
            st = os.stat(directory)
            if not stat.S_ISDIR(st.st_mode):
                return NOTE_TARGET_READ_ONLY_MESSAGE.format(
                    path=directory, reason="it is a file, not a directory"
                )
            break
        except PermissionError as error:
            return _read_only(directory, error.strerror)
        except NotADirectoryError:
            return NOTE_TARGET_READ_ONLY_MESSAGE.format(
                path=directory, reason="a parent path component is a file, not a directory"
            )
        except FileNotFoundError:
            # Trigger: the note is new and its directory does not exist yet.
            # Why: the write creates the missing directories, so the nearest
            #   existing ancestor has to accept the new entry; walking past the
            #   project root would probe the machine instead of the project, and
            #   an absent project folder must not become a refusal.
            # Outcome: keep walking, or allow when no ancestor inside the project
            #   exists.
            if directory == base_path or not directory.is_relative_to(base_path):
                return None
            directory = directory.parent

    # --- Directory access ---
    # write_file_atomic creates its temp file in the target's directory and then
    # Path.replace()s it onto the target, so that directory needs search (enter)
    # and write (create the temp file, then rename over the target).
    if not os.access(directory, os.W_OK | os.X_OK):
        return _read_only(directory, None)

    # --- Existing target directory ---
    try:
        target_st = os.stat(target)
    except OSError:
        target_st = None
    if target_st is not None and stat.S_ISDIR(target_st.st_mode):
        return NOTE_TARGET_READ_ONLY_MESSAGE.format(
            path=target, reason="it is a directory, not a file"
        )

    # --- Existing target file on Windows ---
    # On POSIX a read-only file in a writable directory is replaced happily, so
    # checking the file there would refuse work that today succeeds. Windows'
    # MoveFileEx fails on a read-only destination, so only there is it checked.
    if sys.platform == "win32" and target.exists() and not os.access(target, os.W_OK):
        return _read_only(target, None)

    return None


def _read_only(path: Path, permission_error: str | None) -> str:
    """The refusal message for a path the probe found read-only."""
    reason = (
        f"permission denied while inspecting it ({permission_error})"
        if permission_error is not None
        else "it is not writable by this process"
    )
    return NOTE_TARGET_READ_ONLY_MESSAGE.format(path=path, reason=reason)
