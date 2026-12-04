"""Distinct conversations that share a date and title keep separate files (#2140)."""

from pathlib import Path
from typing import Any

import pytest

from basic_memory.importers.chatgpt_importer import ChatGPTImporter
from basic_memory.importers.claude_conversations_importer import ClaudeConversationsImporter
from basic_memory.importers.utils import claim_import_path
from basic_memory.markdown.entity_parser import EntityParser
from basic_memory.markdown.markdown_processor import MarkdownProcessor
from basic_memory.services.file_service import FileService


def _services(root: Path) -> tuple[MarkdownProcessor, FileService]:
    processor = MarkdownProcessor(entity_parser=EntityParser(base_path=root))
    return processor, FileService(root, markdown_processor=processor)


def chatgpt_conversation(
    cid: str, title: str | None, text: str, create_time: int = 1760000000
) -> dict[str, Any]:
    return {
        "id": cid,
        "title": title,
        "create_time": create_time,
        "mapping": {
            "root": {
                "id": "root",
                "parent": None,
                "children": [],
                "message": {
                    "author": {"role": "user"},
                    "create_time": create_time,
                    "content": {"content_type": "text", "parts": [text]},
                },
            }
        },
    }


def claude_conversation(
    uuid: str, name: str, text: str, created_at: str = "2025-10-09T12:00:00Z"
) -> dict[str, Any]:
    return {
        "uuid": uuid,
        "name": name,
        "created_at": created_at,
        "updated_at": created_at,
        "chat_messages": [
            {"sender": "human", "created_at": created_at, "text": text},
        ],
    }


def test_claim_import_path_keeps_one_path_per_conversation():
    claimed: dict[str, str] = {}
    assert claim_import_path("import/20251009-New_chat", "a", claimed) == (
        "import/20251009-New_chat"
    )
    assert claim_import_path("import/20251009-New_chat", "b", claimed) == (
        "import/20251009-New_chat-b"
    )
    # The same conversation always maps back to the path it claimed first.
    assert claim_import_path("import/20251009-New_chat", "a", claimed) == (
        "import/20251009-New_chat"
    )


def test_claim_import_path_never_takes_a_path_another_conversation_owns():
    """A suffixed path already owned by another conversation is skipped, not overwritten.

    Adapted from #2171 by @aloneangel45.
    """
    claimed: dict[str, str] = {}
    # Conversation c's own title already produces the path B would be suffixed to.
    assert claim_import_path("import/X-b", "c", claimed) == "import/X-b"
    assert claim_import_path("import/X", "a", claimed) == "import/X"
    assert claim_import_path("import/X", "b", claimed) == "import/X-b-2"
    assert claim_import_path("import/X", "d", claimed) == "import/X-d"
    # Re-claiming returns each conversation's own path.
    assert claim_import_path("import/X-b", "c", claimed) == "import/X-b"
    assert claim_import_path("import/X", "b", claimed) == "import/X-b-2"


def test_claim_import_path_ignores_case():
    """macOS and Windows filesystems treat paths differing only in case as one file."""
    claimed: dict[str, str] = {}
    assert claim_import_path("import/New_Chat", "a", claimed) == "import/New_Chat"
    assert claim_import_path("import/new_chat", "b", claimed) == "import/new_chat-b"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "conversations",
    [
        # The report: an untitled conversation's fallback title matches a real title.
        [
            chatgpt_conversation("abc", None, "FIRST_CONVERSATION"),
            chatgpt_conversation("other", "Untitled conversation abc", "SECOND_CONVERSATION"),
        ],
        # The common case: two chats with the same title on the same day.
        [
            chatgpt_conversation("abc", "New chat", "FIRST_CONVERSATION"),
            chatgpt_conversation("other", "New chat", "SECOND_CONVERSATION"),
        ],
    ],
)
async def test_chatgpt_import_keeps_colliding_conversations(tmp_path: Path, conversations):
    processor, files = _services(tmp_path)
    importer = ChatGPTImporter(tmp_path, processor, files)

    result = await importer.import_data(conversations, "import")

    assert result.success
    contents = [(tmp_path / path).read_text(encoding="utf-8") for path in set(result.file_paths)]
    assert len(contents) == 2
    assert any("FIRST_CONVERSATION" in content for content in contents)
    assert any("SECOND_CONVERSATION" in content for content in contents)


