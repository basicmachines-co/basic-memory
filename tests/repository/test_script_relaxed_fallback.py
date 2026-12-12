"""Script fallback regressions across search backends."""

from datetime import datetime, timezone

import pytest

from basic_memory.repository.search_index_row import SearchIndexRow


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "content"),
    [
        ("適者/生存", "生存"),
        ("SPEC 16 顯示器 邊緣", "SPEC 16 邊緣"),
        ("OpenAI GPT 適者/生存", "OpenAI GPT 生存"),
        ("顯示器 邊緣/面板 磁感測", "面板"),
    ],
)
async def test_relaxed_search_keeps_script_token_groups_intact(
    search_repository,
    query: str,
    content: str,
) -> None:
    now = datetime.now(timezone.utc)
    await search_repository.index_item(
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=2200,
            type="entity",
            file_path="notes/script-token-decoy.md",
            title="Script token decoy",
            content_stems=content,
            content_snippet=content,
            permalink="notes/script-token-decoy",
            created_at=now,
            updated_at=now,
        )
    )

    assert await search_repository.search(query, allow_relaxed=True) == []
