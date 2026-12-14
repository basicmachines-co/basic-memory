"""Tests for the local index-file batch reader that feeds the shared batch runner."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path

import pytest

from basic_memory.file_utils import FileError
from basic_memory.index.local_project import LocalIndexFileBatchReader
from basic_memory.indexing.models import IndexFileJobStatus
from basic_memory.services.file_service import FileService


def _forbid_whole_file_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail loudly when the reader loads a whole regular file into memory."""

    async def fail_read_file_bytes(self: FileService, path: str) -> bytes:
        raise AssertionError(f"read_file_bytes must not be used for regular files: {path}")

    monkeypatch.setattr(FileService, "read_file_bytes", fail_read_file_bytes)


@pytest.mark.asyncio
async def test_reader_streams_checksum_for_regular_file_without_loading_bytes(
    file_service: FileService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A regular asset yields its checksum and metadata with no content buffer."""
    asset = Path(file_service.base_path) / "assets" / "asset.pdf"
    asset.parent.mkdir(parents=True)
    asset_bytes = b"%PDF-1.4 regular asset bytes\x00\x01"
    asset.write_bytes(asset_bytes)
    _forbid_whole_file_reads(monkeypatch)

    outcome = await LocalIndexFileBatchReader(file_service=file_service).read_current_file(
        "assets/asset.pdf"
    )

    assert outcome.terminal_result is None
    file = outcome.require_file()
    assert file.content is None
    assert file.path == "assets/asset.pdf"
    assert file.checksum == sha256(asset_bytes).hexdigest()
    assert file.size == len(asset_bytes)
    assert file.content_type == "application/pdf"
    assert file.last_modified is not None
    assert file.created_at is not None


@pytest.mark.asyncio
async def test_reader_keeps_markdown_note_contents(
    file_service: FileService,
) -> None:
    """A markdown note still arrives with its bytes so note parsing keeps working."""
    note = Path(file_service.base_path) / "notes" / "a.md"
    note.parent.mkdir(parents=True)
    note_bytes = b"# A\n\n- [fact] Indexed as a note\n"
    note.write_bytes(note_bytes)

    outcome = await LocalIndexFileBatchReader(file_service=file_service).read_current_file(
        "notes/a.md"
    )

    file = outcome.require_file()
    assert file.content == note_bytes
    assert file.checksum == sha256(note_bytes).hexdigest()
    assert file.content_type == "text/markdown"


@pytest.mark.asyncio
async def test_reader_reports_missing_files_as_terminal_results(
    file_service: FileService,
) -> None:
    """A vanished note or asset is a terminal missing result, not an exception."""
    reader = LocalIndexFileBatchReader(file_service=file_service)

    for path in ("notes/gone.md", "assets/gone.pdf"):
        outcome = await reader.read_current_file(path)

        assert outcome.file is None
        result = outcome.terminal_result
        assert result is not None
        assert result.status == IndexFileJobStatus.missing
        assert result.reason == f"file not found: {path}"


@pytest.mark.asyncio
async def test_reader_checksum_tracks_same_size_rewrites(
    file_service: FileService,
) -> None:
    """A same-size rewrite changes the streamed checksum to the new bytes."""
    asset = Path(file_service.base_path) / "assets" / "blob.bin"
    asset.parent.mkdir(parents=True)
    original = b"aaaaaaaa"
    rewritten = b"bbbbbbbb"
    assert len(original) == len(rewritten)
    asset.write_bytes(original)
    reader = LocalIndexFileBatchReader(file_service=file_service)

    first = (await reader.read_current_file("assets/blob.bin")).require_file()
    asset.write_bytes(rewritten)
    second = (await reader.read_current_file("assets/blob.bin")).require_file()

    assert first.checksum == sha256(original).hexdigest()
    assert second.checksum == sha256(rewritten).hexdigest()
    assert second.size == len(rewritten)


@pytest.mark.asyncio
async def test_reader_propagates_non_missing_regular_file_failures(
    file_service: FileService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A checksum failure that is not a disappearance still fails the read."""
    asset = Path(file_service.base_path) / "assets" / "locked.pdf"
    asset.parent.mkdir(parents=True)
    asset.write_bytes(b"%PDF-1.4")

    async def fail_checksum(path: str) -> str:
        raise FileError(f"Failed to compute checksum for {path}: boom")

    monkeypatch.setattr(file_service, "compute_checksum", fail_checksum)

    with pytest.raises(FileError, match="boom"):
        await LocalIndexFileBatchReader(file_service=file_service).read_current_file(
            "assets/locked.pdf"
        )
