"""Tests for strip_nul_bytes: only U+0000 goes, every other character stays."""

import pytest

from basic_memory.utils import strip_nul_bytes


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("# Note\x00body", "# Notebody"),
        ("\x00\x00\x00", ""),
        ("a\x00b\x00c", "abc"),
        ("pre\x00\x00post", "prepost"),
        # Everything that is not U+0000 must survive byte for byte.
        ("line one\nline two\r\nline three\tend", "line one\nline two\r\nline three\tend"),
        ("bell\x01delete\x7f", "bell\x01delete\x7f"),
        ("emoji 🎉 combining é CJK 日本語", "emoji 🎉 combining é CJK 日本語"),
        ("\x00🎉\x00", "🎉"),
        ("# Heading\n\n- [decision] keep the bytes\n\n- relates_to [[Other]]", None),
        ("", ""),
        ("plain text without nul", "plain text without nul"),
    ],
)
def test_strip_nul_bytes(value: str, expected: str | None) -> None:
    result = strip_nul_bytes(value)

    assert "\x00" not in result
    # None means the value already held no NUL: it must come back unchanged.
    assert result == (value if expected is None else expected)


def test_strip_nul_bytes_is_idempotent() -> None:
    once = strip_nul_bytes("# Note\x00 body")

    assert strip_nul_bytes(once) == once
