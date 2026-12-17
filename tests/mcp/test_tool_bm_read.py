"""bm_read: notes whole and sliced, metadata reads, non-note files, refusals (#1830).

These run the real ASGI stack through the shared `client` fixture.
"""

import io
from contextlib import nullcontext
import json
from typing import Any

import pytest
import pytest_asyncio
from fastmcp import Client
from fastmcp.exceptions import ToolError
from mcp.types import EmbeddedResource, ImageContent
from PIL import Image as PILImage

from basic_memory import db
from basic_memory.index.local_project import LocalProjectIndexRunner
from basic_memory.mcp.server import mcp
from basic_memory.mcp.tools import bm_read, bm_write
from basic_memory.workspace_context import workspace_permalink_context

LONG_NOTE = "\n".join(
    ["# Plan", "", "## Goals", "- [goal] ship 1.0", "", "## Decisions"]
    + [
        f"Decision paragraph {n} with enough words to count against a token budget."
        for n in range(60)
    ]
)


# A source text kept verbatim beside the notes, read a range at a time.
SOURCE_TEXT = "CHAPTER 1\nLoomings.\nCall me Ishmael.\nCHAPTER 2\nThe Carpet-Bag.\n"


async def read_text(identifier: str, **arguments: Any) -> str:
    result = await bm_read(identifier, **arguments)
    assert isinstance(result, str)
    return result


async def read_json(identifier: str, **arguments: Any) -> dict[str, Any]:
    result = await bm_read(identifier, output_format="json", **arguments)
    assert isinstance(result, dict)
    return result


async def _write(project_name: str, title: str, content: str, directory: str = "notes") -> None:
    await bm_write(title=title, directory=directory, content=content, project=project_name)


@pytest_asyncio.fixture
async def non_note_files(project_repository, session_maker, test_project, test_files):
    """A PNG, a PDF, a GIF, a JSON and a plain-text file, indexed into the test project."""
    gif = io.BytesIO()
    PILImage.new("RGB", (4, 4), "red").save(gif, format="GIF")
    (test_files["image"].parent / "anim.gif").write_bytes(gif.getvalue())
    palette = io.BytesIO()
    PILImage.new("RGB", (4, 4), "blue").convert("P").save(palette, format="PNG")
    (test_files["image"].parent / "palette.png").write_bytes(palette.getvalue())
    (test_files["image"].parent / "data.json").write_text('{"k": 1}')
    (test_files["image"].parent / "source.txt").write_text(SOURCE_TEXT)
    (test_files["image"].parent / "empty.txt").write_text("")
    runner = LocalProjectIndexRunner(
        project_repository=project_repository, session_maker=session_maker
    )
    await runner.index_project(test_project.id, force_full=True)
    return {
        "png": test_files["image"].name,
        "pdf": test_files["pdf"].name,
        "gif": "anim.gif",
        "json": "data.json",
        "palette": "palette.png",
        "txt": "source.txt",
        "empty": "empty.txt",
    }


# --- Whole notes ---


@pytest.mark.asyncio
async def test_whole_note_text_includes_frontmatter_by_default(client, test_project):
    await _write(test_project.name, "Plan", "# Plan\n\nship it")

    text = await read_text("notes/Plan.md", project=test_project.name)

    assert text.startswith("---")
    assert "title: Plan" in text
    assert text.rstrip().endswith("ship it")


@pytest.mark.asyncio
async def test_whole_note_without_frontmatter(client, test_project):
    await _write(test_project.name, "Plan", "# Plan\n\nship it")

    text = await read_text("notes/Plan.md", project=test_project.name, include_frontmatter=False)

    # The blank line that followed the frontmatter stays, as read_note returned it.
    assert text.lstrip("\n").startswith("# Plan")
    assert "title: Plan" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("identifier", ["Plan", "notes/plan", "memory://notes/plan"])
async def test_title_permalink_and_memory_url_resolve(client, test_project, identifier):
    await _write(test_project.name, "Plan", "# Plan\n\nship it")

    payload = await read_json(identifier, project=test_project.name)

    assert payload["file_path"] == "notes/Plan.md"
    assert payload["frontmatter"]["title"] == "Plan"
    assert payload["checksum"]


# --- Slices ---


@pytest.mark.asyncio
async def test_section_read_is_numbered_with_coordinates(client, test_project):
    await _write(test_project.name, "Plan", LONG_NOTE)

    text = await read_text("notes/Plan.md", project=test_project.name, section="Goals")

    assert text.startswith("Lines ")
    assert "- [goal] ship 1.0" in text
    assert "Decision paragraph" not in text


@pytest.mark.asyncio
async def test_line_range_json_carries_continuation(client, test_project):
    await _write(test_project.name, "Plan", LONG_NOTE)

    payload = await read_json("notes/Plan.md", project=test_project.name, start_line=1, end_line=3)

    assert (payload["start_line"], payload["end_line"]) == (1, 3)
    assert payload["content"].splitlines()[0] == "---"
    assert payload["has_more"] is True
    assert (payload["next_start_line"], payload["next_end_line"]) == (4, 6)


@pytest.mark.asyncio
async def test_section_json_at_the_end_has_no_continuation(client, test_project):
    await _write(test_project.name, "Plan", LONG_NOTE)

    payload = await read_json("notes/Plan.md", project=test_project.name, section="Decisions")

    assert payload["has_more"] is False
    assert payload["next_start_line"] is None


@pytest.mark.asyncio
async def test_token_budget_says_where_to_continue(client, test_project):
    await _write(test_project.name, "Plan", LONG_NOTE)

    text = await read_text("notes/Plan.md", project=test_project.name, max_tokens=40)

    assert ", cut at the token budget\n" in text.splitlines(keepends=True)[0]
    assert "(Continue with start_line=" in text
    assert "Decision paragraph 59" not in text


@pytest.mark.asyncio
async def test_first_lines_via_end_line(client, test_project):
    # There is no `head` parameter; end_line alone reads from the top.
    await _write(test_project.name, "Plan", LONG_NOTE)

    text = await read_text("notes/Plan.md", project=test_project.name, end_line=2)

    assert text.startswith("Lines 1-2 of ")


# --- A heading in the identifier (#135) ---

