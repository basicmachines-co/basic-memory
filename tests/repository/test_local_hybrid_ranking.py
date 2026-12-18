"""Exercise the shared hybrid reader before it slices a page."""

from dataclasses import replace
from unittest.mock import AsyncMock, patch

import pytest

from basic_memory.embedding_models import MULTILINGUAL_MINILM_MODEL
from basic_memory.repository.hybrid_ranking import trigrams
from basic_memory.repository.search_scope import ProjectScope
from basic_memory.repository.search_trace import SearchTraceCollector
from tests.repository.test_hybrid_fusion import (
    HYBRID_QUERY,
    FakeFts,
    FakeRow,
    OfflineSemanticSearch,
    fake_vector_retrieval,
    vector_leg,
)


def test_overlap_respects_whitespace_and_normalizes_unicode() -> None:
    assert not trigrams("long query " * 30)
    assert trigrams("CAFÉ de") == trigrams("cafe\u0301") == {"caf", "afé"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "phrase", ["モデルを選択する方法", "choosing a model", "كيفية اختيار النموذج"]
)
async def test_multilingual_prefix_is_stable_across_pages(phrase: str) -> None:
    vector = replace(fake_vector_retrieval(), embedding_model=MULTILINGUAL_MINILM_MODEL)
    search = OfflineSemanticSearch(AsyncMock(), ProjectScope.single(1), FakeFts(), vector)
    query = replace(HYBRID_QUERY, search_text=phrase)
    rows = [FakeRow(id=i, score=0.9 - i / 100) for i in range(12)]
    rows[9].matched_chunk_text = phrase
    rows[10].title = phrase
    trace = SearchTraceCollector()
    with patch.object(search, "_vector_window", vector_leg(rows)):
        whole = await search.hybrid(query, limit=12, offset=0, trace=trace)
        pages = [
            row
            for offset in range(0, 12, 3)
            for row in await search.hybrid(query, limit=3, offset=offset)
        ]
    assert [r.id for r in whole] == [9, *range(9), 10, 11]
    assert whole == pages
    assert trace.rerank is not None
    assert trace.rerank.pool_size == 10


@pytest.mark.asyncio
async def test_short_query_keeps_plain_fusion() -> None:
    vector = replace(fake_vector_retrieval(), embedding_model=MULTILINGUAL_MINILM_MODEL)
    search = OfflineSemanticSearch(AsyncMock(), ProjectScope.single(1), FakeFts(), vector)
    rows = [FakeRow(id=1, score=0.9), FakeRow(id=2, title="東京駅", score=0.85)]
    with patch.object(search, "_vector_window", vector_leg(rows)):
        result = await search.hybrid(replace(HYBRID_QUERY, search_text="東京駅"), limit=1, offset=0)
    assert result[0].id == 1
    assert result[0].score == 0.9


@pytest.mark.asyncio
async def test_lexical_only_hit_gets_the_same_spelling_evidence() -> None:
    phrase = "モデルを選択する方法"
    vector = replace(fake_vector_retrieval(), embedding_model=MULTILINGUAL_MINILM_MODEL)
    fts = FakeFts([FakeRow(id=1, score=1, content_snippet=phrase)])
    search = OfflineSemanticSearch(AsyncMock(), ProjectScope.single(1), fts, vector)
    rows = [FakeRow(id=2, score=0.9, matched_chunk_text=phrase)]
    with patch.object(search, "_vector_window", vector_leg(rows)):
        result = await search.hybrid(replace(HYBRID_QUERY, search_text=phrase), limit=2, offset=0)
    assert [row.id for row in result] == [1, 2]
    assert result[0].matched_chunk_text is None


@pytest.mark.asyncio
async def test_incidental_preview_overlap_cannot_displace_a_cross_language_hit() -> None:
    vector = replace(fake_vector_retrieval(), embedding_model=MULTILINGUAL_MINILM_MODEL)
    fts = FakeFts([FakeRow(id=1, score=1, content_snippet="File mirror"), FakeRow(id=2, score=0.1)])
    search = OfflineSemanticSearch(AsyncMock(), ProjectScope.single(1), fts, vector)
    rows = [FakeRow(id=2, score=0.98, matched_chunk_text="ファイル監視")]
    query = replace(HYBRID_QUERY, search_text="Which file changes did the watcher miss?")
    with patch.object(search, "_vector_window", vector_leg(rows)):
        result = await search.hybrid(query, limit=1, offset=0)
    assert result[0].id == 2
