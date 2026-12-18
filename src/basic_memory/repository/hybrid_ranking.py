"""Local evidence for choosing among multilingual hybrid hits (#2395)."""

import unicodedata
from dataclasses import dataclass

from basic_memory.repository.search_index_row import SearchIndexRow

OVERLAP_BONUS = 0.2


def trigrams(text: str) -> set[str]:
    """Match spelling without assuming word boundaries within a script."""
    # Avoid scanning every passage once per trigram for pasted documents.
    if len(text) > 256:
        return set()
    normalized = unicodedata.normalize("NFC", text.casefold())
    return {word[i : i + 3] for word in normalized.split() for i in range(len(word) - 2)}


@dataclass(frozen=True, slots=True)
class LocalRanking:
    """Score only the fixed first ten candidates, independent of page size."""

    grams: set[str]
    candidates: int = 10

    def score(self, row: SearchIndexRow) -> float:
        # A long note shouldn't win by scattering the query across unrelated sections.
        # Probe the small query set directly instead of building sets for ten notes.
        def coverage(text: str) -> float:
            normalized = unicodedata.normalize("NFC", text.casefold())
            return sum(gram in normalized for gram in self.grams) / len(self.grams)

        overlap = coverage(row.title or "")
        if row.matched_chunk_text:
            overlap = max(overlap, *(coverage(p) for p in row.matched_chunk_text.split("\n---\n")))
        elif row.content_snippet:
            # The lexical preview starts at the top of the note regardless of the
            # match location. Require substantial evidence before rewarding it.
            preview = coverage(row.content_snippet)
            if preview >= 0.5:
                overlap = max(overlap, preview)
        return (row.score or 0.0) + OVERLAP_BONUS * overlap
