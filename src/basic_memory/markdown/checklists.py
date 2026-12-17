"""Markdown checklist (task list) extraction for on-demand note reads.

A *checklist item* is one Markdown list item whose first paragraph opens with a
bracket marker — the GFM/Obsidian task-list shape (`- [ ] todo`, `- [x] done`).
It is authored Markdown, not stored state: Basic Memory keeps no checklist
status, so items are read out of the note's own bytes when a caller asks for
them (issue #1242). A *task note* — a note of a structured type carrying
`status` and `steps` — is a different thing entirely.

The scan reuses the plain markdown-it token stream `sections.py` already uses,
so fenced and indented code blocks never yield items. It shares the marker rule
`plugins.is_task_marker` applies to observations, so a bracket marker never
mints an observation category: `- [decision] x` stays an observation while
`- [X] ship it` reads as a checklist item instead of a junk category. That is
the whole of the agreement — a checklist line that also carries a hashtag
(`- [X] ship it #release`) still reaches the observation rule's tag path, and
changing that is an observation-parser change, out of scope here.
"""

from __future__ import annotations

from dataclasses import dataclass
import re

from markdown_it import MarkdownIt
from markdown_it.token import Token

from basic_memory.markdown.plugins import is_task_marker
from basic_memory.markdown.sections import document_lines, frontmatter_line_count

# Plain parser: checklist items are block structure, so the observation and
# relation plugins that sections.py also leaves off are no use here.
_md = MarkdownIt()

# One character between the brackets, followed by whitespace or the end of the
# paragraph. Requiring that boundary keeps a `[decision] x` observation, a
# `[link](url)` and a `[1]` reference from ever reading as a marker.
_CHECKLIST_PREFIX = re.compile(r"^\[(?P<marker>[^\]])\](?:\s|$)")

_LIST_OPEN = {"bullet_list_open", "ordered_list_open"}
_LIST_CLOSE = {"bullet_list_close", "ordered_list_close"}


@dataclass(frozen=True, slots=True)
class ChecklistItem:
    """One Markdown checklist item, addressed by its place in the note.

    ``line`` is 1-indexed and counts the whole document, frontmatter included, so
    it is the coordinate a follow-up ``bm_read(start_line=...)`` or an edit uses.
    ``depth`` is 1 for a top-level list and grows with each nested list.
    ``marker`` is the authored character between the brackets (``" "`` for an
    unchecked box); ``checked`` is True only for ``x``/``X``, and every other
    marker is preserved without guessing what it might mean.
    """

    line: int
    depth: int
    checked: bool
    marker: str
    text: str
    headings: tuple[str, ...]


def extract_checklists(text: str, *, first_line: int = 1) -> tuple[ChecklistItem, ...]:
    """Return every checklist item in ``text``, in document order.

    ``text`` is Markdown as the note stores it, and ``first_line`` is the
    document-absolute line its first line occupies: 1 for a whole note, or the
    slice's ``start_line`` for a section read whose content begins mid-document.
    """
    if not text:
        return ()

    lines = document_lines(text)
    # Trigger: the text begins the document, so a leading frontmatter block is in it.
    # Why: markdown-it would read the block's closing `---` as a setext underline
    #   under the YAML and mint a heading no author wrote, shifting every line.
    # Outcome: parsing starts at the body, and each token line shifts by the block.
    frontmatter_lines = frontmatter_line_count(text) if first_line == 1 else 0
    body = "\n".join(lines[frontmatter_lines:])
    if not body.strip():
        return ()

    items: list[ChecklistItem] = []
    # Stack of open headings, outermost first: a new heading pops every heading at
    # its own level or deeper, so the stack spells the path down to each item.
    headings: list[tuple[int, str]] = []
    depth = 0
    line_offset = first_line + frontmatter_lines
    tokens = _md.parse(body)

    for index, token in enumerate(tokens):
        if token.type == "heading_open":
            level = int(token.tag[1:])
            while headings and headings[-1][0] >= level:
                headings.pop()
            headings.append((level, tokens[index + 1].content.strip()))
            continue
        if token.type in _LIST_OPEN:
            depth += 1
            continue
        if token.type in _LIST_CLOSE:
            depth -= 1
            continue

        found = _checklist_item(tokens, index)
        if found is None:
            continue
        marker, item_text, line_index = found
        items.append(
            ChecklistItem(
                line=line_offset + line_index,
                depth=depth,
                checked=marker in {"x", "X"},
                marker=marker,
                text=item_text,
                headings=tuple(heading for _, heading in headings),
            )
        )

    return tuple(items)


def _checklist_item(tokens: list[Token], index: int) -> tuple[str, str, int] | None:
    """Read one item's marker, text and 0-indexed line, or None when it is not one.

    Only the opening paragraph of a list item can carry a marker — the same token
    shape the observation rule keys on — because a later paragraph is ordinary
    item content, not a second item.
    """
    token = tokens[index]
    if token.type != "inline" or index < 2 or token.map is None:
        return None
    if tokens[index - 2].type != "list_item_open" or tokens[index - 1].type != "paragraph_open":
        return None
    match = _CHECKLIST_PREFIX.match(token.content)
    if match is None or not is_task_marker(match.group("marker")):
        return None
    return match.group("marker"), token.content[match.end() :].strip(), token.map[0]
