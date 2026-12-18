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
_HOW_TO = re.compile(r"^(?:如何|怎么|怎麼|どうやって|วิธี|របៀប)|(?:方法|อย่างไร|နည်း)$")


def phrase_units(query: SearchQuery) -> tuple[str, ...]:
    """Keep explicit syntax, numeric identifiers and short names on the strict path."""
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
        # Keep the previous phrase for short queries where trimming the verb
        # would leave too little context to qualify for the retry.
        if len(units) >= 10 and query.text.strip().endswith("する方法"):
            units = units[:-2]
    elif len(runs) == 2 and min(map(len, runs)) >= 3:
        # An embedded word like AI stays literal. Only script text enters the FTS expression.
        word = text.removeprefix("".join(runs[0])).removesuffix("".join(runs[1]))
        # Burmese often separates the topic from the verb in a how-to question.
        # Keep that space literal and leave ordinary multiword queries alone.
        burmese_question = word == " " and query.text.strip().endswith("နည်း")
        if not burmese_question and not re.fullmatch("[A-Za-z]+", word):
            return ()
        units = (*runs[0], word, *runs[1])
    else:
        return ()
    return units if 8 <= len(units) <= 32 else ()


def connector_variants(left: str, connector: str, right: str) -> tuple[str, ...]:
    """Keep the content on both sides literal. Arbitrary deletion can drop 不 (not)."""
    match connector:
        case "で":
            # Japanese instrumental particle and its explicit "using" forms.
            return ("を使って", "を使用して", "を用いて")
        case "を" if re.fullmatch(r"[一-龯]{2,4}", right):
            # A short action noun can occur in a heading as XのY instead of XをY.
            return ("の",)
        case "来" | "來" if left.startswith(("根据", "根據", "通过", "通過", "利用", "使用")):
            # A purpose marker can be omitted. Keep future and time expressions intact.
            if not left.endswith(("未", "将", "將", "以")) and not right.startswith("年"):
                return ("",)
    return ()


def matches_phrase(units: tuple[str, ...], value: str, *, title: str = "") -> bool:
    """Allow one insertion or one connector change after a strict miss."""
    value = unicodedata.normalize("NFKC", value)
    title = unicodedata.normalize("NFKC", title)
    phrase = "".join(units)
    if phrase in value or phrase in title:
        return True
    for split in range(2, len(units) - 1):
        left = "".join(units[:split])
        connector = units[split]
        tail = "".join(units[split + 1 :])
        right = connector + tail
        for field in (title, value):
            if left not in field:
                continue
            if re.search(re.escape(left) + r"[^。！？.!?\n]{1,16}" + re.escape(right), field):
                return True
            if len(units) - split < 3:
                continue
            if any(
                left + word + tail in field for word in connector_variants(left, connector, tail)
            ):
                return True
        # A possessive query can name a note's topic and a detail in its body.
        # Require two substantial phrases and title evidence before crossing sentences.
        if (
            connector in ("的", "の")
            and 4 <= split <= len(units) - 5
            and left in title
            and tail in value
        ):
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
    # Common endpoints can fill the page with unrelated notes. A single change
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
        if matches_phrase(units, row.content_snippet or "", title=row.title or "")
    ]
    return matches[offset : offset + page_size + 1]
