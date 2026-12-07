"""bm_changes reads a project's change journal after a position (#2244)."""

import pytest
from fastmcp.exceptions import ToolError

from basic_memory.mcp.tools import bm_changes, bm_move, bm_write


@pytest.mark.asyncio
async def test_json_pages_through_the_journal(client, test_project):
    await bm_write(identifier="drafts/a.md", content="A", project=test_project.name)
    await bm_write(identifier="drafts/b.md", content="B", project=test_project.name)
    await bm_move(identifier="drafts/a.md", destination="final/a.md", project=test_project.name)

    first = await bm_changes(limit=2, output_format="json", project=test_project.name)
    assert isinstance(first, dict)
    rest = await bm_changes(
        after=first["next_after"], output_format="json", project=test_project.name
    )
    assert isinstance(rest, dict)

    assert first["has_more"] is True
    assert [c["file_path"] for c in first["changes"]] == ["drafts/a.md", "drafts/b.md"]
    [moved] = rest["changes"]
    assert (moved["operation"], moved["previous_file_path"], moved["file_path"]) == (
        "moved",
        "drafts/a.md",
        "final/a.md",
    )
    assert rest["has_more"] is False
    assert rest["next_after"] == rest["head"] == moved["position"]


@pytest.mark.asyncio
async def test_text_lists_one_line_per_change(client, test_project):
    await bm_write(identifier="notes/a.md", content="A", project=test_project.name)
    await bm_move(identifier="notes/a.md", destination="done/a.md", project=test_project.name)

    text = await bm_changes(project=test_project.name)
    assert isinstance(text, str)
    head, next_after, has_more, created, moved = text.splitlines()

    assert head == "head: 2"
    assert next_after == "next_after: 2"
    assert has_more == "has_more: false"
    assert created.startswith("1 created notes/a.md checksum=")
    assert moved.startswith("2 moved done/a.md (from notes/a.md) checksum=")
    assert moved.endswith("source=api")


@pytest.mark.asyncio
async def test_text_says_when_nothing_is_new(client, test_project):
    text = await bm_changes(project=test_project.name)

    assert text == "head: 0\nnext_after: 0\nhas_more: false\nNo changes after this position."


@pytest.mark.asyncio
async def test_a_position_past_the_head_is_refused_with_the_head(client, test_project):
    with pytest.raises(ToolError, match=r"past the journal's head \(0\)") as raised:
        await bm_changes(after=5, project=test_project.name)

    assert "bm_changes(after=0" in str(raised.value)
