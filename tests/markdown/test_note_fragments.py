"""Splitting an authored note target from its `#Heading` fragment (#135)."""

import pytest

from basic_memory.markdown.note_fragments import split_heading_fragment


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        # A plain target names a note and nothing else.
        ("Meeting Notes", ("Meeting Notes", None)),
        # The fragment follows the first '#' and keeps its own spelling.
        ("Meeting Notes#Budget Discussion", ("Meeting Notes", "Budget Discussion")),
        ("plans/launch-plan.md#Decisions", ("plans/launch-plan.md", "Decisions")),
        # Only the first '#' separates: the rest stays in the heading.
        ("Notes#Budget#2026", ("Notes", "Budget#2026")),
        # A document heading can carry its duplicate selector.
        ("Notes#Decisions[1]", ("Notes", "Decisions[1]")),
        # Surrounding space in the fragment is not part of the heading.
        ("Notes#  Budget Discussion  ", ("Notes", "Budget Discussion")),
        # An empty fragment names no heading, so the target stays whole.
        ("Notes#", ("Notes#", None)),
        ("Notes#   ", ("Notes#   ", None)),
        # Block anchors cannot be read, so they are not split out.
        ("Notes#^block-id", ("Notes#^block-id", None)),
        ("Notes# ^block-id", ("Notes# ^block-id", None)),
        # The same-note form names no other note and keeps its '#'.
        ("#Heading", ("#Heading", None)),
        ("#^block-id", ("#^block-id", None)),
        ("  #Heading", ("  #Heading", None)),
        # A fragment with no note before it is not a note reference either.
        ("#", ("#", None)),
        ("", ("", None)),
    ],
)
def test_split_heading_fragment(target: str, expected: tuple[str, str | None]) -> None:
    assert split_heading_fragment(target) == expected


def test_split_heading_fragment_empty_note_part_is_not_a_split() -> None:
    """A target that starts with '#' names no note, so it stays whole (#2367)."""
    assert split_heading_fragment("#Budget Discussion") == ("#Budget Discussion", None)


def test_split_heading_fragment_is_spelling_not_identity() -> None:
    """Whether `C# Notes` is a note is the caller's question, not this split's.

    Every caller tries the literal spelling first, so a note genuinely named with a
    '#' wins; the split only says where a heading could start.
    """
    assert split_heading_fragment("C# Notes") == ("C", "Notes")