NESTED_NOTE = (
    "# Project Plan\n\n"
    "## Architecture\n\n"
    "### Storage\n\n"
    "SQLite is the default backend.\n\n"
    "### Search\n\n"
    "Full text before embeddings.\n\n"
    "## Budget\n\n"
    "Two engineers.\n"
)


@pytest.mark.asyncio
async def test_a_bare_identifier_reads_the_heading_it_names(client, test_project):
    """`identifier='Project Plan#Architecture'` reads what `section=` reads (#135).

    The heading rules are `section=`'s: child subsections come along, and the next
    peer heading ends the slice.
    """
    await _write(test_project.name, "Project Plan", NESTED_NOTE)

    by_heading = await read_text("Project Plan#Architecture", project=test_project.name)
    by_section = await read_text("Project Plan", project=test_project.name, section="Architecture")

    assert by_heading == by_section
    assert by_heading.startswith("Lines ")
    assert "SQLite is the default backend." in by_heading
    assert "Full text before embeddings." in by_heading
    assert "Two engineers." not in by_heading


@pytest.mark.asyncio
async def test_a_heading_in_the_identifier_reports_the_section_label(client, test_project):
    await _write(test_project.name, "Project Plan", NESTED_NOTE)

    payload = await read_json("Project Plan#Architecture", project=test_project.name)

    assert payload["section"] == "Project Plan/Architecture"
    assert "### Storage" in payload["content"]


@pytest.mark.asyncio
async def test_a_repeated_heading_reads_the_first_and_names_it(client, test_project):
    await _write(
        test_project.name,
        "Plan",
        "# Plan\n\n## Risks\n\nfirst risk\n\n## Risks\n\nsecond risk\n",
    )

    payload = await read_json("Plan#Risks", project=test_project.name)

    assert payload["section"] == "Plan/Risks[0]"
    assert "first risk" in payload["content"]
    assert "second risk" not in payload["content"]


@pytest.mark.asyncio
async def test_an_ambiguous_heading_refuses_naming_the_qualified_paths(client, test_project):
    await _write(
        test_project.name,
        "Plan",
        "# Plan\n\n## Auth\n\n### Decisions\n\nauth decision\n\n"
        "## Storage\n\n### Decisions\n\nstorage decision\n",
    )

    with pytest.raises(ToolError, match="Plan/Auth/Decisions, Plan/Storage/Decisions"):
        await bm_read("Plan#Decisions", project=test_project.name)


@pytest.mark.asyncio
async def test_a_heading_the_note_does_not_have_lists_the_available_ones(client, test_project):
    """A missing heading is the API's 404, guidance and all."""
    await _write(test_project.name, "Plan", "# Plan\n\n## Goals\n\nship it\n")

    with pytest.raises(ToolError, match="Available sections: Plan, Plan/Goals"):
        await bm_read("Plan#Nope", project=test_project.name)


@pytest.mark.asyncio
async def test_a_memory_url_fragment_reads_the_heading(client, test_project):
    """The URL reads the heading when no note carries that literal path spelling."""
    await _write(test_project.name, "Weekly", NESTED_NOTE)

    by_url = await read_text("memory://notes/Weekly#Architecture", project=test_project.name)

    assert "SQLite is the default backend." in by_url
    assert "Two engineers." not in by_url


@pytest.mark.asyncio
async def test_a_qualified_memory_url_reads_the_heading(client, test_project):
    """Removing the fragment re-routes the note part, project prefix and all."""
    await _write(test_project.name, "Project Plan", NESTED_NOTE)

    by_url = await read_text(
        f"memory://{test_project.name}/notes/Project Plan.md#Architecture",
        project=test_project.name,
    )

    assert "SQLite is the default backend." in by_url
    assert "Full text before embeddings." in by_url
    assert "Two engineers." not in by_url


@pytest.mark.asyncio
async def test_a_percent_encoded_heading_reads_the_spelled_one(client, test_project):
    await _write(
        test_project.name,
        "Weekly",
        "# Weekly\n\n## Budget Discussion\n\nnumbers\n\n## Other\n\nprose\n",
    )

    by_url = await read_text("memory://notes/Weekly#Budget%20Discussion", project=test_project.name)
    by_section = await read_text(
        "notes/Weekly.md", project=test_project.name, section="Budget Discussion"
    )

    assert by_url == by_section
    assert "numbers" in by_url


@pytest.mark.asyncio
async def test_a_path_identifier_reads_the_heading_it_names(client, test_project):
    await _write(test_project.name, "Project Plan", NESTED_NOTE)

    by_path = await read_text("notes/Project Plan.md#Budget", project=test_project.name)

    assert "Two engineers." in by_path
    assert "SQLite is the default backend." not in by_path


@pytest.mark.asyncio
async def test_a_heading_and_section_must_name_the_same_thing(client, test_project):
    await _write(test_project.name, "Project Plan", NESTED_NOTE)

    with pytest.raises(ToolError, match="^INVALID_ARGUMENTS: .*Architecture.*Budget"):
        await bm_read("Project Plan#Architecture", project=test_project.name, section="Budget")

    # Naming the same heading twice is not a conflict.
    agreed = await read_text(
        "Project Plan#Architecture", project=test_project.name, section="Architecture"
    )
    assert "SQLite is the default backend." in agreed


@pytest.mark.asyncio
async def test_a_heading_still_runs_the_argument_combinations(client, test_project):
    await _write(test_project.name, "Project Plan", NESTED_NOTE)

    with pytest.raises(ToolError, match="^INVALID_ARGUMENTS: .*section cannot be combined"):
        await bm_read("Project Plan#Budget", project=test_project.name, start_line=1)


@pytest.mark.asyncio
async def test_a_note_named_with_a_hash_reads_whole(client, test_project):
    """A real `#` in a note's name wins over reading it as note plus heading (#135)."""
    await _write(
        test_project.name,
        "C# Notes",
        "# C# Notes\n\n## Patterns\n\nrecords and unions\n\n## Budget\n\ntwo engineers\n",
    )

    payload = await read_json("C# Notes", project=test_project.name)

    assert payload["title"] == "C# Notes"
    assert "section" not in payload
    assert "records and unions" in payload["content"]
    assert "two engineers" in payload["content"]


