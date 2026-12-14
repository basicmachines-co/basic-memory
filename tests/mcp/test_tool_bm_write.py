"""bm_write: path and title addressing, folder case, overwrite guards, refusals (#1831).

These run the real ASGI stack through the shared `client` fixture.
"""

from pathlib import Path
from typing import Any

import asyncio
import frontmatter
import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from sqlalchemy import select

from basic_memory import db
from basic_memory.mcp.clients import KnowledgeClient
from basic_memory.mcp.server import mcp
from basic_memory.mcp.similar_notes import SimilarNote, similar_notes_query
from basic_memory.mcp.tools import bm_edit, bm_read, bm_write
from basic_memory.mcp.tools import write as write_module
from basic_memory.models.write_receipt import WriteReceipt
from basic_memory.schemas.search import SimilarityFloor
from basic_memory.schemas.v2.note_write import NoteLocked, NoteTargetMoved


async def write_json(**arguments: Any) -> dict[str, Any]:
    result = await bm_write(output_format="json", **arguments)
    assert isinstance(result, dict)
    return result


async def write_text(**arguments: Any) -> str:
    result = await bm_write(**arguments)
    assert isinstance(result, str)
    return result


# --- Addressing ---


@pytest.mark.asyncio
async def test_path_write_lands_exactly_there(client, test_project):
    result = await write_json(
        identifier="plans/q4-plan.md", content="# Q4\n\nShip it.", project=test_project.name
    )

    assert result["action"] == "created"
    assert result["file_path"] == "plans/q4-plan.md"
    # No frontmatter title and no `title`: the file name is the title.
    assert result["title"] == "q4-plan"
    assert "requested_file_path" not in result


@pytest.mark.asyncio
async def test_path_write_adds_the_markdown_suffix(client, test_project):
    result = await write_json(identifier="plans/q4", content="Body", project=test_project.name)

    assert result["file_path"] == "plans/q4.md"


@pytest.mark.asyncio
async def test_frontmatter_title_is_kept_over_the_file_name(client, test_project):
    content = "---\ntitle: Quarterly Plan\n---\n\nBody"

    result = await write_json(
        identifier="plans/q4.md", title="Ignored", content=content, project=test_project.name
    )

    assert result["file_path"] == "plans/q4.md"
    assert result["title"] == "Quarterly Plan"


@pytest.mark.asyncio
async def test_title_names_a_path_note_without_frontmatter_title(client, test_project):
    result = await write_json(
        identifier="plans/q4.md", title="Q4 Plan", content="Body", project=test_project.name
    )

    assert result["title"] == "Q4 Plan"
    assert result["file_path"] == "plans/q4.md"


@pytest.mark.asyncio
async def test_title_and_directory_derive_the_file_name(client, test_project):
    result = await write_json(
        title="Weekly Standup", directory="meetings", content="Notes", project=test_project.name
    )

    assert result["file_path"] == "meetings/Weekly Standup.md"


@pytest.mark.asyncio
async def test_project_qualified_path_returns_a_qualified_path(client, test_project):
    result = await write_json(
        identifier=f"{test_project.permalink}/plans/q4.md",
        content="Body",
        project=test_project.name,
    )

    assert result["file_path"] == f"{test_project.permalink}/plans/q4.md"
    note = await bm_read(result["file_path"], project=test_project.name)
    assert isinstance(note, str) and "Body" in note


# --- Folder case (#1796) ---


@pytest.mark.asyncio
async def test_write_into_existing_folder_spelling(client, test_project):
    await bm_write(identifier="Plans/seed.md", content="Seed", project=test_project.name)

    result = await write_json(identifier="plans/q4.md", content="Body", project=test_project.name)
    text = await write_text(identifier="plans/q5.md", content="Body", project=test_project.name)

    assert result["file_path"] == "Plans/q4.md"
    assert result["requested_file_path"] == "plans/q4.md"
    assert text.startswith("Created Plans/q5.md")
    assert "requested: plans/q5.md" in text


@pytest.mark.asyncio
async def test_requested_path_is_returned_in_its_own_spelling(client, test_project):
    """With project supplied, a write path is inside it, and the returned path
    is the project-relative one — the spelling to pass back."""
    await bm_write(identifier="Plans/seed.md", content="Seed", project=test_project.name)

    result = await write_json(identifier="plans/q4.md", content="Body", project=test_project.name)

    assert result["file_path"] == "Plans/q4.md"
    assert result["requested_file_path"] == "plans/q4.md"


