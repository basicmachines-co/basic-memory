"""Structural section scanning for markdown note bodies.

A section is one heading-bounded span of a note body: the heading line through the
line before the next heading of the same or higher level (subsections stay inside
their parent, so spans nest). Sections are coordinates into canonical content —
body-relative line numbers and utf-8 byte offsets — never a copy of it (SPEC-47 /
issue #1403).

The scan is structural, not semantic: it runs on every markdown parse regardless of
the ``bm_parse_semantics`` opt-out, so graph-silent notes (e.g. PDF extraction text)
are still section-addressable.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import re

from markdown_it import MarkdownIt
from markdown_it.token import Token

# Path segments join on "/" for storage and for the split form of a selector.
# A heading whose own text contains "/" stays addressable: _match_sections tries
# the unsplit selector before that split. See that function for which spelling wins.
HEADING_PATH_SEPARATOR = "/"

# Plain parser: heading boundaries need no observation/relation plugins, and the
# token stream already skips fenced code blocks and handles setext headings.
_md = MarkdownIt()

# markdown-it normalizes "\r\n?|\n" to "\n" before assigning token line maps, so
# every coordinate in this module must count lines by that same terminator rule.
# str.split("\n") would fold a lone "\r" into its neighbouring line and shift
# every later heading out of sync with the token stream.
_LINE_TERMINATOR = re.compile(r"\r\n|\r|\n")


def _split_lines(text: str) -> list[str]:
    r"""Split text on markdown-it's line-terminator rule (``\r\n``, lone ``\r``, or ``\n``).

    Mirrors ``str.split("\n")`` shape: a trailing terminator leaves one empty
    artifact element. Returned lines carry no terminator characters, so joining
    with ``"\n"`` and re-splitting round-trips the same list.
    """
    return _LINE_TERMINATOR.split(text)


def _ends_with_terminator(text: str) -> bool:
    """True when the text ends on a line terminator (so split() grew an artifact)."""
    return text.endswith(("\n", "\r"))


def document_lines(text: str) -> list[str]:
    """Count physical Markdown lines, without a phantom line after a final newline.

    Unlike str.splitlines(), Unicode separators inside prose do not move the
    coordinates away from those used by the section and line-range reader.
    """
    if not text:
        return []
    lines = _split_lines(text)
    return lines[:-1] if _ends_with_terminator(text) else lines


def setext_heading_underlined_at(text: str, underline_line: int) -> bool:
    """Return whether a setext heading in ``text`` has its underline on ``underline_line``.

    ``underline_line`` is 0-indexed and counted by markdown-it's line rule. A setext
    heading token's map ends on the line after its underline.
    """
    return any(
        token.type == "heading_open"
        and token.markup in ("=", "-")
        and token.map is not None
        and token.map[1] == underline_line + 1
        for token in _md.parse(text)
    )


@dataclass(frozen=True, slots=True)
class MarkdownSection:
    """One heading-bounded span of a note body, addressed by its heading path.

    Lines are 1-indexed and body-relative (frontmatter excluded); offsets are
    utf-8 byte positions into the encoded body, with ``end_offset`` exclusive so
    ``body.encode()[start_offset:end_offset]`` round-trips the section bytes.
    """

    heading: str
    level: int
    path: tuple[str, ...]
    duplicate_index: int
    start_line: int
    end_line: int
    start_offset: int
    end_offset: int
    # The heading's last line: start_line for an ATX heading, the underline for setext.
    heading_end_line: int

    @property
    def heading_path(self) -> str:
        """The joined ancestor path stored in the section index."""
        return HEADING_PATH_SEPARATOR.join(self.path)


@dataclass(frozen=True, slots=True)
class _ScannedHeading:
    """One heading token flattened out of the markdown-it stream."""

    level: int
    text: str
    line_index: int
    # Exclusive 0-indexed end: a setext heading spans its text and its underline.
    end_line_index: int


def _scan_headings(body: str) -> list[_ScannedHeading]:
    """Collect heading levels, inline text, and 0-indexed start lines in order."""
    return _headings_from_tokens(_md.parse(body))


def _headings_from_tokens(tokens: list[Token]) -> list[_ScannedHeading]:
    headings: list[_ScannedHeading] = []
    for index, token in enumerate(tokens):
        if token.type != "heading_open" or token.map is None:
            continue
        # heading_open tags are always h1-h6; the following inline token carries the
        # authored heading text (trailing ATX hashes already stripped).
        headings.append(
            _ScannedHeading(
                level=int(token.tag[1:]),
                text=tokens[index + 1].content.strip(),
                line_index=token.map[0],
                end_line_index=token.map[1],
            )
        )
    return headings


def scan_sections(body: str, *, tokens: list[Token] | None = None) -> tuple[MarkdownSection, ...]:
    """Scan a frontmatter-stripped note body into its heading-bounded sections.

    The scan is pure and deterministic over the exact string given: read paths
    re-run it on the content bytes being served instead of trusting stored rows,
    so a section slice can never disagree with the text it slices.
    """
    if not body:
        return ()

    headings = _scan_headings(body) if tokens is None else _headings_from_tokens(tokens)
    if not headings:
        return ()

    lines = _split_lines(body)
    # A trailing terminator yields one empty artifact element in the split; it is
    # not a document line, but its start offset is exactly the body's byte length,
    # which makes it the natural exclusive end for the final section.
    line_count = len(lines) - 1 if _ends_with_terminator(body) else len(lines)

    # Offsets index the ORIGINAL bytes, so each line advances by its own
    # terminator's width ("\r\n" is two bytes; terminators are ASCII, so their
    # str length is their utf-8 byte length). findall yields one terminator per
    # split boundary, i.e. one for every line but the last.
    terminators = _LINE_TERMINATOR.findall(body)
    line_start_offsets: list[int] = []
    offset = 0
    for index, line in enumerate(lines):
        line_start_offsets.append(offset)
        offset += len(line.encode("utf-8"))
        if index < len(terminators):
            offset += len(terminators[index])
    total_bytes = offset

    def line_offset(line_index: int) -> int:
        return line_start_offsets[line_index] if line_index < len(lines) else total_bytes

    sections: list[MarkdownSection] = []
    # Stack of (level, heading) ancestors: a new heading pops everything at its own
    # level or deeper, so the stack always spells the open path down to it.
    path_stack: list[tuple[int, str]] = []
    duplicate_counts: dict[tuple[str, ...], int] = {}
    for position, heading in enumerate(headings):
        while path_stack and path_stack[-1][0] >= heading.level:
            path_stack.pop()
        path_stack.append((heading.level, heading.text))
        path = tuple(text for _, text in path_stack)
        duplicate_index = duplicate_counts.get(path, 0)
        duplicate_counts[path] = duplicate_index + 1

        # A section ends at the next heading of the same or higher level; the
        # heading-level cap of 6 bounds this look-ahead to linear total work.
        # Index the original list: copying every suffix is quadratic even when
        # the next heading immediately closes the section.
        end_line_index = line_count
        for later_position in range(position + 1, len(headings)):
            later = headings[later_position]
            if later.level <= heading.level:
                end_line_index = later.line_index
                break

        sections.append(
            MarkdownSection(
                heading=heading.text,
                level=heading.level,
                path=path,
                duplicate_index=duplicate_index,
                start_line=heading.line_index + 1,
                end_line=end_line_index,
                start_offset=line_start_offsets[heading.line_index],
                end_offset=line_offset(end_line_index),
                heading_end_line=heading.end_line_index,
            )
        )
    return tuple(sections)


# --- Read-time slicing (section=, lines=, max_tokens=) ---
#
# The note-read API re-runs scan_sections on the exact content it serves instead
# of consulting stored note_section rows: derived rows are eventually consistent,
# while these helpers are pure over the string in hand, so a slice can never
# disagree with the text it slices.

# Heuristic token budget: the repo carries no tokenizer dependency, so max_tokens
# is charged in characters at ~4 chars/token (the common English-plus-markdown
# approximation).
_CHARS_PER_TOKEN = 4

# The explicit truncation marker: appended as a final line, excluded from the
# budget, and naming the exact document-absolute line to resume reading from.
TRUNCATION_MARKER_TEMPLATE = (
    "… [truncated at max_tokens={max_tokens}; continue with lines={continue_line}-]"
)

_DUPLICATE_INDEX_SUFFIX = re.compile(r"\[(\d+)\]\s*$")
# ATX headings require the space after the hashes, so only "# Heading" forms are
# stripped from selector segments; "#tag"-like text stays literal.
_ATX_HEADING_PREFIX = re.compile(r"^#{1,6} ")


@dataclass(frozen=True, slots=True)
class SectionSelector:
    """A parsed ``section=`` selector: path segments plus a duplicate index.

    ``raw`` keeps the caller's original spelling for error messages. ``literal``
    is that spelling with any parsed index and one leading ATX prefix removed,
    before ``/`` is treated as a separator. Bare selectors address duplicate
    index 0 (the first section with that path).
    """

    raw: str
    segments: tuple[str, ...]
    duplicate_index: int
    literal: str
    # True when the suffix is interpreted as an index rather than heading text.
    indexed: bool = False


def parse_section_selector(selector: str, *, parse_index: bool = True) -> SectionSelector | None:
    """Parse a section selector, or return None when it is malformed.

    Accepted forms: ``"Decisions"``, ``"Auth/Decisions"`` (path form),
    ``"Heading[1]"`` (duplicate index on the last segment), and heading-styled
    segments like ``"## Auth"`` (leading hashes plus one space are stripped).
    """
    text = selector.strip()
    # One leading ATX prefix is heading markup, not part of the heading text, so
    # "## Pros / Cons" matches that heading before "/" is read as a separator.
    literal = _ATX_HEADING_PREFIX.sub("", text, count=1).strip()

    segments: list[str] = []
    for segment in text.split(HEADING_PATH_SEPARATOR):
        cleaned = _ATX_HEADING_PREFIX.sub("", segment.strip()).strip()
        if not cleaned:
            return None
        segments.append(cleaned)

    # An index follows a heading name. In "Archive/[2026]" the entire last
    # segment is the heading; "Archive/[2026][1]" selects its second occurrence.
    last = segments[-1]
    suffix = _DUPLICATE_INDEX_SUFFIX.search(last) if parse_index else None
    duplicate_index = 0
    indexed = False
    if suffix and suffix.start() > 0:
        duplicate_index = int(suffix.group(1))
        indexed = True
        segments[-1] = last[: suffix.start()].rstrip()
        literal = literal.removesuffix(suffix.group()).rstrip()
    return SectionSelector(
        raw=selector,
        segments=tuple(segments),
        duplicate_index=duplicate_index,
        literal=literal,
        indexed=indexed,
    )


@dataclass(frozen=True, slots=True)
class LineRange:
    """A 1-indexed inclusive document-absolute line range; ``end=None`` reads to EOF."""

    start: int
    end: int | None


def line_range_past_end(start_line: int, total_lines: int) -> str | None:
    """Return the error for a range that starts after the document's last line.

    Line 1 of an empty document stays readable: reading from the top is always valid,
    and it returns empty content rather than an error.
    """
    if start_line <= max(total_lines, 1):
        return None
    return f"start_line {start_line} is past the end of the document ({total_lines} lines)"


def parse_line_range(value: str) -> LineRange | None:
    """Parse ``"N-M"``, ``"N-"`` (to end), or ``"N"``; return None when malformed."""
    first, dash, last = (part.strip() for part in value.strip().partition("-"))
    if not first.isdigit():
        return None
    start = int(first)
    if start < 1:
        return None
    if not dash:
        return LineRange(start=start, end=start)
    if not last:
        return LineRange(start=start, end=None)
    if not last.isdigit():
        return None
    end = int(last)
    if end < start:
        return None
    return LineRange(start=start, end=end)


@dataclass(frozen=True, slots=True)
class NoteSlice:
    """One served slice of a note, with document-absolute coordinates.

    ``content`` never carries a frontmatter block unless an explicit line range
    covered it; line numbers always count over the full stored document
    (frontmatter included), matching line-range follow-up reads. An empty
    document has no line 1, so any slice of it is the empty range 0-0 of 0.
    """

    content: str
    section: str | None
    start_line: int
    end_line: int
    total_lines: int
    truncated: bool
    continue_line: int | None


@dataclass(frozen=True, slots=True)
class NoteSliceError:
    """A slice failure: an unknown, ambiguous, or out-of-range section, or a past-end range."""

    message: str


def _frontmatter_line_count(full_text: str) -> int:
    """Count the leading lines occupied by a well-formed opening frontmatter block.

    Structural, delimiter-only rule (top-of-file ``---`` fence pairs, matching
    ``mcp.note_reads.parse_opening_frontmatter``); YAML validity is deliberately
    not checked here — the markdown layer stays free of YAML parsing. Returns 0
    when no terminated block opens the document.
    """
    lines = _split_lines(full_text)
    if not lines or lines[0].strip() != "---":
        return 0
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            return index + 1
    return 0


def _section_labels(sections: tuple[MarkdownSection, ...]) -> list[str]:
    """Render heading paths in document order, bracket-suffixed for duplicates."""
    path_counts = Counter(section.heading_path for section in sections)
    return [
        f"{section.heading_path}[{section.duplicate_index}]"
        if path_counts[section.heading_path] > 1
        else section.heading_path
        for section in sections
    ]


def _split_matches(
    sections: tuple[MarkdownSection, ...],
    segments: tuple[str, ...],
) -> list[MarkdownSection]:
    """Sections whose path ends with the split parent/child segments."""
    return [section for section in sections if section.path[-len(segments) :] == segments]


def _unsplit_matches(
    sections: tuple[MarkdownSection, ...],
    literal: str,
) -> list[MarkdownSection]:
    """Match the selector text whole: full heading path, then one heading's text.

    An exact ``heading_path`` hit is decisive. That is the spelling the
    available-sections list prints, so the listed name selects that section
    even when a shorter heading text would also match.
    """
    by_path = [section for section in sections if section.heading_path == literal]
    if by_path:
        return by_path
    return [section for section in sections if section.heading == literal]


def _match_sections(
    sections: tuple[MarkdownSection, ...],
    selector: SectionSelector,
) -> list[MarkdownSection]:
    """Match a selector, trying an unsplit heading path before ``/`` segments.

    ``Plan/Other`` still splits into a parent/child suffix. The split is not
    the first try when it would drop whitespace that is part of a heading
    (``Plan/Pros / Cons`` versus segments ``Plan``, ``Pros``, ``Cons``), and
    it is not the last try when it finds nothing (a heading ``Pros/Cons``).
    The unsplit text then matches a ``heading_path`` or, failing that, one
    heading's text (``Pros / Cons``). When the split spelling and the heading
    path are the same string, an existing parent/child match wins over a
    heading that contains ``/``.
    """
    split_matches = _split_matches(sections, selector.segments)
    split_spelling = HEADING_PATH_SEPARATOR.join(selector.segments)
    # Trigger: joining the stripped segments is not the selector text.
    # Why: segment stripping drops spaces around "/", so "Pros / Cons" becomes
    #      Pros, Cons and can never name the heading the list just printed.
    # Outcome: the unsplit text wins when it names a heading path or heading.
    if selector.literal != split_spelling:
        unsplit = _unsplit_matches(sections, selector.literal)
        if unsplit:
            return unsplit
    if split_matches:
        return split_matches
    # Trigger: "/" segments match no path.
    # Why: a heading such as "Pros/Cons" has no segment boundary to split on,
    #      so its listed path is invisible to the parent/child match.
    # Outcome: the same unsplit comparison addresses that heading.
    return _unsplit_matches(sections, selector.literal)


def _ambiguity_message(
    raw: str,
    note_label: str,
    paths: list[tuple[str, ...]],
) -> str:
    """Explain an ambiguous selector. Distinct paths use their passable spellings.

    When a heading contains ``/``, two different paths can join to one spelling.
    Those are shown as headings separated by `` > ``, which is not itself a
    selector: the parent/child segmentation keeps the joined spelling, and a
    slash heading is named by its own text when that text is unique.
    """
    labels = [HEADING_PATH_SEPARATOR.join(path) for path in paths]
    if len(set(labels)) == len(labels):
        return f"Section '{raw}' is ambiguous{note_label}. Qualify it: {', '.join(labels)}."
    rendered = "; ".join(" > ".join(path) for path in paths)
    return (
        f"Section '{raw}' is ambiguous{note_label}. "
        f"It spells more than one heading path: {rendered}."
    )


def _find_section(
    sections: tuple[MarkdownSection, ...],
    selector: SectionSelector,
    note_title: str | None,
    *,
    for_edit: bool = False,
) -> tuple[MarkdownSection, str] | NoteSliceError:
    """Match a selector against scanned sections, returning the section and its label.

    Comparison is exact and case-sensitive. ``_match_sections`` decides which
    spelling wins when a heading contains ``/``.
    """
    note_label = f" in note '{note_title}'" if note_title else ""
    matches = _match_sections(sections, selector)
    # Keep working duplicate selectors. If that occurrence doesn't exist, the
    # suffix may be part of the heading itself, as in "Budget [2026]".
    if selector.indexed and not any(
        section.duplicate_index == selector.duplicate_index for section in matches
    ):
        literal = parse_section_selector(selector.raw, parse_index=False)
        if literal is not None and (literal_matches := _match_sections(sections, literal)):
            selector, matches = literal, literal_matches
    if not matches:
        available = ", ".join(_section_labels(sections)) or "(note has no headings)"
        return NoteSliceError(
            f"Section '{selector.raw}' not found{note_label}. Available sections: {available}."
        )

    distinct_paths = list(dict.fromkeys(section.path for section in matches))
    if len(distinct_paths) > 1:
        return NoteSliceError(_ambiguity_message(selector.raw, note_label, distinct_paths))

    # All matches share one full path; document order equals duplicate_index order.
    if for_edit and len(matches) > 1 and not selector.indexed:
        choices = ", ".join(_section_labels(tuple(matches)))
        return NoteSliceError(
            f"Multiple sections found with header '{selector.raw}'{note_label}. "
            f"Name one: {choices}."
        )
    for section in matches:
        if section.duplicate_index == selector.duplicate_index:
            label = (
                f"{section.heading_path}[{section.duplicate_index}]"
                if len(matches) > 1
                else section.heading_path
            )
            return section, label
    return NoteSliceError(
        f"Section '{selector.raw}' not found{note_label}: {len(matches)} section(s) share "
        f"the path '{matches[0].heading_path}' (duplicate indexes 0-{len(matches) - 1})."
    )


@dataclass(frozen=True, slots=True)
class SectionSpan:
    """Where a selected section sits in a full document, for edits.

    Positions are 0-indexed into ``full_text.split("\\n")`` and count the whole
    document, frontmatter included. ``end`` and ``subsections_start`` are exclusive.
    """

    heading: str
    level: int
    label: str
    heading_start: int
    # First line after the heading; a setext heading spans two lines.
    body_start: int
    # The next heading of the same or higher level, or the end of the document.
    end: int
    # The first subsection heading, or `end` when the section has none.
    subsections_start: int


def locate_section(
    full_text: str,
    selector: SectionSelector,
    *,
    note_title: str | None = None,
) -> SectionSpan | NoteSliceError:
    """Find the section an edit addresses, with the same selector reads use.

    Reads take the first of several same-path sections; an edit refuses instead,
    unless the selector names one with [n], because changing the wrong section
    loses text.
    """
    doc_lines = _split_lines(full_text)
    frontmatter_lines = _frontmatter_line_count(full_text)
    sections = scan_sections("\n".join(doc_lines[frontmatter_lines:]))
    found = _find_section(sections, selector, note_title, for_edit=True)
    if isinstance(found, NoteSliceError):
        return found
    matched, label = found
    position = sections.index(matched)
    following = sections[position + 1] if position + 1 < len(sections) else None
    subsections_start = (
        following.start_line - 1
        if following is not None and following.start_line <= matched.end_line
        else matched.end_line
    )
    return SectionSpan(
        heading=matched.heading,
        level=matched.level,
        label=label,
        heading_start=frontmatter_lines + matched.start_line - 1,
        body_start=frontmatter_lines + matched.heading_end_line,
        end=frontmatter_lines + matched.end_line,
        subsections_start=frontmatter_lines + subsections_start,
    )


def _token_budget_line_count(text: str, text_lines: list[str], budget_chars: int) -> int | None:
    """Return how many leading lines of ``text`` to keep, or None when no cut applies.

    Cut preference: section boundary first, then paragraph (blank-line) boundary,
    then the last full line within budget. Never cuts mid-line, and always keeps
    the first nonblank line so a small budget cannot return only whitespace. An
    over-budget first content line is served whole — there is no boundary to cut at.
    """
    if len(text) <= budget_chars:
        return None
    line_count = len(text_lines)
    if line_count <= 1:
        return None
    minimum = next((index + 1 for index, line in enumerate(text_lines) if line.strip()), line_count)
    if minimum == line_count:
        return None

    # prefix_lengths[k] == len("\n".join(text_lines[:k]))
    prefix_lengths = [0]
    for index, line in enumerate(text_lines):
        separator = 1 if index > 0 else 0
        prefix_lengths.append(prefix_lengths[-1] + separator + len(line))

    def fits(kept: int) -> bool:
        return prefix_lengths[kept] <= budget_chars

    # Section boundaries strictly after the slice start (its own heading, when the
    # slice begins with one, is never a cut point).
    section_cuts = [
        section.start_line - 1 for section in scan_sections(text) if section.start_line > 1
    ]
    fitting = [kept for kept in section_cuts if kept >= minimum and fits(kept)]
    if fitting:
        return max(fitting)

    paragraph_cuts = [
        index for index, line in enumerate(text_lines) if index >= 1 and not line.strip()
    ]
    fitting = [kept for kept in paragraph_cuts if kept >= minimum and fits(kept)]
    if fitting:
        return max(fitting)

    # Line backstop: the largest whole-line prefix within budget; when even the
    # first content line exceeds the budget, keep it and its leading whitespace
    # anyway, preserving coordinates and serving actual content.
    for kept in range(line_count - 1, minimum - 1, -1):
        if fits(kept):
            return kept
    return minimum


def slice_note_content(
    full_text: str,
    *,
    section: SectionSelector | None = None,
    lines: LineRange | None = None,
    max_tokens: int | None = None,
    note_title: str | None = None,
) -> NoteSlice | NoteSliceError:
    """Slice a full stored note document by section, line range, and/or token budget.

    ``full_text`` is the exact content being served (frontmatter included). Section
    and token-budget slices exclude the frontmatter block; an explicit line range
    addresses the full document so continue-reads and cat coordinates agree. All
    returned coordinates are document-absolute 1-indexed lines; served content
    joins lines with "\\n", so CR/CRLF terminators come back normalized.
    """
    if section is not None and lines is not None:
        raise ValueError("section and lines are mutually exclusive")
    if section is None and lines is None and max_tokens is None:
        raise ValueError("slice_note_content requires section, lines, or max_tokens")

    doc_lines = _split_lines(full_text)
    total_lines = 0
    if full_text:
        total_lines = len(doc_lines) - 1 if _ends_with_terminator(full_text) else len(doc_lines)

    section_label: str | None = None
    if section is not None:
        frontmatter_lines = _frontmatter_line_count(full_text)
        # _split_lines strips terminators, so this join is the terminator-
        # normalized document suffix: re-splitting it yields these exact lines,
        # and scanned coordinates translate by the frontmatter offset.
        body = "\n".join(doc_lines[frontmatter_lines:])
        found = _find_section(scan_sections(body), section, note_title)
        if isinstance(found, NoteSliceError):
            return found
        matched, section_label = found
        start_line = frontmatter_lines + matched.start_line
        end_line = frontmatter_lines + matched.end_line
    elif lines is not None:
        # Trigger: the range starts after the last line.
        # Why: clamping only the end produced an inverted "Lines 500-17" range.
        # Outcome: the read fails with a message naming the document length.
        past_end = line_range_past_end(lines.start, total_lines)
        if past_end is not None:
            return NoteSliceError(past_end)
        start_line = lines.start
        end_line = min(lines.end, total_lines) if lines.end is not None else total_lines
    else:
        # max_tokens alone budgets the whole body: slices never carry frontmatter.
        frontmatter_lines = _frontmatter_line_count(full_text)
        start_line = frontmatter_lines + 1
        end_line = total_lines

    # Trigger: the document has no lines at all (an empty text file).
    # Why: a range from line 1 to the last line came back as 1-0, a range that
    #      ends before it starts, which no follow-up read can use.
    # Outcome: the empty range 0-0 of 0, with empty content.
    if total_lines == 0:
        start_line = end_line = 0

    selected = doc_lines[max(start_line - 1, 0) : end_line]
    content = "\n".join(selected)
    truncated = False
    continue_line: int | None = None
    if max_tokens is not None:
        kept = _token_budget_line_count(content, selected, max_tokens * _CHARS_PER_TOKEN)
        if kept is not None:
            continue_line = start_line + kept
            end_line = start_line + kept - 1
            marker = TRUNCATION_MARKER_TEMPLATE.format(
                max_tokens=max_tokens, continue_line=continue_line
            )
            content = "\n".join(selected[:kept]) + "\n" + marker
            truncated = True

    return NoteSlice(
        content=content,
        section=section_label,
        start_line=start_line,
        end_line=end_line,
        total_lines=total_lines,
        truncated=truncated,
        continue_line=continue_line,
    )
