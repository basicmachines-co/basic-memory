"""The vector-only floor a hybrid search applies when full-text finds nothing (#1718).

With no lexical candidate every fused score is a raw cosine similarity, so a query
with no real match answers with its nearest neighbours. On the measured default
embedding setup the worst gibberish noise scored 0.6339 while a correct paraphrase
scored 0.682, so hybrid drops rows below that band — but only when the full-text leg
returned nothing at all, the query named no min_similarity, and the server carries the
measured setup. These tests pin both sides of that narrow rule.
"""

from collections.abc import Sequence
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest

from basic_memory.repository.search_index_row import SearchIndexRow
from basic_memory.repository.search_query import PreparedSearchQuery
from basic_memory.repository.search_reader import CandidateWindow, Reranking, SemanticSearch
from basic_memory.repository.search_scope import ProjectScope
from basic_memory.repository.search_trace import SearchTraceCollector, build_vector_stage
from basic_memory.repository.similar_notes_floor import HYBRID_NO_TEXT_MIN_SIMILARITY
from basic_memory.schemas.search import SearchRetrievalMode
from tests.repository.test_hybrid_fusion import (
    FakeFts,
    FakeRow,
    OfflineSemanticSearch,
    fake_vector_retrieval,
    window_of,
)

FLOOR = HYBRID_NO_TEXT_MIN_SIMILARITY

HYBRID_QUERY = PreparedSearchQuery(
    search_text="zzqxnonexistent", retrieval_mode=SearchRetrievalMode.HYBRID
)
VECTOR_QUERY = PreparedSearchQuery(
    search_text="zzqxnonexistent", retrieval_mode=SearchRetrievalMode.VECTOR
)


class _MarkerReranker:
    """Reorders by the marker a row's chunk text carries, so a bad row can be promoted."""

    model_name = "marker-reranker"

    async def rerank(self, query: str, documents: list[str]) -> list[float]:
        return [0.9 if "noise" in document else 0.1 for document in documents]


def semantic_with_floor(
    fts_rows: Sequence[Any] = (),
    *,
    floor: float | None = FLOOR,
    embed_query: AsyncMock | None = None,
    rerank: Reranking | None = None,
) -> SemanticSearch:
    """A hybrid pipeline with the floor under test and both legs stubbed by its caller."""
    return OfflineSemanticSearch(
        cast(Any, None),
        ProjectScope.single(1),
        FakeFts(fts_rows),
        fake_vector_retrieval(
            embed_query=embed_query,
            hybrid_no_text_min_similarity=floor,
        ),
        rerank,
    )


async def run_hybrid(
    semantic: SemanticSearch,
    vector_rows: Sequence[Any],
    *,
    query: PreparedSearchQuery = HYBRID_QUERY,
    limit: int = 10,
    offset: int = 0,
    trace: SearchTraceCollector | None = None,
) -> list[SearchIndexRow]:
    """Run hybrid with the vector window fixed, so only the floor is under test."""
    with patch.object(
        semantic, "_vector_window", AsyncMock(return_value=window_of(vector_rows))
    ) as vector_leg:
        results = await semantic.hybrid(query, limit=limit, offset=offset, trace=trace)
    assert vector_leg.await_count == 1
    return results


@pytest.mark.asyncio
async def test_empty_full_text_drops_the_rows_below_the_floor():
    """Measured noise (0.6339, 0.60) goes; rows at or above the floor keep their order."""
    vector_rows = [
        FakeRow(id=1, score=0.82, title="strong match"),
        FakeRow(id=2, score=0.6339, title="worst measured gibberish noise"),
        FakeRow(id=3, score=0.70, title="weaker but real match"),
        FakeRow(id=4, score=0.60, title="noise"),
    ]

    results = await run_hybrid(semantic_with_floor(), vector_rows)

    assert [row.id for row in results] == [1, 3]
    # Rows are dropped, never rescored: the survivors keep their vector similarity.
    assert [row.score for row in results] == pytest.approx([0.82, 0.70])


@pytest.mark.asyncio
async def test_the_measured_paraphrase_above_the_floor_survives():
    """0.682 is the real paraphrase the floor must not lose."""
    results = await run_hybrid(
        semantic_with_floor(),
        [FakeRow(id=1, score=0.682), FakeRow(id=2, score=0.6339)],
    )

    assert [row.id for row in results] == [1]


@pytest.mark.asyncio
async def test_a_lexical_candidate_keeps_the_floor_out_of_the_way():
    """One full-text candidate means fusion has a real signal, so nothing is floored."""
    fts_rows = [FakeRow(id=9, score=5.0, title="lexical match")]

    results = await run_hybrid(
        semantic_with_floor(fts_rows), [FakeRow(id=4, score=0.60, title="noise")]
    )

    assert {row.id for row in results} == {4, 9}
    assert len(results) == 2


@pytest.mark.asyncio
async def test_a_deep_page_is_floored_like_the_first_one():
    """The floor reads the candidate list, not a returned page: a deep page only sees
    rows the query admits, so it cannot infer emptiness from a short slice of them."""
    vector_rows = [
        FakeRow(id=1, score=0.90),
        FakeRow(id=2, score=0.80),
        FakeRow(id=3, score=0.70),
        FakeRow(id=4, score=0.60),
        FakeRow(id=5, score=0.58),
    ]

    results = await run_hybrid(semantic_with_floor(), vector_rows, limit=2, offset=3)

    assert results == []


