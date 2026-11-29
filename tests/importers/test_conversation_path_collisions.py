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


def chatgpt_conversation(cid: str, title: str | None, text: str) -> dict[str, Any]:
    return {
        "id": cid,
        "title": title,
        "create_time": 1760000000,
        "mapping": {
            "root": {
                "id": "root",
                "parent": None,
                "children": [],
                "message": {
                    "author": {"role": "user"},
                    "create_time": 1760000000,
                    "content": {"content_type": "text", "parts": [text]},
                },
            }
        },
    }


def claude_conversation(uuid: str, name: str, text: str) -> dict[str, Any]:
    return {
        "uuid": uuid,
        "name": name,
        "created_at": "2025-10-09T12:00:00Z",
        "updated_at": "2025-10-09T12:00:00Z",
        "chat_messages": [
            {"sender": "human", "created_at": "2025-10-09T12:00:00Z", "text": text},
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
