"""Tests for score-based fusion in hybrid search.

Verifies that the fusion formula (max + FUSION_BONUS * min):
1. Preserves FTS score differentiation (high-score > low-score)
2. Ranks dual-source results higher than single-source results
3. Produces zero fused score when the source score is zero
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, cast, override
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from basic_memory.repository.embedding_provider import EmbeddingProvider
from basic_memory.repository.search_index_row import SearchIndexKey, SearchIndexRow
from basic_memory.repository.search_query import PreparedSearchQuery
from basic_memory.repository.search_reader import (
    TOP_CHUNKS_PER_RESULT,
    FUSION_BONUS,
    CandidateWindow,
    SemanticSearch,
    VectorRetrieval,
    WindowChunk,
)
from basic_memory.repository.search_scope import ProjectScope
from basic_memory.repository.search_trace import SearchTraceCollector
from basic_memory.repository.semantic_vector_index import SemanticVectorIndex, VectorKey
from basic_memory.schemas.search import SearchRetrievalMode


@dataclass
class FakeRow:
    """Minimal stand-in for SearchIndexRow."""

    id: int | None
    type: str = "entity"
    score: float = 0.0
    title: str = ""
    permalink: str = ""
    content_snippet: str | None = None
    file_path: str = ""
    metadata: str | None = None
    from_id: int | None = None
    to_id: int | None = None
    relation_type: str | None = None
    entity_id: int | None = None
    category: str | None = None
    created_at: str | None = None
    updated_at: str | None = None
    project_id: int = 1
    matched_chunk_text: str | None = None
    content_snippet_length: int | None = None
    relaxed_coverage: float = 1.0

    @property
    def content_length(self) -> int | None:
        if self.content_snippet_length is not None:
            return self.content_snippet_length
        return len(self.content_snippet) if self.content_snippet is not None else None


class FakeFts:
    """An ``FtsBackend`` that answers every pass with fixed rows and records what it was asked.

    ``rows`` is the answer, or a function of the requested ``limit`` when a test needs
    the lexical leg to widen with the candidate window.
    """

    def __init__(self, rows: Sequence[Any] | Callable[[int], Sequence[Any]] = ()) -> None:
        if isinstance(rows, Sequence):
            fixed = list(rows)
            self.answer: Callable[[int], Sequence[Any]] = lambda _limit: fixed
        else:
            self.answer = rows
        self.queries: list[PreparedSearchQuery] = []
        self.calls: list[dict[str, Any]] = []

    async def search(
        self,
        scope: ProjectScope,
        query: PreparedSearchQuery,
        *,
        limit: int,
        offset: int,
        allow_relaxed: bool = False,
        session: AsyncSession | None = None,
        candidate_keys: Sequence[SearchIndexKey] | None = None,
        trace: SearchTraceCollector | None = None,
        with_text: bool = True,
        rank_relaxed_by_coverage: bool = False,
    ) -> list[SearchIndexRow]:
        self.queries.append(query)
        self.calls.append(
            {
                "limit": limit,
                "offset": offset,
                "allow_relaxed": allow_relaxed,
                "candidate_keys": candidate_keys,
            }
        )
        return cast(list[SearchIndexRow], list(self.answer(limit)))

    async def row_filter(
        self, scope: ProjectScope, query: PreparedSearchQuery
    ) -> tuple[str, dict[str, Any]]:
        self.queries.append(query)
        return "SELECT project_id, type, id FROM search_index WHERE 1 = 1", {}

    async def admitted_keys(
        self,
        scope: ProjectScope,
        query: PreparedSearchQuery,
        candidate_keys: Sequence[SearchIndexKey],
    ) -> set[SearchIndexKey]:
        # The keys of whatever this fake's search answers for the same restriction,
        # so a subclass that overrides search() defines the filter in one place.
        rows = await self.search(
            scope, query, limit=len(candidate_keys), offset=0, candidate_keys=candidate_keys
        )
        return {(row.type, row.id) for row in rows if row.id is not None}


class OfflineSemanticSearch(SemanticSearch):
    """A SemanticSearch whose text stages answer from memory, for unit tests without a database.

    Rows keep the text the test gave them, excerpts quote the window's own chunks (best
    first), and a chunk's text is ``"chunk text for <chunk_key>"`` (or the passage a
    ``window_of`` key carries). Tests that need the
    database's answers run against a real repository instead.
    """

    @override
    async def _fetch_row_texts(self, keys, snippet_limit=None):
        return {}

    @override
    async def _excerpt_chunk_keys(self, rows, window, position_bound):
        excerpts = {}
        for row in rows:
            key = (row.type, row.id)
            chunks = [
                chunk
                for chunk in window.chunks_by_key.get(key, [])
                if position_bound is None or chunk.position < position_bound
            ]
            chunks.sort(key=lambda chunk: chunk.similarity, reverse=True)
            excerpts[key] = [chunk.key for chunk in chunks[:TOP_CHUNKS_PER_RESULT]]
        return excerpts

    @override
    async def _fetch_chunk_texts(self, keys):
        # A key written by window_of carries its passage; any other names its text.
        return {
            key: key.chunk_key.removeprefix("text:")
            if key.chunk_key.startswith("text:")
            else f"chunk text for {key.chunk_key}"
            for key in keys
        }


def fake_vector_retrieval(
    *,
    vector_k: int = 100,
    min_similarity: float = 0.0,
    embed_query: AsyncMock | None = None,
    index_name: str = "sqlite-vec",
) -> VectorRetrieval:
    """A semantic stack whose adapter is never consulted: tests stub the neighbour stage.

    ``index_name`` picks the reader's path: a built-in name ("sqlite-vec") has its
    filters evaluated in the index, any other name is external and filtered in the reader.
    """
    provider = type(
        "EP",
        (),
        {
            "model_name": "fake",
            "dimensions": 384,
            "embed_query": embed_query or AsyncMock(return_value=[0.0] * 384),
            "embed_documents": AsyncMock(return_value=[]),
            "runtime_log_attrs": lambda self: {},
        },
    )()
    return VectorRetrieval(
        index=cast(SemanticVectorIndex, object()),
        index_name=index_name,
        embedding_provider=cast(EmbeddingProvider, provider),
        embedding_model="fake:384",
        vector_k=vector_k,
        min_similarity=min_similarity,
    )


HYBRID_QUERY = PreparedSearchQuery(search_text="test", retrieval_mode=SearchRetrievalMode.HYBRID)


def window_of(rows: Sequence[Any]) -> CandidateWindow:
    """A vector candidate window holding ``rows`` in order, one chunk per row.

    Each row's chunk carries its ``matched_chunk_text``, which is what the window
    quotes for a row whose content is too long to return whole.
    """
    return CandidateWindow(
        similarity_by_key={(row.type, row.id): row.score for row in rows},
        chunks_by_key={
            (row.type, row.id): [
                WindowChunk(
                    position,
                    row.score,
                    VectorKey(entity_id=row.id, chunk_key=f"text:{row.matched_chunk_text or ''}"),
                )
            ]
            for position, row in enumerate(rows)
        },
        rows={(row.type, row.id): row for row in rows},
        chunk_count=len(rows),
    )


def vector_leg(rows: Sequence[Any]) -> AsyncMock:
    """Stub the embedded vector window so a hybrid test controls only the fused rows."""
    return AsyncMock(return_value=window_of(rows))


async def fuse(
    fts_results: list[Any],
    vector_results: list[Any],
    *,
    query: PreparedSearchQuery = HYBRID_QUERY,
) -> list[SearchIndexRow]:
    """Run hybrid with both legs answering fixed rows, so only fusion is under test."""
    semantic = OfflineSemanticSearch(
        cast(Any, None), ProjectScope.single(1), FakeFts(fts_results), fake_vector_retrieval()
    )
    with patch.object(semantic, "_vector_window", vector_leg(vector_results)):
        return await semantic.hybrid(query, limit=10, offset=0)


@pytest.mark.asyncio
async def test_high_fts_score_boosts_ranking():
    """FTS-only: a high normalized score should outscore a low normalized score."""
    high_score_row = FakeRow(id=1, score=10.0, title="high")
    low_score_row = FakeRow(id=2, score=0.5, title="low")

    # No vector results — isolate FTS weighting behavior
    results = await fuse([high_score_row, low_score_row], [])

    assert len(results) == 2
    # After normalization: id=1 → 1.0, id=2 → 0.05
    assert results[0].id == 1
    assert results[0].score == pytest.approx(1.0, rel=1e-6)
    assert results[1].score == pytest.approx(0.05, rel=1e-6)


@pytest.mark.asyncio
async def test_dual_source_ranks_higher_than_single():
    """A result in both FTS and vector should rank above single-source results."""
    # Row 1 in both (fts=5.0→norm 1.0, vec=0.9), Row 2 FTS-only (fts=5.0→norm 1.0),
    # Row 3 vec-only (0.8)
    fts_results = [
        FakeRow(id=1, score=5.0, title="both"),
        FakeRow(id=2, score=5.0, title="fts-only"),
    ]
    vector_results = [
        FakeRow(id=1, score=0.9, title="both"),
        FakeRow(id=3, score=0.8, title="vec-only"),
    ]

    results = await fuse(fts_results, vector_results)

    result_ids = [r.id for r in results]
    # Row 1 (dual-source) should rank first, then Row 2 (FTS 1.0), then Row 3 (vec 0.8)
    assert result_ids == [1, 2, 3]

    # Row 1: max(0.9, 1.0) + 0.3 * min(0.9, 1.0) = 1.0 + 0.27 = 1.27
    assert results[0].score == pytest.approx(1.0 + FUSION_BONUS * 0.9, rel=1e-6)
    # Row 2: FTS-only, fused = max(0, 1.0) + 0.3 * min(0, 1.0) = 1.0
    assert results[1].score == pytest.approx(1.0, rel=1e-6)
    # Row 3: vec-only, fused = max(0.8, 0) + 0.3 * min(0.8, 0) = 0.8
    assert results[2].score == pytest.approx(0.8, rel=1e-6)


@pytest.mark.asyncio
async def test_best_partial_match_does_not_outrank_a_strong_vector_match():
    """The top relaxed hit scores by the words it matched, not a full 1.0."""
    fts_results = [
        FakeRow(id=1, score=5.0, title="shares one word of four", relaxed_coverage=0.25),
    ]
    vector_results = [FakeRow(id=2, score=0.6, title="answers the question")]

    results = await fuse(fts_results, vector_results)

    assert [(r.id, r.score) for r in results] == [
        (2, pytest.approx(0.6)),
        (1, pytest.approx(0.25)),
    ]


@pytest.mark.asyncio
async def test_partial_match_covering_most_of_the_query_still_leads():
    """Coverage lowers weak partial matches without silencing the lexical leg."""
    fts_results = [
        FakeRow(id=1, score=5.0, relaxed_coverage=0.75),
        FakeRow(id=2, score=4.0, relaxed_coverage=0.25),
    ]
    vector_results = [FakeRow(id=2, score=0.6), FakeRow(id=1, score=0.5)]

    results = await fuse(fts_results, vector_results)

    assert [(r.id, r.score) for r in results] == [
        (1, pytest.approx(0.75 + FUSION_BONUS * 0.5)),
        (2, pytest.approx(0.6 + FUSION_BONUS * 0.8 * 0.25)),
    ]


@pytest.mark.asyncio
async def test_zero_score_produces_zero_fused():
    """A zero-score FTS result with no vector match produces a zero fused score."""
    results = await fuse([FakeRow(id=1, score=0.0, title="zero-score")], [])

    assert len(results) == 1
    # Zero FTS score, no vector → fused = max(0, 0) + 0.3 * min(0, 0) = 0.0
    assert results[0].score == pytest.approx(0.0, rel=1e-6)


@pytest.mark.asyncio
async def test_cross_type_id_collision_keeps_both_results():
    """An entity and a relation sharing the same numeric id stay distinct (#982).

    search_index row types have independent id sequences, so fusing on a bare
    row id merged unrelated rows into one result and dropped the other.
    """
    fts_results = [FakeRow(id=1, type="entity", score=5.0, title="entity-row")]
    vector_results = [FakeRow(id=1, type="relation", score=0.8, title="relation-row")]

    results = await fuse(fts_results, vector_results)

    assert {(r.type, r.id) for r in results} == {("entity", 1), ("relation", 1)}
    # Single-source scores must not earn the dual-source fusion bonus across types.
    entity_result = next(r for r in results if r.type == "entity")
    relation_result = next(r for r in results if r.type == "relation")
    assert entity_result.score == pytest.approx(1.0, rel=1e-6)
    assert relation_result.score == pytest.approx(0.8, rel=1e-6)


@pytest.mark.asyncio
async def test_fts_only_result_does_not_copy_content_into_matched_chunk():
    """FTS-only hits use the API content preview instead of a second full-note field."""
    content = "This is the full note content with the answer we need to find."

    results = await fuse([FakeRow(id=1, score=5.0, title="fts-hit", content_snippet=content)], [])

    assert len(results) == 1
    assert results[0].matched_chunk_text is None
    assert results[0].content_snippet == content


@pytest.mark.asyncio
async def test_fts_only_result_with_null_content_keeps_null_matched_chunk():
    """FTS-only results with no content_snippet should keep matched_chunk_text as None."""
    results = await fuse([FakeRow(id=1, score=5.0, title="fts-hit", content_snippet=None)], [])

    assert len(results) == 1
    assert results[0].matched_chunk_text is None


@pytest.mark.asyncio
async def test_dual_source_result_keeps_vector_matched_chunk():
    """Dual-source results should keep matched_chunk_text from vector search, not overwrite."""
    # Long enough that the vector leg quotes its matched chunk, not the whole note.
    content = "Full note content from FTS. " * 100
    vector_chunk = "Specific chunk matched by vector search."
    fts_results = [
        FakeRow(id=1, score=5.0, title="both", content_snippet=content),
    ]
    vector_results = [
        FakeRow(
            id=1,
            score=0.9,
            title="both",
            content_snippet=content,
            matched_chunk_text=vector_chunk,
        ),
    ]

    results = await fuse(fts_results, vector_results)

    assert len(results) == 1
    # Vector result overwrites the FTS row in rows_by_key, so matched_chunk_text is preserved
    assert results[0].matched_chunk_text == vector_chunk


@pytest.mark.asyncio
async def test_hybrid_fts_leg_runs_in_fts_mode_with_relaxation():
    """The lexical leg is the same prepared query in FTS mode, allowed to relax."""
    fts = FakeFts([FakeRow(id=1, score=5.0)])
    semantic = OfflineSemanticSearch(
        cast(Any, None), ProjectScope.single(1), fts, fake_vector_retrieval()
    )

    with patch.object(semantic, "_vector_window", vector_leg([])):
        await semantic.hybrid(HYBRID_QUERY, limit=10, offset=0)

    assert [query.retrieval_mode for query in fts.queries] == [SearchRetrievalMode.FTS]
    assert fts.queries[0].search_text == "test"
    assert fts.calls[0]["allow_relaxed"] is True


@pytest.mark.asyncio
async def test_a_deeper_page_does_not_rescale_partial_matches():
    """The extra row has a better raw score, but the leg ranks it below by coverage."""
    page = [FakeRow(id=1, score=2.0, relaxed_coverage=0.75)]
    deeper = [*page, FakeRow(id=2, score=3.0, relaxed_coverage=0.25)]

    assert [(row.id, row.score) for row in await fuse(page, [])] == [(1, 0.75)]
    assert [(row.id, row.score) for row in await fuse(deeper, [])] == [(1, 0.75), (2, 0.375)]