@pytest.mark.asyncio
async def test_chatgpt_import_disambiguates_normalized_and_case_collisions(tmp_path: Path):
    """Titles that clean_filename or case folding collapse to one file stay separate.

    Adapted from #2171 by @aloneangel45.
    """
    processor, files = _services(tmp_path)
    importer = ChatGPTImporter(tmp_path, processor, files)

    result = await importer.import_data(
        [
            chatgpt_conversation("slash", "Foo / Bar", "SLASH_CONTENT"),
            chatgpt_conversation("colon", "Foo: Bar", "COLON_CONTENT"),
            chatgpt_conversation("lower", "foo bar", "LOWER_CONTENT"),
        ],
        "import",
    )

    assert result.success
    assert result.conversations == 3
    assert len({path.casefold() for path in result.file_paths}) == 3
    contents = [(tmp_path / path).read_text(encoding="utf-8") for path in result.file_paths]
    assert any("SLASH_CONTENT" in content for content in contents)
    assert any("COLON_CONTENT" in content for content in contents)
    assert any("LOWER_CONTENT" in content for content in contents)


def _path_contents(root: Path, file_paths: list[str]) -> dict[str, str]:
    return {path: (root / path).read_text(encoding="utf-8") for path in file_paths}


@pytest.mark.asyncio
async def test_chatgpt_import_paths_follow_creation_order_not_export_order(tmp_path: Path):
    """The earliest conversation keeps the plain path in any export order.

    Reverse-order and re-import assertions adapted from #2171 by @aloneangel45.
    """
    conversations = [
        chatgpt_conversation("zzz", "New chat", "EARLIER_CONVERSATION", 1760000000),
        chatgpt_conversation("aaa", "New chat", "LATER_CONVERSATION", 1760000060),
    ]

    forward_root = tmp_path / "forward"
    forward_root.mkdir()
    processor, files = _services(forward_root)
    importer = ChatGPTImporter(forward_root, processor, files)
    forward = await importer.import_data(conversations, "import")
    assert forward.success
    plain_path, suffixed_path = forward.file_paths
    assert suffixed_path == plain_path.removesuffix(".md") + "-aaa.md"
    assert "EARLIER_CONVERSATION" in (forward_root / plain_path).read_text(encoding="utf-8")
    assert "LATER_CONVERSATION" in (forward_root / suffixed_path).read_text(encoding="utf-8")

    # Re-importing the same export updates the same files instead of adding more.
    again = await importer.import_data(conversations, "import")
    assert again.file_paths == forward.file_paths
    assert len(list((forward_root / "import").glob("*.md"))) == 2

    # The reversed export maps each conversation to the same path.
    reversed_root = tmp_path / "reversed"
    reversed_root.mkdir()
    processor, files = _services(reversed_root)
    reversed_result = await ChatGPTImporter(reversed_root, processor, files).import_data(
        list(reversed(conversations)), "import"
    )
    assert reversed_result.success
    assert _path_contents(reversed_root, reversed_result.file_paths) == _path_contents(
        forward_root, forward.file_paths
    )


@pytest.mark.asyncio
async def test_claude_import_keeps_colliding_conversations(tmp_path: Path):
    processor, files = _services(tmp_path)
    importer = ClaudeConversationsImporter(tmp_path, processor, files)

    result = await importer.import_data(
        [
            claude_conversation("abc", "New chat", "FIRST_CONVERSATION"),
            claude_conversation("other", "New chat", "SECOND_CONVERSATION"),
        ],
        "import",
    )

    assert result.success
    contents = [(tmp_path / path).read_text(encoding="utf-8") for path in set(result.file_paths)]
    assert len(contents) == 2
    assert any("FIRST_CONVERSATION" in content for content in contents)
    assert any("SECOND_CONVERSATION" in content for content in contents)


@pytest.mark.asyncio
async def test_claude_import_paths_follow_creation_order_not_export_order(tmp_path: Path):
    """The earliest Claude conversation keeps the plain path in any export order.

    Reverse-order assertion adapted from #2171 by @aloneangel45.
    """
    conversations = [
        claude_conversation("zzz", "New chat", "EARLIER_CONVERSATION", "2025-10-09T12:00:00Z"),
        claude_conversation("aaa", "New chat", "LATER_CONVERSATION", "2025-10-09T12:05:00Z"),
    ]

    forward_root = tmp_path / "forward"
    forward_root.mkdir()
    processor, files = _services(forward_root)
    forward = await ClaudeConversationsImporter(forward_root, processor, files).import_data(
        conversations, "import"
    )
    assert forward.file_paths == [
        "import/20251009-New_chat.md",
        "import/20251009-New_chat-aaa.md",
    ]

    reversed_root = tmp_path / "reversed"
    reversed_root.mkdir()
    processor, files = _services(reversed_root)
    reversed_result = await ClaudeConversationsImporter(
        reversed_root, processor, files
    ).import_data(list(reversed(conversations)), "import")
    assert _path_contents(reversed_root, reversed_result.file_paths) == _path_contents(
        forward_root, forward.file_paths
    )
    assert "EARLIER_CONVERSATION" in (forward_root / "import/20251009-New_chat.md").read_text(
        encoding="utf-8"
    )
