"""A private target must never be staged in a more public file (#1906)."""

import os
import stat
import tempfile
from pathlib import Path

import pytest

from basic_memory.file_utils import _create_atomic_temp_path


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
@pytest.mark.parametrize("mode", [0o600, 0o640, 0o644])
def test_staging_permissions_precede_content(tmp_path: Path, mode: int):
    target = tmp_path / "note.md"
    target.write_text("old private content")
    target.chmod(mode)
    previous_umask = os.umask(0)
    try:
        staging, target_mode = _create_atomic_temp_path(target)
    finally:
        os.umask(previous_umask)
    try:
        assert target_mode == mode
        assert stat.S_IMODE(staging.stat().st_mode) & ~mode == 0
        assert staging.read_bytes() == b""
    finally:
        staging.unlink()


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_content_inode_is_private_at_creation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    target = tmp_path / "note.md"
    target.write_text("private")
    target.chmod(0o600)
    real_open = os.open
    created_modes: list[int] = []

    def observe_open(path: str | Path, flags: int, mode: int = 0o777) -> int:
        descriptor = real_open(path, flags, mode)
        # Observe the real inode immediately after creation, before chmod can
        # hide an exposure window. No filesystem behavior is replaced.
        if Path(path).name.startswith(".bm-stage."):
            created_modes.append(stat.S_IMODE(os.fstat(descriptor).st_mode))
        return descriptor

    monkeypatch.setattr(os, "open", observe_open)
    previous_umask = os.umask(0)
    try:
        staging, _ = _create_atomic_temp_path(target)
    finally:
        os.umask(previous_umask)
    staging.unlink()
    assert created_modes == [0o600]


def test_new_target_mode_uses_file_probe_not_mkdtemp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Runs on Windows too: no TemporaryDirectory for a new target and no probe
    # file may be left behind (#2410).
    target = tmp_path / "note.md"

    def reject_mkdtemp(*args: object, **kwargs: object) -> None:
        # SMB shares reject mkdtemp's 0o700 directory mode with WinError 5 (#2410).
        raise PermissionError(5, "Access is denied")

    monkeypatch.setattr(tempfile, "TemporaryDirectory", reject_mkdtemp)
    previous_umask = os.umask(0o022)
    try:
        staging, target_mode = _create_atomic_temp_path(target)
    finally:
        os.umask(previous_umask)
    try:
        assert sorted(path.name for path in tmp_path.iterdir()) == [staging.name]
        if os.name == "nt":
            # Windows already creates new files as 0o666, so the probe is skipped.
            assert target_mode is None
        else:
            assert target_mode == 0o644
    finally:
        staging.unlink()


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
@pytest.mark.parametrize("name_length", [233, 252])
def test_long_target_name_stages_and_probes(tmp_path: Path, name_length: int):
    # A target-derived staging/probe name would exceed the 255-byte component
    # limit at these lengths (probe at 233, staging at 235).
    target = tmp_path / ("a" * name_length)
    staging, _target_mode = _create_atomic_temp_path(target)
    try:
        assert staging.exists()
        assert len(staging.name.encode()) <= 255
    finally:
        staging.unlink()