@pytest.mark.asyncio
async def test_write_into_a_folder_named_like_the_project_nests_it(client, test_project):
    """A supplied project makes a leading folder a folder (#2219): a path that
    begins with the project's own permalink is not stripped, so the note lands
    in a nested folder and its permalink carries the segment twice."""
    prefix = test_project.permalink

    result = await write_json(
        identifier=f"{prefix}/notes/a.md", content="Body", project=test_project.name
    )

    assert result["file_path"] == f"{prefix}/notes/a.md"
    assert result["permalink"] == f"{prefix}/{prefix}/notes/a"
    assert (Path(test_project.path) / prefix / "notes" / "a.md").exists()


@pytest.mark.asyncio
async def test_a_folder_named_after_another_project_is_a_folder(
    client, test_project, second_project
):
    """A leading folder naming a sibling project stays inside the selected one."""
    prefix = second_project.permalink

    result = await write_json(
        identifier=f"{prefix}/a.md", content="Body", project=test_project.name
    )

    assert result["file_path"] == f"{prefix}/a.md"
    assert (Path(test_project.path) / prefix / "a.md").exists()
    assert not (Path(second_project.path) / "a.md").exists()


@pytest.mark.asyncio
async def test_docs_and_project_docs_note_do_not_collide(client, test_project):
    """'docs/note.md' and '<project>/docs/note.md' are two different notes."""
    prefix = test_project.permalink

    await write_json(
        identifier="docs/note.md", content="The docs folder", project=test_project.name
    )
    await write_json(
        identifier=f"{prefix}/docs/note.md", content="The nested folder", project=test_project.name
    )

    top = await bm_read("docs/note.md", project=test_project.name)
    nested = await bm_read(f"{prefix}/docs/note.md", project=test_project.name)

    assert "The docs folder" in str(top)
    assert "The nested folder" in str(nested)


@pytest.mark.asyncio
async def test_the_returned_path_feeds_back(client, test_project):
    """The path a write returns is the path a read accepts, unchanged."""
    created = await write_json(identifier="notes/x.md", content="Body", project=test_project.name)

    payload = await bm_read(created["file_path"], output_format="json", project=test_project.name)

    assert isinstance(payload, dict)
    assert payload["file_path"] == "notes/x.md"


# --- Overwrite and revision guards ---


@pytest.mark.asyncio
async def test_existing_note_is_refused_without_overwrite(client, test_project):
    await bm_write(identifier="notes/a.md", content="One", project=test_project.name)

    with pytest.raises(ToolError, match="^ALREADY_EXISTS:.*\nTry instead: bm_edit"):
        await bm_write(
            identifier="notes/a.md", content="Two", overwrite=False, project=test_project.name
        )


@pytest.mark.asyncio
async def test_overwrite_replaces_and_reports_the_checksum(client, test_project):
    created = await write_json(identifier="notes/a.md", content="One", project=test_project.name)

    replaced = await write_json(
        identifier="notes/a.md", content="Two", overwrite=True, project=test_project.name
    )

    assert replaced["action"] == "updated"
    assert replaced["checksum"] != created["checksum"]


@pytest.mark.asyncio
async def test_overwrite_replaces_the_body_and_keeps_frontmatter_it_does_not_set(
    client, test_project
):
    # write_note overwrite is a partial writer: it replaces the body and merges the
    # frontmatter, so a key the new content leaves out is kept (#1653).
    await write_json(
        identifier="notes/a.md",
        content="---\ntitle: A\nstatus: draft\nowner: sam\ntags:\n- old\n---\n\nOne",
        project=test_project.name,
    )

    await write_json(
        identifier="notes/a.md",
        content="---\nstatus: final\n---\n\nTwo",
        tags=["new"],
        metadata={"reviewed": True},
        overwrite=True,
        project=test_project.name,
    )

    note = frontmatter.loads((Path(test_project.path) / "notes/a.md").read_text())
    assert note.content == "Two"
    assert note["owner"] == "sam"  # left out of the new content, kept
    assert note["status"] == "final"  # set by the new content
    assert note["tags"] == ["new"]  # set by the argument
    assert note["reviewed"] is True

    # Removing a key is an edit of the frontmatter text, as the manual says.
    await bm_edit(
        identifier="notes/a.md",
        command="find_replace",
        find_text="owner: sam\n",
        content="",
        project=test_project.name,
    )
    edited = frontmatter.loads((Path(test_project.path) / "notes/a.md").read_text())
    assert "owner" not in edited.metadata


