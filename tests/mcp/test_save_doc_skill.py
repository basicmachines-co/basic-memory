"""The memory-save-doc skill's own calls, run against the real tools.

The skill promises a one-way copy: a saved doc becomes a new note, can be found again by
its link, and never replaces an existing note (basic-memory-cloud#3680). The calls are read
out of SKILL.md, so an edit there that breaks a promise fails here.
"""

import ast
import re
from pathlib import Path
from typing import Any

import frontmatter
import pytest
from fastmcp.exceptions import ToolError

from basic_memory.mcp.tools import bm_search, bm_write

SKILL = Path(__file__).resolve().parents[2] / "skills" / "memory-save-doc" / "SKILL.md"
DOC_LINK = "https://claude.ai/artifact/RwZ5KBCgF6ymSzqfzhzvpd"

# A real Claude Docs Markdown export (2026-12-27) of a doc that held `- [decision] ...`,
# `- depends_on [[Pilot Plan]]`, a date chip, a table, tasks, a code block and a footnote.
DOC_EXPORT = r"""# Save-to-memory test doc

Dec 27, 2026

This private doc tests saving a doc as a Basic Memory note.[^1]

## Decisions

- &#91;decision\] Ship the pilot in January #pilot
- depends\_on \[\[Pilot Plan\]\]

## Owners

| Workstream | Owner |
| --- | --- |
| Export | Platform |

## Tasks

- [ ] Pick pilot users
- [x] Draft the plan

```python
print("snake_case [[not a link]]")
```

[^1]: Issue 3680.
"""


def skill_call(tool: str, **placeholders: str) -> dict[str, Any]:
    """Keyword arguments of the skill's one fenced call to `tool`, placeholders filled in."""
    text = SKILL.read_text(encoding="utf-8")
    [block] = re.findall(rf"```python\n({tool}\(.*?\))\n```", text, re.DOTALL)
    call = ast.parse(block, mode="eval").body
    assert isinstance(call, ast.Call)

    def fill(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: fill(item) for key, item in value.items()}
        return placeholders[value] if isinstance(value, str) else value

    return {str(kw.arg): fill(ast.literal_eval(kw.value)) for kw in call.keywords}


def save_call(project: str, content: str) -> dict[str, Any]:
    return skill_call(
        "bm_write",
        **{
            "<doc name>": "Save-to-memory test doc",
            "<folder>": "docs",
            "<the exported Markdown>": content,
            "<doc link>": DOC_LINK,
            "<project>": project,
        },
    )


async def search_json(**arguments: Any) -> list[dict[str, Any]]:
    payload = await bm_search(output_format="json", **arguments)
    assert isinstance(payload, dict)
    return payload["results"]


@pytest.mark.asyncio
async def test_saved_doc_keeps_its_text_and_is_found_by_its_link(client, test_project):
    lookup = skill_call("bm_search", **{"<doc link>": DOC_LINK, "<project>": test_project.name})
    assert await search_json(**lookup) == []

    result = await bm_write(output_format="json", **save_call(test_project.name, DOC_EXPORT))

    assert isinstance(result, dict)
    assert result["action"] == "created"
    note = frontmatter.loads(
        (Path(test_project.path) / result["file_path"]).read_text(encoding="utf-8")
    )
    assert note["title"] == "Save-to-memory test doc"
    assert note["source"] == DOC_LINK
    assert note.content.strip() == DOC_EXPORT.strip()

    assert [hit["title"] for hit in await search_json(**lookup)] == ["Save-to-memory test doc"]


@pytest.mark.asyncio
async def test_escaped_syntax_loses_its_links_and_categories(client, test_project):
    """The skill tells the user what the graph does not get; this is why it says so."""
    await bm_write(**save_call(test_project.name, DOC_EXPORT))

    graph = await search_json(
        query="pilot", mode="text", items=["observation", "relation"], project=test_project.name
    )
    # Only the hashtag makes the escaped `[decision]` line an observation, so it is a `note`.
    assert [(hit["type"], hit["category"]) for hit in graph] == [("observation", "note")]


@pytest.mark.asyncio
async def test_second_save_never_replaces_the_first_note(client, test_project):
    first = await bm_write(output_format="json", **save_call(test_project.name, DOC_EXPORT))
    assert isinstance(first, dict)
    path = Path(test_project.path) / first["file_path"]
    saved = path.read_bytes()

    with pytest.raises(ToolError, match="ALREADY_EXISTS"):
        await bm_write(**save_call(test_project.name, "# Save-to-memory test doc\n\nEdited."))

    assert path.read_bytes() == saved


@pytest.mark.asyncio
async def test_heading_above_a_leading_rule_keeps_it_out_of_the_frontmatter(client, test_project):
    """A doc made from a note exports with its old frontmatter behind a leading rule."""
    export = "---\n\ntitle: Old note\n\n---\n\nBody text.\n"
    content = f"# Save-to-memory test doc\n\n{export}"

    result = await bm_write(output_format="json", **save_call(test_project.name, content))

    assert isinstance(result, dict)
    assert result["title"] == "Save-to-memory test doc"
    stored = (Path(test_project.path) / result["file_path"]).read_text(encoding="utf-8")
    assert export.strip() in stored
