"""Tests for file operations service."""

import hashlib
import os
from dataclasses import FrozenInstanceError
from pathlib import Path

import aiofiles
import pytest

from basic_memory import file_utils
from basic_memory.services.exceptions import FileOperationError
from basic_memory.services.file_service import FileService


@pytest.mark.asyncio
async def test_exists(tmp_path: Path, file_service: FileService):
    """Test file existence checking."""
    # Test path
    test_path = tmp_path / "test.md"

    # Should not exist initially
    assert not await file_service.exists(test_path)

    # Create file
    test_path.write_text("test content")
    assert await file_service.exists(test_path)

    # Delete file
    test_path.unlink()
    assert not await file_service.exists(test_path)


@pytest.mark.asyncio
async def test_exists_error_handling(tmp_path: Path, file_service: FileService, monkeypatch):
    """Test error handling in exists() method."""
    test_path = tmp_path / "test.md"

    def boom(*args, **kwargs):
        raise PermissionError("Access denied")

    monkeypatch.setattr(Path, "exists", boom)

    with pytest.raises(FileOperationError) as exc_info:
        await file_service.exists(test_path)

    assert "Failed to check file existence" in str(exc_info.value)


@pytest.mark.asyncio
async def test_write_read_file(tmp_path: Path, file_service: FileService):
    """Test basic write/read operations with checksums."""
    test_path = tmp_path / "test.md"
    test_content = "test content\nwith multiple lines"

    # Write file and get checksum
    checksum = await file_service.write_file(test_path, test_content)
    assert test_path.exists()

    # Read back and verify content/checksum
    content, read_checksum = await file_service.read_file(test_path)
    assert content == test_content
    assert read_checksum == checksum


@pytest.mark.asyncio
async def test_write_creates_directories(tmp_path: Path, file_service: FileService):
    """Test directory creation on write."""
    test_path = tmp_path / "subdir" / "nested" / "test.md"
    test_content = "test content"

    # Write should create directories
    await file_service.write_file(test_path, test_content)
    assert test_path.exists()
    assert test_path.parent.is_dir()


@pytest.mark.asyncio
async def test_write_atomic(tmp_path: Path, file_service: FileService, monkeypatch):
    """Test atomic write with no partial files."""
    test_path = tmp_path / "test.md"
    temp_path = test_path.with_suffix(".tmp")

    from basic_memory import file_utils

    async def fake_write_file_atomic(*args, **kwargs):
        raise Exception("Write failed")

    monkeypatch.setattr(file_utils, "write_file_atomic", fake_write_file_atomic)

    # Attempt write that will fail
    with pytest.raises(FileOperationError):
        await file_service.write_file(test_path, "test content")

    # No partial files should exist
    assert not test_path.exists()
    assert not temp_path.exists()


@pytest.mark.asyncio
async def test_delete_file(tmp_path: Path, file_service: FileService):
    """Test file deletion."""
    test_path = tmp_path / "test.md"
    test_content = "test content"

    # Create then delete
    await file_service.write_file(test_path, test_content)
    assert test_path.exists()

    await file_service.delete_file(test_path)
    assert not test_path.exists()

    # Delete non-existent file should not error
    await file_service.delete_file(test_path)


@pytest.mark.asyncio
async def test_checksum_consistency(tmp_path: Path, file_service: FileService):
    """Test checksum remains consistent."""
    test_path = tmp_path / "test.md"
    test_content = "test content\n" * 10

    # Get checksum from write
    checksum1 = await file_service.write_file(test_path, test_content)

    # Get checksum from read
    _, checksum2 = await file_service.read_file(test_path)

    # Write again and get new checksum
    checksum3 = await file_service.write_file(test_path, test_content)

    # All should match
    assert checksum1 == checksum2 == checksum3


@pytest.mark.asyncio
async def test_error_handling_missing_file(tmp_path: Path, file_service: FileService):
    """Test error handling for missing files."""
    test_path = tmp_path / "missing.md"

    with pytest.raises(FileOperationError):
        await file_service.read_file(test_path)


