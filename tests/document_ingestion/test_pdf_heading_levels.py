"""Tests for document-wide pdf heading normalization (#2142)."""

from __future__ import annotations

from dataclasses import dataclass

from basic_memory.document_ingestion.pdf_heading_levels import (
    build_heading_plan,
    normalize_heading_levels,
)


@dataclass(frozen=True)
class FakeItem:
    """The engine's positioned text item (pages are one-indexed)."""

    page: int
    text: str
    font_size: float
    is_bold: bool


# The repro from the issue: a 20pt bold title, 14pt bold section headings on
# two pages, 12pt regular body text.
ISSUE_ITEMS = (
    FakeItem(1, "Quarterly Field Notes", 20.0, True),
    FakeItem(1, "Observations from the Q3 site visits to the coastal monitoring stations.", 12.0, False),
    FakeItem(1, "Station summary", 14.0, True),
    FakeItem(1, "- North Point: sensors calibrated, battery at 82%.", 12.0, False),
    FakeItem(1, "- Harbor Mouth: salinity drift of 0.4 ppt since last visit.", 12.0, False),
    FakeItem(1, "- Kelp Bed C: camera housing replaced.", 12.0, False),
    FakeItem(2, "Follow-ups", 14.0, True),
    FakeItem(2, "Order two spare housings before the winter storms.", 12.0, False),
    FakeItem(2, "Re-run the salinity calibration at Harbor Mouth in October.", 12.0, False),
    FakeItem(2, "Contact: field team lead.", 12.0, False),
)


def test_same_size_headings_get_the_same_level_across_pages() -> None:
    # pdf-inspector levels per page: "Station summary" (beside the 20pt title)
    # came out H2 while "Follow-ups" (largest on its own page) came out H1.
    page_markdowns = ["# Quarterly Field Notes\n\n## Station summary\n", "# Follow-ups\n"]

    normalized = normalize_heading_levels(page_markdowns, [1, 2], ISSUE_ITEMS)

    assert normalized == ["# Quarterly Field Notes\n\n## Station summary\n", "## Follow-ups\n"]


def test_merged_bold_heading_is_split_into_its_own_heading_line() -> None:
    # "Station summary" glued to the paragraph above it as inline bold.
    page_markdowns = [
        "# Quarterly Field Notes\n\nObservations from the Q3 site visits. **Station summary**\n"
    ]

    normalized = normalize_heading_levels(page_markdowns, [1], ISSUE_ITEMS)

    assert normalized == [
        "# Quarterly Field Notes\n\nObservations from the Q3 site visits.\n## Station summary\n"
    ]


def test_inline_bold_run_at_paragraph_tail_is_not_split_into_a_heading() -> None:
    # "important" is body-size emphasis inside the paragraph line: the engine
    # item carries the whole line, so the bold tail is not a glued heading.
    items = (FakeItem(1, "This is important", 12.0, False),)
    page_markdowns = ["This is **important**\n"]

    normalized = normalize_heading_levels(page_markdowns, [1], items)

    assert normalized == page_markdowns


def test_bold_list_item_is_kept_as_a_list_item() -> None:
    # A bold run that is a list item's content stays in the list: "-" plus a
    # heading would rewrite the engine's canonical list structure.
    items = (FakeItem(1, "Critical warning", 14.0, True),)
    page_markdowns = ["- **Critical warning**\n"]

    normalized = normalize_heading_levels(page_markdowns, [1], items)

    assert normalized == page_markdowns


def test_heading_text_inside_an_earlier_body_line_does_not_shadow_the_real_heading() -> None:
    # A body item earlier on the page contains the heading text ("See Station
    # summary for details."); the exact match must win over the substring match
    # so the real heading keeps its heading status instead of being demoted to
    # body text. The level is re-decided from this document's own size ranks,
    # so the only heading size here comes out H1.
    items = (
        FakeItem(1, "See Station summary for details.", 12.0, False),
        FakeItem(1, "Station summary", 14.0, True),
    )
    page_markdowns = ["## Station summary\n"]

    normalized = normalize_heading_levels(page_markdowns, [1], items)

    assert normalized == ["# Station summary\n"]


def test_body_text_read_as_a_heading_is_demoted() -> None:
    # "Contact: field team lead." is 12pt regular, the body size: not a heading.
    page_markdowns = ["## Contact: field team lead.\n\nOrder two spare housings.\n"]

    normalized = normalize_heading_levels(page_markdowns, [2], ISSUE_ITEMS)

    assert normalized == ["Contact: field team lead.\n\nOrder two spare housings.\n"]


def test_no_positioned_items_leaves_markdown_unchanged() -> None:
    page_markdowns = ["# Sparse page\n\nBody.\n"]

    normalized = normalize_heading_levels(page_markdowns, [1], [])

    assert normalized == page_markdowns


def test_unalignable_heading_line_is_kept_as_extracted() -> None:
    # A heading whose text matches no engine item cannot be re-decided.
    items = (FakeItem(1, "Known heading", 14.0, True),)
    page_markdowns = ["# Known heading\n\n# Unaligned heading\n"]

    normalized = normalize_heading_levels(page_markdowns, [1], items)

    assert normalized == page_markdowns


def test_heading_plan_ranks_sizes_largest_first_and_caps_levels() -> None:
    items = tuple(
        FakeItem(1, f"level-{size}", size, True)
        for size in (40.0, 32.0, 26.0, 22.0, 18.0, 16.0, 14.0)
    )

    plan = build_heading_plan(items)

    assert plan is not None
    assert plan.level_for(items[0]) == 1
    assert plan.level_for(items[5]) == 6
    assert plan.level_for(items[6]) == 6
