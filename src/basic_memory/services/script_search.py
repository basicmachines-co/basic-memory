"""A bounded second chance for unspaced sentences on the two search routes."""

import re
import unicodedata
from typing import TYPE_CHECKING

from basic_memory.repository.script_ngrams import script_runs
from basic_memory.repository.search_index_row import SearchIndexRow
from basic_memory.schemas.search import SearchQuery, SearchRetrievalMode

if TYPE_CHECKING:  # pragma: no cover
    from basic_memory.services.scoped_search_service import ScopedSearchService
    from basic_memory.services.search_service import SearchService

CANDIDATE_LIMIT = 20

# Common "how to" forms. Arbitrarily dropping two units at an edge also removes
# qualifiers such as 料金 (price), turning unanswered questions into false hits.
_HOW_TO = re.compile(r"^(?:如何|怎么|怎麼|どうやって|วิธี|របៀប)|(?:方法|อย่างไร)$")


def phrase_units(query: SearchQuery) -> tuple[str, ...]:
    """Preserve explicit syntax, identifiers, short names and whitespace-delimited searches."""
    if (
        query.retrieval_mode != SearchRetrievalMode.FTS
        or not query.text
        or query.title
        or query.permalink
        or query.permalink_match
    ):
        return ()
    text = query.text.strip()
    if len(text) > 128 or any(unicodedata.category(c).startswith("N") for c in text):
        return ()
    text = _HOW_TO.sub("", unicodedata.normalize("NFKC", text))
    runs = script_runs(text)
    if len(runs) == 1 and "".join(runs[0]) == text:
        units = runs[0]
    elif len(runs) == 2 and min(map(len, runs)) >= 3:
        # An embedded word like AI stays literal. Only script text enters the FTS expression.
        word = text.removeprefix("".join(runs[0])).removesuffix("".join(runs[1]))
        if not re.fullmatch("[A-Za-z]+", word):
            return ()
        units = (*runs[0], word, *runs[1])
    else:
        return ()
    return units if 8 <= len(units) <= 32 else ()


def matches_phrase(units: tuple[str, ...], value: str) -> bool:
    """Require every unit in order, allowing one short insertion within a line."""
    value = unicodedata.normalize("NFKC", value)
    if "".join(units) in value:
        return True
    for split in range(2, len(units) - 1):
        left = "".join(units[:split])
        if left in value:
            right = "".join(units[split:])
            if re.search(re.escape(left) + r"[^。！？.!?\n]{1,16}" + re.escape(right), value):
                return True
    return False


async def search_page(
    service: "SearchService | ScopedSearchService",
    query: SearchQuery,
    *,
    offset: int,
    page_size: int,
) -> list[SearchIndexRow]:
    """Keep the normal page probe and use the same scope and filters on a miss."""
    rows = await service.search(query, limit=page_size + 1, offset=offset, display_limit=page_size)
    if rows or offset >= CANDIDATE_LIMIT:
        return rows
    units = phrase_units(query)
    if not units:
        return []
    # Exhausting strict results must never switch a later page to approximate hits.
    if offset and await service.search(query, limit=1, offset=0, display_limit=0):
        return []
    # The gap cannot split either two-unit anchor. Both backends can require
    # these phrases in the index before we check order in the capped previews.
    anchors = f"{''.join(units[:2])} AND {''.join(units[-2:])}"
    # Common endpoints can fill the page with unrelated notes. A single insertion
    # leaves at least one half intact. Mixed words cannot enter a script expression.
    if not any(unit.isascii() for unit in units):
        middle = len(units) // 2
        anchors += f" AND ({''.join(units[:middle])} OR {''.join(units[middle:])})"
    candidates = await service.search(
        query.model_copy(update={"text": anchors}), limit=CANDIDATE_LIMIT, offset=0
    )
    matches = [
        row
        for row in candidates
        if matches_phrase(units, row.title or "")
        or matches_phrase(units, row.content_snippet or "")
    ]
    return matches[offset : offset + page_size + 1]