@pytest.mark.asyncio
async def test_replace_frontmatter_drops_keys_the_write_does_not_supply(client, test_project):
    # A caller that owns the whole document opts out of the merge (#2242).
    created = await write_json(
        identifier="notes/a.md",
        content="---\ntitle: A\nstatus: draft\nowner: sam\ntags:\n- old\n---\n\nOne",
        project=test_project.name,
    )

    replaced = await write_json(
        identifier="notes/a.md",
        content="---\nstatus: final\n---\n\nTwo",
        note_type="plan",
        tags=["new"],
        metadata={"reviewed": True},
        overwrite=True,
        replace_frontmatter=True,
        project=test_project.name,
    )

    note = frontmatter.loads((Path(test_project.path) / "notes/a.md").read_text())
    assert note.content == "Two"
    assert "owner" not in note.metadata  # left out of the write, dropped
    assert note.metadata == {
        # Identity is always written; the permalink stays the note's own.
        "title": "a",
        "type": "plan",
        "permalink": created["permalink"],
        "status": "final",
        "tags": ["new"],
        "reviewed": True,
    }
    assert replaced["permalink"] == created["permalink"]


@pytest.mark.asyncio
async def test_replace_frontmatter_without_overwrite_leaves_an_existing_note(client, test_project):
    await write_json(
        identifier="notes/a.md",
        content="---\nowner: sam\n---\n\nOne",
        project=test_project.name,
    )
    path = Path(test_project.path) / "notes/a.md"
    before = path.read_bytes()

    with pytest.raises(ToolError, match="^ALREADY_EXISTS:"):
        await bm_write(
            identifier="notes/a.md",
            content="Two",
            overwrite=False,
            replace_frontmatter=True,
            project=test_project.name,
        )

    assert path.read_bytes() == before


@pytest.mark.asyncio
async def test_expected_checksum_replaces_only_the_revision_read(client, test_project):
    created = await write_json(identifier="notes/a.md", content="One", project=test_project.name)

    with pytest.raises(ToolError, match=f"^REVISION_CONFLICT:.*{created['checksum']}"):
        await bm_write(
            identifier="notes/a.md",
            content="Two",
            expected_checksum="stale",
            project=test_project.name,
        )
    # expected_checksum implies overwrite.
    replaced = await write_json(
        identifier="notes/a.md",
        content="Two",
        expected_checksum=created["checksum"],
        project=test_project.name,
    )
    assert replaced["action"] == "updated"


@pytest.mark.asyncio
async def test_expected_checksum_for_a_missing_note(client, test_project):
    with pytest.raises(ToolError, match="^REVISION_CONFLICT: .*was deleted since you read it"):
        await bm_write(
            identifier="notes/new.md",
            content="Body",
            expected_checksum="abc",
            project=test_project.name,
        )


@pytest.mark.asyncio
async def test_refusals_carry_json_codes(client, test_project):
    await bm_write(identifier="notes/a.md", content="One", project=test_project.name)

    with pytest.raises(ToolError, match='"error": "ALREADY_EXISTS"'):
        await bm_write(
            identifier="notes/a.md",
            content="Two",
            overwrite=False,
            output_format="json",
            project=test_project.name,
        )


# --- Content details ---


@pytest.mark.asyncio
async def test_tags_and_metadata_land_in_frontmatter(client, test_project):
    await bm_write(
        identifier="notes/tagged.md",
        content="Body",
        tags="a,b",
        metadata={"status": "draft"},
        project=test_project.name,
    )

    text = await bm_read("notes/tagged.md", project=test_project.name)
    assert isinstance(text, str)
    assert "status: draft" in text and "- a" in text and "- b" in text


@pytest.mark.asyncio
async def test_root_path_and_blank_frontmatter_title(client, test_project):
    result = await write_json(
        identifier="top.md", content="---\ntitle: ''\n---\nBody", project=test_project.name
    )

    assert result["file_path"] == "top.md"
    assert result["title"] == "top"