@pytest.mark.asyncio
async def test_error_handling_invalid_path(tmp_path: Path, file_service: FileService):
    """Test error handling for invalid paths."""
    # Try to write to a directory instead of file
    test_path = tmp_path / "test.md"
    test_path.mkdir()  # Create a directory instead of a file

    with pytest.raises(FileOperationError):
        await file_service.write_file(test_path, "test")


@pytest.mark.asyncio
async def test_write_unicode_content(tmp_path: Path, file_service: FileService):
    """Test handling of unicode content."""
    test_path = tmp_path / "test.md"
    test_content = """
    # Test Unicode
    - Emoji: 🚀 ⭐️ 🔥
    - Chinese: 你好世界
    - Arabic: مرحبا بالعالم
    - Russian: Привет, мир
    """

    # Write and read back
    await file_service.write_file(test_path, test_content)
    content, _ = await file_service.read_file(test_path)

    assert content == test_content


@pytest.mark.asyncio
async def test_update_frontmatter_checksum_matches_windows_crlf_persisted_bytes(
    tmp_path: Path, file_service: FileService, monkeypatch
):
    """A host that reflows stored bytes still reports the exact payload and hash on disk."""
    test_path = tmp_path / "note.md"
    test_path.write_text("# Note\nBody\n", encoding="utf-8")

    async def fake_write_file_atomic_bytes(path: Path, content: bytes) -> None:
        # Trigger: simulate Windows text-mode persistence, where logical LF bytes
        #          land on disk as CRLF bytes.
        # Why: the regression happened when the stored bytes diverged from the LF
        #      payload used to build the checksum.
        # Outcome: this test proves FileService returns the checksum for the stored file.
        persisted = content.replace(b"\n", b"\r\n")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(persisted)

    monkeypatch.setattr(file_utils, "write_file_atomic_bytes", fake_write_file_atomic_bytes)

    result = await file_service.update_frontmatter_with_result(
        test_path,
        {"title": "Note", "type": "note"},
    )

    assert result.checksum == await file_service.compute_checksum(test_path)
    assert result.content.encode("utf-8") == test_path.read_bytes()
    assert "\r\n" in result.content
    with pytest.raises(FrozenInstanceError):
        setattr(result, "checksum", "changed")


@pytest.mark.asyncio
async def test_update_frontmatter_rejects_malformed_yaml_without_changing_file(
    tmp_path: Path, file_service: FileService
):
    """A partial metadata update must not replace malformed user frontmatter."""
    test_path = tmp_path / "note.md"
    original_content = (
        "---\n"
        "title: Important\n"
        "description: Agent context: urgent: keep\n"
        "tags: [critical]\n"
        "---\n\n"
        "# Note\n"
        "Body\n"
    )
    test_path.write_text(original_content, encoding="utf-8")

    with pytest.raises(FileOperationError, match="Refusing to update malformed frontmatter"):
        await file_service.update_frontmatter_with_result(
            test_path,
            {"permalink": "notes/important"},
        )

    assert test_path.read_text(encoding="utf-8") == original_content


@pytest.mark.asyncio
async def test_read_file_content(tmp_path: Path, file_service: FileService):
    """Test read_file_content returns just the content without checksum."""
    test_path = tmp_path / "test.md"
    test_content = "test content\nwith multiple lines"

    # Write file
    await file_service.write_file(test_path, test_content)

    # Read content only
    content = await file_service.read_file_content(test_path)
    assert content == test_content


@pytest.mark.asyncio
async def test_read_file_content_missing_file(tmp_path: Path, file_service: FileService):
    """Test read_file_content raises error for missing files."""
    test_path = tmp_path / "missing.md"

    # FileNotFoundError is preserved so callers can treat missing files specially (e.g. sync).
    with pytest.raises(FileNotFoundError):
        await file_service.read_file_content(test_path)


@pytest.mark.asyncio
async def test_read_file_content_raises_file_operation_error_for_directory(
    tmp_path: Path, file_service: FileService
):
    """read_file_content should wrap non-FileNotFound errors in FileOperationError."""
    dir_path = tmp_path / "not-a-file"
    dir_path.mkdir()

    with pytest.raises(FileOperationError) as exc_info:
        await file_service.read_file_content(dir_path)

    assert "Failed to read file" in str(exc_info.value)