@pytest.mark.asyncio
async def test_a_memory_url_path_reads_a_hash_named_note_whole(client, test_project):
    """A `memory://` URL is a path spelling, so a `#` note name wins there too (#135).

    The two spellings of one note must agree: `notes/C# Notes.md` reads the note whole,
    so `memory://notes/C# Notes.md` does too, not note `C` plus heading `Notes.md`.
    """
    await _write(test_project.name, "C# Notes", "# C# Notes\n\nrecords and unions\n")
    whole = await read_json("C# Notes", project=test_project.name)

    by_url = await read_json(f"memory://{whole['file_path']}", project=test_project.name)

    assert by_url["file_path"] == whole["file_path"]
    assert by_url["content"] == whole["content"]
    assert "records and unions" in by_url["content"]
    assert "section" not in by_url


@pytest.mark.asyncio
async def test_a_line_range_on_a_hash_note_is_not_a_section_conflict(client, test_project):
    """The argument checks see the resolved section, so this stays a line read (#135)."""
    await _write(test_project.name, "C# Notes", "# C# Notes\n\nfirst\n\n## second\n")

    text = await read_text("C# Notes", project=test_project.name, start_line=1, end_line=1)

    assert text.startswith("Lines 1-1 of ")


@pytest.mark.asyncio
async def test_a_slug_neighbour_does_not_steal_the_heading(client, test_project):
    """`Plan#Budget` reads note `Plan`: `Plan Budget`'s permalink is its slug (#135)."""
    await _write(test_project.name, "Plan", "# Plan\n\n## Budget\n\ntwo engineers\n", directory="")
    await _write(
        test_project.name, "Plan Budget", "# Plan Budget\n\nwhole note prose\n", directory=""
    )

    payload = await read_json("Plan#Budget", project=test_project.name)

    assert payload["section"] == "Plan/Budget"
    assert "two engineers" in payload["content"]
    assert "whole note prose" not in payload["content"]
    by_heading = await read_text("Plan#Budget", project=test_project.name)
    by_section = await read_text("Plan", project=test_project.name, section="Budget")
    assert by_heading == by_section


@pytest.mark.asyncio
async def test_a_heading_with_a_project_separator_reads_that_heading(client, test_project):
    """`::` inside a heading is heading text, not project routing (#135)."""
    await _write(
        test_project.name,
        "C++ Plan",
        "# C++ Plan\n\n## std::vector\n\ncontiguous storage\n",
    )

    payload = await read_json("C++ Plan#std::vector", project=test_project.name)

    assert payload["section"] == "C++ Plan/std::vector"
    assert "contiguous storage" in payload["content"]


@pytest.mark.asyncio
async def test_a_missing_note_part_is_not_the_slug_neighbour(client, test_project):
    """Only `Absent Budget` exists, so `Absent#Budget` names a missing note (#135)."""
    await _write(test_project.name, "Absent Budget", "# Absent Budget\n\nprose\n", directory="")

    with pytest.raises(ToolError, match="^NOT_FOUND: .*Absent#Budget"):
        await bm_read("Absent#Budget", project=test_project.name)


@pytest.mark.asyncio
async def test_an_ambiguous_hash_identifier_rereaises_instead_of_retrying(
    client, test_project, test_files, project_repository, session_maker
):
    """Only NOT_FOUND falls back to `Note#Heading`: a real refusal is the answer (#135).

    Two notes titled `Twin#Goals` make the literal spelling ambiguous. If the probe
    swallowed that, `bm_read("Twin#Goals")` would retry as note `Twin` and quietly read
    a section the caller never proved.
    """
    project_dir = test_files["image"].parent
    (project_dir / "Twin.md").write_text("# Twin\n\n## Goals\n\nprose nobody linked\n")
    (project_dir / "first.md").write_text("---\ntitle: Twin#Goals\n---\n\nfirst copy\n")
    (project_dir / "second.md").write_text("---\ntitle: Twin#Goals\n---\n\nsecond copy\n")
    await LocalProjectIndexRunner(
        project_repository=project_repository, session_maker=session_maker
    ).index_project(test_project.id, force_full=True)

    with pytest.raises(ToolError, match="^AMBIGUOUS:"):
        await bm_read("Twin#Goals", project=test_project.name)


# --- Metadata only ---


@pytest.mark.asyncio
async def test_metadata_read_returns_the_full_checksum(client, test_project):
    await _write(test_project.name, "Plan", "# Plan\n\nship it")

    payload = await read_json("notes/Plan.md", project=test_project.name, include_content=False)
    text = await read_text("notes/Plan.md", project=test_project.name, include_content=False)

    assert set(payload) == {"title", "permalink", "file_path", "checksum", "updated_at"}
    assert text.startswith("# Note metadata")
    assert f"checksum: {payload['checksum']}" in text


# --- Files that are not notes ---


@pytest.mark.asyncio
async def test_png_comes_back_as_image_content(client, test_project, non_note_files):
    result = await bm_read(non_note_files["png"], project=test_project.name)

    assert isinstance(result, ImageContent)
    assert result.mime_type == "image/jpeg"


@pytest.mark.asyncio
async def test_pdf_comes_back_as_an_embedded_document(client, test_project, non_note_files):
    result = await bm_read(non_note_files["pdf"], project=test_project.name)

    assert isinstance(result, EmbeddedResource)
    assert result.resource.mime_type == "application/pdf"


@pytest.mark.asyncio
async def test_json_file_comes_back_as_text(client, test_project, non_note_files):
    text = await read_text(non_note_files["json"], project=test_project.name)
    payload = await read_json(non_note_files["json"], project=test_project.name)

    assert json.loads(text) == {"k": 1}
    assert payload["content_type"] == "application/json"
    assert payload["file_path"] == "data.json"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["png", "pdf", "json"])
async def test_a_file_metadata_read_returns_its_checksum(
    client, test_project, non_note_files, kind
):
    payload = await read_json(
        non_note_files[kind], project=test_project.name, include_content=False
    )

    assert payload["checksum"]


