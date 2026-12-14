"""Document-wide heading normalization for pdf-inspector Markdown.

pdf-inspector decides a heading's level page by page, from the largest font
on its own page: the same 14pt bold heading comes out H1 on a sparse page and
H2 beside a 20pt title, and a page's last short body line can be read as a
heading, or a bold heading merged into the paragraph above it as inline bold.

The engine also exposes the positioned text items behind its Markdown, so the
worker can re-decide heading status and levels from the whole document's font
statistics: the body size is the most common size by character count, a
heading is bold or larger than the body, and a size's level is its rank among
the document's heading sizes, largest first.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from typing import Protocol, Sequence

_HEADING_RE = re.compile(r"^(?P<hashes>#{1,6})\s+(?P<title>.+?)\s*$")
# A paragraph whose tail is an inline-bold run: the merged-heading shape a
# bold section heading produces when it is glued to the paragraph above it.
_TRAILING_BOLD_RE = re.compile(r"^(?P<lead>.*\S)?\s+\*\*(?P<bold>.+?)\*\*\s*$")
# A lead that is a list marker: the bold run is the item's content, so the
# item structure stays as the engine emitted it.
_LIST_MARKER_RE = re.compile(r"^(?:[-*+]|\d{1,9}[.)])(?:\s|$)")

_MAX_HEADING_LEVEL = 6
# A text match shorter than this is too generic to trust for alignment.
_MIN_MATCH_CHARS = 3


class PositionedText(Protocol):
    """The engine's text item with layout metadata (pages are one-indexed)."""

    @property
    def page(self) -> int: ...

    @property
    def text(self) -> str: ...

    @property
    def font_size(self) -> float: ...

    @property
    def is_bold(self) -> bool: ...


@dataclass(frozen=True)
class HeadingPlan:
    """Document-wide heading decisions shared by every page."""

    body_size: float
    level_by_size: dict[float, int]
    items_by_page: dict[int, tuple[PositionedText, ...]]

    def is_heading_like(self, item: PositionedText) -> bool:
        return item.is_bold or item.font_size > self.body_size

    def level_for(self, item: PositionedText) -> int | None:
        return self.level_by_size.get(round(item.font_size, 1))


def _collapse(text: str) -> str:
    return " ".join(text.split())


def build_heading_plan(items: Sequence[PositionedText]) -> HeadingPlan | None:
    """Summarize the document's fonts, or None when no positioned text exists."""
    if not items:
        return None
    # The body size is what most of the document's characters are set in; a
    # lone large title must not outweigh pages of body text.
    weighted = Counter()
    for item in items:
        weighted[round(item.font_size, 1)] += max(len(item.text), 1)
    body_size = weighted.most_common(1)[0][0]

    heading_sizes = sorted(
        {round(item.font_size, 1) for item in items if item.is_bold or item.font_size > body_size},
        reverse=True,
    )
    level_by_size = {
        size: min(rank + 1, _MAX_HEADING_LEVEL) for rank, size in enumerate(heading_sizes)
    }
    items_by_page: dict[int, list[PositionedText]] = {}
    for item in items:
        items_by_page.setdefault(item.page, []).append(item)
    return HeadingPlan(
        body_size=body_size,
        level_by_size=level_by_size,
        items_by_page={page: tuple(found) for page, found in items_by_page.items()},
    )


def find_exact_item(
    plan: HeadingPlan, page_number: int, text: str
) -> PositionedText | None:
    """Find the engine item whose line is exactly the given text, or None."""
    collapsed = _collapse(text)
    if len(collapsed) < _MIN_MATCH_CHARS:
        return None
    for item in plan.items_by_page.get(page_number, ()):
        item_text = _collapse(item.text)
        if item_text and collapsed == item_text:
            return item
    return None


def find_matching_item(
    plan: HeadingPlan, page_number: int, text: str
) -> PositionedText | None:
    """Find the engine item behind a Markdown line, or None when it cannot be aligned."""
    exact = find_exact_item(plan, page_number, text)
    if exact is not None:
        # Exact wins over partial: an earlier body line that merely contains the
        # heading text must not shadow the item the line came from.
        return exact
    collapsed = _collapse(text)
    if len(collapsed) < _MIN_MATCH_CHARS:
        return None
    for item in plan.items_by_page.get(page_number, ()):
        item_text = _collapse(item.text)
        if len(item_text) >= _MIN_MATCH_CHARS and (
            item_text in collapsed or collapsed in item_text
        ):
            return item
    return None


def _normalize_line(line: str, page_number: int, plan: HeadingPlan) -> list[str]:
    """Re-decide one Markdown line's heading status; returns 1..2 lines."""
    heading = _HEADING_RE.match(line)
    if heading is not None:
        title = heading.group("title")
        item = find_matching_item(plan, page_number, title)
        if item is None:
            return [line]
        if not plan.is_heading_like(item):
            # Body text the engine read as a heading; the fonts say paragraph.
            return [title]
        level = plan.level_for(item)
        if level is None or level == len(heading.group("hashes")):
            return [line]
        return [f"{'#' * level} {title}"]

    merged = _TRAILING_BOLD_RE.match(line)
    if merged is not None:
        bold_text = merged.group("bold")
        # Split the tail off only when the engine saw the bold run as its own
        # line and the lead is not a list marker: a bold run inside a paragraph
        # or a bold list item is emphasis, not a glued heading.
        item = find_exact_item(plan, page_number, bold_text)
        lead = (merged.group("lead") or "").strip()
        if (
            item is not None
            and plan.is_heading_like(item)
            and _LIST_MARKER_RE.match(lead) is None
        ):
            level = plan.level_for(item)
            if level is not None:
                split = [f"{'#' * level} {_collapse(bold_text)}"]
                return [lead, *split] if lead else split
    return [line]


def normalize_heading_levels(
    markdown_by_page: Sequence[str], page_numbers: Sequence[int], items: Sequence[PositionedText]
) -> list[str]:
    """Rebuild each page's Markdown with document-wide heading levels.

    ``markdown_by_page`` and ``page_numbers`` run in parallel; ``page_numbers``
    are the one-indexed physical pages the Markdown belongs to. Pages without
    aligned engine items are returned unchanged.
    """
    plan = build_heading_plan(items)
    if plan is None:
        return list(markdown_by_page)
    normalized: list[str] = []
    for markdown, page_number in zip(markdown_by_page, page_numbers, strict=True):
        lines = markdown.split("\n")
        rebuilt: list[str] = []
        for line in lines:
            rebuilt.extend(_normalize_line(line, page_number, plan))
        normalized.append("\n".join(rebuilt))
    return normalized