@pytest.mark.asyncio
async def test_frontmatter_without_title_and_unresolved_relations(client, test_project):
    text = await write_text(
        identifier="notes/linked.md",
        content="---\nstatus: draft\n---\n\n- relates_to [[No Such Note]]",
        project=test_project.name,
    )

    assert "title: linked" in text
    assert "relations:" not in text
    note = await bm_read("notes/linked.md", project=test_project.name)
    assert isinstance(note, str) and "relates_to [[No Such Note]]" in note


@pytest.mark.asyncio
async def test_malformed_frontmatter_is_an_argument_error(client, test_project):
    with pytest.raises(
        ToolError, match="(?s)^INVALID_ARGUMENTS: Invalid YAML.*Nothing was written"
    ):
        await bm_write(
            identifier="notes/bad.md",
            content="---\ntitle: [unclosed\n---\nbody",
            project=test_project.name,
        )


@pytest.mark.asyncio
async def test_unanswered_write_is_an_unknown_outcome(client, test_project, monkeypatch):
    async def lost(*_args: Any, **_kwargs: Any) -> None:
        error = ToolError("timed out")
        error.__cause__ = httpx.ReadTimeout("timed out")
        raise error

    monkeypatch.setattr(KnowledgeClient, "write_note", lost)
    with pytest.raises(ToolError, match="^OUTCOME_UNKNOWN: .*\nTry instead: bm_read"):
        await bm_write(identifier="notes/a.md", content="Body", project=test_project.name)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "pattern"),
    [
        (
            NoteTargetMoved(
                external_id="abc", title="A", file_path="moved/a.md", permalink="moved/a"
            ),
            r"^ALREADY_EXISTS: .*moved to 'moved/a.md'.*\nTry instead: bm_read\(identifier='moved/a.md', project=",
        ),
        (NoteLocked(message="Note is locked for review."), "^LOCKED: Note is locked"),
    ],
)
async def test_typed_refusals(client, test_project, monkeypatch, outcome, pattern):
    async def answer(*_args: Any, **_kwargs: Any) -> Any:
        return outcome

    monkeypatch.setattr(KnowledgeClient, "write_note", answer)
    with pytest.raises(ToolError, match=pattern):
        await bm_write(
            identifier="notes/a.md", content="Body", overwrite=True, project=test_project.name
        )


# --- Similar-note advisory ---


@pytest.mark.asyncio
async def test_similar_notes_are_listed_as_advice(client, test_project, monkeypatch):
    async def neighbors(*_args: Any, **_kwargs: Any) -> list[SimilarNote]:
        return [SimilarNote(title="Old Plan", permalink="notes/old-plan", file_path="notes/o.md")]

    monkeypatch.setattr(write_module, "find_similar_notes", neighbors)
    text = await write_text(identifier="notes/new.md", content="Body", project=test_project.name)
    payload = await write_json(
        identifier="notes/newer.md", content="Body", project=test_project.name
    )

    assert "## Similar existing notes" in text
    assert "- Old Plan (`notes/o.md`)" in text
    assert "Ask the user whether to merge it into `notes/o.md`" in text
    assert payload["similar_notes"][0]["title"] == "Old Plan"


@pytest.mark.asyncio
async def test_similar_notes_advice_spells_out_no_tool_calls(client, test_project, monkeypatch):
    """The advisory informs; it must not hand the agent edit or delete calls to run (#2011)."""

    async def neighbors(*_args: Any, **_kwargs: Any) -> list[SimilarNote]:
        return [SimilarNote(title="Old Plan", permalink="notes/old-plan", file_path="notes/o.md")]

    monkeypatch.setattr(write_module, "find_similar_notes", neighbors)
    text = await write_text(identifier="notes/new.md", content="Body", project=test_project.name)

    section = text[text.index("## Similar existing notes") :]
    for call in ("bm_edit(", "bm_delete(", "bm_write(", "bm_move("):
        assert call not in section


