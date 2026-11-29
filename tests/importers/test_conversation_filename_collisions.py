"""Regression tests preventing filename collisions across conversation imports."""

from pathlib import Path

import pytest

from basic_memory.importers.chatgpt_importer import ChatGPTImporter
from basic_memory.importers.claude_conversations_importer import ClaudeConversationsImporter
from basic_memory.markdown.entity_parser import EntityParser
from basic_memory.markdown.markdown_processor import MarkdownProcessor
from basic_memory.services.file_service import FileService


def _chatgpt_conversation(cid: str | None, title: str | None, text: str) -> dict:
    chat: dict = {
        "create_time": 1760000000,
        "mapping": {
            "root": {
                "id": "root",
                "parent": None,
                "children": ["msg-1"],
                "message": None,
            },
            "msg-1": {
                "id": "msg-1",
                "parent": "root",
                "children": [],
                "message": {
                    "id": "msg-1",
                    "author": {"role": "user"},
                    "create_time": 1760000000,
                    "content": {"content_type": "text", "parts": [text]},
                },
            },
        },
    }
    if cid is not None:
        chat["id"] = cid
    if title is not None:
        chat["title"] = title
    return chat


def _setup_services(tmp_path: Path) -> tuple[MarkdownProcessor, FileService]:
    parser = EntityParser(base_path=tmp_path)
    processor = MarkdownProcessor(entity_parser=parser)
    files = FileService(base_path=tmp_path, markdown_processor=processor)
    return processor, files


@pytest.mark.asyncio
async def test_chatgpt_import_disambiguates_untitled_and_titled_collision(tmp_path: Path):
    """An untitled fallback and a matching explicit title must not overwrite each other."""
    processor, files = _setup_services(tmp_path)
    importer = ChatGPTImporter(tmp_path, processor, files)

    conversations = [
        _chatgpt_conversation("abc", None, "FIRST_CONVERSATION"),
        _chatgpt_conversation("other", "Untitled conversation abc", "SECOND_CONVERSATION"),
    ]
    result = await importer.import_data(conversations, "import")

    assert result.success
    assert result.conversations == 2
    assert len(result.file_paths) == 2
    assert len(set(result.file_paths)) == 2

    contents = [(tmp_path / p).read_text(encoding="utf-8") for p in result.file_paths]
    assert any("FIRST_CONVERSATION" in c for c in contents)
    assert any("SECOND_CONVERSATION" in c for c in contents)

    # Re-importing the same export preserves deterministic filenames instead of multiplying files.
    second = await importer.import_data(conversations, "import")
    assert second.file_paths == result.file_paths

    # Re-importing in reversed order preserves the same conversation-to-path mapping.
    reversed_tmp = tmp_path / "reversed"
    reversed_tmp.mkdir()
    rev_processor, rev_files = _setup_services(reversed_tmp)
    rev_importer = ChatGPTImporter(reversed_tmp, rev_processor, rev_files)
    reversed_result = await rev_importer.import_data(list(reversed(conversations)), "import")
    assert reversed_result.success
    assert reversed_result.file_paths == list(reversed(result.file_paths))


def test_plan_unique_import_paths_colliding_disambiguator_never_steals_unique_note(tmp_path: Path):
    """A unique entry matching a disambiguated collision path keeps its path in any input order."""
    processor, files = _setup_services(tmp_path)
    importer = ChatGPTImporter(tmp_path, processor, files)

    entries = [
        ("import/note", "abc"),
        ("import/note", "other"),
        ("import/note-abc", "third"),
    ]
    forward = importer.plan_unique_import_paths(entries)
    assert [path for _, path in forward] == [
        "import/note-abc-2.md",
        "import/note-other.md",
        "import/note-abc.md",
    ]
    assert importer.plan_unique_import_paths(list(reversed(entries))) == list(reversed(forward))


@pytest.mark.asyncio
async def test_chatgpt_import_disambiguates_normalized_and_case_collisions(tmp_path: Path):
    """Distinct titles collapsing under clean_filename or case folding stay separate."""
    processor, files = _setup_services(tmp_path)
    importer = ChatGPTImporter(tmp_path, processor, files)

    conversations = [
        _chatgpt_conversation(None, "Foo / Bar", "SLASH_CONTENT"),
        _chatgpt_conversation(None, "Foo: Bar", "COLON_CONTENT"),
        _chatgpt_conversation(None, "foo bar", "LOWER_CONTENT"),
    ]
    result = await importer.import_data(conversations, "import")

    assert result.success
    assert result.conversations == 3
    assert len({p.casefold() for p in result.file_paths}) == 3

    contents = [(tmp_path / p).read_text(encoding="utf-8") for p in result.file_paths]
    assert any("SLASH_CONTENT" in c for c in contents)
    assert any("COLON_CONTENT" in c for c in contents)
    assert any("LOWER_CONTENT" in c for c in contents)


@pytest.mark.asyncio
async def test_claude_conversations_import_disambiguates_colliding_names(tmp_path: Path):
    """Colliding Claude conversation filenames stay distinct instead of overwriting."""
    processor, files = _setup_services(tmp_path)
    importer = ClaudeConversationsImporter(tmp_path, processor, files)

    def _msg(text: str) -> list[dict]:
        return [
            {
                "uuid": "m1",
                "sender": "human",
                "created_at": "2025-01-15T10:00:00Z",
                "text": text,
                "content": [{"type": "text", "text": text}],
                "attachments": [],
            }
        ]

    conversations = [
        {
            "uuid": "abc",
            "name": "",
            "created_at": "2025-01-15T10:00:00Z",
            "updated_at": "2025-01-15T10:05:00Z",
            "chat_messages": _msg("FIRST_CLAUDE"),
        },
        {
            "uuid": "other",
            "name": "Conversation abc",
            "created_at": "2025-01-15T10:10:00Z",
            "updated_at": "2025-01-15T10:15:00Z",
            "chat_messages": _msg("SECOND_CLAUDE"),
        },
    ]

    result = await importer.import_data(conversations, "claude")
    assert result.success
    assert result.conversations == 2
    assert len(set(result.file_paths)) == 2

    contents = [(tmp_path / p).read_text(encoding="utf-8") for p in result.file_paths]
    assert any("FIRST_CLAUDE" in c for c in contents)
    assert any("SECOND_CLAUDE" in c for c in contents)

    # Re-importing in reversed order keeps each conversation on the same output path.
    reversed_tmp = tmp_path / "reversed_claude"
    reversed_tmp.mkdir()
    rev_processor, rev_files = _setup_services(reversed_tmp)
    rev_importer = ClaudeConversationsImporter(reversed_tmp, rev_processor, rev_files)
    reversed_result = await rev_importer.import_data(list(reversed(conversations)), "claude")
    assert reversed_result.success
    assert reversed_result.file_paths == list(reversed(result.file_paths))
