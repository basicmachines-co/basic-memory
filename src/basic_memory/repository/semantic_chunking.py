"""Pure semantic chunk planning for vector indexing."""

import hashlib
import json
import re
from bisect import bisect_left
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol, TypedDict

from basic_memory.repository.token_budget import TokenBudget
from basic_memory.schemas.search import SearchItemType
from basic_memory.utils import strip_nul_bytes

MAX_VECTOR_CHUNK_CHARS = 900
VECTOR_CHUNK_OVERLAP_CHARS = 120

_HEADER_LINE_PATTERN = re.compile(r"^\s*#{1,6}\s+")


@dataclass(frozen=True, slots=True)
class CharacterBudget:
    """The model-independent chunk size, measured in characters."""

    max_chars: int
    overlap_chars: int

    def fits(self, text: str) -> bool:
        return len(text) <= self.max_chars

    def windows(self, text: str) -> list[str]:
        """Cut one unbroken line into overlapping character windows."""
        text_value = text.strip()
        chunks: list[str] = []
        start = 0
        while start < len(text_value):
            end = min(len(text_value), start + self.max_chars)
            chunk = text_value[start:end].strip()
            if chunk:
                chunks.append(chunk)
            if end >= len(text_value):
                break
            start = max(0, end - self.overlap_chars)
        return chunks


type ChunkBudget = CharacterBudget | TokenBudget

CHARACTER_BUDGET = CharacterBudget(MAX_VECTOR_CHUNK_CHARS, VECTOR_CHUNK_OVERLAP_CHARS)


class SemanticSourceRow(Protocol):
    """Search row fields needed to build semantic chunks."""

    @property
    def id(self) -> int: ...

    @property
    def type(self) -> str: ...

    @property
    def title(self) -> str | None: ...

    @property
    def permalink(self) -> str | None: ...

    @property
    def content_snippet(self) -> str | None: ...

    @property
    def category(self) -> str | None: ...

    @property
    def relation_type(self) -> str | None: ...


class VectorChunkRecord(TypedDict):
    """One deterministic chunk input for vector synchronization.

    ``chunk_key`` is the chunk's identity: its source row type, the hash of its text,
    and an occurrence number for identical text within one entity. Unchanged text keeps
    its key, and therefore its embedding, across note rewrites.

    ``source_row_id`` and ``chunk_index`` locate the chunk: the search_index row it was
    cut from and its position in that row. A rewrite recreates observation and relation
    rows with new ids, so the location changes while the identity does not.
    """

    chunk_key: str
    chunk_text: str
    source_hash: str
    source_type: str
    source_row_id: int
    chunk_index: int


@dataclass(frozen=True, slots=True)
class VectorChunkBuildResult:
    """Chunk records plus duplicate-source diagnostics for the caller."""

    records: list[VectorChunkRecord]
    duplicate_chunk_keys: int


def compose_row_source_text(row: SemanticSourceRow) -> str:
    """Build the human-readable text embedded for one search row."""
    if row.type == SearchItemType.ENTITY.value:
        row_parts = [
            row.title or "",
            row.permalink or "",
            row.content_snippet or "",
        ]
        return "\n\n".join(part for part in row_parts if part)

    if row.type == SearchItemType.OBSERVATION.value:
        row_parts = [
            row.title or "",
            row.permalink or "",
            row.category or "",
            row.content_snippet or "",
        ]
        return "\n\n".join(part for part in row_parts if part)

    row_parts = [
        row.title or "",
        row.permalink or "",
        row.relation_type or "",
        row.content_snippet or "",
    ]
    return "\n\n".join(part for part in row_parts if part)


def vector_chunk_key(source_type: str, source_hash: str, occurrence: int) -> str:
    """Identity of a chunk within its entity, independent of where the text sits.

    The key never contains a search_index row id. Updating a note deletes and recreates
    its observations and relations, so their row ids change on every write; a key built
    from them made every unchanged observation look new and re-embedded the whole note.
    """
    return f"{source_type}:{source_hash}:{occurrence}"