@pytest.mark.asyncio
async def test_a_text_file_json_read_carries_its_checksum(client, test_project, non_note_files):
    metadata = await read_json(
        non_note_files["json"], project=test_project.name, include_content=False
    )

    payload = await read_json(non_note_files["json"], project=test_project.name)

    assert payload["checksum"]
    assert payload["checksum"] == metadata["checksum"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "output_format"), [("png", "json"), ("pdf", "json"), ("pdf", "text")]
)
async def test_a_binary_read_carries_its_path_and_checksum(
    client, test_project, non_note_files, kind, output_format
):
    file_path = non_note_files[kind]
    metadata = await read_json(file_path, project=test_project.name, include_content=False)

    result = await bm_read(file_path, project=test_project.name, output_format=output_format)

    assert isinstance(result, ImageContent | EmbeddedResource)
    assert result.meta is not None and result.meta["checksum"]
    assert result.meta == {"file_path": file_path, "checksum": metadata["checksum"]}


@pytest.mark.asyncio
async def test_gif_is_refused_as_unsupported(client, test_project, non_note_files):
    with pytest.raises(ToolError, match="^UNSUPPORTED:"):
        await bm_read(non_note_files["gif"], project=test_project.name)


@pytest.mark.asyncio
async def test_a_text_file_reads_a_line_range(client, test_project, non_note_files):
    """A .txt source slices by line like a note: same coordinates, same continuation."""
    payload = await read_json(
        non_note_files["txt"], project=test_project.name, start_line=2, end_line=3
    )
    text = await read_text(
        non_note_files["txt"], project=test_project.name, start_line=2, end_line=3
    )

    assert payload["content"] == "Loomings.\nCall me Ishmael."
    assert (payload["start_line"], payload["end_line"], payload["total_lines"]) == (2, 3, 5)
    assert payload["has_more"] is True
    assert (payload["next_start_line"], payload["next_end_line"]) == (4, 5)
    assert payload["file_path"] == "source.txt"
    assert payload["content_type"].startswith("text/plain")
    # A text file has no frontmatter, so the header names only the range (#1976).
    assert text.startswith("Lines 2-3 of 5; next: start_line=4, end_line=5")
    assert "frontmatter" not in text
    assert "3: Call me Ishmael." in text


@pytest.mark.asyncio
async def test_the_file_payloads_are_the_ones_the_description_names(
    client, test_project, non_note_files
):
    """bm_read documents three JSON shapes; pin the two file ones against the prose."""
    description = (
        next(
            tool.description
            for tool in await mcp.list_tools(run_middleware=False)
            if tool.name == "bm_read"
        )
        or ""
    )

    whole = await read_json(non_note_files["json"], project=test_project.name)
    sliced = await read_json(
        non_note_files["txt"], project=test_project.name, start_line=1, end_line=2
    )

    stated_whole = {"title", "file_path", "content_type", "content", "checksum"}
    stated_sliced = {
        "title",
        "file_path",
        "content_type",
        "content",
        "start_line",
        "end_line",
        "total_lines",
        "has_more",
        "next_start_line",
        "next_end_line",
    }

    assert set(whole) == stated_whole
    assert set(sliced) == stated_sliced
    for key in stated_whole | stated_sliced:
        assert key in description, key

    # The same two shapes on the wire: bm_read advertises no output schema, so the
    # in-memory client returns the dict bare (no `result` wrapper as bm_changes has).
    async with Client(mcp) as mcp_client:
        whole_wire = await mcp_client.call_tool(
            "bm_read",
            {
                "identifier": non_note_files["json"],
                "output_format": "json",
                "project": test_project.name,
            },
        )
        sliced_wire = await mcp_client.call_tool(
            "bm_read",
            {
                "identifier": non_note_files["txt"],
                "output_format": "json",
                "project": test_project.name,
                "start_line": 1,
                "end_line": 2,
            },
        )

    assert set(whole_wire.structured_content or {}) == stated_whole
    assert set(sliced_wire.structured_content or {}) == stated_sliced


@pytest.mark.asyncio
async def test_a_text_file_reads_its_first_and_last_lines(client, test_project, non_note_files):
    head = await read_text(non_note_files["txt"], project=test_project.name, end_line=2)
    tail = await read_json(non_note_files["txt"], project=test_project.name, start_line=4)

    assert head.startswith("Lines 1-2 of 5")
    assert "1: CHAPTER 1" in head
    assert tail["content"] == "CHAPTER 2\nThe Carpet-Bag."
    assert tail["has_more"] is False
    assert tail["next_start_line"] is None


@pytest.mark.asyncio
async def test_an_empty_text_file_reads_as_the_empty_range(client, test_project, non_note_files):
    """No line 1 exists, so a range or a head read is 0-0 of 0, never 1-0."""
    payload = await read_json(non_note_files["empty"], project=test_project.name, end_line=10)
    text = await read_text(
        non_note_files["empty"], project=test_project.name, start_line=1, end_line=10
    )

    assert payload["content"] == ""
    assert (payload["start_line"], payload["end_line"], payload["total_lines"]) == (0, 0, 0)
    assert payload["has_more"] is False
    assert text == "Lines 0-0 of 0; EOF"


@pytest.mark.asyncio
async def test_a_text_file_range_past_the_end_is_refused(client, test_project, non_note_files):
    with pytest.raises(ToolError, match="start_line 9 is past the end of the document"):
        await bm_read(non_note_files["txt"], project=test_project.name, start_line=9)


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{"section": "CHAPTER 1"}, {"max_tokens": 10}])
async def test_sections_and_budgets_stay_note_only(client, test_project, non_note_files, arguments):
    with pytest.raises(ToolError, match="^UNSUPPORTED:.*section and max_tokens apply only"):
        await bm_read(non_note_files["txt"], project=test_project.name, **arguments)


@pytest.mark.asyncio
async def test_a_line_range_on_a_binary_file_is_refused(client, test_project, non_note_files):
    with pytest.raises(ToolError, match="^UNSUPPORTED:.*not a text file"):
        await bm_read(non_note_files["pdf"], project=test_project.name, end_line=1)


# --- Refusals ---


@pytest.mark.asyncio
async def test_missing_note_is_not_found(client, test_project):
    with pytest.raises(ToolError, match="^NOT_FOUND:"):
        await bm_read("notes/Nope.md", project=test_project.name)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"section": "Goals", "start_line": 1}, "section cannot be combined"),
        ({"start_line": 5, "end_line": 2}, "end_line .2. is before start_line .5."),
        ({"include_content": False, "section": "Goals"}, "include_content=false cannot"),
    ],
)
async def test_invalid_argument_combinations(client, test_project, arguments, message):
    await _write(test_project.name, "Plan", LONG_NOTE)

    with pytest.raises(ToolError, match=f"^INVALID_ARGUMENTS: .*{message}"):
        await bm_read("notes/Plan.md", project=test_project.name, **arguments)