@pytest.mark.asyncio
async def test_similar_notes_name_the_routed_path(client, test_project, monkeypatch):
    async def neighbors(*_args: Any, **_kwargs: Any) -> list[SimilarNote]:
        return [SimilarNote(title="Old Plan", permalink="notes/old-plan", file_path="notes/o.md")]

    monkeypatch.setattr(write_module, "find_similar_notes", neighbors)
    text = await write_text(identifier="notes/new.md", content="Body", project=test_project.name)
    payload = await write_json(
        identifier="notes/newer.md", content="Body", project=test_project.name
    )

    assert "Ask the user whether to merge it into `notes/o.md`" in text
    assert payload["similar_notes"][0]["file_path"] == "notes/o.md"


@pytest.mark.asyncio
async def test_a_failed_probe_does_not_fail_the_write(client, test_project, monkeypatch):
    async def declined(*_args: Any, **_kwargs: Any) -> list[SimilarNote]:
        raise ToolError("semantic search is disabled")

    monkeypatch.setattr(write_module, "find_similar_notes", declined)
    result = await write_json(identifier="notes/a.md", content="Body", project=test_project.name)

    assert result["action"] == "created"
    assert result["similar_notes"] == []


@pytest.mark.asyncio
async def test_a_timed_out_probe_does_not_fail_the_write(client, test_project, monkeypatch):
    """An in-process TimeoutError in the advisory search keeps the accepted write (#1886)."""
    original_request = httpx.AsyncClient.request

    async def search_times_out(self, method, url, *args, **kwargs):
        if method == "QUERY" and "/search" in str(url):
            raise TimeoutError
        return await original_request(self, method, url, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "request", search_times_out)
    result = await write_json(identifier="notes/a.md", content="Body", project=test_project.name)

    assert result["action"] == "created"
    assert result["similar_notes"] == []
    read_back = await bm_read(identifier="notes/a.md", project=test_project.name)
    assert "Body" in str(read_back)


@pytest.mark.asyncio
async def test_a_database_error_in_the_probe_does_not_fail_the_write(
    client, test_project, monkeypatch
):
    """A server-side exception from the in-process search keeps the accepted write (#2065).

    Through the local ASGI transport an exception raised while serving the search
    reaches the probe as itself, not as an HTTP 500, so it is not a ToolError.
    """
    from sqlalchemy.exc import OperationalError

    from basic_memory.services.search_service import SearchService

    calls = 0

    async def search_fails_in_sqlite(self, *args: Any, **kwargs: Any):
        nonlocal calls
        calls += 1
        raise OperationalError(
            "WITH vector_matches AS MATERIALIZED (...)",
            {},
            Exception(
                "An illegal WHERE constraint was provided on a vec0 auxiliary "
                "column in a KNN query."
            ),
        )

    # Raised by the server's search service, so it travels through the search route
    # and the local ASGI transport exactly as the vec0 error in #2065 did.
    monkeypatch.setattr(SearchService, "search", search_fails_in_sqlite)
    result = await write_json(identifier="notes/a.md", content="Body", project=test_project.name)

    assert calls == 1
    assert result["action"] == "created"
    assert result["similar_notes"] == []
    read_back = await bm_read(identifier="notes/a.md", project=test_project.name)
    assert "Body" in str(read_back)


@pytest.mark.asyncio
async def test_a_programming_error_in_the_probe_still_fails_fast(client, test_project, monkeypatch):
    """Only database failures are absorbed; a defect in the probe itself surfaces."""

    async def probe_has_a_bug(*_args: Any, **_kwargs: Any) -> list[SimilarNote]:
        raise ValueError("probe defect")

    monkeypatch.setattr(write_module, "find_similar_notes", probe_has_a_bug)
    with pytest.raises(Exception, match="probe defect"):
        await write_json(identifier="notes/a.md", content="Body", project=test_project.name)


# --- Refusals ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "code", "message"),
    [
        ({"identifier": "a.md", "directory": "notes"}, "INVALID_ARGUMENTS", "not both"),
        ({"title": "A"}, "INVALID_ARGUMENTS", "Say where the note goes"),
        ({"directory": "notes"}, "INVALID_ARGUMENTS", "Say where the note goes"),
        (
            {"identifier": "a.md", "expected_checksum": "x", "overwrite": False},
            "INVALID_ARGUMENTS",
            "needs overwrite=true",
        ),
        ({"identifier": "data.json"}, "UNSUPPORTED", "not a Markdown file name"),
        ({"identifier": "../escape.md"}, "OUTSIDE_PROJECT", "outside the project"),
        ({"title": "A", "directory": "../up"}, "OUTSIDE_PROJECT", "outside the project"),
        ({"identifier": "notes/"}, "INVALID_ARGUMENTS", "not a note file"),
        ({"identifier": "C++/plan.md"}, "INVALID_ARGUMENTS", "would be written as 'C'"),
        ({"title": "A", "directory": "a@b"}, "INVALID_ARGUMENTS", "would be written as 'ab'"),
    ],
)
async def test_invalid_arguments(client, test_project, arguments, code, message):
    with pytest.raises(ToolError, match=f"^{code}: .*{message}"):
        await bm_write(content="Body", project=test_project.name, **arguments)