def build_vector_chunk_records(
    rows: Iterable[SemanticSourceRow],
    token_budget: TokenBudget | None = None,
) -> VectorChunkBuildResult:
    """Build one deterministic chunk record per logical search-row chunk."""
    chunks_by_location: dict[tuple[str, int, int], tuple[str, str]] = {}
    duplicate_chunk_keys = 0

    for row in rows:
        source_text = compose_row_source_text(row)
        chunks = split_text_into_chunks(source_text, token_budget)
        for chunk_index, chunk_text in enumerate(chunks):
            # Trigger: the source row carried a NUL byte from a writer that predates
            #   the sanitizing boundaries.
            # Why: search_vector_chunks.chunk_text is a text column that cannot store
            #   \x00, and _persist_embeddings re-verifies this exact hash against the
            #   fetched text — hashing unsanitized text would fail that check forever.
            # Outcome: the stored chunk text and its source_hash agree.
            chunk_text = strip_nul_bytes(chunk_text)
            location = (row.type, row.id, chunk_index)
            # SQLite FTS5 can return duplicate logical rows because it does not
            # enforce relational uniqueness. Collapse them before assigning keys,
            # or one logical chunk would be counted as two occurrences.
            if location in chunks_by_location:
                duplicate_chunk_keys += 1
            source_hash = hashlib.sha256(chunk_text.encode("utf-8")).hexdigest()
            chunks_by_location[location] = (chunk_text, source_hash)

    # Identical text within one entity (a repeated observation) gets one key per
    # occurrence, numbered in row order, so each copy keeps its own manifest row.
    occurrences: dict[tuple[str, str], int] = {}
    records: list[VectorChunkRecord] = []
    for (source_type, source_row_id, chunk_index), (
        chunk_text,
        source_hash,
    ) in chunks_by_location.items():
        occurrence = occurrences.get((source_type, source_hash), 0)
        occurrences[(source_type, source_hash)] = occurrence + 1
        records.append(
            {
                "chunk_key": vector_chunk_key(source_type, source_hash, occurrence),
                "chunk_text": chunk_text,
                "source_hash": source_hash,
                "source_type": source_type,
                "source_row_id": source_row_id,
                "chunk_index": chunk_index,
            }
        )

    return VectorChunkBuildResult(
        records=records,
        duplicate_chunk_keys=duplicate_chunk_keys,
    )


