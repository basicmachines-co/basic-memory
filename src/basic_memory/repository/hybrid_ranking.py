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
        fields = [row.title or "", *(row.matched_chunk_text or "").split("\n---\n")]
        normalized = (unicodedata.normalize("NFC", text.casefold()) for text in fields)
        overlap = max(sum(gram in text for gram in self.grams) for text in normalized)
        return (row.score or 0.0) + OVERLAP_BONUS * overlap / len(self.grams)