@pytest.mark.asyncio
async def test_markdown_suffix_is_kept(client, test_project):
    result = await write_json(
        identifier="notes/plan.markdown", content="Body", project=test_project.name
    )

    assert result["file_path"] == "notes/plan.markdown"


@pytest.mark.asyncio
async def test_existing_note_hint_names_the_qualified_path(client, test_project):
    prefix = test_project.permalink
    await bm_write(identifier=f"{prefix}/notes/a.md", content="One", project=test_project.name)

    with pytest.raises(ToolError, match=f"bm_edit\\(identifier='{prefix}/notes/a.md'"):
        await bm_write(
            identifier=f"{prefix}/notes/a.md",
            content="Two",
            overwrite=False,
            project=test_project.name,
        )


def test_similar_note_probe_leaves_the_floor_to_the_server() -> None:
    """The advisory floor is model-specific, so the server that embeds decides it (#1982)."""
    query = similar_notes_query("Plan", "# Plan\n\nShip it.")

    assert query.similarity_floor == SimilarityFloor.SIMILAR_NOTES
    assert query.min_similarity is None


@pytest.mark.asyncio
@pytest.mark.parametrize("note_type", ["", "x" * 201])
async def test_note_type_is_validated_as_an_argument(client, test_project, note_type):
    """An empty or overlong note_type is an argument error naming the parameter."""
    async with Client(mcp) as mcp_client:
        result = await mcp_client.call_tool(
            "bm_write",
            {
                "identifier": "notes/typed.md",
                "content": "# Typed",
                "note_type": note_type,
                "project": test_project.name,
            },
            raise_on_error=False,
        )
    assert result.is_error
    assert "note_type" in result.content[0].text  # pyright: ignore[reportAttributeAccessIssue]
    with pytest.raises(ToolError, match="^NOT_FOUND:"):
        await bm_read(identifier="notes/typed.md", project=test_project.name)


# --- Retried writes ---


@pytest.mark.asyncio
async def test_repeating_an_identical_write_reports_unchanged(client, test_project):
    first = await write_json(
        identifier="notes/plan.md", content="# Plan\n\n- ship it\n", project=test_project.name
    )

    second = await write_json(
        identifier="notes/plan.md", content="# Plan\n\n- ship it\n", project=test_project.name
    )

    assert second["action"] == "unchanged"
    assert second["file_path"] == first["file_path"]
    # The checksum is the note that is already there, so the caller can go on from it.
    assert second["checksum"] == first["checksum"]
    assert second["replayed"] is False


@pytest.mark.asyncio
async def test_an_unchanged_write_says_the_content_was_already_saved(client, test_project):
    content = "# Plan\n"

    await write_text(identifier="notes/plan.md", content=content, project=test_project.name)
    repeated = await write_text(
        identifier="notes/plan.md", content=content, project=test_project.name
    )

    assert repeated.startswith(
        "Already written: notes/plan.md. This content was already saved; nothing changed."
    )


@pytest.mark.asyncio
async def test_repeating_an_identical_write_with_frontmatter_reports_unchanged(
    client, test_project
):
    content = "---\ntitle: Plan\nstatus: draft\ntags:\n  - plan\n---\n\n# Plan\n\n- ship it\n"

    first = await write_json(identifier="notes/plan.md", content=content, project=test_project.name)
    second = await write_json(
        identifier="notes/plan.md", content=content, project=test_project.name
    )

    assert second["action"] == "unchanged"
    assert second["checksum"] == first["checksum"]


@pytest.mark.asyncio
async def test_a_write_that_differs_is_still_refused(client, test_project):
    await bm_write(identifier="notes/a.md", content="One", project=test_project.name)

    with pytest.raises(ToolError, match="^ALREADY_EXISTS:.*\nTry instead: bm_edit"):
        await bm_write(identifier="notes/a.md", content="One plus more", project=test_project.name)


