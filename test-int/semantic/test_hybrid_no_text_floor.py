"""Hybrid search with no full-text candidates against the real default model (#1718).

Without a lexical candidate, hybrid search answers a query with no real match with its
nearest neighbours. On the default bge-small-en-v1.5 model over a 240-note
seed_benchmark_notes corpus, gibberish queries returned ten rows each with no full-text
result, while the correct vector-only paraphrase of an indexed topic scored 0.6820.
Hybrid search now drops rows below 0.65 in exactly that case, so these tests pin both
sides: gibberish stops answering, and the paraphrase still finds its topic.

The floor is a measured band on an English model, not a language capability. A CJK query
has no full-text leg here and its nearest neighbours are noise; on this corpus every one
of those rows scores below the floor (measured 0.6082 and under), so the floor leaves
nothing instead of a wrong answer. A multilingual model remains the answer for those
languages, and the last test prints what actually came back.
"""

from __future__ import annotations

import pytest

from basic_memory.config import BasicMemoryConfig, DatabaseBackend
from basic_memory.repository.search_index_row import SearchIndexRow
from basic_memory.schemas.search import SearchItemType, SearchQuery, SearchRetrievalMode

from semantic.conftest import (
    SearchCombo,
    _create_fastembed_provider,
    create_search_service,
    skip_if_needed,
)
from semantic.corpus import seed_benchmark_notes

COMBO = SearchCombo("sqlite-fastembed", DatabaseBackend.SQLITE, "fastembed", 384)
NOTE_COUNT = 240

GIBBERISH_QUERIES = ["zzqxnonexistent", "zxqvnonexistentterm"]

PARAPHRASE_QUERY = "How does the AI assistant remember things between separate conversations?"
PARAPHRASE_TOPIC = "agent"

CONTROL_QUERY = "database migration schema sqlite postgres index"
CONTROL_TOPIC = "database"

# The measured paraphrase scored 0.6820 with the floor in place; without it the worst
# gibberish row scored 0.6183. Both are printed when the tests run with -s.
MEASURED_PARAPHRASE = 0.6820


@pytest.fixture
async def floored_search(sqlite_engine_factory, tmp_path):
    skip_if_needed(COMBO)
    # Trigger: the floor is measured on the setup the server ships.
    # Why: create_search_service's benchmark config lowers semantic_min_similarity to
    #     0.3, and a tuned floor is exactly what the shipped rule leaves alone.
    # Outcome: this service runs the default FastEmbed identity and the default 0.55.
    shipped_config = BasicMemoryConfig(
        env="test",
        projects={"bench-project": str(tmp_path)},
        default_project="bench-project",
        database_backend=COMBO.backend,
    )
    search_service = await create_search_service(
        sqlite_engine_factory,
        COMBO,
        tmp_path,
        embedding_provider=_create_fastembed_provider(),
        benchmark_config=shipped_config,
    )
    await seed_benchmark_notes(search_service, note_count=NOTE_COUNT)
    return search_service


async def _search(search_service, text: str, mode: SearchRetrievalMode) -> list[SearchIndexRow]:
    return await search_service.search(
        SearchQuery(
            text=text,
            retrieval_mode=mode,
            entity_types=[SearchItemType.ENTITY],
        ),
        limit=10,
    )


def _permalink_of(row: SearchIndexRow) -> str:
    return row.permalink or ""


def _describe(results: list[SearchIndexRow]) -> str:
    return ", ".join(f"{row.permalink}={row.score:.4f}" for row in results) or "(none)"


@pytest.mark.asyncio
@pytest.mark.semantic
@pytest.mark.parametrize("query", GIBBERISH_QUERIES)
async def test_a_query_with_no_match_returns_nothing(floored_search, query: str):
    text_results = await _search(floored_search, query, SearchRetrievalMode.FTS)
    hybrid_results = await _search(floored_search, query, SearchRetrievalMode.HYBRID)

    assert text_results == [], "the measured case needs an empty full-text leg"
    print(f"\n[{query}] hybrid -> {_describe(hybrid_results)}")
    assert hybrid_results == []


@pytest.mark.asyncio
@pytest.mark.semantic
async def test_a_real_paraphrase_still_finds_its_topic(floored_search):
    text_results = await _search(floored_search, PARAPHRASE_QUERY, SearchRetrievalMode.FTS)
    hybrid_results = await _search(floored_search, PARAPHRASE_QUERY, SearchRetrievalMode.HYBRID)

    assert text_results == [], "the paraphrase is the measured vector-only case"
    print(f"\n[paraphrase] hybrid -> {_describe(hybrid_results)}")
    assert hybrid_results, "a correct paraphrase must survive the floor"
    assert hybrid_results[0].score == pytest.approx(MEASURED_PARAPHRASE, abs=0.01)
    assert any(
        _permalink_of(row).startswith(f"bench/{PARAPHRASE_TOPIC}-") for row in hybrid_results
    ), f"expected an {PARAPHRASE_TOPIC} note, got {_describe(hybrid_results)}"


@pytest.mark.asyncio
@pytest.mark.semantic
async def test_a_lexical_query_keeps_every_row_it_found(floored_search):
    text_results = await _search(floored_search, CONTROL_QUERY, SearchRetrievalMode.FTS)
    hybrid_results = await _search(floored_search, CONTROL_QUERY, SearchRetrievalMode.HYBRID)

    print(f"\n[control] fts={len(text_results)} hybrid -> {_describe(hybrid_results)}")
    assert text_results, "this query must have a full-text leg for the floor to stand aside"
    assert hybrid_results, "a lexical query must keep its page"
    assert any(_permalink_of(row).startswith(f"bench/{CONTROL_TOPIC}-") for row in hybrid_results)


@pytest.mark.asyncio
@pytest.mark.semantic
@pytest.mark.parametrize("query", ["如何在对话之间记住事物", "咖啡沖煮方法", "生存"])
async def test_a_cross_language_query_on_the_english_model_stays_honest(floored_search, query: str):
    """The remaining gap: an English model returns noise for a CJK query on this corpus.

    The floor cannot make that query answer well — it can only drop what measures below
    its band, which on this corpus is every row it retrieved (the best scored 0.6082).
    The page comes back empty rather than confidently wrong.
    """
    text_results = await _search(floored_search, query, SearchRetrievalMode.FTS)
    hybrid_results = await _search(floored_search, query, SearchRetrievalMode.HYBRID)

    print(f"\n[{query}] fts={len(text_results)} hybrid -> {_describe(hybrid_results)}")
    assert text_results == []
    assert all((row.score or 0.0) >= 0.65 for row in hybrid_results)
    assert hybrid_results == [], (
        "measured: every CJK neighbour on this corpus scores below the floor "
        f"(best 0.6082); got {_describe(hybrid_results)}"
    )