@pytest.mark.asyncio
async def test_a_deep_page_with_lexical_candidates_keeps_every_row():
    fts_rows = [FakeRow(id=9, score=5.0)]
    vector_rows = [FakeRow(id=4, score=0.60), FakeRow(id=5, score=0.58)]

    results = await run_hybrid(semantic_with_floor(fts_rows), vector_rows, limit=2, offset=1)

    assert [row.id for row in results] == [4, 5]


@pytest.mark.asyncio
@pytest.mark.parametrize("min_similarity", [0.0, 0.31])
async def test_an_explicit_min_similarity_skips_the_floor(min_similarity: float):
    """An explicit floor, including 0, is the caller's answer and is left untouched."""
    query = PreparedSearchQuery(
        search_text="zzqxnonexistent",
        retrieval_mode=SearchRetrievalMode.HYBRID,
        min_similarity=min_similarity,
    )

    results = await run_hybrid(semantic_with_floor(), [FakeRow(id=4, score=0.60)], query=query)

    assert [row.id for row in results] == [4]


@pytest.mark.asyncio
async def test_a_server_without_the_floor_keeps_every_row():
    """Another model or a tuned semantic_min_similarity resolves no floor at all."""
    results = await run_hybrid(semantic_with_floor(floor=None), [FakeRow(id=4, score=0.60)])

    assert [row.id for row in results] == [4]


@pytest.mark.asyncio
async def test_a_reranked_search_cannot_promote_a_floored_row():
    """The reranked prefix reads the same filtered window, so a reranker that loves the
    noise row still cannot put it back on the page."""
    rerank = Reranking(provider=cast(Any, _MarkerReranker()), candidates=20, max_document_chars=0)
    vector_rows = [
        FakeRow(id=1, score=0.72, matched_chunk_text="a real match"),
        FakeRow(id=2, score=0.60, matched_chunk_text="noise the reranker prefers"),
    ]

    results = await run_hybrid(semantic_with_floor(rerank=rerank), vector_rows)

    assert [row.id for row in results] == [1]


@pytest.mark.asyncio
async def test_vector_only_search_is_untouched_by_the_floor():
    semantic = semantic_with_floor()

    with patch.object(
        semantic, "_vector_window", AsyncMock(return_value=window_of([FakeRow(id=4, score=0.60)]))
    ):
        results = await semantic.vector_only(VECTOR_QUERY, limit=10, offset=0)

    assert [row.id for row in results] == [4]


def _recorded_window(rows: Sequence[FakeRow], calls: list[int]) -> Any:
    """A stand-in for ``_candidate_window`` that records its own use and its vector stage.

    The real window writes the stage the hybrid floor appends to, so the stub does too.
    """

    async def window(
        query: PreparedSearchQuery,
        query_embedding: list[float],
        candidate_limit: int,
        row_target: int,
        *,
        min_similarity: float,
        trace: SearchTraceCollector | None = None,
    ) -> CandidateWindow:
        calls.append(candidate_limit)
        resolved = window_of(rows)
        if trace is not None:
            trace.vector = build_vector_stage(
                candidate_limit=candidate_limit,
                adapter_match_count=len(rows),
                hydrated_count=len(rows),
                chunk_matches={
                    key: [
                        (chunk.key.chunk_key, chunk.similarity, chunk.key.entity_id)
                        for chunk in chunks
                    ]
                    for key, chunks in resolved.chunks_by_key.items()
                },
            )
        return resolved

    return window


@pytest.mark.asyncio
async def test_the_floor_adds_no_query_and_the_trace_explains_the_drops():
    """One embed, one full-text call, one vector query: the floor only filters rows."""
    embed_query = AsyncMock(return_value=[0.0] * 384)
    vector_rows = [
        FakeRow(id=1, score=0.70),
        FakeRow(id=2, score=0.60),
        FakeRow(id=3, score=0.6339),
    ]
    calls: list[int] = []
    semantic = semantic_with_floor(embed_query=embed_query)
    trace = SearchTraceCollector()

    with patch.object(semantic, "_candidate_window", _recorded_window(vector_rows, calls)):
        results = await semantic.hybrid(HYBRID_QUERY, limit=10, offset=0, trace=trace)

    assert [row.id for row in results] == [1]
    assert embed_query.await_count == 1
    assert len(calls) == 1
    assert len(cast(FakeFts, semantic.fts).calls) == 1
    assert trace.vector is not None
    assert [
        (rejection.key, rejection.similarity, rejection.threshold)
        for rejection in trace.vector.threshold_rejections
    ] == [
        (("entity", 3), pytest.approx(0.6339), FLOOR),
        (("entity", 2), pytest.approx(0.60), FLOOR),
    ]


@pytest.mark.asyncio
async def test_a_trace_without_drops_records_no_rejection():
    semantic = semantic_with_floor()
    trace = SearchTraceCollector()

    with patch.object(
        semantic,
        "_vector_window",
        AsyncMock(return_value=window_of([FakeRow(id=1, score=0.82)])),
    ):
        results = await semantic.hybrid(HYBRID_QUERY, limit=10, offset=0, trace=trace)

    assert [row.id for row in results] == [1]
    # The stubbed vector leg records no stage, so the floor leaves the trace as it was.
    assert trace.vector is None