@pytest.mark.asyncio
async def test_a_keyed_write_replays_the_first_result(client, test_project):
    first = await write_json(
        identifier="notes/keyed.md",
        content="# Keyed\n",
        idempotency_key="write-once",
        project=test_project.name,
    )

    second = await write_json(
        identifier="notes/keyed.md",
        content="# Keyed\n",
        idempotency_key="write-once",
        project=test_project.name,
    )

    assert first["replayed"] is False
    assert second["action"] == "created"
    assert second["replayed"] is True
    assert second["checksum"] == first["checksum"]


@pytest.mark.asyncio
async def test_a_keyed_write_replay_names_itself_in_text(client, test_project):
    await write_text(
        identifier="notes/keyed.md",
        content="# Keyed\n",
        idempotency_key="write-once",
        project=test_project.name,
    )

    repeated = await write_text(
        identifier="notes/keyed.md",
        content="# Keyed\n",
        idempotency_key="write-once",
        project=test_project.name,
    )

    assert repeated.startswith("Created notes/keyed.md")
    assert "already applied (same idempotency_key)" in repeated


@pytest.mark.asyncio
async def test_reusing_a_write_key_for_another_payload_is_refused(client, test_project):
    await write_json(
        identifier="notes/keyed.md",
        content="# Keyed\n",
        idempotency_key="write-once",
        project=test_project.name,
    )

    with pytest.raises(ToolError, match="IDEMPOTENCY_KEY_REUSED"):
        await bm_write(
            identifier="notes/keyed.md",
            content="# Different\n",
            idempotency_key="write-once",
            project=test_project.name,
        )

    assert "Different" not in (await bm_read("notes/keyed.md", project=test_project.name))


@pytest.mark.asyncio
async def test_a_raised_keyed_write_releases_its_receipt(client, test_project):
    project_name = test_project.name

    # Unparsable frontmatter fails inside the write transaction, after the key is claimed.
    with pytest.raises(ToolError):
        await bm_write(
            identifier="notes/x.md",
            content="---\ntitle: [unclosed\n---\n\nbody\n",
            idempotency_key="raise-then-retry",
            project=project_name,
        )

    # The claim was released, so the corrected retry runs as a first call instead of
    # answering IN_PROGRESS for the takeover window or reusing a refusal.
    retried = await write_json(
        identifier="notes/x.md",
        content="# X\n",
        idempotency_key="raise-then-retry",
        project=project_name,
    )

    assert retried["action"] == "created"
    assert retried["replayed"] is False


@pytest.mark.asyncio
async def test_reusing_a_write_key_against_another_target_is_refused(client, test_project):
    project_name = test_project.name

    await write_json(
        identifier="notes/one.md",
        content="# Same\n",
        idempotency_key="one-at-a-time",
        project=project_name,
    )

    # Same key and same content, but another file path: a different request.
    with pytest.raises(ToolError, match="IDEMPOTENCY_KEY_REUSED"):
        await bm_write(
            identifier="notes/two.md",
            content="# Same\n",
            idempotency_key="one-at-a-time",
            project=project_name,
        )

    # Refused means refused: the other path was not written.
    with pytest.raises(ToolError):
        await bm_read("notes/two.md", project=project_name)


@pytest.mark.asyncio
async def test_concurrent_identical_keyed_writes_answer_once(client, test_project):
    project_name = test_project.name

    async def attempt() -> dict[str, Any]:
        return await write_json(
            identifier="notes/race.md",
            content="# Race\n",
            idempotency_key="race-the-write",
            project=project_name,
        )

    results = await asyncio.gather(attempt(), attempt(), return_exceptions=True)

    written = [result for result in results if isinstance(result, dict)]
    refused = [result for result in results if isinstance(result, ToolError)]
    assert len(written) + len(refused) == 2
    # The loser either replays the winner's outcome or is told the key is in flight.
    assert all("IN_PROGRESS" in str(error) for error in refused)
    assert written
    if len(written) == 2:
        assert sorted(result["replayed"] for result in written) == [False, True]
    assert str(await bm_read("notes/race.md", project=project_name)).count("# Race") == 1