@pytest.mark.asyncio
async def test_read_file_bytes(tmp_path: Path, file_service: FileService):
    """Test read_file_bytes for binary file reading."""
    test_path = tmp_path / "test.bin"
    # Create binary content with non-UTF8 bytes
    binary_content = b"\x00\x01\x02\x03\xff\xfe\xfd"

    # Write binary file directly
    test_path.write_bytes(binary_content)

    # Read back using read_file_bytes
    content = await file_service.read_file_bytes(test_path)
    assert content == binary_content


@pytest.mark.asyncio
async def test_read_file_bytes_image(tmp_path: Path, file_service: FileService):
    """Test read_file_bytes with image-like binary content."""
    test_path = tmp_path / "test.png"
    # PNG header signature
    png_header = b"\x89PNG\r\n\x1a\n"
    fake_image_content = png_header + b"\x00" * 100

    test_path.write_bytes(fake_image_content)

    content = await file_service.read_file_bytes(test_path)
    assert content == fake_image_content
    assert content.startswith(png_header)


@pytest.mark.asyncio
async def test_read_file_bytes_missing_file(tmp_path: Path, file_service: FileService):
    """Test read_file_bytes raises error for missing files."""
    test_path = tmp_path / "missing.bin"

    with pytest.raises(FileOperationError):
        await file_service.read_file_bytes(test_path)


@pytest.mark.asyncio
async def test_read_file_bytes_text_file(tmp_path: Path, file_service: FileService):
    """Test read_file_bytes can read text files as bytes."""
    test_path = tmp_path / "test.txt"
    text_content = "Hello, World!"

    test_path.write_text(text_content)

    content = await file_service.read_file_bytes(test_path)
    assert content == text_content.encode("utf-8")


def test_paths_share_storage_target_same_inode(tmp_path: Path):
    """Two names for the same inode share a storage target.

    A case-only rename on a case-insensitive filesystem is the real-world trigger;
    a hard link reproduces the same-inode aliasing portably (case variants collide
    on the case-insensitive filesystems where the hazard actually occurs).
    """
    service = FileService(tmp_path)
    (tmp_path / "notes").mkdir()
    real = tmp_path / "notes" / "foo.md"
    real.write_text("x")
    os.link(real, tmp_path / "notes" / "alias.md")  # distinct name, same inode

    assert service.paths_share_storage_target("notes/foo.md", "notes/alias.md") is True


def test_paths_share_storage_target_distinct_files(tmp_path: Path):
    """Distinct files are not the same storage target."""
    service = FileService(tmp_path)
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "a.md").write_text("a")
    (tmp_path / "notes" / "b.md").write_text("b")

    assert service.paths_share_storage_target("notes/a.md", "notes/b.md") is False


def test_paths_share_storage_target_missing_path(tmp_path: Path):
    """A missing path shares nothing to protect."""
    service = FileService(tmp_path)
    (tmp_path / "present.md").write_text("x")

    assert service.paths_share_storage_target("present.md", "absent.md") is False


@pytest.mark.asyncio
async def test_directory_has_files_reads_storage_not_the_index(file_service: FileService):
    """A folder counts once storage holds a file in it, at any depth, indexed or not;
    an empty or missing folder does not, the same answer object storage gives (#1775)."""
    base = file_service.base_path
    (base / "logs" / "2026").mkdir(parents=True)
    (base / "logs" / "2026" / "today.md").write_text("# Today", encoding="utf-8")
    (base / "empty").mkdir()

    assert await file_service.directory_has_files("logs") is True
    assert await file_service.directory_has_files("logs/2026") is True
    assert await file_service.directory_has_files("empty") is False
    assert await file_service.directory_has_files("missing") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["../outside", "notes/../../outside", "/tmp"])
