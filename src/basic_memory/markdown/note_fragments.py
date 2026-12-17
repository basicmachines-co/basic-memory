"""Split an authored note target from the heading fragment that follows it.

A target such as ``Meeting Notes#Budget Discussion`` names the note ``Meeting
Notes`` and a heading inside it, the same spelling Obsidian and GitHub links use.
The note part is the identity the graph and every resolver work with; the fragment
is authored navigation that stays as written in the note's Markdown and in the
stored relation target. See #135.

Block anchors (``Note#^block-id``) are deliberately not split: nothing here can
address a block, so the whole spelling stays one target that resolves to no note.
A same-note head (``#Heading``) keeps its leading ``#`` for the same reason: it
names no other note, and the parser drops such a link before resolution runs.

The split is at the target's first ``#``, the spelling Obsidian and GitHub use. A
note whose own name carries a ``#`` is therefore reached by its whole literal
spelling (``[[C# Notes]]``), never with a heading after it; every caller tries the
literal spelling first, so that note still wins.
"""

# The one separator this module splits on: a target's first ``#``.
HEADING_FRAGMENT_SEPARATOR = "#"


def split_heading_fragment(target: str) -> tuple[str, str | None]:
    """Split one authored target into its note part and its heading fragment.

    The note part is the identity to resolve; the fragment, when there is one, is
    the heading to navigate to, spelled as the author wrote it.

    Nothing is split when the target carries no fragment this reader understands:
    no ``#`` at all, an empty one (``Note#``), a block anchor (``Note#^block-id``),
    or the same-note form (``#Heading``), which names no note.
    """
    note, separator, fragment = target.partition(HEADING_FRAGMENT_SEPARATOR)
    heading = fragment.strip()
    if not separator or not note.strip() or not heading or heading.startswith("^"):
        return target, None
    return note.rstrip(), heading