@pytest.mark.asyncio
async def test_metadata_text_carries_the_path_it_was_given(client, test_project):
    """A supplied project makes the path project-relative, so the metadata
    echoes it unqualified — the spelling the caller can pass back."""
    await _write(test_project.name, "Plan", "# Plan")

    text = await read_text("notes/Plan.md", include_content=False, project=test_project.name)

    assert "file_path: notes/Plan.md" in text


@pytest.mark.asyncio
async def test_a_palette_png_is_shown_as_an_image(client, test_project, non_note_files):
    """Palette mode has to become RGB before JPEG encoding."""
    result = await bm_read(non_note_files["palette"], project=test_project.name)

    assert isinstance(result, ImageContent)


# --- Identifier spellings (ported from read_note) ---


@pytest.mark.asyncio
async def test_unicode_content_round_trips(client, test_project):
    content = "# Test 🚀\nThis note has emoji 🎉 and unicode ♠♣♥♦"
    await _write(test_project.name, "Unicode Test", content, directory="test")

    text = await read_text("test/unicode-test", project=test_project.name)

    assert content in text


@pytest.mark.asyncio
@pytest.mark.parametrize("by_external_id", [False, True])
async def test_memory_url_with_the_project_prefix(client, test_project, by_external_id):
    """The prefix agrees with `project`, whether that names the project or its id."""
    await _write(test_project.name, "Prefixed", "prefixed body", directory="test")
    project = test_project.external_id if by_external_id else test_project.name

    payload = await read_json(f"memory://{test_project.name}/test/prefixed", project=project)

    assert payload["content"].rstrip().endswith("prefixed body")


@pytest.mark.asyncio
async def test_team_workspace_note_reads_by_its_complete_permalink(
    client, test_project, entity_repository, session_maker
):
    expected_permalink = f"team-paul/{test_project.name}/team/team-workspace-note"
    with workspace_permalink_context(workspace_slug="team-paul", workspace_type="organization"):
        written = await bm_write(
            title="Team Workspace Note",
            directory="team",
            content="Team canonical content",
            project=test_project.name,
        )
    assert f"permalink: {expected_permalink}" in written
    async with db.scoped_session(session_maker) as session:
        stored = await entity_repository.get_by_permalink(session, expected_permalink)
    assert stored is not None

    for identifier in (expected_permalink, f"memory://{expected_permalink}"):
        payload = await read_json(identifier, project=test_project.name)
        assert payload["permalink"] == expected_permalink
        assert payload["content"].rstrip().endswith("Team canonical content")


@pytest.mark.asyncio
async def test_team_workspace_permalink_is_complete_without_project_prefixes(
    client, test_project, config_manager
):
    config = config_manager.load_config()
    config.permalinks_include_project = False
    config_manager.save_config(config)
    expected_permalink = f"team-paul/{test_project.name}/team/team-no-project-prefix-note"

    with workspace_permalink_context(workspace_slug="team-paul", workspace_type="organization"):
        written = await bm_write(
            title="Team No Project Prefix Note",
            directory="team",
            content="Team content without project-prefix config",
            project=test_project.name,
        )
    assert f"permalink: {expected_permalink}" in written

    payload = await read_json(f"memory://{expected_permalink}", project=test_project.name)

    assert payload["permalink"] == expected_permalink


@pytest.mark.asyncio
async def test_personal_workspace_write_stores_the_complete_permalink(
    client, test_project, entity_repository, session_maker
):
    expected_permalink = f"personal/{test_project.name}/personal/personal-workspace-note"
    with workspace_permalink_context(workspace_slug="personal", workspace_type="personal"):
        written = await bm_write(
            title="Personal Workspace Note",
            directory="personal",
            content="Personal canonical content",
            project=test_project.name,
        )

    assert f"permalink: {expected_permalink}" in written
    async with db.scoped_session(session_maker) as session:
        stored = await entity_repository.get_by_permalink(session, expected_permalink)
    assert stored is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace_qualified", [False, True])
async def test_personal_workspace_still_reads_a_short_project_permalink(
    client, test_project, workspace_qualified
):
    """Notes written before workspace permalinks keep resolving, qualified or not."""
    short_permalink = f"{test_project.name}/personal/short-personal-note"
    await _write(
        test_project.name, "Short Personal Note", "Short personal content", directory="personal"
    )
    identifier = f"personal/{short_permalink}" if workspace_qualified else short_permalink

    with workspace_permalink_context(workspace_slug="personal", workspace_type="personal"):
        payload = await read_json(f"memory://{identifier}", project=test_project.name)

    assert payload["permalink"] == short_permalink
    assert payload["content"].rstrip().endswith("Short personal content")


# --- Identifiers that leave the project ---

TRAVERSAL_IDENTIFIERS = [
    "../secrets.txt",
    "../../etc/passwd",
    "notes/../../../etc/shadow",
    "..\\..\\Windows\\System32\\config\\SAM",
    "\\\\server\\share\\file.txt",
    "/etc/passwd",
    "C:\\Users\\user\\.env",
    "~/.ssh/id_rsa",
    "~\\AppData\\secrets",
    "memory://../../etc/passwd",
    "memory:///etc/passwd",
    "memory://notes/../../../etc/shadow",
    "notes/文档/../../../etc/passwd",
    "../" * 100 + "etc/malicious",
    " ../../../etc/passwd ",
]


@pytest.mark.asyncio
@pytest.mark.parametrize("identifier", TRAVERSAL_IDENTIFIERS)
async def test_identifiers_outside_the_project_read_nothing(client, test_project, identifier):
    """The project-scoped API resolves identifiers, so none of these can reach a file."""
    await _write(test_project.name, "Inside", "inside body")

    with pytest.raises(ToolError, match="^(NOT_FOUND|OUTSIDE_PROJECT|INVALID_ARGUMENTS):"):
        await bm_read(identifier, project=test_project.name)


# --- Misses and line bounds ---