async def test_directory_has_files_refuses_paths_outside_the_project(
    file_service: FileService, path: str
):
    """The folder check never walks a directory outside the project (#1782 review)."""
    (file_service.base_path.parent / "outside").mkdir(exist_ok=True)
    (file_service.base_path.parent / "outside" / "secret.md").write_text("x", encoding="utf-8")

    with pytest.raises(FileOperationError, match="outside the project"):
        await file_service.directory_has_files(path)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("original", "expected"),
    [
        pytest.param(
            b"---\ntitle: Note\n---\n\n# Body\n\nText.\n",
            b"---\ntitle: Note\npermalink: notes/note\n---\n\n# Body\n\nText.\n",
            id="lf",
        ),
        pytest.param(
            b"---\ntitle: Note\n---\n\n",
            b"---\ntitle: Note\npermalink: notes/note\n---\n\n",
            id="header-blank-line",
        ),
        pytest.param(
            b"---\ntitle: Note\n---\n    indented code\n\n",
            b"---\ntitle: Note\npermalink: notes/note\n---\n    indented code\n\n",
            id="indented-code",
        ),
        pytest.param(
            b"    indented code\nText.\n",
            b"---\npermalink: notes/note\n---\n\n    indented code\nText.\n",
            id="no-header",
        ),
        pytest.param(
            b"---\ntitle: Note\n---\n\n# Body without a final newline",
            b"---\ntitle: Note\npermalink: notes/note\n---\n\n# Body without a final newline",
            id="no-final-newline",
        ),
        pytest.param(
            b"---\r\ntitle: Note\r\n---\r\n\r\n# Body\r\n\r\nText.\r\n",
            b"---\ntitle: Note\npermalink: notes/note\n---\n\r\n# Body\r\n\r\nText.\r\n",
            id="crlf",
        ),
        pytest.param(
            b"---\ntitle: Note\n---\n\n# Body\r\nmixed\nText\r\n",
            b"---\ntitle: Note\npermalink: notes/note\n---\n\n# Body\r\nmixed\nText\r\n",
            id="mixed-ending",
        ),
        pytest.param(
            b"---\ntitle: Note\n---\n",
            b"---\ntitle: Note\npermalink: notes/note\n---\n",
            id="empty-body",
        ),
    ],
)
async def test_update_frontmatter_keeps_body_bytes(
    tmp_path: Path, file_service: FileService, original: bytes, expected: bytes
):
    """A frontmatter rewrite regenerates only the header; the body keeps its bytes (#2125).

    Bytes in, bytes out on every platform: a CRLF or mixed-ending body must not be
    reflowed by the rewrite, and a CRLF note keeps its CRLF body behind an LF header.
    """
    test_path = tmp_path / "note.md"
    test_path.write_bytes(original)

    result = await file_service.update_frontmatter_with_result(
        test_path, {"permalink": "notes/note"}
    )

    assert test_path.read_bytes() == expected
    assert result.content.encode("utf-8") == expected


@pytest.mark.asyncio
async def test_frontmatter_reads_original_and_persisted_bytes_once_each(
    tmp_path: Path, file_service: FileService, monkeypatch
):
    note = tmp_path / "plan.md"
    note.write_bytes(b"Body\r\n")
    open_file = aiofiles.open
    reads = 0

    def count_reads(path, mode="r", **kwargs):
        nonlocal reads
        if Path(path) == note and "r" in mode:
            reads += 1
        return open_file(path, mode=mode, **kwargs)

    monkeypatch.setattr(aiofiles, "open", count_reads)
    result = await file_service.update_frontmatter_with_result(note, {"title": "Plan"})

    stored = note.read_bytes()
    assert result.content.encode() == stored
    assert result.checksum == hashlib.sha256(stored).hexdigest()
    assert reads == 2


@pytest.mark.asyncio
async def test_missing_file_during_checksum_is_a_write_failure(
    tmp_path: Path, file_service: FileService, monkeypatch
):
    """Another process can remove the file after replacement and before hashing."""
    note = tmp_path / "gone.md"
    write = file_utils.write_file_atomic_bytes

    async def write_then_remove(path: Path, content: bytes) -> None:
        await write(path, content)
        path.unlink()

    monkeypatch.setattr(file_utils, "write_file_atomic_bytes", write_then_remove)
    with pytest.raises(FileOperationError, match="Failed to compute checksum"):
        await file_service.write_file_bytes(note, b"Body")
