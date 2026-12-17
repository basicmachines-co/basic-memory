"""Tests for on-demand Markdown checklist extraction (#1242).

Pure-function tests over authored Markdown: no fixtures, no I/O. The point of
the module is that it reads the note's own bytes, so these pin the coordinates
(1-based, whole document), the marker vocabulary, and what is deliberately not a
checklist item.
"""

from textwrap import dedent

import pytest

from basic_memory.markdown.checklists import extract_checklists


def test_mixed_nested_lists_keep_order_depth_text_and_lines():
    text = dedent("""\
        # Plan

        - [ ] draft
        - [x] review
          - [X] read it
          - [ ] comment

        1. [ ] ship
           - [-] stage
        """)

    items = extract_checklists(text)

    assert [(item.line, item.depth, item.text) for item in items] == [
        (3, 1, "draft"),
        (4, 1, "review"),
        (5, 2, "read it"),
        (6, 2, "comment"),
        (8, 1, "ship"),
        (9, 2, "stage"),
    ]
    assert all(item.headings == ("Plan",) for item in items)


@pytest.mark.parametrize(
    ("marker", "checked"),
    [
        (" ", False),
        ("x", True),
        ("X", True),
        ("-", False),
        ("/", False),
        (">", False),
        ("?", False),
        ("!", False),
        ("*", False),
    ],
)
def test_only_x_and_uppercase_x_count_as_checked(marker, checked):
    (item,) = extract_checklists(f"- [{marker}] work\n")

    assert item.marker == marker
    assert item.checked is checked


def test_repeated_and_nested_headings_group_items_by_their_own_path():
    text = dedent("""\
        # A

        - [ ] under a

        ## B

        ### C

        - [ ] under c

        ## D

        - [ ] under d

        ## Notes

        - [ ] first notes

        ## Notes

        - [ ] second notes
        """)

    items = extract_checklists(text)

    assert [item.headings for item in items] == [
        ("A",),
        ("A", "B", "C"),
        ("A", "D"),
        ("A", "Notes"),
        ("A", "Notes"),
    ]


def test_code_blocks_and_inline_code_do_not_yield_items():
    text = dedent("""\
        # Plan

        ```
        - [ ] not ours
        ```

        ~~~markdown
        - [x] also not ours
        ~~~

            - [ ] indented code

        - [ ] keep `- [ ] inside a code span`
        """)

    items = extract_checklists(text)

    assert [item.text for item in items] == ["keep `- [ ] inside a code span`"]


@pytest.mark.parametrize(
    "line",
    ["- [decision] x", "- [learning] y", "- [a] z"],
)
def test_observation_categories_are_not_checklist_items(line):
    """The one-character and multi-character category shapes stay observations."""
    assert extract_checklists(f"# Plan\n\n{line}\n") == ()


def test_an_empty_box_is_a_checklist_item_with_no_text():
    (item,) = extract_checklists("- [ ]")

    assert (item.marker, item.checked, item.text) == (" ", False, "")


def test_task_marker_line_is_a_checklist_item_not_an_observation():
    items = extract_checklists("# Plan\n\n- [x] done\n")

    assert [(item.marker, item.checked, item.text) for item in items] == [("x", True, "done")]


def test_frontmatter_lines_offset_every_line_and_mint_no_heading():
    text = dedent("""\
        ---
        title: Plan
        type: note
        ---

        - [ ] first
        """)

    (item,) = extract_checklists(text)

    assert item.line == 6
    assert item.headings == ()


def test_first_line_offsets_a_section_slice():
    text = "## Goals\n\n- [ ] one\n- [x] two\n"

    items = extract_checklists(text, first_line=7)

    assert [item.line for item in items] == [9, 10]
    assert items[0].headings == ("Goals",)


def test_a_section_slice_written_at_line_one_still_skips_its_own_frontmatter():
    """A slice that happens to open with `---` is frontmatter only at line 1."""
    text = "---\n\n- [ ] after a rule\n"

    items = extract_checklists(text)

    # The lone `---` opens no terminated frontmatter block, so nothing is skipped.
    assert [(item.line, item.text) for item in items] == [(3, "after a rule")]


@pytest.mark.parametrize("text", ["", "\n", "# Plan\n\nprose only\n", "---\ntitle: T\n---\n"])
def test_documents_without_checklists_return_nothing(text):
    assert extract_checklists(text) == ()


def test_item_text_keeps_authored_inline_markdown():
    text = "- [ ] **bold** and [[Linked Note]] and `code`\n"

    (item,) = extract_checklists(text)

    assert item.text == "**bold** and [[Linked Note]] and `code`"