@pytest.mark.asyncio
async def test_missing_external_id_line_read_is_not_found(client, test_project):
    with pytest.raises(ToolError, match="^NOT_FOUND:"):
        await bm_read(
            "22222222-2222-4222-8222-222222222222",
            start_line=1,
            end_line=10,
            project=test_project.name,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("output_format", ["text", "json"])
async def test_line_read_past_the_end_reports_the_document_length(
    client, test_project, entity_repository, session_maker, output_format
):
    """A start_line past the last line is an error, not a 'Lines 500-N' read (#1634)."""
    await _write(test_project.name, "Short Lines", "one\ntwo")
    total = len(
        (await read_json("notes/Short Lines.md", project=test_project.name))["content"].splitlines()
    )
    async with db.scoped_session(session_maker) as session:
        stored = await entity_repository.get_by_file_path(session, "notes/Short Lines.md")
    assert stored is not None

    for identifier in ("notes/Short Lines.md", stored.external_id):
        with pytest.raises(
            ToolError, match=f"start_line 500 is past the end of the document \\({total} lines\\)"
        ):
            await bm_read(
                identifier,
                start_line=500,
                end_line=510,
                output_format=output_format,
                project=test_project.name,
            )


@pytest.mark.asyncio
async def test_read_checksum_guards_an_overwrite(client, test_project):
    """The checksum bm_read returns is the revision bm_write's expected_checksum checks."""
    written = await bm_write(
        identifier="notes/guarded.md",
        content="first revision",
        output_format="json",
        project=test_project.name,
    )
    read = await read_json("notes/guarded.md", project=test_project.name)
    assert isinstance(written, dict)
    assert read["checksum"] == written["checksum"]

    replaced = await bm_write(
        identifier="notes/guarded.md",
        content="second revision",
        overwrite=True,
        expected_checksum=read["checksum"],
        output_format="json",
        project=test_project.name,
    )
    assert isinstance(replaced, dict)
    assert replaced["action"] == "updated"

    with pytest.raises(ToolError, match="REVISION_CONFLICT"):
        await bm_write(
            identifier="notes/guarded.md",
            content="stale third revision",
            overwrite=True,
            expected_checksum=read["checksum"],
            project=test_project.name,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace_slug", [None, "team-paul"])
async def test_folder_named_like_the_project_reads_the_folder_note(
    client, test_project, workspace_slug
):
    """A folder named like the project must not resolve to the root note of the same name (#2024).

    The caller names the project, so `<project>/Plan.md` is the folder note at
    `<project>/plan.md` inside it, never the root `Plan.md` — which a bm_edit
    would otherwise change.
    """
    project = test_project.name
    scope = (
        workspace_permalink_context(workspace_slug=workspace_slug, workspace_type="organization")
        if workspace_slug
        else nullcontext()
    )
    with scope:
        await _write(project, "Plan", "# Plan\n\nIn the folder", directory=project)
        await _write(project, "Plan", "# Plan\n\nAt the root", directory="/")

        folder = await read_json(f"{project}/Plan.md", project=project)
        assert folder["content"].rstrip().endswith("In the folder")

        root = await read_json("Plan.md", project=project)
        assert root["content"].rstrip().endswith("At the root")


@pytest.mark.asyncio
async def test_filename_shaped_custom_permalink_still_beats_a_file_path(client, test_project):
    """A verbatim stored permalink wins over a same-named file path (#2024 review).

    `owner.md` declares permalink `foo.md` while another note lives at `foo.md`.
    Reading `foo.md` must keep returning the permalink owner, as the bulk resolver
    and the OKF export do, so a strict edit cannot land on the other note.
    """
    project = test_project.name
    await bm_write(identifier="foo.md", content="# foo\n\nThe file", project=project)
    await bm_write(
        identifier="owner.md",
        content="---\npermalink: foo.md\n---\n# Owner\n\nThe permalink owner",
        project=project,
    )

    payload = await read_json("foo.md", project=project)

    assert payload["content"].rstrip().endswith("The permalink owner")


@pytest.mark.asyncio
async def test_a_memory_url_keeps_resolving_a_slug_shaped_permalink(client, test_project):
    """A memory:// URL is a stored-permalink identity, so a slug permalink still wins there.

    The path spelling 'foo.md' now names the file (#2293), but 'memory://foo' asks for
    the note whose stored permalink is 'foo' -- owner.md -- not for the file.
    """
    project = test_project.name
    await bm_write(identifier="foo.md", content="# foo\n\nThe file", project=project)
    await bm_write(
        identifier="owner.md",
        content="---\npermalink: foo\n---\n# Owner\n\nThe permalink owner",
        project=project,
    )

    payload = await read_json("memory://foo", project=project)

    assert payload["content"].rstrip().endswith("The permalink owner")


@pytest.mark.asyncio
async def test_verbatim_custom_permalink_beats_a_folder_named_like_the_project(
    client, test_project
):
    """Under the folder rule, a stored permalink equal to the identifier still wins (#2024 review)."""
    project = test_project.name
    await bm_write(
        identifier=f"{project}/foo.md", content="# foo\n\nIn the folder", project=project
    )
    await bm_write(
        identifier="owner.md",
        content=f"---\npermalink: {project}/foo.md\n---\n# Owner\n\nThe permalink owner",
        project=project,
    )

    payload = await read_json(f"{project}/foo.md", project=project)

    assert payload["content"].rstrip().endswith("The permalink owner")


@pytest.mark.asyncio
async def test_a_literal_path_never_falls_back_to_a_shorter_file(client, test_project):
    """`main/docs/note.md` names that file; a missing one is NOT_FOUND (#2293 review)."""
    project = test_project.name
    await bm_write(identifier="docs/Note.md", content="# Short\n\nThe short note", project=project)

    with pytest.raises(ToolError, match="^NOT_FOUND:"):
        await bm_read(f"{project}/docs/Note.md", project=project)

    await bm_write(
        identifier=f"{project}/docs/Note.md",
        content="# Nested\n\nThe nested note",
        project=project,
    )

    assert (await read_text("docs/Note.md", project=project)).rstrip().endswith("The short note")
    assert (
        (await read_text(f"{project}/docs/Note.md", project=project))
        .rstrip()
        .endswith("The nested note")
    )


@pytest.mark.asyncio
async def test_a_path_shaped_title_still_resolves_by_title(client, test_project):
    """`notes.md` names the note whose title it is, even though it looks like a path (#2293)."""
    project = test_project.name
    await bm_write(
        identifier="bar.md",
        content="---\ntitle: notes.md\n---\n# notes.md\n\nThe titled note",
        project=project,
    )

    payload = await read_json("notes.md", project=project)

    assert payload["content"].rstrip().endswith("The titled note")
    assert payload["file_path"] == "bar.md"


@pytest.mark.asyncio
async def test_read_link_uses_the_source_folder(client, test_project):
    project = test_project.name
    await _write(project, "Release", "Root copy", directory="")
    await _write(project, "Release", "Nearby copy", directory="plans")
    await _write(project, "Start", "[[Release]]", directory="plans")
    for link in ("Release", "./Release.md", "../plans/Release.md"):
        result = await read_json(link, source_path="plans/Start.md", project=project)
        assert result["file_path"] == "plans/Release.md"
        assert "Nearby copy" in result["content"]


@pytest.mark.asyncio
async def test_a_literal_link_resolves_relative_to_its_source(client, test_project):
    """`nested/Release.md` from `plans/Start.md` names `plans/nested/Release.md` (#2293)."""
    project = test_project.name
    await _write(project, "Release", "Root copy", directory="nested")
    await _write(project, "Release", "Nearby copy", directory="plans/nested")
    await _write(project, "Start", "[[nested/Release]]", directory="plans")

    result = await read_json("nested/Release.md", source_path="plans/Start.md", project=project)

    assert result["file_path"] == "plans/nested/Release.md"
    assert "Nearby copy" in result["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("by_external_id", [False, True], ids=["name", "external_id"])
async def test_a_literal_link_alias_resolves_relative_to_its_source(
    client, test_project, by_external_id
):
    """`nested/release.md` from `plans/Start.md` names `plans/nested/Release.md`."""
    project = str(test_project.external_id) if by_external_id else test_project.name
    await _write(project, "Release", "Root copy", directory="nested")
    await _write(project, "Release", "Nearby copy", directory="plans/nested")
    await _write(project, "New_Plan", "Root plan", directory="nested")
    await _write(project, "New_Plan", "Nearby plan", directory="plans/nested")

    release = await read_json("nested/release.md", source_path="plans/Start.md", project=project)
    plan = await read_json("nested/new-plan.md", source_path="plans/Start.md", project=project)

    assert release["file_path"] == "plans/nested/Release.md"
    assert "Nearby copy" in release["content"]
    assert plan["file_path"] == "plans/nested/New_Plan.md"
    assert "Nearby plan" in plan["content"]

    with pytest.raises(ToolError, match="^NOT_FOUND:"):
        await bm_read("nested/missing.md", source_path="plans/Start.md", project=project)


@pytest.mark.asyncio
async def test_a_source_relative_alias_collision_stays_unresolved(
    client, test_project, test_files, project_repository, session_maker
):
    """Two nearby files sharing one alias make the literal link ambiguous, so NOT_FOUND."""
    project_dir = test_files["image"].parent / "plans" / "nested"
    project_dir.mkdir(parents=True, exist_ok=True)
    (project_dir / "Collide_Note.md").write_text("---\ntitle: Collide_Note\n---\n\nUnderscore copy")
    (project_dir / "Collide-Note.md").write_text("---\ntitle: Collide-Note\n---\n\nHyphen copy")
    await LocalProjectIndexRunner(
        project_repository=project_repository, session_maker=session_maker
    ).index_project(test_project.id, force_full=True)

    with pytest.raises(ToolError, match="^NOT_FOUND:"):
        await bm_read(
            "nested/COLLIDE-Note.md", source_path="plans/Start.md", project=test_project.name
        )


@pytest.mark.asyncio
async def test_a_literal_resource_link_resolves_relative_to_its_source(
    client, test_project, test_files, project_repository, session_maker
):
    """`nested/source.txt` from `plans/Start.md` names `plans/nested/source.txt`."""
    project_dir = test_files["image"].parent
    (project_dir / "nested").mkdir(exist_ok=True)
    (project_dir / "plans" / "nested").mkdir(parents=True, exist_ok=True)
    (project_dir / "nested" / "source.txt").write_text("Root copy")
    (project_dir / "plans" / "nested" / "source.txt").write_text("Nearby copy")
    await LocalProjectIndexRunner(
        project_repository=project_repository, session_maker=session_maker
    ).index_project(test_project.id, force_full=True)

    for project in (test_project.name, str(test_project.external_id)):
        result = await read_json("nested/source.txt", source_path="plans/Start.md", project=project)
        assert result["file_path"] == "plans/nested/source.txt"
        assert result["content"] == "Nearby copy"


@pytest.mark.asyncio
async def test_a_literal_resource_path_never_falls_back_to_the_root_file(
    client, test_project, non_note_files
):
    """`<project>/source.txt` names a nested resource, never the root `source.txt` (#2293)."""
    with pytest.raises(ToolError, match="^NOT_FOUND:"):
        await bm_read(f"{test_project.name}/source.txt", project=test_project.name)


@pytest.mark.asyncio
async def test_a_dotted_title_and_permalink_still_resolve(client, test_project):
    """`Release 2.0` is a title, not a file: '.0' is no extension (#2293 review)."""
    project = test_project.name
    await bm_write(
        identifier="release-2.0.md",
        content="---\ntitle: Release 2.0\n---\n# Release 2.0\n\nThe dotted note",
        project=project,
    )

    by_title = await read_json("Release 2.0", project=project)
    by_permalink = await read_json(f"{project}/release-2.0", project=project)

    assert by_title["file_path"] == "release-2.0.md"
    assert by_permalink["file_path"] == "release-2.0.md"
    assert "The dotted note" in by_permalink["content"]


# --- Checklists ---

CHECKLIST_NOTE = "\n".join(
    [
        "# Launch",
        "",
        "## Goals",
        "",
        "- [ ] draft the copy",
        "- [x] review it",
        "  - [-] extend later",
        "  - [ ] **bold** step",
        "",
        "- [decision] ship it",
        "",
        "## Notes",
        "",
        "- [ ] first notes",
        "",
        "## Notes",
        "",
        "- [ ] second notes",
    ]
)

CHECKLIST_KEYS = {
    "title",
    "permalink",
    "file_path",
    "checksum",
    "section",
    "total",
    "completed",
    "checklist_items",
}


@pytest.mark.asyncio
async def test_checklists_only_json_lists_items_and_no_body(client, test_project):
    await _write(test_project.name, "Launch", CHECKLIST_NOTE)

    payload = await read_json("notes/Launch.md", project=test_project.name, checklists_only=True)

    assert set(payload) == CHECKLIST_KEYS
    assert "content" not in payload
    assert payload["file_path"] == "notes/Launch.md"
    assert payload["checksum"]
    assert payload["section"] is None
    # One observation (`- [decision] ship it`) is not a checklist item.
    assert (payload["total"], payload["completed"]) == (6, 1)
    assert payload["checklist_items"][0] == {
        "line": payload["checklist_items"][0]["line"],
        "depth": 1,
        "checked": False,
        "marker": " ",
        "text": "draft the copy",
        "headings": ["Launch", "Goals"],
    }


@pytest.mark.asyncio
async def test_checklist_lines_count_the_whole_document(client, test_project):
    """Item lines are bm_read coordinates: 1-based, frontmatter included."""
    await _write(test_project.name, "Launch", CHECKLIST_NOTE)
    whole = await read_text("notes/Launch.md", project=test_project.name)

    payload = await read_json("notes/Launch.md", project=test_project.name, checklists_only=True)

    whole_lines = whole.splitlines()
    for item in payload["checklist_items"]:
        assert whole_lines[item["line"] - 1].endswith(item["text"])
    # The authored body opens the note after its frontmatter, so no item starts at line 1.
    assert payload["checklist_items"][0]["line"] > 6


@pytest.mark.asyncio
async def test_checklists_only_text_output_groups_items_by_heading(client, test_project):
    await _write(test_project.name, "Launch", CHECKLIST_NOTE)

    text = await read_text("notes/Launch.md", project=test_project.name, checklists_only=True)

    assert text.startswith("# Markdown checklists\n")
    assert "file_path: notes/Launch.md" in text
    assert "checklist_items: 6 total, 1 completed" in text
    assert "## Launch › Goals" in text
    assert "## Launch › Notes" in text
    assert "- [ ] draft the copy" in text
    # Two spaces of indent per nesting level beyond the first.
    assert "  - [-] extend later" in text
    assert "(line " in text
    # No note body, and the observation never shows up as an item.
    assert "ship it" not in text


@pytest.mark.asyncio
async def test_checklists_only_scopes_to_the_named_section(client, test_project):
    await _write(test_project.name, "Launch", CHECKLIST_NOTE)

    payload = await read_json(
        "notes/Launch.md", project=test_project.name, checklists_only=True, section="Goals"
    )

    assert payload["section"] == "Launch/Goals"
    assert (payload["total"], payload["completed"]) == (4, 1)
    # A section slice carries only the section's own heading tree, so the parent
    # heading outside the slice is not part of the path; `section` names it instead.
    assert [item["headings"] for item in payload["checklist_items"]] == [["Goals"]] * 4


@pytest.mark.asyncio
async def test_a_heading_in_the_identifier_scopes_a_checklist_read(client, test_project):
    """`checklists_only` counts the section the identifier names, not the whole note."""
    await _write(test_project.name, "Launch", CHECKLIST_NOTE)

    payload = await read_json("Launch#Goals", project=test_project.name, checklists_only=True)

    assert set(payload) == CHECKLIST_KEYS
    assert payload["section"] == "Launch/Goals"
    assert (payload["total"], payload["completed"]) == (4, 1)
    assert "first notes" not in [item["text"] for item in payload["checklist_items"]]
    assert "second notes" not in [item["text"] for item in payload["checklist_items"]]


@pytest.mark.asyncio
async def test_checklists_only_index_selects_a_repeated_heading(client, test_project):
    await _write(test_project.name, "Launch", CHECKLIST_NOTE)

    payload = await read_json(
        "notes/Launch.md", project=test_project.name, checklists_only=True, section="Notes[1]"
    )

    assert payload["section"] == "Launch/Notes[1]"
    assert [item["text"] for item in payload["checklist_items"]] == ["second notes"]


@pytest.mark.asyncio
async def test_checklists_only_on_a_note_without_checklists_is_empty_not_an_error(
    client, test_project
):
    await _write(test_project.name, "Plan", "# Plan\n\nship it")

    payload = await read_json("notes/Plan.md", project=test_project.name, checklists_only=True)
    text = await read_text("notes/Plan.md", project=test_project.name, checklists_only=True)

    assert (payload["total"], payload["completed"], payload["checklist_items"]) == (0, 0, [])
    assert "checklist_items: 0 total, 0 completed" in text
    assert "(no checklist items)" in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"include_content": False},
        {"start_line": 1},
        {"end_line": 2},
        {"max_tokens": 50},
    ],
)
async def test_checklists_only_refuses_options_that_would_partial_count(
    client, test_project, arguments
):
    await _write(test_project.name, "Launch", CHECKLIST_NOTE)

    with pytest.raises(ToolError, match="^INVALID_ARGUMENTS: checklists_only cannot"):
        await bm_read(
            "notes/Launch.md", project=test_project.name, checklists_only=True, **arguments
        )


@pytest.mark.asyncio
async def test_checklists_only_json_refusal_names_the_argument(client, test_project):
    await _write(test_project.name, "Launch", CHECKLIST_NOTE)

    with pytest.raises(ToolError, match='"error": "INVALID_ARGUMENTS"'):
        await bm_read(
            "notes/Launch.md",
            project=test_project.name,
            checklists_only=True,
            max_tokens=50,
            output_format="json",
        )


@pytest.mark.asyncio
async def test_checklists_only_on_a_non_note_file_is_unsupported(
    client, test_project, non_note_files
):
    with pytest.raises(ToolError, match="^UNSUPPORTED:.*checklists apply to notes only"):
        await bm_read(non_note_files["txt"], project=test_project.name, checklists_only=True)


@pytest.mark.asyncio
async def test_the_default_read_of_a_checklist_note_is_unchanged(client, test_project):
    await _write(test_project.name, "Launch", CHECKLIST_NOTE)

    payload = await read_json("notes/Launch.md", project=test_project.name)
    text = await read_text("notes/Launch.md", project=test_project.name)

    assert "checklist_items" not in payload
    assert "- [ ] draft the copy" in payload["content"]
    assert text == payload["content"]