def build_entity_fingerprint(chunk_records: Iterable[VectorChunkRecord]) -> str:
    """Hash the semantic chunk inputs for one entity.

    Vector eligibility follows the derived search rows rather than raw file
    bytes. Title, permalink, or observation changes therefore invalidate the
    entity fingerprint even when unrelated file bytes do not.

    The location of each chunk is part of the fingerprint. A rewrite that keeps every
    chunk's text but recreates its rows must not fast-skip the entity, or the manifest
    would keep pointing search hits at deleted search_index rows.
    """
    canonical_records = [
        {
            "chunk_key": record["chunk_key"],
            "source_hash": record["source_hash"],
            "source_row_id": record["source_row_id"],
            "chunk_index": record["chunk_index"],
        }
        for record in sorted(chunk_records, key=lambda record: record["chunk_key"])
    ]
    payload = json.dumps(canonical_records, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def split_text_into_chunks(text_value: str, token_budget: TokenBudget | None = None) -> list[str]:
    """Split semantic source text at Markdown-aware boundaries.

    ``token_budget`` splits again only the chunks the embedding model would truncate.
    Every other chunk keeps its exact text, and so its key and stored vector.
    """
    normalized = (text_value or "").strip()
    if not normalized:
        return []

    sections = [section.strip() for section in _split_at_headings(normalized)]
    chunks = _pack_sections(sections, CHARACTER_BUDGET)
    if token_budget is None:
        return chunks

    fitted: list[str] = []
    for chunk in chunks:
        if token_budget.fits(chunk):
            fitted.append(chunk)
        else:
            fitted.extend(_pack_sections(_split_at_headings(chunk), token_budget))
    return fitted


def _split_at_headings(text_value: str) -> list[str]:
    # Headings are the only structural boundary we split on. Bullets are NOT
    # given their own chunk: a list item is not a standalone unit of meaning
    # here. The entity-body vector carries the note's context, so its bullets
    # stay packed with the surrounding text up to the size budget. Per-fact
    # retrieval vectors come from the entity's observation and relation search
    # rows, which are embedded separately and carry their own identity.
    sections: list[str] = []
    current_section: list[str] = []
    for line in text_value.splitlines():
        if _HEADER_LINE_PATTERN.match(line) and current_section:
            sections.append("\n".join(current_section).rstrip())
            current_section = [line]
        else:
            current_section.append(line)
    if current_section:
        sections.append("\n".join(current_section).rstrip())
    return sections


def _pack_sections(sections: list[str], budget: ChunkBudget) -> list[str]:
    """Pack whole sections into chunks up to the budget, splitting only oversized ones."""
    chunked_sections: list[str] = []
    current_chunk = ""

    for section in sections:
        if not budget.fits(section):
            if current_chunk:
                chunked_sections.append(current_chunk)
                current_chunk = ""
            long_chunks = _split_long_section(section, budget)
            if long_chunks:
                chunked_sections.extend(long_chunks[:-1])
                current_chunk = long_chunks[-1]
            continue

        candidate = section if not current_chunk else f"{current_chunk}\n\n{section}"
        if budget.fits(candidate):
            current_chunk = candidate
            continue

        chunked_sections.append(current_chunk)
        current_chunk = section

    if current_chunk:
        chunked_sections.append(current_chunk)

    return [chunk for chunk in chunked_sections if chunk.strip()]


def _split_long_section(section_text: str, budget: ChunkBudget) -> list[str]:
    """Break a section that exceeds the size budget at line boundaries.

    Lines — heading, prose, and bullet lines alike — are packed into chunks up
    to the budget, so the heading rides the first packed chunk and a word or a
    ``[[wikilink]]`` is never cut across a chunk edge. A bullet is just a line
    here; it gets no chunk of its own. Only a single line that is itself over
    the budget falls back to the budget's own windows, which carry the overlap.
    Token-sized chunks also overlap by one line.
    """
    chunks: list[str] = []
    lines = section_text.splitlines()
    start = 0
    while start < len(lines):
        if not budget.fits(lines[start]):
            chunks.extend(budget.windows(lines[start]))
            start += 1
            continue

        end = _end_of_fitting_lines(lines, start, budget)
        packed = _join_without_blank_edges(lines[start:end])
        start = _next_chunk_start(lines, start, end, budget)
        # Trigger: a heading and the paragraph after it do not fit one chunk together.
        # Why: with a 128-token budget that is an ordinary paragraph, and a chunk holding
        #   only a heading matches queries without holding any answer.
        # Outcome: the heading opens the paragraph's first window. The character budget
        #   keeps them apart, because joining them would re-embed existing notes.
        if (
            isinstance(budget, TokenBudget)
            and end < len(lines)
            and "\n" not in packed
            and _HEADER_LINE_PATTERN.match(packed)
        ):
            chunks.extend(budget.windows(f"{packed}\n\n{lines[end]}"))
            start = end + 1
        elif packed:
            chunks.append(packed)
    return chunks


def _end_of_fitting_lines(lines: list[str], start: int, budget: ChunkBudget) -> int:
    """Return where the longest run of lines that fits one chunk ends.

    Bisecting measures a chunk a few times instead of once per line, which matters when
    measuring runs a tokenizer. The line at ``start`` is already known to fit.
    """
    # Lines are joined by newlines, so even empty ones cannot outnumber the characters.
    last = min(len(lines), start + MAX_VECTOR_CHUNK_CHARS + 1)
    return bisect_left(
        range(last),
        True,
        lo=start + 1,
        key=lambda line: not budget.fits("\n".join(lines[start : line + 1])),
    )


def _next_chunk_start(lines: list[str], start: int, end: int, budget: ChunkBudget) -> int:
    """Return the line the next chunk starts at, repeating the last line of this one.

    A chunk sized to a short-window model holds a few sentences, so a line often needs the
    one before it to be found. The character budget has no overlap between lines, because
    adding it would re-embed existing notes.
    """
    if not isinstance(budget, TokenBudget):
        return end
    following = next((line for line in range(end, len(lines)) if lines[line].strip()), None)
    last = next((line for line in range(end - 1, start, -1) if lines[line].strip()), None)
    if following is None or last is None:
        return end
    # Without room for the following line, the chunk would only repeat this one's ending.
    return last if budget.fits("\n".join(lines[last : following + 1])) else end


def _join_without_blank_edges(lines: list[str]) -> str:
    # Drop blank lines at the chunk's edges, but keep the indentation of every
    # remaining line: when a chunk starts mid-block, a naive strip() would
    # de-indent a nested list item or code line and change its Markdown meaning
    # in the embedded text.
    start, end = 0, len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return "\n".join(lines[start:end]).rstrip()