@pytest.mark.asyncio
async def test_a_refused_keyed_write_records_no_receipt(client, test_project, session_maker):
    project_name = test_project.name
    await write_json(identifier="notes/refused.md", content="# First\n", project=project_name)

    # Different content, no overwrite, so the write refuses after claiming the key.
    with pytest.raises(ToolError, match="ALREADY_EXISTS"):
        await write_json(
            identifier="notes/refused.md",
            content="# Second\n",
            idempotency_key="refused-then-retried",
            project=project_name,
        )

    # A refusal records nothing, so the next caller of the key is never handed an empty
    # outcome to replay.
    async with db.scoped_session(session_maker) as session:
        receipts = await session.execute(
            select(WriteReceipt).where(WriteReceipt.idempotency_key == "refused-then-retried")
        )
        assert receipts.scalars().all() == []

    # The corrected retry runs instead of replaying a refusal.
    retried = await write_json(
        identifier="notes/refused.md",
        content="# Second\n",
        overwrite=True,
        idempotency_key="refused-then-retried",
        project=project_name,
    )

    assert retried["action"] == "updated"
    assert retried["replayed"] is False

    # The retry did record its own receipt, which shows the query above read the same
    # database the app writes to.
    async with db.scoped_session(session_maker) as session:
        recorded = (
            (
                await session.execute(
                    select(WriteReceipt).where(
                        WriteReceipt.idempotency_key == "refused-then-retried"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert [(row.status, row.operation) for row in recorded] == [("done", "write")]


@pytest.mark.asyncio
async def test_repeating_a_write_with_a_content_type_reports_unchanged(client, test_project):
    # The content's own `type:` is what the note is stored with, so the retry must compare
    # against it and not against the argument's default.
    content = "---\ntype: plan\n---\n\n- [goal] ship\n"

    first = await write_json(
        identifier="plans/launch.md", content=content, project=test_project.name
    )
    second = await write_json(
        identifier="plans/launch.md", content=content, project=test_project.name
    )

    assert second["action"] == "unchanged"
    assert second["checksum"] == first["checksum"]


@pytest.mark.asyncio
async def test_repeating_an_identical_empty_write_reports_unchanged(client, test_project):
    first = await write_json(identifier="notes/e.md", content="", project=test_project.name)
    second = await write_json(identifier="notes/e.md", content="", project=test_project.name)

    assert second["action"] == "unchanged"
    assert second["checksum"] == first["checksum"]


@pytest.mark.asyncio
async def test_a_write_that_only_changes_the_permalink_is_still_refused(client, test_project):
    content = "---\npermalink: first-permalink\n---\n\nBody\n"
    await write_json(identifier="notes/keyed.md", content=content, project=test_project.name)

    # The body is identical, but the content names another permalink, so this write would
    # change the note. Reporting it unchanged would leave the old permalink in place.
    with pytest.raises(ToolError, match="ALREADY_EXISTS"):
        await bm_write(
            identifier="notes/keyed.md",
            content="---\npermalink: second-permalink\n---\n\nBody\n",
            project=test_project.name,
        )

    text = await bm_read("notes/keyed.md", project=test_project.name)
    assert isinstance(text, str)
    assert "first-permalink" in text
    assert "second-permalink" not in text

    # The same permalink and body is still a write that changes nothing.
    again = await write_json(
        identifier="notes/keyed.md", content=content, project=test_project.name
    )
    assert again["action"] == "unchanged"


@pytest.mark.asyncio
async def test_a_replay_answers_with_the_revision_it_reads(client, test_project):
    first = await write_json(
        identifier="notes/coherent.md",
        content="# One\n",
        idempotency_key="coherent-replay",
        project=test_project.name,
    )

    # Another writer moves the note on after the keyed call answered.
    moved_on = await write_json(
        identifier="notes/coherent.md",
        content="# Two\n",
        overwrite=True,
        project=test_project.name,
    )

    replayed = await write_json(
        identifier="notes/coherent.md",
        content="# One\n",
        idempotency_key="coherent-replay",
        project=test_project.name,
    )

    # The receipt holds no note content, so the replay reads the note as it is. The checksum
    # it answers with is the revision that content belongs to, never the older one.
    assert replayed["replayed"] is True
    assert replayed["checksum"] == moved_on["checksum"]
    assert replayed["checksum"] != first["checksum"]
